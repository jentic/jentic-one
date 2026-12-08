"""Unit tests for the advisory-lock seam: key derivation and the SQLite lock paths.

On SQLite the transaction-scoped lock is a no-op and the session-level one is in-process.

The Postgres behaviour (exactly one winner across sessions) is covered by
``tests/integration/shared/db/test_try_advisory_lock.py`` and
``tests/integration/shared/db/test_advisory_xact_lock.py``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from sqlalchemy import event
from sqlalchemy.exc import UnboundExecutionError
from sqlalchemy.ext.asyncio import AsyncSession

from jentic_one.shared.config import DatabaseConfig
from jentic_one.shared.db.locks import advisory_lock_key, advisory_xact_lock
from jentic_one.shared.db.session import DatabaseSession


def test_advisory_lock_key_is_stable_and_signed_64_bit() -> None:
    key = advisory_lock_key("jentic_one.registry.catalog_update_sweep")
    # Pinned: the key must not drift across releases, or two versions running side by
    # side during a rolling deploy would stop excluding each other.
    assert key == 327221202135576437
    assert -(2**63) <= advisory_lock_key("x") < 2**63


def test_advisory_lock_key_differs_per_name() -> None:
    assert advisory_lock_key("a.one") != advisory_lock_key("a.two")


def test_advisory_lock_key_rejects_empty_name() -> None:
    with pytest.raises(ValueError):
        advisory_lock_key("")


@pytest.mark.asyncio
async def test_advisory_xact_lock_rejects_missing_or_both_key_arguments() -> None:
    """Exactly one of ``key`` or ``hashtext_name`` must be supplied."""
    db = DatabaseSession(DatabaseConfig(backend="sqlite", path=":memory:"))
    await db.connect()
    try:
        async with db.session() as session:
            with pytest.raises(ValueError, match="exactly one of key or hashtext_name"):
                await advisory_xact_lock(session)
            with pytest.raises(ValueError, match="exactly one of key or hashtext_name"):
                await advisory_xact_lock(
                    session,
                    key=advisory_lock_key("tests.both"),
                    hashtext_name="tests.both",
                )
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_advisory_xact_lock_raises_on_unbound_session() -> None:
    """An unbound session must raise instead of silently skipping the lock."""
    session = AsyncSession()
    try:
        with pytest.raises(UnboundExecutionError):
            await advisory_xact_lock(session, hashtext_name="tests.unbound")
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_advisory_xact_lock_is_a_no_op_on_sqlite() -> None:
    """On SQLite, advisory_xact_lock issues no SQL statement."""
    db = DatabaseSession(DatabaseConfig(backend="sqlite", path=":memory:"))
    await db.connect()
    try:
        async with db.transaction() as session:
            statements: list[str] = []

            def _record(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
                statements.append(statement)

            sync_engine = db.engine.sync_engine
            event.listen(sync_engine, "before_cursor_execute", _record)
            try:
                await advisory_xact_lock(session, key=advisory_lock_key("tests.sqlite_xact"))
                await advisory_xact_lock(session, hashtext_name="tests.sqlite_xact")
            finally:
                event.remove(sync_engine, "before_cursor_execute", _record)

            assert statements == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_try_advisory_lock_is_an_in_process_lock_on_sqlite() -> None:
    """SQLite has no advisory locks: the same key is held in-process, others are independent."""
    db = DatabaseSession(DatabaseConfig(backend="sqlite", path=":memory:"))
    await db.connect()
    try:
        key = advisory_lock_key("tests.sqlite_in_process")
        async with db.try_advisory_lock(key) as first:
            assert first is True
            async with db.try_advisory_lock(key) as second:
                assert second is False
            async with db.try_advisory_lock(advisory_lock_key("tests.other")) as other:
                assert other is True
        # The holder leaving frees it; a loser leaving did not free it early.
        async with db.try_advisory_lock(key) as again:
            assert again is True
    finally:
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [{}, {"key": 1, "hashtext_name": "x"}], ids=["neither", "both"])
async def test_try_advisory_lock_requires_exactly_one_of_key_or_hashtext_name(
    kwargs: dict[str, object],
) -> None:
    db = DatabaseSession(DatabaseConfig(backend="sqlite", path=":memory:"))
    await db.connect()
    try:
        with pytest.raises(ValueError, match="exactly one of key or hashtext_name"):
            async with db.try_advisory_lock(**kwargs):  # type: ignore[arg-type]
                pass
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_try_advisory_lock_by_name_is_an_in_process_lock_on_sqlite() -> None:
    db = DatabaseSession(DatabaseConfig(backend="sqlite", path=":memory:"))
    await db.connect()
    try:
        async with (
            db.try_advisory_lock(hashtext_name="tests.sqlite_by_name") as first,
            db.try_advisory_lock(hashtext_name="tests.sqlite_by_name") as second,
        ):
            assert first is True
            assert second is False
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_process_lock_waits_for_a_try_lock_holder_and_runs_waiters_in_order() -> None:
    """A writer waits for the holder (the refresh), and several writers go first come first."""
    db = DatabaseSession(DatabaseConfig(backend="sqlite", path=":memory:"))
    await db.connect()
    order: list[str] = []

    async def writer(label: str) -> None:
        async with db.process_lock(hashtext_name="tests.cred"):
            order.append(label)

    try:
        async with db.try_advisory_lock(hashtext_name="tests.cred") as held:
            assert held is True
            first = asyncio.create_task(writer("first"))
            second = asyncio.create_task(writer("second"))
            await asyncio.sleep(0.05)
            assert order == []  # both wait while the refresh holds the lock
            # While writers queue, a poller is still turned away rather than queued.
            async with db.try_advisory_lock(hashtext_name="tests.cred") as polled:
                assert polled is False
        await asyncio.wait_for(asyncio.gather(first, second), timeout=2)
        assert order == ["first", "second"]
        # A different credential never waits.
        async with db.process_lock(hashtext_name="tests.other"):
            pass
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a_cancelled_process_lock_waiter_leaves_the_lock_usable() -> None:
    db = DatabaseSession(DatabaseConfig(backend="sqlite", path=":memory:"))
    await db.connect()

    async def writer() -> None:
        async with db.process_lock(hashtext_name="tests.cancel"):
            pass

    try:
        async with db.try_advisory_lock(hashtext_name="tests.cancel") as held:
            assert held is True
            waiting = asyncio.create_task(writer())
            await asyncio.sleep(0.02)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
        async with db.try_advisory_lock(hashtext_name="tests.cancel") as again:
            assert again is True  # nothing was left held by the cancelled waiter
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_process_lock_and_try_lock_share_one_name_space_on_sqlite() -> None:
    db = DatabaseSession(DatabaseConfig(backend="sqlite", path=":memory:"))
    await db.connect()
    try:
        async with (
            db.process_lock(hashtext_name="tests.once"),
            db.try_advisory_lock(hashtext_name="tests.once") as held,
        ):
            assert held is False
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_sqlite_sessions_on_one_file_share_their_locks(tmp_path: Path) -> None:
    """Two sessions over one file (the broker's and the control plane's) exclude each other;
    in-memory databases are private, so they never do."""
    config = DatabaseConfig(backend="sqlite", path=str(tmp_path / "shared.db"))
    first, second = DatabaseSession(config), DatabaseSession(config)
    other_file = DatabaseSession(DatabaseConfig(backend="sqlite", path=str(tmp_path / "o.db")))
    mem_a = DatabaseSession(DatabaseConfig(backend="sqlite", path=":memory:"))
    mem_b = DatabaseSession(DatabaseConfig(backend="sqlite", path=":memory:"))
    async with first.try_advisory_lock(hashtext_name="tests.shared") as held:
        assert held is True
        async with second.try_advisory_lock(hashtext_name="tests.shared") as blocked:
            assert blocked is False
        async with other_file.try_advisory_lock(hashtext_name="tests.shared") as elsewhere:
            assert elsewhere is True
    async with (
        mem_a.try_advisory_lock(hashtext_name="tests.shared") as a,
        mem_b.try_advisory_lock(hashtext_name="tests.shared") as b,
    ):
        assert a is True and b is True

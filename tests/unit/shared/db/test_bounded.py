"""``transaction_within_deadline``: write transactions that end at the request deadline."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from jentic_one.shared.config import DatabaseConfig
from jentic_one.shared.db import DatabaseSession
from jentic_one.shared.db.bounded import transaction_within_deadline
from jentic_one.shared.db.errors import DatabaseUnavailableError
from jentic_one.shared.deadline import RequestDeadlineExpiredError, bind_request_deadline


@pytest.fixture()
async def db(tmp_path: Path) -> AsyncGenerator[DatabaseSession, None]:
    """A file database with a ``busy_timeout`` far longer than any deadline used here."""
    database = DatabaseSession(
        DatabaseConfig(backend="sqlite", path=str(tmp_path / "t.db"), busy_timeout_ms=1000)
    )
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


async def _hold_write_lock(
    db: DatabaseSession, *, locked: asyncio.Event, release: asyncio.Event
) -> None:
    async with db.transaction():
        locked.set()
        await release.wait()


@pytest.mark.asyncio
async def test_a_busy_database_ends_the_wait_at_the_deadline(db: DatabaseSession) -> None:
    locked, release = asyncio.Event(), asyncio.Event()
    holder = asyncio.create_task(_hold_write_lock(db, locked=locked, release=release))
    await locked.wait()
    try:
        started = time.monotonic()
        with bind_request_deadline(0.01), pytest.raises(RequestDeadlineExpiredError):
            async with transaction_within_deadline(db):
                pytest.fail("the transaction must not open while the database is busy")
        elapsed = time.monotonic() - started
    finally:
        release.set()
        await holder
    assert elapsed < 0.5


@pytest.mark.asyncio
async def test_a_busy_database_without_a_deadline_still_waits_for_the_configured_timeout(
    db: DatabaseSession,
) -> None:
    locked, release = asyncio.Event(), asyncio.Event()
    holder = asyncio.create_task(_hold_write_lock(db, locked=locked, release=release))
    await locked.wait()
    try:
        with pytest.raises(DatabaseUnavailableError):
            async with transaction_within_deadline(db):
                pytest.fail("the transaction must not open while the database is busy")
    finally:
        release.set()
        await holder


@pytest.mark.asyncio
async def test_a_free_database_commits_normally_inside_a_deadline(db: DatabaseSession) -> None:
    async with db.transaction() as session:
        await session.execute(text("CREATE TABLE t (v INTEGER)"))
    with bind_request_deadline(5):
        async with transaction_within_deadline(db) as session:
            await session.execute(text("INSERT INTO t (v) VALUES (1)"))
    async with db.session() as session:
        assert (await session.execute(text("SELECT COUNT(*) FROM t"))).scalar_one() == 1


@pytest.mark.asyncio
async def test_a_timeout_raised_by_the_body_is_not_mistaken_for_the_deadline(
    db: DatabaseSession,
) -> None:
    with bind_request_deadline(5), pytest.raises(TimeoutError):
        async with transaction_within_deadline(db):
            raise TimeoutError("the body's own timeout")


@pytest.mark.asyncio
async def test_a_body_that_outlasts_the_deadline_is_rolled_back(db: DatabaseSession) -> None:
    async with db.transaction() as session:
        await session.execute(text("CREATE TABLE t (v INTEGER)"))
    with bind_request_deadline(0.05), pytest.raises(RequestDeadlineExpiredError):
        async with transaction_within_deadline(db) as session:
            await session.execute(text("INSERT INTO t (v) VALUES (1)"))
            await asyncio.sleep(1)
    async with db.session() as session:
        assert (await session.execute(text("SELECT COUNT(*) FROM t"))).scalar_one() == 0


class _SlowCommitDatabase:
    """A transaction whose commit takes longer than the deadline has left."""

    def __init__(self, commit_s: float) -> None:
        self._commit_s = commit_s
        self.committed = False
        self.max_wait_s: float | None = None

    @asynccontextmanager
    async def transaction(self, *, max_wait_s: float | None = None) -> AsyncIterator[Any]:
        self.max_wait_s = max_wait_s
        yield object()
        await asyncio.sleep(self._commit_s)
        self.committed = True


@pytest.mark.asyncio
async def test_the_commit_is_never_cut_short_by_the_deadline() -> None:
    """A commit that runs past the deadline completes: it cannot be reported as unsent."""
    database = _SlowCommitDatabase(commit_s=0.1)
    with bind_request_deadline(0.02):
        async with transaction_within_deadline(database):
            pass
    assert database.committed is True
    assert database.max_wait_s is not None

"""Encryption access denials reach operators once per kind per window."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
import structlog.testing
import yaml
from sqlalchemy import Connection, Table, select
from sqlalchemy.schema import CreateTable

from jentic_one.admin.core.schema.events import Event
from jentic_one.shared.config import load_config
from jentic_one.shared.context import Context
from jentic_one.shared.crypto import EncryptionAccessDeniedError
from jentic_one.shared.crypto.backends import unregister_encryption_backend
from jentic_one.shared.crypto.denials import AccessDenial, AccessDeniedReporter
from jentic_one.shared.models.events import EventSeverity, EventType
from jentic_one.testing import FakeBackendBehaviour, register_fake_encryption_backend
from jentic_one.testing.encryption import FAKE_BACKEND, sample_context

_KEY = "vF7VWq2NJLr+uGDBFy9boIXfSJJIzqnTSF7iDDMKR5U="  # pragma: allowlist secret


def _denied(purpose: str = "credential.secret", operation: str = "decrypt") -> Any:
    return EncryptionAccessDeniedError(
        "denied", backend="aws-kms", key_id="kms-1", purpose=purpose, operation=operation
    )


class _Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_the_first_denial_of_each_kind_per_window_is_reported() -> None:
    clock = _Clock()
    seen: list[AccessDenial] = []
    reporter = AccessDeniedReporter(seen.append, surface="broker", window_s=300, clock=clock)

    for _ in range(5):
        reporter(_denied())
    reporter(_denied(purpose="credential.oauth_token"))
    reporter(_denied(operation="prepare"))
    assert [(d.purpose, d.operation) for d in seen] == [
        ("credential.secret", "decrypt"),
        ("credential.oauth_token", "decrypt"),
        ("credential.secret", "prepare"),
    ]
    clock.now += 299
    reporter(_denied())
    assert len(seen) == 3
    clock.now += 1
    reporter(_denied())
    assert len(seen) == 4  # a new window reports again


def test_a_denial_names_the_grant_and_never_key_material() -> None:
    denial = AccessDenial(
        backend="aws-kms",
        key_label="kms-1",
        purpose="credential.oauth_token",
        surface="broker",
        operation="decrypt",
    )
    assert denial.summary() == (
        "Encryption backend 'aws-kms' denied decrypt for credential.oauth_token on key "
        "kms-1 (broker): an operator must restore access"
    )
    assert denial.as_data() == {
        "backend": "aws-kms",
        "key_label": "kms-1",
        "purpose": "credential.oauth_token",
        "surface": "broker",
        "operation": "decrypt",
    }


def _config(tmp_path: Path, base: dict[str, Any], backend: str = "local") -> Any:
    cfg = {
        **base,
        "credentials": {
            "encryption": {
                "backend": backend,
                "active_id": "v1",
                "entries": [{"id": "v1", "material": _KEY}],
            }
        },
    }
    path = tmp_path / "cfg.yaml"
    path.write_text(yaml.dump(cfg))
    return load_config(path)


@pytest.fixture
def denying_backend() -> Iterator[FakeBackendBehaviour]:
    behaviour = FakeBackendBehaviour()
    register_fake_encryption_backend(behaviour)
    try:
        yield behaviour
    finally:
        unregister_encryption_backend(FAKE_BACKEND)


async def test_backend_denials_reach_the_context_reporter(
    tmp_path: Path,
    sample_config_dict: dict[str, Any],
    denying_backend: FakeBackendBehaviour,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = Context(
        _config(tmp_path, sample_config_dict, FAKE_BACKEND),
        allowed_dbs=set(),
        surfaces=frozenset({"broker"}),
    )
    reported: list[EncryptionAccessDeniedError] = []
    monkeypatch.setattr(ctx, "report_access_denied", reported.append)
    async with ctx:
        denying_backend.fail_with = _denied
        for _ in range(3):
            with pytest.raises(EncryptionAccessDeniedError):
                await ctx.encryption.decrypt("v1:x", context=sample_context())
    assert len(reported) == 3  # every denial; the context deduplicates


def _create_events_table(sync_conn: Connection) -> None:
    """The real ``events`` table on SQLite, minus its Postgres-only server defaults.

    The repository mints ids and sets every column it writes, so the defaults
    are never needed. They are restored afterwards so the shared model is untouched.
    """
    table = cast(Table, Event.__table__)
    saved = {col: col.server_default for col in table.columns}
    for col in table.columns:
        col.server_default = None
    try:
        sync_conn.execute(CreateTable(table, if_not_exists=True))
    finally:
        for col, default in saved.items():
            col.server_default = default


def _admin_context(tmp_path: Path, base: dict[str, Any]) -> Context:
    sqlite = {"backend": "sqlite", "path": str(tmp_path / "admin.db")}
    config = _config(
        tmp_path, {**base, "databases": {"registry": sqlite, "admin": sqlite, "control": sqlite}}
    )
    return Context(config, allowed_dbs={"admin"}, surfaces=frozenset({"control", "broker"}))


async def test_the_context_writes_one_requires_action_event_per_kind(
    tmp_path: Path, sample_config_dict: dict[str, Any]
) -> None:
    async with _admin_context(tmp_path, sample_config_dict) as ctx:
        async with ctx.admin_db.engine.begin() as conn:
            await conn.run_sync(_create_events_table)

        for _ in range(10):
            ctx.report_access_denied(_denied())
        ctx.report_access_denied(_denied(purpose="credential.oauth_token"))
        await asyncio.gather(*list(ctx._background_tasks))

        async with ctx.admin_db.transaction() as session:
            rows = (await session.execute(select(Event).order_by(Event.created_at))).scalars().all()
    assert len(rows) == 2
    assert {row.data["purpose"] for row in rows} == {
        "credential.secret",
        "credential.oauth_token",
    }
    row = next(r for r in rows if r.data["purpose"] == "credential.secret")
    assert row.type == EventType.ENCRYPTION_ACCESS_DENIED
    assert row.severity == EventSeverity.ERROR
    assert row.requires_action is True
    assert row.created_by is None  # an operator alert, owned by no user
    assert row.data == {
        "backend": "aws-kms",
        "key_label": "kms-1",
        "purpose": "credential.secret",
        "surface": "broker,control",
        "operation": "decrypt",
    }


async def test_a_process_without_the_admin_database_writes_no_event(
    tmp_path: Path, sample_config_dict: dict[str, Any]
) -> None:
    ctx = Context(_config(tmp_path, sample_config_dict), allowed_dbs={"control"})
    ctx.report_access_denied(_denied())
    assert not ctx._background_tasks


async def test_a_failed_event_write_is_logged_not_raised(
    tmp_path: Path, sample_config_dict: dict[str, Any]
) -> None:
    # No events table: the insert fails, and the failure stays in the log.
    async with _admin_context(tmp_path, sample_config_dict) as ctx:
        with structlog.testing.capture_logs() as logs:
            ctx.report_access_denied(_denied())
            await asyncio.gather(*list(ctx._background_tasks))
    assert [entry["event"] for entry in logs] == ["encryption_access_denied_event_failed"]

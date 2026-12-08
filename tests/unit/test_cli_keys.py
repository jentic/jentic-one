"""``jentic_one keys`` end to end against real SQLite databases.

Config loading is patched to point at a seeded pair of SQLite files; the
Context, the local keyset (or the fake backend), rotation, verification and the
audit row all run for real.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from jentic_one import __main__ as cli
from jentic_one.shared.config import (
    AppConfig,
    CredentialsConfig,
    DatabaseConfig,
    DatabasesConfig,
    EncryptionConfig,
    EncryptionKey,
)
from jentic_one.shared.crypto.backends import unregister_encryption_backend
from jentic_one.shared.crypto.errors import (
    EncryptionAccessDeniedError,
    EncryptionUnavailableError,
)
from jentic_one.testing.encryption import (
    FAKE_BACKEND,
    FakeBackendBehaviour,
    register_fake_encryption_backend,
)
from tests.unit.shared.crypto.test_encryption import _make_key
from tests.unit.test_cli_rotate_keys import _SEEDED_VALUES, _seed


def _config(tmp_path: Path, encryption: EncryptionConfig) -> AppConfig:
    return AppConfig(
        databases=DatabasesConfig(
            admin=DatabaseConfig(backend="sqlite", path=str(tmp_path / "admin.db")),
            control=DatabaseConfig(backend="sqlite", path=str(tmp_path / "control.db")),
            registry=DatabaseConfig(backend="sqlite", path=str(tmp_path / "registry.db")),
        ),
        credentials=CredentialsConfig(encryption=encryption),
    )


def _keys(config: AppConfig, *argv: str) -> int:
    with (
        patch.object(cli, "load_config", return_value=config),
        patch.object(cli, "configure_logging"),
    ):
        return cli.main(["keys", *argv])


def _dump(tmp_path: Path) -> list[str]:
    """Every row of both databases, to prove a command wrote nothing."""
    lines: list[str] = []
    for name in ("control.db", "admin.db"):
        with sqlite3.connect(tmp_path / name) as conn:
            lines += list(conn.iterdump())
    return lines


def _audit_rows(tmp_path: Path) -> list[dict[str, Any]]:
    with sqlite3.connect(tmp_path / "admin.db") as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT action, target_type, target_id, actor_type, actor_id, origin, "
            "before, after FROM audit_entries ORDER BY occurred_at"
        ).fetchall()
    return [
        {**dict(row), "before": json.loads(row["before"]), "after": json.loads(row["after"])}
        for row in rows
    ]


@pytest.fixture()
def keyset(tmp_path: Path) -> tuple[EncryptionKey, EncryptionKey]:
    old_key, new_key = _make_key("v1"), _make_key("v2")
    asyncio.run(_seed(tmp_path, old_key))
    return old_key, new_key


@pytest.fixture()
def fake() -> Iterator[FakeBackendBehaviour]:
    behaviour = FakeBackendBehaviour()
    register_fake_encryption_backend(behaviour)
    try:
        yield behaviour
    finally:
        unregister_encryption_backend(FAKE_BACKEND)


def test_status_rotate_and_verify_retired(
    tmp_path: Path,
    keyset: tuple[EncryptionKey, EncryptionKey],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_key, new_key = keyset
    config = _config(tmp_path, EncryptionConfig(active_id="v2", entries=[old_key, new_key]))
    report = tmp_path / "report.json"

    assert _keys(config, "status", "--report", str(report)) == 0
    status = json.loads(report.read_text())
    assert status["inventory"]["counts_by_key_after"] == {"v1": _SEEDED_VALUES}
    assert status["inventory"]["remaining_values"] == _SEEDED_VALUES

    assert _keys(config, "verify-retired", "v1") == 1  # still referenced
    assert _keys(config, "rotate", "--dry-run") == 1  # would rewrite
    assert _audit_rows(tmp_path) == []  # dry runs record nothing

    monkeypatch.setenv("JENTIC_OPERATOR", "ops@example.com")
    args = ("rotate", "--batch-size", "1", "--max-batches", "2", "--report", str(report))
    assert _keys(config, *args) == 4  # partial
    assert json.loads(report.read_text())["partial"] is True
    assert _keys(config, "rotate", "--actor", "alice", "--max-rps", "1000") == 0

    partial, full = _audit_rows(tmp_path)
    assert partial["actor_id"] == "ops@example.com"
    assert partial["after"]["partial"] is True
    assert full == {
        "action": "rotate",
        "target_type": "encryption_key",
        "target_id": "v2",
        "actor_type": "system:cli",
        "actor_id": "alice",
        "origin": "cli",
        "before": {"counts_by_key": {"v1": _SEEDED_VALUES - 2, "v2": 2}},
        "after": {
            "counts_by_key": {"v2": _SEEDED_VALUES},
            "rotated_values": _SEEDED_VALUES - 2,
            "failures_by_kind": {},
            "verified": True,
            "partial": False,
            "aborted": False,
            "abort_cause": None,
            "backend": "local",
            "max_rps": 1000.0,
        },
    }

    assert _keys(config, "verify-retired", "v1") == 0
    assert _keys(config, "verify-retired", "v2") == 1  # the active key is never retired


def test_inspection_commands_write_nothing_and_never_prepare_a_write(
    tmp_path: Path,
    keyset: tuple[EncryptionKey, EncryptionKey],
    fake: FakeBackendBehaviour,
) -> None:
    old_key, new_key = keyset
    config = _config(
        tmp_path, EncryptionConfig(backend=FAKE_BACKEND, active_id="v2", entries=[old_key, new_key])
    )
    before = _dump(tmp_path)
    for argv in (("status",), ("rotate", "--dry-run"), ("verify-retired", "v1")):
        fake.calls.clear()
        _keys(config, *argv)
        assert "decrypt" in fake.calls
        assert not {"prepare_write", "encrypt", "reencrypt"} & set(fake.calls), argv
    assert _dump(tmp_path) == before


def test_a_key_that_is_not_ready_stops_the_command_before_it_scans(
    tmp_path: Path,
    keyset: tuple[EncryptionKey, EncryptionKey],
    fake: FakeBackendBehaviour,
    capsys: pytest.CaptureFixture[str],
) -> None:
    old_key, new_key = keyset
    fake.fail_with = lambda: EncryptionUnavailableError(
        "label kms-1 not ready", backend=FAKE_BACKEND, key_id="kms-1"
    )
    config = _config(
        tmp_path, EncryptionConfig(backend=FAKE_BACKEND, active_id="v2", entries=[old_key, new_key])
    )
    assert _keys(config, "rotate") == 3
    assert fake.calls == ["check"]
    assert "is not ready (encryption_unavailable)" in capsys.readouterr().err
    assert _audit_rows(tmp_path) == []  # nothing ran, so nothing to record


def test_a_backend_failure_mid_scan_stops_the_run_with_exit_3(
    tmp_path: Path,
    keyset: tuple[EncryptionKey, EncryptionKey],
    fake: FakeBackendBehaviour,
) -> None:
    old_key, new_key = keyset
    fake.fail_with = lambda: EncryptionAccessDeniedError(
        "denied",
        backend=FAKE_BACKEND,
        key_id="kms-1",
        purpose="credential.secret",
        operation="decrypt",
    )
    fake.fail_on = frozenset({"decrypt"})
    config = _config(
        tmp_path, EncryptionConfig(backend=FAKE_BACKEND, active_id="v2", entries=[old_key, new_key])
    )
    report = tmp_path / "report.json"
    assert _keys(config, "rotate", "--report", str(report)) == 3
    assert fake.calls.count("decrypt") == 1  # one backend error, then stop
    document = json.loads(report.read_text())
    assert document["aborted"] is True
    assert document["abort_cause"]["purpose"] == "credential.secret"
    [row] = _audit_rows(tmp_path)  # an aborted run is still recorded
    assert row["after"]["aborted"] is True


def test_a_failed_audit_write_fails_the_command(
    tmp_path: Path,
    keyset: tuple[EncryptionKey, EncryptionKey],
    capsys: pytest.CaptureFixture[str],
) -> None:
    old_key, new_key = keyset
    with sqlite3.connect(tmp_path / "admin.db") as conn:
        conn.execute("DROP TABLE audit_entries")
    config = _config(tmp_path, EncryptionConfig(active_id="v2", entries=[old_key, new_key]))
    assert _keys(config, "rotate") == 1
    assert "audit row could not be written" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["rotate", "--max-rps", "0"],
        ["status", "--batch-size", "0"],
        ["rotate", "--max-batches", "0"],
        ["rotate", "--dry-run", "--max-batches", "2"],
        ["verify-retired"],
        [],
    ],
)
def test_rejects_invalid_options(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["keys", *argv])
    assert exc.value.code == 2


def test_rotate_encryption_keys_still_works_and_says_it_is_deprecated(
    tmp_path: Path,
    keyset: tuple[EncryptionKey, EncryptionKey],
    capsys: pytest.CaptureFixture[str],
) -> None:
    old_key, new_key = keyset
    config = _config(tmp_path, EncryptionConfig(active_id="v2", entries=[old_key, new_key]))
    with (
        patch.object(cli, "load_config", return_value=config),
        patch.object(cli, "configure_logging"),
    ):
        assert cli.main(["rotate-encryption-keys", "--retire", "v1"]) == 0
    assert "`rotate-encryption-keys` is deprecated" in capsys.readouterr().err
    assert _audit_rows(tmp_path) == []  # the alias keeps its old behaviour: no audit row

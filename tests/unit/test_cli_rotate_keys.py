"""``jentic_one rotate-encryption-keys`` end to end against real SQLite databases.

Config loading is patched to point at a seeded pair of SQLite files; everything
else (Context, the local keyset, rotation and verification) runs for real.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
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
from jentic_one.shared.crypto import LocalEncryptionService
from jentic_one.shared.crypto.backends import unregister_encryption_backend
from jentic_one.shared.crypto.errors import EncryptionUnavailableError
from jentic_one.testing.encryption import (
    FAKE_BACKEND,
    FakeBackendBehaviour,
    register_fake_encryption_backend,
)
from tests.unit.shared.crypto.test_encryption import (
    _make_key,
    _make_sqlite_dbs,
    _seed_all_encrypted_families,
)

_SEEDED_VALUES = 14


async def _seed(tmp_path: Path, old_key: EncryptionKey) -> None:
    control_db, admin_db = await _make_sqlite_dbs(tmp_path)
    try:
        v1 = LocalEncryptionService(EncryptionConfig(active_id="v1", entries=[old_key]))
        await _seed_all_encrypted_families(control_db, admin_db, v1)
    finally:
        await control_db.close()
        await admin_db.close()


def _config(tmp_path: Path, encryption: EncryptionConfig) -> AppConfig:
    return AppConfig(
        databases=DatabasesConfig(
            admin=DatabaseConfig(backend="sqlite", path=str(tmp_path / "admin.db")),
            control=DatabaseConfig(backend="sqlite", path=str(tmp_path / "control.db")),
            registry=DatabaseConfig(backend="sqlite", path=str(tmp_path / "registry.db")),
        ),
        credentials=CredentialsConfig(encryption=encryption),
    )


def _run(config: AppConfig, *argv: str) -> int:
    with (
        patch.object(cli, "load_config", return_value=config),
        patch.object(cli, "configure_logging"),
    ):
        return cli.main(["rotate-encryption-keys", *argv])


@pytest.fixture()
def keys() -> tuple[EncryptionKey, EncryptionKey]:
    return _make_key("v1"), _make_key("v2")


def test_rotates_to_the_new_key_and_certifies_retirement(
    tmp_path: Path, keys: tuple[EncryptionKey, EncryptionKey]
) -> None:
    old_key, new_key = keys
    asyncio.run(_seed(tmp_path, old_key))
    config = _config(tmp_path, EncryptionConfig(active_id="v2", entries=[old_key, new_key]))
    report = tmp_path / "rotation.json"

    # Before rotating, a dry run fails verification and writes nothing.
    assert _run(config, "--dry-run", "--retire", "v1", "--report", str(report)) == 1
    dry = json.loads(report.read_text())
    assert dry["rotation"] is None
    assert dry["inventory"]["counts_by_key_after"] == {"v1": _SEEDED_VALUES}

    # A bounded run stops early and exits 1.
    assert _run(config, "--batch-size", "1", "--max-batches", "2", "--report", str(report)) == 1
    assert json.loads(report.read_text())["partial"] is True

    # A full run finishes the job and certifies that v1 can be removed.
    assert _run(config, "--retire", "v1", "--report", str(report)) == 0
    done = json.loads(report.read_text())
    assert done["verified"] is True
    assert done["inventory"]["counts_by_key_after"] == {"v2": _SEEDED_VALUES}

    # With v1 removed from the keyset, everything still verifies.
    config = _config(tmp_path, EncryptionConfig(active_id="v2", entries=[new_key]))
    assert _run(config, "--dry-run") == 0


def test_exits_2_without_a_keyset(
    tmp_path: Path, keys: tuple[EncryptionKey, EncryptionKey]
) -> None:
    asyncio.run(_seed(tmp_path, keys[0]))
    assert _run(_config(tmp_path, EncryptionConfig())) == 2


@pytest.mark.parametrize(
    "argv",
    [
        ["--batch-size", "0"],
        ["--max-batches", "0"],
        ["--dry-run", "--max-batches", "2"],
    ],
)
def test_rejects_invalid_options(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["rotate-encryption-keys", *argv])
    assert exc.value.code == 2


def test_a_backend_outage_exits_1_with_a_message(
    tmp_path: Path,
    keys: tuple[EncryptionKey, EncryptionKey],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A backend that fails its startup check is a clean error, not a traceback."""
    old_key, new_key = keys
    asyncio.run(_seed(tmp_path, old_key))
    register_fake_encryption_backend(
        FakeBackendBehaviour(
            fail_with=lambda: EncryptionUnavailableError("throttled", backend=FAKE_BACKEND)
        )
    )
    try:
        config = _config(
            tmp_path,
            EncryptionConfig(backend=FAKE_BACKEND, active_id="v2", entries=[old_key, new_key]),
        )
        assert _run(config) == 1
    finally:
        unregister_encryption_backend(FAKE_BACKEND)
    assert (
        "encryption backend 'test-fake' failed (encryption_unavailable)" in capsys.readouterr().err
    )

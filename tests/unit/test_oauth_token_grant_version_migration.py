"""Up/down test for the ``oauth_tokens.grant_version`` migration.

Pins revision ``f0a1b2c3d4e5`` against a real (SQLite) database: upgrade adds a
non-null column defaulting to 0 (so existing rows need no backfill), downgrade
removes exactly that column, and a re-upgrade restores it.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from jentic_one.migrations.run import downgrade, upgrade

_DB = "control"
_PARENT_REV = "e9f0a1b2c3d4"  # pragma: allowlist secret


def _columns(db_path: Path) -> dict[str, tuple[int, str | None]]:
    """Column name -> (notnull, default) for ``oauth_tokens``."""
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute("PRAGMA table_info(oauth_tokens)").fetchall()
    return {name: (notnull, default) for _cid, name, _type, notnull, default, _pk in rows}


def test_grant_version_upgrade_downgrade_roundtrip(sqlite_stack: Path) -> None:
    db_path = sqlite_stack / f"{_DB}.db"

    upgrade(_DB)
    columns = _columns(db_path)
    assert columns["grant_version"] == (1, "0")

    downgrade(_DB, _PARENT_REV)
    after_down = _columns(db_path)
    assert "grant_version" not in after_down
    # Neighbouring token columns survive the downgrade.
    assert {"encrypted_access_token", "encrypted_refresh_token", "revoked_at"} <= set(after_down)

    upgrade(_DB)
    assert "grant_version" in _columns(db_path)

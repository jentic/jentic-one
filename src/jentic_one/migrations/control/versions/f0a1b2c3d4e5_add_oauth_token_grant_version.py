"""add grant_version to oauth_tokens

A token refresh must save its result only if the grant it started from is
still the stored one. Comparing ciphertexts cannot tell a replaced grant (a
reconnect, another refresh) from a re-encryption of the same grant (a key
rotation), so the row carries an explicit version: set by every grant writer
(create, reconnect, refresh), never by key rotation.

Non-null default ``0`` so existing rows need no backfill.

Revision ID: f0a1b2c3d4e5
Revises: e9f0a1b2c3d4
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f0a1b2c3d4e5"  # pragma: allowlist secret
down_revision: str | None = "e9f0a1b2c3d4"  # pragma: allowlist secret
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "oauth_tokens",
        sa.Column("grant_version", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )


def downgrade() -> None:
    op.drop_column("oauth_tokens", "grant_version")

"""Repository for OAuthToken CRUD operations."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import and_, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from jentic_one.control.core.schema.oauth_tokens import OAuthToken
from jentic_one.shared.db.locks import advisory_xact_lock

ExpiryEventKind = Literal["expiring_soon", "expired"]

# Upper bound on IDs bound into one IN (...) clause, well under SQLite's and
# Postgres's host-parameter limits.
_ID_BATCH_SIZE = 500


class OAuthTokenRepository:
    """Data access layer for OAuthToken entities — flush-only, never commits."""

    @staticmethod
    async def acquire_refresh_lock(session: AsyncSession, credential_id: str) -> None:
        """Acquire the transaction-scoped lock that serialises a credential's grant.

        Held by the broker's single-flight refresh and by any control write
        that drops the grant, so the two never interleave. On PostgreSQL this
        is ``pg_advisory_xact_lock`` (released at commit/rollback). On SQLite
        it is a no-op: ``BEGIN IMMEDIATE`` orders the write transactions
        themselves, but nothing spans the time between a refresh reading the
        grant and writing it back. A refresh therefore saves through
        :meth:`update_tokens_if_unchanged`, which refuses to overwrite a grant
        that a reconnect replaced in between (it compares ``grant_version``).
        """
        await advisory_xact_lock(session, hashtext_name=credential_id)

    @staticmethod
    async def try_acquire_refresh_lock(session: AsyncSession, credential_id: str) -> bool:
        """Try to acquire the transaction-scoped grant lock without blocking.

        Returns ``True`` when the lock is acquired for this transaction and
        ``False`` when another transaction holds it. On PostgreSQL this runs
        ``pg_try_advisory_xact_lock(hashtext(:cid))``. On SQLite it returns
        ``True``: every write transaction opens with ``BEGIN IMMEDIATE``, which
        already serialises writers.
        """
        dialect = session.bind.dialect.name if session.bind else "sqlite"
        if dialect == "postgresql":
            result = await session.execute(
                text("SELECT pg_try_advisory_xact_lock(hashtext(:cid))"),
                {"cid": credential_id},
            )
            return bool(result.scalar_one())
        return True

    @staticmethod
    async def create(
        session: AsyncSession,
        *,
        credential_id: str,
        encrypted_access_token: str,
        encrypted_refresh_token: str | None = None,
        expires_at: datetime | None = None,
        scope: str | None = None,
        app_registration_id: str | None = None,
        platform_application_id: str | None = None,
        issued_to_user: str | None = None,
        created_by: str,
    ) -> OAuthToken:
        row = OAuthToken(
            credential_id=credential_id,
            encrypted_access_token=encrypted_access_token,
            encrypted_refresh_token=encrypted_refresh_token,
            expires_at=expires_at,
            scope=scope,
            app_registration_id=app_registration_id,
            platform_application_id=platform_application_id,
            issued_to_user=issued_to_user,
            created_by=created_by,
        )
        session.add(row)
        await session.flush()
        return row

    @staticmethod
    async def get_by_credential(session: AsyncSession, credential_id: str) -> OAuthToken | None:
        result = await session.execute(
            select(OAuthToken).where(OAuthToken.credential_id == credential_id)
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def get_by_credentials(
        session: AsyncSession, ids: Sequence[str]
    ) -> dict[str, OAuthToken]:
        """Batch-resolve credential IDs to their ``OAuthToken`` rows (missing ids omitted)."""
        if not ids:
            return {}
        tokens: dict[str, OAuthToken] = {}
        for i in range(0, len(ids), _ID_BATCH_SIZE):
            batch = list(ids[i : i + _ID_BATCH_SIZE])
            result = await session.execute(
                select(OAuthToken).where(OAuthToken.credential_id.in_(batch))
            )
            for row in result.scalars().all():
                tokens[row.credential_id] = row
        return tokens

    @staticmethod
    async def update_tokens(
        session: AsyncSession,
        credential_id: str,
        *,
        encrypted_access_token: str,
        encrypted_refresh_token: str | None = None,
        expires_at: datetime | None = None,
        scope: str | None = None,
    ) -> OAuthToken | None:
        """Merge refreshed token material onto the existing row (RFC 6749 §6).

        Omitted ``encrypted_refresh_token`` and ``scope`` keep their prior
        values. Intended for the broker refresh path only; reconnect writers
        must use :meth:`replace_grant`.
        """
        row = await OAuthTokenRepository.get_by_credential(session, credential_id)
        if row is None:
            return None
        row.encrypted_access_token = encrypted_access_token
        if encrypted_refresh_token is not None:
            row.encrypted_refresh_token = encrypted_refresh_token
        row.expires_at = expires_at
        if scope is not None:
            row.scope = scope
        # Fresh tokens supersede any past revocation: a re-connect over a
        # previously revoked row must yield a live token, not a permanently
        # revoked one (the derived `connected` flag reads `revoked_at`).
        row.revoked_at = None
        row.last_refreshed = datetime.now(UTC)
        row.grant_version += 1
        await session.flush()
        return row

    @staticmethod
    async def update_tokens_if_unchanged(
        session: AsyncSession,
        credential_id: str,
        *,
        expected_row_id: str,
        expected_grant_version: int,
        encrypted_access_token: str,
        encrypted_refresh_token: str | None = None,
        expires_at: datetime | None = None,
        scope: str | None = None,
    ) -> bool:
        """Merge refreshed tokens only while the row still holds the grant that was read.

        A compare-and-swap for the broker refresh path: the update applies when
        the row is the one the refresh started from (its ``id``, which is never
        reused), its ``grant_version`` is unchanged and the grant is not
        revoked, and bumps the version. The version changes when a reconnect or
        another refresh replaces the grant, but not when key rotation
        re-encrypts it, so a rotation overlapping a refresh does not cost the
        refresh its new tokens. The row id covers a grant that was deleted and
        created again meanwhile: the new row starts at version 0, so the
        version alone could match. Returns ``False`` when nothing
        matched: the grant was replaced or revoked, or the row is gone, and the
        caller must discard the refreshed tokens. Merge semantics otherwise
        match :meth:`update_tokens`.
        """
        values: dict[str, object] = {
            "encrypted_access_token": encrypted_access_token,
            "expires_at": expires_at,
            "revoked_at": None,
            "last_refreshed": datetime.now(UTC),
            "grant_version": OAuthToken.grant_version + 1,
        }
        if encrypted_refresh_token is not None:
            values["encrypted_refresh_token"] = encrypted_refresh_token
        if scope is not None:
            values["scope"] = scope
        result = await session.execute(
            update(OAuthToken)
            .where(
                OAuthToken.id == expected_row_id,
                OAuthToken.credential_id == credential_id,
                OAuthToken.grant_version == expected_grant_version,
                OAuthToken.revoked_at.is_(None),
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    @staticmethod
    async def replace_grant(
        session: AsyncSession,
        credential_id: str,
        *,
        encrypted_access_token: str,
        encrypted_refresh_token: str | None = None,
        expires_at: datetime | None = None,
        scope: str | None = None,
        app_registration_id: str | None = None,
    ) -> OAuthToken | None:
        """Replace the credential's grant unconditionally with a newly issued one.

        Sets every field as supplied (``None`` clears the column), clears
        ``revoked_at``, and stamps ``last_refreshed`` to now.
        """
        row = await OAuthTokenRepository.get_by_credential(session, credential_id)
        if row is None:
            return None
        row.encrypted_access_token = encrypted_access_token
        row.encrypted_refresh_token = encrypted_refresh_token
        row.expires_at = expires_at
        row.scope = scope
        row.app_registration_id = app_registration_id
        row.revoked_at = None
        row.last_refreshed = datetime.now(UTC)
        row.grant_version += 1
        await session.flush()
        return row

    @staticmethod
    async def delete_by_credential(session: AsyncSession, credential_id: str) -> bool:
        """Delete the credential's token row; ``True`` when one existed."""
        row = await OAuthTokenRepository.get_by_credential(session, credential_id)
        if row is None:
            return False
        await session.delete(row)
        await session.flush()
        return True

    @staticmethod
    async def mark_revoked(session: AsyncSession, credential_id: str) -> OAuthToken | None:
        row = await OAuthTokenRepository.get_by_credential(session, credential_id)
        if row is None:
            return None
        row.revoked_at = datetime.now(UTC)
        await session.flush()
        return row

    @staticmethod
    async def list_expiry_candidates(
        session: AsyncSession,
        *,
        now: datetime,
        window_end: datetime,
        limit: int = 100,
    ) -> list[OAuthToken]:
        """Return tokens needing a ``credential.expiring_soon``/``expired`` event.

        A token is a candidate when it is not revoked, has an ``expires_at``, and
        is in one of two un-marked states:

        - already past ``expires_at`` with no ``expired_event_at`` stamp, or
        - within the warning window (``now < expires_at <= window_end``) with no
          ``expiring_soon_event_at`` stamp.

        ``with_for_update(skip_locked=True)`` lets multiple worker replicas sweep
        concurrently without contending on the same rows (a no-op on SQLite).
        """
        expired = and_(
            OAuthToken.expires_at <= now,
            OAuthToken.expired_event_at.is_(None),
        )
        expiring_soon = and_(
            OAuthToken.expires_at > now,
            OAuthToken.expires_at <= window_end,
            OAuthToken.expiring_soon_event_at.is_(None),
        )
        stmt = (
            select(OAuthToken)
            .where(
                OAuthToken.revoked_at.is_(None),
                OAuthToken.expires_at.is_not(None),
                or_(expired, expiring_soon),
            )
            .order_by(OAuthToken.expires_at.asc())
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    async def mark_expiry_event_emitted(
        session: AsyncSession,
        token: OAuthToken,
        *,
        kind: ExpiryEventKind,
        at: datetime,
    ) -> None:
        """Stamp the dedup marker for the emitted expiry event ``kind``."""
        if kind == "expired":
            token.expired_event_at = at
        else:
            token.expiring_soon_event_at = at
        await session.flush()

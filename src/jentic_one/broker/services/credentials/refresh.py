"""Token refresh service — lazy single-flight refresh for OAuth2 credentials.

Expiry semantics: ``oauth_tokens.expires_at`` (and so
``ResolvedCredential.token_expires_at``) is the access token's true expiry as
the vendor reported it (``issued_at + expires_in``) — providers never
subtract a safety margin when they compute it. The provider's
``expiry_skew_seconds`` is applied exactly once, here, at comparison time: a
token is fresh while ``expires_at - skew > now``. A stored expiry that
already has the skew subtracted still compares safely — it refreshes up to
one skew earlier than needed, and that refresh rewrites it with the true
expiry.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import structlog

from jentic_one.broker.core.singleflight import SingleFlight, SingleFlightWaitTimeoutError
from jentic_one.broker.services.credentials.errors import (
    RefreshInvalidGrantError,
    RefreshTransientError,
    RefreshUndecryptableError,
)
from jentic_one.broker.services.credentials.resolver import ResolvedCredential
from jentic_one.control.core.schema.oauth_tokens import OAuthToken
from jentic_one.control.repos.oauth_token_repo import OAuthTokenRepository
from jentic_one.control.services.credentials.providers.base import (
    ProviderError,
    UnknownProviderError,
)
from jentic_one.control.services.credentials.providers.direct_oauth2 import InvalidGrantError
from jentic_one.control.services.credentials.providers.oauth2 import (
    parse_oauth_expires_in,
    true_oauth_expiry,
)
from jentic_one.control.services.credentials.schemas.provision import OAuthTokenView
from jentic_one.shared.context import Context
from jentic_one.shared.crypto import DecryptionError
from jentic_one.shared.crypto.contexts import (
    FIELD_ACCESS_TOKEN,
    FIELD_REFRESH_TOKEN,
    oauth_access_token_context,
    oauth_refresh_token_context,
)
from jentic_one.shared.crypto.oauth_tokens import prepare_oauth_token_write
from jentic_one.shared.crypto.service import PreparedWrite, backend_name
from jentic_one.shared.db.bounded import transaction_within_deadline
from jentic_one.shared.db.errors import DatabaseUnavailableError
from jentic_one.shared.deadline import (
    RequestDeadlineExpiredError,
    deadline_expired,
    ensure_not_expired,
    remaining_budget,
    within_deadline,
    within_encryption_deadline,
)
from jentic_one.shared.http.idp_client import IDP_DEADLINE_SECONDS
from jentic_one.shared.redaction import redact_value

_true_expiry = true_oauth_expiry

__all__ = [
    "TokenRefresher",
    "parse_oauth_expires_in",
    "true_oauth_expiry",
]

logger = structlog.get_logger(__name__)

_REFRESH_FLIGHTS: SingleFlight[str] = SingleFlight(max_in_flight=1024)

_DEFAULT_EXPIRY_SKEW_SECONDS = 60
#: How many times a waiter takes over a refresh whose leader ran out of time.
_MAX_LEADER_HANDOFFS = 3


def _is_fresh(expires_at: datetime | None, skew: timedelta, now: datetime) -> bool:
    """True when a token with true expiry ``expires_at`` is usable beyond ``skew``.

    The single place the skew is applied — see the module docstring.
    """
    return expires_at is None or expires_at - skew > now


class TokenRefresher:
    """Ensures an OAuth2 access token is fresh before injection.

    Implements single-flight refresh: in-process coalescing via
    :class:`SingleFlight` ahead of database connection checkout, paired with a
    per-credential non-blocking advisory lock loop on PostgreSQL (or
    ``BEGIN IMMEDIATE`` on SQLite) and a double-check under the lock.
    """

    def __init__(self, ctx: Context) -> None:
        self._ctx = ctx

    async def ensure_fresh(self, *, resolved: ResolvedCredential, caller: str) -> str:
        """Return a valid cleartext access token, refreshing if necessary."""
        skew = self._get_expiry_skew(resolved.provider)

        if self._is_valid(resolved, skew):
            return await self._decrypt_access(
                resolved.credential_id,
                resolved.encrypted_access_token,  # type: ignore[arg-type]
            )

        flight_key = f"{id(self._ctx)}:{resolved.credential_id}"
        # A caller that joins a refresh already in flight waits only as long as its own
        # request has left, then leaves; the shared refresh is untouched. The caller that
        # leads it is bounded step by step before the vendor send (reads, write key,
        # expiry check) and, once the send is out, runs to the end so the rotated grant
        # is always saved.
        # A caller whose leader gave up on *its own* deadline (before the vendor send)
        # still has time of its own, so it takes the refresh over instead of failing.
        # Bounded: each retry needs a different leader whose deadline also expired.
        for _ in range(_MAX_LEADER_HANDOFFS):
            try:
                return await _REFRESH_FLIGHTS.do(
                    flight_key,
                    lambda: self._refresh_with_lock(resolved, skew, caller),
                    wait_budget=remaining_budget,
                )
            except SingleFlightWaitTimeoutError:
                raise RequestDeadlineExpiredError(
                    "request deadline expired while waiting for a token refresh"
                ) from None
            except RequestDeadlineExpiredError:
                if deadline_expired():
                    raise
        raise RequestDeadlineExpiredError(
            "request deadline expired while waiting for a token refresh"
        )

    async def _decrypt_access(self, credential_id: str, blob: str) -> str:
        return await within_encryption_deadline(
            self._ctx.encryption.decrypt(blob, context=oauth_access_token_context(credential_id)),
            backend=backend_name(self._ctx.encryption),
        )

    def _get_expiry_skew(self, provider_name: str) -> timedelta:
        try:
            provider = self._ctx.providers.get(provider_name)
            skew_seconds = getattr(provider, "_expiry_skew_seconds", _DEFAULT_EXPIRY_SKEW_SECONDS)
        except UnknownProviderError:
            skew_seconds = _DEFAULT_EXPIRY_SKEW_SECONDS
        return timedelta(seconds=skew_seconds)

    @staticmethod
    def _is_valid(resolved: ResolvedCredential, skew: timedelta) -> bool:
        if resolved.encrypted_access_token is None:
            return False
        return _is_fresh(resolved.token_expires_at, skew, datetime.now(UTC))

    async def _refresh_with_lock(
        self, resolved: ResolvedCredential, skew: timedelta, caller: str
    ) -> str:
        """Take the grant lock, double-check freshness, and shield rotation.

        The lock is a session-level advisory lock on the credential
        (PostgreSQL), or, on SQLite, a named in-process lock shared by every
        session on the database file (there is one process per database). On
        PostgreSQL it is the same ``hashtext(credential_id)`` key the control
        surface's transaction lock uses; on SQLite the control writers take
        ``DatabaseSession.process_lock`` for the credential before opening their
        transaction. Either way a disconnect, reconnect or ``token_url`` move
        waits for a refresh in flight, and the other way round.

        No database transaction spans the refresh. The lock sits on its own
        autocommit connection while three things run in turn: a short
        transaction that reads the row, the encryption and vendor work (no
        transaction open), and a short transaction that writes the rotated
        tokens. Encryption backends can be slow, and on PostgreSQL a transaction
        left open across them idles in transaction.

        Every wait before the vendor send honours the request deadline: the lock
        connection, each lock attempt and the row read. The write after a vendor
        send does not, so a rotated grant is always saved.

        ``try_advisory_lock`` polls: it returns the pooled connection before each
        sleep, up to ``IDP_DEADLINE_SECONDS``.

        ``resolved`` is a snapshot read before the lock, so another holder may
        have refreshed — and rotated the refresh token — in the meantime. The
        row re-read under the lock is authoritative for both the freshness
        check and the refresh token sent to the vendor: replaying a
        rotated-out refresh token gets ``invalid_grant``, and providers that
        detect refresh-token reuse revoke the whole grant.

        A missing or revoked row under the lock means the grant is gone (a
        disconnect, or a ``token_url`` move to another origin, which takes this
        same lock to drop the row), so the credential must be reconnected. The
        snapshot's refresh token is never used in that case: it belongs to the
        old grant and may be bound to a different token endpoint. Only a
        provider that connects as an account reference
        (``ProviderRegistry.mints_from_account_ref``) mints with no row, from
        ``provider_account_ref``; on any other provider that column is just a
        display name and does not stand in for a grant.

        The rotate-and-persist step runs inside ``asyncio.shield`` on a child
        task created while the lock is held. If the outer caller is cancelled
        while the vendor call is in flight, the child task is still awaited
        before the lock is released so the rotated tokens are committed before
        unwinding, and ``CancelledError`` is re-raised afterwards.
        """
        loop = asyncio.get_running_loop()
        # The lock wait never outlasts the request that asked for the token.
        lock_budget = remaining_budget(IDP_DEADLINE_SECONDS)
        assert lock_budget is not None
        deadline = loop.time() + min(IDP_DEADLINE_SECONDS, lock_budget)
        attempt = 0

        while True:
            cancelled: asyncio.CancelledError | None = None
            async with AsyncExitStack() as stack:
                if await self._acquire_grant_lock(stack, resolved.credential_id):
                    row = await self._read_grant_row(resolved.credential_id)
                    plan = await self._plan_refresh(resolved, row, skew)
                    if isinstance(plan, str):
                        return plan
                    task = asyncio.create_task(
                        self._rotate_and_persist(
                            plan.resolved,
                            caller,
                            skew,
                            mints_without_row=plan.mints_without_row,
                            grant_row_id=plan.grant_row_id,
                            grant_version=plan.grant_version,
                        )
                    )
                    try:
                        while True:
                            try:
                                token = await asyncio.shield(task)
                                break
                            except asyncio.CancelledError as exc:
                                cancelled = exc
                    except BaseException:
                        if cancelled is not None:
                            raise cancelled from None
                        raise
                    break

            remaining = deadline - loop.time()
            if remaining <= 0:
                if deadline_expired():
                    raise RequestDeadlineExpiredError(
                        "request deadline expired while waiting for the refresh lock"
                    )
                raise RefreshTransientError(resolved.credential_id, "refresh_lock_timeout")
            delay = min(0.05 * (2**attempt), remaining)
            attempt += 1
            await asyncio.sleep(delay)

        if cancelled is not None:
            raise cancelled
        return token

    async def _acquire_grant_lock(
        self, stack: AsyncExitStack[bool | None], credential_id: str
    ) -> bool:
        """Try once to take the credential's grant lock; ``False`` when another holds it.

        Waiting for a connection and for the lock statement ends at the request
        deadline, as ``RequestDeadlineExpiredError``.
        """
        manager = self._ctx.control_db.try_advisory_lock(hashtext_name=credential_id)
        try:
            return await within_deadline(stack.enter_async_context(manager))
        except DatabaseUnavailableError as exc:
            _raise_if_deadline_expired(exc)
            raise

    async def _read_grant_row(self, credential_id: str) -> OAuthToken | None:
        """Read the credential's token row in a short transaction of its own.

        The transaction is closed (and its connection returned) before this
        returns, so nothing encrypted or decrypted runs inside it. Waiting for
        the database ends at the request deadline. On SQLite it also takes the
        write lock for an instant, so a database that cannot accept the rotated
        grant is found before the vendor is asked to rotate it.
        """
        async with transaction_within_deadline(self._ctx.control_db) as session:
            return await OAuthTokenRepository.get_by_credential(session, credential_id)

    async def _plan_refresh(
        self, resolved: ResolvedCredential, row: OAuthToken | None, skew: timedelta
    ) -> str | _RefreshPlan:
        """Decide, under the lock, whether to reuse a token or refresh.

        Returns a cleartext access token when a usable one already exists, else
        the plan for the refresh. Runs with no database transaction open.
        """
        has_account_ref = bool(resolved.provider_account_ref) and (
            self._ctx.providers.mints_from_account_ref(resolved.provider)
        )
        if row is None or row.revoked_at is not None:
            if not (row is None and has_account_ref):
                logger.warning(
                    "refresh_grant_missing",
                    credential_id=resolved.credential_id,
                    revoked=row is not None,
                )
                raise RefreshInvalidGrantError(resolved.credential_id)
            return _RefreshPlan(
                resolved.model_copy(
                    update={
                        "encrypted_access_token": None,
                        "encrypted_refresh_token": None,
                        "token_expires_at": None,
                    }
                ),
                mints_without_row=True,
            )

        now = datetime.now(UTC)
        if row.encrypted_access_token and _is_fresh(row.expires_at, skew, now):
            return await self._decrypt_access(resolved.credential_id, row.encrypted_access_token)
        # Every encryption draws a fresh nonce, so a ciphertext that
        # differs from the snapshot's means the row was rewritten after
        # the snapshot (another holder refreshed, or a reconnect
        # landed). That token is the newest the vendor issued; use it
        # until it actually expires rather than refreshing again inside
        # the skew window, which would burn another rotation (and loop
        # for tokens whose lifetime is shorter than the skew).
        if (
            row.encrypted_access_token
            and row.encrypted_access_token != resolved.encrypted_access_token
            and (row.expires_at is None or row.expires_at > now)
        ):
            return await self._decrypt_access(resolved.credential_id, row.encrypted_access_token)
        if not has_account_ref and (
            row.encrypted_refresh_token is None or not row.encrypted_refresh_token.strip()
        ):
            logger.warning(
                "refresh_grant_missing",
                credential_id=resolved.credential_id,
                revoked=False,
            )
            raise RefreshInvalidGrantError(resolved.credential_id)
        return _RefreshPlan(
            resolved.model_copy(
                update={
                    "encrypted_access_token": row.encrypted_access_token,
                    "encrypted_refresh_token": row.encrypted_refresh_token,
                    "token_expires_at": row.expires_at,
                }
            ),
            mints_without_row=False,
            grant_row_id=row.id,
            grant_version=row.grant_version,
        )

    async def _rotate_and_persist(
        self,
        resolved: ResolvedCredential,
        caller: str,
        skew: timedelta,
        *,
        mints_without_row: bool = False,
        grant_row_id: str = "",
        grant_version: int = 0,
    ) -> str:
        if mints_without_row:
            fresh_token = await self._do_refresh(resolved, caller)
            return fresh_token.access_token

        # Acquire the write key before the vendor call: a backend failure here
        # must not follow an irreversible refresh-token rotation.
        async with AsyncExitStack() as stack:
            prepared = await self._prepare_write_within_deadline(stack, resolved.credential_id)
            fresh_token = await self._do_refresh(resolved, caller)
            encrypted_access = prepared.seal(fresh_token.access_token, field=FIELD_ACCESS_TOKEN)
            encrypted_refresh = (
                prepared.seal(fresh_token.refresh_token, field=FIELD_REFRESH_TOKEN)
                if fresh_token.refresh_token
                else None
            )

        async def _write(session: Any) -> OAuthToken | _GrantGone | None:
            # Save only over the grant this refresh started from. The grant lock is
            # a no-op on SQLite, so a reconnect can commit while the vendor call is
            # in flight; its tokens must not be overwritten by ones issued for the
            # grant it replaced. The guard is the row's id and the grant's version,
            # not its ciphertext: a key rotation re-encrypts the same grant and must
            # not cost the refresh its new tokens, while a grant deleted and created
            # again is a new row. Returns the row that blocked the write, else None.
            saved = await OAuthTokenRepository.update_tokens_if_unchanged(
                session,
                resolved.credential_id,
                expected_row_id=grant_row_id,
                expected_grant_version=grant_version,
                encrypted_access_token=encrypted_access,
                encrypted_refresh_token=encrypted_refresh,
                expires_at=fresh_token.expires_at,
                scope=fresh_token.scope,
            )
            if saved:
                return None
            current = await OAuthTokenRepository.get_by_credential(session, resolved.credential_id)
            return current if current is not None else _GRANT_GONE

        # Past the vendor send, so not bounded by the request deadline: the rotated
        # grant must be saved. It is a short transaction of its own (the caller still
        # holds the grant lock), replayed on a transient failure; the write is
        # idempotent.
        blocking = await self._ctx.control_db.run_in_transaction(_write)
        if blocking is None:
            return fresh_token.access_token
        return await self._after_superseded(resolved, blocking, skew)

    async def _after_superseded(
        self, resolved: ResolvedCredential, current: OAuthToken | _GrantGone, skew: timedelta
    ) -> str:
        """Settle a refresh whose grant changed while the vendor call was in flight.

        The refreshed tokens are dropped: they were issued for the grant that
        was replaced, possibly for a different account. A newer stored token is
        used when it is still good; a grant that was revoked or deleted is
        reported as such; otherwise the caller is asked to retry.
        """
        if isinstance(current, _GrantGone):
            logger.error("refresh_token_row_missing", credential_id=resolved.credential_id)
            raise RefreshInvalidGrantError(resolved.credential_id)
        logger.warning("refresh_superseded", credential_id=resolved.credential_id)
        outcome = await self._plan_refresh(resolved, current, skew)
        if isinstance(outcome, str):
            return outcome
        raise RefreshTransientError(resolved.credential_id, "grant_replaced")

    async def _prepare_write_within_deadline(
        self, stack: AsyncExitStack[bool | None], credential_id: str
    ) -> PreparedWrite:
        """Acquire the write key, but not past the request's deadline.

        Only the key preparation is bounded. Once the vendor has been called the
        refresh runs to completion and seals locally (sealing does no I/O), so a
        rotated refresh token is never lost to a timeout. Both token writes (access
        and refresh, separate purposes) are prepared here.
        """
        manager = prepare_oauth_token_write(self._ctx.encryption, credential_id)
        return await within_encryption_deadline(
            stack.enter_async_context(manager), backend=backend_name(self._ctx.encryption)
        )

    async def _do_refresh(self, resolved: ResolvedCredential, caller: str) -> _RefreshOutcome:
        # Last stop before any provider work: an expired request sends nothing.
        ensure_not_expired()
        try:
            provider = self._ctx.providers.get(resolved.provider)
        except UnknownProviderError as exc:
            raise RefreshTransientError(
                resolved.credential_id, f"unknown provider: {resolved.provider}"
            ) from exc

        async def _decrypt_refresh_token() -> str:
            if (
                resolved.encrypted_refresh_token is None
                or not resolved.encrypted_refresh_token.strip()
            ):
                raise InvalidGrantError("No refresh token available")
            try:
                # Bounded here so every provider's refresh path honours the
                # request deadline before anything reaches the vendor.
                plaintext = await within_encryption_deadline(
                    self._ctx.encryption.decrypt(
                        resolved.encrypted_refresh_token,
                        context=oauth_refresh_token_context(resolved.credential_id),
                    ),
                    backend=backend_name(self._ctx.encryption),
                )
            except DecryptionError as exc:
                raise RefreshUndecryptableError(resolved.credential_id) from exc
            if not plaintext or not plaintext.strip():
                raise InvalidGrantError("No refresh token available")
            return plaintext

        token_view = OAuthTokenView(
            credential_id=resolved.credential_id,
            provider=resolved.provider,
            provider_account_ref=resolved.provider_account_ref,
            expires_at=resolved.token_expires_at,
            decrypt=_decrypt_refresh_token,
        )

        try:
            result = await provider.refresh(self._ctx, token=token_view)
            if not isinstance(result.access_token, str) or not result.access_token.strip():
                raise ProviderError("Provider refresh returned no access_token")
        except InvalidGrantError as exc:
            logger.warning(
                "refresh_invalid_grant",
                credential_id=resolved.credential_id,
                provider=resolved.provider,
            )
            raise RefreshInvalidGrantError(resolved.credential_id) from exc
        except (httpx.HTTPError, httpx.InvalidURL, ProviderError) as exc:
            # The exception text (httpx transport message, IdP error body) can
            # quote request material, so only its class reaches the caller; the
            # server-side log keeps a redacted copy for diagnosis. ``from None``
            # keeps the raw message out of any traceback rendered downstream.
            logger.warning(
                "refresh_transient_error",
                credential_id=resolved.credential_id,
                provider=resolved.provider,
                error_type=type(exc).__name__,
                error=redact_value(str(exc)),
            )
            raise RefreshTransientError(resolved.credential_id, type(exc).__name__) from None

        return _RefreshOutcome(
            access_token=result.access_token,
            refresh_token=result.refresh_token,
            expires_at=result.expires_at,
            scope=result.scope,
        )


class _GrantGone:
    """Marker: the token row no longer exists."""


_GRANT_GONE = _GrantGone()


class _RefreshPlan:
    """What to refresh, decided under the grant lock from the freshly read row."""

    __slots__ = ("grant_row_id", "grant_version", "mints_without_row", "resolved")

    def __init__(
        self,
        resolved: ResolvedCredential,
        *,
        mints_without_row: bool,
        grant_row_id: str = "",
        grant_version: int = 0,
    ) -> None:
        self.resolved = resolved
        self.mints_without_row = mints_without_row
        #: The stored grant's row id and version the refresh started from (the write's guard).
        self.grant_row_id = grant_row_id
        self.grant_version = grant_version


def _raise_if_deadline_expired(cause: BaseException) -> None:
    """Report a database wait that ran into the request deadline as that deadline."""
    if deadline_expired():
        raise RequestDeadlineExpiredError(
            "request deadline expired while waiting for the database"
        ) from cause


class _RefreshOutcome:
    """Internal value object for a successful refresh result."""

    __slots__ = ("access_token", "expires_at", "refresh_token", "scope")

    def __init__(
        self,
        *,
        access_token: str,
        refresh_token: str | None,
        expires_at: datetime | None,
        scope: str | None,
    ) -> None:
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.expires_at = expires_at
        self.scope = scope

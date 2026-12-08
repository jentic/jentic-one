"""Integration tests for ``TokenRefresher`` single-flight refresh (#1432).

Real control DB on both backends (``JENTIC_TEST_BACKEND``): the advisory-lock
path on Postgres, the in-process lock path on SQLite. Only the vendor's token
endpoint is faked — a ``DirectOAuth2Provider`` whose ``_post_token`` stands in
for a vendor that rotates the refresh token on every refresh and rejects a
rotated-out one with ``invalid_grant``, as GitHub/Google/Atlassian do.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete

from jentic_one.broker.services.credentials.errors import RefreshInvalidGrantError
from jentic_one.broker.services.credentials.refresh import TokenRefresher
from jentic_one.broker.services.credentials.resolver import (
    CredentialResolver,
    ResolvedCredential,
)
from jentic_one.control.core.schema.credentials import Credential
from jentic_one.control.core.schema.oauth_client_credentials import OAuthClientCredential
from jentic_one.control.core.schema.oauth_tokens import OAuthToken
from jentic_one.control.repos import OAuthTokenRepository
from jentic_one.control.services.credentials.providers.direct_oauth2 import (
    DirectOAuth2Provider,
    InvalidGrantError,
)
from jentic_one.control.services.credentials.providers.registry import ProviderRegistry
from jentic_one.control.services.credentials.schemas.credentials import CredentialUpdate
from jentic_one.control.services.credentials.service import CredentialService
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.config import (
    ControlEgressConfig,
    DirectOAuth2ProviderConfig,
    EgressConfig,
)
from jentic_one.shared.context import Context
from jentic_one.shared.crypto.contexts import (
    credential_client_secret_context,
    oauth_access_token_context,
    oauth_refresh_token_context,
)
from jentic_one.shared.db.session import DatabaseSession
from jentic_one.shared.models import StoredCredentialType
from jentic_one.shared.models.credentials import CredentialType
from jentic_one.shared.schemas import APIReference

pytestmark = pytest.mark.integration

_PROVIDER = "rotating_vendor"
_CRED_ID = "cred_refresh_1432"
_SKEW_S = 60
_API = APIReference(vendor="rotating", name="api", version="v1")


class _RotatingVendor(DirectOAuth2Provider):
    """Real provider refresh logic over a fake token endpoint that rotates."""

    name = _PROVIDER

    def __init__(self, *, expires_in: int, live_refresh_token: str) -> None:
        super().__init__(
            DirectOAuth2ProviderConfig(
                redirect_uri="https://app.example.com/cb", expiry_skew_seconds=_SKEW_S
            )
        )
        self.expires_in = expires_in
        self.live_refresh_token = live_refresh_token
        self.sent_refresh_tokens: list[str] = []
        self.sent_to: list[tuple[str, str]] = []
        self.sent_egress: list[EgressConfig | None] = []
        # When set, a refresh pauses after reading the locked token row and
        # before it reads the client material (token_url, secret).
        self.hold_before_client_read: asyncio.Event | None = None
        self.paused = asyncio.Event()
        self._generation = 0

    async def _resolve_client_material(
        self, ctx: Context, *, credential_id: str
    ) -> tuple[str, str, str]:
        if self.hold_before_client_read is not None:
            self.paused.set()
            await self.hold_before_client_read.wait()
        return await super()._resolve_client_material(ctx, credential_id=credential_id)

    async def _post_token(
        self, token_url: str, payload: dict[str, str], *, egress: EgressConfig | None
    ) -> dict[str, str]:
        sent = payload["refresh_token"]
        self.sent_refresh_tokens.append(sent)
        self.sent_to.append((token_url, sent))
        self.sent_egress.append(egress)
        # Widen the race window so concurrent callers queue on the lock.
        await asyncio.sleep(0.1)
        if sent != self.live_refresh_token:
            raise InvalidGrantError("refresh token reused")
        self._generation += 1
        self.live_refresh_token = f"rt-{self._generation}"
        return {
            "access_token": f"at-{self._generation}",
            "refresh_token": self.live_refresh_token,
            "expires_in": str(self.expires_in),
        }


@pytest.fixture()
async def clean_tokens(control_db: DatabaseSession) -> AsyncGenerator[None, None]:
    async def _truncate() -> None:
        async with control_db.session() as session:
            await session.execute(delete(OAuthToken))
            await session.execute(delete(OAuthClientCredential))
            await session.execute(delete(Credential))
            await session.commit()

    await _truncate()
    yield
    await _truncate()


def _install_vendor(
    ctx: Context, monkeypatch: pytest.MonkeyPatch, *, expires_in: int
) -> _RotatingVendor:
    vendor = _RotatingVendor(expires_in=expires_in, live_refresh_token="rt-0")
    monkeypatch.setattr(ctx, "_providers", ProviderRegistry({_PROVIDER: vendor}))
    return vendor


async def _seed(
    ctx: Context, *, access: str, refresh: str, provider_account_ref: str | None = None
) -> None:
    """Seed a credential whose access token expired five minutes ago."""
    async with ctx.control_db.transaction() as session:
        session.add(
            Credential(
                id=_CRED_ID,
                type=StoredCredentialType.OAUTH2_AUTHORIZATION_CODE,
                name="rotating-oauth",
                api_vendor=_API.vendor,
                api_name=_API.name,
                api_version=_API.version,
                provider=_PROVIDER,
                provider_account_ref=provider_account_ref,
            )
        )
        await session.flush()
        session.add(
            OAuthClientCredential(
                id=_CRED_ID,
                token_url="https://idp.example.com/token",
                client_id="client-1432",
                encrypted_client_secret=await ctx.encryption.encrypt(
                    "client-secret", context=credential_client_secret_context(_CRED_ID)
                ),
            )
        )
        session.add(
            OAuthToken(
                credential_id=_CRED_ID,
                encrypted_access_token=await ctx.encryption.encrypt(
                    access, context=oauth_access_token_context(_CRED_ID)
                ),
                encrypted_refresh_token=await ctx.encryption.encrypt(
                    refresh, context=oauth_refresh_token_context(_CRED_ID)
                ),
                expires_at=datetime.now(UTC) - timedelta(minutes=5),
            )
        )


async def _rotate(ctx: Context, *, access: str, refresh: str, expires_at: datetime) -> None:
    """Stand in for another replica completing a refresh after our snapshot."""
    async with ctx.control_db.transaction() as session:
        await OAuthTokenRepository.update_tokens(
            session,
            _CRED_ID,
            encrypted_access_token=await ctx.encryption.encrypt(
                access, context=oauth_access_token_context(_CRED_ID)
            ),
            encrypted_refresh_token=await ctx.encryption.encrypt(
                refresh, context=oauth_refresh_token_context(_CRED_ID)
            ),
            expires_at=expires_at,
        )


async def _snapshot(ctx: Context) -> ResolvedCredential:
    return await CredentialResolver(ctx).resolve(api=_API, caller="agent_1432")


async def _stored_refresh_token(ctx: Context) -> str:
    async with ctx.control_db.session() as session:
        row = await OAuthTokenRepository.get_by_credential(session, _CRED_ID)
    assert row is not None and row.encrypted_refresh_token is not None
    return await ctx.encryption.decrypt(
        row.encrypted_refresh_token, context=oauth_refresh_token_context(_CRED_ID)
    )


async def test_refresh_expired_token_rotates_and_persists(
    integration_context: Context, clean_tokens: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An expired token is refreshed once and the rotated grant is persisted."""
    ctx = integration_context
    vendor = _install_vendor(ctx, monkeypatch, expires_in=3600)
    await _seed(ctx, access="at-0", refresh="rt-0")

    token = await TokenRefresher(ctx).ensure_fresh(resolved=await _snapshot(ctx), caller="t")

    assert token == "at-1"
    assert vendor.sent_refresh_tokens == ["rt-0"]
    assert await _stored_refresh_token(ctx) == "rt-1"


async def test_broker_refresh_uses_this_process_control_egress(
    integration_context: Context, clean_tokens: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The broker's refresh posts under the policy from its own config's ``control.egress``.

    In a split deployment that is the broker surface's config, so the allowlist
    must be set there as well as on the control surface.
    """
    ctx = integration_context
    monkeypatch.setattr(ctx.config.broker.egress, "allowed_private_subnets", ["10.50.0.0/16"])
    monkeypatch.setattr(
        ctx.config.control,
        "egress",
        ControlEgressConfig(allowed_internal_domains=[".corp.internal"]),
    )
    vendor = _install_vendor(ctx, monkeypatch, expires_in=3600)
    await _seed(ctx, access="at-0", refresh="rt-0")

    await TokenRefresher(ctx).ensure_fresh(resolved=await _snapshot(ctx), caller="t")

    assert len(vendor.sent_egress) == 1
    egress = vendor.sent_egress[0]
    assert egress is not None
    assert (egress.allowed_private_subnets, egress.allowed_internal_domains) == (
        ["10.50.0.0/16"],
        [".corp.internal"],
    )


@pytest.mark.parametrize(
    ("rotated_expires_in_s", "expected_token", "expected_sent"),
    [
        # Rotated grant is itself expired: refresh with the locked row's token.
        (-3600, "at-1", ["rt-B"]),
        # Rotated grant is fresh: use it, no vendor call.
        (3600, "at-B", []),
        # Rotated grant is inside the skew window but live: another holder
        # just refreshed, so use it rather than burning another rotation.
        (_SKEW_S // 2, "at-B", []),
    ],
    ids=["rotated-expired", "rotated-fresh", "rotated-within-skew"],
)
async def test_refresh_after_concurrent_rotation_uses_locked_row(
    integration_context: Context,
    clean_tokens: None,
    monkeypatch: pytest.MonkeyPatch,
    rotated_expires_in_s: int,
    expected_token: str,
    expected_sent: list[str],
) -> None:
    """Pins #1432: the refresh must never replay the pre-lock snapshot's
    rotated-out refresh token — doing so gets ``invalid_grant`` and bricks
    the credential (or revokes the grant on reuse-detecting vendors)."""
    ctx = integration_context
    vendor = _install_vendor(ctx, monkeypatch, expires_in=3600)
    await _seed(ctx, access="at-A", refresh="rt-A")
    stale = await _snapshot(ctx)

    # Another replica rotates A -> B between our snapshot and our lock.
    await _rotate(
        ctx,
        access="at-B",
        refresh="rt-B",
        expires_at=datetime.now(UTC) + timedelta(seconds=rotated_expires_in_s),
    )
    vendor.live_refresh_token = "rt-B"

    token = await TokenRefresher(ctx).ensure_fresh(resolved=stale, caller="t")

    assert token == expected_token
    assert vendor.sent_refresh_tokens == expected_sent
    assert "rt-A" not in vendor.sent_refresh_tokens


async def test_short_lived_token_is_not_rerefreshed(
    integration_context: Context, clean_tokens: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pins #1432: the expiry skew is applied once, so a token whose
    ``expires_in`` is under twice the skew is still fresh right after its
    refresh instead of triggering another one on the next request."""
    ctx = integration_context
    vendor = _install_vendor(ctx, monkeypatch, expires_in=_SKEW_S + 5)
    await _seed(ctx, access="at-0", refresh="rt-0")

    before = datetime.now(UTC)
    first = await TokenRefresher(ctx).ensure_fresh(resolved=await _snapshot(ctx), caller="t")
    after = datetime.now(UTC)

    resolved = await _snapshot(ctx)
    assert resolved.token_expires_at is not None
    # Stored expiry is the vendor's true expiry, not pre-skewed.
    expires_in = timedelta(seconds=_SKEW_S + 5)
    assert before + expires_in <= resolved.token_expires_at <= after + expires_in

    second = await TokenRefresher(ctx).ensure_fresh(resolved=resolved, caller="t")

    assert first == second == "at-1"
    assert vendor.sent_refresh_tokens == ["rt-0"]


async def test_concurrent_refreshes_make_one_vendor_call(
    integration_context: Context, clean_tokens: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pins #1432: callers holding the same stale snapshot single-flight on
    the lock; waiters reuse the holder's token instead of replaying the
    rotated-out refresh token. ``expires_in`` under twice the skew is the
    case that exposes a double-applied skew."""
    ctx = integration_context
    vendor = _install_vendor(ctx, monkeypatch, expires_in=_SKEW_S + 50)
    await _seed(ctx, access="at-0", refresh="rt-0")
    stale = await _snapshot(ctx)

    async with asyncio.TaskGroup() as tg:
        tasks = [
            tg.create_task(TokenRefresher(ctx).ensure_fresh(resolved=stale, caller="t"))
            for _ in range(5)
        ]

    assert {t.result() for t in tasks} == {"at-1"}
    assert vendor.sent_refresh_tokens == ["rt-0"]
    assert await _stored_refresh_token(ctx) == "rt-1"


_OLD_TOKEN_URL = "https://idp.example.com/token"
_NEW_TOKEN_URL = "https://login.other.example.org/token"
_ADMIN = Identity(sub="admin_1425", permissions=["org:admin"])


async def _move_token_url(ctx: Context) -> None:
    """The cross-origin token_url PATCH (re-entering the client secret)."""
    await CredentialService(ctx).update(
        _CRED_ID,
        CredentialUpdate(
            type=CredentialType.OAUTH2,
            token_url=_NEW_TOKEN_URL,
            client_secret="client-secret-new",  # pragma: allowlist secret
        ),
        identity=_ADMIN,
    )


@pytest.mark.parametrize(
    "provider_account_ref", [None, "alice"], ids=["no-ref", "identity-echo-ref"]
)
async def test_refresh_after_token_url_move_needs_reconnect(
    integration_context: Context,
    clean_tokens: None,
    monkeypatch: pytest.MonkeyPatch,
    provider_account_ref: str | None,
) -> None:
    """Pins #1425: a snapshot taken before a cross-origin token_url move must
    not present its refresh token anywhere once the move has dropped the
    grant; the refresh fails as needs-reconnect without a vendor call. A
    connect-session finalise writes the identity-echo display name into
    ``provider_account_ref``; on a provider that keeps its grant in
    ``oauth_tokens`` that ref does not stand in for the dropped row."""
    ctx = integration_context
    vendor = _install_vendor(ctx, monkeypatch, expires_in=3600)
    await _seed(ctx, access="at-0", refresh="rt-0", provider_account_ref=provider_account_ref)
    stale = await _snapshot(ctx)

    await _move_token_url(ctx)

    with pytest.raises(RefreshInvalidGrantError):
        await TokenRefresher(ctx).ensure_fresh(resolved=stale, caller="t")
    with pytest.raises(RefreshInvalidGrantError):
        await TokenRefresher(ctx).ensure_fresh(resolved=await _snapshot(ctx), caller="t")
    assert vendor.sent_to == []


async def test_inflight_refresh_never_sends_old_token_to_new_origin(
    integration_context: Context, clean_tokens: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pins #1425: a refresh that already holds the lock and read the token
    row when the cross-origin PATCH arrives finishes against the stored
    origin; the PATCH waits for it, then drops the grant, and the next
    refresh needs a reconnect. The old refresh token never reaches the new
    origin."""
    ctx = integration_context
    vendor = _install_vendor(ctx, monkeypatch, expires_in=3600)
    await _seed(ctx, access="at-0", refresh="rt-0")
    stale = await _snapshot(ctx)
    release = asyncio.Event()
    vendor.hold_before_client_read = release

    async with asyncio.TaskGroup() as tg:
        refresh = tg.create_task(TokenRefresher(ctx).ensure_fresh(resolved=stale, caller="t"))
        try:
            await asyncio.wait_for(vendor.paused.wait(), timeout=5)
            move = tg.create_task(_move_token_url(ctx))
            # The PATCH is held behind the refresh until the refresh commits.
            await asyncio.sleep(0.3)
            assert not move.done()
        finally:
            # Always let the paused refresh finish, so a failed assertion above
            # ends the test instead of leaving the task group waiting on it.
            release.set()

    assert refresh.result() == "at-1"
    assert vendor.sent_to == [(_OLD_TOKEN_URL, "rt-0")]
    async with ctx.control_db.session() as session:
        assert await OAuthTokenRepository.get_by_credential(session, _CRED_ID) is None

    vendor.hold_before_client_read = None
    with pytest.raises(RefreshInvalidGrantError):
        await TokenRefresher(ctx).ensure_fresh(resolved=await _snapshot(ctx), caller="t")
    assert all(url == _OLD_TOKEN_URL for url, _ in vendor.sent_to)

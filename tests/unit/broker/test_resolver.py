"""Unit tests for broker credential resolver."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from jentic_one.broker.services.credentials.errors import (
    AmbiguousCredentialError,
    CredentialIdNotFoundError,
    CredentialNotProvisionedError,
)
from jentic_one.broker.services.credentials.resolver import CredentialResolver, ResolvedCredential
from jentic_one.shared.auth.actor_status import UserStatus
from jentic_one.shared.models.credentials import CredentialType, StoredCredentialType
from jentic_one.shared.schemas import APIReference

pytestmark = pytest.mark.usefixtures("load_material_spy")


def _make_credential(
    *,
    cred_id: str = "cred_abc",
    name: str = "default",
    type: str = "STATIC_BEARER_TOKEN",
    api_vendor: str = "stripe",
    api_name: str | None = "payments",
    api_version: str | None = "v1",
    active: bool = True,
    provider: str = "static",
    server_variables: dict[str, str] | None = None,
    created_by: str | None = "usr_cred_owner",
    managed_by_kind: str | None = None,
) -> MagicMock:
    cred = MagicMock()
    cred.id = cred_id
    cred.name = name
    cred.type = type
    cred.api_vendor = api_vendor
    cred.api_name = api_name
    cred.api_version = api_version
    cred.active = active
    cred.provider = provider
    cred.created_by = created_by
    cred.server_variables = server_variables
    cred.created_at = None
    cred.token_value_credential = None
    cred.customer_api_key = None
    cred.basic_credential = None
    cred.oauth_client_credential = None
    cred.oauth_token = None
    cred.sigv4_credential = None
    cred.provider_account_ref = None
    cred.managed_by_kind = managed_by_kind
    return cred


def _make_ctx_with_control_session(session_mock: AsyncMock) -> MagicMock:
    ctx = MagicMock()

    @asynccontextmanager
    async def _fake_session() -> AsyncGenerator[AsyncMock, None]:
        yield session_mock

    ctx.control_db.read_session = _fake_session
    return ctx


@pytest.mark.asyncio
async def test_resolve_bearer_token() -> None:
    cred = _make_credential()
    tvc = MagicMock()
    tvc.encrypted_token_value = "enc:token"
    cred.token_value_credential = tvc

    session = AsyncMock()
    ctx = _make_ctx_with_control_session(session)
    api = APIReference(vendor="stripe", name="payments", version="v1")

    with patch(
        "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
        new_callable=AsyncMock,
        return_value=[cred],
    ):
        resolver = CredentialResolver(ctx)
        result = await resolver.resolve(api=api, caller="caller_1")

    assert isinstance(result, ResolvedCredential)
    assert result.credential_id == "cred_abc"
    assert result.wire_type == CredentialType.BEARER_TOKEN
    assert result.encrypted_secret == "enc:token"


@pytest.mark.asyncio
async def test_resolve_api_key() -> None:
    cred = _make_credential(type="API_KEY")
    cak = MagicMock()
    cak.encrypted_key = "enc:key"
    cak.location = "header"
    cak.field_name = "X-Api-Key"
    cred.customer_api_key = cak

    session = AsyncMock()
    ctx = _make_ctx_with_control_session(session)
    api = APIReference(vendor="stripe", name="payments", version="v1")

    with patch(
        "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
        new_callable=AsyncMock,
        return_value=[cred],
    ):
        resolver = CredentialResolver(ctx)
        result = await resolver.resolve(api=api, caller="caller_1")

    assert result.wire_type == CredentialType.API_KEY
    assert result.encrypted_secret == "enc:key"
    assert result.location == "header"
    assert result.field_name == "X-Api-Key"


@pytest.mark.asyncio
async def test_resolve_basic() -> None:
    cred = _make_credential(type="BASIC_AUTH")
    bc = MagicMock()
    bc.username = "admin"
    bc.encrypted_password = "enc:pass"
    cred.basic_credential = bc

    session = AsyncMock()
    ctx = _make_ctx_with_control_session(session)
    api = APIReference(vendor="stripe", name="payments", version="v1")

    with patch(
        "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
        new_callable=AsyncMock,
        return_value=[cred],
    ):
        resolver = CredentialResolver(ctx)
        result = await resolver.resolve(api=api, caller="caller_1")

    assert result.wire_type == CredentialType.BASIC
    assert result.username == "admin"
    assert result.encrypted_password == "enc:pass"


@pytest.mark.asyncio
async def test_resolve_oauth2() -> None:
    cred = _make_credential(type="OAUTH2_CLIENT_CREDENTIALS")
    token = MagicMock()
    token.encrypted_access_token = "enc:at"
    token.encrypted_refresh_token = "enc:rt"
    token.expires_at = None
    cred.oauth_token = token
    cred.provider_account_ref = None

    session = AsyncMock()
    ctx = _make_ctx_with_control_session(session)
    api = APIReference(vendor="stripe", name="payments", version="v1")

    with patch(
        "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
        new_callable=AsyncMock,
        return_value=[cred],
    ):
        resolver = CredentialResolver(ctx)
        result = await resolver.resolve(api=api, caller="caller_1")

    assert result.wire_type == CredentialType.OAUTH2
    assert result.encrypted_access_token == "enc:at"
    assert result.stored_type == StoredCredentialType.OAUTH2_CLIENT_CREDENTIALS


@pytest.mark.asyncio
async def test_resolve_not_provisioned() -> None:
    session = AsyncMock()
    ctx = _make_ctx_with_control_session(session)
    api = APIReference(vendor="unknown", name="api", version="v1")

    with patch(
        "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
        new_callable=AsyncMock,
        return_value=[],
    ):
        resolver = CredentialResolver(ctx)
        with pytest.raises(CredentialNotProvisionedError):
            await resolver.resolve(api=api, caller="caller_1")


@pytest.mark.asyncio
async def test_resolve_ambiguous() -> None:
    cred1 = _make_credential(cred_id="cred_1")
    cred2 = _make_credential(cred_id="cred_2")

    session = AsyncMock()
    ctx = _make_ctx_with_control_session(session)
    api = APIReference(vendor="stripe", name="payments", version="v1")

    with patch(
        "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
        new_callable=AsyncMock,
        return_value=[cred1, cred2],
    ):
        resolver = CredentialResolver(ctx)
        with pytest.raises(AmbiguousCredentialError):
            await resolver.resolve(api=api, caller="caller_1")


@pytest.mark.asyncio
async def test_resolve_inactive_skipped() -> None:
    active_cred = _make_credential(cred_id="cred_active")
    tvc = MagicMock()
    tvc.encrypted_token_value = "enc:active"
    active_cred.token_value_credential = tvc

    inactive_cred = _make_credential(cred_id="cred_inactive", active=False)

    session = AsyncMock()
    ctx = _make_ctx_with_control_session(session)
    api = APIReference(vendor="stripe", name="payments", version="v1")

    with patch(
        "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
        new_callable=AsyncMock,
        return_value=[active_cred, inactive_cred],
    ):
        resolver = CredentialResolver(ctx)
        result = await resolver.resolve(api=api, caller="caller_1")

    assert result.credential_id == "cred_active"


@pytest.mark.asyncio
async def test_resolve_filters_by_name_and_version() -> None:
    cred_match = _make_credential(cred_id="cred_match", api_name="payments", api_version="v1")
    tvc = MagicMock()
    tvc.encrypted_token_value = "enc:match"
    cred_match.token_value_credential = tvc

    cred_other = _make_credential(cred_id="cred_other", api_name="billing", api_version="v2")

    session = AsyncMock()
    ctx = _make_ctx_with_control_session(session)
    api = APIReference(vendor="stripe", name="payments", version="v1")

    with patch(
        "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
        new_callable=AsyncMock,
        return_value=[cred_match, cred_other],
    ):
        resolver = CredentialResolver(ctx)
        result = await resolver.resolve(api=api, caller="caller_1")

    assert result.credential_id == "cred_match"


@pytest.mark.asyncio
async def test_resolve_null_version_credential_matches_concrete_version() -> None:
    """A credential with NULL api_version is a wildcard and matches a concrete
    resolved version (regression for #775).

    A credential — especially a no-auth one — isn't tied to a spec version, so
    api_version is NULL ("covers all versions"). The broker resolves the
    operation to a concrete version (e.g. "4.2.3"); the credential must still
    match. Before the fix the Python filter did `c.api_version == api.version`,
    so NULL never matched a concrete version and execute 424'd
    (credential_not_provisioned) despite a valid, bound no-auth credential.
    """
    cred = _make_credential(
        cred_id="cred_noauth",
        type="NO_AUTH",
        api_vendor="country-is",
        api_name="country-is",
        api_version=None,
    )

    session = AsyncMock()
    ctx = _make_ctx_with_control_session(session)
    api = APIReference(vendor="country-is", name="country-is", version="4.2.3")

    with patch(
        "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
        new_callable=AsyncMock,
        return_value=[cred],
    ):
        resolver = CredentialResolver(ctx)
        result = await resolver.resolve(api=api, caller="caller_1")

    assert result.credential_id == "cred_noauth"
    assert result.wire_type == CredentialType.NO_AUTH


@pytest.mark.asyncio
async def test_resolve_matches_non_slug_stored_name() -> None:
    """A credential stored with un-slugged name still matches the registry slug.

    Regression for #656: casing/format differences between the stored identity
    and the registry's normalized slug must not silently default-deny.
    """
    cred = _make_credential(api_vendor="stripe", api_name="Some_Name", api_version="v1")
    tvc = MagicMock()
    tvc.encrypted_token_value = "enc:token"
    cred.token_value_credential = tvc

    session = AsyncMock()
    ctx = _make_ctx_with_control_session(session)
    api = APIReference(vendor="stripe", name="some-name", version="v1")

    with patch(
        "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
        new_callable=AsyncMock,
        return_value=[cred],
    ):
        resolver = CredentialResolver(ctx)
        result = await resolver.resolve(api=api, caller="caller_1")

    assert result.credential_id == "cred_abc"
    assert result.encrypted_secret == "enc:token"


@pytest.mark.asyncio
async def test_resolve_matches_when_only_casing_differs() -> None:
    """A registry identity that differs only by casing resolves the credential."""
    cred = _make_credential(api_vendor="stripe", api_name="Payments", api_version="v1")
    tvc = MagicMock()
    tvc.encrypted_token_value = "enc:token"
    cred.token_value_credential = tvc

    session = AsyncMock()
    ctx = _make_ctx_with_control_session(session)
    api = APIReference(vendor="stripe", name="payments", version="v1")

    with patch(
        "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
        new_callable=AsyncMock,
        return_value=[cred],
    ):
        resolver = CredentialResolver(ctx)
        result = await resolver.resolve(api=api, caller="caller_1")

    assert result.credential_id == "cred_abc"


@pytest.mark.asyncio
async def test_resolve_vendor_scoped_wildcard_covers_concrete_op() -> None:
    """A vendor-scoped credential (NULL name/version) resolves for a concrete op (#775)."""
    cred = _make_credential(api_vendor="stripe", api_name=None, api_version=None)
    tvc = MagicMock()
    tvc.encrypted_token_value = "enc:wild"
    cred.token_value_credential = tvc

    ctx = _make_ctx_with_control_session(AsyncMock())
    api = APIReference(vendor="stripe", name="payments", version="v1")

    with patch(
        "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
        new_callable=AsyncMock,
        return_value=[cred],
    ):
        result = await CredentialResolver(ctx).resolve(api=api, caller="caller_1")

    assert result.credential_id == "cred_abc"
    assert result.encrypted_secret == "enc:wild"  # pragma: allowlist secret


@pytest.mark.asyncio
async def test_resolve_empty_string_stored_axis_covers_concrete_op() -> None:
    """A legacy '' name/version credential still resolves (canonicalized at read, #775)."""
    cred = _make_credential(api_vendor="stripe", api_name="", api_version="")
    tvc = MagicMock()
    tvc.encrypted_token_value = "enc:legacy"
    cred.token_value_credential = tvc

    ctx = _make_ctx_with_control_session(AsyncMock())
    api = APIReference(vendor="stripe", name="payments", version="v1")

    with patch(
        "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
        new_callable=AsyncMock,
        return_value=[cred],
    ):
        result = await CredentialResolver(ctx).resolve(api=api, caller="caller_1")

    assert result.credential_id == "cred_abc"


@pytest.mark.asyncio
async def test_resolve_wrong_version_does_not_cover() -> None:
    """A version-pinned credential does not cover a different version."""
    cred = _make_credential(api_vendor="stripe", api_name="payments", api_version="v2")

    ctx = _make_ctx_with_control_session(AsyncMock())
    api = APIReference(vendor="stripe", name="payments", version="v1")

    with (
        patch(
            "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
            new_callable=AsyncMock,
            return_value=[cred],
        ),
        pytest.raises(CredentialNotProvisionedError),
    ):
        await CredentialResolver(ctx).resolve(api=api, caller="caller_1")


@pytest.mark.asyncio
async def test_resolve_pin_wins_over_vendor_wildcard_no_ambiguity() -> None:
    """A vendor wildcard coexisting with a pinned credential → pin wins, no 409 (#775)."""
    wildcard = _make_credential(cred_id="cred_wild", api_name=None, api_version=None)
    pinned = _make_credential(cred_id="cred_pin", api_name="payments", api_version="v1")
    tvc = MagicMock()
    tvc.encrypted_token_value = "enc:pin"
    pinned.token_value_credential = tvc

    ctx = _make_ctx_with_control_session(AsyncMock())
    api = APIReference(vendor="stripe", name="payments", version="v1")

    with patch(
        "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
        new_callable=AsyncMock,
        return_value=[wildcard, pinned],
    ):
        result = await CredentialResolver(ctx).resolve(api=api, caller="caller_1")

    assert result.credential_id == "cred_pin"


@pytest.mark.asyncio
async def test_resolve_same_specificity_tie_is_ambiguous() -> None:
    """Two credentials at the same specificity remain a genuine 409."""
    a = _make_credential(cred_id="cred_a", api_name="payments", api_version="v1")
    b = _make_credential(cred_id="cred_b", api_name="payments", api_version="v1")

    ctx = _make_ctx_with_control_session(AsyncMock())
    api = APIReference(vendor="stripe", name="payments", version="v1")

    with (
        patch(
            "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
            new_callable=AsyncMock,
            return_value=[a, b],
        ),
        pytest.raises(AmbiguousCredentialError),
    ):
        await CredentialResolver(ctx).resolve(api=api, caller="caller_1")


@pytest.mark.asyncio
async def test_resolve_credential_name_selects_less_specific_covering() -> None:
    """An explicit credential_name may pick a covering-but-less-specific credential (N1).

    A vendor-wide wildcard and a name/version pin both cover the API. Naming the
    wildcard must resolve *it* — the name search runs over all covering
    credentials, before specificity narrowing — instead of raising
    CredentialNameNotFoundError because the pin out-ranked it.
    """
    wildcard = _make_credential(
        cred_id="cred_wild", name="shared-account", api_name=None, api_version=None
    )
    tvc = MagicMock()
    tvc.encrypted_token_value = "enc:wild"  # pragma: allowlist secret
    wildcard.token_value_credential = tvc
    pinned = _make_credential(
        cred_id="cred_pin", name="pinned-account", api_name="payments", api_version="v1"
    )

    ctx = _make_ctx_with_control_session(AsyncMock())
    api = APIReference(vendor="stripe", name="payments", version="v1")

    with patch(
        "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
        new_callable=AsyncMock,
        return_value=[wildcard, pinned],
    ):
        result = await CredentialResolver(ctx).resolve(
            api=api, caller="caller_1", credential_name="shared-account"
        )

    assert result.credential_id == "cred_wild"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored_type",
    [
        StoredCredentialType.STATIC_BEARER_TOKEN,
        StoredCredentialType.API_KEY,
        StoredCredentialType.BASIC_AUTH,
        StoredCredentialType.OAUTH2_AUTHORIZATION_CODE,
        StoredCredentialType.NO_AUTH,
        StoredCredentialType.AWS_SIGV4,
    ],
)
@pytest.mark.parametrize("owner", ["usr_cred_owner", None])
async def test_resolve_carries_credential_owner(
    stored_type: StoredCredentialType, owner: str | None
) -> None:
    """Every wire type carries the stored row's ``created_by`` as the credential
    owner, so use and health events can name it."""
    cred = _make_credential(type=stored_type.value, created_by=owner)
    ctx = _make_ctx_with_control_session(AsyncMock())
    api = APIReference(vendor="stripe", name="payments", version="v1")

    with patch(
        "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
        new_callable=AsyncMock,
        return_value=[cred],
    ):
        result = await CredentialResolver(ctx).resolve(api=api, caller="agent_1")

    assert result.stored_type == stored_type
    assert result.created_by == owner


@pytest.mark.asyncio
async def test_resolve_loads_material_for_the_winner_only(load_material_spy: AsyncMock) -> None:
    """Secret material is loaded for the single winning credential, never the others."""
    unbound = _make_credential(cred_id="cred_unbound", api_name="payments", api_version="v1")
    inactive = _make_credential(cred_id="cred_inactive", type="API_KEY", active=False)
    wildcard = _make_credential(cred_id="cred_wild", api_name=None, api_version=None)
    pinned = _make_credential(cred_id="cred_pin", api_name="payments", api_version="v1")

    ctx = _make_ctx_with_control_session(AsyncMock())
    api = APIReference(vendor="stripe", name="payments", version="v1")

    with patch(
        "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
        new_callable=AsyncMock,
        return_value=[unbound, inactive, wildcard, pinned],
    ):
        result = await CredentialResolver(ctx).resolve(
            api=api,
            caller="caller_1",
            allowed_credential_ids={"cred_inactive", "cred_wild", "cred_pin"},
        )

    assert result.credential_id == "cred_pin"
    load_material_spy.assert_awaited_once_with(ANY, [pinned])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("candidates", "error"),
    [
        ([_make_credential(api_version="v2")], CredentialNotProvisionedError),
        (
            [_make_credential(cred_id="cred_a"), _make_credential(cred_id="cred_b")],
            AmbiguousCredentialError,
        ),
    ],
    ids=["not-provisioned", "ambiguous"],
)
async def test_resolve_failure_loads_no_material(
    load_material_spy: AsyncMock, candidates: list[MagicMock], error: type[Exception]
) -> None:
    """A 404/409 resolution never asks for any credential's secret material."""
    ctx = _make_ctx_with_control_session(AsyncMock())
    api = APIReference(vendor="stripe", name="payments", version="v1")

    with (
        patch(
            "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
            new_callable=AsyncMock,
            return_value=candidates,
        ),
        pytest.raises(error),
    ):
        await CredentialResolver(ctx).resolve(api=api, caller="caller_1")

    load_material_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_skips_a_managed_credential() -> None:
    """A credential an extension manages is never a candidate for an agent call."""
    managed = _make_credential(cred_id="cred_managed", managed_by_kind="example_connection")
    plain = _make_credential(cred_id="cred_plain")
    session = AsyncMock()
    ctx = _make_ctx_with_control_session(session)
    api = APIReference(vendor="stripe", name="payments", version="v1")
    with patch(
        "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
        new_callable=AsyncMock,
        return_value=[managed, plain],
    ):
        resolved = await CredentialResolver(ctx).resolve(api=api, caller="agent_x")
        assert resolved.credential_id == "cred_plain"
        with pytest.raises(CredentialIdNotFoundError):
            await CredentialResolver(ctx).resolve(
                api=api, caller="agent_x", credential_id="cred_managed"
            )


@pytest.mark.parametrize(
    "creator_status",
    [
        UserStatus(active=False, session_generation=1, deleted=False),
        UserStatus(active=False, session_generation=1, deleted=True),
    ],
    ids=["disabled-creator", "deleted-creator"],
)
async def test_resolve_refuses_credential_created_by_inactive_user_when_admin_db_available(
    load_material_spy: AsyncMock, creator_status: UserStatus
) -> None:
    """Split-DB broker refuses active credentials whose human creator is disabled or deleted."""
    stale_cred = _make_credential(cred_id="cred_stale", created_by="usr_disabled")
    live_cred = _make_credential(cred_id="cred_live", created_by="usr_active")
    tvc = MagicMock()
    tvc.encrypted_token_value = "enc:live"
    live_cred.token_value_credential = tvc

    ctx = _make_ctx_with_control_session(AsyncMock())
    ctx.is_db_allowed.side_effect = lambda name: name == "admin"
    api = APIReference(vendor="stripe", name="payments", version="v1")

    async def fake_read_user_status(_admin_db: object, user_id: str) -> UserStatus:
        if user_id == "usr_disabled":
            return creator_status
        return UserStatus(active=True, session_generation=0, deleted=False)

    with (
        patch(
            "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
            new_callable=AsyncMock,
            return_value=[stale_cred],
        ),
        patch(
            "jentic_one.broker.services.credentials.resolver.read_user_status",
            side_effect=fake_read_user_status,
        ),
        pytest.raises(CredentialNotProvisionedError),
    ):
        await CredentialResolver(ctx).resolve(api=api, caller="caller_1")

    load_material_spy.assert_not_awaited()

    with (
        patch(
            "jentic_one.broker.services.credentials.resolver.CredentialRepository.list_by_vendor",
            new_callable=AsyncMock,
            return_value=[stale_cred, live_cred],
        ),
        patch(
            "jentic_one.broker.services.credentials.resolver.read_user_status",
            side_effect=fake_read_user_status,
        ),
    ):
        resolved = await CredentialResolver(ctx).resolve(api=api, caller="caller_1")

    assert resolved.credential_id == "cred_live"

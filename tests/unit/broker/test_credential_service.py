"""Unit tests for the broker ``CredentialService`` orchestrator (§02b).

Covers the credential-error → broker-domain-exception mapping (424/409/401/502)
and the 424 ``prompt_human`` agent directive (intent id, plus the open connect
session's ``provisioning_url`` when the agent has one),
plus the empty-result shortcut. The per-credential-type ``InjectedAuth`` mapping
itself lives in ``test_injection.py`` (``inject_auth``).
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from jentic_one.broker.core.errors import (
    AmbiguousCredentialMatchError,
    CredentialNeedsReconnectError,
    CredentialNotProvisionedError,
    CredentialRefreshTransientError,
    CredentialUndecryptableError,
)
from jentic_one.broker.services.credentials.errors import (
    AmbiguousCredentialError,
    RefreshInvalidGrantError,
    RefreshTransientError,
    RefreshUndecryptableError,
)
from jentic_one.broker.services.credentials.errors import (
    CredentialNotProvisionedError as ResolveNotProvisioned,
)
from jentic_one.broker.services.credentials.orchestrator import CredentialService
from jentic_one.broker.services.credentials.resolver import ResolvedCredential
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.broker.execution import ErrorOrigin
from jentic_one.shared.broker.protocols import ConnectableRegistration
from jentic_one.shared.config import (
    ConfigError,
    DatabaseConfig,
    VendorAuthConfig,
    VendorDeviceAuthorizationFlowConfig,
    VendorIdentityProbeConfig,
    VendorRegistryConfig,
)
from jentic_one.shared.crypto import DecryptionError
from jentic_one.shared.db import DatabaseSession
from jentic_one.shared.deadline import RequestDeadlineExpiredError, bind_request_deadline
from jentic_one.shared.models import ActorType
from jentic_one.shared.models.credentials import CredentialType, StoredCredentialType
from jentic_one.shared.models.events import EventSeverity

_IDENTITY = Identity(
    sub="agent_42",
    actor_type=ActorType.AGENT,
    permissions=["execute"],
    expires_at=datetime(2999, 1, 1, tzinfo=UTC),
    active=True,
)


def _ctx(
    *,
    vendors: VendorRegistryConfig | None = None,
    public_base_url: str = "https://app.example.com",
    manual_flows_enabled: bool = False,
) -> MagicMock:
    ctx = MagicMock()
    ctx.config.auth.canonical_base_url = ""
    ctx.config.control.connect.manual_flows_enabled = manual_flows_enabled
    ctx.config.server.public_base_url = public_base_url
    # A real (default-empty) registry: the 424 arm reverse-maps the API onto
    # a connect key, and a bare MagicMock would explode the .entries scan.
    ctx.config.vendors = vendors or VendorRegistryConfig()

    @asynccontextmanager
    async def _noop_transaction(*, max_wait_s: float | None = None) -> Any:
        yield None

    ctx.admin_db.transaction = _noop_transaction
    return ctx


class _Registrations:
    """In-memory ``ConnectableRegistrationSourceProtocol`` (no control DB)."""

    def __init__(self, *rows: ConnectableRegistration) -> None:
        self.rows = rows
        self.calls = 0

    async def list_active(self) -> tuple[ConnectableRegistration, ...]:
        self.calls += 1
        return self.rows


def _service(ctx: MagicMock, registrations: _Registrations | None = None) -> CredentialService:
    return CredentialService(ctx, connect_registrations=registrations or _Registrations())


@dataclass
class _OpenSessionStub:
    """What the stubbed open-connect-session read returns, and what it was asked."""

    session_id: str | None = None
    calls: list[dict[str, str]] = field(default_factory=list)


@pytest.fixture(autouse=True)
def binding_without_a_use_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """The audit transaction here is a no-op, so the binding's use count is
    stubbed as absent (nothing to take). The real take runs against a real
    admin DB in ``tests/integration/broker/test_binding_use_repo.py``."""
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.BindingUseRepository.take_use",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.BindingUseRepository.record_use",
        AsyncMock(return_value=True),
    )


@pytest.fixture(autouse=True)
def open_session(monkeypatch: pytest.MonkeyPatch) -> _OpenSessionStub:
    """Stub the agent's open-connect-session read; no session by default.

    The read itself runs against a real control DB in
    ``tests/integration/broker/test_open_connect_session.py``.
    """
    stub = _OpenSessionStub()

    class _Reader:
        def __init__(self, control_db: object) -> None:
            del control_db

        async def find_session_id(self, **kwargs: str) -> str | None:
            stub.calls.append(kwargs)
            return stub.session_id

    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.provisioning.OpenConnectSessionReader", _Reader
    )
    return stub


def _resolved() -> ResolvedCredential:
    return ResolvedCredential(
        credential_id="cred_abc",
        name="abc",
        wire_type=CredentialType.API_KEY,
        stored_type=StoredCredentialType.API_KEY,
        provider="stripe",
        encrypted_secret="enc",  # pragma: allowlist secret
    )


def _resolved_oauth2() -> ResolvedCredential:
    return ResolvedCredential(
        credential_id="cred_oauth",
        name="oauth",
        wire_type=CredentialType.OAUTH2,
        stored_type=StoredCredentialType.OAUTH2_AUTHORIZATION_CODE,
        provider="stripe",
        encrypted_access_token="enc",  # pragma: allowlist secret
    )


def _patch_refresher(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> None:
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.TokenRefresher",
        lambda ctx: MagicMock(ensure_fresh=AsyncMock(side_effect=exc)),
    )


def _patch_resolved(monkeypatch: pytest.MonkeyPatch, resolved: ResolvedCredential) -> None:
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.CredentialResolver",
        lambda ctx: MagicMock(resolve=AsyncMock(return_value=resolved)),
    )


def _patch_resolver(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> None:
    resolve = AsyncMock(side_effect=exc)
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.CredentialResolver",
        lambda ctx: MagicMock(resolve=resolve),
    )


@pytest.mark.asyncio
async def test_empty_vendor_returns_empty_injection() -> None:
    result = await _service(_ctx()).inject(
        api_vendor="", api_name="", api_version="", identity=_IDENTITY
    )
    assert result.headers == {}
    assert result.query_params == {}
    assert result.cookies == {}
    # No credential path attempted ⇒ no attribution to carry (#740).
    assert result.credential_id is None
    assert result.credential_name is None


@pytest.mark.asyncio
async def test_not_provisioned_maps_to_424_with_directive_and_intent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_resolver(monkeypatch, ResolveNotProvisioned("stripe", "", ""))

    with pytest.raises(CredentialNotProvisionedError) as exc:
        await _service(_ctx()).inject(
            api_vendor="stripe", api_name="", api_version="", identity=_IDENTITY
        )

    err = exc.value
    assert err.type == "credential_not_provisioned"
    assert err.directive is not None
    assert err.directive.strategy == "prompt_human"
    params: dict[str, Any] = err.directive.parameters
    assert params["vendor"] == "stripe"
    intent_id = params["intent_id"]
    assert intent_id.startswith("intent_")
    # intent id is echoed both in the directive and as a top-level extension member
    assert err.extra["intent_id"] == intent_id
    # No open connect session for the agent → no provisioning_url.
    assert "provisioning_url" not in params


@pytest.mark.asyncio
async def test_not_provisioned_links_the_agents_open_connect_session(
    monkeypatch: pytest.MonkeyPatch, open_session: _OpenSessionStub
) -> None:
    # The agent already asked: the 424 carries the token-less owner deep link
    # to that session and tells the agent to relay it, not to connect again.
    open_session.session_id = "cs_open"
    _patch_resolver(
        monkeypatch, ResolveNotProvisioned("github.com", "github.com/api.github.com", "")
    )

    with pytest.raises(CredentialNotProvisionedError) as exc:
        await _service(_ctx(vendors=_github_registry())).inject(
            api_vendor="github.com",
            api_name="github.com/api.github.com",
            api_version="",
            identity=_IDENTITY,
        )

    directive = exc.value.directive
    assert directive is not None
    url = "https://app.example.com/app/agents?approve=cs_open"
    assert directive.parameters["provisioning_url"] == url
    assert "poll_token" not in url
    # A second connect would only duplicate the pending request.
    assert "suggested_command" not in directive.parameters
    assert "connect" not in directive.parameters
    assert url in directive.human_readable_instruction
    assert "Do not start another" in directive.human_readable_instruction
    assert open_session.calls == [
        {
            "agent_id": "agent_42",
            "vendor": "github.com",
            "name": "github.com/api.github.com",
            "version": "",
        }
    ]


@pytest.mark.asyncio
async def test_not_provisioned_skips_the_session_read_for_a_user(
    monkeypatch: pytest.MonkeyPatch, open_session: _OpenSessionStub
) -> None:
    # Only agents open connect sessions in their own name.
    open_session.session_id = "cs_open"
    _patch_resolver(monkeypatch, ResolveNotProvisioned("stripe", "", ""))
    user = Identity(
        sub="usr_1",
        actor_type=ActorType.USER,
        permissions=["execute"],
        expires_at=datetime(2999, 1, 1, tzinfo=UTC),
        active=True,
    )

    with pytest.raises(CredentialNotProvisionedError) as exc:
        await _service(_ctx()).inject(
            api_vendor="stripe", api_name="", api_version="", identity=user
        )

    assert "provisioning_url" not in exc.value.directive.parameters  # type: ignore[union-attr]
    assert open_session.calls == []


@pytest.mark.asyncio
async def test_not_provisioned_survives_a_failed_session_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The denial is the outcome; a failed lookup only drops the link.
    class _Broken:
        def __init__(self, control_db: object) -> None:
            del control_db

        async def find_session_id(self, **kwargs: str) -> str | None:
            raise RuntimeError("control db down")

    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.provisioning.OpenConnectSessionReader", _Broken
    )
    _patch_resolver(monkeypatch, ResolveNotProvisioned("stripe", "", ""))

    with pytest.raises(CredentialNotProvisionedError) as exc:
        await _service(_ctx()).inject(
            api_vendor="stripe", api_name="", api_version="", identity=_IDENTITY
        )

    assert "provisioning_url" not in exc.value.directive.parameters  # type: ignore[union-attr]


def _github_registry() -> VendorRegistryConfig:
    return VendorRegistryConfig(
        entries={
            "github": VendorAuthConfig(
                vendor="github.com/api.github.com",
                display_name="GitHub",
                flows=[
                    VendorDeviceAuthorizationFlowConfig(
                        client_id="cid",
                        authorization_endpoint="https://github.com/login/device/code",
                        token_endpoint="https://github.com/login/oauth/access_token",
                    )
                ],
                identity_probe=VendorIdentityProbeConfig(
                    endpoint="https://api.github.com/user",
                    identity_field="login",
                    display_template="@{login}",
                ),
            )
        }
    )


@pytest.mark.asyncio
async def test_not_provisioned_registry_vendor_suggests_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 1b (review M2): when the denied API reverse-maps onto a
    vendor-registry key, the 424 directive carries a runnable
    ``suggested_command`` (``jentic connect <key>`` — the registry key,
    never the API identity) and the prose teaches the relay loop."""
    _patch_resolver(
        monkeypatch, ResolveNotProvisioned("github.com", "github.com/api.github.com", "")
    )

    with pytest.raises(CredentialNotProvisionedError) as exc:
        await _service(_ctx(vendors=_github_registry())).inject(
            api_vendor="github.com",
            api_name="github.com/api.github.com",
            api_version="",
            identity=_IDENTITY,
        )

    directive = exc.value.directive
    assert directive is not None
    assert directive.parameters["suggested_command"] == "jentic connect github"
    instruction = directive.human_readable_instruction
    assert "jentic connect github" in instruction
    assert "request_connection" in instruction
    assert "approval_url" in instruction


@pytest.mark.asyncio
async def test_not_provisioned_off_registry_suggests_api_connect_when_gate_is_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With API connect requests enabled, an off-registry 424 names the API
    itself: the CLI form, the structured ``connect.api`` an MCP client fills
    ``request_connection`` from, and end-your-turn prose (a human enters the
    credential)."""
    _patch_resolver(
        monkeypatch, ResolveNotProvisioned("stripe-com", "stripe-com-api", "2024-06-20")
    )

    with pytest.raises(CredentialNotProvisionedError) as exc:
        await _service(_ctx(manual_flows_enabled=True)).inject(
            api_vendor="stripe-com",
            api_name="stripe-com-api",
            api_version="2024-06-20",
            identity=_IDENTITY,
        )

    directive = exc.value.directive
    assert directive is not None
    assert directive.parameters["suggested_command"] == (
        "jentic connect --api stripe-com/stripe-com-api/2024-06-20"
    )
    assert directive.parameters["connect"] == {
        "api": {"vendor": "stripe-com", "name": "stripe-com-api", "version": "2024-06-20"}
    }
    # parameters.vendor stays the API's vendor axis.
    assert directive.parameters["vendor"] == "stripe-com"
    instruction = directive.human_readable_instruction
    assert "jentic connect --api stripe-com/stripe-com-api/2024-06-20" in instruction
    assert "request_connection" in instruction
    assert "end your turn" in instruction


@pytest.mark.asyncio
async def test_not_provisioned_off_registry_keeps_operator_prose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Off the registry no command is fabricated — the ask stays with the
    operator (a suggested connect for an unknown vendor would only earn the
    agent a guaranteed unknown-vendor error)."""
    _patch_resolver(monkeypatch, ResolveNotProvisioned("stripe", "", ""))

    with pytest.raises(CredentialNotProvisionedError) as exc:
        await _service(_ctx(vendors=_github_registry())).inject(
            api_vendor="stripe", api_name="", api_version="", identity=_IDENTITY
        )

    directive = exc.value.directive
    assert directive is not None
    assert "suggested_command" not in directive.parameters
    assert "jentic connect" not in directive.human_readable_instruction


@pytest.mark.asyncio
async def test_not_provisioned_registry_vendor_carries_structured_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A config-registry vendor rides ``parameters.connect`` next to the CLI
    command, with no ``registration_id`` (the unpinned connect resolves the
    config entry), and the registrations are never read."""
    _patch_resolver(
        monkeypatch, ResolveNotProvisioned("github.com", "github.com/api.github.com", "")
    )
    registrations = _Registrations()

    with pytest.raises(CredentialNotProvisionedError) as exc:
        await _service(_ctx(vendors=_github_registry()), registrations).select(
            api_vendor="github.com",
            api_name="github.com/api.github.com",
            api_version="",
            identity=_IDENTITY,
            method="get",
            path="/repos/acme/widgets/issues",
        )

    params = exc.value.directive.parameters  # type: ignore[union-attr]
    assert params["connect"] == {"vendor_key": "github"}
    assert params["suggested_command"] == "jentic connect github"
    assert params["suggested_rules"] == [
        {
            "effect": "allow",
            "methods": ["GET"],
            "path": "/repos/acme/widgets/issues",
            "match_mode": "exact",
        }
    ]
    assert params["vendor"] == "github.com"
    assert registrations.calls == 0


@pytest.mark.asyncio
async def test_not_provisioned_shared_app_registration_suggests_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An API off the config registry but covered by exactly one active
    shared OAuth-app registration (matched by ``catalog_api_id``) is
    agent-connectable: the directive names the registration's connect key
    and pins its id."""
    _patch_resolver(
        monkeypatch, ResolveNotProvisioned("googleapis.com", "googleapis.com/gmail", "v1")
    )
    registrations = _Registrations(
        ConnectableRegistration(
            id="oar_gmail", api_vendor="google", catalog_api_id="googleapis.com/gmail"
        ),
        ConnectableRegistration(
            id="oar_drive", api_vendor="google", catalog_api_id="googleapis.com/drive"
        ),
    )

    with pytest.raises(CredentialNotProvisionedError) as exc:
        await _service(_ctx(), registrations).inject(
            api_vendor="googleapis.com",
            api_name="googleapis.com/gmail",
            api_version="v1",
            identity=_IDENTITY,
        )

    directive = exc.value.directive
    assert directive is not None
    assert directive.parameters["connect"] == {
        "vendor_key": "google",
        "registration_id": "oar_gmail",
    }
    # Pinned: an unpinned `jentic connect google` would be ambiguous (the
    # Drive app shares the key).
    assert (
        directive.parameters["suggested_command"]
        == "jentic connect google --registration oar_gmail"
    )
    # inject carries no request method/path, so no rule is suggested.
    assert "suggested_rules" not in directive.parameters
    assert "jentic connect google --registration oar_gmail" in directive.human_readable_instruction


@pytest.mark.asyncio
async def test_not_provisioned_registration_lookup_failure_keeps_operator_prose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed registration read must not turn the 424 into a 500: the
    denial degrades to the operator-only guidance."""
    _patch_resolver(monkeypatch, ResolveNotProvisioned("stripe", "", ""))

    class _Failing(_Registrations):
        async def list_active(self) -> tuple[ConnectableRegistration, ...]:
            raise RuntimeError("control DB unavailable")

    with pytest.raises(CredentialNotProvisionedError) as exc:
        await _service(_ctx(), _Failing()).inject(
            api_vendor="stripe", api_name="", api_version="", identity=_IDENTITY
        )

    params = exc.value.directive.parameters  # type: ignore[union-attr]
    assert "connect" not in params
    assert "suggested_command" not in params


@pytest.mark.asyncio
async def test_not_provisioned_ignores_public_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # server.public_base_url names this deployment, not an account-linking UI:
    # it must not synthesize a provisioning_url (the path would 404 here).
    _patch_resolver(monkeypatch, ResolveNotProvisioned("stripe", "", ""))

    with pytest.raises(CredentialNotProvisionedError) as exc:
        await _service(_ctx(public_base_url="https://gw.example.com")).inject(
            api_vendor="stripe", api_name="", api_version="", identity=_IDENTITY
        )

    params = exc.value.directive.parameters  # type: ignore[union-attr]
    assert "provisioning_url" not in params


@pytest.mark.asyncio
async def test_ambiguous_maps_to_409(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_resolver(monkeypatch, AmbiguousCredentialError("stripe", "", "", 2))

    with pytest.raises(AmbiguousCredentialMatchError) as exc:
        await _service(_ctx()).inject(
            api_vendor="stripe", api_name="", api_version="", identity=_IDENTITY
        )
    assert exc.value.type == "ambiguous_credential"


@pytest.mark.asyncio
async def test_invalid_grant_maps_to_401_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    # The refresh error originates in TokenRefresher (post-resolve) — model that
    # here: resolve succeeds with an OAuth2 credential, the refresh raises.
    _patch_resolved(monkeypatch, _resolved_oauth2())
    _patch_refresher(monkeypatch, RefreshInvalidGrantError("cred_1"))

    with pytest.raises(CredentialNeedsReconnectError) as exc:
        await _service(_ctx()).inject(
            api_vendor="stripe", api_name="", api_version="", identity=_IDENTITY
        )
    assert exc.value.type == "credential_needs_reconnect"
    assert exc.value.directive is not None
    assert exc.value.directive.strategy == "prompt_human"


@pytest.mark.asyncio
async def test_refresh_transient_maps_to_502_broker_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_resolved(monkeypatch, _resolved_oauth2())
    _patch_refresher(monkeypatch, RefreshTransientError("cred_1", "502 from idp"))

    with pytest.raises(CredentialRefreshTransientError) as exc:
        await _service(_ctx()).inject(
            api_vendor="stripe", api_name="", api_version="", identity=_IDENTITY
        )
    assert exc.value.type == "refresh_transient_error"
    # The refresh runs before dispatch: the 502 is the broker's own (#1675).
    assert exc.value.origin == ErrorOrigin.BROKER
    assert exc.value.__cause__ is None
    assert exc.value.__suppress_context__ is True


@pytest.mark.asyncio
async def test_successful_inject_emits_one_audit_event(monkeypatch: pytest.MonkeyPatch) -> None:
    """A successful resolve/decrypt emits exactly one credential-access audit event."""
    _patch_resolved(monkeypatch, _resolved())
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.inject_auth",
        AsyncMock(
            return_value=MagicMock(
                headers={"Authorization": "injected"}, query_params={}, cookies={}
            )
        ),
    )
    audit = AsyncMock(return_value="evt_1")
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.emit_credential_access", audit
    )

    result = await _service(_ctx()).inject(
        api_vendor="stripe",
        api_name="charges",
        api_version="v1",
        identity=_IDENTITY,
        trace_id="ab" * 16,
    )

    assert result.headers == {"Authorization": "injected"}
    # #740: attribution follows the injection back through the caller so the
    # sync/streaming routers can stamp ``Jentic-Credential-*`` response headers
    # and persist attribution on ``execution_records`` without a second lookup.
    assert result.credential_id == "cred_abc"
    assert result.credential_name == "abc"
    audit.assert_awaited_once()
    assert audit.await_args is not None
    kwargs = audit.await_args.kwargs
    assert kwargs["actor_id"] == "agent_42"
    assert kwargs["actor_type"] == ActorType.AGENT.value
    assert kwargs["credential_id"] == "cred_abc"
    # The resolved row's name labels the access event summary.
    assert kwargs["credential_name"] == "abc"
    assert kwargs["provider"] == "stripe"
    assert kwargs["wire_type"] == CredentialType.API_KEY.value
    assert kwargs["api_vendor"] == "stripe"
    assert kwargs["api_name"] == "charges"
    assert kwargs["api_version"] == "v1"
    # #740: audit event joins to the triggering execution via trace_id.
    assert kwargs["trace_id"] == "ab" * 16


@pytest.mark.asyncio
async def test_a_busy_audit_database_cannot_outlast_the_deadline_before_dispatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The credential-access audit must be written before dispatch, but waiting for a busy audit
    database ends at the request deadline (not at the database's own ``busy_timeout``)."""
    _patch_resolved(monkeypatch, _resolved())
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.inject_auth",
        AsyncMock(
            return_value=MagicMock(
                headers={"Authorization": "injected"}, query_params={}, cookies={}
            )
        ),
    )
    audit = AsyncMock(return_value="evt_1")
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.emit_credential_access", audit
    )
    admin_db = DatabaseSession(
        DatabaseConfig(backend="sqlite", path=str(tmp_path / "admin.db"), busy_timeout_ms=1000)
    )
    await admin_db.connect()
    ctx = _ctx()
    ctx.admin_db = admin_db
    locked, release = asyncio.Event(), asyncio.Event()

    async def _hold_write_lock() -> None:
        async with admin_db.transaction():
            locked.set()
            await release.wait()

    holder = asyncio.create_task(_hold_write_lock())
    await locked.wait()
    try:
        started = time.monotonic()
        with bind_request_deadline(0.01), pytest.raises(RequestDeadlineExpiredError):
            await _service(ctx).inject(
                api_vendor="stripe",
                api_name="charges",
                api_version="v1",
                identity=_IDENTITY,
                trace_id="ab" * 16,
            )
        elapsed = time.monotonic() - started
    finally:
        release.set()
        await holder
        await admin_db.close()

    assert elapsed < 0.5  # bounded by the deadline, nowhere near the 1 s busy_timeout
    audit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_trace_id", ["unknown", "00-" + "a" * 32 + "-" + "b" * 16 + "-01"])
async def test_inject_with_invalid_trace_id_emits_uncorrelated_audit_event(
    monkeypatch: pytest.MonkeyPatch, bad_trace_id: str
) -> None:
    """A malformed trace_id degrades to an uncorrelated audit event, never a crash (#903).

    ``emit_event`` raises ``ValueError`` on a trace_id that is not 32 lowercase
    hex chars; before the guard, a request without a trace header (trace_id
    ``"unknown"``) or with a raw W3C ``traceparent`` value 500'd the whole
    execute request during credential injection.
    """
    _patch_resolved(monkeypatch, _resolved())
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.inject_auth",
        AsyncMock(
            return_value=MagicMock(
                headers={"Authorization": "injected"}, query_params={}, cookies={}
            )
        ),
    )
    audit = AsyncMock(return_value="evt_1")
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.emit_credential_access", audit
    )

    result = await _service(_ctx()).inject(
        api_vendor="stripe",
        api_name="charges",
        api_version="v1",
        identity=_IDENTITY,
        trace_id=bad_trace_id,
    )

    assert result.headers == {"Authorization": "injected"}
    audit.assert_awaited_once()
    assert audit.await_args is not None
    assert audit.await_args.kwargs["trace_id"] is None


@pytest.mark.asyncio
async def test_failed_resolution_emits_no_audit_event(monkeypatch: pytest.MonkeyPatch) -> None:
    """A resolution failure must not emit a credential-access audit event."""
    _patch_resolver(monkeypatch, ResolveNotProvisioned("stripe", "", ""))
    audit = AsyncMock()
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.emit_credential_access", audit
    )

    with pytest.raises(CredentialNotProvisionedError):
        await _service(_ctx()).inject(
            api_vendor="stripe", api_name="", api_version="", identity=_IDENTITY
        )

    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_decryption_error_maps_to_424_undecryptable_with_directive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored ciphertext that fails AES-GCM authentication (e.g. the encryption
    key was rotated under the same key id by a reinstall) must surface as a
    dedicated 424 with a prompt_human directive — not the raw 500 that
    unhandled DecryptionError produces (repro reported after `jenticctl update`
    + reinstall on v0.18.0)."""
    _patch_resolved(monkeypatch, _resolved())

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise DecryptionError("Decryption failed: authentication error")

    monkeypatch.setattr("jentic_one.broker.services.credentials.orchestrator.inject_auth", _boom)

    with pytest.raises(CredentialUndecryptableError) as exc:
        await _service(_ctx()).inject(
            api_vendor="stripe", api_name="charges", api_version="v1", identity=_IDENTITY
        )

    err = exc.value
    assert err.type == "credential_undecryptable"
    # extra carries the opaque credential id + api vendor, never ciphertext.
    assert err.extra["credential_id"] == "cred_abc"
    assert err.extra["api_vendor"] == "stripe"
    assert err.directive is not None
    assert err.directive.strategy == "prompt_human"
    assert err.directive.parameters["credential_id"] == "cred_abc"
    # No secret material leaks into any surface.
    rendered = f"{err.detail} {err.directive.human_readable_instruction} {err.extra}"
    assert "authentication error" not in rendered
    assert "InvalidTag" not in rendered


@pytest.mark.asyncio
async def test_decryption_error_during_oauth_refresh_also_maps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OAuth refresh also touches encrypted material (encrypted_refresh_token /
    encrypted_client_secret via TokenRefresher). A DecryptionError there must
    map to the same 424 — the orchestrator's single seam covers refresh + inject.
    """
    oauth_cred = ResolvedCredential(
        credential_id="cred_oauth",
        name="google-oauth",
        wire_type=CredentialType.OAUTH2,
        stored_type=StoredCredentialType.OAUTH2_CLIENT_CREDENTIALS,
        provider="google",
        encrypted_access_token="enc",  # pragma: allowlist secret
        encrypted_refresh_token="enc",  # pragma: allowlist secret
    )
    _patch_resolved(monkeypatch, oauth_cred)

    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.TokenRefresher",
        lambda ctx: MagicMock(
            ensure_fresh=AsyncMock(
                side_effect=DecryptionError("Decryption failed: authentication error")
            )
        ),
    )

    with pytest.raises(CredentialUndecryptableError) as exc:
        await _service(_ctx()).inject(
            api_vendor="google", api_name="sheets", api_version="v4", identity=_IDENTITY
        )
    assert exc.value.type == "credential_undecryptable"


@pytest.mark.asyncio
async def test_refresh_undecryptable_error_maps_to_424_undecryptable_with_directive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RefreshUndecryptableError from TokenRefresher maps to 424 credential_undecryptable
    with a prompt_human directive and an actionable credential.undecryptable event."""
    _patch_resolved(monkeypatch, _resolved_oauth2())
    _patch_refresher(monkeypatch, RefreshUndecryptableError("cred_oauth"))
    emit_evt = AsyncMock(return_value="evt_1")
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.emit_event_best_effort", emit_evt
    )

    with pytest.raises(CredentialUndecryptableError) as exc:
        await _service(_ctx()).inject(
            api_vendor="stripe", api_name="charges", api_version="v1", identity=_IDENTITY
        )

    err = exc.value
    assert err.type == "credential_undecryptable"
    assert err.extra == {"credential_id": "cred_oauth", "api_vendor": "stripe"}
    assert err.directive is not None
    assert err.directive.strategy == "prompt_human"
    assert err.directive.parameters == {"credential_id": "cred_oauth", "vendor": "stripe"}
    emit_evt.assert_awaited_once()
    assert emit_evt.await_args is not None
    assert emit_evt.await_args.kwargs["type"] == "credential.undecryptable"
    assert emit_evt.await_args.kwargs["requires_action"] is True


@pytest.mark.asyncio
async def test_decryption_error_emits_undecryptable_event_not_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Undecryptable path emits credential.undecryptable (WARNING) and skips
    the credential.accessed audit event — the access never actually happened."""
    _patch_resolved(monkeypatch, _resolved())

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise DecryptionError("boom")

    monkeypatch.setattr("jentic_one.broker.services.credentials.orchestrator.inject_auth", _boom)
    access = AsyncMock()
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.emit_credential_access", access
    )
    emit_evt = AsyncMock(return_value="evt_1")
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.emit_event_best_effort", emit_evt
    )

    with pytest.raises(CredentialUndecryptableError):
        await _service(_ctx()).inject(
            api_vendor="stripe", api_name="", api_version="", identity=_IDENTITY
        )

    access.assert_not_awaited()
    emit_evt.assert_awaited()
    kwargs = emit_evt.await_args.kwargs  # type: ignore[union-attr]
    assert kwargs["type"] == "credential.undecryptable"
    # Severity must be WARNING so the operator sees it in the events rail.
    assert kwargs["severity"] == EventSeverity.WARNING
    # Only an operator can fix an undecryptable credential, so the event must
    # be flagged actionable to surface in the Action Inbox — not just the rail.
    assert kwargs["requires_action"] is True
    # The summary names the stored credential; the id stays in ``data``.
    assert kwargs["summary"] == "Credential 'abc' cannot be decrypted for 'stripe'"
    assert kwargs["data"] == {"credential_id": "cred_abc", "api_vendor": "stripe"}


def _owned(resolved: ResolvedCredential, owner: str | None) -> ResolvedCredential:
    return resolved.model_copy(update={"created_by": owner})


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["usr_cred_owner", None])
async def test_access_event_names_the_credential_owner(
    monkeypatch: pytest.MonkeyPatch, owner: str | None
) -> None:
    """``credential.accessed`` passes the resolved credential's owner through; the
    actor stays the caller."""
    _patch_resolved(monkeypatch, _owned(_resolved(), owner))
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.inject_auth",
        AsyncMock(return_value=MagicMock(headers={}, query_params={}, cookies={})),
    )
    audit = AsyncMock(return_value="evt_1")
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.emit_credential_access", audit
    )

    await _service(_ctx()).inject(
        api_vendor="stripe", api_name="", api_version="", identity=_IDENTITY
    )

    assert audit.await_args is not None
    assert audit.await_args.kwargs["actor_id"] == "agent_42"
    assert audit.await_args.kwargs["credential_owner"] == owner


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_type", "resolved", "fail"),
    [
        (
            "credential.undecryptable",
            _resolved(),
            ("inject_auth", DecryptionError("boom")),
        ),
        (
            "credential.refresh_failed",
            _resolved_oauth2(),
            ("refresher", RefreshInvalidGrantError("cred_oauth")),
        ),
    ],
)
@pytest.mark.parametrize(
    ("owner", "expected_created_by"), [("usr_cred_owner", "usr_cred_owner"), (None, "agent_42")]
)
async def test_health_events_name_the_credential_owner(
    monkeypatch: pytest.MonkeyPatch,
    event_type: str,
    resolved: ResolvedCredential,
    fail: tuple[str, Exception],
    owner: str | None,
    expected_created_by: str,
) -> None:
    """Health events about a resolved credential set ``created_by`` to its owner
    (the caller when the owner is unknown) and ``actor_id`` to the caller."""
    _patch_resolved(monkeypatch, _owned(resolved, owner))
    seam, exc = fail
    if seam == "refresher":
        _patch_refresher(monkeypatch, exc)
    else:

        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise exc

        monkeypatch.setattr(
            "jentic_one.broker.services.credentials.orchestrator.inject_auth", _boom
        )
    emit_evt = AsyncMock(return_value="evt_1")
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.emit_event_best_effort", emit_evt
    )

    with pytest.raises((CredentialUndecryptableError, CredentialNeedsReconnectError)):
        await _service(_ctx()).inject(
            api_vendor="stripe", api_name="", api_version="", identity=_IDENTITY
        )

    assert emit_evt.await_args is not None
    kwargs = emit_evt.await_args.kwargs
    assert kwargs["type"] == event_type
    assert kwargs["actor_id"] == "agent_42"
    assert kwargs["created_by"] == expected_created_by
    if event_type == "credential.refresh_failed":
        assert kwargs["summary"].startswith("Credential 'oauth' refresh failed")


@pytest.mark.asyncio
async def test_not_provisioned_event_names_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no credential resolved there is no owner: the caller is both fields."""
    _patch_resolver(monkeypatch, ResolveNotProvisioned("stripe", "", ""))
    emit_evt = AsyncMock(return_value="evt_1")
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.emit_event_best_effort", emit_evt
    )

    with pytest.raises(CredentialNotProvisionedError):
        await _service(_ctx()).inject(
            api_vendor="stripe", api_name="", api_version="", identity=_IDENTITY
        )

    assert emit_evt.await_args is not None
    kwargs = emit_evt.await_args.kwargs
    assert kwargs["type"] == "credential.not_provisioned"
    assert kwargs["actor_id"] == "agent_42"
    assert kwargs["created_by"] == "agent_42"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("resolved", "refresh_error", "expected"),
    [
        (_resolved_oauth2(), RefreshInvalidGrantError("cred_oauth"), CredentialNeedsReconnectError),
        (
            _resolved_oauth2(),
            RefreshTransientError("cred_oauth", "502 from idp"),
            CredentialRefreshTransientError,
        ),
        (_resolved_oauth2(), RefreshUndecryptableError("cred_oauth"), CredentialUndecryptableError),
    ],
    ids=["invalid_grant", "transient", "undecryptable"],
)
async def test_a_failed_refresh_still_stamps_the_attempt_and_takes_no_use(
    monkeypatch: pytest.MonkeyPatch,
    resolved: ResolvedCredential,
    refresh_error: Exception,
    expected: type[Exception],
) -> None:
    """A call through a binding keeps it from idling even when the token refresh fails."""
    record_use = AsyncMock(return_value=True)
    take_use = AsyncMock(return_value=True)
    prefix = "jentic_one.broker.services.credentials.orchestrator.BindingUseRepository"
    monkeypatch.setattr(f"{prefix}.record_use", record_use)
    monkeypatch.setattr(f"{prefix}.take_use", take_use)
    _patch_resolved(monkeypatch, resolved)
    _patch_refresher(monkeypatch, refresh_error)

    with pytest.raises(expected):
        await _service(_ctx()).inject(
            api_vendor="stripe", api_name="", api_version="", identity=_IDENTITY
        )

    record_use.assert_awaited_once()
    assert record_use.await_args is not None
    assert record_use.await_args.kwargs["credential_id"] == resolved.credential_id
    take_use.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_decryption_still_stamps_the_attempt_and_takes_no_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record_use = AsyncMock(return_value=True)
    take_use = AsyncMock(return_value=True)
    prefix = "jentic_one.broker.services.credentials.orchestrator.BindingUseRepository"
    monkeypatch.setattr(f"{prefix}.record_use", record_use)
    monkeypatch.setattr(f"{prefix}.take_use", take_use)
    _patch_resolved(monkeypatch, _resolved())

    def _boom(*args: object, **kwargs: object) -> None:
        raise DecryptionError("Decryption failed: authentication error")

    monkeypatch.setattr("jentic_one.broker.services.credentials.orchestrator.inject_auth", _boom)

    with pytest.raises(CredentialUndecryptableError):
        await _service(_ctx()).inject(
            api_vendor="stripe", api_name="", api_version="", identity=_IDENTITY
        )

    record_use.assert_awaited_once()
    take_use.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_auth_injection_never_reads_the_encryption_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A no-auth credential works on a deployment that has no encryption keyset."""
    _patch_resolved(
        monkeypatch,
        ResolvedCredential(
            credential_id="cred_open",
            name="open",
            wire_type=CredentialType.NO_AUTH,
            stored_type=StoredCredentialType.NO_AUTH,
            provider="open",
        ),
    )
    monkeypatch.setattr(
        "jentic_one.broker.services.credentials.orchestrator.emit_credential_access",
        AsyncMock(return_value="evt_1"),
    )
    ctx = _ctx()
    type(ctx).encryption = property(  # no keyset: building the backend fails
        lambda self: (_ for _ in ()).throw(ConfigError("entries must not be empty"))
    )

    result = await _service(ctx).inject(
        api_vendor="open", api_name="api", api_version="v1", identity=_IDENTITY
    )

    assert result.headers == {}
    assert result.credential_id == "cred_open"


@pytest.mark.asyncio
async def test_a_missing_keyset_never_leaves_an_unawaited_injection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Building the backend fails before the injection call is created."""
    _patch_resolved(monkeypatch, _resolved())
    created: list[object] = []

    async def _inject(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("must not run")

    def _record(*args: Any, **kwargs: Any) -> Any:
        coro = _inject(*args, **kwargs)
        created.append(coro)
        return coro

    monkeypatch.setattr("jentic_one.broker.services.credentials.orchestrator.inject_auth", _record)
    ctx = _ctx()
    type(ctx).encryption = property(
        lambda self: (_ for _ in ()).throw(ConfigError("entries must not be empty"))
    )

    with pytest.raises(ConfigError):
        await _service(ctx).inject(
            api_vendor="stripe", api_name="charges", api_version="v1", identity=_IDENTITY
        )
    assert created == []

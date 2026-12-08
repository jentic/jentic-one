"""Tests for AuthCodeFlowHandler.

The state JWT is the load-bearing contract between ``begin`` and the
public ``/credentials/oauth/callback`` route — its ``sid`` claim is
what routes a returning callback to ``ConnectSessionService`` rather
than the standalone-credential ConnectService path. If ``sid`` doesn't
round-trip, agent-initiated connects fail silently in the callback
router. ``complete_from_callback`` runs the RFC 6749 §4.1.3 token
exchange and is the second contract with the vendor, so its error
mapping matters too.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import os
import socket
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from functools import partial
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, parse_qsl, urlparse

import httpx
import pytest
import structlog
from pydantic import SecretStr

from jentic_one.control.services.credentials.state import decode_state
from jentic_one.control.services.integrations.flow_handlers.auth_code import (
    AuthCodeExchangeError,
    AuthCodeFlowHandler,
    seal_client_secret,
)
from jentic_one.control.services.integrations.flow_handlers.base import AuthCodeBeginResult
from jentic_one.control.services.integrations.flow_handlers.session_app import SessionApp
from jentic_one.shared.config import (
    AppConfig,
    ConnectConfig,
    ControlEgressConfig,
    ControlSurfaceConfig,
    CredentialsConfig,
    DatabaseConfig,
    DatabasesConfig,
    DirectOAuth2ProviderConfig,
    EncryptionConfig,
    EncryptionKey,
    PipedreamProviderConfig,
    ServerConfig,
)
from jentic_one.shared.context import Context
from jentic_one.shared.crypto import credential_client_secret_context
from jentic_one.shared.http.idp_client import idp_request
from jentic_one.shared.redaction import redact_event


@contextmanager
def idp_transport(
    *,
    post: object = None,
    get: object = None,
) -> Iterator[list[httpx.Request]]:
    """Fake the IdP at the transport seam; yields the requests the code under test sent.

    ``post`` / ``get`` script the reply per HTTP method: a response, an exception to
    raise, or a list of either consumed one per request.
    """
    requests: list[httpx.Request] = []
    scripts: dict[str, object] = {"POST": post, "GET": get}

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        step = scripts[request.method]
        if isinstance(step, list):
            step = step.pop(0)
        if isinstance(step, BaseException):
            raise step
        assert isinstance(step, httpx.Response)
        return httpx.Response(step.status_code, headers=step.headers, content=step.content)

    with patch(
        "jentic_one.shared.http.idp_client.build_always_pinned_transport",
        return_value=httpx.MockTransport(respond),
    ):
        yield requests


_KEY_MATERIAL = base64.b64encode(os.urandom(32)).decode()
_STATE_SECRET = "test-state-secret"  # pragma: allowlist secret
_LIVE_CLIENT_SECRET = "live-cs"  # pragma: allowlist secret


def _make_context(
    *,
    with_direct_oauth2_provider: bool = True,
    public_base_url: str = "",
    control_egress: ControlEgressConfig | None = None,
) -> Context:
    providers: dict[str, DirectOAuth2ProviderConfig | PipedreamProviderConfig] = {}
    if with_direct_oauth2_provider:
        providers["direct_oauth2"] = DirectOAuth2ProviderConfig(
            redirect_uri="https://app.example.com/credentials/oauth/callback",
        )
    cfg = AppConfig(
        server=ServerConfig(public_base_url=public_base_url),
        control=ControlSurfaceConfig(egress=control_egress or ControlEgressConfig()),
        databases=DatabasesConfig(
            registry=DatabaseConfig(backend="sqlite", path=":memory:"),
            admin=DatabaseConfig(backend="sqlite", path=":memory:"),
            control=DatabaseConfig(backend="sqlite", path=":memory:"),
        ),
        credentials=CredentialsConfig(
            encryption=EncryptionConfig(
                active_id="v1",
                entries=[EncryptionKey(id="v1", material=SecretStr(_KEY_MATERIAL))],
            ),
            connect=ConnectConfig(
                state_secret=SecretStr(_STATE_SECRET),
                state_ttl_seconds=600,
            ),
            providers=providers,
        ),
    )
    ctx = Context(cfg)

    @asynccontextmanager
    async def _session():
        yield MagicMock()

    @asynccontextmanager
    async def _tx():
        yield MagicMock()

    db = MagicMock()
    db.session = _session
    db.transaction = _tx
    ctx._control_db = db
    return ctx


async def _static_secret() -> str:
    return "app-secret"


def _app() -> SessionApp:
    async def _secret() -> str:
        return "app-secret"

    return SessionApp(
        flow_kind="authorization_code",
        client_id="app-client",
        client_secret_provider=_secret,
        default_scopes=[],
        registration_id=None,
        authorize_url="https://idp.example.com/authorize",
        token_url="https://idp.example.com/token",
    )


def _row(**overrides) -> MagicMock:
    row = MagicMock()
    row.id = overrides.get("id", "sess_abc")
    row.credential_id = overrides.get("credential_id", "cred_1")
    # ``usr_`` prefix routes actor_type_from_id → USER; keeps the JWT
    # actor_type claim populated with a real ActorType value.
    row.initiator_actor_id = overrides.get("initiator_actor_id", "usr_alice")
    row.pkce_code_verifier = overrides.get("pkce_code_verifier")
    return row


def _legacy_credential() -> MagicMock:
    """Return a credential mock representing the legacy embedded path.

    ``oauth_app_registration_id`` is None, so ``complete_from_callback`` reads
    client material through ``oauth_client_credentials`` — the branch every
    pre-existing test in this file was exercising.
    """
    credential = MagicMock()
    credential.oauth_app_registration_id = None
    return credential


@pytest.fixture(autouse=True)
def _patch_credential_lookup():
    """Return a legacy credential for every ``CredentialRepository.get_by_id``.

    Tests that need the registration branch override the return_value on the
    yielded mock. Without this, ``complete_from_callback`` would fail loudly
    on "credential not found" before it ever touched the legacy path.
    """
    with patch(
        "jentic_one.control.services.integrations.flow_handlers.auth_code."
        "CredentialRepository.get_by_id",
        new_callable=AsyncMock,
        return_value=_legacy_credential(),
    ) as mock:
        yield mock


@pytest.fixture(autouse=True)
def _patch_pkce_persist():
    """Neutralise the PKCE-verifier persist inside ``begin``.

    ``begin`` writes ``pkce_code_verifier`` to the connect_sessions row via
    the repository — the unit-test control-DB mock cannot service that
    query. Every begin-facing test in this file is orthogonal to the
    persistence detail, so we short-circuit the write and keep them
    session-mock-free.
    """
    with patch(
        "jentic_one.control.services.integrations.flow_handlers.auth_code."
        "ConnectSessionRepository.update_fields",
        new_callable=AsyncMock,
    ) as mock:
        yield mock


@pytest.mark.asyncio()
async def test_begin_returns_challenge_with_state_and_scope() -> None:
    ctx = _make_context()
    handler = AuthCodeFlowHandler(ctx)
    row = _row(id="sess_xyz", credential_id="cred_9")
    result = await handler.begin(row, app=_app(), confirmed_scopes=["repo", "read:user"])

    assert isinstance(result, AuthCodeBeginResult)
    parsed = urlparse(result.authorize_url)
    q = parse_qs(parsed.query)
    assert q["client_id"] == ["app-client"]
    assert q["redirect_uri"] == ["https://app.example.com/credentials/oauth/callback"]
    assert q["response_type"] == ["code"]
    assert q["scope"] == ["repo read:user"]
    assert "state" in q


@pytest.mark.asyncio()
async def test_begin_state_jwt_carries_sid_credential_and_actor() -> None:
    # The ``sid`` claim on the state JWT is what routes the callback
    # back to ConnectSessionService instead of the ConnectService path.
    # Losing it is a silent regression (the callback silently falls
    # through to the standalone-credential branch, then 404s).
    ctx = _make_context()
    handler = AuthCodeFlowHandler(ctx)
    row = _row(id="sess_xyz", credential_id="cred_9", initiator_actor_id="usr_alice")

    result = await handler.begin(row, app=_app(), confirmed_scopes=["scope1"])
    assert isinstance(result, AuthCodeBeginResult)
    state_jwt = parse_qs(urlparse(result.authorize_url).query)["state"][0]
    decoded = decode_state(_STATE_SECRET, state_jwt)

    assert decoded.session_id == "sess_xyz"
    assert decoded.credential_id == "cred_9"
    assert decoded.actor_id == "usr_alice"
    assert decoded.actor_type == "user"


@pytest.mark.asyncio()
async def test_begin_omits_scope_when_no_confirmed_scopes() -> None:
    ctx = _make_context()
    handler = AuthCodeFlowHandler(ctx)
    result = await handler.begin(_row(), app=_app(), confirmed_scopes=[])
    assert isinstance(result, AuthCodeBeginResult)
    q = parse_qs(urlparse(result.authorize_url).query)
    assert "scope" not in q


@pytest.mark.asyncio()
async def test_begin_derives_redirect_uri_from_public_base_url_when_unconfigured() -> None:
    # No explicit direct_oauth2.redirect_uri: the handler derives the same
    # callback the web connect endpoint does (server.public_base_url + path),
    # and the exchange replays it byte-identically.
    ctx = _make_context(
        with_direct_oauth2_provider=False, public_base_url="https://jentic.example.com"
    )
    handler = AuthCodeFlowHandler(ctx)
    result = await handler.begin(_row(), app=_app(), confirmed_scopes=[])
    assert isinstance(result, AuthCodeBeginResult)
    q = parse_qs(urlparse(result.authorize_url).query)
    assert q["redirect_uri"] == ["https://jentic.example.com/credentials/oauth/callback"]


@pytest.mark.asyncio()
async def test_on_finalise_is_noop() -> None:
    # Auth-code has no per-session transient state — the OCC row IS
    # the credential's permanent auth descriptor. If ``on_finalise``
    # ever grows a mutating body, the credential's refresh path will
    # break the next time it runs. Pin the no-op.
    ctx = _make_context()
    handler = AuthCodeFlowHandler(ctx)
    session = MagicMock()
    await handler.on_finalise(session, credential_id="cred_1")
    session.assert_not_called()


@pytest.mark.asyncio()
async def test_complete_from_callback_exchanges_code_and_returns_tokens() -> None:
    ctx = _make_context()
    handler = AuthCodeFlowHandler(ctx)
    row = _row()
    occ = MagicMock()
    occ.client_id = "app-client"
    occ.encrypted_client_secret = await ctx.encryption.encrypt(
        "app-secret", context=credential_client_secret_context("cred_1")
    )
    occ.token_url = "https://idp.example.com/token"

    token_response = {
        "access_token": "at_ok",
        "refresh_token": "rt_ok",
        "expires_in": 3600,
        "scope": "repo read:user",
    }

    with (
        patch(
            "jentic_one.control.services.integrations.flow_handlers.auth_code."
            "OAuthClientCredentialRepository.get_by_credential",
            new_callable=AsyncMock,
            return_value=occ,
        ),
        idp_transport(post=httpx.Response(200, json=token_response)) as mock_client,
    ):
        tokens = await handler.complete_from_callback(row, code="the-code")
        posted_payload = dict(parse_qsl(mock_client[-1].content.decode()))

    assert tokens.access_token == "at_ok"
    assert tokens.refresh_token == "rt_ok"
    assert tokens.expires_in == 3600
    # Auth-code trusts the vendor's ``scope`` field (unlike device flow,
    # which reads it from the confirmed aux row) — RFC 6749 §5.1 says
    # the server SHOULD echo the granted set.
    assert tokens.granted_scopes == ["repo", "read:user"]
    # RFC 6749 §4.1.3 payload — confidential client sends client_secret.
    assert posted_payload["grant_type"] == "authorization_code"
    assert posted_payload["code"] == "the-code"
    assert posted_payload["client_id"] == "app-client"
    assert posted_payload["client_secret"] == "app-secret"  # pragma: allowlist secret


@pytest.mark.asyncio()
async def test_complete_from_callback_raises_when_no_client_credentials() -> None:
    ctx = _make_context()
    handler = AuthCodeFlowHandler(ctx)
    with (
        patch(
            "jentic_one.control.services.integrations.flow_handlers.auth_code."
            "OAuthClientCredentialRepository.get_by_credential",
            new_callable=AsyncMock,
            return_value=None,
        ),
        pytest.raises(AuthCodeExchangeError, match="no oauth_client_credentials"),
    ):
        await handler.complete_from_callback(_row(), code="c")


@pytest.mark.asyncio()
async def test_complete_from_callback_raises_on_non_200() -> None:
    ctx = _make_context()
    handler = AuthCodeFlowHandler(ctx)
    occ = MagicMock()
    occ.client_id = "app-client"
    occ.encrypted_client_secret = await ctx.encryption.encrypt(
        "app-secret", context=credential_client_secret_context("cred_1")
    )
    occ.token_url = "https://idp.example.com/token"
    with (
        patch(
            "jentic_one.control.services.integrations.flow_handlers.auth_code."
            "OAuthClientCredentialRepository.get_by_credential",
            new_callable=AsyncMock,
            return_value=occ,
        ),
        idp_transport(post=httpx.Response(400, text="bad_request")),
        pytest.raises(AuthCodeExchangeError, match="HTTP 400"),
    ):
        await handler.complete_from_callback(_row(), code="c")


@pytest.mark.asyncio()
async def test_complete_from_callback_raises_when_no_access_token() -> None:
    ctx = _make_context()
    handler = AuthCodeFlowHandler(ctx)
    occ = MagicMock()
    occ.client_id = "app-client"
    occ.encrypted_client_secret = await ctx.encryption.encrypt(
        "app-secret", context=credential_client_secret_context("cred_1")
    )
    occ.token_url = "https://idp.example.com/token"
    with (
        patch(
            "jentic_one.control.services.integrations.flow_handlers.auth_code."
            "OAuthClientCredentialRepository.get_by_credential",
            new_callable=AsyncMock,
            return_value=occ,
        ),
        idp_transport(post=httpx.Response(200, json={"scope": "x"})),
        pytest.raises(AuthCodeExchangeError, match="no access_token"),
    ):
        await handler.complete_from_callback(_row(), code="c")


async def _occ_for(ctx: Context, token_url: str) -> MagicMock:
    occ = MagicMock()
    occ.client_id = "app-client"
    occ.encrypted_client_secret = await ctx.encryption.encrypt(
        "app-secret", context=credential_client_secret_context("cred_1")
    )
    occ.token_url = token_url
    return occ


def _addrinfo(ip: str) -> list[tuple[object, ...]]:
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 0))]


_GET_BY_CREDENTIAL = (
    "jentic_one.control.services.integrations.flow_handlers.auth_code."
    "OAuthClientCredentialRepository.get_by_credential"
)


@pytest.mark.asyncio()
async def test_complete_from_callback_refuses_unsafe_token_url() -> None:
    # A tampered token_url pointing at a blocked address is refused before any
    # HTTP client is built, so the client secret is never sent.
    ctx = _make_context()
    handler = AuthCodeFlowHandler(ctx)
    occ = await _occ_for(ctx, "http://127.0.0.1/token")
    with (
        patch(_GET_BY_CREDENTIAL, new_callable=AsyncMock, return_value=occ),
        idp_transport() as mock_client,
    ):
        with pytest.raises(AuthCodeExchangeError, match="unsafe upstream URL"):
            await handler.complete_from_callback(_row(), code="c")
        assert not mock_client


@pytest.mark.asyncio()
@pytest.mark.usefixtures("uncached_dns")
async def test_complete_from_callback_refuses_token_host_rebinding_at_connect() -> None:
    # Pre-flight validation sees a public address; the connect-time resolution
    # answers with a blocked one. The pinned transport refuses before sending.
    ctx = _make_context()
    handler = AuthCodeFlowHandler(ctx)
    occ = await _occ_for(ctx, "https://idp.example.com/token")
    answers = iter([_addrinfo("93.184.216.34"), _addrinfo("169.254.169.254")])
    sent = AsyncMock()
    with (
        patch(_GET_BY_CREDENTIAL, new_callable=AsyncMock, return_value=occ),
        patch.object(socket, "getaddrinfo", side_effect=lambda *_a, **_k: next(answers)),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", sent),
        pytest.raises(AuthCodeExchangeError, match="unsafe upstream URL"),
    ):
        await handler.complete_from_callback(_row(), code="c")
    sent.assert_not_awaited()


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    ("ip", "refused"),
    [
        pytest.param("93.184.216.34", False, id="public"),
        pytest.param("10.0.0.1", True, id="blocked"),
    ],
)
async def test_complete_from_callback_resolves_token_host_off_the_event_loop(
    ip: str, refused: bool
) -> None:
    # Pins #1734: the token host lookup runs in a worker thread, never on the
    # event-loop thread. A blocked answer is refused before any request; a
    # public one is resolved once, shared by the pre-flight check and the pin.
    ctx = _make_context()
    handler = AuthCodeFlowHandler(ctx)
    occ = await _occ_for(ctx, "https://idp.example.com/token")
    loop_thread = threading.get_ident()
    lookup_threads: list[int] = []
    seen: list[httpx.Request] = []

    def _resolve(*_a: object, **_k: object) -> list[tuple[object, ...]]:
        lookup_threads.append(threading.get_ident())
        return _addrinfo(ip)

    async def _send(_self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"access_token": "at_ok"}, request=request)

    with (
        patch(_GET_BY_CREDENTIAL, new_callable=AsyncMock, return_value=occ),
        patch.object(socket, "getaddrinfo", side_effect=_resolve),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", _send),
    ):
        if refused:
            with pytest.raises(AuthCodeExchangeError, match="unsafe upstream URL"):
                await handler.complete_from_callback(_row(), code="c")
        else:
            await handler.complete_from_callback(_row(), code="c")

    assert len(lookup_threads) == 1
    assert loop_thread not in lookup_threads
    assert len(seen) == (0 if refused else 1)


@pytest.mark.asyncio()
async def test_complete_from_callback_connects_to_the_validated_address() -> None:
    # The happy path goes through the always-pinned transport: the request is
    # sent to the resolved public IP while Host and TLS SNI keep the vendor name.
    ctx = _make_context()
    handler = AuthCodeFlowHandler(ctx)
    occ = await _occ_for(ctx, "https://idp.example.com/token")
    seen: list[httpx.Request] = []

    async def _send(_self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"access_token": "at_ok"}, request=request)

    with (
        patch(_GET_BY_CREDENTIAL, new_callable=AsyncMock, return_value=occ),
        patch.object(socket, "getaddrinfo", return_value=_addrinfo("93.184.216.34")),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", _send),
    ):
        tokens = await handler.complete_from_callback(_row(), code="c")

    assert tokens.access_token == "at_ok"
    assert len(seen) == 1
    assert seen[0].url.host == "93.184.216.34"
    assert seen[0].headers["Host"] == "idp.example.com"
    assert seen[0].extensions["sni_hostname"] == "idp.example.com"


_INTERNAL_TOKEN_URL = "https://idp.corp.internal/token"


@pytest.mark.asyncio()
async def test_complete_from_callback_reaches_control_egress_allowlisted_idp_pinned() -> None:
    # The handler reads the allowlist from ``ctx.config``: an in-network token
    # endpoint named by ``control.egress`` passes the pre-flight check and is
    # reached at the validated IP, with Host / SNI kept as the name.
    ctx = _make_context(
        control_egress=ControlEgressConfig(
            allowed_private_subnets=["10.50.0.0/16"], allowed_internal_domains=[".corp.internal"]
        )
    )
    occ = await _occ_for(ctx, _INTERNAL_TOKEN_URL)
    seen: list[httpx.Request] = []

    async def _send(_self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"access_token": "at_ok"}, request=request)

    with (
        patch(_GET_BY_CREDENTIAL, new_callable=AsyncMock, return_value=occ),
        patch.object(socket, "getaddrinfo", return_value=_addrinfo("10.50.0.7")),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", _send),
    ):
        tokens = await AuthCodeFlowHandler(ctx).complete_from_callback(_row(), code="c")

    assert tokens.access_token == "at_ok"
    assert [(r.url.host, r.headers["Host"]) for r in seen] == [("10.50.0.7", "idp.corp.internal")]


@pytest.mark.parametrize(
    "control_egress",
    [
        None,
        ControlEgressConfig(
            allowed_private_subnets=["10.60.0.0/16"], allowed_internal_domains=[".corp.internal"]
        ),
    ],
    ids=["no-allowlist", "subnet-not-allowlisted"],
)
@pytest.mark.asyncio()
async def test_complete_from_callback_refuses_idp_outside_control_egress(
    control_egress: ControlEgressConfig | None,
) -> None:
    ctx = _make_context(control_egress=control_egress)
    occ = await _occ_for(ctx, _INTERNAL_TOKEN_URL)
    with (
        patch(_GET_BY_CREDENTIAL, new_callable=AsyncMock, return_value=occ),
        patch.object(socket, "getaddrinfo", return_value=_addrinfo("10.50.0.7")),
        idp_transport() as mock_client,
        pytest.raises(AuthCodeExchangeError, match="unsafe upstream URL"),
    ):
        await AuthCodeFlowHandler(ctx).complete_from_callback(_row(), code="c")
    assert not mock_client


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    ("raw_authorize_url", "expected_preserved", "expected_fragment"),
    [
        ("https://idp.example.com/authorize", {}, ""),
        ("https://idp.example.com/authorize?audience=api", {"audience": ["api"]}, ""),
        (
            "https://idp.example.com/authorize?tenant=t1&resource=https%3A%2F%2Fapi.example%2Fv1&blank=",
            {"tenant": ["t1"], "resource": ["https://api.example/v1"], "blank": [""]},
            "",
        ),
        (
            "https://idp.example.com/authorize?audience=api&state=fixed&client_id=shadow#frag",
            {"audience": ["api"]},
            "frag",
        ),
    ],
)
async def test_begin_merges_existing_query_and_overrides_security_params(
    raw_authorize_url: str,
    expected_preserved: dict[str, list[str]],
    expected_fragment: str,
) -> None:
    ctx = _make_context()
    handler = AuthCodeFlowHandler(ctx)
    app = SessionApp(
        flow_kind="authorization_code",
        client_id="app-client",
        client_secret_provider=_static_secret,
        default_scopes=[],
        registration_id=None,
        authorize_url=raw_authorize_url,
        token_url="https://idp.example.com/token",
    )
    result = await handler.begin(_row(), app=app, confirmed_scopes=["read", "write"])
    assert isinstance(result, AuthCodeBeginResult)
    parsed = urlparse(result.authorize_url)
    assert parsed.fragment == expected_fragment
    params = parse_qs(parsed.query, keep_blank_values=True)
    for k, v in expected_preserved.items():
        assert params[k] == v
    assert params["client_id"] == ["app-client"]
    assert params["response_type"] == ["code"]
    assert params["redirect_uri"] == ["https://app.example.com/credentials/oauth/callback"]
    assert params["scope"] == ["read write"]
    assert params["code_challenge_method"] == ["S256"]
    assert len(params["code_challenge"]) == 1
    assert len(params["state"]) == 1
    assert params["state"][0] != "fixed"


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    ("body_text", "expected_error_slug"),
    [
        (
            '{"error":"invalid_grant","access_token":"live-secret-at","refresh_token":"live-secret-rt",'
            f'"client_secret":"{_LIVE_CLIENT_SECRET}","code":"live-code"}}',
            "invalid_grant",
        ),
        (
            "access_token=live-secret-at&refresh_token=live-secret-rt&client_secret=live-cs&code=live-code&error=live-secret-at",
            None,
        ),
        (
            '{"error":"live-secret-at","access_token":"live-secret-at"}',
            None,
        ),
    ],
)
async def test_non_200_token_response_never_logs_raw_secret_bearing_body(
    body_text: str,
    expected_error_slug: str | None,
) -> None:
    ctx = _make_context()
    handler = AuthCodeFlowHandler(ctx)
    occ = await _occ_for(ctx, "https://idp.example.com/token")

    with (
        patch(_GET_BY_CREDENTIAL, new_callable=AsyncMock, return_value=occ),
        idp_transport(post=httpx.Response(400, text=body_text)),
        structlog.testing.capture_logs() as captured,
        pytest.raises(AuthCodeExchangeError, match="HTTP 400"),
    ):
        await handler.complete_from_callback(_row(), code="live-code")

    assert len(captured) == 1
    redacted = redact_event(None, "warning", dict(captured[0]))
    rendered = str(redacted)
    for secret_marker in ("live-secret-at", "live-secret-rt", "live-cs", "live-code"):
        assert secret_marker not in rendered
    assert "body_snippet" not in redacted
    assert redacted.get("error") == expected_error_slug


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    "bad_expires_in",
    [None, "not-a-number", "", 0, -5, True, False, 3600.5, 10**20, "²", "9" * 5_000],
)
async def test_complete_from_callback_rejects_malformed_or_zero_expires_in(
    bad_expires_in: object,
) -> None:
    ctx = _make_context()
    handler = AuthCodeFlowHandler(ctx)
    occ = await _occ_for(ctx, "https://idp.example.com/token")
    with (
        patch(_GET_BY_CREDENTIAL, new_callable=AsyncMock, return_value=occ),
        idp_transport(
            post=httpx.Response(200, json={"access_token": "at_ok", "expires_in": bad_expires_in})
        ),
        pytest.raises(AuthCodeExchangeError, match="expires_in"),
    ):
        await handler.complete_from_callback(_row(), code="c")


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    ("payload", "expected_expires_in"),
    [
        ({"access_token": "at_ok"}, None),
        ({"access_token": "at_ok", "expires_in": "3600"}, 3600),
    ],
)
async def test_complete_from_callback_preserves_omitted_or_numeric_string_expires_in(
    payload: dict[str, object],
    expected_expires_in: int | None,
) -> None:
    ctx = _make_context()
    handler = AuthCodeFlowHandler(ctx)
    occ = await _occ_for(ctx, "https://idp.example.com/token")
    with (
        patch(_GET_BY_CREDENTIAL, new_callable=AsyncMock, return_value=occ),
        idp_transport(post=httpx.Response(200, json=payload)),
    ):
        tokens = await handler.complete_from_callback(_row(), code="c")
    assert tokens.expires_in == expected_expires_in


@pytest.mark.asyncio()
async def test_exchange_oversized_body_fails_closed() -> None:
    ctx = _make_context()
    handler = AuthCodeFlowHandler(ctx)
    occ = await _occ_for(ctx, "https://idp.example.com/token")
    huge = httpx.Response(200, json={"access_token": "at", "pad": "x" * (512 * 1024)})
    with (
        patch(_GET_BY_CREDENTIAL, new_callable=AsyncMock, return_value=occ),
        idp_transport(post=huge),
        pytest.raises(AuthCodeExchangeError, match="too_large"),
    ):
        await handler.complete_from_callback(_row(), code="c")


@pytest.mark.asyncio()
async def test_exchange_drip_feed_fails_closed_at_total_deadline() -> None:
    class _Drip(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            while True:
                await asyncio.sleep(0.05)
                yield b" "

    ctx = _make_context()
    handler = AuthCodeFlowHandler(ctx)
    occ = await _occ_for(ctx, "https://idp.example.com/token")
    transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=_Drip()))
    with (
        patch(_GET_BY_CREDENTIAL, new_callable=AsyncMock, return_value=occ),
        patch(
            "jentic_one.control.services.integrations.flow_handlers.auth_code.idp_request",
            partial(idp_request, deadline_s=0.5),
        ),
        patch(
            "jentic_one.shared.http.idp_client.build_always_pinned_transport",
            return_value=transport,
        ),
        pytest.raises(AuthCodeExchangeError, match="token endpoint timeout"),
    ):
        await handler.complete_from_callback(_row(), code="c")


@pytest.mark.asyncio()
async def test_seal_client_secret_encrypts_for_the_credential() -> None:
    """The config-source secret is encrypted before the caller's transaction opens."""
    ctx = _make_context()
    sealed = await seal_client_secret(ctx, _app(), credential_id="cred_1")

    assert sealed.encrypted_client_secret is not None
    plaintext = await ctx.encryption.decrypt(
        sealed.encrypted_client_secret, context=credential_client_secret_context("cred_1")
    )
    assert plaintext == "app-secret"  # pragma: allowlist secret


@pytest.mark.asyncio()
async def test_seal_client_secret_leaves_a_registration_app_unchanged() -> None:
    app = dataclasses.replace(_app(), registration_id="oar_1")
    assert await seal_client_secret(_make_context(), app, credential_id="cred_1") is app


@pytest.mark.asyncio()
async def test_prepare_refuses_to_encrypt_inside_the_transaction() -> None:
    """An unsealed config-source app fails instead of waiting on the backend in-txn."""
    with pytest.raises(ValueError, match="seal_client_secret"):
        await AuthCodeFlowHandler(_make_context()).prepare(
            MagicMock(),
            credential_id="cred_1",
            app=_app(),
            requested_scopes=[],
            created_by="usr_alice",
        )

"""Unit tests for the broker's outbound-auth step, sync and async (#1957).

The sync router (``_apply_injection``) and the async worker
(``ExecutionHandler``) both apply injected auth through
``shared.http.injection.apply_injection``. The parity tests pin that a call
sent inline and the same call sent with ``Prefer: respond-async`` reach the
upstream with identical URL and headers, for header, query and cookie
credentials, with and without upstream-scoped cookies.
"""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request

from jentic_one.broker.core.errors import AsyncCookieEncryptionUnavailableError
from jentic_one.broker.core.proxy_headers import replay_headers
from jentic_one.broker.core.schemas import ExecuteRequestContext
from jentic_one.broker.web.routers.execute import (
    _apply_injection,
    _async_job_payload,
    _captured_cookie,
)
from jentic_one.shared.config import EncryptionConfig
from jentic_one.shared.crypto import LocalEncryptionService
from jentic_one.shared.crypto.contexts import cookie_context, held_payload_context
from jentic_one.shared.http.injection import (
    clear_upstream_cookie_scopes,
    format_cookie_scope_key,
    record_upstream_set_cookie,
    reset_current_cookie_scope,
    set_current_cookie_scope,
)
from jentic_one.shared.jobs.execution_handler import ExecutionHandler
from jentic_one.shared.jobs.hold import ENCRYPTED_PAYLOAD_KEY, INBOUND_COOKIE_PAYLOAD_KEY
from jentic_one.shared.jobs.protocols import (
    ActorAuthority,
    InjectedAuth,
    QueuedExecutionRequest,
    QueuedExecutionVerdict,
    UpstreamExecRequest,
    UpstreamExecResult,
)
from tests.unit.fake_tx import SessionScope

_URL = "https://api.example.com/v1/things?page=2"
_ENCRYPTION = LocalEncryptionService(
    EncryptionConfig.model_validate(
        {
            "active_id": "v1",
            "entries": [{"id": "v1", "material": base64.b64encode(b"k" * 32).decode()}],
        }
    )
)


def _request(*, cookies: list[str] | None = None, scope_key: str | None = None) -> Request:
    # These fixtures model cookies returned by this upstream on an earlier call,
    # recorded under ``scope_key`` (the current cookie scope when ``None``).
    # Unknown cookies are intentionally rejected; isolation is covered separately.
    for cookie in cookies or []:
        for pair in cookie.split(";"):
            record_upstream_set_cookie(_URL, f"{pair.strip()}; Path=/", scope_key=scope_key)
    raw: list[tuple[bytes, bytes]] = [
        (b"host", b"broker.local:8080"),
        (b"content-type", b"application/json"),
        (b"accept", b"application/json"),
        (b"notion-version", b"2022-06-28"),
        (b"prefer", b"respond-async"),
        (b"jentic-credential-id", b"cred_1"),
    ]
    raw.extend((b"cookie", value.encode()) for value in cookies or [])
    scope = {
        "type": "http",
        "method": "POST",
        "scheme": "http",
        "server": ("broker.local", 8080),
        "path": "/api.example.com/v1/things",
        "raw_path": b"/api.example.com/v1/things",
        "root_path": "",
        "query_string": b"page=2",
        "headers": raw,
    }
    return Request(scope)


def _keyed_ctx(*, keyset: bool = True) -> Any:
    """The two ``Context`` members ``_captured_cookie`` reads."""
    return SimpleNamespace(encryption_enabled=keyset, encryption=_ENCRYPTION if keyset else None)


# --- sync router ------------------------------------------------------------


def test_sync_header_creds_overlay_the_forwarded_headers() -> None:
    auth = InjectedAuth(headers={"X-Api-Key": "k"}, query_params={}, cookies={})
    url, headers = _apply_injection(_URL, auth, _request())
    assert url == _URL
    assert headers["X-Api-Key"] == "k"
    assert headers["content-type"] == "application/json"
    # Hop-by-hop and broker-consumed headers are filtered before injection.
    assert "host" not in headers
    assert "jentic-credential-id" not in headers


def test_sync_query_creds_merge_into_url() -> None:
    auth = InjectedAuth(headers={}, query_params={"api_key": "k"}, cookies={})
    url, _ = _apply_injection(_URL, auth, _request())
    assert url == f"{_URL}&api_key=k"


def test_sync_cookie_creds_append_to_the_forwarded_cookie_in_one_header() -> None:
    auth = InjectedAuth(headers={}, query_params={}, cookies={"session": "s"})
    _, headers = _apply_injection(_URL, auth, _request(cookies=["forwarded=1"]))
    cookie_headers = {k: v for k, v in headers.items() if k.lower() == "cookie"}
    assert cookie_headers == {"Cookie": "forwarded=1; session=s"}


def test_sync_split_cookie_fields_are_all_kept() -> None:
    auth = InjectedAuth(headers={}, query_params={}, cookies={"session": "s"})
    _, headers = _apply_injection(_URL, auth, _request(cookies=["a=1", "b=2"]))
    assert headers["Cookie"] == "a=1; b=2; session=s"


def test_sync_cookie_creds_set_when_no_inbound_cookie() -> None:
    auth = InjectedAuth(headers={}, query_params={}, cookies={"session": "s"})
    _, headers = _apply_injection(_URL, auth, _request())
    assert headers["Cookie"] == "session=s"


# --- async capture ----------------------------------------------------------


async def test_async_payload_keeps_the_cookie_only_as_ciphertext() -> None:
    request = _request(cookies=["sid=agent-session"])
    payload = _async_job_payload(
        ExecuteRequestContext(upstream_url=_URL, method="POST", trace_id="ab" * 16),
        execution_id="exec_1",
        origin="api",
        headers=replay_headers(request.headers),
        inbound_cookie_enc=await _captured_cookie(request, _keyed_ctx(), execution_id="exec_1"),
    )
    assert "agent-session" not in json.dumps(payload)
    assert "cookie" not in payload["headers"]
    assert (
        await _ENCRYPTION.decrypt(
            payload[INBOUND_COOKIE_PAYLOAD_KEY], context=cookie_context(execution_id="exec_1")
        )
        == "sid=agent-session"
    )


async def test_async_payload_without_a_cookie_has_no_cookie_key() -> None:
    request = _request()
    assert await _captured_cookie(request, _keyed_ctx(), execution_id="exec_1") is None
    payload = _async_job_payload(
        ExecuteRequestContext(upstream_url=_URL, method="POST", trace_id="ab" * 16),
        execution_id="exec_1",
        origin="api",
        inbound_cookie_enc=None,
    )
    assert INBOUND_COOKIE_PAYLOAD_KEY not in payload


async def test_async_capture_without_a_keyset_fails_closed() -> None:
    with pytest.raises(AsyncCookieEncryptionUnavailableError):
        await _captured_cookie(
            _request(cookies=["sid=1"]), _keyed_ctx(keyset=False), execution_id="exec_1"
        )


# --- sync / async parity ----------------------------------------------------


class _RecordingExecutor:
    def __init__(self) -> None:
        self.last_request: UpstreamExecRequest | None = None

    async def execute(self, request: UpstreamExecRequest, *, db: Any) -> UpstreamExecResult:
        self.last_request = request
        return UpstreamExecResult(status_code=200, body=b"", content_type=None, duration_ms=1)


class _FixedInjector:
    def __init__(self, injection: InjectedAuth) -> None:
        self._injection = injection

    async def take_use(self, **_: Any) -> None:
        return None

    async def inject(self, **_: Any) -> InjectedAuth:
        return self._injection


class _AllowAll:
    async def authorize(self, request: QueuedExecutionRequest) -> QueuedExecutionVerdict:
        return QueuedExecutionVerdict(allowed=True)


class _ActiveActor:
    async def authority(
        self, *, actor_id: str, actor_type: str, permission: str, **_lineage: Any
    ) -> ActorAuthority:
        return ActorAuthority(active=True, holds_permission=True)


class _FakeSession:
    """The handler touches the session only through best-effort event writes."""


async def _async_outbound(
    request: Request, injection: InjectedAuth, *, held: bool = False
) -> tuple[str, dict[str, str]]:
    """Enqueue ``request`` as the async route does, then run it as the worker does.

    ``held`` wraps the payload the way ``_handle_hold`` does: the whole payload,
    cookie ciphertext included, encrypted again under ``ENCRYPTED_PAYLOAD_KEY``.
    """
    payload: dict[str, Any] = _async_job_payload(
        ExecuteRequestContext(
            upstream_url=_URL,
            method="POST",
            trace_id="ab" * 16,
            api_vendor="example.com",
            api_name="example",
            api_version="1",
        ),
        execution_id="exec_parity",
        origin="api",
        headers=replay_headers(request.headers),
        inbound_cookie_enc=await _captured_cookie(
            request, _keyed_ctx(), execution_id="exec_parity"
        ),
        auth_token_sha256="abcd" * 16,
        auth_method="access_token",
    )
    if held:
        payload = {
            ENCRYPTED_PAYLOAD_KEY: await _ENCRYPTION.encrypt(
                json.dumps(payload), context=held_payload_context(execution_id="exec_parity")
            )
        }
    executor = _RecordingExecutor()
    handler = ExecutionHandler(
        executor=executor,
        credential_injector=_FixedInjector(injection),
        execution_authorizer=_AllowAll(),
        actor_status=_ActiveActor(),
        encryption=_ENCRYPTION,
    )
    await handler.execute(
        "job_parity",
        SessionScope(_FakeSession()),
        payload=payload,
        created_by="agnt_parity",
        actor_type="agent",
        job_execution_id="exec_parity",
    )
    sent = executor.last_request
    assert sent is not None
    return sent.url, sent.headers


_QUERY_CRED = {"api_key": "qval"}  # pragma: allowlist secret

#: The cookie scope the sync route sets for the parity actor: its id, and no
#: credential id because these injections carry none.
_PARITY_SCOPE = format_cookie_scope_key("agnt_parity")


def _sync_outbound(injection: InjectedAuth, request: Request) -> tuple[str, dict[str, str]]:
    """Apply ``injection`` the way the sync route does, under the caller's cookie scope."""
    token = set_current_cookie_scope(_PARITY_SCOPE)
    try:
        return _apply_injection(_URL, injection, request)
    finally:
        reset_current_cookie_scope(token)


def _lowered(headers: dict[str, str]) -> dict[str, str]:
    lowered = {name.lower(): value for name, value in headers.items()}
    assert len(lowered) == len(headers), f"a header is sent twice: {headers}"
    return lowered


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "injection",
    [
        InjectedAuth(headers={"X-Api-Key": "hval"}, query_params={}, cookies={}),
        InjectedAuth(headers={}, query_params=_QUERY_CRED, cookies={}),
        InjectedAuth(headers={}, query_params={}, cookies={"session": "cval"}),
        InjectedAuth(
            headers={"Authorization": "Bearer tok"},
            query_params=_QUERY_CRED,
            cookies={"session": "cval"},
        ),
    ],
    ids=["header", "query", "cookie", "all"],
)
@pytest.mark.parametrize(
    "inbound_cookies",
    [[], ["sid=agent-session; theme=dark"], ["a=1", "b=2"]],
    ids=["no-inbound-cookie", "inbound-cookie", "split-inbound-cookie"],
)
async def test_sync_and_async_send_identical_upstream_requests(
    injection: InjectedAuth, inbound_cookies: list[str]
) -> None:
    sync_url, sync_headers = _sync_outbound(
        injection, _request(cookies=inbound_cookies, scope_key=_PARITY_SCOPE)
    )
    async_url, async_headers = await _async_outbound(
        _request(cookies=inbound_cookies, scope_key=_PARITY_SCOPE), injection
    )

    assert async_url == sync_url
    assert _lowered(async_headers) == _lowered(sync_headers)
    if inbound_cookies:
        assert _lowered(async_headers)["cookie"].startswith("; ".join(inbound_cookies))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "inbound_cookies",
    [[], ["sid=agent-session; theme=dark"], ["a=1", "b=2"]],
    ids=["no-inbound-cookie", "inbound-cookie", "split-inbound-cookie"],
)
async def test_held_payload_sends_the_same_upstream_request_as_sync(
    inbound_cookies: list[str],
) -> None:
    """A held job's cookie sits inside the encrypted payload; the worker unwraps
    the outer layer, then the cookie, and sends what the sync route sends."""
    injection = InjectedAuth(
        headers={"Authorization": "Bearer tok"},
        query_params=_QUERY_CRED,
        cookies={"session": "cval"},
    )
    sync_url, sync_headers = _sync_outbound(
        injection, _request(cookies=inbound_cookies, scope_key=_PARITY_SCOPE)
    )
    held_url, held_headers = await _async_outbound(
        _request(cookies=inbound_cookies, scope_key=_PARITY_SCOPE), injection, held=True
    )

    assert held_url == sync_url
    assert _lowered(held_headers) == _lowered(sync_headers)
    if inbound_cookies:
        assert _lowered(held_headers)["cookie"].startswith("; ".join(inbound_cookies))


@pytest.mark.asyncio
async def test_sync_async_and_held_strip_colliding_query_and_cookie_names() -> None:
    url = "https://api.example.com/v1/things?api_key=caller1&page=2&%61pi_key=caller2"
    injection = InjectedAuth(
        headers={"Authorization": "Bearer broker"},
        query_params={"api_key": "broker"},  # pragma: allowlist secret
        cookies={"session": "broker"},
    )
    req = _request(cookies=["session=caller1; sid=keep; %73ession=caller2"])
    sync_url, sync_headers = _apply_injection(url, injection, req)
    assert sync_url == "https://api.example.com/v1/things?page=2&api_key=broker"
    assert sync_headers["Cookie"] == "sid=keep; session=broker"


def test_sync_connection_nominated_cookie_dropped_before_cookie_injection() -> None:
    raw: list[tuple[bytes, bytes]] = [
        (b"host", b"broker.local:8080"),
        (b"connection", b"Cookie, X-Hop"),
        (b"cookie", b"caller_sid=1"),
        (b"x-hop", b"drop-me"),
        (b"accept", b"application/json"),
    ]
    scope = {
        "type": "http",
        "method": "GET",
        "scheme": "http",
        "server": ("broker.local", 8080),
        "path": "/api.example.com/v1/things",
        "raw_path": b"/api.example.com/v1/things",
        "root_path": "",
        "query_string": b"",
        "headers": raw,
    }
    request = Request(scope)
    auth = InjectedAuth(headers={}, query_params={}, cookies={"session": "broker"})
    _, headers = _apply_injection(_URL, auth, request)
    lowered = _lowered(headers)
    assert "x-hop" not in lowered
    assert "connection" not in lowered
    assert lowered["cookie"] == "session=broker"


@pytest.mark.asyncio
async def test_async_captured_cookie_filters_foreign_pairs_and_survives_worker_scope_reset() -> (
    None
):
    """Cookies filtered at enqueue for the target URL survive worker execution
    even when the worker runs in a separate process with an empty scope cache."""
    clear_upstream_cookie_scopes()
    record_upstream_set_cookie(_URL, "sid=allowed-session; Path=/v1")
    record_upstream_set_cookie("https://other.example.com/v1", "foreign=leaked; Path=/")

    raw: list[tuple[bytes, bytes]] = [
        (b"host", b"broker.local:8080"),
        (b"cookie", b"sid=allowed-session; foreign=leaked; unknown=untracked"),
    ]
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "http",
            "server": ("broker.local", 8080),
            "path": "/api.example.com/v1/things",
            "raw_path": b"/api.example.com/v1/things",
            "root_path": "",
            "query_string": b"page=2",
            "headers": raw,
        }
    )
    ctx_req = ExecuteRequestContext(
        upstream_url=_URL,
        method="POST",
        trace_id="ab" * 16,
        api_vendor="example.com",
        api_name="example",
        api_version="1",
    )
    captured = await _captured_cookie(
        request,
        _keyed_ctx(),
        execution_id="exec_worker_sep",
        upstream_url=ctx_req.upstream_url,
        server_variables_unresolved=ctx_req.server_variables_unresolved,
    )
    assert captured is not None
    assert (
        await _ENCRYPTION.decrypt(captured, context=cookie_context(execution_id="exec_worker_sep"))
        == "sid=allowed-session"
    )

    payload = _async_job_payload(
        ctx_req,
        execution_id="exec_worker_sep",
        origin="api",
        headers=replay_headers(request.headers),
        inbound_cookie_enc=captured,
        auth_token_sha256="abcd" * 16,
        auth_method="access_token",
    )
    assert payload.get("inbound_cookie_scoped") is True

    # Simulate a separate worker process that never saw the Set-Cookie response.
    clear_upstream_cookie_scopes()

    executor = _RecordingExecutor()
    handler = ExecutionHandler(
        executor=executor,
        credential_injector=_FixedInjector(
            InjectedAuth(headers={"Authorization": "Bearer tok"}, query_params={}, cookies={})
        ),
        execution_authorizer=_AllowAll(),
        actor_status=_ActiveActor(),
        encryption=_ENCRYPTION,
    )
    await handler.execute(
        "job_worker_sep",
        SessionScope(_FakeSession()),
        payload=payload,
        created_by="agnt_parity",
        actor_type="agent",
        job_execution_id="exec_worker_sep",
    )
    sent = executor.last_request
    assert sent is not None
    assert sent.headers.get("Cookie") == "sid=allowed-session"

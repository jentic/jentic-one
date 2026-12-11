"""The mounted ``/mcp`` ASGI app: gate, Origin check, bearer auth, transport.

A **stateless** Streamable HTTP endpoint (spec revision
2026-07-28 — no session state, no ``Mcp-Session-Id``, connection-independent
``tools/list``) built on the official ``mcp`` SDK's low-level ``Server`` +
``StreamableHTTPSessionManager(stateless=True)``, wrapped in a thin ASGI gate
that owns everything the platform — not the SDK — must decide:

- **The config gate.** ``server.mcp.enabled`` off keeps the path answering
  the framework's plain route-not-found 404 — or,
  when ``server.mcp.oauth.enabled`` is on, the RFC 9728 discovery challenge
  (401 + ``WWW-Authenticate: Bearer resource_metadata=…``) the challenge
  placeholder owned. The four on/off arms are pinned by tests
  (``tests/unit/mcp/test_mount_gate.py``).
- **Sub-path fall-through.** Only ``/mcp`` itself is served — the installer
  registers an exact-path ``Route``, never a prefix ``Mount``, so every
  sub-path (notably the ``/mcp/.well-known/…`` discovery probe variants,
  pinned by tests) keeps answering the framework's plain 404 in every arm
  and clients keep landing on the served RFC 8414 path-insertion documents.
- **Strict Origin validation** (spec §security, DNS-rebinding): a request
  carrying an ``Origin`` that is not a valid ``http``/``https`` web origin
  matching either the config-derived canonical origin
  (``auth.canonical_base_url``, else ``server.public_base_url`` — the same
  source the discovery documents build absolute URLs from) or loopback is
  refused with 403 before anything else runs. Non-HTTP(S) schemes
  (``capacitor://``, ``tauri://``, ``ws://``, etc.) always fail. The request's
  own ``Host`` header is never trusted — in the rebinding attack it is
  attacker-controlled. Absent ``Origin`` (non-browser clients — every real MCP
  client today) passes.
- **Bearer auth** reusing the identity-resolution LOGIC — the app-state
  ``verify_token`` the app factory installs (``install_platform_token_verifier``),
  which resolves ``jak_`` API keys (retired ``sak_`` ones are refused), ``at_``
  access tokens (including
  grant-channel bearers: actor=agent with ``oauth_grant_id``, resolved
  through the same gates as every REST call) — NOT the ``get_current_identity``
  FastAPI dependency: a Starlette mount is a separate ASGI app, so parent
  route dependencies never run here. A missing/invalid credential answers the
  same 401 challenge contract as the placeholder (the ``resource_metadata`` pointer riding
  only when the OAuth discovery surface is on to serve it) — EXCEPT a
  credential-less GET/HEAD, which answers the stream refusal (405) instead:
  this endpoint never offers a GET stream (stateless), so an unauthenticated
  GET could never receive one even after authenticating, and challenging it
  makes SDK-based proxy clients (``mcp-remote`` ≤ 0.8.3) launch concurrent
  OAuth flows off their fallback-test/main GET-stream arms that clobber each
  other's PKCE verifier — guaranteed ``invalid_grant``
  (https://github.com/jentic/jentic-one/issues/1256). A request that DOES
  present a credential (any ``Authorization`` header or API-key header, even
  a garbage one) keeps the challenge contract on every method.
- **The pre-auth whitelist**: ``tools/list``, the SDK's legacy ``initialize``
  fallback (+ ``notifications/initialized``), ``ping``, and the public
  ``skill://`` resource surface (listings AND reads — the same documents
  ``GET /skills/*`` serves without a credential) are served without a
  credential — a client can always discover the tool surface and read the
  skill set before authenticating. Everything else
  requires a resolved identity.
- **Session telemetry**: each authenticated POST feeds the
  windowed ``mcp.session_started`` emit — key = (agent identity x ``_meta``
  clientInfo x window), fire-and-forget
  (:func:`jentic_one.shared.events.mcp_session.schedule_mcp_http_session_emit`).

The resolved identity/credential ride to the tool handlers on the request's
ASGI ``scope["state"]`` (the SDK transport attaches the Starlette ``Request``
to each handler's ``ServerRequestContext.request``) — never a contextvar: the
stateless session manager runs handlers on a task group created at startup,
whose context predates the request.
"""

from __future__ import annotations

import json
from importlib.metadata import PackageNotFoundError, version
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlsplit

import mcp.types as mcp_types
from mcp.server import Server, ServerRequestContext
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.shared.exceptions import MCPError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import Receive, Scope, Send

from jentic_one.control.web.connect_limits import MCP_LIMITER_ATTR, connect_limiter
from jentic_one.mcp.approvals import client_capabilities
from jentic_one.mcp.resources import read_skill_resource, skill_resources
from jentic_one.mcp.spec import served_tools
from jentic_one.mcp.tools import CallEnv, dispatch_mcp_tool_call
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.config import effective_auth_base_url
from jentic_one.shared.context import Context
from jentic_one.shared.db.errors import (
    DB_UNAVAILABLE_RETRY_AFTER_S,
    DatabaseUnavailableError,
)
from jentic_one.shared.events.mcp_session import (
    SESSION_ID_HEADER,
    schedule_mcp_http_session_emit,
    valid_session_id_or_none,
)
from jentic_one.shared.logging import bind_request_actor
from jentic_one.shared.models.actors import Origin as ActorOrigin
from jentic_one.shared.web.links import deployment_base_url

#: The RFC 9728 protected-resource metadata path for the ``/mcp`` resource —
#: must stay in lockstep with ``auth/web/routers/discovery._MCP_PRM_PATH``.
MCP_PRM_PATH = "/.well-known/oauth-protected-resource/mcp"

#: JSON-RPC methods served WITHOUT a credential: discovery of the tool
#: surface, the spec's ping, the legacy-``initialize`` fallback pair, and the
#: public skill-resource surface (listings + reads). ``resources/read`` is
#: pre-auth because the readable set is the public skill set and NOTHING
#: else — the same documents ``GET /skills/*`` already serves without a
#: credential, so the pre-auth read adds zero new exposure. Three layers of
#: defense hold that property (``tests/unit/mcp/test_resources.py``):
#:
#: 1. **Resolver characterization (the proof)** — ``read_skill_resource`` is
#:    unit-characterized as three-armed by construction: every URI outside
#:    ``skill://<shipped name>`` + ``skill://<shipped name>/references/<file>``
#:    (lane-filtered: never a ``CLI_ONLY_REFERENCES`` file) + ``skill://index``
#:    raises -32002, and no branch of it can see a credential (it never reads
#:    identity), so its behavior is structurally identical pre- and post-auth.
#: 2. **Delegation pin (the structural lock)** — ``on_read_resource`` below
#:    is pinned to be a bare delegation to ``read_skill_resource``, so this
#:    module cannot grow a bypass arm without failing a test.
#: 3. **Probe battery (the tripwire)** — a mount-level battery of hostile
#:    URIs answers -32002 twice, credential-less and with a valid bearer.
#:
#: In SDK 2.1.1 every ``resources/read`` dispatches to the ONE handler
#: (there is no per-resource routing), so a future non-public resource would
#: need a NEW handler arm — no finite probe battery can prove such an arm
#: doesn't exist, so a new arm is exactly what code review plus this comment
#: must catch: if you are adding one, take ``resources/read`` back OFF this
#: whitelist first and re-review the pre-auth door. The arm has THREE doors,
#: not one: here in ``build_mcp_server`` (the delegation pin catches that),
#: inside ``read_skill_resource`` itself (``resources.py`` — a third resolver
#: arm passes both the pin and every probe, so review must watch that module
#: with the same eyes), or via the SDK's
#: ``Server.add_request_handler("resources/read", …)``, which replaces the
#: registered handler after ``build_mcp_server`` returns and bypasses this
#: module entirely (``tests/arch/test_mcp_handler_registration.py`` pins that
#: nothing under ``src/`` calls it).
PRE_AUTH_METHODS = frozenset(
    {
        "initialize",
        "notifications/initialized",
        "ping",
        "tools/list",
        "resources/list",
        "resources/read",
        "resources/templates/list",
    }
)

#: Bound on a buffered request body. The SDK transport's own bound is 4 MiB
#: (``max_request_body_size``); this only guards the pre-auth sniff.
_MAX_BUFFERED_BODY = 8 << 20

#: The spec 2026-07-28 ``_meta`` key an MCP client SHOULD stamp its identity
#: under on every request (there is no ``initialize`` to carry it anymore).
CLIENT_INFO_META_KEY = "io.modelcontextprotocol/clientInfo"


def _framework_404() -> Response:
    """Mirror the framework's route-not-found body exactly (the disabled-arm posture)."""
    return JSONResponse(status_code=404, content={"detail": "Not Found"})


def challenge_header(ctx: Context, request: Request) -> str:
    """The ``WWW-Authenticate`` challenge for this deployment's gate arms.

    With the OAuth discovery surface on, the exact challenge contract:
    ``Bearer resource_metadata="{base}{PRM}"`` — the RFC 9728 pointer a
    spec-following client walks. With it off there is no discovery document to
    point at (it 404s), so the challenge is a bare ``Bearer``: bearer-only
    deployments (jak_* keys / agent tokens) get the scheme without a dangling
    pointer.
    """
    if not ctx.config.server.mcp.oauth.enabled:
        return "Bearer"
    base = deployment_base_url(ctx.config, request)
    return f'Bearer resource_metadata="{base}{MCP_PRM_PATH}"'


def _unauthorized(ctx: Context, request: Request, method: str) -> Response:
    """The 401 challenge, preserving the placeholder's shape (HEAD: headers, no body)."""
    headers = {"WWW-Authenticate": challenge_header(ctx, request)}
    if method == "HEAD":
        return Response(status_code=401, headers=headers)
    return JSONResponse(status_code=401, content={"detail": "Unauthorized"}, headers=headers)


def _database_unavailable(method: str) -> Response:
    """The 503 for a credential the admin DB could not check (HEAD: headers, no body).

    Same Problem Details body as the REST surfaces' ``database_unavailable``;
    the static detail never echoes the driver error.
    """
    headers = {"Retry-After": str(DB_UNAVAILABLE_RETRY_AFTER_S)}
    if method == "HEAD":
        return Response(status_code=503, headers=headers)
    return JSONResponse(
        status_code=503,
        content={
            "type": "database_unavailable",
            "title": "Service Unavailable",
            "status": 503,
            "detail": "The database is temporarily unavailable; please retry.",
        },
        headers=headers,
        media_type="application/problem+json",
    )


def _stream_refusal(method: str) -> Response:
    """The GET-stream refusal: 405 + ``Allow: POST`` (HEAD: headers, no body).

    ``Allow`` advertises what the mount actually serves — POST only. The gate
    itself refuses GET (stateless: no server-initiated stream to offer), and
    the SDK transport refuses DELETE in stateless mode (no session to
    terminate), so neither belongs in the list. HEAD mirrors GET's status and
    headers without a body (RFC 9110 §9.3.2).
    """
    if method == "HEAD":
        return Response(status_code=405, headers={"Allow": "POST"})
    return JSONResponse(
        status_code=405,
        content={"detail": "Method Not Allowed"},
        headers={"Allow": "POST"},
    )


def _is_loopback_origin_host(hostname: str) -> bool:
    """``localhost`` or a literal loopback IP (``ipaddress``-parsed, so a
    public DNS name like ``127.0.0.1.evil.example`` never qualifies)."""
    if hostname == "localhost":
        return True
    try:
        return ip_address(hostname).is_loopback
    except ValueError:
        return False


def _origin_key(scheme: str, hostname: str, port: int | None) -> tuple[str, str, int | None]:
    """One web origin as a comparable (scheme, host, effective-port) triple."""
    if port is None:
        port = {"http": 80, "https": 443}.get(scheme)
    return (scheme, hostname, port)


def origin_allowed(ctx: Context, request: Request) -> bool:
    """Strict ``Origin`` validation (403 on mismatch — spec DNS-rebinding rule).

    Absent ``Origin`` passes (non-browser clients never send one). A present
    one must be a valid ``http``/``https`` web origin matching a trusted set
    derived from **server config only**: the canonical base URL's origin
    (``auth.canonical_base_url``, else ``server.public_base_url`` — the same
    source the discovery documents build their absolute URLs from), or an
    ``http``/``https`` loopback/localhost origin for local dev and local MCP
    bridges. Non-HTTP(S) schemes (``capacitor://``, ``tauri://``, ``ionic://``,
    ``file://``, ``ws://``), ``null``, userinfo, path/query/fragment suffixes,
    and invalid ports fail.

    The request's own ``Host`` header is deliberately NOT consulted: in the
    DNS-rebinding attack this check exists to stop, the browser resolves the
    attacker's name to this daemon's IP and sends a self-consistent
    ``Host`` + ``Origin`` pair — trusting ``Host`` would make the gate a
    no-op in exactly its threat model. (The SDK's ``TransportSecuritySettings``
    is a static exact-string allowlist that also enforces ``Host`` and runs
    inside the transport — after auth — so the platform gate keeps owning
    this check.)
    """
    origin = request.headers.get("origin")
    if origin is None:
        return True
    parts = urlsplit(origin)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.netloc:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if parts.path or parts.query or parts.fragment:
        return False
    try:
        hostname, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return False
    if not hostname or (port is not None and not (1 <= port <= 65535)):
        return False
    if _is_loopback_origin_host(hostname):
        return True
    canonical = effective_auth_base_url(ctx.config)
    if not canonical:
        return False
    canonical_parts = urlsplit(canonical)
    canonical_scheme = canonical_parts.scheme.lower()
    if canonical_scheme not in ("http", "https") or not canonical_parts.netloc:
        return False
    try:
        canonical_host = (canonical_parts.hostname or "").lower()
        canonical_port = canonical_parts.port
    except ValueError:
        return False
    if not canonical_host:
        return False
    return _origin_key(scheme, hostname, port) == _origin_key(
        canonical_scheme,
        canonical_host,
        canonical_port,
    )


def _body_methods(body: bytes) -> list[str] | None:
    """The JSON-RPC method name(s) in one POST body, or ``None`` if unreadable."""
    try:
        decoded = json.loads(body)
    except ValueError:
        return None
    if isinstance(decoded, dict):
        method = decoded.get("method")
        return [method] if isinstance(method, str) else None
    if isinstance(decoded, list):
        methods = []
        for item in decoded:
            method = item.get("method") if isinstance(item, dict) else None
            if not isinstance(method, str):
                return None
            methods.append(method)
        return methods or None
    return None


def request_client_info(body: bytes) -> tuple[str | None, str | None]:
    """The ``_meta`` clientInfo (name, version) in one POST body, if any.

    Spec 2026-07-28: clientInfo optionally rides each request's ``params._meta``
    under :data:`CLIENT_INFO_META_KEY` (a SHOULD — absent means client
    unknown). The bytes-level containment check keeps the per-request cost of
    the common no-clientInfo case to one scan instead of a JSON parse; a
    malformed body or a non-string field degrades to unknown, never an error
    (telemetry must not affect serving). Batched bodies yield the first
    request that carries one.
    """
    if CLIENT_INFO_META_KEY.encode() not in body:
        return (None, None)
    try:
        decoded = json.loads(body)
    except ValueError:
        return (None, None)
    for item in decoded if isinstance(decoded, list) else [decoded]:
        if not isinstance(item, dict):
            continue
        params = item.get("params")
        if not isinstance(params, dict):
            continue
        meta = params.get("_meta")
        if not isinstance(meta, dict):
            continue
        client_info = meta.get(CLIENT_INFO_META_KEY)
        if not isinstance(client_info, dict):
            continue
        name = client_info.get("name")
        version = client_info.get("version")
        return (
            name if isinstance(name, str) else None,
            version if isinstance(version, str) else None,
        )
    return (None, None)


# ── the SDK server (stateless; handlers read identity off the request state) ──


def _call_env(
    ctx: Context,
    sctx: ServerRequestContext[Any, Any],
    params: mcp_types.CallToolRequestParams | None = None,
) -> CallEnv:
    """Rebuild the per-call env the gate stashed on the request's ASGI state."""
    request = sctx.request
    state = getattr(request, "scope", {}).get("state", {}) if request is not None else {}
    identity = state.get("mcp_identity")
    credential = state.get("mcp_credential")
    if not isinstance(identity, Identity) or not isinstance(credential, str):
        # Structurally unreachable — the gate whitelists tools/call away from
        # the pre-auth path — but fail closed if a transport change breaks it.
        raise _auth_required_error()
    meta = params.meta if params is not None else None
    client_info = meta.get(CLIENT_INFO_META_KEY) if isinstance(meta, dict) else None
    if not isinstance(client_info, dict):
        client_info = {}
    name, version = client_info.get("name"), client_info.get("version")
    return CallEnv(
        ctx=ctx,
        identity=identity,
        credential=credential,
        base_url=state.get("mcp_base_url", ""),
        session_id=state.get("mcp_session_id"),
        client_capabilities=client_capabilities(meta),
        client_name=name if isinstance(name, str) else None,
        client_version=version if isinstance(version, str) else None,
        request_state=params.request_state if params is not None else None,
        protocol_version=sctx.protocol_version,
        catalog_auto_importer=state.get("mcp_catalog_auto_importer"),
        security_schemes_lookup=state.get("mcp_security_schemes_lookup"),
        connect_limiter=state.get("mcp_connect_limiter"),
    )


def _auth_required_error() -> Exception:
    return MCPError(-32001, "authentication required")


def _request_base_url(ctx: Context, sctx: ServerRequestContext[Any, Any]) -> str:
    """The deployment base URL for one handler's request, auth or not.

    The base-URL seam for the pre-auth index read: ``_stash_call_state`` only
    runs on the authenticated branch, so a pre-auth request has no
    ``mcp_base_url`` in ``scope["state"]``. Computed at the source instead —
    ``deployment_base_url`` over the SDK-attached Starlette request — the same
    function, same config inputs as the HTTP route's manifest, so the two
    manifests stamp identical URLs for identical requests. A request-less
    call is structurally unreachable on the mount; fall back to ``""``-based
    relative URLs rather than raising (the ``CallEnv.base_url`` default).
    """
    request = sctx.request
    if request is None:  # pragma: no cover - the transport always attaches it
        return ""
    return deployment_base_url(ctx.config, request)


def build_mcp_server(ctx: Context) -> Server[Any]:
    """Assemble the low-level SDK server for this deployment.

    Tools come from the pinned tool-surface spec (``jentic_one.mcp.spec``);
    ``tools/list`` is connection-independent (stateless — the same list for
    every caller). Resources are the public ``skill://`` surface
    (``jentic_one.mcp.resources``): the shipped skill set, its lane-filtered
    references, and the index, listed and read identically for every caller —
    ``on_read_resource`` is a bare delegation to the three-armed resolver
    (pinned; see the ``PRE_AUTH_METHODS`` comment for the layered defense).
    """

    async def on_list_tools(
        sctx: ServerRequestContext[Any, Any],
        params: mcp_types.PaginatedRequestParams | None,
    ) -> mcp_types.ListToolsResult:
        return mcp_types.ListToolsResult(tools=served_tools())

    async def on_call_tool(
        sctx: ServerRequestContext[Any, Any],
        params: mcp_types.CallToolRequestParams,
    ) -> mcp_types.CallToolResult | mcp_types.InputRequiredResult:
        env = _call_env(ctx, sctx, params)
        return await dispatch_mcp_tool_call(env, params.name, params.arguments)

    async def on_list_resources(
        sctx: ServerRequestContext[Any, Any],
        params: mcp_types.PaginatedRequestParams | None,
    ) -> mcp_types.ListResourcesResult:
        # Pagination: none — params are accepted and ignored, no nextCursor is
        # ever emitted (the served set is the shipped skills plus the index).
        return mcp_types.ListResourcesResult(resources=skill_resources())

    async def on_read_resource(
        sctx: ServerRequestContext[Any, Any],
        params: mcp_types.ReadResourceRequestParams,
    ) -> mcp_types.ReadResourceResult:
        # A BARE delegation to the three-armed resolver — pinned structurally
        # (test_resources.py) so no bypass arm can appear here unnoticed.
        return read_skill_resource(params.uri, _request_base_url(ctx, sctx))

    async def on_list_resource_templates(
        sctx: ServerRequestContext[Any, Any],
        params: mcp_types.PaginatedRequestParams | None,
    ) -> mcp_types.ListResourceTemplatesResult:
        # Deliberately empty: ``skill://<name>`` is a closed, enumerable set
        # fully described by resources/list — a URI template would advertise
        # an open namespace this server deliberately does not have.
        return mcp_types.ListResourceTemplatesResult(resource_templates=[])

    version = _package_version()
    return Server(
        "jentic-mcp",
        title="Jentic One",
        version=version,
        instructions=(
            "Jentic One tool server (daemon-native HTTP endpoint). Call whoami to see "
            "the agent identity, status, permissions, and credential bindings before "
            "requesting access or executing operations. Every tool result carries a "
            "top-level `instance` key identifying the Jentic One instance it came "
            "from. The flow is whoami → search_apis → inspect_operation → execute; "
            "never execute an operation just to probe whether you have access. "
            "The skill://jentic resource is the canonical guide to the whole flow "
            "(skill://index lists every skill document, and "
            "skill://jentic/references/mcp.md carries the MCP-lane detail); "
            "read it when unsure how the pieces fit together."
        ),
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
        on_list_resources=on_list_resources,
        on_read_resource=on_read_resource,
        on_list_resource_templates=on_list_resource_templates,
    )


def _package_version() -> str:
    try:
        return version("jentic-one")
    except PackageNotFoundError:  # pragma: no cover - dev checkouts always resolve
        return "0.0.0"


class McpChallengePlaceholder:
    """The challenge-placeholder contract for shapes serving auth WITHOUT control.

    The real mount rides control-plane shapes only, but the
    RFC 8414/9728 discovery documents ride the auth surface — a standalone
    auth deployment would serve the discovery documents while answering plain
    404 on ``/mcp`` itself, leaving the ``resource_metadata`` pointers
    dangling. This preserves exactly what the placeholder ships on the
    auth surface: with ``server.mcp.oauth.enabled`` every probe answers the
    discovery-chain 401 challenge; without it, the framework's plain 404.
    Never a transport — the resource itself lives where control lives.
    """

    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":  # pragma: no cover - routes only see http
            raise RuntimeError(f"McpChallengePlaceholder cannot handle {scope['type']!r}")
        request = Request(scope, receive)
        if self.ctx.config.server.mcp.oauth.enabled:
            response: Response = _unauthorized(self.ctx, request, scope["method"].upper())
        else:
            response = _framework_404()
        await response(scope, receive, send)


class McpMount:
    """The ASGI app mounted at ``/mcp``: gate → Origin → auth → SDK transport.

    Instantiated once per process by the installer; the session manager's task
    group is started/stopped by the container lifespan
    (:func:`jentic_one.mcp.installer.mcp_lifespan`).
    """

    def __init__(self, ctx: Context, parent_app: Any) -> None:
        self.ctx = ctx
        self.parent_app = parent_app
        self.server = build_mcp_server(ctx)
        self.session_manager = StreamableHTTPSessionManager(
            app=self.server,
            json_response=True,
            stateless=True,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":  # pragma: no cover - mounts only see http
            raise RuntimeError(f"McpMount cannot handle scope type {scope['type']!r}")
        response = await self._gate(scope, receive)
        if isinstance(response, Response):
            await response(scope, receive, send)
            return
        await self.session_manager.handle_request(scope, response, send)

    async def _gate(self, scope: Scope, receive: Receive) -> Response | Receive:
        """Run the platform checks; return a Response to short-circuit, or the
        (possibly replaying) receive to delegate to the SDK transport."""
        server_cfg = self.ctx.config.server.mcp
        request = Request(scope, receive)
        method = scope["method"].upper()

        if not server_cfg.enabled:
            if server_cfg.oauth.enabled:
                # The challenge-placeholder contract, verbatim: any probe answers
                # the discovery-chain 401 challenge.
                return _unauthorized(self.ctx, request, method)
            return _framework_404()

        if not origin_allowed(self.ctx, request):
            return JSONResponse(status_code=403, content={"detail": "Origin not allowed"})

        credential = self._extract_credential(request)
        body: bytes | None = None
        if method == "POST":
            body = await self._buffered_body(receive)
            if body is None:
                return JSONResponse(status_code=413, content={"detail": "Request body too large"})

        if credential is None:
            if method in ("GET", "HEAD") and not self._credential_offered(request):
                # A request that offers NO credential at all (no Authorization
                # header, no API-key header) gets the stream refusal, not the
                # challenge: this stateless endpoint never serves a GET stream
                # (the post-auth arm below answers the same 405), so there is
                # nothing a token would unlock and no reason to invite one.
                # Challenging here is what made SDK-based proxy clients
                # (mcp-remote ≤ 0.8.3) launch OAuth flows off their
                # fallback-test and main GET-stream arms concurrently with the
                # tools/call arm — one per-process `state`, a verifier file
                # keyed by state → flows clobber each other's PKCE verifier →
                # guaranteed invalid_grant. The 405 is the MCP Streamable HTTP
                # spec's own "server does not offer an SSE stream at this
                # endpoint" answer, which the SDK handles WITHOUT entering its
                # auth path — leaving only the POST-armed flow, the one that
                # actually awaits and consumes the auth code.
                # https://github.com/jentic/jentic-one/issues/1256
                # A GET that DOES present a credential — valid, expired, or
                # garbage — keeps today's contract exactly (challenge on
                # failure, 405 after successful auth).
                return _stream_refusal(method)
            methods = _body_methods(body) if body is not None else None
            pre_auth = (
                method == "POST"
                and methods is not None
                and all(m in PRE_AUTH_METHODS for m in methods)
            )
            if not pre_auth:
                return _unauthorized(self.ctx, request, method)
        else:
            try:
                identity = await self._resolve_identity(credential, request)
            except DatabaseUnavailableError:
                # The credential could not be checked (the admin DB is down):
                # refuse with a retryable 503, not the 401 challenge — a
                # challenge would send the client off to re-authenticate.
                return _database_unavailable(method)
            if identity is None:
                return _unauthorized(self.ctx, request, method)
            self._stash_call_state(scope, request, identity, credential)
            if body is not None:
                # Every authenticated POST may start a
                # (windowed) MCP session — the emit key is (agent identity x
                # clientInfo x window), clientInfo from this request's
                # ``_meta`` (absent → client unknown, mirroring stdio lane D).
                # Fire-and-forget; within a window the repeat cost is one
                # refused shared-state claim, and distinct clientInfo keys are
                # capped per (agent, window) so varying ``_meta`` per request
                # cannot mint a row per request.
                client_name, client_version = request_client_info(body)
                await schedule_mcp_http_session_emit(
                    self.ctx,
                    client_name=client_name,
                    client_version=client_version,
                    actor_id=identity.sub,
                    actor_type=identity.actor_type.value,
                )

        if method == "GET":
            # Never reaches the SDK transport: in stateless mode its
            # GET-as-SSE arm opens a stream no server-initiated message will
            # ever ride and that never ends — each such request would pin a
            # connection + task for the life of the process. json_response
            # mode governs POST responses only, so the gate owns this refusal.
            return _stream_refusal(method)

        if body is None:
            return receive
        return _replay_receive(body)

    def _extract_credential(self, request: Request) -> str | None:
        """API key header first, then Bearer (``shared.web.auth`` order)."""
        api_key = request.headers.get("x-jentic-api-key")
        if api_key:
            return api_key
        authorization = request.headers.get("authorization")
        if authorization and authorization.startswith("Bearer "):
            return authorization.removeprefix("Bearer ")
        return None

    def _credential_offered(self, request: Request) -> bool:
        """Whether the request presents ANY credential-bearing header.

        Deliberately broader than :meth:`_extract_credential`: a non-Bearer
        ``Authorization`` header (e.g. ``Basic``) yields no extractable
        credential, but the caller still ATTEMPTED to authenticate — such a
        request keeps the 401 challenge contract rather than the
        credential-less GET/HEAD stream refusal.
        """
        return bool(request.headers.get("authorization") or request.headers.get("x-jentic-api-key"))

    async def _resolve_identity(self, credential: str, request: Request) -> Identity | None:
        """The REST resolvers' verification logic, mount-side.

        Delegates to the app-state ``verify_token`` (the superset verifier the
        auth surface installs) so every platform token shape — jak_ keys
        (retired sak_ ones refused),
        ``at_`` access tokens including grant-channel bearers — resolves
        through exactly the gates the REST routes apply. Any failure is an
        invalid credential (401 challenge), mirroring ``resolve_identity`` —
        except ``DatabaseUnavailableError``, which propagates so the gate can
        answer 503: the credential was never judged, so it is not invalid.
        """
        verify_token = getattr(self.parent_app.state, "verify_token", None)
        if verify_token is None:  # pragma: no cover - installer requires auth wiring
            return None
        try:
            identity: Identity = await verify_token(credential, request)
        except DatabaseUnavailableError:
            raise
        except Exception:
            return None
        bind_request_actor(identity.actor_type.value, identity.sub)
        return identity

    def _stash_call_state(
        self, scope: Scope, request: Request, identity: Identity, credential: str
    ) -> None:
        """Ride the per-request call state to the handlers on ``scope.state``."""
        identity.origin = ActorOrigin.MCP
        state = scope.setdefault("state", {})
        state["mcp_identity"] = identity
        state["mcp_credential"] = credential
        state["mcp_base_url"] = deployment_base_url(self.ctx.config, request)
        state["mcp_session_id"] = valid_session_id_or_none(request.headers.get(SESSION_ID_HEADER))
        # The connect route's seams (control/web/deps.py): request_connection
        # threads the same process-level importer and registry lookup (for
        # registry-API targets) into ConnectSessionService.
        state["mcp_catalog_auto_importer"] = getattr(
            self.parent_app.state, "catalog_auto_importer", None
        )
        state["mcp_security_schemes_lookup"] = getattr(
            self.parent_app.state, "security_schemes_lookup", None
        )
        state["mcp_connect_limiter"] = connect_limiter(self.parent_app, MCP_LIMITER_ATTR)

    async def _buffered_body(self, receive: Receive) -> bytes | None:
        """Read the full request body (``None`` when it exceeds the bound)."""
        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":  # pragma: no cover - disconnect race
                break
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > _MAX_BUFFERED_BODY:
                return None
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        return b"".join(chunks)


def _replay_receive(body: bytes) -> Receive:
    """A receive channel replaying an already-buffered body to the transport."""
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    return receive


__all__ = [
    "MCP_PRM_PATH",
    "PRE_AUTH_METHODS",
    "McpChallengePlaceholder",
    "McpMount",
    "build_mcp_server",
]

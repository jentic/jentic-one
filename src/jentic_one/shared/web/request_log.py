"""Log every authenticated ``GET`` request, and tag request logs with the actor.

:class:`RequestLogMiddleware` wraps each app. For a ``GET`` that presents a
credential header it puts a :class:`_RequestLogSlot` in the ASGI scope; the
identity dependencies (:func:`jentic_one.shared.web.deps.resolve_identity`,
the broker's ``require_broker_identity`` and the MCP endpoint) fill it via
:func:`mark_authenticated` once the credential verifies. When the response
starts — or the request ends without one — a filled slot is emitted as one
``authenticated_request`` log event. How long those lines are kept is up to the
log sink.

A slot nobody filled means the request was anonymous, or its credential failed
to verify: nothing is logged.

:func:`mark_authenticated` also binds ``actor_type`` and ``actor_id`` into the
structlog context for every method, so each log line the request emits after
authentication carries the actor next to its ``request_id``. The middleware
unbinds them when the request ends.

Pure ASGI middleware for the same reason as
:class:`jentic_one.shared.web.cache_control.AuthenticatedResponseCacheMiddleware`:
it observes ``http.response.start`` without wrapping the downstream app in a
cancel scope (#627).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import structlog
from fastapi import FastAPI, Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from jentic_one.shared.logging import request_id_ctx
from jentic_one.shared.redaction import REDACTED, redact_sensitive_query, redact_value
from jentic_one.shared.web.cache_control import request_carries_credential

if TYPE_CHECKING:
    from jentic_one.shared.auth.identity import Identity
    from jentic_one.shared.context import Context

logger = structlog.get_logger(__name__)

#: ASGI scope key holding the request's :class:`_RequestLogSlot`.
_SCOPE_KEY = "jentic.request_log"
#: Event name of the per-request log line.
REQUEST_LOG_EVENT = "authenticated_request"
#: A broker path: ``/<scheme>://<authority>/<upstream path>``.
_BROKER_TARGET = re.compile(r"^/(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*:/+)(?P<rest>.*)$", re.DOTALL)
#: Upstream path segments that are safe to log verbatim: plain words and API versions.
_SAFE_SEGMENT = re.compile(r"^(?:[A-Za-z][A-Za-z_-]{0,31}|v?\d{1,3})$")
#: structlog context keys :func:`mark_authenticated` binds for the request.
_ACTOR_KEYS = ("actor_type", "actor_id")


@dataclass
class _RequestLogSlot:
    """Per-request holder the identity dependency fills once a credential verifies."""

    identity: Identity | None = None
    request_id: str | None = None
    written: bool = False


def mark_authenticated(request: Request, identity: Identity) -> None:
    """Note that ``request`` authenticated as ``identity``.

    Binds the actor into the structlog context for the rest of the request, and
    fills the request-log slot when the request is being logged.
    """
    structlog.contextvars.bind_contextvars(
        actor_type=identity.actor_type.value, actor_id=identity.sub
    )
    slot = request.scope.get(_SCOPE_KEY)
    if isinstance(slot, _RequestLogSlot):
        slot.identity = identity
        slot.request_id = request_id_ctx.get() or None


def _redact_broker_path(path: str) -> str:
    """Mask credentials in a broker target path (``/https://host/...``).

    Drops everything before the ``@`` in the authority (userinfo, with or
    without a password) and keeps only upstream path segments that are plain
    words or versions, so tokens embedded in the path (``/bot<token>/getMe``)
    never reach the log. Non-broker paths pass through unchanged.
    """
    match = _BROKER_TARGET.match(path)
    if match is None:
        return path
    authority, sep, tail = match.group("rest").partition("/")
    authority = authority.rsplit("@", 1)[-1]
    if not sep:
        return f"/{match.group('scheme')}{authority}"
    segments = [seg if _SAFE_SEGMENT.match(seg) or not seg else REDACTED for seg in tail.split("/")]
    return f"/{match.group('scheme')}{authority}/{'/'.join(segments)}"


def build_request_string(
    scope: Scope, *, query_redactor: Callable[[str], str] = redact_sensitive_query
) -> str:
    """The request's path plus query string, with sensitive data redacted."""
    # Read at the outermost app, where ``path`` is the full request path.
    path = str(redact_value(_redact_broker_path(scope.get("path", ""))))
    raw_query: bytes = scope.get("query_string", b"")
    if not raw_query:
        return path
    query = query_redactor(raw_query.decode("latin-1"))
    return f"{path}?{query}" if query else path


class RequestLogMiddleware:
    """Emit one ``authenticated_request`` log event per authenticated ``GET``."""

    def __init__(
        self,
        app: ASGIApp,
        owner: FastAPI,
        *,
        query_redactor: Callable[[str], str] = redact_sensitive_query,
    ) -> None:
        self._app = app
        self._owner = owner
        self._query_redactor = query_redactor

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        try:
            await self._handle(scope, receive, send)
        finally:
            # Bound by ``mark_authenticated``; keep them off the next request.
            structlog.contextvars.unbind_contextvars(*_ACTOR_KEYS)

    async def _handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("method") != "GET" or not request_carries_credential(scope.get("headers", [])):
            await self._app(scope, receive, send)
            return
        ctx: Context | None = getattr(self._owner.state, "ctx", None)
        if ctx is None or not ctx.config.request_log.enabled:
            await self._app(scope, receive, send)
            return

        slot = _RequestLogSlot()
        scope[_SCOPE_KEY] = slot
        request = build_request_string(scope, query_redactor=self._query_redactor)

        def _write(status_code: int | None) -> None:
            if slot.written or slot.identity is None:
                return
            slot.written = True
            logger.info(
                REQUEST_LOG_EVENT,
                method="GET",
                request=request,
                status_code=status_code,
                actor_type=slot.identity.actor_type.value,
                actor_id=slot.identity.sub,
                request_id=slot.request_id,
            )

        async def _send(message: Message) -> None:
            await send(message)
            if message["type"] == "http.response.start":
                _write(int(message["status"]))

        try:
            await self._app(scope, receive, _send)
        finally:
            # Log an authenticated request even if no response started.
            _write(None)


class RequestLoggingApp(FastAPI):
    """Observe responses from the entire FastAPI stack, including server errors."""

    def __init__(
        self, *, query_redactor: Callable[[str], str] = redact_sensitive_query, **kwargs: Any
    ) -> None:
        super().__init__(**kwargs)
        # Starlette's ServerErrorMiddleware sits outside all user middleware.
        self._request_log_app = RequestLogMiddleware(
            super().__call__, self, query_redactor=query_redactor
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._request_log_app(scope, receive, send)

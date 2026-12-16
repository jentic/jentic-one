"""Structured logging configuration using structlog."""

from __future__ import annotations

import logging
import re
import sys
import uuid
from collections.abc import MutableMapping
from contextvars import ContextVar
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import httpx
import structlog
from opentelemetry import trace
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from jentic_one.shared.config import AppConfig
from jentic_one.shared.redaction import redact_event, redact_url_query

request_id_ctx: ContextVar[str] = ContextVar("request_id", default="")

#: structlog context keys :func:`bind_request_actor` adds for the rest of a request.
_ACTOR_CONTEXT_KEYS = ("actor_type", "actor_id")

_REQUEST_ID_MAX_LENGTH = 128
_REQUEST_ID_PATTERN = re.compile(r"^[a-zA-Z0-9\-_]+$")


def add_otel_context(
    logger: Any, method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Inject trace_id and span_id from the active OpenTelemetry span.

    Keyed on a valid span context, not on recording: with ``exporter: none``
    (or an unsampled trace) spans are non-recording but still carry the trace
    id that execution records and outbound ``traceparent`` use, so log lines
    keep correlating with them.
    """
    ctx = trace.get_current_span().get_span_context()
    if ctx.is_valid:
        event_dict["trace_id"] = format(ctx.trace_id, "032x")
        event_dict["span_id"] = format(ctx.span_id, "016x")
    return event_dict


class _OutboundUrlQueryFilter(logging.Filter):
    """Mask query-string values in httpx's ``HTTP Request: <METHOD> <url> …`` line.

    httpx logs every request at INFO with the full URL, and the broker appends
    ``location=query`` API keys to the upstream query string. The URL argument
    is rewritten via :func:`redact_url_query` (host and path kept) before any
    handler formats the record. Never drops a record.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and args:
            record.args = tuple(
                redact_url_query(str(arg)) if isinstance(arg, httpx.URL) else arg for arg in args
            )
        return True


class _AccessLogQueryFilter(logging.Filter):
    """Mask query-string values in uvicorn's access-log line.

    uvicorn logs ``<client> - "<METHOD> <path?query> HTTP/<v>" <status>`` with
    the raw query string, and some routes take a capability there (a connect
    session's ``poll_token``, an OAuth callback's ``code`` and ``state``). The
    path argument is rewritten via :func:`redact_url_query` (path and parameter
    names kept) before uvicorn's own handler formats it. That handler does not
    propagate to the root, so ``redact_event`` never sees the line. Never drops
    a record.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and args:
            record.args = tuple(
                redact_url_query(arg) if isinstance(arg, str) and "?" in arg else arg
                for arg in args
            )
        return True


# Third-party loggers whose DEBUG output is raw outbound wire detail (see
# ``configure_logging``). Gated together by ``logging.http_wire_trace``.
_WIRE_TRACE_LOGGERS: tuple[str, ...] = ("httpcore", "hpack")


#: uvicorn's loggers; :func:`_route_server_loggers` sends them to the root handlers.
_SERVER_LOGGERS: tuple[str, ...] = ("uvicorn", "uvicorn.error", "uvicorn.access")
#: Event name of uvicorn's access line once :func:`_structure_access_record` parses it.
ACCESS_LOG_EVENT = "http_request"


def _route_server_loggers() -> None:
    """Send uvicorn's server and access lines through the structlog formatter.

    ``jentic_one.__main__`` starts uvicorn with ``log_config=None``, so uvicorn
    installs no handlers of its own: its loggers propagate to the root handlers
    configured above. The access line then carries the request's
    ``request_id`` and authenticated actor like every other line (uvicorn logs
    it from the request task, inside :class:`RequestIDMiddleware`). They stay
    at ``INFO`` whatever the root level, as under uvicorn's default config.
    """
    for name in _SERVER_LOGGERS:
        server_logger = logging.getLogger(name)
        server_logger.handlers.clear()
        server_logger.propagate = True
        server_logger.setLevel(logging.INFO)


def _structure_access_record(
    _logger: Any, _method: str, event_dict: structlog.types.EventDict
) -> structlog.types.EventDict:
    """Turn uvicorn's access line into fields instead of one formatted string.

    uvicorn logs ``'%s - "%s %s HTTP/%s" %d'`` with ``(client, method,
    path_with_query, http_version, status)``; ``_AccessLogQueryFilter`` has
    already masked the query values in ``path_with_query``. The formatter hands
    a stdlib record's arguments over as ``positional_args`` (it clears
    ``record.args``); they are dropped from every line. Any other record, or an
    access record of another shape, keeps its formatted message.
    """
    args = event_dict.pop("positional_args", None)
    record = event_dict.get("_record")
    if not isinstance(record, logging.LogRecord) or record.name != "uvicorn.access":
        return event_dict
    if not (isinstance(args, tuple) and len(args) == 5):
        return event_dict
    client, method, path, http_version, status_code = args
    event_dict.update(
        event=ACCESS_LOG_EVENT,
        client=client,
        method=method,
        path=path,
        http_version=http_version,
        status_code=status_code,
    )
    return event_dict


def _install_httpx_url_filter() -> None:
    httpx_logger = logging.getLogger("httpx")
    if not any(isinstance(f, _OutboundUrlQueryFilter) for f in httpx_logger.filters):
        httpx_logger.addFilter(_OutboundUrlQueryFilter())


def _install_access_log_query_filter() -> None:
    # A logger filter survives uvicorn's later ``dictConfig`` (it replaces
    # handlers, never filters).
    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _AccessLogQueryFilter) for f in access_logger.filters):
        access_logger.addFilter(_AccessLogQueryFilter())


def _build_file_handler(config: AppConfig) -> RotatingFileHandler:
    """Build a rotating file handler that always writes JSON, regardless of debug.

    The file sink is parseable by design, so it ignores the console-vs-JSON
    toggle used for stdout and always emits one JSON object per line.
    """
    log_dir = Path(config.logging.file_dir)
    log_dir.mkdir(parents=True, exist_ok=True)

    file_formatter = structlog.stdlib.ProcessorFormatter(
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            redact_event,
            structlog.processors.JSONRenderer(),
        ],
    )

    file_handler = RotatingFileHandler(
        log_dir / config.logging.file_name,
        maxBytes=config.logging.file_max_bytes,
        backupCount=config.logging.file_backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(file_formatter)
    return file_handler


def configure_logging(config: AppConfig) -> None:
    """Configure structlog and stdlib logging from application config."""
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.UnicodeDecoder(),
            add_otel_context,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    renderer: structlog.types.Processor = (
        structlog.dev.ConsoleRenderer()
        if config.runtime.debug
        else structlog.processors.JSONRenderer()
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        pass_foreign_args=True,
        # Lines from stdlib loggers (uvicorn, httpx, ...) get the same request
        # context, level and timestamp as structlog's own lines.
        foreign_pre_chain=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            _structure_access_record,
            add_otel_context,
        ],
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            redact_event,
            renderer,
        ],
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)

    if config.logging.file_enabled:
        root.addHandler(_build_file_handler(config))

    root.setLevel(config.runtime.log_level)

    # aiosqlite emits a DEBUG line for every executed statement ("executing ...",
    # "operation ... completed"), which floods stdout when the app runs at DEBUG.
    # Clamp it to INFO so our own DEBUG logs stay readable.
    logging.getLogger("aiosqlite").setLevel(logging.INFO)

    # Outbound wire-level DEBUG loggers can quote injected credentials: httpcore's
    # trace lines ("send_request_headers.failed exception=…") repr the raw
    # transport exception (which can include an outbound header value), and
    # hpack (HTTP/2 header compression, on by default via ``broker.http2``) logs
    # every encoded header name/value, including ``:path`` with its query string.
    # Clamp them to INFO so those never reach a sink, unless an operator
    # explicitly opts into wire tracing for local debugging.
    wire_level = logging.NOTSET if config.logging.http_wire_trace else logging.INFO
    for name in _WIRE_TRACE_LOGGERS:
        logging.getLogger(name).setLevel(wire_level)

    # httpx's INFO request line carries the full outbound URL — mask its query
    # values (query-located API keys) before any handler formats it.
    _install_httpx_url_filter()
    install_server_log_filters()
    _route_server_loggers()


def install_server_log_filters() -> None:
    """Install the uvicorn logger filters (idempotent).

    uvicorn's access line carries the inbound query string (poll tokens, OAuth
    callback codes), so its values are masked; and a response the app aborted
    on purpose (see :func:`mark_response_aborted`) gets no redundant
    unstructured incomplete-response line.
    """
    _install_access_log_query_filter()
    _install_aborted_response_filter()


_response_aborted: ContextVar[bool] = ContextVar("response_aborted", default=False)

# uvicorn's notice for an app that returned after starting, but not finishing, a
# response; it then closes the connection.
_INCOMPLETE_RESPONSE_MSG = "ASGI callable returned without completing response."


def mark_response_aborted() -> None:
    """Record that this request's response was cut short on purpose, already logged.

    A streaming response whose upstream fails partway through the body can only
    end by closing the connection (the status line is already sent). The app
    signals that by returning without the final body frame, and the server logs
    its generic "returned without completing response" line for it. The app has
    already emitted a structured, request-correlated event for the abort, so
    that line is suppressed for this request only (the flag lives in the
    request task's context, which the server's own log call shares).
    """
    _response_aborted.set(True)


class _AbortedResponseFilter(logging.Filter):
    """Drop uvicorn's incomplete-response line for a response the app aborted on purpose."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not (_response_aborted.get() and record.msg == _INCOMPLETE_RESPONSE_MSG)


def _install_aborted_response_filter() -> None:
    error_logger = logging.getLogger("uvicorn.error")
    if not any(isinstance(f, _AbortedResponseFilter) for f in error_logger.filters):
        error_logger.addFilter(_AbortedResponseFilter())


def bind_request_actor(actor_type: str, actor_id: str) -> None:
    """Tag every later log line of the current request with its authenticated caller.

    Called by the identity dependencies once a credential verifies, so the
    request's log lines carry ``actor_type`` and ``actor_id`` next to their
    ``request_id``. :class:`RequestIDMiddleware` removes both when the request
    ends. A value passed explicitly to a log call wins over the bound one
    (``merge_contextvars`` only fills missing keys).
    """
    structlog.contextvars.bind_contextvars(actor_type=actor_type, actor_id=actor_id)


def _is_valid_request_id(value: str) -> bool:
    """Check that a request ID is safe to propagate."""
    return len(value) <= _REQUEST_ID_MAX_LENGTH and _REQUEST_ID_PATTERN.match(value) is not None


def _read_request_id(scope: Scope) -> str:
    """Derive a request ID from the inbound ``x-request-id`` header or mint one.

    Reads raw ASGI headers off ``scope`` rather than constructing a Starlette
    ``Request``, keeping the hot path allocation-light.
    """
    headers: list[tuple[bytes, bytes]] = scope.get("headers", [])
    for name, value in headers:
        if name == b"x-request-id":
            incoming = value.decode("latin-1")
            if _is_valid_request_id(incoming):
                return incoming
            break
    return f"req_{uuid.uuid4().hex[:16]}"


def _request_id_send(send: Send, req_id: str) -> Send:
    """Wrap ``send`` so ``http.response.start`` carries the ``x-request-id`` header.

    Stamping the header at the ASGI layer (mirroring the broker's
    ``_drain_close_send``) avoids materialising a Starlette ``Response``, so the
    middleware never wraps streaming responses in a cancel scope — the root
    cause of the SSE-disconnect connection leak in #627.
    """
    header = req_id.encode("latin-1")

    async def wrapped(message: Message) -> None:
        if message["type"] == "http.response.start":
            headers = [
                (name, value)
                for name, value in message.get("headers", [])
                if name.lower() != b"x-request-id"
            ]
            headers.append((b"x-request-id", header))
            message = {**message, "headers": headers}
        await send(message)

    return wrapped


class RequestIDMiddleware:
    """Assign or propagate a request ID on every HTTP request.

    Implemented as **pure ASGI middleware** (not ``BaseHTTPMiddleware``).
    ``BaseHTTPMiddleware`` wraps the downstream app in an anyio task + cancel
    scope; on SSE client disconnect that cancellation can land while a pooled
    asyncpg connection is mid-acquire inside SQLAlchemy, stranding the
    connection (#627). Operating directly over ``scope``/``receive``/``send``
    sidesteps that interaction entirely.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        req_id = _read_request_id(scope)
        request_id_ctx.set(req_id)
        structlog.contextvars.bind_contextvars(request_id=req_id)
        try:
            await self._app(scope, receive, _request_id_send(send, req_id))
        finally:
            # ``bind_request_actor`` keys too: keep them off the next request.
            structlog.contextvars.unbind_contextvars("request_id", *_ACTOR_CONTEXT_KEYS)

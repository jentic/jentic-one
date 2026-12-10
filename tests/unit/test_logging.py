"""Unit tests for shared logging configuration."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import logging.config
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import h2.config
import h2.connection
import httpx
import pytest
import structlog
from fastapi import FastAPI
from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool
from starlette.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send
from uvicorn.config import LOGGING_CONFIG

from jentic_one.shared.config import AppConfig
from jentic_one.shared.logging import (
    ACCESS_LOG_EVENT,
    RequestIDMiddleware,
    add_otel_context,
    bind_request_actor,
    configure_logging,
    install_server_log_filters,
    mark_response_aborted,
    request_id_ctx,
)
from jentic_one.shared.redaction import REDACTED


@pytest.fixture()
def minimal_config() -> AppConfig:
    return AppConfig.model_validate(
        {
            "databases": {
                "registry": {"name": "r"},
                "admin": {"name": "a"},
                "control": {"name": "c"},
            },
            "runtime": {"debug": False, "log_level": "WARNING"},
        }
    )


@pytest.fixture()
def debug_config() -> AppConfig:
    return AppConfig.model_validate(
        {
            "databases": {
                "registry": {"name": "r"},
                "admin": {"name": "a"},
                "control": {"name": "c"},
            },
            "runtime": {"debug": True, "log_level": "DEBUG"},
        }
    )


@pytest.fixture()
def middleware_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(RequestIDMiddleware)

    @app.get("/test")
    async def test_endpoint():
        return {"request_id": request_id_ctx.get()}

    return app


@pytest.fixture()
def client(middleware_app: FastAPI) -> TestClient:
    return TestClient(middleware_app)


def test_configure_logging_sets_root_logger_level(minimal_config: AppConfig):
    configure_logging(minimal_config)
    root = logging.getLogger()
    assert root.level == logging.WARNING


def test_configure_logging_sets_debug_level(debug_config: AppConfig):
    configure_logging(debug_config)
    root = logging.getLogger()
    assert root.level == logging.DEBUG


def test_configure_logging_turns_on_first_use_logger_caching(
    minimal_config: AppConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The test suite pins caching off globally, so the request is checked at the call."""
    requested: list[object] = []
    real_configure = structlog.configure

    def spy(*args: object, **kwargs: object) -> None:
        requested.append(kwargs.get("cache_logger_on_first_use"))
        real_configure(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(structlog, "configure", spy)
    configure_logging(minimal_config)
    assert requested == [True]


def test_configure_logging_clamps_httpcore_trace_logs_at_debug(debug_config: AppConfig):
    """httpcore's DEBUG trace lines repr transport exceptions (which can quote an
    outbound header value), so they stay off even when the app runs at DEBUG."""
    configure_logging(debug_config)
    assert logging.getLogger().level == logging.DEBUG
    assert not logging.getLogger("httpcore.http11").isEnabledFor(logging.DEBUG)


def test_http_wire_trace_toggle_lifts_the_httpcore_clamp() -> None:
    config = AppConfig.model_validate(
        {
            "databases": {
                "registry": {"name": "r"},
                "admin": {"name": "a"},
                "control": {"name": "c"},
            },
            "runtime": {"debug": True, "log_level": "DEBUG"},
            "logging": {"http_wire_trace": True},
        }
    )
    configure_logging(config)
    assert logging.getLogger("httpcore.http11").isEnabledFor(logging.DEBUG)
    assert logging.getLogger("hpack.hpack").isEnabledFor(logging.DEBUG)


def test_http2_header_encoding_never_logs_header_values_at_debug(
    debug_config: AppConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    """hpack logs every HTTP/2 header it encodes at DEBUG (``:path`` with its
    query string, and injected header credentials); it stays clamped at DEBUG."""
    configure_logging(debug_config)
    conn = h2.connection.H2Connection(h2.config.H2Configuration(client_side=True))
    conn.initiate_connection()
    conn.send_headers(
        1,
        [
            (b":method", b"GET"),
            (b":authority", b"upstream.example"),
            (b":scheme", b"https"),
            (b":path", b"/v1/search?api_key=qk_live_query_secret"),
            (b"x-api-key", b"hk_live_header_secret"),
        ],
        end_stream=True,
    )
    for handler in logging.getLogger().handlers:
        handler.flush()

    out = capsys.readouterr().out
    assert "qk_live_query_secret" not in out
    assert "hk_live_header_secret" not in out


async def test_httpx_request_log_masks_query_param_api_key(
    minimal_config: AppConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    """httpx logs every request at INFO with the full URL; a query-located API
    key must not reach the sink, while host and path stay readable."""
    config = minimal_config.model_copy(
        update={"runtime": minimal_config.runtime.model_copy(update={"log_level": "INFO"})}
    )
    configure_logging(config)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))
    try:
        await client.get("https://upstream.example/v1/search?api_key=qk_live_secret&q=term")
    finally:
        await client.aclose()
        for handler in logging.getLogger().handlers:
            handler.flush()

    out = capsys.readouterr().out
    assert "HTTP Request: GET https://upstream.example/v1/search?api_key=" in out
    assert "qk_live_secret" not in out
    assert "q=term" not in out


async def test_httpx_request_log_stays_masked_after_uvicorn_dictconfig(
    minimal_config: AppConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    """uvicorn applies its own ``dictConfig`` after our logging setup; the mask is a
    logger filter, so it must survive that re-configuration."""
    config = minimal_config.model_copy(
        update={"runtime": minimal_config.runtime.model_copy(update={"log_level": "INFO"})}
    )
    configure_logging(config)
    logging.config.dictConfig(LOGGING_CONFIG)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))
    try:
        await client.get("https://upstream.example/v1/search?api_key=qk_live_secret")
    finally:
        await client.aclose()
        for handler in logging.getLogger().handlers:
            handler.flush()

    out = capsys.readouterr().out
    assert "HTTP Request: GET https://upstream.example/v1/search?api_key=" in out
    assert "qk_live_secret" not in out


def test_configure_logging_installs_the_httpx_url_filter_once(minimal_config: AppConfig) -> None:
    configure_logging(minimal_config)
    configure_logging(minimal_config)
    filters = logging.getLogger("httpx").filters
    assert sum(type(f).__name__ == "_OutboundUrlQueryFilter" for f in filters) == 1


def test_configure_logging_root_logger_has_single_handler(minimal_config: AppConfig):
    configure_logging(minimal_config)
    root = logging.getLogger()
    assert len(root.handlers) == 1


def test_configure_logging_adds_file_handler_and_writes_json(tmp_path: Path):
    config = AppConfig.model_validate(
        {
            "databases": {
                "registry": {"name": "r"},
                "admin": {"name": "a"},
                "control": {"name": "c"},
            },
            "runtime": {"debug": False, "log_level": "INFO"},
            "logging": {"file_enabled": True, "file_dir": str(tmp_path), "file_name": "app.log"},
        }
    )

    configure_logging(config)
    try:
        root = logging.getLogger()
        assert len(root.handlers) == 2

        log_file = tmp_path / "app.log"
        assert log_file.exists()

        structlog.get_logger("test").info("file_logging_works", answer=42)

        lines = [line for line in log_file.read_text().splitlines() if line.strip()]
        assert lines, "expected at least one log line in the file"
        record = json.loads(lines[-1])
        assert record["event"] == "file_logging_works"
        assert record["answer"] == 42
    finally:
        for handler in logging.getLogger().handlers:
            handler.close()


@contextlib.contextmanager
def _attached_span(span: trace.Span) -> Iterator[None]:
    token = otel_context.attach(trace.set_span_in_context(span))
    try:
        yield
    finally:
        otel_context.detach(token)


@pytest.mark.parametrize(
    "trace_flags",
    [
        pytest.param(TraceFlags(TraceFlags.SAMPLED), id="sampled"),
        pytest.param(TraceFlags(TraceFlags.DEFAULT), id="unsampled"),
    ],
)
def test_add_otel_context_injects_trace_and_span_for_a_valid_span_context(trace_flags):
    """A non-recording span (``exporter: none`` or an unsampled trace) still
    stamps its trace/span id, so logs correlate with execution records."""
    span_context = SpanContext(
        trace_id=0xABCDEF1234567890ABCDEF1234567890,
        span_id=0x1234567890ABCDEF,
        is_remote=False,
        trace_flags=trace_flags,
    )
    with _attached_span(NonRecordingSpan(span_context)):
        result = add_otel_context(None, "info", {"event": "test"})

    assert result["trace_id"] == "abcdef1234567890abcdef1234567890"
    assert result["span_id"] == "1234567890abcdef"


def test_add_otel_context_noop_without_a_valid_span_context():
    with _attached_span(trace.INVALID_SPAN):
        result = add_otel_context(None, "info", {"event": "test"})

    assert "trace_id" not in result
    assert "span_id" not in result


def test_middleware_generates_request_id(client: TestClient):
    response = client.get("/test")
    assert response.status_code == 200
    assert "x-request-id" in response.headers
    assert response.headers["x-request-id"].startswith("req_")


def test_middleware_accepts_valid_inbound_request_id(client: TestClient):
    response = client.get("/test", headers={"x-request-id": "custom-id-123"})
    assert response.status_code == 200
    assert response.headers["x-request-id"] == "custom-id-123"


def test_middleware_rejects_request_id_with_invalid_chars(client: TestClient):
    response = client.get("/test", headers={"x-request-id": "bad\nvalue"})
    assert response.status_code == 200
    assert response.headers["x-request-id"].startswith("req_")


def test_middleware_rejects_oversized_request_id(client: TestClient):
    response = client.get("/test", headers={"x-request-id": "a" * 200})
    assert response.status_code == 200
    assert response.headers["x-request-id"].startswith("req_")


def test_middleware_request_id_available_in_handler(client: TestClient):
    response = client.get("/test", headers={"x-request-id": "propagated-id"})
    assert response.json()["request_id"] == "propagated-id"


def test_middleware_does_not_duplicate_request_id_header(client: TestClient):
    response = client.get("/test", headers={"x-request-id": "single-id"})
    # raw_headers preserves duplicates; the ASGI send-wrapper must replace, not append.
    request_id_headers = [
        value for name, value in response.headers.raw if name.lower() == b"x-request-id"
    ]
    assert request_id_headers == [b"single-id"]


def test_middleware_unbinds_contextvar_after_request(client: TestClient):
    client.get("/test", headers={"x-request-id": "transient-id"})
    # The pure-ASGI middleware unbinds the structlog contextvar in a finally, so
    # nothing leaks into the next request's logging context.
    assert "request_id" not in structlog.contextvars.get_contextvars()


async def test_middleware_passes_through_non_http_scope():
    # Pure-ASGI middleware must forward lifespan/websocket scopes untouched
    # rather than assume an HTTP request.
    seen: dict[str, object] = {}

    async def downstream(scope, receive, send):
        seen["scope_type"] = scope["type"]

    middleware = RequestIDMiddleware(downstream)

    async def receive():
        return {"type": "lifespan.startup"}

    async def send(message):
        pass

    await middleware({"type": "lifespan"}, receive, send)
    assert seen["scope_type"] == "lifespan"


async def test_middleware_does_not_trap_cancel_scope_on_disconnect(tmp_path: Path):
    """RequestIDMiddleware must not strand a DB connection on client disconnect (#627).

    The original leak came from ``BaseHTTPMiddleware`` wrapping the downstream
    app in an anyio task + cancel scope: on SSE client disconnect the
    ``CancelledError`` landed across that scope boundary while a pooled
    connection was held inside SQLAlchemy, and the connection was never returned.

    This drives the *pure-ASGI* ``RequestIDMiddleware`` by hand — no
    ``TestClient`` (which swallows disconnects) — with a downstream app that
    checks a real connection out of a SQLAlchemy pool and then blocks on
    ``receive()``. We simulate the client disconnect by raising
    ``CancelledError`` (exactly what the server does to the request task on
    ``http.disconnect``) and assert the pool returns to zero — proving the
    middleware propagates cancellation straight through ``async with`` cleanup
    rather than trapping it in a cancel scope.

    Uses a file-backed SQLite engine with a real ``QueuePool`` (so ``checkedout``
    is meaningful), keeping this a true unit test (no external services). The DB
    connection is real (DB mocking is banned) — only the transport-level
    disconnect is simulated.
    """
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'leak.db'}",
        poolclass=AsyncAdaptedQueuePool,
    )

    def checked_out() -> int:
        return cast("int", engine.pool.checkedout())  # type: ignore[attr-defined]

    try:
        assert checked_out() == 0

        connection_held = asyncio.Event()

        async def dummy_app(scope: Scope, receive: Receive, send: Send) -> None:
            # Hold a real pooled connection open across the await, mirroring a
            # streaming handler mid-query when the client drops.
            async with engine.connect():
                connection_held.set()
                await send({"type": "http.response.start", "status": 200, "headers": []})
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        # The server cancels the request task on disconnect; the
                        # CancelledError must unwind the ``async with`` above.
                        raise asyncio.CancelledError

        app = RequestIDMiddleware(dummy_app)

        scope: Scope = {"type": "http", "method": "GET", "path": "/stream", "headers": []}

        sent: list[Message] = []

        async def send(message: Message) -> None:
            sent.append(message)

        messages: list[Message] = [{"type": "http.request"}, {"type": "http.disconnect"}]

        async def receive() -> Message:
            return messages.pop(0) if messages else {"type": "http.disconnect"}

        with pytest.raises(asyncio.CancelledError):
            await app(scope, receive, send)

        # The middleware did not trap the cancel scope: the downstream
        # ``async with engine.connect()`` unwound and the connection went home.
        assert connection_held.is_set(), "downstream never acquired the connection"
        assert checked_out() == 0
        # contextvar is unbound in the finally even though the request was cancelled.
        assert "request_id" not in structlog.contextvars.get_contextvars()
    finally:
        with contextlib.suppress(Exception):
            await engine.dispose()


# uvicorn's access-log format and argument order (``httptools_impl`` / ``h11_impl``).
_ACCESS_FMT = '%s - "%s %s HTTP/%s" %d'


def _access_record(args: object) -> logging.LogRecord:
    return logging.LogRecord("uvicorn.access", logging.INFO, __file__, 0, _ACCESS_FMT, args, None)  # type: ignore[arg-type]


def test_configure_logging_installs_the_access_log_filter_once_across_uvicorn_dictconfig(
    minimal_config: AppConfig,
) -> None:
    configure_logging(minimal_config)
    configure_logging(minimal_config)
    logging.config.dictConfig(LOGGING_CONFIG)
    filters = logging.getLogger("uvicorn.access").filters
    assert sum(type(f).__name__ == "_AccessLogQueryFilter" for f in filters) == 1


@pytest.mark.parametrize(
    ("full_path", "expected_path", "secrets"),
    [
        (
            "/connect-sessions/cs_1/status?poll_token=pt_secret",
            f"/connect-sessions/cs_1/status?poll_token={REDACTED}",
            ["pt_secret"],
        ),
        (
            "/oauth/callback?code=c_secret&state=s_secret",
            f"/oauth/callback?code={REDACTED}&state={REDACTED}",
            ["c_secret", "s_secret"],
        ),
        ("/search?q=a&bare_secret", f"/search?q={REDACTED}&{REDACTED}", ["bare_secret"]),
        ("/connect-sessions/cs_1/status", "/connect-sessions/cs_1/status", []),
        ("/health?", "/health", []),
    ],
)
def test_access_log_filter_masks_query_values_and_keeps_method_path_status(
    minimal_config: AppConfig, full_path: str, expected_path: str, secrets: list[str]
) -> None:
    configure_logging(minimal_config)
    logging.config.dictConfig(LOGGING_CONFIG)
    access = logging.getLogger("uvicorn.access")
    record = _access_record(("127.0.0.1:5000", "GET", full_path, "1.1", 200))

    assert access.filter(record)
    message = record.getMessage()
    assert message == f'127.0.0.1:5000 - "GET {expected_path} HTTP/1.1" 200'
    for secret in secrets:
        assert secret not in message


@pytest.mark.parametrize(
    "args",
    [
        None,
        (),
        {"path": "/x?token=t"},
        ("127.0.0.1:5000", "GET", b"/x?token=t", "1.1", 200),
    ],
)
def test_access_log_filter_passes_unexpected_record_shapes_through(
    minimal_config: AppConfig, args: object
) -> None:
    configure_logging(minimal_config)
    access = logging.getLogger("uvicorn.access")
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 0, "line", None, None)
    record.args = args  # type: ignore[assignment]

    assert access.filter(record)
    assert record.args == args


def test_access_log_filter_replaces_an_unparseable_path_wholesale(
    minimal_config: AppConfig,
) -> None:
    configure_logging(minimal_config)
    access = logging.getLogger("uvicorn.access")
    record = _access_record(("127.0.0.1:5000", "GET", "//[bad?token=t_secret", "1.1", 400))

    assert access.filter(record)
    message = record.getMessage()
    assert "t_secret" not in message
    assert message == f'127.0.0.1:5000 - "GET {REDACTED} HTTP/1.1" 400'


def test_access_log_line_reaches_uvicorn_handler_masked(
    minimal_config: AppConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging(minimal_config)
    logging.config.dictConfig(LOGGING_CONFIG)
    logging.getLogger("uvicorn.access").info(
        _ACCESS_FMT,
        "127.0.0.1:5000",
        "GET",
        "/oauth/callback?code=c_secret&state=s_secret",
        "1.1",
        302,
    )

    out = capsys.readouterr().out
    assert f'"GET /oauth/callback?code={REDACTED}&state={REDACTED} HTTP/1.1" 302' in out
    assert "c_secret" not in out and "s_secret" not in out


def test_configure_logging_routes_uvicorn_loggers_to_the_root_handlers(
    minimal_config: AppConfig,
) -> None:
    logging.config.dictConfig(LOGGING_CONFIG)
    configure_logging(minimal_config)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        server_logger = logging.getLogger(name)
        assert server_logger.handlers == []
        assert server_logger.propagate is True
        assert server_logger.level == logging.INFO


def _json_lines(out: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in out.splitlines() if line.startswith("{")]


def test_access_line_is_a_structured_event_with_the_request_context(
    minimal_config: AppConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    # minimal_config logs at WARNING: access lines stay at INFO regardless.
    configure_logging(minimal_config)
    structlog.contextvars.bind_contextvars(request_id="req_access")
    bind_request_actor("agent", "agnt_access")
    try:
        logging.getLogger("uvicorn.access").info(
            _ACCESS_FMT, "127.0.0.1:5000", "GET", "/credentials?vendor=v_secret", "1.1", 200
        )
    finally:
        structlog.contextvars.unbind_contextvars("request_id", "actor_type", "actor_id")

    (line,) = _json_lines(capsys.readouterr().out)
    assert line["event"] == ACCESS_LOG_EVENT
    assert line["level"] == "info"
    assert {k: line[k] for k in ("client", "method", "path", "http_version", "status_code")} == {
        "client": "127.0.0.1:5000",
        "method": "GET",
        "path": f"/credentials?vendor={REDACTED}",
        "http_version": "1.1",
        "status_code": 200,
    }
    assert (line["request_id"], line["actor_type"], line["actor_id"]) == (
        "req_access",
        "agent",
        "agnt_access",
    )
    assert "timestamp" in line
    assert "positional_args" not in line


def test_other_stdlib_lines_keep_their_message_and_get_the_request_context(
    minimal_config: AppConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging(minimal_config)
    structlog.contextvars.bind_contextvars(request_id="req_stdlib")
    try:
        logging.getLogger("uvicorn.error").warning("worker %s %s", "restarted", 3)
        logging.getLogger("uvicorn.access").info("unexpected %s", "shape")
    finally:
        structlog.contextvars.unbind_contextvars("request_id")

    lines = _json_lines(capsys.readouterr().out)
    assert [(line["event"], line["request_id"]) for line in lines] == [
        ("worker restarted 3", "req_stdlib"),
        ("unexpected shape", "req_stdlib"),
    ]
    assert not any("positional_args" in line for line in lines)


def _incomplete_response_kept(*, aborted: bool, msg: str) -> bool:
    """Whether ``uvicorn.error`` keeps ``msg`` in a context that did/didn't abort."""
    install_server_log_filters()
    error_logger = logging.getLogger("uvicorn.error")
    record = error_logger.makeRecord("uvicorn.error", logging.ERROR, __file__, 0, msg, (), None)

    def _check() -> bool:
        if aborted:
            mark_response_aborted()
        return all(f.filter(record) for f in error_logger.filters if isinstance(f, logging.Filter))

    return contextvars.copy_context().run(_check)


def test_incomplete_response_line_dropped_only_for_an_aborted_response() -> None:
    """Pins #1712: the app's deliberate mid-body abort is logged once, structured.

    uvicorn's generic incomplete-response line is suppressed only in the
    request context that marked its response aborted; elsewhere, and for any
    other server error line, it is kept.
    """
    incomplete = "ASGI callable returned without completing response."
    assert not _incomplete_response_kept(aborted=True, msg=incomplete)
    assert _incomplete_response_kept(aborted=False, msg=incomplete)
    assert _incomplete_response_kept(aborted=True, msg="Exception in ASGI application\n")

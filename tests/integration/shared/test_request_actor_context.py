"""Integration tests for tagging request log lines with the authenticated actor.

Pins that the identity dependencies bind ``actor_type`` and ``actor_id`` into
the structlog context once a credential verifies, so every later log line of
the request carries them next to ``request_id``; that anonymous and
failed-credential requests bind nothing; and that ``RequestIDMiddleware``
removes the actor when the request ends. Behind a real uvicorn, the access
line of a successful request is a structured event carrying the actor.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import structlog
import uvicorn
from fastapi import APIRouter, FastAPI, Request
from jentic.problem_details import Unauthorized

from jentic_one.admin.web.app import create_app as create_admin_app
from jentic_one.broker.web.app import create_app as create_broker_app
from jentic_one.broker.web.deps import RequireBrokerIdentity
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.context import Context
from jentic_one.shared.logging import ACCESS_LOG_EVENT, configure_logging
from jentic_one.shared.models import ActorType
from jentic_one.shared.web.app_factory import create_combined_app
from jentic_one.shared.web.container import AppContainer
from jentic_one.shared.web.deps import get_current_identity

pytestmark = pytest.mark.integration

_GOOD = {"Authorization": "Bearer good"}
_BAD = {"Authorization": "Bearer bad"}
_ACTOR_ID = "usr_actor_ctx"
_AUTHENTICATED = get_current_identity()


async def _verify_token(credential: str, request: Request) -> Identity:
    if credential != "good":
        raise Unauthorized(detail="bad", instance=request.url.path, type="unauthorized")
    return Identity(sub=_ACTOR_ID, email="actor@example.com", actor_type=ActorType.USER)


class _BrokerValidator:
    async def validate(self, credential: str) -> Identity:
        if credential != "good":
            raise ValueError("bad credential")
        return Identity(sub=_ACTOR_ID, actor_type=ActorType.USER, permissions=[])


def _control_router() -> APIRouter:
    router = APIRouter()

    @router.api_route("/actor-ctx", methods=["GET", "POST"])
    async def _authenticated(_: Identity = _AUTHENTICATED) -> dict[str, Any]:
        structlog.get_logger(__name__).info("actor_ctx_probe")
        return structlog.contextvars.get_contextvars()

    @router.get("/actor-ctx/public")
    async def _public() -> dict[str, Any]:
        return structlog.contextvars.get_contextvars()

    return router


def _app(ctx: Context, shape: str) -> FastAPI:
    if shape == "broker":
        router = APIRouter()

        @router.api_route("/actor-ctx", methods=["GET", "POST"])
        async def _authenticated(_: RequireBrokerIdentity) -> dict[str, Any]:
            structlog.get_logger(__name__).info("actor_ctx_probe")
            return structlog.contextvars.get_contextvars()

        app = create_broker_app(ctx, AppContainer(ctx, extra_routers=[(router, "", [])]))
        app.state.broker_token_validator = _BrokerValidator()
        return app
    app = (
        create_combined_app(ctx, ["admin", "auth"])
        if shape == "combined"
        else create_admin_app(ctx)
    )
    app.include_router(_control_router())
    app.state.verify_token = _verify_token
    return app


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("shape", ["admin", "combined", "broker"])
async def test_binds_actor_for_the_rest_of_the_request_only(
    integration_context: Context, shape: str, method: str
) -> None:
    app = _app(integration_context, shape)
    transport = httpx.ASGITransport(app=app)
    with structlog.testing.capture_logs(
        processors=[structlog.contextvars.merge_contextvars]
    ) as logs:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.request(
                method, "/actor-ctx", headers={**_GOOD, "X-Request-ID": "req_actor_ctx"}
            )
    assert response.status_code == 200, response.text
    bound = response.json()
    assert (bound["actor_type"], bound["actor_id"]) == ("user", _ACTOR_ID)

    (probe,) = [e for e in logs if e["event"] == "actor_ctx_probe"]
    assert probe["actor_type"] == "user"
    assert probe["actor_id"] == _ACTOR_ID
    assert probe["request_id"] == "req_actor_ctx"
    # ASGITransport runs the app in this task: nothing is left bound afterwards.
    assert not {"actor_type", "actor_id"} & structlog.contextvars.get_contextvars().keys()


async def test_explicit_log_kwarg_wins_over_bound_actor(integration_context: Context) -> None:
    app = _app(integration_context, "admin")
    router = APIRouter()

    @router.get("/actor-ctx/explicit")
    async def _explicit(_: Identity = _AUTHENTICATED) -> None:
        structlog.get_logger(__name__).info("actor_ctx_explicit", actor_id="agnt_target")

    app.include_router(router)
    transport = httpx.ASGITransport(app=app)
    with structlog.testing.capture_logs(
        processors=[structlog.contextvars.merge_contextvars]
    ) as logs:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/actor-ctx/explicit", headers=_GOOD)).status_code == 200

    (event,) = [e for e in logs if e["event"] == "actor_ctx_explicit"]
    assert event["actor_id"] == "agnt_target"
    assert event["actor_type"] == "user"


async def test_anonymous_and_failed_credentials_bind_no_actor(
    integration_context: Context,
) -> None:
    app = _app(integration_context, "admin")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/actor-ctx", headers=_BAD)).status_code == 401
        assert (await client.get("/actor-ctx")).status_code == 401
        public = await client.get("/actor-ctx/public", headers=_GOOD)
    assert public.status_code == 200
    assert "actor_id" not in public.json()
    assert "actor_id" not in structlog.contextvars.get_contextvars()


async def test_unbinds_actor_after_unhandled_error(integration_context: Context) -> None:
    app = _app(integration_context, "admin")
    router = APIRouter()

    @router.get("/actor-ctx/error")
    async def _fail(_: Identity = _AUTHENTICATED) -> None:
        raise RuntimeError("handler failed")

    app.include_router(router)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/actor-ctx/error", headers=_GOOD)).status_code == 500
    assert "actor_id" not in structlog.contextvars.get_contextvars()


class _Rendered(logging.Handler):
    """Collects lines exactly as the app's root handler renders them."""

    def __init__(self, formatter: logging.Formatter) -> None:
        super().__init__()
        self.setFormatter(formatter)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))

    def access_events(self) -> list[dict[str, Any]]:
        events = [json.loads(line) for line in self.lines if line.startswith("{")]
        return [e for e in events if e["event"] == ACCESS_LOG_EVENT]


@pytest.fixture()
async def served(integration_context: Context) -> AsyncIterator[tuple[str, _Rendered]]:
    """The admin surface behind a real uvicorn, logging as ``jentic_one.__main__`` sets it up."""
    runtime = integration_context.config.runtime.model_copy(
        update={"debug": False, "log_level": "WARNING"}
    )
    configure_logging(integration_context.config.model_copy(update={"runtime": runtime}))
    root = logging.getLogger()
    (app_handler,) = [
        h for h in root.handlers if isinstance(h.formatter, structlog.stdlib.ProcessorFormatter)
    ]
    assert app_handler.formatter is not None
    rendered = _Rendered(app_handler.formatter)
    root.addHandler(rendered)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    app = _app(integration_context, "admin")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None))
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:
                await asyncio.sleep(0.02)
        yield f"http://127.0.0.1:{port}", rendered
    finally:
        server.should_exit = True
        await task
        root.removeHandler(rendered)


async def test_access_line_of_a_successful_request_carries_the_actor(
    served: tuple[str, _Rendered],
) -> None:
    base_url, rendered = served
    async with httpx.AsyncClient(base_url=base_url) as client:
        ok = await client.get("/actor-ctx/public?page=p_secret", headers=_GOOD)
        authenticated = await client.get("/actor-ctx", headers=_GOOD)
        anonymous = await client.get("/actor-ctx")
    assert (ok.status_code, authenticated.status_code, anonymous.status_code) == (200, 200, 401)

    events = {e["request_id"]: e for e in rendered.access_events()}
    public = events[ok.headers["x-request-id"]]
    assert public["path"] == "/actor-ctx/public?page=***REDACTED***"
    assert "actor_id" not in public

    line = events[authenticated.headers["x-request-id"]]
    assert {k: line[k] for k in ("method", "path", "status_code", "actor_type", "actor_id")} == {
        "method": "GET",
        "path": "/actor-ctx",
        "status_code": 200,
        "actor_type": "user",
        "actor_id": _ACTOR_ID,
    }
    assert "actor_id" not in events[anonymous.headers["x-request-id"]]

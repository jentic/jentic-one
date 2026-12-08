"""Integration tests for the authenticated-GET request log.

Pins that :class:`RequestLogMiddleware` emits one ``authenticated_request`` log
event per ``GET`` whose credential verified — the request string (path plus
redacted query), status, request ID and calling actor — and nothing for
anonymous requests, failed credentials or non-``GET`` methods; and that
``mark_authenticated`` binds the actor into the structlog context for the rest
of the request, then the middleware unbinds it.
"""

from __future__ import annotations

from asyncio import CancelledError
from collections.abc import Iterator, MutableMapping
from typing import Any

import httpx
import pytest
import structlog
from fastapi import APIRouter, FastAPI, Request
from jentic.problem_details import Unauthorized

from jentic_one.admin.web.app import create_app as create_admin_app
from jentic_one.broker.web.app import create_app as create_broker_app
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.context import Context
from jentic_one.shared.models import ActorType
from jentic_one.shared.redaction import REDACTED
from jentic_one.shared.web.app_factory import create_combined_app
from jentic_one.shared.web.container import AppContainer
from jentic_one.shared.web.deps import get_current_identity
from jentic_one.shared.web.request_log import REQUEST_LOG_EVENT, RequestLoggingApp

pytestmark = pytest.mark.integration

_GOOD = {"Authorization": "Bearer good"}
_BAD = {"Authorization": "Bearer bad"}
_AUTHENTICATED = get_current_identity()


@pytest.fixture()
def captured() -> Iterator[list[MutableMapping[str, Any]]]:
    with structlog.testing.capture_logs() as logs:
        yield logs


def _events(logs: list[MutableMapping[str, Any]]) -> list[MutableMapping[str, Any]]:
    return [e for e in logs if e["event"] == REQUEST_LOG_EVENT]


async def _verify_token(credential: str, request: Request) -> Identity:
    if credential != "good":
        raise Unauthorized(detail="bad", instance=request.url.path, type="unauthorized")
    return Identity(sub="usr_reqlog", email="reqlog@example.com", actor_type=ActorType.USER)


def _app(ctx: Context) -> FastAPI:
    app = RequestLoggingApp()
    app.state.ctx = ctx
    app.state.verify_token = _verify_token

    @app.get("/things")
    async def _list(_: Identity = _AUTHENTICATED) -> dict[str, str]:
        return {"ok": "yes"}

    @app.post("/things")
    async def _create(_: Identity = _AUTHENTICATED) -> dict[str, Any]:
        return structlog.contextvars.get_contextvars()

    @app.get("/context")
    async def _context(_: Identity = _AUTHENTICATED) -> dict[str, Any]:
        return structlog.contextvars.get_contextvars()

    @app.get("/public")
    async def _public() -> dict[str, str]:
        return {"ok": "yes"}

    return app


@pytest.mark.parametrize("key", ["api_key", "%61pi_key", "key", "sig", "accessToken"])
async def test_logs_only_authenticated_gets(
    integration_context: Context, captured: list[MutableMapping[str, Any]], key: str
) -> None:
    app = _app(integration_context)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(f"/things?page=2&{key}=s3cret", headers=_GOOD)
        assert response.status_code == 200
        assert (await client.get("/things", headers=_BAD)).status_code == 401
        assert (await client.get("/things")).status_code == 401
        assert (await client.get("/public")).status_code == 200
        assert (await client.post("/things", headers=_GOOD)).status_code == 200

    (event,) = _events(captured)
    assert event["method"] == "GET"
    assert event["request"] == f"/things?page={REDACTED}&{key}={REDACTED}"
    assert event["actor_id"] == "usr_reqlog"
    assert event["actor_type"] == "user"
    assert event["status_code"] == 200
    assert "actor_email" not in event
    assert event["log_level"] == "info"


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_binds_actor_into_log_context_for_the_request_only(
    integration_context: Context, method: str
) -> None:
    app = _app(integration_context)
    path = "/context" if method == "GET" else "/things"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.request(method, path, headers=_GOOD)
    assert response.status_code == 200
    assert response.json()["actor_type"] == "user"
    assert response.json()["actor_id"] == "usr_reqlog"
    # ASGITransport runs the app in this task: nothing is left bound afterwards.
    assert "actor_id" not in structlog.contextvars.get_contextvars()


@pytest.mark.parametrize(
    ("query", "expected_query"),
    [
        pytest.param("", "", id="no-query"),
        pytest.param(
            "?page=2&filter=sample&filter=other&flag",
            f"?page={REDACTED}&filter={REDACTED}&filter={REDACTED}&{REDACTED}",
            id="with-query",
        ),
    ],
)
async def test_broker_redacts_url_userinfo_and_all_query_values(
    integration_context: Context,
    captured: list[MutableMapping[str, Any]],
    query: str,
    expected_query: str,
) -> None:
    class _Validator:
        async def validate(self, credential: str) -> Identity:
            return Identity(sub="usr_reqlog", actor_type=ActorType.USER, permissions=[])

    app = create_broker_app(integration_context)
    app.state.broker_token_validator = _Validator()
    transport = httpx.ASGITransport(app=app)
    path = "/https://sample-user:sample-pass@api.example.test/items"  # pragma: allowlist secret
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(f"{path}{query}", headers=_GOOD)
    assert response.status_code == 403

    (event,) = _events(captured)
    assert event["request"] == f"/https://api.example.test/{REDACTED}{expected_query}"
    assert "sample-user" not in event["request"]
    assert "sample-pass" not in event["request"]


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/https://example-secret@host.test/items", f"/https://host.test/{REDACTED}"),
        (
            "/https://api.telegram.org/bot123456:ABC-secret/getMe",
            f"/https://api.telegram.org/{REDACTED}/{REDACTED}",
        ),
    ],
)
async def test_broker_redacts_username_only_userinfo_and_path_tokens(
    integration_context: Context,
    captured: list[MutableMapping[str, Any]],
    path: str,
    expected: str,
) -> None:
    class _Validator:
        async def validate(self, credential: str) -> Identity:
            return Identity(sub="usr_reqlog", actor_type=ActorType.USER, permissions=[])

    app = create_broker_app(integration_context)
    app.state.broker_token_validator = _Validator()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.get(path, headers=_GOOD)

    (event,) = _events(captured)
    assert event["request"] == expected


@pytest.mark.parametrize("shape", ["combined", "admin", "broker"])
async def test_logs_status_from_unhandled_error_response(
    integration_context: Context, captured: list[MutableMapping[str, Any]], shape: str
) -> None:
    router = APIRouter()

    @router.get("/request-log-test-error")
    async def _fail(_: Identity = _AUTHENTICATED) -> None:
        raise RuntimeError("handler failed")

    if shape == "broker":
        container = AppContainer(integration_context, extra_routers=[(router, "", [])])
        app = create_broker_app(integration_context, container)
    else:
        app = (
            create_combined_app(integration_context, ["admin", "auth"])
            if shape == "combined"
            else create_admin_app(integration_context)
        )
        app.include_router(router)
    app.state.verify_token = _verify_token

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    headers = {**_GOOD, "X-Request-ID": "req_log_error"}
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/request-log-test-error", headers=headers)
    assert response.status_code == 500
    assert response.headers["Content-Type"] == "application/problem+json"

    (event,) = _events(captured)
    assert event["status_code"] == response.status_code
    assert event["request_id"] == "req_log_error"


async def test_logs_null_status_when_request_ends_without_response(
    integration_context: Context, captured: list[MutableMapping[str, Any]]
) -> None:
    app = _app(integration_context)

    @app.get("/cancelled")
    async def _cancel(_: Identity = _AUTHENTICATED) -> None:
        raise CancelledError

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        with pytest.raises(CancelledError):
            await client.get("/cancelled", headers=_GOOD)

    (event,) = _events(captured)
    assert event["status_code"] is None


async def test_disabled_config_logs_nothing(
    integration_context: Context, captured: list[MutableMapping[str, Any]]
) -> None:
    integration_context.config.request_log.enabled = False
    try:
        app = _app(integration_context)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/things", headers=_GOOD)).status_code == 200
    finally:
        integration_context.config.request_log.enabled = True
    assert _events(captured) == []

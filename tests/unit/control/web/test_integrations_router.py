"""Unit tests for the integrations router — HTTP contract, not state.

Pins the router's endpoints (``POST /integrations:connect``,
``GET /connect-sessions``, ``GET /connect-sessions/{id}``,
``POST /connect-sessions/{id}:confirm``, ``GET /connect-sessions/{id}/status``,
``POST /connect-sessions/{id}:cancel``) to the response shapes,
discriminated-union serialisation, and error → HTTP status mapping the
UI + agents rely on. State-machine behaviour is covered in the integration
test at ``tests/integration/control/test_connect_session_service.py``;
this file mocks ``ConnectSessionService`` at the boundary and exercises
only the router's own logic.
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jentic.problem_details import ProblemDetailException, problem_detail_exception_handler
from pydantic import ValidationError

from jentic_one.control.services.integrations.connect_session_service import (
    AuthCodeConfirmResult,
    ConnectSessionService,
    CreatedSession,
    DeviceAuthorizationConfirmResult,
    ReviewData,
    ScopeView,
    SessionPage,
    SessionSummary,
    StatusResult,
)
from jentic_one.control.services.integrations.device_authorization import (
    DeviceAuthorizationUpstreamError,
)
from jentic_one.control.services.integrations.errors import (
    AgentInactiveError,
    AgentNotFoundError,
    ConfirmationForbiddenError,
    InvalidPollTokenError,
    InvalidStateTransitionError,
    ManualFlowsDisabledError,
    ScopeValidationError,
    UnsupportedTargetKindError,
)
from jentic_one.control.services.vendors.service import (
    AmbiguousVendorError,
    UnknownVendorError,
)
from jentic_one.control.web.app import get_exception_handlers
from jentic_one.control.web.connect_limits import install_connect_limiters
from jentic_one.control.web.deps import get_connect_session_service
from jentic_one.control.web.routers import integrations as integrations_router
from jentic_one.control.web.schemas.integrations import AmendSessionRequest
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.config import GrantExpiryConfig
from jentic_one.shared.models import ActorType
from jentic_one.shared.pagination import InvalidCursorError
from jentic_one.shared.resilience import RateLimiter
from jentic_one.shared.state import MemoryStateBackend
from jentic_one.shared.web import deps as shared_deps

_USER_IDENTITY = Identity(sub="usr_alice", permissions=["credentials:write"])
_AGENT_IDENTITY = Identity(
    sub="agnt_scout",
    permissions=["credentials:connect", "credentials:write"],
    actor_type=ActorType.AGENT,
)


def _build_app(*, svc: Any, identity: Identity = _USER_IDENTITY) -> FastAPI:
    """Build a minimal FastAPI app with only the integrations router.

    The service is passed in as an AsyncMock spec'd on ConnectSessionService
    so tests can assert on the exact args the router forwarded. Identity
    is stubbed via ``resolve_identity`` — that dependency is the single
    identity source ``get_current_identity`` delegates through.
    """
    app = FastAPI()
    app.include_router(integrations_router.router)
    # Error → problem-details mapping lives in app-level exception handlers
    # (control/web/errors.py) plus the shared ``ProblemDetailException``
    # handler that ``create_surface_app`` installs. Wire both so the router
    # contract is exercised with the same envelope shape production hits —
    # otherwise ``raise TooManyRequests(...)`` would fall through to
    # FastAPI's default JSON encoder and lose the ``problem+json`` type.
    app.add_exception_handler(ProblemDetailException, problem_detail_exception_handler)  # type: ignore[arg-type]
    for exc_class, handler in get_exception_handlers():
        app.add_exception_handler(exc_class, handler)
    app.dependency_overrides[get_connect_session_service] = lambda: svc
    app.dependency_overrides[shared_deps.resolve_identity] = lambda: identity
    # ``:confirm`` reads the state TTL and public origin to set the
    # browser-binding cookie; nothing else in this router touches ``Context``.
    app.dependency_overrides[shared_deps.get_ctx] = lambda: _CTX
    # The connect limiters production installs on the shared-state backend.
    install_connect_limiters(app, SimpleNamespace(state_backend=MemoryStateBackend()))  # type: ignore[arg-type]
    return app


_CTX = SimpleNamespace(
    config=SimpleNamespace(
        credentials=SimpleNamespace(connect=SimpleNamespace(state_ttl_seconds=600)),
        server=SimpleNamespace(public_base_url=""),
        grant_expiry=GrantExpiryConfig(),
    )
)


# ---------------------------------------------------------------------------
# POST /integrations:connect
# ---------------------------------------------------------------------------


def test_connect_uses_agent_identity_when_caller_is_agent() -> None:
    # Agent callers get their own identity injected — the payload
    # ``agent_id`` is refused outright (see the dedicated test below).
    # This is the load-bearing anti-spoofing property of the endpoint.
    svc = AsyncMock(spec=ConnectSessionService)
    svc.create_session = AsyncMock(
        return_value=CreatedSession(
            session_id="sess_1",
            approval_url="https://example.com/app/agents?approve=sess_1",
            poll_token="tok",
            resolved_flow="device_authorization",
        )
    )
    app = _build_app(svc=svc, identity=_AGENT_IDENTITY)
    with TestClient(app) as client:
        resp = client.post("/integrations:connect", json={"vendor": "gh"})
    assert resp.status_code == 201
    call = svc.create_session.await_args
    assert call is not None
    assert call.kwargs["agent_id"] == "agnt_scout"
    assert call.kwargs["identity"].sub == "agnt_scout"


def test_connect_refuses_agent_caller_passing_agent_id() -> None:
    # Agent callers are refused if they pass ``agent_id`` in the payload —
    # the caller *is* the agent, so binding to a different id is a
    # permission-boundary violation. This holds even when the passed id
    # matches the caller's own identity (belt + braces: the caller has
    # no legitimate reason to send it).
    svc = AsyncMock(spec=ConnectSessionService)
    app = _build_app(svc=svc, identity=_AGENT_IDENTITY)
    with TestClient(app) as client:
        resp = client.post(
            "/integrations:connect",
            json={"vendor": "gh", "agent_id": "agnt_scout"},
        )
    assert resp.status_code == 403
    svc.create_session.assert_not_called()


def test_connect_allows_user_caller_without_agent_id() -> None:
    # ``agent_id`` is optional today — credentials still bind through
    # toolkits, so the eventual permission grant is a no-op when no
    # agent is named. Will become mandatory once agent-credential
    # bindings replace toolkit membership.
    svc = AsyncMock(spec=ConnectSessionService)
    svc.create_session = AsyncMock(
        return_value=CreatedSession(
            session_id="sess_1",
            approval_url="https://example.com/app/agents?approve=sess_1",
            poll_token="tok",
            resolved_flow="device_authorization",
        )
    )
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        resp = client.post("/integrations:connect", json={"vendor": "gh"})
    assert resp.status_code == 201
    call = svc.create_session.await_args
    assert call is not None
    assert call.kwargs["agent_id"] is None
    assert call.kwargs["identity"].sub == "usr_alice"


def test_connect_maps_unknown_vendor_to_404() -> None:
    svc = AsyncMock(spec=ConnectSessionService)
    svc.create_session = AsyncMock(side_effect=UnknownVendorError("nope"))
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        resp = client.post("/integrations:connect", json={"vendor": "nope"})
    assert resp.status_code == 404


def test_connect_maps_manual_flows_disabled_and_unsupported_target_kind() -> None:
    """The API-target gate is a coded 404; an unhandled target kind is an internal 500."""
    svc = AsyncMock(spec=ConnectSessionService)
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    svc.create_session = AsyncMock(side_effect=ManualFlowsDisabledError())
    with TestClient(app) as client:
        resp = client.post("/integrations:connect", json={"vendor": "gh"})
    assert resp.status_code == 404
    assert resp.json()["type"].endswith("manual_flows_disabled")

    svc.create_session = AsyncMock(
        side_effect=UnsupportedTargetKindError(None, "api", "create a session")
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.post("/integrations:connect", json={"vendor": "gh"})
    assert resp.status_code == 500
    assert resp.json()["type"].endswith("connect_session_error")


def test_connect_maps_ambiguous_vendor_to_400() -> None:
    """No pin + several matching registrations → the caller must pin one."""
    svc = AsyncMock(spec=ConnectSessionService)
    svc.create_session = AsyncMock(
        side_effect=AmbiguousVendorError("googleapis-com", None, ["oar_a", "oar_b"])
    )
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        resp = client.post("/integrations:connect", json={"vendor": "googleapis-com"})
    assert resp.status_code == 400
    body = resp.json()
    assert body["type"].endswith("ambiguous_vendor")
    # The key and the apps it counted, so a client lists exactly those.
    assert body["vendor"] == "googleapis-com"
    assert body["registration_ids"] == ["oar_a", "oar_b"]


def test_connect_rejects_unknown_fields() -> None:
    """A typo'd pin (e.g. ``oauth_app_id``) must 422, not silently go unpinned."""
    svc = AsyncMock(spec=ConnectSessionService)
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        resp = client.post("/integrations:connect", json={"vendor": "gh", "oauth_app_id": "oar_1"})
    assert resp.status_code == 422
    svc.create_session.assert_not_called()


def test_connect_returns_session_id_and_poll_token() -> None:
    # The UI + agents both depend on this response shape — session_id
    # is the URL pivot for confirm/status, and poll_token is the
    # capability that gates the status endpoint.
    svc = AsyncMock(spec=ConnectSessionService)
    svc.create_session = AsyncMock(
        return_value=CreatedSession(
            session_id="sess_9",
            approval_url="https://example.com/app/agents?approve=sess_9",
            poll_token="tok9",
            resolved_flow="authorization_code",
        )
    )
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        resp = client.post(
            "/integrations:connect", json={"vendor": "auth-vendor", "agent_id": "agnt_1"}
        )
    assert resp.status_code == 201
    body = resp.json()
    assert body == {
        "session_id": "sess_9",
        "approval_url": "https://example.com/app/agents?approve=sess_9",
        "poll_token": "tok9",
        "resolved_flow": "authorization_code",
        "revision_id": None,
    }


# ---------------------------------------------------------------------------
# GET /connect-sessions/{id}
# ---------------------------------------------------------------------------


def test_get_review_data_returns_scope_catalog() -> None:
    svc = AsyncMock(spec=ConnectSessionService)
    svc.get_review_data = AsyncMock(
        return_value=ReviewData(
            session_id="sess_1",
            state="created",
            vendor_key="gh",
            vendor_display_name="GitHub",
            resolved_flow="device_authorization",
            reason=None,
            requested_by_actor_id="agnt_1",
            scopes=[
                ScopeView(
                    name="repo",
                    classification="write",
                    default=False,
                    requested=True,
                    description="Full control of private repositories",
                )
            ],
            requested_permission_rules=[],
            api_vendor="gh",
            api_name="gh/api.gh",
            api_version=None,
        )
    )
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        resp = client.get("/connect-sessions/sess_1", params={"poll_token": "tok"})
    assert resp.status_code == 200
    call = svc.get_review_data.await_args
    assert call is not None
    assert call.kwargs["poll_token"] == "tok"
    body = resp.json()
    assert body["vendor_display_name"] == "GitHub"
    assert body["scopes"][0] == {
        "name": "repo",
        "classification": "write",
        "default": False,
        "requested": True,
        "description": "Full control of private repositories",
    }


def test_session_routes_forward_a_missing_poll_token_with_the_identity() -> None:
    # The poll token is optional on review / status / cancel: the target
    # agent's owner or org:admin may act without it. The router forwards
    # ``None`` plus the caller's identity and leaves the token-or-owner
    # decision to the service (which answers a uniform 403 otherwise).
    svc = AsyncMock(spec=ConnectSessionService)
    svc.get_review_data = AsyncMock(side_effect=InvalidPollTokenError("invalid poll_token"))
    svc.get_status = AsyncMock(return_value=StatusResult(status="pending"))
    svc.cancel_session = AsyncMock(return_value=None)
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        review = client.get("/connect-sessions/sess_1")
        status = client.get("/connect-sessions/sess_1/status")
        cancel = client.post("/connect-sessions/sess_1:cancel")
    assert review.status_code == 403
    assert status.status_code == 200
    assert cancel.status_code == 204
    for mock in (svc.get_review_data, svc.get_status, svc.cancel_session):
        call = mock.await_args
        assert call is not None
        assert call.kwargs["poll_token"] is None
        assert call.kwargs["identity"] is _USER_IDENTITY


def test_invalid_poll_token_detail_is_static() -> None:
    # The service raises ``InvalidPollTokenError`` with different messages
    # for "no session" and "wrong token"; the client must see one detail so
    # the body is no more of an enumeration oracle than the status code.
    svc = AsyncMock(spec=ConnectSessionService)
    svc.get_status = AsyncMock(side_effect=InvalidPollTokenError("poll_token mismatch"))
    svc.cancel_session = AsyncMock(side_effect=InvalidPollTokenError("invalid poll_token"))
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        mismatch = client.get("/connect-sessions/sess_1/status", params={"poll_token": "t"})
        missing = client.post("/connect-sessions/sess_x:cancel")
    assert mismatch.status_code == missing.status_code == 403
    assert mismatch.json()["type"] == missing.json()["type"] == "invalid_poll_token"
    assert mismatch.json()["detail"] == missing.json()["detail"]
    assert "mismatch" not in mismatch.json()["detail"]


def test_get_review_data_maps_invalid_poll_token_uniformly_to_403() -> None:
    # Missing session and token mismatch both surface as
    # ``InvalidPollTokenError`` → 403 (no session-id enumeration oracle;
    # session ids ride approval URLs, so they are not secrets).
    svc = AsyncMock(spec=ConnectSessionService)
    svc.get_review_data = AsyncMock(side_effect=InvalidPollTokenError("invalid poll_token"))
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        resp = client.get("/connect-sessions/sess_missing", params={"poll_token": "t"})
    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# POST /connect-sessions/{id}:confirm — discriminated response shapes
# ---------------------------------------------------------------------------


def test_confirm_device_authorization_serialises_user_code_response() -> None:
    # The discriminated response by ``kind`` is the UI's routing hook:
    # a device_code response drives the AwaitingStep with the user_code
    # panel; an authorization_code response drives the redirect panel.
    # Cross-wiring the two ships broken UX to the human.
    svc = AsyncMock(spec=ConnectSessionService)
    svc.confirm = AsyncMock(
        return_value=DeviceAuthorizationConfirmResult(
            user_code="ABCD-1234",
            verification_uri="https://idp.example.com/device",
            verification_uri_complete=None,
            poll_interval_seconds=5,
        )
    )
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        resp = client.post(
            "/connect-sessions/sess_1:confirm",
            params={"poll_token": "tok"},
            json={"confirmed_scopes": ["repo"], "permission_rules": []},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["kind"] == "device_authorization"
    assert body["user_code"] == "ABCD-1234"
    assert body["poll_interval_seconds"] == 5


def test_confirm_authorization_code_serialises_authorize_url_response() -> None:
    svc = AsyncMock(spec=ConnectSessionService)
    svc.confirm = AsyncMock(
        return_value=AuthCodeConfirmResult(authorize_url="https://idp.example.com/authorize?...")
    )
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        resp = client.post(
            "/connect-sessions/sess_1:confirm",
            params={"poll_token": "tok"},
            json={"confirmed_scopes": ["scope-a"], "permission_rules": []},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["kind"] == "authorization_code"
    assert body["authorize_url"].startswith("https://idp.example.com/authorize")


def test_confirm_maps_self_confirm_to_403() -> None:
    svc = AsyncMock(spec=ConnectSessionService)
    svc.confirm = AsyncMock(side_effect=ConfirmationForbiddenError("agents cannot self-confirm"))
    app = _build_app(svc=svc, identity=_AGENT_IDENTITY)
    with TestClient(app) as client:
        resp = client.post(
            "/connect-sessions/sess_1:confirm",
            params={"poll_token": "tok"},
            json={"confirmed_scopes": [], "permission_rules": []},
        )
    assert resp.status_code == 403


def test_confirm_maps_invalid_state_to_409() -> None:
    svc = AsyncMock(spec=ConnectSessionService)
    svc.confirm = AsyncMock(side_effect=InvalidStateTransitionError("sess_1", "polling", "confirm"))
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        resp = client.post(
            "/connect-sessions/sess_1:confirm",
            params={"poll_token": "tok"},
            json={"confirmed_scopes": [], "permission_rules": []},
        )
    assert resp.status_code == 409


def test_confirm_maps_scope_validation_to_400_with_unknown_scopes() -> None:
    # Unknown scopes surface the offending list so the UI can highlight
    # exactly which checkbox to clear — a generic 400 with a plain string
    # would push that debugging onto the human.
    svc = AsyncMock(spec=ConnectSessionService)
    svc.confirm = AsyncMock(side_effect=ScopeValidationError(["bogus_scope", "other_bogus"]))
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        resp = client.post(
            "/connect-sessions/sess_1:confirm",
            params={"poll_token": "tok"},
            json={
                "confirmed_scopes": ["bogus_scope", "other_bogus"],
                "permission_rules": [],
            },
        )
    assert resp.status_code == 400
    body = resp.json()
    assert body["unknown_scopes"] == ["bogus_scope", "other_bogus"]


# ---------------------------------------------------------------------------
# GET /connect-sessions/{id}/status
# ---------------------------------------------------------------------------


def test_status_returns_pending() -> None:
    svc = AsyncMock(spec=ConnectSessionService)
    svc.get_status = AsyncMock(return_value=StatusResult(status="pending"))
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        resp = client.get("/connect-sessions/sess_1/status", params={"poll_token": "tok"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "pending"
    assert body["credential_id"] is None


def test_status_returns_connected_with_bound_scopes() -> None:
    svc = AsyncMock(spec=ConnectSessionService)
    svc.get_status = AsyncMock(
        return_value=StatusResult(
            status="connected",
            connected_as="alice",
            credential_id="cred_1",
            bound_scopes=["repo", "read:user"],
        )
    )
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        resp = client.get("/connect-sessions/sess_9/status", params={"poll_token": "tok9"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "connected"
    assert body["connected_as"] == "alice"
    assert body["bound_scopes"] == ["repo", "read:user"]


def test_status_maps_invalid_poll_token_to_403() -> None:
    # The poll_token is the *only* capability check on this endpoint —
    # a leaky mapping (e.g. 404) would let a caller enumerate session
    # ids by observing status-code differences.
    svc = AsyncMock(spec=ConnectSessionService)
    svc.get_status = AsyncMock(side_effect=InvalidPollTokenError("mismatch"))
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        resp = client.get("/connect-sessions/sess_1/status", params={"poll_token": "wrong"})
    assert resp.status_code == 403


def test_status_maps_invalid_poll_token_uniformly_to_403() -> None:
    # ``get_status`` is designed to raise ``InvalidPollTokenError`` for both
    # "session missing" and "poll_token mismatch" (the enumeration-oracle
    # guard). Router must map it to 403 — a 404 branch here would silently
    # reintroduce the leak.
    svc = AsyncMock(spec=ConnectSessionService)
    svc.get_status = AsyncMock(side_effect=InvalidPollTokenError("mismatch"))
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        resp = client.get("/connect-sessions/sess_x/status", params={"poll_token": "t"})
    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# GET /connect-sessions — console list
# ---------------------------------------------------------------------------

_READER_IDENTITY = Identity(sub="usr_reader", permissions=["credentials:read"])


def _summary(session_id: str = "cs_1", state: str = "created") -> SessionSummary:
    return SessionSummary(
        session_id=session_id,
        state=state,
        vendor_key="gh",
        vendor_display_name="GitHub",
        agent_id="agnt_scout",
        requested_by_actor_id="usr_reader",
        reason="need repo access",
        connected_as=None,
        error_code=None,
        created_at=dt.datetime(2026, 9, 16, 12, 0, 0, tzinfo=dt.UTC),
        credential_id=f"cred_{session_id}",
    )


def test_list_sessions_returns_paginated_envelope() -> None:
    svc = AsyncMock(spec=ConnectSessionService)
    svc.list_all = AsyncMock(
        return_value=SessionPage(
            data=[_summary("cs_1"), _summary("cs_2", state="connected")],
            has_more=True,
            next_cursor="opaque-cursor",
        )
    )
    app = _build_app(svc=svc, identity=_READER_IDENTITY)
    with TestClient(app) as client:
        resp = client.get("/connect-sessions", params={"cursor": "c0", "limit": 2})
    assert resp.status_code == 200
    body = resp.json()
    assert [row["session_id"] for row in body["data"]] == ["cs_1", "cs_2"]
    assert [row["credential_id"] for row in body["data"]] == ["cred_cs_1", "cred_cs_2"]
    assert body["has_more"] is True
    assert body["next_cursor"] == "opaque-cursor"
    call = svc.list_all.await_args
    assert call is not None
    assert call.kwargs["cursor"] == "c0"
    assert call.kwargs["limit"] == 2
    assert call.kwargs["identity"].sub == "usr_reader"


def test_list_sessions_forwards_state_and_vendor_filters() -> None:
    svc = AsyncMock(spec=ConnectSessionService)
    svc.list_all = AsyncMock(return_value=SessionPage(data=[], has_more=False, next_cursor=None))
    app = _build_app(svc=svc, identity=_READER_IDENTITY)
    with TestClient(app) as client:
        resp = client.get("/connect-sessions", params={"state": "polling", "vendor": "gh"})
    assert resp.status_code == 200
    call = svc.list_all.await_args
    assert call is not None
    assert call.kwargs["state"] == "polling"
    assert call.kwargs["vendor"] == "gh"


def test_list_sessions_lists_a_failed_session() -> None:
    # Disabling a user cancels their open sessions by marking them ``failed``
    # and leaving the rows, so the list must serve that state, not answer 500.
    svc = AsyncMock(spec=ConnectSessionService)
    failed = _summary("cs_cancelled", state="failed")
    svc.list_all = AsyncMock(
        return_value=SessionPage(data=[failed], has_more=False, next_cursor=None)
    )
    app = _build_app(svc=svc, identity=_READER_IDENTITY)
    with TestClient(app) as client:
        listed = client.get("/connect-sessions")
        filtered = client.get("/connect-sessions", params={"state": "failed"})
    assert listed.status_code == 200
    assert [row["state"] for row in listed.json()["data"]] == ["failed"]
    assert filtered.status_code == 200
    assert svc.list_all.await_args.kwargs["state"] == "failed"


def test_list_sessions_rejects_unknown_state_with_422() -> None:
    # ``state`` is a closed vocabulary (the session state machine) — an
    # unknown value is schema-invalid, not an empty result set.
    svc = AsyncMock(spec=ConnectSessionService)
    app = _build_app(svc=svc, identity=_READER_IDENTITY)
    with TestClient(app) as client:
        resp = client.get("/connect-sessions", params={"state": "bogus"})
    assert resp.status_code == 422
    svc.list_all.assert_not_called()


def test_list_sessions_never_includes_poll_token() -> None:
    # The poll_token is the capability that gates /status and :cancel —
    # leaking it through the console list would let any credentials:read
    # holder drive someone else's in-flight session.
    svc = AsyncMock(spec=ConnectSessionService)
    svc.list_all = AsyncMock(
        return_value=SessionPage(data=[_summary()], has_more=False, next_cursor=None)
    )
    app = _build_app(svc=svc, identity=_READER_IDENTITY)
    with TestClient(app) as client:
        resp = client.get("/connect-sessions")
    assert resp.status_code == 200
    row = resp.json()["data"][0]
    assert "poll_token" not in row
    assert set(row) == {
        "session_id",
        "state",
        "vendor_key",
        "vendor_display_name",
        "agent_id",
        "requested_by_actor_id",
        "reason",
        "connected_as",
        "error_code",
        "created_at",
        "credential_id",
        "intent",
    }


def test_list_sessions_maps_invalid_cursor_to_400() -> None:
    # InvalidCursorError is mapped by the surface's cursor_error_handler
    # (registered via control/web/app.get_exception_handlers), not inline
    # in the router — register it on the test app the same way the
    # combined app factory does.
    svc = AsyncMock(spec=ConnectSessionService)
    svc.list_all = AsyncMock(side_effect=InvalidCursorError("Invalid pagination cursor"))
    app = _build_app(svc=svc, identity=_READER_IDENTITY)
    for exc_class, handler in get_exception_handlers():
        app.add_exception_handler(exc_class, handler)
    with TestClient(app) as client:
        resp = client.get("/connect-sessions", params={"cursor": "not-base64"})
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Per-actor rate limit on POST /integrations:connect
# ---------------------------------------------------------------------------


def test_connect_rate_limit_returns_429_with_retry_after() -> None:
    # The router builds a token-bucket limiter lazily; a burst of
    # requests from the same actor must land a 429 before the burst is
    # exhausted by any legitimate load. Set the rpm/burst to tight
    # values for the duration of this test so we can trip the limiter
    # in a handful of calls without shipping unrealistic knobs.
    svc = AsyncMock(spec=ConnectSessionService)
    svc.create_session = AsyncMock(
        return_value=CreatedSession(
            session_id="sess_1",
            approval_url="https://example.com/app",
            poll_token="tok",
            resolved_flow="device_authorization",
        )
    )
    app = _build_app(svc=svc, identity=_USER_IDENTITY)

    # Tighten the caps so the burst is 2, then the third call must 429.
    app.state.integrations_connect_limiter = RateLimiter(
        MemoryStateBackend(),
        default_rpm=1,
        burst=2,
        namespace="test_integrations_connect",
    )

    with TestClient(app) as client:
        assert client.post("/integrations:connect", json={"vendor": "gh"}).status_code == 201
        assert client.post("/integrations:connect", json={"vendor": "gh"}).status_code == 201
        third = client.post("/integrations:connect", json={"vendor": "gh"})
        assert third.status_code == 429
        assert "Retry-After" in third.headers
        assert int(third.headers["Retry-After"]) >= 1
        # RFC 9457 problem+json envelope — the router raises ``TooManyRequests``
        # rather than building an ad-hoc ``JSONResponse`` (see module
        # docstring); the shared handler chain then produces this shape.
        assert third.headers["content-type"].startswith("application/problem+json")
        assert third.json()["type"] == "rate_limit_exceeded"


def test_confirm_forwards_poll_token_or_none_with_identity() -> None:
    # ``:confirm`` accepts the poll token or, without it, an owner / org:admin
    # identity — the router forwards whichever it got plus the full identity
    # (the token-or-owner gate and agent-ownership validation live in the
    # service).
    svc = AsyncMock(spec=ConnectSessionService)
    svc.confirm = AsyncMock(
        return_value=AuthCodeConfirmResult(authorize_url="https://idp.example.com/authorize")
    )
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        bare = client.post(
            "/connect-sessions/sess_1:confirm",
            json={"confirmed_scopes": [], "permission_rules": []},
        )
        assert bare.status_code == 200
        bare_call = svc.confirm.await_args
        assert bare_call is not None
        assert bare_call.kwargs["poll_token"] is None
        assert bare_call.kwargs["identity"] is _USER_IDENTITY

        resp = client.post(
            "/connect-sessions/sess_1:confirm",
            params={"poll_token": "tok"},
            json={"confirmed_scopes": [], "permission_rules": []},
        )
    assert resp.status_code == 200
    call = svc.confirm.await_args
    assert call is not None
    assert call.kwargs["poll_token"] == "tok"
    assert call.kwargs["identity"] is _USER_IDENTITY


def test_confirm_maps_inactive_agent_to_409() -> None:
    svc = AsyncMock(spec=ConnectSessionService)
    svc.confirm = AsyncMock(side_effect=AgentInactiveError("agnt_old", "archived"))
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        resp = client.post(
            "/connect-sessions/sess_1:confirm",
            json={"confirmed_scopes": [], "permission_rules": []},
        )
    assert resp.status_code == 409
    assert resp.json()["type"] == "connect_session_agent_inactive"


def test_confirm_maps_agent_not_found_to_400() -> None:
    svc = AsyncMock(spec=ConnectSessionService)
    svc.confirm = AsyncMock(side_effect=AgentNotFoundError("agnt_ghost"))
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        resp = client.post(
            "/connect-sessions/sess_1:confirm",
            params={"poll_token": "tok"},
            json={"confirmed_scopes": [], "permission_rules": [], "agent_id": "agnt_ghost"},
        )
    assert resp.status_code == 400


def test_confirm_maps_vendor_upstream_error_to_502_retryable() -> None:
    # A vendor-side ``begin`` failure is not a server fault and not
    # permanent (the service rolls the session back to ``created``): the
    # human must see a retryable 502 problem detail, never a raw 500.
    svc = AsyncMock(spec=ConnectSessionService)
    svc.confirm = AsyncMock(side_effect=DeviceAuthorizationUpstreamError(404))
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    with TestClient(app) as client:
        resp = client.post(
            "/connect-sessions/sess_1:confirm",
            params={"poll_token": "tok"},
            json={"confirmed_scopes": [], "permission_rules": []},
        )
    assert resp.status_code == 502
    body = resp.json()
    assert body["retryable"] is True


def test_confirm_shares_connect_rate_limit_bucket() -> None:
    # ``:confirm`` is the endpoint that actually calls the vendor (device
    # ``begin``), and a failed begin leaves the session retryable — during
    # a vendor incident it must not be free to hammer. Same per-actor
    # bucket as ``:connect``.
    svc = AsyncMock(spec=ConnectSessionService)
    svc.confirm = AsyncMock(
        return_value=AuthCodeConfirmResult(authorize_url="https://idp.example.com/authorize")
    )
    app = _build_app(svc=svc, identity=_USER_IDENTITY)
    app.state.integrations_connect_limiter = RateLimiter(
        MemoryStateBackend(),
        default_rpm=1,
        burst=2,
        namespace="test_integrations_confirm",
    )
    with TestClient(app) as client:
        payload: dict[str, list[str]] = {"confirmed_scopes": [], "permission_rules": []}
        params = {"poll_token": "tok"}
        first = client.post("/connect-sessions/sess_1:confirm", params=params, json=payload)
        second = client.post("/connect-sessions/sess_1:confirm", params=params, json=payload)
        third = client.post("/connect-sessions/sess_1:confirm", params=params, json=payload)
    assert first.status_code == 200
    assert second.status_code == 200
    assert third.status_code == 429
    assert "Retry-After" in third.headers
    assert third.headers["content-type"].startswith("application/problem+json")
    assert third.json()["type"] == "rate_limit_exceeded"


def test_an_amend_of_nothing_but_nulls_is_refused() -> None:
    """``{"reason": null}`` carried a field but asked for nothing.

    Every such call appended a revision, so a caller could grow a session's
    chain without ever changing what it asks for.
    """
    with pytest.raises(ValidationError):
        AmendSessionRequest.model_validate({"reason": None})
    with pytest.raises(ValidationError):
        AmendSessionRequest.model_validate({"reason": None, "requested_scopes": None})
    # One field carrying a value is a change, including clearing the rules.
    assert AmendSessionRequest.model_validate({"reason": "why"}).reason == "why"
    assert AmendSessionRequest.model_validate({"requested_scopes": []}).requested_scopes == []

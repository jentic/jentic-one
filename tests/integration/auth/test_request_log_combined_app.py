"""End-to-end: the combined app logs authenticated GETs.

Drives the real ``create_combined_app`` in-process over ASGI with a real login
JWT from ``AuthService.login``, so it pins the whole path — middleware
installation, the shared ``resolve_identity`` marking the request, and the
``authenticated_request`` log event — rather than the middleware in isolation.
"""

from __future__ import annotations

import pytest
import structlog
from httpx import ASGITransport, AsyncClient

from jentic_one.admin.services.auth_service import AuthService
from jentic_one.shared.auth.identity import LoginPayload
from jentic_one.shared.context import Context
from jentic_one.shared.redaction import REDACTED
from jentic_one.shared.web.app_factory import create_combined_app
from jentic_one.shared.web.request_log import REQUEST_LOG_EVENT
from tests.integration.auth.seeds import SEED_PASSWORD, seed_password_user

pytestmark = pytest.mark.integration

_USER_ID = "usr_request_log_e2e"


async def test_combined_app_logs_authenticated_get_with_user(
    integration_context: Context,
    clean_grants: None,
    clean_user_secrets: None,
) -> None:
    user_id, email = await seed_password_user(integration_context, _USER_ID)
    bundle = await AuthService(integration_context).login(
        LoginPayload(email=email, password=SEED_PASSWORD)
    )
    app = create_combined_app(integration_context, ["registry", "admin", "control", "auth"])

    with structlog.testing.capture_logs() as logs:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
            ok = await c.get(
                "/users/me?view=full", headers={"Authorization": f"Bearer {bundle.access_token}"}
            )
            anonymous = await c.get("/users/me")
    assert ok.status_code == 200, ok.text
    assert anonymous.status_code == 401

    events = [e for e in logs if e["event"] == REQUEST_LOG_EVENT]
    assert [(e["request"], e["actor_id"], e["actor_type"], e["status_code"]) for e in events] == [
        (f"/users/me?view={REDACTED}", user_id, "user", 200)
    ]
    assert events[0]["request_id"] == ok.headers["x-request-id"]

"""Unit tests: an extension-managed credential's binding is never renewed or edited.

``:renew`` and ``PATCH /agents/{id}/credentials/{credential_id}`` answer 409
``credential_managed`` for it, as binding and ``:resume`` do, and a
``grant_renewal`` decision reads it as not renewable.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from jentic_one.auth.services.agent_service import AgentService
from jentic_one.auth.services.errors import AuthServiceError, CredentialNotBindableError
from jentic_one.auth.services.grant_renewer import AgentGrantRenewer
from jentic_one.auth.web.deps import get_agent_service
from jentic_one.auth.web.errors import service_error_handler
from jentic_one.auth.web.routers import agents
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.web.deps import resolve_identity

_AGENT = "agnt_managed1"
_CREDENTIAL = "cred_managed1"


def _admin() -> Identity:
    return Identity(
        sub="usr_admin",
        email="admin@example.com",
        permissions=["agents:write", "agents:read", "org:admin"],
    )


@pytest.fixture()
def client() -> TestClient:
    svc = MagicMock(spec=AgentService)
    svc.renew_credential = AsyncMock(side_effect=CredentialNotBindableError(_CREDENTIAL))
    svc.update_credential_binding = AsyncMock(side_effect=CredentialNotBindableError(_CREDENTIAL))
    app = FastAPI()
    app.include_router(agents.router)
    app.add_exception_handler(AuthServiceError, service_error_handler)
    app.dependency_overrides[resolve_identity] = _admin
    app.dependency_overrides[get_agent_service] = lambda: svc
    app.state.ctx = MagicMock()
    return TestClient(app)


def test_renew_of_a_managed_credential_binding_is_409(client: TestClient) -> None:
    resp = client.post(f"/agents/{_AGENT}/credentials/{_CREDENTIAL}:renew")
    assert resp.status_code == 409
    assert resp.json()["type"].endswith("credential_managed")


def test_patch_of_a_managed_credential_binding_is_409(client: TestClient) -> None:
    resp = client.patch(f"/agents/{_AGENT}/credentials/{_CREDENTIAL}", json={"max_quota": 5})
    assert resp.status_code == 409
    assert resp.json()["type"].endswith("credential_managed")


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", "/agents/{agent_id}/credentials/{credential_id}:renew"),
        ("patch", "/agents/{agent_id}/credentials/{credential_id}"),
    ],
)
def test_renew_and_patch_document_the_credential_managed_409(method: str, path: str) -> None:
    app = FastAPI()
    app.include_router(agents.router)
    operation = app.openapi()["paths"][path][method]
    assert "credential_managed" in operation["responses"]["409"]["description"]
    assert "credential_managed" in operation["description"]


async def test_grant_renewer_reads_a_managed_credential_as_not_renewable() -> None:
    renewer = AgentGrantRenewer(MagicMock())
    renewer._agents = MagicMock(spec=AgentService)
    renewer._agents.require_renewable = AsyncMock(
        side_effect=CredentialNotBindableError(_CREDENTIAL)
    )
    assert not await renewer.may_renew(
        identity=_admin(), agent_id=_AGENT, credential_id=_CREDENTIAL
    )

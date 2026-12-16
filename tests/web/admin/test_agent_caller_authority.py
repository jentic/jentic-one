"""An ``org:admin`` agent can use its permissions on ``/users``, ``/permissions``, ``/agents``.

Issue #2203.

The agent is owned by an ``org:admin`` user and holds ``org:admin`` itself, so
every check should admit it the way it admits its owner.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete, or_, select

from jentic_one.admin.core.schema.actor_permission_grants import ActorPermissionGrant
from jentic_one.admin.core.schema.agents import Agent
from jentic_one.admin.core.schema.audit import AuditEntry
from jentic_one.admin.repos import (
    ActorPermissionGrantRepository,
    AgentRepository,
    UserPermissionGrantRepository,
)
from jentic_one.admin.services._support.tokens import issue_jwt
from jentic_one.auth.web.app import create_app as create_auth_app
from jentic_one.shared.context import Context
from jentic_one.shared.models import ActorStatus, ActorType
from tests.web.admin.conftest import _build_app
from tests.web.conftest import noop_lifespan

pytestmark = pytest.mark.integration


def _agent_token(ctx: Context, agent_id: str, owner_id: str, permissions: list[str]) -> str:
    config = ctx.config.admin.auth
    claims = {
        "sub": agent_id,
        "email": "",
        "actor_type": "agent",
        "parent_actor_id": owner_id,
        "permissions": permissions,
        "must_change_password": False,
    }
    return issue_jwt(claims, config.jwt_secret.get_secret_value(), config.jwt_ttl_seconds)


def _auth_app(ctx: Context) -> FastAPI:
    app = create_auth_app(ctx)
    app.router.lifespan_context = noop_lifespan
    return app


async def _make_agent(ctx: Context, owner_id: str, name: str, permissions: set[str]) -> str:
    async with ctx.admin_db.transaction() as session:
        agent = await AgentRepository.create(
            session,
            name=name,
            owner_id=owner_id,
            registered_by=owner_id,
            created_by=owner_id,
            status=ActorStatus.ACTIVE,
        )
        for permission in sorted(permissions):
            await ActorPermissionGrantRepository.grant(
                session,
                actor_id=agent.id,
                actor_type=ActorType.AGENT,
                permission=permission,
                granted_by=owner_id,
                created_by=owner_id,
            )
    return agent.id


@pytest.fixture()
async def admin_agent_id(web_context: Context, admin_user_id: str) -> AsyncGenerator[str, None]:
    """An active agent holding ``org:admin``, owned by the ``org:admin`` user.

    Teardown removes every agent the admin owns (including any the agent
    created) before the admin user goes.
    """
    ctx = web_context
    agent_id = await _make_agent(ctx, admin_user_id, "admin-agent", {"org:admin"})
    yield agent_id

    async with ctx.admin_db.transaction() as session:
        owned = list(
            (
                await session.execute(select(Agent.id).where(Agent.owner_id == admin_user_id))
            ).scalars()
        )
        for aid in owned:
            await session.execute(
                delete(AuditEntry).where(
                    or_(AuditEntry.actor_id == aid, AuditEntry.target_id == aid)
                )
            )
            await session.execute(
                delete(ActorPermissionGrant).where(ActorPermissionGrant.actor_id == aid)
            )
        await session.execute(delete(Agent).where(Agent.id.in_(owned)))


@pytest.fixture()
async def granted_user_id(web_context: Context, managed_user_id: str) -> str:
    """The managed user, holding a grant (a user with no grants was already manageable)."""
    async with web_context.admin_db.transaction() as session:
        await UserPermissionGrantRepository.set_permissions(
            session,
            managed_user_id,
            permissions={"users:read"},
            granted_by=None,
            created_by="usr_test",
        )
    return managed_user_id


@pytest.fixture()
def admin_agent_token(web_context: Context, admin_agent_id: str, admin_user_id: str) -> str:
    return _agent_token(web_context, admin_agent_id, admin_user_id, ["org:admin"])


@pytest.fixture()
def agent_admin_client(web_context: Context, admin_agent_token: str) -> Iterator[TestClient]:
    with TestClient(
        _build_app(web_context), headers={"Authorization": f"Bearer {admin_agent_token}"}
    ) as tc:
        yield tc


@pytest.fixture()
def agent_auth_client(web_context: Context, admin_agent_token: str) -> Iterator[TestClient]:
    with TestClient(
        _auth_app(web_context), headers={"Authorization": f"Bearer {admin_agent_token}"}
    ) as tc:
        yield tc


def test_list_permissions_shows_org_admin_and_everything_grantable(
    agent_admin_client: TestClient,
) -> None:
    resp = agent_admin_client.get("/permissions")

    assert resp.status_code == 200, resp.text
    entries = resp.json()["data"]
    assert "org:admin" in {e["name"] for e in entries}
    assert [e["name"] for e in entries if not e["grantable_by_caller"]] == []


def test_set_permissions_on_a_user_with_grants(
    agent_admin_client: TestClient, granted_user_id: str
) -> None:
    resp = agent_admin_client.put(
        f"/users/{granted_user_id}/permissions",
        json={"permissions": ["users:read", "org:admin"]},
    )

    assert resp.status_code == 200, resp.text
    assert set(resp.json()["permissions"]["assigned"]) == {"users:read", "org:admin"}


def test_patch_user_changes_another_users_email(
    agent_admin_client: TestClient, granted_user_id: str
) -> None:
    resp = agent_admin_client.patch(
        f"/users/{granted_user_id}",
        json={"email": "web-managed-renamed@test.local", "first_name": "Renamed"},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["email"] == "web-managed-renamed@test.local"
    assert resp.json()["first_name"] == "Renamed"


def test_post_agents_is_owned_by_the_callers_owner_with_the_caller_as_parent(
    agent_auth_client: TestClient, admin_agent_id: str, admin_user_id: str
) -> None:
    resp = agent_auth_client.post(
        "/agents", json={"name": "child", "permissions": ["org:admin", "agents:write"]}
    )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["owner_id"] == admin_user_id
    assert body["parent_agent_id"] == admin_agent_id
    assert body["status"] == "active"


@pytest.mark.asyncio
async def test_post_agents_with_only_agents_write(
    web_context: Context, admin_agent_id: str, admin_user_id: str
) -> None:
    """The reported 409: an agent holding only ``agents:write`` / ``agents:read``."""
    ctx = web_context
    agent_id = await _make_agent(ctx, admin_user_id, "writer", {"agents:write", "agents:read"})
    token = _agent_token(ctx, agent_id, admin_user_id, ["agents:write", "agents:read"])

    with TestClient(_auth_app(ctx), headers={"Authorization": f"Bearer {token}"}) as tc:
        resp = tc.post("/agents", json={"name": "grandchild"})

    assert resp.status_code == 201, resp.text
    assert resp.json()["owner_id"] == admin_user_id
    assert resp.json()["parent_agent_id"] == agent_id

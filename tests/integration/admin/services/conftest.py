"""Fixtures for tests that need real users and agents with stored grants (#2203)."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable

import pytest
from sqlalchemy import delete, or_, select

from jentic_one.admin.core.schema.actor_permission_grants import ActorPermissionGrant
from jentic_one.admin.core.schema.agents import Agent
from jentic_one.admin.core.schema.audit import AuditEntry
from jentic_one.admin.core.schema.invite_tokens import InviteToken
from jentic_one.admin.core.schema.user_permission_grants import UserPermissionGrant
from jentic_one.admin.core.schema.user_secrets import UserSecret
from jentic_one.admin.core.schema.users import User
from jentic_one.admin.repos import (
    ActorPermissionGrantRepository,
    UserPermissionGrantRepository,
    UserRepository,
)
from jentic_one.shared.context import Context
from jentic_one.shared.models import ActorStatus, ActorType, InviteState

MakeUser = Callable[..., Awaitable[str]]
MakeAgent = Callable[..., Awaitable[str]]


@pytest.fixture()
async def created_users(integration_context: Context) -> AsyncGenerator[list[str], None]:
    """Ids of users to remove after the test, however they were created."""
    ctx = integration_context
    created: list[str] = []

    yield created

    async with ctx.admin_db.transaction() as session:
        for uid in created:
            await session.execute(delete(AuditEntry).where(AuditEntry.target_id == uid))
            await session.execute(delete(InviteToken).where(InviteToken.user_id == uid))
            await session.execute(
                delete(UserPermissionGrant).where(UserPermissionGrant.user_id == uid)
            )
            await session.execute(delete(UserSecret).where(UserSecret.user_id == uid))
            await session.execute(delete(User).where(User.id == uid))


@pytest.fixture()
async def created_agents(
    integration_context: Context, created_users: list[str]
) -> AsyncGenerator[list[str], None]:
    """Ids of agents to remove after the test, with any agents they created.

    Depends on ``created_users`` so agents (which reference their owner) are
    removed before the users.
    """
    ctx = integration_context
    created: list[str] = []

    yield created

    async with ctx.admin_db.transaction() as session:
        children = (
            await session.execute(select(Agent.id).where(Agent.parent_agent_id.in_(created)))
        ).scalars()
        owned = (
            await session.execute(select(Agent.id).where(Agent.owner_id.in_(created_users)))
        ).scalars()
        doomed = set(created) | set(children) | set(owned)
        for aid in doomed:
            await session.execute(
                delete(AuditEntry).where(
                    or_(AuditEntry.actor_id == aid, AuditEntry.target_id == aid)
                )
            )
            await session.execute(
                delete(ActorPermissionGrant).where(ActorPermissionGrant.actor_id == aid)
            )
        await session.execute(delete(Agent).where(Agent.id.in_(doomed)))


@pytest.fixture()
async def make_user(integration_context: Context, created_users: list[str]) -> MakeUser:
    ctx = integration_context

    async def _make(email: str, permissions: set[str]) -> str:
        async with ctx.admin_db.transaction() as session:
            user = await UserRepository.create(
                session,
                email=email,
                first_name="Agent",
                last_name="Guard",
                invite_state=InviteState.REDEEMED,
                created_by="usr_test",
            )
            if permissions:
                await UserPermissionGrantRepository.set_permissions(
                    session,
                    user.id,
                    permissions=permissions,
                    granted_by=None,
                    created_by="usr_test",
                )
        created_users.append(user.id)
        return user.id

    return _make


@pytest.fixture()
async def make_agent(integration_context: Context, created_agents: list[str]) -> MakeAgent:
    """Create an agent, ``active`` unless ``status`` says otherwise.

    ``owner_id=None`` makes an ownerless agent.
    """
    ctx = integration_context

    async def _make(
        name: str,
        owner_id: str | None,
        permissions: set[str],
        *,
        status: ActorStatus = ActorStatus.ACTIVE,
    ) -> str:
        actor = owner_id or "usr_test"
        async with ctx.admin_db.transaction() as session:
            agent = Agent(
                name=name,
                owner_id=owner_id,
                registered_by=actor,
                created_by=actor,
                status=status,
            )
            session.add(agent)
            await session.flush()
            for permission in sorted(permissions):
                await ActorPermissionGrantRepository.grant(
                    session,
                    actor_id=agent.id,
                    actor_type=ActorType.AGENT,
                    permission=permission,
                    granted_by=actor,
                    created_by=actor,
                )
        created_agents.append(agent.id)
        return agent.id

    return _make

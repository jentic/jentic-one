"""Integration tests for agent callers of the user-management guards (#2203).

The guards compute an agent caller's authority from its ``actor_permission_grants``
capped by its owner's live user grants (not from ``user_permission_grants``),
and narrow it by the presented token. Real database, no mocking.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable

import pytest
from sqlalchemy import delete

from jentic_one.admin.core.permissions import compute_effective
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
from jentic_one.admin.services._support.user_management import caller_effective
from jentic_one.admin.services.errors import (
    OrgAdminGrantForbiddenError,
    PermissionNotGrantableError,
    UserManagementForbiddenError,
)
from jentic_one.admin.services.permission_service import PermissionService
from jentic_one.admin.services.schemas.users import UserCreatePayload, UserUpdatePayload
from jentic_one.admin.services.user_service import UserService
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.context import Context
from jentic_one.shared.models import ActorStatus, ActorType, InviteState

pytestmark = pytest.mark.integration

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
async def make_agent(
    integration_context: Context, created_users: list[str]
) -> AsyncGenerator[MakeAgent, None]:
    """Create an agent, ``active`` unless ``status`` says otherwise.

    ``owner_id=None`` makes an ownerless agent. Depends on ``created_users`` so
    agents (which reference their owner) are removed before the users.
    """
    ctx = integration_context
    created: list[str] = []

    async def _make(
        name: str,
        owner_id: str | None,
        permissions: set[str],
        *,
        status: ActorStatus = ActorStatus.ACTIVE,
    ) -> str:
        actor = owner_id or "usr_test"
        async with ctx.admin_db.transaction() as session:
            # Built directly: AgentRepository.create requires an owner.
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
        created.append(agent.id)
        return agent.id

    yield _make

    async with ctx.admin_db.transaction() as session:
        for aid in created:
            await session.execute(delete(AuditEntry).where(AuditEntry.actor_id == aid))
            await session.execute(
                delete(ActorPermissionGrant).where(ActorPermissionGrant.actor_id == aid)
            )
            await session.execute(delete(Agent).where(Agent.id == aid))


def _agent(agent_id: str, *permissions: str) -> Identity:
    return Identity(
        sub=agent_id,
        email="",
        permissions=list(permissions),
        actor_type=ActorType.AGENT,
    )


async def test_org_admin_agent_can_manage_users(
    integration_context: Context,
    make_user: MakeUser,
    make_agent: MakeAgent,
    created_users: list[str],
) -> None:
    ctx = integration_context
    owner = await make_user("ag-owner-admin@test.local", {"org:admin"})
    target = await make_user("ag-target-admin@test.local", {"users:read"})
    agent = await make_agent("ag-admin", owner, {"org:admin"})
    identity = _agent(agent, "org:admin")

    # Another user's email (org:admin only).
    await UserService(ctx).update(
        target, UserUpdatePayload(email="ag-target-admin-new@test.local"), identity=identity
    )
    # Re-permission, including granting org:admin.
    assigned = await PermissionService(ctx).set_assigned(
        target, ["users:read", "org:admin"], identity=identity
    )
    assert set(assigned) == {"users:read", "org:admin"}
    # Disable a user that has grants.
    await UserService(ctx).disable(target, identity=identity)
    # Create a user with org:admin.
    created = await UserService(ctx).create(
        UserCreatePayload(
            email="ag-created@test.local", first_name="A", last_name="B", permissions=["org:admin"]
        ),
        identity=identity,
    )
    created_users.append(created.user.id)


async def test_non_admin_agent_is_held_to_its_ceiling(
    integration_context: Context, make_user: MakeUser, make_agent: MakeAgent
) -> None:
    """A token claiming ``org:admin`` puts targets in scope; stored grants set the ceiling."""
    ctx = integration_context
    owner = await make_user("ag-owner-mgr@test.local", {"users:write", "users:read"})
    admin_target = await make_user("ag-target-priv@test.local", {"org:admin"})
    plain_target = await make_user("ag-target-plain@test.local", set())
    agent = await make_agent("ag-mgr", owner, {"users:write", "users:read"})
    identity = _agent(agent, "org:admin")

    with pytest.raises(UserManagementForbiddenError):
        await UserService(ctx).update(
            admin_target, UserUpdatePayload(first_name="X"), identity=identity
        )
    with pytest.raises(UserManagementForbiddenError):
        await UserService(ctx).update(
            plain_target, UserUpdatePayload(email="ag-plain-new@test.local"), identity=identity
        )
    with pytest.raises(OrgAdminGrantForbiddenError):
        await PermissionService(ctx).set_assigned(plain_target, ["org:admin"], identity=identity)
    with pytest.raises(PermissionNotGrantableError):
        await PermissionService(ctx).set_assigned(
            plain_target, ["credentials:write"], identity=identity
        )
    # Within its ceiling it can still grant.
    assigned = await PermissionService(ctx).set_assigned(
        plain_target, ["users:read"], identity=identity
    )
    assert assigned == ["users:read"]


async def test_agent_is_capped_by_owner_losing_org_admin(
    integration_context: Context, make_user: MakeUser, make_agent: MakeAgent
) -> None:
    ctx = integration_context
    owner = await make_user("ag-owner-demoted@test.local", {"users:write"})
    target = await make_user("ag-target-demoted@test.local", set())
    # The agent was granted org:admin while its owner held it; the owner has since lost it.
    agent = await make_agent("ag-demoted", owner, {"org:admin"})

    with pytest.raises(UserManagementForbiddenError):
        await UserService(ctx).update(
            target,
            UserUpdatePayload(email="ag-target-demoted-new@test.local"),
            identity=_agent(agent, "org:admin"),
        )


async def test_agent_cannot_grant_baseline_permissions_its_owner_lacks(
    integration_context: Context, make_user: MakeUser, make_agent: MakeAgent
) -> None:
    """The default agent baseline is not authority over people.

    ``cap_agent_permissions`` lets an agent keep ``capabilities:execute`` even
    when its owner lacks it; the guards must not let the agent hand it to a
    user, least of all back to its own owner.
    """
    ctx = integration_context
    owner = await make_user("ag-owner-baseline@test.local", {"users:write", "users:read"})
    target = await make_user("ag-target-baseline@test.local", set())
    agent = await make_agent(
        "ag-baseline", owner, {"users:write", "users:read", "capabilities:execute"}
    )
    # A token claiming org:admin puts the users in scope; stored grants set the ceiling.
    identity = _agent(agent, "org:admin")

    async with ctx.admin_db.session() as session:
        assert "capabilities:execute" not in await caller_effective(session, identity)

    for user_id in (owner, target):
        with pytest.raises(PermissionNotGrantableError):
            await PermissionService(ctx).set_assigned(
                user_id, ["users:write", "users:read", "capabilities:execute"], identity=identity
            )


async def test_caller_effective_for_agents(
    integration_context: Context, make_user: MakeUser, make_agent: MakeAgent
) -> None:
    ctx = integration_context
    admin_owner = await make_user("ag-owner-eff-admin@test.local", {"org:admin"})
    plain_owner = await make_user("ag-owner-eff-plain@test.local", {"users:write"})
    admin_agent = await make_agent("ag-eff-admin", admin_owner, {"org:admin"})
    demoted_agent = await make_agent("ag-eff-demoted", plain_owner, {"org:admin"})

    async with ctx.admin_db.session() as session:
        # Full token: the agent's own grants.
        assert "org:admin" in await caller_effective(session, _agent(admin_agent, "org:admin"))
        # Narrower token: the token's permissions bound the result.
        narrow = await caller_effective(session, _agent(admin_agent, "users:write"))
        assert narrow == compute_effective({"users:write"})
        assert "org:admin" not in narrow
        # Owner lost org:admin: the agent is capped to what the owner still holds.
        assert "org:admin" not in await caller_effective(
            session, _agent(demoted_agent, "org:admin")
        )
        # Unknown agent: nothing.
        assert await caller_effective(session, _agent("agt_missing", "org:admin")) == set()


async def test_ownerless_agent_is_uncapped(
    integration_context: Context, make_agent: MakeAgent
) -> None:
    """No owner, no owner ceiling: the agent's own grants (and the token) bound it."""
    ctx = integration_context
    agent = await make_agent("ag-ownerless", None, {"org:admin"})

    async with ctx.admin_db.session() as session:
        assert "org:admin" in await caller_effective(session, _agent(agent, "org:admin"))
        narrow = await caller_effective(session, _agent(agent, "users:write"))
        assert narrow == compute_effective({"users:write"})


@pytest.mark.parametrize(
    "status",
    [ActorStatus.PENDING, ActorStatus.REJECTED, ActorStatus.DISABLED, ActorStatus.ARCHIVED],
)
async def test_non_active_agent_holds_nothing(
    integration_context: Context,
    make_user: MakeUser,
    make_agent: MakeAgent,
    status: ActorStatus,
) -> None:
    ctx = integration_context
    owner = await make_user(f"ag-owner-{status.value}@test.local", {"org:admin"})
    agent = await make_agent(f"ag-{status.value}", owner, {"org:admin"}, status=status)

    async with ctx.admin_db.session() as session:
        assert await caller_effective(session, _agent(agent, "org:admin")) == set()


@pytest.mark.parametrize("owner_state", ["disabled", "deleted"])
async def test_agent_of_inactive_owner_holds_nothing(
    integration_context: Context,
    make_user: MakeUser,
    make_agent: MakeAgent,
    owner_state: str,
) -> None:
    ctx = integration_context
    owner = await make_user(f"ag-owner-{owner_state}@test.local", {"org:admin"})
    target = await make_user(f"ag-target-{owner_state}@test.local", set())
    agent = await make_agent(f"ag-owner-{owner_state}", owner, {"org:admin"})
    identity = _agent(agent, "org:admin")

    async with ctx.admin_db.transaction() as session:
        if owner_state == "disabled":
            await UserRepository.disable(session, owner)
        else:
            await UserRepository.mark_deleted(session, owner, email=f"deleted-{owner}@test.local")

    async with ctx.admin_db.session() as session:
        assert await caller_effective(session, identity) == set()
    # Through the service guards too: an empty set may not change another user's email.
    with pytest.raises(UserManagementForbiddenError):
        await UserService(ctx).update(
            target,
            UserUpdatePayload(email=f"ag-target-{owner_state}-new@test.local"),
            identity=identity,
        )

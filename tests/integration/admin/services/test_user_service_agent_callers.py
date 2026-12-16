"""Agent callers of the user-management guards (#2203).

The guards take the caller's authority from ``PermissionResolver.for_caller``:
an agent's ``actor_permission_grants`` capped by its owner's live grants, not
``user_permission_grants`` looked up by the agent's id. The resolver's own
matrix is in ``test_permission_resolver.py``. Real database, no mocking.
"""

from __future__ import annotations

import pytest

from jentic_one.admin.services.errors import (
    OrgAdminGrantForbiddenError,
    PermissionNotGrantableError,
    UserManagementForbiddenError,
)
from jentic_one.admin.services.permission_resolver import PermissionResolver
from jentic_one.admin.services.permission_service import PermissionService
from jentic_one.admin.services.schemas.users import UserCreatePayload, UserUpdatePayload
from jentic_one.admin.services.user_service import UserService
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.context import Context
from jentic_one.shared.models import ActorType

from .conftest import MakeAgent, MakeUser

pytestmark = pytest.mark.integration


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
        caller = await PermissionResolver.for_caller(session, identity)
    # What the agent may do keeps the baseline; what it may hand to others does not.
    assert "capabilities:execute" in caller.held
    assert "capabilities:execute" not in caller.delegable

    for user_id in (owner, target):
        with pytest.raises(PermissionNotGrantableError):
            await PermissionService(ctx).set_assigned(
                user_id, ["users:write", "users:read", "capabilities:execute"], identity=identity
            )

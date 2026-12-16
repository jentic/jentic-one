"""``PermissionResolver``: one caller authority for users and agents (#2203).

The matrix: a user, an ownerless agent, an agent with an ``org:admin`` owner,
an agent with a non-admin owner, an agent whose owner is inactive, a non-active
agent, and a token narrower than the stored grants (one whose permissions
imply others, so expansion must come before intersection).

For every caller in the matrix, ``grantable_by_caller`` on the permission
catalogue matches what ``AgentService.create`` (``POST /agents``) accepts.
Real database, no mocking.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import pytest

from jentic_one.admin.core.permissions import ALL_PERMISSIONS, compute_effective
from jentic_one.admin.repos import UserRepository
from jentic_one.admin.services.errors import UserManagementForbiddenError
from jentic_one.admin.services.permission_resolver import ActorAuthority, PermissionResolver
from jentic_one.admin.services.permission_service import PermissionService
from jentic_one.admin.services.schemas.users import UserUpdatePayload
from jentic_one.admin.services.user_service import UserService
from jentic_one.auth.services.agent_service import AgentService
from jentic_one.auth.services.errors import (
    AgentCreatorNotAllowedError,
    AgentPermissionExceedsOwnerError,
    PermissionNotGrantableError,
)
from jentic_one.auth.services.schemas.agents import AgentCreatePayload
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.auth.permission_catalog import DEFAULT_AGENT_PERMISSIONS
from jentic_one.shared.context import Context
from jentic_one.shared.models import ActorStatus, ActorType

from .conftest import MakeAgent, MakeUser

pytestmark = pytest.mark.integration


def _user(user_id: str) -> Identity:
    return Identity(sub=user_id, email="", actor_type=ActorType.USER)


def _agent(agent_id: str, *permissions: str) -> Identity:
    return Identity(
        sub=agent_id, email="", permissions=list(permissions), actor_type=ActorType.AGENT
    )


async def _resolve(ctx: Context, identity: Identity) -> ActorAuthority:
    async with ctx.admin_db.session() as session:
        return await PermissionResolver.for_caller(session, identity)


async def test_user_holds_their_stored_grants(
    integration_context: Context, make_user: MakeUser
) -> None:
    user = await make_user("rs-user@test.local", {"users:write"})

    # The login JWT's claims do not narrow a user: their stored grants are the authority.
    caller = await _resolve(integration_context, _user(user))

    assert caller.active
    assert caller.held == compute_effective({"users:write"})
    assert caller.delegable == caller.held
    assert caller.owner_id is None
    assert caller.owner_effective is None


async def test_ownerless_agent_is_uncapped(
    integration_context: Context, make_agent: MakeAgent
) -> None:
    agent = await make_agent("rs-ownerless", None, {"org:admin"})

    caller = await _resolve(integration_context, _agent(agent, "org:admin"))

    assert caller.active
    assert "org:admin" in caller.held
    assert caller.delegable == caller.held
    assert caller.owner_id is None
    assert caller.owner_effective is None


async def test_agent_with_org_admin_owner_keeps_its_grants(
    integration_context: Context, make_user: MakeUser, make_agent: MakeAgent
) -> None:
    owner = await make_user("rs-owner-admin@test.local", {"org:admin"})
    agent = await make_agent("rs-admin-owner", owner, {"org:admin"})

    caller = await _resolve(integration_context, _agent(agent, "org:admin"))

    assert caller.held == compute_effective({"org:admin"})
    assert caller.delegable == caller.held
    assert caller.owner_id == owner
    assert caller.owner_effective == frozenset(compute_effective({"org:admin"}))


async def test_agent_with_non_admin_owner_is_capped_and_delegates_only_what_owner_holds(
    integration_context: Context, make_user: MakeUser, make_agent: MakeAgent
) -> None:
    owner = await make_user("rs-owner-plain@test.local", {"users:write"})
    # org:admin was granted while the owner held it; capabilities:execute is
    # in the default agent baseline, which the owner does not hold.
    assert "capabilities:execute" in DEFAULT_AGENT_PERMISSIONS
    agent = await make_agent(
        "rs-plain-owner", owner, {"org:admin", "users:write", "capabilities:execute"}
    )

    caller = await _resolve(integration_context, _agent(agent, "org:admin"))

    assert caller.held == compute_effective({"users:write", "capabilities:execute"})
    assert caller.delegable == compute_effective({"users:write"})
    assert caller.owner_effective == frozenset(compute_effective({"users:write"}))


@pytest.mark.parametrize("owner_state", ["disabled", "deleted"])
async def test_agent_of_inactive_owner_holds_nothing(
    integration_context: Context,
    make_user: MakeUser,
    make_agent: MakeAgent,
    owner_state: str,
) -> None:
    ctx = integration_context
    owner = await make_user(f"rs-owner-{owner_state}@test.local", {"org:admin"})
    target = await make_user(f"rs-target-{owner_state}@test.local", set())
    agent = await make_agent(f"rs-owner-{owner_state}", owner, {"org:admin"})
    identity = _agent(agent, "org:admin")
    async with ctx.admin_db.transaction() as session:
        if owner_state == "disabled":
            await UserRepository.disable(session, owner)
        else:
            await UserRepository.mark_deleted(session, owner, email=f"deleted-{owner}@test.local")

    caller = await _resolve(ctx, identity)

    assert not caller.active
    assert caller.held == frozenset()
    assert caller.delegable == frozenset()
    # Through the service guards too: no authority may change another user's email.
    with pytest.raises(UserManagementForbiddenError):
        await UserService(ctx).update(
            target,
            UserUpdatePayload(email=f"rs-target-{owner_state}-new@test.local"),
            identity=identity,
        )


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
    owner = await make_user(f"rs-owner-{status.value}@test.local", {"org:admin"})
    agent = await make_agent(f"rs-{status.value}", owner, {"org:admin"}, status=status)

    caller = await _resolve(integration_context, _agent(agent, "org:admin"))

    assert not caller.active
    assert caller.held == frozenset()
    assert caller.delegable == frozenset()


async def test_missing_agent_holds_nothing(integration_context: Context) -> None:
    caller = await _resolve(integration_context, _agent("agnt_missing", "org:admin"))

    assert not caller.active
    assert caller.held == frozenset()


async def test_narrower_token_bounds_an_agent_after_expansion(
    integration_context: Context, make_user: MakeUser, make_agent: MakeAgent
) -> None:
    """The token is expanded before intersecting: ``users:write`` brings ``users:read``."""
    owner = await make_user("rs-owner-narrow@test.local", {"org:admin"})
    agent = await make_agent("rs-narrow", owner, {"org:admin"})

    caller = await _resolve(integration_context, _agent(agent, "users:write"))

    assert caller.held == compute_effective({"users:write"})
    assert "users:read" in caller.held
    assert "org:admin" not in caller.held
    assert caller.delegable == caller.held


# -- grantable_by_caller agrees with POST /agents ---------------------------


@dataclass(frozen=True)
class _Caller:
    label: str
    identity: Identity


_CallerFactory = Callable[[MakeUser, MakeAgent], Awaitable[_Caller]]


async def _plain_user(make_user: MakeUser, make_agent: MakeAgent) -> _Caller:
    user = await make_user("ag-plain-user@test.local", {"users:write", "agents:write"})
    return _Caller("user", _user(user))


async def _admin_user(make_user: MakeUser, make_agent: MakeAgent) -> _Caller:
    user = await make_user("ag-admin-user@test.local", {"org:admin"})
    return _Caller("org:admin user", _user(user))


async def _ownerless_agent(make_user: MakeUser, make_agent: MakeAgent) -> _Caller:
    agent = await make_agent("ag-ownerless", None, {"agents:write", "users:write"})
    return _Caller("ownerless agent", _agent(agent, "agents:write", "users:write"))


async def _admin_owned_agent(make_user: MakeUser, make_agent: MakeAgent) -> _Caller:
    owner = await make_user("ag-owner-admin@test.local", {"org:admin"})
    agent = await make_agent("ag-admin-owned", owner, {"org:admin"})
    return _Caller("agent of org:admin owner", _agent(agent, "org:admin"))


async def _plain_owned_agent(make_user: MakeUser, make_agent: MakeAgent) -> _Caller:
    owner = await make_user("ag-owner-plain@test.local", {"users:write", "apis:read"})
    agent = await make_agent(
        "ag-plain-owned", owner, {"agents:write", "users:write", "capabilities:execute"}
    )
    return _Caller(
        "agent of non-admin owner",
        _agent(agent, "agents:write", "users:write", "capabilities:execute"),
    )


async def _inactive_owner_agent(make_user: MakeUser, make_agent: MakeAgent) -> _Caller:
    owner = await make_user("ag-owner-gone@test.local", {"org:admin"})
    agent = await make_agent("ag-owner-gone", owner, {"org:admin"})
    return _Caller("agent of inactive owner", _agent(agent, "org:admin"))


async def _disabled_agent(make_user: MakeUser, make_agent: MakeAgent) -> _Caller:
    owner = await make_user("ag-owner-of-disabled@test.local", {"org:admin"})
    agent = await make_agent("ag-disabled", owner, {"org:admin"}, status=ActorStatus.DISABLED)
    return _Caller("disabled agent", _agent(agent, "org:admin"))


async def _narrow_token_agent(make_user: MakeUser, make_agent: MakeAgent) -> _Caller:
    owner = await make_user("ag-owner-narrow@test.local", {"org:admin"})
    agent = await make_agent("ag-narrow", owner, {"org:admin"})
    return _Caller("agent with narrower token", _agent(agent, "users:write"))


_CALLERS: list[_CallerFactory] = [
    _plain_user,
    _admin_user,
    _ownerless_agent,
    _admin_owned_agent,
    _plain_owned_agent,
    _inactive_owner_agent,
    _disabled_agent,
    _narrow_token_agent,
]


@pytest.mark.parametrize("factory", _CALLERS, ids=lambda f: f.__name__.lstrip("_"))
async def test_grantable_by_caller_matches_what_post_agents_accepts(
    integration_context: Context,
    make_user: MakeUser,
    make_agent: MakeAgent,
    factory: _CallerFactory,
) -> None:
    ctx = integration_context
    caller = await factory(make_user, make_agent)
    if factory is _inactive_owner_agent:
        agent_row = await _resolve(ctx, caller.identity)
        async with ctx.admin_db.transaction() as session:
            assert agent_row.owner_id is not None
            await UserRepository.disable(session, agent_row.owner_id)

    catalogue = await PermissionService(ctx).list_catalogue(caller.identity)
    offered = {e.name: e.grantable_by_caller for e in catalogue}

    mismatches: list[str] = []
    for permission in sorted(ALL_PERMISSIONS):
        try:
            await AgentService(ctx).create(
                AgentCreatePayload(name=f"child-{permission}", permissions=[permission]),
                identity=caller.identity,
            )
            accepted = True
        except (
            PermissionNotGrantableError,
            AgentPermissionExceedsOwnerError,
            AgentCreatorNotAllowedError,
        ):
            accepted = False
        if offered.get(permission, False) != accepted:
            mismatches.append(
                f"{permission}: grantable_by_caller={offered.get(permission)}, accepted={accepted}"
            )

    assert not mismatches, f"{caller.label}:\n" + "\n".join(mismatches)

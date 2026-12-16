"""One place that works out an actor's authority from its live stored grants (#2203).

Any decision about a caller's authority over other users or over grants goes
through :meth:`PermissionResolver.for_caller`. Route admission and row filters
keep reading ``identity.permissions``: they are cheap, and the verifier already
resolves an agent's permissions live.

The guards that make those decisions (``ensure_can_manage``,
``ensure_can_change_email``, ``PermissionService.validate_grants``,
``check_agent_permission_grant``) take an :class:`ActorAuthority`, and only this
module builds one (``tests/arch/test_actor_authority_single_source.py``), so a
guard cannot be handed a caller set worked out some other way.

The rules:

- **User:** ``user_permission_grants``, implication-expanded. ``delegable`` is
  ``held``.
- **Agent:** nothing if the agent is missing or not ``active``, or its owner is
  inactive or deleted (fails closed, as ``token_service._agent_may_act`` does).
  Otherwise ``held`` is its ``actor_permission_grants`` capped by the owner's
  live grants with :func:`cap_agent_permissions` (the rule
  ``resolve_effective_scopes`` applies to tokens), then expanded.
  ``delegable`` is ``held`` held to the owner's effective set, unless the agent
  is ownerless or its owner holds ``org:admin``: ``cap_agent_permissions``
  keeps ``DEFAULT_AGENT_PERMISSIONS`` whatever the owner holds, which is right
  for what the agent may *do* but not for what it may hand to others.
- **Any other actor type:** nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from jentic_one.admin.core.permissions import ORG_ADMIN, compute_effective
from jentic_one.admin.repos import (
    ActorPermissionGrantRepository,
    AgentRepository,
    UserPermissionGrantRepository,
)
from jentic_one.shared.auth.agent_permission_ceiling import cap_agent_permissions
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.models import ActorStatus, ActorType


@dataclass(frozen=True)
class ActorAuthority:
    """What an actor may do, and what it may grant to or manage in others.

    Build one only through :class:`PermissionResolver`.

    - ``active``: ``False`` for a missing or non-active agent, an agent whose
      owner is inactive or deleted, or an actor type that holds nothing. Its
      sets are then empty.
    - ``held``: implication-expanded; what the actor may do.
    - ``delegable``: implication-expanded; what it may grant to, or manage in,
      others. A subset of ``held``.
    - ``owner_id`` / ``owner_effective``: an agent's owner and the owner's
      expanded live grants. ``None`` for users and ownerless agents.
    """

    actor_type: ActorType
    actor_id: str
    active: bool
    held: frozenset[str]
    delegable: frozenset[str]
    owner_id: str | None = None
    owner_effective: frozenset[str] | None = None


class PermissionResolver:
    """Works out an :class:`ActorAuthority` from the live grant tables."""

    @staticmethod
    async def for_actor(session: Any, actor_type: ActorType, actor_id: str) -> ActorAuthority:
        """The actor's authority from its live stored grants."""
        if actor_type == ActorType.USER:
            held = frozenset(await _user_effective(session, actor_id))
            return ActorAuthority(
                actor_type=actor_type, actor_id=actor_id, active=True, held=held, delegable=held
            )
        if actor_type == ActorType.AGENT:
            return await _agent_authority(session, actor_id)
        return _nothing(actor_type, actor_id)

    @staticmethod
    async def for_caller(session: Any, identity: Identity) -> ActorAuthority:
        """:meth:`for_actor` for the caller, narrowed by the presented token for agents.

        An agent token may carry fewer permissions than the agent's stored
        grants (a short-lived, narrowed token), and that narrowing is
        respected. The token's permissions are expanded before the
        intersection: agent token scopes are stored unexpanded, so
        intersecting with them directly would drop implied permissions. A
        user's login JWT is revoked whenever their grants narrow, so their
        stored grants are used as they are.
        """
        authority = await PermissionResolver.for_actor(session, identity.actor_type, identity.sub)
        if identity.actor_type != ActorType.AGENT:
            return authority
        token = compute_effective(set(identity.permissions))
        return ActorAuthority(
            actor_type=authority.actor_type,
            actor_id=authority.actor_id,
            active=authority.active,
            held=authority.held & token,
            delegable=authority.delegable & token,
            owner_id=authority.owner_id,
            owner_effective=authority.owner_effective,
        )


def _nothing(actor_type: ActorType, actor_id: str) -> ActorAuthority:
    return ActorAuthority(
        actor_type=actor_type,
        actor_id=actor_id,
        active=False,
        held=frozenset(),
        delegable=frozenset(),
    )


async def _user_effective(session: Any, user_id: str) -> set[str]:
    grants = await UserPermissionGrantRepository.get_grants_for_user(session, user_id)
    return compute_effective({g.permission for g in grants})


async def _agent_authority(session: Any, agent_id: str) -> ActorAuthority:
    found = await AgentRepository.get_with_owner_active(session, agent_id)
    if found is None:
        return _nothing(ActorType.AGENT, agent_id)
    agent, owner_active = found
    # Token verification already refuses a non-active agent or owner; checking
    # again here closes the window between that check and this transaction.
    if agent.status != ActorStatus.ACTIVE or not owner_active:
        return _nothing(ActorType.AGENT, agent_id)
    owner_effective: set[str] | None = None
    if agent.owner_id is not None:
        owner_effective = await _user_effective(session, agent.owner_id)
    agent_grants = await ActorPermissionGrantRepository.list_for_actor(
        session, agent_id, actor_type=ActorType.AGENT
    )
    capped = cap_agent_permissions([g.permission for g in agent_grants], owner_effective)
    held = frozenset(compute_effective(set(capped)))
    delegable = held
    if owner_effective is not None and ORG_ADMIN not in owner_effective:
        delegable = held & owner_effective
    return ActorAuthority(
        actor_type=ActorType.AGENT,
        actor_id=agent_id,
        active=True,
        held=held,
        delegable=delegable,
        owner_id=agent.owner_id,
        owner_effective=frozenset(owner_effective) if owner_effective is not None else None,
    )

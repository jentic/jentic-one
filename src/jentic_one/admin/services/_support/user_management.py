"""Guards shared by the services that manage *other* users.

Used by ``UserService`` (email change, disable/enable/delete, re-invite) and
``PermissionService.set_assigned`` so both apply one ceiling, one
last-``org:admin`` rule and one deleted-user refusal.
"""

from __future__ import annotations

from typing import Any

from jentic_one.admin.core.permissions import ORG_ADMIN, compute_effective
from jentic_one.admin.core.schema.users import User
from jentic_one.admin.repos import (
    ActorPermissionGrantRepository,
    AgentRepository,
    UserPermissionGrantRepository,
    UserRepository,
)
from jentic_one.admin.services.errors import (
    LastActiveAdminError,
    UserDeletedError,
    UserManagementForbiddenError,
)
from jentic_one.shared.auth.agent_permission_ceiling import cap_agent_permissions
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.auth.permission_catalog import RETIRED_PERMISSIONS
from jentic_one.shared.models import ActorStatus, ActorType


async def caller_effective(session: Any, identity: Identity) -> set[str]:
    """The caller's live effective permissions, whatever kind of actor they are.

    Stored grants are the authority, so a stale token cannot be wider than
    what the caller holds now.

    - **User:** their ``user_permission_grants``, exactly as the guards have
      always read them (a user's login JWT is revoked when their grants
      narrow, so the token adds nothing).
    - **Agent:** their ``actor_permission_grants`` capped by the owner's live
      user grants (``cap_agent_permissions``), the rule the token service
      applies at mint time, then held to the owner's own effective set (see
      :func:`_agent_effective`), then narrowed by the presented token's own
      permissions so a short-lived agent token with fewer permissions is
      respected. An ownerless agent is uncapped; a missing agent, one that
      is not ``active`` (pending, rejected, disabled, archived), or one
      whose owner is inactive or deleted holds nothing (fails closed).
    - Any other actor type holds nothing.
    """
    if identity.actor_type == ActorType.USER:
        grants = await UserPermissionGrantRepository.get_grants_for_user(session, identity.sub)
        return compute_effective({g.permission for g in grants})
    if identity.actor_type == ActorType.AGENT:
        stored = await _agent_effective(session, identity.sub)
        return stored & compute_effective(set(identity.permissions))
    return set()


async def _agent_effective(session: Any, agent_id: str) -> set[str]:
    """An agent's authority over other users.

    ``cap_agent_permissions`` keeps ``DEFAULT_AGENT_PERMISSIONS`` whatever the
    owner holds: right for what the agent may *do*, wrong for what it may hand
    to people. Used as a granting ceiling it would let an agent with
    ``users:write`` give users (its owner included) baseline permissions the
    owner could never grant. So an owned agent is also held to the owner's
    own effective set; an ``org:admin`` owner already holds everything.
    """
    found = await AgentRepository.get_with_owner_active(session, agent_id)
    if found is None:
        return set()
    agent, owner_active = found
    # Token verification already refuses a non-active agent or owner; checking
    # again here closes the window between that check and this transaction.
    if agent.status != ActorStatus.ACTIVE or not owner_active:
        return set()
    owner_effective: set[str] | None = None
    if agent.owner_id is not None:
        owner_grants = await UserPermissionGrantRepository.get_grants_for_user(
            session, agent.owner_id
        )
        owner_effective = compute_effective({g.permission for g in owner_grants})
    agent_grants = await ActorPermissionGrantRepository.list_for_actor(
        session, agent_id, actor_type=ActorType.AGENT
    )
    capped = cap_agent_permissions([g.permission for g in agent_grants], owner_effective)
    effective = compute_effective(set(capped))
    if owner_effective is not None and ORG_ADMIN not in owner_effective:
        effective &= owner_effective
    return effective


def ensure_not_deleted(user: User, action: str) -> None:
    """Refuse ``action`` on a deleted user: delete is terminal (``deleted_at`` is set).

    Call after the caller's scope and ``ensure_can_manage`` checks, so the
    409 only reaches a caller who may already read the row.
    """
    if user.deleted_at is not None:
        raise UserDeletedError(action)


def ensure_can_manage(
    target_user_id: str,
    identity: Identity,
    permission_sets: dict[str, set[str]],
    caller_effective: set[str],
) -> None:
    """Check the caller may change the target's account status or permissions.

    A caller may manage their own account, and an ``org:admin`` caller may
    manage anyone. Otherwise the caller must already hold every permission the
    target holds — the same ceiling ``PermissionService.validate_grants``
    applies to granting — so a ``users:write`` holder cannot lock
    out or strip a more privileged user. ``caller_effective`` comes from
    :func:`caller_effective` and covers user and agent callers alike.

    ``permission_sets`` maps user id -> directly-granted permissions and must
    contain the target.
    """
    if target_user_id == identity.sub:
        return
    if ORG_ADMIN in caller_effective:
        return
    target_assigned = permission_sets.get(target_user_id, set())
    if not compute_effective(target_assigned - RETIRED_PERMISSIONS) <= caller_effective:
        raise UserManagementForbiddenError(target_user_id)


def ensure_can_change_email(
    target_user_id: str, identity: Identity, caller_effective: set[str]
) -> None:
    """Check the caller may change the target's email address.

    Stricter than :func:`ensure_can_manage`: only ``org:admin`` may change
    another user's email, whatever the target holds, because the email is
    what an external IdP sign-in links the account by. Callers may always
    change their own email.
    """
    if target_user_id == identity.sub:
        return
    if ORG_ADMIN not in caller_effective:
        raise UserManagementForbiddenError(
            target_user_id, f"Changing the email of user '{target_user_id}' requires org:admin"
        )


async def ensure_not_last_active_admin(session: Any, target_user_id: str) -> None:
    """Raise if removing the target as an active ``org:admin`` would leave none.

    Call inside the transaction that disables, deletes, or strips
    ``org:admin`` from the target. The active holders are read with row locks
    so concurrent removals of different admins cannot both pass the check.
    """
    holders = await UserRepository.lock_active_holders_of(session, ORG_ADMIN)
    if target_user_id in holders and not holders - {target_user_id}:
        raise LastActiveAdminError(target_user_id)

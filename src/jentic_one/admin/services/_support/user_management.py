"""Guards shared by the services that manage *other* users.

Used by ``UserService`` (email change, disable/enable/delete, re-invite) and
``PermissionService.set_assigned`` so both apply one ceiling, one
last-``org:admin`` rule and one deleted-user refusal.
"""

from __future__ import annotations

from typing import Any

from jentic_one.admin.core.permissions import ORG_ADMIN, compute_effective
from jentic_one.admin.core.schema.users import User
from jentic_one.admin.repos import UserRepository
from jentic_one.admin.services.errors import (
    LastActiveAdminError,
    UserDeletedError,
    UserManagementForbiddenError,
)
from jentic_one.admin.services.permission_resolver import ActorAuthority
from jentic_one.shared.auth.permission_catalog import RETIRED_PERMISSIONS
from jentic_one.shared.models import ActorType


def ensure_not_deleted(user: User, action: str) -> None:
    """Refuse ``action`` on a deleted user: delete is terminal (``deleted_at`` is set).

    Call after the caller's scope and ``ensure_can_manage`` checks, so the
    409 only reaches a caller who may already read the row.
    """
    if user.deleted_at is not None:
        raise UserDeletedError(action)


def _is_self(target_user_id: str, caller: ActorAuthority) -> bool:
    return caller.actor_type == ActorType.USER and caller.actor_id == target_user_id


def ensure_can_manage(
    target_user_id: str, caller: ActorAuthority, target_assigned: set[str]
) -> None:
    """Check the caller may change the target's account status or permissions.

    A user may manage their own account, and a caller holding ``org:admin``
    may manage anyone. Otherwise every permission the target holds must be
    one the caller may hand to others (``caller.delegable``) — the same
    ceiling ``PermissionService.validate_grants`` applies to granting — so a
    ``users:write`` holder cannot lock out or strip a more privileged user.
    ``caller`` comes from ``PermissionResolver.for_caller`` and covers user
    and agent callers alike.

    ``target_assigned`` is the target's directly-granted permissions.
    """
    if _is_self(target_user_id, caller):
        return
    if ORG_ADMIN in caller.held:
        return
    if not compute_effective(target_assigned - RETIRED_PERMISSIONS) <= caller.delegable:
        raise UserManagementForbiddenError(target_user_id)


def ensure_can_change_email(target_user_id: str, caller: ActorAuthority) -> None:
    """Check the caller may change the target's email address.

    Stricter than :func:`ensure_can_manage`: only ``org:admin`` may change
    another user's email, whatever the target holds, because the email is
    what an external IdP sign-in links the account by. Users may always
    change their own email.
    """
    if _is_self(target_user_id, caller):
        return
    if ORG_ADMIN not in caller.held:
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

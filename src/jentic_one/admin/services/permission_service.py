"""Permission management service."""

from __future__ import annotations

from collections.abc import Sequence

from jentic_one.admin.core.permissions import (
    ALL_PERMISSIONS,
    ORG_ADMIN,
    compute_effective,
)
from jentic_one.admin.core.schema.users import User
from jentic_one.admin.repos import UserPermissionGrantRepository, UserRepository
from jentic_one.admin.scoping.filters import build_access_filters
from jentic_one.admin.services._support.user_management import (
    ensure_can_manage,
    ensure_not_deleted,
    ensure_not_last_active_admin,
)
from jentic_one.admin.services.errors import (
    OrgAdminGrantForbiddenError,
    PermissionNotGrantableError,
    UnknownPermissionError,
    UserNotFoundError,
)
from jentic_one.admin.services.permission_resolver import ActorAuthority, PermissionResolver
from jentic_one.admin.services.schemas.permissions import (
    PermissionCatalogueEntry,
    PermissionsView,
)
from jentic_one.shared.audit import AuditAction, AuditTargetType, record_audit
from jentic_one.shared.auth.agent_permission_ceiling import is_agent_permission_grantable
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.auth.permission_catalog import RETIRED_PERMISSIONS
from jentic_one.shared.context import Context


def _reduces_effective(previous: set[str], new: set[str]) -> bool:
    """Whether ``new`` drops any effective permission ``previous`` granted.

    Retired permission strings grant nothing, so dropping one is not a
    reduction.
    """
    lost = compute_effective(previous) - compute_effective(new)
    return bool(lost - RETIRED_PERMISSIONS)


class PermissionService:
    """Manages permission catalogue, assignment, and expansion."""

    def __init__(self, ctx: Context) -> None:
        self._ctx = ctx

    async def list_catalogue(self, identity: Identity) -> list[PermissionCatalogueEntry]:
        """The permission catalogue as seen by the caller, user or agent.

        ``org:admin`` is listed only to a caller who holds it. ``grantable_by_caller``
        is ``is_agent_permission_grantable`` over the caller's ``delegable`` set
        (``PermissionResolver.for_caller``), the predicate and authority
        ``POST /agents`` applies, so the agent permission picker never offers a
        permission that ``POST /agents`` would reject. A caller that holds
        nothing (a non-active agent, say) may grant nothing.
        """
        async with self._ctx.admin_db.session() as session:
            caller = await PermissionResolver.for_caller(session, identity)

        entries: list[PermissionCatalogueEntry] = []
        for perm in ALL_PERMISSIONS.values():
            if perm.name == ORG_ADMIN and ORG_ADMIN not in caller.held:
                continue
            grantable = caller.active and is_agent_permission_grantable(perm.name, caller.delegable)
            entries.append(
                PermissionCatalogueEntry(
                    name=perm.name,
                    description=perm.description,
                    implies=sorted(perm.implies),
                    grantable_by_caller=grantable,
                )
            )
        return entries

    async def get_assigned_for_user(self, user_id: str) -> list[str]:
        async with self._ctx.admin_db.session() as session:
            grants = await UserPermissionGrantRepository.get_grants_for_user(session, user_id)
        return [g.permission for g in grants]

    async def get_effective_for_user(self, user_id: str) -> PermissionsView:
        assigned = await self.get_assigned_for_user(user_id)
        effective = compute_effective(set(assigned))
        return PermissionsView(assigned=assigned, effective=sorted(effective))

    async def project_for_users(self, user_ids: Sequence[str]) -> dict[str, list[str]]:
        """Batch-fetch assigned permissions for multiple users."""
        if not user_ids:
            return {}
        async with self._ctx.admin_db.session() as session:
            grants = await UserPermissionGrantRepository.list_for_users(session, user_ids)
        result: dict[str, list[str]] = {uid: [] for uid in user_ids}
        for grant in grants:
            result.setdefault(grant.user_id, []).append(grant.permission)
        return result

    async def set_assigned(
        self,
        user_id: str,
        permissions: list[str],
        *,
        identity: Identity,
    ) -> list[str]:
        """Validate and set permissions for a user.

        The target is resolved through the caller's ``User`` access filter, so
        a user the caller cannot read answers not found (404). The caller may
        only grant permissions they hold (``validate_grants``), and may only
        change the permissions of a user whose current permissions they
        already hold (``org:admin`` and self exempt).
        Removing ``org:admin`` from the last active holder is refused.

        A login JWT carries the effective permission set it was minted with,
        so when the new set drops any effective permission the user's login
        sessions are revoked in the same transaction: every login JWT issued
        so far is refused on its next request, and the user signs in again to
        get a token with the narrower set. This includes a caller narrowing
        their own permissions. An edit that only adds permissions, or drops an
        assigned one still implied by another, leaves sessions alone; added
        permissions reach a session at its next refresh or sign-in.
        """
        granted_by = identity.sub

        async with self._ctx.admin_db.transaction() as session:
            user = await UserRepository.get_by_id(
                session, user_id, filters=build_access_filters(identity, User)
            )
            if user is None:
                raise UserNotFoundError(user_id)
            permission_sets = await UserPermissionGrantRepository.get_permission_sets(
                session, [user_id]
            )
            caller = await PermissionResolver.for_caller(session, identity)
            ensure_can_manage(user_id, caller, permission_sets.get(user_id, set()))
            # Grants on a deleted row can never be exercised (delete is
            # terminal), so editing them would only write misleading audit.
            ensure_not_deleted(user, "change the permissions of")
            self.validate_grants(caller, permissions)
            if ORG_ADMIN in permission_sets.get(user_id, set()) and ORG_ADMIN not in permissions:
                await ensure_not_last_active_admin(session, user_id)

            new_set = set(permissions)
            # Compare against the grants the write replaced, not the earlier
            # read: a concurrent edit committed in between (one that added a
            # permission a fresh login then picked up) must still count.
            previous_set, grants = await UserPermissionGrantRepository.replace_permissions(
                session,
                user_id,
                permissions=new_set,
                granted_by=granted_by,
                created_by=granted_by,
            )
            previous = sorted(previous_set)
            added = sorted(new_set - previous_set)
            removed = sorted(previous_set - new_set)
            sessions_revoked = _reduces_effective(previous_set, new_set)
            if sessions_revoked:
                await UserRepository.revoke_login_sessions(session, user_id)

            if added:
                await record_audit(
                    session,
                    action=AuditAction.GRANT,
                    target_type=AuditTargetType.PERMISSION,
                    target_id=user_id,
                    actor_type=identity.actor_type,
                    actor_id=granted_by,
                    before={"permissions": previous},
                    after={"permissions": sorted(permissions)},
                    origin=identity.origin.value,
                )
            if removed:
                await record_audit(
                    session,
                    action=AuditAction.REVOKE,
                    target_type=AuditTargetType.PERMISSION,
                    target_id=user_id,
                    actor_type=identity.actor_type,
                    actor_id=granted_by,
                    before={"permissions": previous},
                    after={"permissions": sorted(permissions)},
                    reason=(
                        f"revoked: {', '.join(removed)}"
                        + ("; login sessions ended" if sessions_revoked else "")
                    ),
                    origin=identity.origin.value,
                )
        self._ctx.invalidate_broker_caches(user_id=user_id)
        return [g.permission for g in grants]

    def validate_grants(self, caller: ActorAuthority, permissions: list[str]) -> None:
        """Validate that all permissions exist and the caller may grant them to a user.

        ``caller`` comes from ``PermissionResolver.for_caller`` (user or
        agent). ``org:admin`` is checked against ``caller.held``, every other
        permission against ``caller.delegable``.

        ``RETIRED_PERMISSIONS`` members are accepted and skipped: a stored grant
        set written before a permission retirement (theme-5 Phase 5b) must
        re-submit unchanged without a 422. The retired string is stored
        as-is and grants nothing — Phase 6b sweeps it.
        """
        for perm in permissions:
            if perm in RETIRED_PERMISSIONS:
                continue
            if perm not in ALL_PERMISSIONS:
                raise UnknownPermissionError(perm)
            if perm == ORG_ADMIN and ORG_ADMIN not in caller.held:
                raise OrgAdminGrantForbiddenError()
            if perm not in caller.delegable:
                raise PermissionNotGrantableError(perm)

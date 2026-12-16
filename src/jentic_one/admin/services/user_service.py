"""User management service."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import structlog

from jentic_one.admin.core.permissions import IMPLICATION_MAP, compute_effective
from jentic_one.admin.core.schema.users import User
from jentic_one.admin.repos import (
    AgentRepository,
    AuditRepository,
    ExternalIdentityRepository,
    InviteTokenRepository,
    UserPermissionGrantRepository,
    UserRepository,
    UserSecretRepository,
)
from jentic_one.admin.scoping.filters import build_access_filters
from jentic_one.admin.services._support.actor_jobs import cancel_queued_executions_for_actor
from jentic_one.admin.services._support.oauth_sweep import sweep_user_oauth_credentials
from jentic_one.admin.services._support.user_management import (
    ensure_can_change_email,
    ensure_can_manage,
    ensure_not_deleted,
    ensure_not_last_active_admin,
)
from jentic_one.admin.services.errors import (
    ConflictError,
    EmailAlreadyExistsError,
    UserNotFoundError,
)
from jentic_one.admin.services.invite_service import InviteService
from jentic_one.admin.services.metrics import audit_events_counter
from jentic_one.admin.services.permission_resolver import PermissionResolver
from jentic_one.admin.services.permission_service import PermissionService
from jentic_one.admin.services.schemas.invites import InviteIssued
from jentic_one.admin.services.schemas.users import (
    EffectivePermissionView,
    UserCreatedView,
    UserCreatePayload,
    UserUpdatePayload,
    UserView,
)
from jentic_one.admin.services.user_hooks import run_user_deleted_hooks
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.context import Context
from jentic_one.shared.jobs.hold import withdraw_pending_for_agent
from jentic_one.shared.models import InviteState
from jentic_one.shared.models.audit import AuditAction, AuditTargetType
from jentic_one.shared.pagination import Page, decode_cursor, encode_cursor

logger = structlog.get_logger(__name__)


def _tombstone_email(user_id: str) -> str:
    """The anonymized email a deleted user's retained row carries."""
    return f"deleted-{user_id}@local"


def _derive_invite_state(stored: str, user_id: str, active_invite_user_ids: set[str]) -> str:
    """Overlay the read-time EXPIRED invite state (never persisted).

    A ``pending`` user with no unredeemed, unexpired invite token has a lapsed
    invite — surface it as ``expired`` so admins know to regenerate. Only
    ``pending`` is overlaid; every other stored state (``redeemed`` and
    ``accepted`` — the latter is persisted for external-auth users) passes
    through unchanged. The DB keeps ``pending`` and the token's ``expires_at``
    is the source of truth for the overlay.
    """
    if stored == InviteState.PENDING and user_id not in active_invite_user_ids:
        return InviteState.EXPIRED
    return stored


def _build_effective_views(assigned: list[str]) -> list[EffectivePermissionView]:
    """Build effective permission views from assigned permissions."""
    effective_set = compute_effective(set(assigned))
    views: list[EffectivePermissionView] = []
    assigned_set = set(assigned)
    for perm_name in sorted(effective_set):
        if perm_name in assigned_set:
            views.append(EffectivePermissionView(name=perm_name, implied_by=None))
        else:
            implied_by = None
            for source in assigned_set:
                transitive = _expand_one(source)
                if perm_name in transitive:
                    implied_by = source
                    break
            views.append(EffectivePermissionView(name=perm_name, implied_by=implied_by))
    return views


def _expand_one(permission_name: str) -> set[str]:
    """Get the full transitive closure of a single permission."""
    result: set[str] = set()
    frontier = [permission_name]
    while frontier:
        current = frontier.pop()
        implied = IMPLICATION_MAP.get(current, set())
        for p in implied:
            if p not in result:
                result.add(p)
                frontier.append(p)
    return result


class UserService:
    """Manages user lifecycle: create, read, update, disable, delete."""

    def __init__(self, ctx: Context) -> None:
        self._ctx = ctx

    async def list_all(
        self,
        cursor: str | None = None,
        limit: int = 50,
        invite_state: InviteState | None = None,
        *,
        identity: Identity,
    ) -> Page[UserView]:
        """List users, scoped to the caller (``build_access_filters`` on ``User``).

        ``org:admin`` sees every user; anyone else sees only themselves.
        ``invite_state`` filters on the derived state, so ``expired`` matches
        pending users whose invite has lapsed and ``pending`` excludes them.
        """
        cursor_key = decode_cursor(cursor, id_kind="str") if cursor is not None else None

        access_filters = build_access_filters(identity, User)
        async with self._ctx.admin_db.session() as session:
            users = await UserRepository.list_all(
                session,
                limit=limit + 1,
                cursor=cursor_key,
                invite_state=invite_state,
                filters=access_filters,
            )
            has_more = len(users) > limit
            if has_more:
                users = users[:limit]

            # Derive the EXPIRED invite state at read time (never persisted): a
            # still-pending user with no unredeemed, unexpired token has a lapsed
            # invite. A PENDING/EXPIRED filter already decided this in SQL, so
            # reuse that verdict rather than re-checking against a later clock
            # (a token lapsing in between would contradict the filter).
            pending_ids = [u.id for u in users if u.invite_state == InviteState.PENDING]
            active_invite_ids: set[str] = set()
            if invite_state == InviteState.PENDING:
                active_invite_ids = set(pending_ids)
            elif invite_state is None and pending_ids:
                active_invite_ids = await InviteTokenRepository.user_ids_with_active_invite(
                    session, pending_ids
                )

        user_ids = [u.id for u in users]
        perm_service = PermissionService(self._ctx)
        perms_map = await perm_service.project_for_users(user_ids)

        views = [
            UserView(
                id=u.id,
                email=u.email,
                first_name=u.first_name,
                last_name=u.last_name,
                name=f"{u.first_name} {u.last_name}",
                active=u.active,
                auth_provider=u.auth_provider,
                invite_state=_derive_invite_state(u.invite_state, u.id, active_invite_ids),
                must_change_password=u.must_change_password,
                external_subject_id=u.external_subject_id,
                assigned=perms_map.get(u.id, []),
                effective=_build_effective_views(perms_map.get(u.id, [])),
                created_at=u.created_at,
                updated_at=u.updated_at,
            )
            for u in users
        ]

        next_cursor = None
        if has_more and users:
            next_cursor = encode_cursor(users[-1].created_at, users[-1].id)

        return Page(data=views, has_more=has_more, next_cursor=next_cursor)

    async def create(self, payload: UserCreatePayload, *, identity: Identity) -> UserCreatedView:
        granted_by = identity.sub
        perm_service = PermissionService(self._ctx)

        async with self._ctx.admin_db.transaction() as session:
            if payload.permissions:
                perm_service.validate_grants(
                    await PermissionResolver.for_caller(session, identity), payload.permissions
                )
            existing = await UserRepository.get_by_email(session, payload.email)
            if existing is not None:
                raise EmailAlreadyExistsError(payload.email)

            user = await UserRepository.create(
                session,
                email=payload.email,
                first_name=payload.first_name,
                last_name=payload.last_name,
                created_by=granted_by,
            )

            await UserSecretRepository.create(session, user_id=user.id, created_by=granted_by)

            if payload.permissions:
                await UserPermissionGrantRepository.set_permissions(
                    session,
                    user.id,
                    permissions=set(payload.permissions),
                    granted_by=granted_by,
                    created_by=granted_by,
                )

            invite_service = InviteService(self._ctx)
            invite = await invite_service.issue_for_user(session, user.id, actor_id=granted_by)

            await AuditRepository.record(
                session,
                action=AuditAction.CREATE,
                target_type=AuditTargetType.USER,
                target_id=user.id,
                actor_type=identity.actor_type,
                actor_id=granted_by,
                after={
                    "email": payload.email,
                    "first_name": payload.first_name,
                    "last_name": payload.last_name,
                },
            )
            audit_events_counter.add(
                1, {"action": AuditAction.CREATE, "target_type": AuditTargetType.USER}
            )

        user_view = await self.get_by_id(user.id)
        return UserCreatedView(
            user=user_view, invite_token=invite.token, invite_expires_at=invite.expires_at
        )

    async def get(self, user_id: str, *, identity: Identity) -> UserView:
        """Read one user, scoped to the caller; out-of-scope reads as not found (404)."""
        return await self._load_view(user_id, filters=build_access_filters(identity, User))

    async def get_by_id(self, user_id: str) -> UserView:
        """Unscoped read for trusted callers: self-lookups and post-write re-reads."""
        return await self._load_view(user_id, filters=None)

    async def _load_view(self, user_id: str, *, filters: list[Any] | None) -> UserView:
        """``filters`` comes from ``build_access_filters``; ``None`` means unscoped."""
        async with self._ctx.admin_db.session() as session:
            user = await UserRepository.get_by_id(session, user_id, filters=filters)
            if user is None:
                raise UserNotFoundError(user_id)
            # Derive EXPIRED at read time (see list_all): a pending user with no
            # active invite token has a lapsed invite.
            active_invite_ids: set[str] = set()
            if user.invite_state == InviteState.PENDING:
                active_invite_ids = await InviteTokenRepository.user_ids_with_active_invite(
                    session, [user.id]
                )

        perm_service = PermissionService(self._ctx)
        assigned = await perm_service.get_assigned_for_user(user_id)
        return UserView(
            id=user.id,
            email=user.email,
            first_name=user.first_name,
            last_name=user.last_name,
            name=f"{user.first_name} {user.last_name}",
            active=user.active,
            auth_provider=user.auth_provider,
            invite_state=_derive_invite_state(user.invite_state, user.id, active_invite_ids),
            must_change_password=user.must_change_password,
            external_subject_id=user.external_subject_id,
            assigned=assigned,
            effective=_build_effective_views(assigned),
            created_at=user.created_at,
            updated_at=user.updated_at,
        )

    async def get_self(self, user_id: str) -> UserView:
        return await self.get_by_id(user_id)

    async def update(
        self, user_id: str, payload: UserUpdatePayload, *, identity: Identity
    ) -> UserView:
        """Update a user's profile, scoped like :meth:`get`.

        The target is resolved through the caller's ``User`` access filter, so
        a user the caller cannot read answers not found (404) whatever the
        payload. Every change then passes ``ensure_can_manage`` against the
        caller's authority (``PermissionResolver.for_caller``, user or agent),
        and an email change additionally passes ``ensure_can_change_email``.
        All checks run before any write or audit entry, and the response is
        the scoped re-read.
        """
        access_filters = build_access_filters(identity, User)
        async with self._ctx.admin_db.transaction() as session:
            user = await UserRepository.get_by_id(session, user_id, filters=access_filters)
            if user is None:
                raise UserNotFoundError(user_id)

            permission_sets = await UserPermissionGrantRepository.get_permission_sets(
                session, [user_id]
            )
            caller = await PermissionResolver.for_caller(session, identity)
            ensure_can_manage(user_id, caller, permission_sets.get(user_id, set()))
            # A deleted row keeps its tombstone email: rewriting it would make
            # the retained row look like a live account again.
            ensure_not_deleted(user, "update")

            before = {
                "email": user.email,
                "first_name": user.first_name,
                "last_name": user.last_name,
            }

            email_changed = (
                payload.email is not None and payload.email.lower() != user.email.lower()
            )
            if email_changed:
                ensure_can_change_email(user_id, caller)

            if payload.email is not None:
                existing = await UserRepository.get_by_email(session, payload.email)
                if existing is not None and existing.id != user_id:
                    raise EmailAlreadyExistsError(payload.email)

            await UserRepository.update(
                session,
                user_id,
                email=payload.email,
                first_name=payload.first_name,
                last_name=payload.last_name,
            )

            # External IdP links were established against the previous email;
            # drop them so the account is only reachable via the new address.
            links_removed = 0
            if email_changed:
                links_removed = await ExternalIdentityRepository.delete_for_user(session, user_id)

            after = {
                "email": payload.email if payload.email is not None else user.email,
                "first_name": (
                    payload.first_name if payload.first_name is not None else user.first_name
                ),
                "last_name": (
                    payload.last_name if payload.last_name is not None else user.last_name
                ),
            }

            await AuditRepository.record(
                session,
                action=AuditAction.UPDATE,
                target_type=AuditTargetType.USER,
                target_id=user_id,
                actor_type=identity.actor_type,
                actor_id=identity.sub,
                before=before,
                after=after,
                reason=(
                    f"removed {links_removed} external identity link(s)" if links_removed else None
                ),
            )
            audit_events_counter.add(
                1, {"action": AuditAction.UPDATE, "target_type": AuditTargetType.USER}
            )

        return await self.get(user_id, identity=identity)

    @staticmethod
    async def _load_manageable(session: Any, user_id: str, identity: Identity) -> User:
        """Load a user the caller may manage, or raise.

        The target is resolved through the caller's ``User`` access filter, so
        a user the caller cannot read answers not found (404); a visible user
        then passes ``ensure_can_manage`` against the caller's authority
        (``PermissionResolver.for_caller``, user or agent).
        """
        user = await UserRepository.get_by_id(
            session, user_id, filters=build_access_filters(identity, User, for_write=True)
        )
        if user is None:
            raise UserNotFoundError(user_id)
        permission_sets = await UserPermissionGrantRepository.get_permission_sets(
            session, [user_id]
        )
        caller = await PermissionResolver.for_caller(session, identity)
        ensure_can_manage(user_id, caller, permission_sets.get(user_id, set()))
        return user

    async def delete(self, user_id: str, *, identity: Identity) -> None:
        """Delete a user: tombstone the row and end everything it still holds.

        Idempotent: a user already deleted keeps its original ``deleted_at``
        and no second ``DELETE`` audit entry is written — including when two
        deletes race, since ``mark_deleted`` only marks an unmarked row. The
        user-deleted hooks still run on every successful delete, a repeat one
        included: that is how an operator re-runs a hook that failed.
        """
        owned_agent_ids = await self._delete_in_transaction(user_id, identity=identity)
        deactivated_credential_ids = await self._sweep_control_for_user(user_id, deactivate=True)
        self._invalidate_broker_caches(user_id, owned_agent_ids, deactivated_credential_ids)
        await run_user_deleted_hooks(self._ctx, user_id, identity=identity)

    async def _delete_in_transaction(self, user_id: str, *, identity: Identity) -> list[str]:
        """Tombstone the user; return the ids of the agents it owns."""
        async with self._ctx.admin_db.transaction() as session:
            user = await self._load_manageable(session, user_id, identity)
            owned_agent_ids = await AgentRepository.list_ids_by_owner(session, user_id)
            if user.deleted_at is not None:
                return owned_agent_ids
            await ensure_not_last_active_admin(session, user_id)
            if not await UserRepository.mark_deleted(
                session, user_id, email=_tombstone_email(user_id)
            ):
                return owned_agent_ids
            await UserRepository.revoke_login_sessions(session, user_id)
            await sweep_user_oauth_credentials(session, user_id)
            await ExternalIdentityRepository.delete_for_user(session, user_id)
            # An outstanding invite would otherwise still set a password on
            # the tombstoned row; redeem refuses a deleted user as well.
            for token in await InviteTokenRepository.get_active_for_user(session, user_id):
                await InviteTokenRepository.redeem(session, token.id)
            await cancel_queued_executions_for_actor(
                session,
                actor_id=user_id,
                target_type=AuditTargetType.USER,
                cause="was deleted",
                identity=identity,
            )
            for agent_id in owned_agent_ids:
                await withdraw_pending_for_agent(
                    session,
                    agent_id,
                    actor_id=identity.sub,
                    actor_type=identity.actor_type.value,
                    origin=identity.origin.value,
                    reason="agent owner was deleted",
                )
                await cancel_queued_executions_for_actor(
                    session,
                    actor_id=agent_id,
                    target_type=AuditTargetType.AGENT,
                    cause="owner was deleted",
                    identity=identity,
                )
            await AuditRepository.record(
                session,
                action=AuditAction.DELETE,
                target_type=AuditTargetType.USER,
                target_id=user_id,
                actor_type=identity.actor_type,
                actor_id=identity.sub,
            )
            audit_events_counter.add(
                1, {"action": AuditAction.DELETE, "target_type": AuditTargetType.USER}
            )
        return owned_agent_ids

    async def disable(self, user_id: str, *, identity: Identity) -> bool:
        async with self._ctx.admin_db.transaction() as session:
            user = await self._load_manageable(session, user_id, identity)
            # Disabling a deleted row would audit a state change that cannot
            # happen: delete already deactivated it for good.
            ensure_not_deleted(user, "disable")
            await ensure_not_last_active_admin(session, user_id)
            await UserRepository.disable(session, user_id)
            owned_agent_ids = await AgentRepository.list_ids_by_owner(session, user_id)
            # Ends every login JWT issued so far for good: re-enabling the
            # user restores the account, not the sessions it had (#1139).
            await UserRepository.revoke_login_sessions(session, user_id)
            await sweep_user_oauth_credentials(session, user_id)
            # Cancel outstanding invite tokens so a pre-disable invite is no
            # longer active and stays invalidated if the user is re-enabled.
            for token in await InviteTokenRepository.get_active_for_user(session, user_id):
                await InviteTokenRepository.redeem(session, token.id)
            # A queued execution job runs with its creator's authority, so
            # one left queued would run for a user who can no longer act
            # (#1674). Re-enabling does not requeue it.
            await cancel_queued_executions_for_actor(
                session,
                actor_id=user_id,
                target_type=AuditTargetType.USER,
                cause="was disabled",
                identity=identity,
            )
            for agent_id in owned_agent_ids:
                await withdraw_pending_for_agent(
                    session,
                    agent_id,
                    actor_id=identity.sub,
                    actor_type=identity.actor_type.value,
                    origin=identity.origin.value,
                    reason="agent owner was disabled",
                )
                await cancel_queued_executions_for_actor(
                    session,
                    actor_id=agent_id,
                    target_type=AuditTargetType.AGENT,
                    cause="owner was disabled",
                    identity=identity,
                )
            await AuditRepository.record(
                session,
                action=AuditAction.DISABLE,
                target_type=AuditTargetType.USER,
                target_id=user_id,
                actor_type=identity.actor_type,
                actor_id=identity.sub,
            )
            audit_events_counter.add(
                1, {"action": AuditAction.DISABLE, "target_type": AuditTargetType.USER}
            )
        # The user's control credentials stay active so re-enabling restores
        # them: while the user is disabled the broker's credential resolver
        # refuses every credential they created.
        await self._sweep_control_for_user(user_id, deactivate=False)
        self._invalidate_broker_caches(user_id, owned_agent_ids)
        return True

    async def enable(self, user_id: str, *, identity: Identity) -> bool:
        async with self._ctx.admin_db.transaction() as session:
            user = await self._load_manageable(session, user_id, identity)
            # Delete is terminal: the tombstoned row is kept for history and
            # audit references, never brought back to an active account.
            ensure_not_deleted(user, "enable")
            await UserRepository.enable(session, user_id)
            owned_agent_ids = await AgentRepository.list_ids_by_owner(session, user_id)
            await AuditRepository.record(
                session,
                action=AuditAction.ENABLE,
                target_type=AuditTargetType.USER,
                target_id=user_id,
                actor_type=identity.actor_type,
                actor_id=identity.sub,
            )
            audit_events_counter.add(
                1, {"action": AuditAction.ENABLE, "target_type": AuditTargetType.USER}
            )
        self._invalidate_broker_caches(user_id, owned_agent_ids)
        return True

    async def _sweep_control_for_user(self, user_id: str, *, deactivate: bool) -> list[str]:
        """Cancel ``user_id``'s open connect sessions; return deactivated credential ids.

        With ``deactivate`` the user's control credentials are also switched
        off and their OAuth tokens dropped, which nothing undoes, so only
        delete asks for it.

        Best-effort: it runs after the admin change has committed, so a
        control-DB failure is logged instead of raised and the caller's
        cache invalidation and user-deleted hooks still run. Credentials the
        sweep missed are still refused, because the broker's credential
        resolver checks that each credential's creator is active.
        """
        if self._ctx.is_db_allowed("control") is not True:
            return []
        try:
            async with self._ctx.control_db.transaction() as session:
                if deactivate:
                    return await UserRepository.deactivate_control_resources(
                        session, user_id=user_id
                    )
                await UserRepository.cancel_open_connect_sessions(session, user_id=user_id)
                return []
        except Exception:
            logger.error(
                "user_control_sweep_failed",
                user_id=user_id,
                deactivate=deactivate,
                exc_info=True,
            )
            return []

    def _invalidate_broker_caches(
        self,
        user_id: str,
        owned_agent_ids: list[str],
        credential_ids: Sequence[str] = (),
    ) -> None:
        """Evict the broker's cached verdicts for ``user_id`` and the agents it owns.

        Runs after the account change commits. An owned agent's effective
        status follows its owner's account, so the agents' cached token and
        status verdicts go stale with the user's. The per-agent eviction also
        drops each agent's binding and rule cache entries, which do not depend
        on the owner's status; they reload on the next request. In-process
        only: another broker process keeps its entries until
        ``resolve_cache_ttl_seconds`` expires them.
        """
        self._ctx.invalidate_broker_caches(user_id=user_id)
        for agent_id in owned_agent_ids:
            self._ctx.invalidate_broker_caches(agent_id=agent_id)
        for credential_id in credential_ids:
            self._ctx.invalidate_broker_caches(credential_id=credential_id)

    async def reissue_invite(self, user_id: str, *, identity: Identity) -> InviteIssued:
        async with self._ctx.admin_db.session() as session:
            user = await self._load_manageable(session, user_id, identity)
        ensure_not_deleted(user, "reissue an invite for")
        if user.invite_state in (InviteState.REDEEMED, InviteState.ACCEPTED):
            raise ConflictError("Cannot reissue an invite for a user who has already signed in")

        invite_service = InviteService(self._ctx)
        issued = await invite_service.reissue(user_id, identity=identity)
        return issued

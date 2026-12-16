"""Agent lifecycle management service."""

from __future__ import annotations

import hashlib
import hmac
from contextlib import AbstractAsyncContextManager, nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from jentic_one.admin.core.schema.agent_credential_bindings import AgentCredentialBinding
from jentic_one.admin.core.schema.agents import Agent
from jentic_one.admin.repos import (
    AccessTokenRepository,
    ActorPermissionGrantRepository,
    AgentCredentialBindingRepository,
    AgentCredentialRepository,
    AgentRepository,
    ApiLastUseRow,
    AuthorizationCodeRepository,
    ExecutionRecordRepository,
    JobRepository,
    OAuthClientGrantRepository,
    RefreshTokenRepository,
    TokenLineageRepository,
    UserPermissionGrantRepository,
)
from jentic_one.admin.scoping.filters import build_access_filters
from jentic_one.admin.services._support.actor_jobs import cancel_queued_executions_for_actor
from jentic_one.admin.services.permission_resolver import ActorAuthority, PermissionResolver
from jentic_one.auth.repos import (
    AgentControlPurgeRepository,
    BindingRuleRepository,
    CredentialRef,
    CredentialRefRepository,
)
from jentic_one.auth.services.agent_permission_ceiling import check_agent_permission_grant
from jentic_one.auth.services.binding_update import plan_binding_update
from jentic_one.auth.services.errors import (
    ActorNotFoundError,
    AgentAlreadyOwnedError,
    AgentCreatorNotAllowedError,
    ClaimActorNotAllowedError,
    ClaimTokenInvalidError,
    CredentialBindingConflictError,
    CredentialBindingNotFoundError,
    CredentialBindingSelfRenewalError,
    CredentialBindingSuspendedForRenewalError,
    CredentialNotBindableError,
    CredentialNotVisibleError,
    InvalidOwnerError,
    InvalidTransitionError,
    OwnerTransferForbiddenError,
    SelfBindOverExpiredBindingError,
    SelfBindOverSuspendedBindingError,
)
from jentic_one.auth.services.oauth_grant_service import (
    AGENT_ARCHIVE_REVOCATION_REASON,
    AGENT_DELETE_REVOCATION_REASON,
    revoke_active_grants_for_agent,
)
from jentic_one.auth.services.registration_service import validate_jwks
from jentic_one.auth.services.schemas.agents import (
    AgentCreatePayload,
    AgentView,
    ApiLastUseView,
    CredentialBindingView,
    EndingSoonBindingView,
)
from jentic_one.shared.audit import AuditAction, AuditTargetType, record_audit
from jentic_one.shared.auth.agent_permission_ceiling import (
    ADMIN_ONLY_AGENT_PERMISSIONS,
    cap_agent_permissions,
)
from jentic_one.shared.auth.binding_write import guard_binding_write
from jentic_one.shared.auth.grant_limits import cap_self_bind, new_grant_policy
from jentic_one.shared.auth.grant_policy import (
    GRANT_POLICY_FIELDS,
    UNSET,
    AfterExpiry,
    GrantEndReason,
    GrantPolicy,
    Unset,
    expiry_warning_due,
    idle_warning_due,
)
from jentic_one.shared.auth.grant_renewal import GrantRenewalPolicy
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.auth.permission_catalog import (
    AGENTS_READ,
    ALL_PERMISSIONS,
    DEFAULT_AGENT_PERMISSIONS,
    ORG_ADMIN,
    OWNER_CREDENTIALS_READ,
    compute_effective,
)
from jentic_one.shared.context import Context
from jentic_one.shared.db import DatabaseIntegrityError
from jentic_one.shared.events import (
    emit_event_best_effort,
    summary_label,
)
from jentic_one.shared.jobs.hold import withdraw_pending_for_agent
from jentic_one.shared.models import ActorStatus, ActorType, ActorVerb
from jentic_one.shared.models.events import EventSeverity, EventType
from jentic_one.shared.pagination import Page, decode_cursor, encode_cursor
from jentic_one.shared.schemas import ServedApiRef

logger = structlog.get_logger(__name__)

_VALID_TRANSITIONS: dict[ActorVerb, dict[ActorStatus, ActorStatus]] = {
    ActorVerb.APPROVE: {ActorStatus.PENDING: ActorStatus.ACTIVE},
    ActorVerb.DENY: {ActorStatus.PENDING: ActorStatus.REJECTED},
    ActorVerb.DISABLE: {ActorStatus.ACTIVE: ActorStatus.DISABLED},
    ActorVerb.ENABLE: {ActorStatus.DISABLED: ActorStatus.ACTIVE},
}

# Verbs whose decision races ``:claim`` for the row: approving an unowned agent
# makes the approver its owner, so the owner check and the write must see the
# same ``owner_id``. ``_check_transition`` locks the row for these.
_ROW_LOCKED_VERBS: frozenset[ActorVerb] = frozenset({ActorVerb.APPROVE, ActorVerb.DENY})

#: The ``reason`` on the audit entries an agent purge writes.
_PURGE_AUDIT_REASON = "agent purged"


def _audit_value(value: Any) -> Any:
    """A field value as the audit log stores it (datetimes as RFC 3339 strings)."""
    return value.isoformat() if isinstance(value, datetime) else value


def _audit_policy(binding: Any) -> dict[str, Any]:
    """A binding's policy as the audit log records a renewal's before and after."""
    return {field: _audit_value(getattr(binding, field)) for field in GRANT_POLICY_FIELDS}


class AgentService:
    """Manages agent lifecycle: create, list, get, approve, deny, disable, enable, archive.

    Also the hard delete (``purge``).
    """

    def __init__(self, ctx: Context) -> None:
        self._ctx = ctx

    async def create(
        self,
        payload: AgentCreatePayload,
        *,
        identity: Identity,
        status: ActorStatus = ActorStatus.ACTIVE,
    ) -> AgentView:
        """Create an agent; default posture is immediately ACTIVE.

        A user caller owns the new agent. An agent caller's new agent is owned
        by the calling agent's owner (ownerless if the caller is ownerless),
        with ``parent_agent_id`` set to the calling agent; see
        :meth:`_parentage`. Explicit ``permissions`` must pass the caller's
        ceiling (``PermissionResolver.for_caller``) and, for an agent caller,
        the new owner's.

        ``status=ActorStatus.PENDING`` is the consent-page hybrid arm (P4
        security review): a consenting user WITHOUT ``agents:write`` may still
        mint their first agent mid-flow, but it lands in the same
        awaiting-approval posture as the anonymous ``POST /register`` door —
        status ``pending``, NO permission grants (``approve()`` grants
        ``DEFAULT_AGENT_PERMISSIONS`` on the PENDING→ACTIVE transition, exactly as
        it does for self-registrations), plus the ``agent.self_registered``
        requires-action event so the registration lands in the admins' approval
        queue. The event is append-only history — a decision is surfaced by its
        own ``agent.registration_*`` event, which the console reads to mark the
        row resolved. Any status other than ACTIVE/PENDING is a programming error.
        """
        if status not in (ActorStatus.ACTIVE, ActorStatus.PENDING):
            raise ValueError(f"agents are created active or pending, not {status}")
        async with self._ctx.admin_db.transaction() as session:
            caller = await PermissionResolver.for_caller(session, identity)
            owner_id, parent_agent_id = self._parentage(caller)
            permissions_to_grant: list[str] = []
            if status is ActorStatus.ACTIVE:
                if payload.permissions:
                    permissions_to_grant = list(dict.fromkeys(payload.permissions))
                    check_agent_permission_grant(
                        permissions_to_grant,
                        caller=caller,
                        owner_effective=caller.owner_effective,
                    )
                else:
                    permissions_to_grant = list(DEFAULT_AGENT_PERMISSIONS)
            agent = await AgentRepository.create(
                session,
                name=payload.name,
                owner_id=owner_id,
                registered_by=identity.sub,
                description=payload.description,
                parent_agent_id=parent_agent_id,
                created_by=identity.sub,
                status=status,
            )
            for permission in permissions_to_grant:
                await ActorPermissionGrantRepository.grant(
                    session,
                    actor_id=agent.id,
                    actor_type=ActorType.AGENT,
                    permission=permission,
                    granted_by=identity.sub,
                    created_by=identity.sub,
                )
            await record_audit(
                session,
                action=AuditAction.REGISTER,
                target_type=AuditTargetType.AGENT,
                target_id=agent.id,
                actor_type=identity.actor_type,
                actor_id=identity.sub,
                after={
                    "name": payload.name,
                    "owner_id": owner_id,
                    "parent_agent_id": parent_agent_id,
                    "status": status.value,
                    "permissions": permissions_to_grant,
                },
                origin=identity.origin.value,
            )
            await emit_event_best_effort(
                session,
                type=EventType.AGENT_CREATED,
                severity=EventSeverity.INFO,
                summary=f"Agent {summary_label(agent.name, agent.id)} created",
                data={"agent_id": agent.id},
                created_by=identity.sub,
                actor_id=identity.sub,
                actor_type=identity.actor_type.value,
            )
            if status is ActorStatus.PENDING:
                # Same actionable event as the /register door — without it the
                # self-registration never surfaces to admins, so nobody decides
                # it and the awaiting page polls forever.
                await emit_event_best_effort(
                    session,
                    type=EventType.AGENT_SELF_REGISTERED,
                    severity=EventSeverity.INFO,
                    summary=f"Agent '{payload.name}' created on the consent page and "
                    "awaits approval",
                    requires_action=True,
                    data={"agent_id": agent.id, "agent_name": payload.name},
                    created_by=identity.sub,
                    actor_id=agent.id,
                    actor_type=ActorType.AGENT.value,
                )
        return AgentView.model_validate(agent)

    async def list_agents(
        self,
        *,
        owner_id: str | None = None,
        limit: int = 50,
        status: str | None = None,
        cursor: str | None = None,
        identity: Identity,
    ) -> Page[AgentView]:
        cursor_key = decode_cursor(cursor, id_kind="str") if cursor is not None else None

        access_filters = build_access_filters(identity, Agent)

        async with self._ctx.admin_db.session() as session:
            if owner_id is not None:
                agents = await AgentRepository.list_by_owner(
                    session, owner_id, limit=limit + 1, cursor=cursor_key, filters=access_filters
                )
            else:
                agents = await AgentRepository.list_all(
                    session,
                    limit=limit + 1,
                    status=status,
                    cursor=cursor_key,
                    filters=access_filters,
                )
            has_more = len(agents) > limit
            if has_more:
                agents = agents[:limit]
            with_key = await AgentCredentialRepository.agent_ids_with_api_key(
                session, [a.id for a in agents]
            )

        views = [
            AgentView.model_validate(a).model_copy(update={"has_api_key": a.id in with_key})
            for a in agents
        ]

        next_cursor = None
        if has_more and agents:
            next_cursor = encode_cursor(agents[-1].created_at, agents[-1].id)

        return Page(data=views, has_more=has_more, next_cursor=next_cursor)

    async def get_agent(
        self, agent_id: str, *, identity: Identity, for_write: bool = False
    ) -> AgentView:
        access_filters = build_access_filters(identity, Agent, for_write=for_write)
        async with self._ctx.admin_db.session() as session:
            agent = await AgentRepository.get_by_id(session, agent_id, filters=access_filters)
            if agent is None:
                raise ActorNotFoundError(agent_id)
            return await self._view(session, agent)

    async def get_readable_agent(self, agent_id: str, *, identity: Identity) -> AgentView:
        """Read one agent for ``GET /agents/{id}`` and its credential bindings.

        On top of :meth:`get_agent` visibility, the caller must be the agent
        itself, its owner, ``org:admin``, or hold ``agents:read`` (the gate on
        listing agents). Any other caller gets the same ``ActorNotFoundError``
        as an id that does not exist, so the response does not reveal that the
        agent exists.

        The check runs on the implication-expanded permission set, like the
        route gate: an API key carries its direct grants only, so a caller
        holding ``agents:write`` (which implies ``agents:read``) gets the same
        answer whichever channel it authenticates through.
        """
        view = await self.get_agent(agent_id, identity=identity)
        permissions = compute_effective(set(identity.permissions))
        if ORG_ADMIN in permissions or AGENTS_READ in permissions:
            return view
        if identity.sub in (view.id, view.owner_id):
            return view
        raise ActorNotFoundError(agent_id)

    async def approve(self, agent_id: str, *, identity: Identity) -> AgentView:
        """Activate a pending agent.

        Allowed for the agent's owner or an ``org:admin``; an unowned agent
        (an unclaimed self-registration) only for an ``org:admin``, who becomes
        its owner. Anyone else gets ``ActorNotFoundError``.
        """
        async with self._ctx.admin_db.transaction() as session:
            agent = await self._check_transition(
                session, agent_id, ActorVerb.APPROVE, identity=identity
            )
            caller = await PermissionResolver.for_caller(session, identity)
            # An unowned agent (an unclaimed self-registration) is adopted by the
            # approver: a user, or an agent's owner (ownerless for an ownerless
            # agent). An agent id can never be an owner.
            adopting_owner_id = self._parentage(caller)[0] if agent.owner_id is None else None
            effective_owner_id = agent.owner_id if agent.owner_id is not None else adopting_owner_id
            owner_effective = await self._owner_effective(session, effective_owner_id)
            existing_grants = await ActorPermissionGrantRepository.list_for_actor(
                session, agent_id, actor_type=ActorType.AGENT
            )
            dropped_self_admin = [
                g.permission
                for g in existing_grants
                if g.granted_by is None and g.permission in ADMIN_ONLY_AGENT_PERMISSIONS
            ]
            if dropped_self_admin:
                before_permissions = [g.permission for g in existing_grants]
                for permission in dropped_self_admin:
                    await ActorPermissionGrantRepository.revoke(
                        session, actor_id=agent_id, permission=permission
                    )
                existing_grants = [
                    g
                    for g in existing_grants
                    if not (g.granted_by is None and g.permission in ADMIN_ONLY_AGENT_PERMISSIONS)
                ]
                await record_audit(
                    session,
                    action=AuditAction.REVOKE,
                    target_type=AuditTargetType.AGENT,
                    target_id=agent_id,
                    actor_type=identity.actor_type,
                    actor_id=identity.sub,
                    before={"permissions": before_permissions},
                    after={"permissions": [g.permission for g in existing_grants]},
                    reason="self_requested_admin_permission_dropped",
                    origin=identity.origin.value,
                )
            self_requested_catalogue = [
                g.permission
                for g in existing_grants
                if g.granted_by is None and g.permission in ALL_PERMISSIONS
            ]
            kept_self_requested = set(
                cap_agent_permissions(self_requested_catalogue, owner_effective)
            )
            dropped_self_over_owner = [
                p for p in self_requested_catalogue if p not in kept_self_requested
            ]
            if dropped_self_over_owner:
                before_permissions = [g.permission for g in existing_grants]
                for permission in dropped_self_over_owner:
                    await ActorPermissionGrantRepository.revoke(
                        session, actor_id=agent_id, permission=permission
                    )
                dropped_set = set(dropped_self_over_owner)
                existing_grants = [
                    g
                    for g in existing_grants
                    if not (g.granted_by is None and g.permission in dropped_set)
                ]
                await record_audit(
                    session,
                    action=AuditAction.REVOKE,
                    target_type=AuditTargetType.AGENT,
                    target_id=agent_id,
                    actor_type=identity.actor_type,
                    actor_id=identity.sub,
                    before={"permissions": before_permissions},
                    after={"permissions": [g.permission for g in existing_grants]},
                    reason="self_requested_permission_above_owner_dropped",
                    origin=identity.origin.value,
                )
            # Permissions a self-registration requested become live on approval, so
            # the approver's and owner's ceilings apply to them. Requested strings
            # outside the catalogue grant nothing and are left as-is (not a 422: the
            # registrant, not the approver, chose them).
            check_agent_permission_grant(
                [g.permission for g in existing_grants if g.permission in ALL_PERMISSIONS],
                caller=caller,
                owner_effective=owner_effective,
            )
            agent = await AgentRepository.set_approval(
                session, agent_id, approved_by=identity.sub, owner_if_unowned=adopting_owner_id
            )
            if not existing_grants:
                for permission in DEFAULT_AGENT_PERMISSIONS:
                    await ActorPermissionGrantRepository.grant(
                        session,
                        actor_id=agent_id,
                        actor_type=ActorType.AGENT,
                        permission=permission,
                        granted_by=identity.sub,
                        created_by=identity.sub,
                    )
                await record_audit(
                    session,
                    action=AuditAction.GRANT,
                    target_type=AuditTargetType.AGENT,
                    target_id=agent_id,
                    actor_type=identity.actor_type,
                    actor_id=identity.sub,
                    # Historical rows written before the permission rename still
                    # say ``scopes``; new records use the ``permissions`` key.
                    after={"permissions": list(DEFAULT_AGENT_PERMISSIONS)},
                    reason="default_permissions",
                    origin=identity.origin.value,
                )
            await record_audit(
                session,
                action=AuditAction.APPROVE,
                target_type=AuditTargetType.AGENT,
                target_id=agent_id,
                actor_type=identity.actor_type,
                actor_id=identity.sub,
                after={
                    "owner_id": agent.owner_id,
                    "permissions": [g.permission for g in existing_grants]
                    or list(DEFAULT_AGENT_PERMISSIONS),
                },
                origin=identity.origin.value,
            )
            await emit_event_best_effort(
                session,
                type=EventType.AGENT_REGISTRATION_APPROVED,
                severity=EventSeverity.INFO,
                summary=f"Agent '{agent.name}' registration approved",
                # `agent_id` lets the UI deep-link the rail row to the agent's
                # page (the top-level actor here is the deciding USER).
                data={"agent_id": agent_id, "agent_name": agent.name},
                created_by=identity.sub,
                actor_id=identity.sub,
                actor_type=identity.actor_type.value,
            )
            return await self._view(session, agent)

    async def claim(self, agent_id: str, *, token: str, identity: Identity) -> AgentView:
        """Assign ownership of a self-registered agent to the claiming caller.

        The registering human presents the single-use claim token that was minted
        at ``/register`` (see ``auth/core/claim.py``). Any *authenticated human
        user* may claim — the token is the proof, not a role — so a plain member
        can take ownership of the agent they registered. Once owned, the agent
        shows under the caller via the normal scoping filter, and the owner (or
        an ``org:admin``) approves or denies it. Approval keeps the claimant as
        owner because ``owner_id`` is already set.

        Only ``USER`` actors may claim: ``Agent.owner_id`` is a FK to ``users.id``,
        so a non-user actor (an agent) is rejected up front
        with ``ClaimActorNotAllowedError`` rather than being allowed to write a
        non-user id into the users-FK column.

        Ordering note: existence (404) and ownership (409) are checked *before*
        the token, so an authenticated caller who already knows an agent id can
        learn whether it is unclaimed without holding a token. This is a
        deliberate trade-off — it keeps the single-use replay semantics clean, and
        agent ids are unguessable KSUIDs — not the stronger "never reveal which
        agents are claimable" property (which holds only for the no-token-issued
        case, treated as a plain mismatch below).

        Raises ``ClaimActorNotAllowedError`` (non-user actor),
        ``ActorNotFoundError`` (unknown/archived agent),
        ``AgentAlreadyOwnedError`` (already claimed/owned), or
        ``ClaimTokenInvalidError`` (no token issued, mismatch, or expired).
        """
        if identity.actor_type != ActorType.USER:
            raise ClaimActorNotAllowedError(identity.actor_type.value)
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        try:
            async with self._ctx.admin_db.transaction() as session:
                agent = await AgentRepository.get_by_id_for_update(session, agent_id)
                if agent is None or agent.status == ActorStatus.ARCHIVED:
                    raise ActorNotFoundError(agent_id)
                if agent.owner_id is not None:
                    raise AgentAlreadyOwnedError(agent_id)
                # Constant-time compare, and treat "no token was ever issued" the
                # same as a mismatch so we never leak which agents are claimable.
                if not agent.claim_token_hash or not hmac.compare_digest(
                    agent.claim_token_hash, token_hash
                ):
                    raise ClaimTokenInvalidError()
                if agent.claim_expires_at is not None and agent.claim_expires_at < datetime.now(
                    UTC
                ):
                    raise ClaimTokenInvalidError("claim_token_expired")
                agent = await AgentRepository.set_owner_from_claim(
                    session, agent, owner_id=identity.sub
                )
                await record_audit(
                    session,
                    action=AuditAction.CLAIM,
                    target_type=AuditTargetType.AGENT,
                    target_id=agent_id,
                    actor_type=identity.actor_type,
                    actor_id=identity.sub,
                    before={"owner_id": None},
                    after={"owner_id": identity.sub},
                    reason="agent_ownership_claim",
                    origin=identity.origin.value,
                )
                view = await self._view(session, agent)
        except DatabaseIntegrityError:
            # owner_id is a FK to users.id. The actor-type guard above should make
            # this unreachable, but if the caller's sub is ever a non-user id that
            # slips the guard, surface a clean 403 rather than a raw 500.
            raise ClaimActorNotAllowedError(identity.actor_type.value) from None
        return view

    async def deny(self, agent_id: str, *, reason: str, identity: Identity) -> AgentView:
        """Reject a pending agent; same authorization as :meth:`approve`."""
        async with self._ctx.admin_db.transaction() as session:
            await self._check_transition(session, agent_id, ActorVerb.DENY, identity=identity)
            agent = await AgentRepository.set_denial(
                session, agent_id, reason=reason, denied_by=identity.sub
            )
            await record_audit(
                session,
                action=AuditAction.DENY,
                target_type=AuditTargetType.AGENT,
                target_id=agent_id,
                actor_type=identity.actor_type,
                actor_id=identity.sub,
                reason=reason,
                origin=identity.origin.value,
            )
            await emit_event_best_effort(
                session,
                type=EventType.AGENT_REGISTRATION_DENIED,
                severity=EventSeverity.INFO,
                summary=f"Agent '{agent.name}' registration denied",
                data={"agent_id": agent_id, "agent_name": agent.name},
                created_by=identity.sub,
                actor_id=identity.sub,
                actor_type=identity.actor_type.value,
            )
            return await self._view(session, agent)

    async def disable(self, agent_id: str, *, identity: Identity) -> None:
        # #1233 (disable arm, DECIDED): disable does NOT sweep oauth_client_grants.
        # Disable is a reversible kill-switch — the enforcement layer already
        # fail-closes everything while disabled (resolvers gate on status,
        # refresh re-checks per rotation), so the grants stay DORMANT and
        # re-enable restores the standing consent without a new consent round
        # (the GitHub app-suspension model). The honesty half of #1233 is
        # fixed at the listing layer instead: counts exclude and listings
        # annotate grants whose agent is non-active.
        async with self._ctx.admin_db.transaction() as session:
            await self._check_transition(session, agent_id, ActorVerb.DISABLE, identity=identity)
            await AgentRepository.update_status(session, agent_id, ActorStatus.DISABLED)
            # Queued execution jobs, unlike grants, are not dormant state: they
            # would run under the agent's authority the moment a worker claims
            # them. Cancel them with the status change (#1674).
            await cancel_queued_executions_for_actor(
                session,
                actor_id=agent_id,
                target_type=AuditTargetType.AGENT,
                cause="was disabled",
                identity=identity,
            )
            await record_audit(
                session,
                action=AuditAction.DISABLE,
                target_type=AuditTargetType.AGENT,
                target_id=agent_id,
                actor_type=identity.actor_type,
                actor_id=identity.sub,
                origin=identity.origin.value,
            )
        self._ctx.invalidate_broker_caches(agent_id=agent_id)

    async def enable(self, agent_id: str, *, identity: Identity) -> None:
        async with self._ctx.admin_db.transaction() as session:
            await self._check_transition(session, agent_id, ActorVerb.ENABLE, identity=identity)
            await AgentRepository.update_status(session, agent_id, ActorStatus.ACTIVE)
            await record_audit(
                session,
                action=AuditAction.ENABLE,
                target_type=AuditTargetType.AGENT,
                target_id=agent_id,
                actor_type=identity.actor_type,
                actor_id=identity.sub,
                origin=identity.origin.value,
            )
        self._ctx.invalidate_broker_caches(agent_id=agent_id)

    async def archive(self, agent_id: str, *, identity: Identity) -> None:
        async with self._ctx.admin_db.transaction() as session:
            agent = await self._load_owned_agent(session, agent_id, identity=identity)
            if agent.status == ActorStatus.ARCHIVED:
                raise InvalidTransitionError(agent_id, ActorStatus.ARCHIVED, "archive")
            # #1233 (archive arm): archive is terminal — the status enum has
            # no exit — so any consent grant left `active` would misreport
            # every "active grants" listing/count on a dead agent forever.
            # The sweep revokes them in the archive's own transaction.
            # `disable` deliberately does NOT sweep (#1233, decided): it is
            # reversible, grants stay dormant and re-enable restores the
            # standing consent — see disable().
            await self._archive_and_sweep(
                session,
                agent,
                identity=identity,
                audit_reason="oauth grant revoked: agent archived",
                event_reason=AGENT_ARCHIVE_REVOCATION_REASON,
                summary_cause="was archived",
                log_event="oauth_grants_revoked_on_agent_archive",
            )
            await record_audit(
                session,
                action=AuditAction.ARCHIVE,
                target_type=AuditTargetType.AGENT,
                target_id=agent_id,
                actor_type=identity.actor_type,
                actor_id=identity.sub,
                origin=identity.origin.value,
            )
        self._ctx.invalidate_broker_caches(agent_id=agent_id)

    async def purge(self, agent_id: str, *, identity: Identity) -> None:
        """Hard-delete an agent and the authority and session rows keyed to it.

        Allowed from any status, for the same callers as ``archive`` (the
        owner or an ``org:admin``). Runs in three steps; each step is
        idempotent, and every failure propagates:

        1. An agent that is not yet archived is archived first, in its own
           committed transaction: the status flip, permission grants,
           credential bindings, OAuth consent grants and queued execution
           jobs are swept, and an ``ARCHIVE`` audit entry is written. Its authority is gone before
           any cleanup runs, so a failure in a later step leaves it archived
           (inert), and a retry carries the purge through.
        2. One control-DB transaction tears down the agent's connect sessions
           (with the ``pending`` credential each one holds) and deletes its
           permission rules.
        3. One admin transaction cancels the agent's queued and running jobs,
           deletes its OAuth grants, authorization codes and tokens, then the
           agent row, and records a ``DELETE`` audit entry. That entry lists
           the credentials the agent created, which the purge keeps.

        History is kept: audit entries, events, execution records, finished
        jobs and registry notes stay, keyed to the agent id. With the agent
        row gone, the owner-of-agent visibility rule no longer matches them,
        so they are visible to ``org:admin`` only.
        """
        if not self._ctx.is_db_allowed("control"):
            # Checked up front so a process that cannot finish the purge
            # never starts it (step 1 would archive the agent).
            raise RuntimeError("Agent purge needs the control database")
        async with self._ctx.admin_db.transaction() as session:
            agent = await self._load_owned_agent(
                session, agent_id, identity=identity, for_update=True
            )
            agent_name = agent.name
            owner_id = agent.owner_id
            prior_status = agent.status
            if agent.status != ActorStatus.ARCHIVED:
                await self._archive_and_sweep(
                    session,
                    agent,
                    identity=identity,
                    audit_reason="oauth grant revoked: agent deleted",
                    event_reason=AGENT_DELETE_REVOCATION_REASON,
                    summary_cause="was deleted",
                    log_event="oauth_grants_revoked_on_agent_delete",
                )
                await record_audit(
                    session,
                    action=AuditAction.ARCHIVE,
                    target_type=AuditTargetType.AGENT,
                    target_id=agent_id,
                    actor_type=identity.actor_type,
                    actor_id=identity.sub,
                    origin=identity.origin.value,
                    reason=_PURGE_AUDIT_REASON,
                )

        async with self._ctx.control_db.transaction() as session:
            control = await AgentControlPurgeRepository.delete_for_agent(session, agent_id)

        async with self._ctx.admin_db.transaction() as session:
            await self._load_owned_agent(session, agent_id, identity=identity, for_update=True)
            await ActorPermissionGrantRepository.revoke_all(session, agent_id)
            await AgentCredentialBindingRepository.delete_for_agent(session, agent_id)
            jobs = await JobRepository.cancel_active_for_actor(session, agent_id)
            grant_ids = await OAuthClientGrantRepository.delete_for_agent(session, agent_id)
            codes = await AuthorizationCodeRepository.delete_by_grant_ids(session, grant_ids)
            tokens = await TokenLineageRepository.delete_for_actor(
                session, agent_id, grant_ids=grant_ids
            )
            await AgentRepository.delete(session, agent_id)
            await record_audit(
                session,
                action=AuditAction.DELETE,
                target_type=AuditTargetType.AGENT,
                target_id=agent_id,
                actor_type=identity.actor_type,
                actor_id=identity.sub,
                before={
                    "name": agent_name,
                    "owner_id": owner_id,
                    "status": str(prior_status),
                    "retained_credential_ids": control.retained_credential_ids,
                },
                origin=identity.origin.value,
                reason=_PURGE_AUDIT_REASON,
            )
        logger.info(
            "agent_purged",
            agent_id=agent_id,
            actor_id=identity.sub,
            prior_status=str(prior_status),
            oauth_grants=len(grant_ids),
            authorization_codes=codes,
            access_tokens=tokens.access,
            refresh_tokens=tokens.refresh,
            cancelled_jobs=jobs,
            pending_credentials=control.pending_credentials,
            connect_sessions=control.connect_sessions,
            connect_session_outcomes=control.connect_session_outcomes,
            permission_rules=control.permission_rules,
            retained_credentials=len(control.retained_credential_ids),
        )
        self._ctx.invalidate_broker_caches(agent_id=agent_id)

    async def _archive_and_sweep(
        self,
        session: AsyncSession,
        agent: Agent,
        *,
        identity: Identity,
        audit_reason: str,
        event_reason: str,
        summary_cause: str,
        log_event: str,
    ) -> None:
        """Flip the agent to ``archived`` and sweep its standing authority.

        Shared by ``archive`` and the first step of ``purge``; each caller
        passes its own revocation cause so a purge never reads as an archive.
        Flush-only and not best-effort: a failed sweep rolls the caller's
        transaction back. Pending held calls the agent filed are withdrawn
        and their held jobs cancelled, since an archived agent's call never runs.

        The permission-grant wipe gets its own ``REVOKE`` audit entry on the
        agent, snapshotting the grants held at archive time; it is skipped
        when the agent holds none. The agent's queued execution jobs are
        cancelled too (an ``UPDATE`` audit entry when there are any); running
        jobs are left to the worker's execution-time actor check.
        """
        await AgentRepository.archive(session, agent.id)
        held = [
            g.permission
            for g in await ActorPermissionGrantRepository.list_for_actor(
                session, agent.id, actor_type=ActorType.AGENT
            )
        ]
        await ActorPermissionGrantRepository.revoke_all(session, agent.id)
        if held:
            await record_audit(
                session,
                action=AuditAction.REVOKE,
                target_type=AuditTargetType.AGENT,
                target_id=agent.id,
                actor_type=identity.actor_type,
                actor_id=identity.sub,
                before={"permissions": held},
                after={"permissions": []},
                reason=f"permissions revoked: agent {summary_cause}",
                origin=identity.origin.value,
            )
            logger.info(
                "agent_permissions_revoked",
                agent_id=agent.id,
                actor_id=identity.sub,
                permissions=len(held),
                cause=summary_cause,
            )
        await AgentCredentialBindingRepository.delete_for_agent(session, agent.id)
        withdrawn = await withdraw_pending_for_agent(
            session,
            agent.id,
            actor_id=identity.sub,
            actor_type=identity.actor_type.value,
            origin=identity.origin.value,
            reason=f"held call withdrawn: agent {summary_cause}",
        )
        if withdrawn:
            logger.info(
                "held_executions_withdrawn",
                agent_id=agent.id,
                actor_id=identity.sub,
                count=withdrawn,
                cause=summary_cause,
            )
        await revoke_active_grants_for_agent(
            session,
            agent.id,
            identity=identity,
            audit_reason=audit_reason,
            event_reason=event_reason,
            summary_cause=summary_cause,
            log_event=log_event,
            agent_name=agent.name,
        )
        await cancel_queued_executions_for_actor(
            session,
            actor_id=agent.id,
            target_type=AuditTargetType.AGENT,
            cause=summary_cause,
            identity=identity,
        )

    def _can_bind_credential(self, identity: Identity, created_by: str | None) -> bool:
        """Bind authorization for the direct bind path.

        A binding hands the agent the credential's secret at the broker, so
        this is an ownership check, not a read-visibility check: ``org:admin``
        may bind any credential; everyone else only one they created, or — a
        delegated agent holding ``owner:credentials:read`` — one its owner
        created. This is the owner axis of ``credential_owner_scope`` (the
        access-request ``credential:bind`` effect), so both bind paths agree.

        ``credentials:read`` / ``credentials:write`` deliberately do **not**
        widen this: they gate the credential routes, whose rows are still
        owner-scoped, so honouring them here would let any holder bind another
        user's credential to their own agent and have it injected.
        """
        if ORG_ADMIN in identity.permissions:
            return True
        if created_by is None:
            return False
        if created_by == identity.sub:
            return True
        return (
            OWNER_CREDENTIALS_READ in identity.permissions
            and identity.parent_actor_id is not None
            and created_by == identity.parent_actor_id
        )

    @staticmethod
    def _is_own_binding(agent_id: str, identity: Identity) -> bool:
        """True when the caller is the bound agent itself, whatever it holds.

        Suspension and expiry are the owner's cut-offs, so the agent may not
        undo either on its own binding: neither by resuming nor by purging and
        binding again with a fresh policy. That holds for an agent with
        ``org:admin`` too, as renewing does (:meth:`_require_renewable`); it
        may still change other agents' bindings.
        """
        return agent_id == identity.sub

    async def list_credentials(
        self, agent_id: str, *, identity: Identity
    ) -> list[CredentialBindingView]:
        """List direct credential bindings for an agent, name-enriched.

        Readable like :meth:`get_readable_agent`; anyone else gets not found.
        """
        await self.get_readable_agent(agent_id, identity=identity)
        async with self._ctx.admin_db.session() as session:
            bindings = await AgentCredentialBindingRepository.list_for_agent(session, agent_id)
            last_uses = await ExecutionRecordRepository.last_used_by_api(
                session, actor_id=agent_id, credential_ids=[b.credential_id for b in bindings]
            )
        views = [CredentialBindingView.model_validate(b) for b in bindings]
        for view in views:
            _apply_last_use(view, last_uses)
        # Enrich from the control DB with the credential's human-readable name,
        # lifecycle state and the API it serves (issue #686). The bindings above
        # are already scoped to this agent. Failure to reach the control DB is
        # non-fatal.
        credential_ids = [v.credential_id for v in views]
        if credential_ids and self._ctx.is_db_allowed("control"):
            async with self._ctx.control_db.session() as session:
                refs = await CredentialRefRepository.get_refs_for_ids(session, credential_ids)
            for view in views:
                ref = refs.get(view.credential_id)
                if ref is None:
                    continue
                view.name = ref.name
                view.state = ref.state
                view.serves = [
                    ServedApiRef(
                        api_vendor=ref.api_vendor,
                        api_name=ref.api_name,
                        api_version=ref.api_version,
                    )
                ]
        return views

    async def list_bindings_ending_soon(
        self, *, identity: Identity, now: datetime | None = None
    ) -> list[EndingSoonBindingView]:
        """Bindings of the caller's visible agents that will soon end.

        The live state behind the owner's warning (and the console's "Ending
        soon" row): the warning is on, and either the idle deadline (for an
        idle limit long enough to warn about) or the end date (for a binding
        granted at least that long) falls within the warning window. Each
        carries the nearer of the two (``ends_at``, ``ending``), soonest
        first. Visibility is the agents list's: ``org:admin`` sees every
        agent's, anyone else their own agents'.
        """
        now = now or datetime.now(UTC)
        warn = self._ctx.config.grant_expiry
        window = timedelta(seconds=warn.idle_warning_window)
        min_idle = warn.idle_warning_min_length
        async with self._ctx.admin_db.session() as session:
            rows = await AgentCredentialBindingRepository.list_idle_warned(
                session,
                min_idle_period=min_idle,
                agent_filters=build_access_filters(identity, Agent),
            )
        views: list[tuple[datetime, EndingSoonBindingView]] = []
        for binding, agent_name in rows:
            current = CredentialBindingView.model_validate(binding)
            due = [
                (deadline, reason)
                for deadline, reason in (
                    (
                        idle_warning_due(
                            current.policy, now=now, window=window, min_idle_period=min_idle
                        ),
                        GrantEndReason.IDLE,
                    ),
                    (
                        expiry_warning_due(
                            current.policy, now=now, window=window, min_length=min_idle
                        ),
                        GrantEndReason.END_DATE,
                    ),
                )
                if deadline is not None
            ]
            if not due:
                continue
            deadline, reason = min(due, key=lambda pair: pair[0])
            view = EndingSoonBindingView.model_validate(
                {
                    **current.model_dump(),
                    "agent_name": agent_name,
                    "ends_at": deadline,
                    "ending": reason.value,
                }
            )
            views.append((deadline, view))
        ending = [view for _, view in sorted(views, key=lambda pair: pair[0])]
        credential_ids = sorted({v.credential_id for v in ending})
        if credential_ids and self._ctx.is_db_allowed("control"):
            async with self._ctx.control_db.session() as session:
                refs = await CredentialRefRepository.get_refs_for_ids(session, credential_ids)
            for view in ending:
                ref = refs.get(view.credential_id)
                if ref is not None:
                    view.name = ref.name
                    view.state = ref.state
        return ending

    async def _load_binding_agent(self, agent_id: str, *, identity: Identity) -> AgentView:
        """Load the agent whose credential bindings the caller is changing.

        Changing a binding is a write on the agent, so it takes the
        owner-or-``org:admin`` check of :meth:`_load_owned_agent`, not read
        visibility: ``owner:agents:read`` shows an agent its owner's other
        agents but does not let it change their bindings. An agent may act on
        its own bindings (the per-verb limits live in the callers). A missing
        or foreign agent raises ``ActorNotFoundError``.
        """
        if agent_id == identity.sub:
            return await self.get_agent(agent_id, identity=identity, for_write=True)
        async with self._ctx.admin_db.session() as session:
            agent = await self._load_owned_agent(session, agent_id, identity=identity)
            return await self._view(session, agent)

    def _self_bind_guard(
        self,
        session: AsyncSession,
        *,
        agent_id: str,
        credential_id: str,
        identity: Identity,
    ) -> AbstractAsyncContextManager[list[GrantPolicy]]:
        """An agent's own bind checks its sibling bindings; a user's checks none.

        Yields the policies an agent's self-bind is held within (empty for a
        user's bind), see :func:`guard_binding_write`.
        """
        if identity.actor_type != ActorType.AGENT:
            return nullcontext([])
        return guard_binding_write(
            session,
            self._ctx.control_db,
            agent_id=agent_id,
            credential_id=credential_id,
            suspended_error=SelfBindOverSuspendedBindingError,
            expired_error=SelfBindOverExpiredBindingError,
        )

    async def bind_credential(
        self,
        agent_id: str,
        *,
        credential_id: str,
        identity: Identity,
        expires_at: datetime | Unset | None = UNSET,
        expires_in: int | Unset = UNSET,
        renewal_period: int | Unset | None = UNSET,
        max_idle_period: int | Unset | None = UNSET,
        idle_warning: bool = False,
        max_quota: int | Unset | None = UNSET,
        after_expiry: AfterExpiry = AfterExpiry.HOLD,
    ) -> CredentialBindingView:
        """Create a direct agent↔credential binding.

        Verifies the caller can see the target credential before writing the
        binding (control-DB lookup), and refuses a credential an extension
        manages (``CredentialNotBindableError``). ``expires_in`` (a lifetime) is the
        preferred way to set the end date: ``expires_at = now + expires_in`` and
        ``renewal_period = expires_in``, from one server-side clock reading.
        ``expires_at`` (already validated as a future time by the web layer)
        ends the binding then, and ``renewal_period`` defaults to the time from
        now to it; ``None`` never expires. An explicit ``renewal_period`` is
        kept. A request that sets none of the limits (all ``UNSET``) gets the
        org's default policy; whatever it sets must be within the org's
        maximums (``GrantPolicyLimitError`` otherwise).

        An agent binding itself is also held within its live, limited
        bindings for an overlapping API (:func:`cap_self_bind`): a limit it
        leaves out takes the tighter of the existing one and the default, and
        a looser one it sets is refused with ``GrantPolicyLimitError``. So a
        second credential for the same API cannot outlast the access its
        owner gave it. Beside a binding with a use count it is refused
        outright (a second count would add to it). A user's bind is not held
        this way.
        """
        now = datetime.now(UTC)
        policy = new_grant_policy(
            self._ctx.config.grant_expiry,
            now=now,
            expires_at=expires_at,
            expires_in=expires_in,
            renewal_period=renewal_period,
            max_idle_period=max_idle_period,
            max_quota=max_quota,
        )
        agent = await self._load_binding_agent(agent_id, identity=identity)
        ref = None
        if self._ctx.is_db_allowed("control"):
            async with self._ctx.control_db.session() as session:
                ref = await CredentialRefRepository.get_by_id(session, credential_id)
        if ref is None or not self._can_bind_credential(identity, ref.created_by):
            raise CredentialNotVisibleError(credential_id)
        if ref.managed_by_kind is not None:
            raise CredentialNotBindableError(credential_id)
        async with (
            self._ctx.admin_db.transaction() as session,
            self._self_bind_guard(
                session, agent_id=agent_id, credential_id=credential_id, identity=identity
            ) as existing,
        ):
            # Empty for a user's bind (no guard) and for an agent with no live,
            # limited binding for an overlapping API: nothing to hold it to.
            policy = cap_self_bind(
                policy,
                existing,
                now=now,
                end_requested=not (isinstance(expires_at, Unset) and isinstance(expires_in, Unset)),
                idle_requested=not isinstance(max_idle_period, Unset),
            )
            try:
                binding = await AgentCredentialBindingRepository.bind(
                    session,
                    agent_id=agent_id,
                    credential_id=credential_id,
                    created_by=identity.sub,
                    expires_at=policy.expires_at,
                    renewal_period=policy.renewal_period,
                    max_idle_period=policy.max_idle_period,
                    idle_warning=idle_warning,
                    max_quota=policy.max_quota,
                    after_expiry=after_expiry.value,
                )
            except IntegrityError:
                raise CredentialBindingConflictError(agent_id, credential_id) from None
            await record_audit(
                session,
                action=AuditAction.GRANT,
                target_type=AuditTargetType.CREDENTIAL_BINDING,
                target_id=binding.id,
                actor_type=identity.actor_type,
                actor_id=identity.sub,
                target_parent_id=agent_id,
                # What was granted, so the access originally given can be told
                # apart from any later renewal's before and after.
                after=_audit_policy(binding),
                reason="bind_credential",
                origin=identity.origin.value,
            )
            await emit_event_best_effort(
                session,
                type=EventType.CREDENTIAL_BOUND_TO_AGENT,
                severity=EventSeverity.INFO,
                summary=(
                    f"Credential {summary_label(ref.name, credential_id)} bound to agent "
                    f"{summary_label(agent.name, agent_id)}"
                ),
                data={"agent_id": agent_id, "credential_id": credential_id},
                # The binding's subject is the agent, so its owner sees the
                # event; ``actor_id`` records who changed the binding.
                created_by=agent_id,
                actor_id=identity.sub,
                actor_type=identity.actor_type.value,
            )
        self._ctx.invalidate_broker_caches(agent_id=agent_id, credential_id=credential_id)
        view = CredentialBindingView.model_validate(binding)
        view.name = ref.name
        view.serves = [
            ServedApiRef(
                api_vendor=ref.api_vendor, api_name=ref.api_name, api_version=ref.api_version
            )
        ]
        return view

    async def unbind_credential(
        self, agent_id: str, *, credential_id: str, purge: bool, identity: Identity
    ) -> None:
        """Unbind a credential from an agent.

        Default is a reversible suspend (the binding row and its authored
        permission rules survive; the broker derivation will exclude it).
        ``purge=True`` deletes the row outright — the explicit destructive
        path — together with the pair's inline permission rules, so a later
        re-bind starts from default deny instead of resurrecting rules that
        were dormant under an attached rule set. A purge commits suspension of
        the binding row first, then deletes its inline rules in the control DB,
        and finally deletes the binding row in the admin DB, invalidating
        broker caches in a ``finally`` block so any partial failure leaves the
        binding suspended and uncached (fail-closed) for both inline rules and
        attached shared rule sets, while a retry completes the purge.
        """
        agent = await self._load_binding_agent(agent_id, identity=identity)
        if purge and self._is_own_binding(agent_id, identity):
            # A purge followed by a re-bind would drop a suspension the owner
            # set, or renew an ended binding with a policy the agent chose, so
            # an agent may suspend its own binding but never purge it.
            raise CredentialBindingNotFoundError(agent_id, credential_id)
        try:
            if purge and self._ctx.is_db_allowed("control"):
                async with self._ctx.admin_db.transaction() as session:
                    suspended = await AgentCredentialBindingRepository.set_suspended(
                        session, agent_id=agent_id, credential_id=credential_id, suspended=True
                    )
                if not suspended:
                    raise CredentialBindingNotFoundError(agent_id, credential_id)
                async with self._ctx.control_db.transaction() as session:
                    await BindingRuleRepository.delete_for_binding(
                        session, agent_id=agent_id, credential_id=credential_id
                    )
            credential_name = await self._credential_name(credential_id)
            async with self._ctx.admin_db.transaction() as session:
                if purge:
                    removed = await AgentCredentialBindingRepository.purge(
                        session, agent_id=agent_id, credential_id=credential_id
                    )
                else:
                    removed = await AgentCredentialBindingRepository.set_suspended(
                        session, agent_id=agent_id, credential_id=credential_id, suspended=True
                    )
                if not removed:
                    raise CredentialBindingNotFoundError(agent_id, credential_id)
                await record_audit(
                    session,
                    action=AuditAction.REVOKE if purge else AuditAction.DISABLE,
                    target_type=AuditTargetType.CREDENTIAL_BINDING,
                    target_id=credential_id,
                    actor_type=identity.actor_type,
                    actor_id=identity.sub,
                    target_parent_id=agent_id,
                    reason="purge_credential_binding" if purge else "suspend_credential_binding",
                    origin=identity.origin.value,
                )
                verb = "unbound (purged) from" if purge else "suspended for"
                credential = summary_label(credential_name, credential_id)
                await emit_event_best_effort(
                    session,
                    type=EventType.CREDENTIAL_UNBOUND_FROM_AGENT,
                    severity=EventSeverity.INFO,
                    summary=(
                        f"Credential {credential} {verb} agent "
                        f"{summary_label(agent.name, agent_id)}"
                    ),
                    data={"agent_id": agent_id, "credential_id": credential_id},
                    # The binding's subject is the agent, so its owner sees the
                    # event; ``actor_id`` records who changed the binding.
                    created_by=agent_id,
                    actor_id=identity.sub,
                    actor_type=identity.actor_type.value,
                )
        finally:
            self._ctx.invalidate_broker_caches(agent_id=agent_id, credential_id=credential_id)

    async def _credential_name(self, credential_id: str) -> str | None:
        """Best-effort display name for a credential, for an event summary.

        ``None`` when this process has no control-DB access, the credential is
        gone, or the lookup fails; the summary then falls back to the id.
        """
        if not self._ctx.is_db_allowed("control"):
            return None
        try:
            async with self._ctx.control_db.session() as session:
                ref = await CredentialRefRepository.get_by_id(session, credential_id)
        except Exception:
            logger.warning(
                "credential_name_lookup_failed", credential_id=credential_id, exc_info=True
            )
            return None
        return ref.name if ref is not None else None

    async def resume_credential(
        self, agent_id: str, *, credential_id: str, identity: Identity
    ) -> CredentialBindingView:
        """Lift a suspended binding — the reverse of the default unbind.

        Resuming re-grants the agent the credential's secret at the broker,
        so it takes the same credential-ownership check as
        :meth:`bind_credential` on top of the agent check
        (:meth:`_load_binding_agent`): a suspension set
        by the credential's owner cannot be lifted by an agent owner who
        could not bind that credential themselves. The agent itself never
        lifts a suspension on its own binding, even with ``org:admin``.
        """
        agent = await self._load_binding_agent(agent_id, identity=identity)
        if self._is_own_binding(agent_id, identity):
            raise CredentialNotVisibleError(credential_id)
        ref = None
        if self._ctx.is_db_allowed("control"):
            async with self._ctx.control_db.session() as session:
                ref = await CredentialRefRepository.get_by_id(session, credential_id)
        if ref is None or not self._can_bind_credential(identity, ref.created_by):
            raise CredentialNotVisibleError(credential_id)
        if ref.managed_by_kind is not None:
            raise CredentialNotBindableError(credential_id)
        async with self._ctx.admin_db.transaction() as session:
            updated = await AgentCredentialBindingRepository.set_suspended(
                session, agent_id=agent_id, credential_id=credential_id, suspended=False
            )
            if not updated:
                raise CredentialBindingNotFoundError(agent_id, credential_id)
            binding = await AgentCredentialBindingRepository.get(
                session, agent_id=agent_id, credential_id=credential_id
            )
            await record_audit(
                session,
                action=AuditAction.ENABLE,
                target_type=AuditTargetType.CREDENTIAL_BINDING,
                target_id=credential_id,
                actor_type=identity.actor_type,
                actor_id=identity.sub,
                target_parent_id=agent_id,
                reason="resume_credential_binding",
                origin=identity.origin.value,
            )
            await emit_event_best_effort(
                session,
                type=EventType.CREDENTIAL_BOUND_TO_AGENT,
                severity=EventSeverity.INFO,
                summary=(
                    f"Credential {summary_label(ref.name, credential_id)} binding resumed for "
                    f"agent {summary_label(agent.name, agent_id)}"
                ),
                data={"agent_id": agent_id, "credential_id": credential_id},
                # The binding's subject is the agent, so its owner sees the
                # event; ``actor_id`` records who changed the binding.
                created_by=agent_id,
                actor_id=identity.sub,
                actor_type=identity.actor_type.value,
            )
        self._ctx.invalidate_broker_caches(agent_id=agent_id, credential_id=credential_id)
        view = CredentialBindingView.model_validate(binding)
        async with self._ctx.admin_db.session() as session:
            last_uses = await ExecutionRecordRepository.last_used_by_api(
                session, actor_id=agent_id, credential_ids=[credential_id]
            )
        _apply_last_use(view, last_uses)
        return view

    async def require_renewable(
        self, agent_id: str, *, credential_id: str, identity: Identity
    ) -> None:
        """Raise unless ``identity`` may renew the binding (see :meth:`_require_renewable`)."""
        await self._require_renewable(agent_id, credential_id=credential_id, identity=identity)

    async def _require_renewable(
        self, agent_id: str, *, credential_id: str, identity: Identity
    ) -> tuple[AgentView, CredentialRef]:
        """Check ``identity`` may renew the binding; return its agent and credential.

        Renewing re-grants the credential, so it takes the checks of resuming
        a binding: a human (never an agent; the agent itself gets
        ``CredentialBindingSelfRenewalError``), the agent's owner or an
        ``org:admin`` (else ``ActorNotFoundError``), and the credential's owner
        or an ``org:admin`` (else ``CredentialNotVisibleError``). A credential an
        extension manages is refused (``CredentialNotBindableError``), as binding
        and resuming refuse it. The renew and PATCH endpoints and a
        ``grant_renewal`` decision all go through here.
        """
        if self._is_own_binding(agent_id, identity):
            # Only an operator renews or edits an agent's access; say so rather
            # than 404 (an agent's own `/me` shows the same binding).
            raise CredentialBindingSelfRenewalError(agent_id, credential_id)
        if identity.actor_type != ActorType.USER:
            raise CredentialNotVisibleError(credential_id)
        agent = await self._load_binding_agent(agent_id, identity=identity)
        ref = None
        if self._ctx.is_db_allowed("control"):
            async with self._ctx.control_db.session() as session:
                ref = await CredentialRefRepository.get_by_id(session, credential_id)
        if ref is None or not self._can_bind_credential(identity, ref.created_by):
            raise CredentialNotVisibleError(credential_id)
        if ref.managed_by_kind is not None:
            raise CredentialNotBindableError(credential_id)
        return agent, ref

    async def _write_change(
        self,
        session: AsyncSession,
        *,
        agent: AgentView,
        ref: Any,
        credential_id: str,
        change: GrantRenewalPolicy,
        identity: Identity,
        renew: bool,
    ) -> tuple[AgentCredentialBinding, bool]:
        """Apply a PATCH (or a ``:renew``, with ``change`` as overrides) in ``session``.

        Every check runs before the write, so a refused change writes nothing.
        Returns the binding and whether anything was written (a PATCH that sets
        nothing on a live binding writes, audits and announces nothing).
        """
        agent_id = agent.id
        before = await AgentCredentialBindingRepository.get_for_update(
            session, agent_id=agent_id, credential_id=credential_id
        )
        if before is None:
            raise CredentialBindingNotFoundError(agent_id, credential_id)
        if renew and before.suspended:
            # A 200 would read as "works again" while the broker still refuses every call.
            raise CredentialBindingSuspendedForRenewalError(agent_id, credential_id)
        before_policy = _audit_policy(before)
        plan = plan_binding_update(
            before,
            change,
            now=datetime.now(UTC),
            config=self._ctx.config.grant_expiry,
            renew=renew,
        )
        if not plan.values:
            return before, False
        await AgentCredentialBindingRepository.update(
            session, agent_id=agent_id, credential_id=credential_id, values=plan.values
        )
        await session.refresh(before)
        binding = before
        await record_audit(
            session,
            action=AuditAction.UPDATE,
            target_type=AuditTargetType.CREDENTIAL_BINDING,
            target_id=credential_id,
            actor_type=identity.actor_type,
            actor_id=identity.sub,
            target_parent_id=agent_id,
            before=before_policy,
            after=_audit_policy(binding),
            reason="renew_credential_binding" if renew else "update_credential_binding",
            origin=identity.origin.value,
        )
        await emit_event_best_effort(
            session,
            # Not CREDENTIAL_BOUND_TO_AGENT: a renewal or an edit is no new
            # binding, and whatever reacts to one must not fire here.
            type=EventType.CREDENTIAL_GRANT_RENEWED
            if renew
            else EventType.CREDENTIAL_GRANT_UPDATED,
            severity=EventSeverity.INFO,
            summary=(
                f"Credential {summary_label(ref.name, credential_id)} binding "
                f"{'renewed' if renew else 'updated'} for "
                f"agent {summary_label(agent.name, agent_id)}"
            ),
            data={"agent_id": agent_id, "credential_id": credential_id},
            created_by=agent_id,
            actor_id=identity.sub,
            actor_type=identity.actor_type.value,
        )
        return binding, True

    async def _changed_view(
        self, binding: AgentCredentialBinding, *, ref: Any, agent_id: str, credential_id: str
    ) -> CredentialBindingView:
        view = CredentialBindingView.model_validate(binding)
        view.name = ref.name
        view.serves = [
            ServedApiRef(
                api_vendor=ref.api_vendor, api_name=ref.api_name, api_version=ref.api_version
            )
        ]
        async with self._ctx.admin_db.session() as read:
            last_uses = await ExecutionRecordRepository.last_used_by_api(
                read, actor_id=agent_id, credential_ids=[credential_id]
            )
        _apply_last_use(view, last_uses)
        return view

    async def update_credential_binding(
        self,
        agent_id: str,
        *,
        credential_id: str,
        identity: Identity,
        change: GrantRenewalPolicy,
    ) -> CredentialBindingView:
        """Edit a binding's limits (PATCH): change exactly the fields ``change`` sets.

        A field left out is never touched, capped or defaulted; ``None`` clears
        a nullable one. It never changes ``renewed_at``, the idle clock,
        ``suspended``, or ``quota_remaining`` (except to keep it within a new
        ``max_quota``): restarting a grant is ``:renew``. The org's maximums
        apply to the fields sent. A change that leaves an ended binding ended
        is refused (:class:`CredentialBindingStillExpiredError`); one that ends
        a live binding is allowed, so access can be cut short on purpose.

        Editing re-grants the credential, so it takes exactly the checks of
        :meth:`resume_credential`, and an agent can never edit its own binding.
        Audited with before/after; broker caches are invalidated so the new
        limits apply on the next call.
        """
        agent, ref = await self._require_renewable(
            agent_id, credential_id=credential_id, identity=identity
        )
        async with self._ctx.admin_db.transaction() as session:
            binding, written = await self._write_change(
                session,
                agent=agent,
                ref=ref,
                credential_id=credential_id,
                change=change,
                identity=identity,
                renew=False,
            )
        if written:
            self._ctx.invalidate_broker_caches(agent_id=agent_id, credential_id=credential_id)
        return await self._changed_view(
            binding, ref=ref, agent_id=agent_id, credential_id=credential_id
        )

    async def renew_credential(
        self,
        agent_id: str,
        *,
        credential_id: str,
        identity: Identity,
        overrides: GrantRenewalPolicy | None = None,
        session: AsyncSession | None = None,
    ) -> CredentialBindingView:
        """Restart a grant (``:renew``): the one action that does.

        In one transaction it sets ``renewed_at`` to now (restarting the idle
        clock), restores ``quota_remaining`` to ``max_quota``, moves
        ``expires_at`` to ``max(current, now + renewal_period)`` (capped at the
        org's maximum from now; never shorter than it was), and clears the
        warning markers. Calling it again simply restarts the grant from now.
        It never changes ``suspended`` (409 while suspended) and never
        resumes a binding.

        ``overrides`` are applied after the renewal with PATCH rules, as a
        ``grant_renewal`` decision's fresh limits; if the binding is still
        ended afterwards, nothing is written
        (:class:`CredentialBindingStillExpiredError`).

        It takes the checks of :meth:`resume_credential`, and an agent can
        never renew its own binding. With ``session`` the renewal is written
        in the caller's admin transaction (a held call's decision, so the
        renewal and the decision commit or roll back together), and
        invalidating the broker caches after it commits is the caller's job.
        """
        agent, ref = await self._require_renewable(
            agent_id, credential_id=credential_id, identity=identity
        )
        change = overrides if overrides is not None else GrantRenewalPolicy()
        if session is None:
            async with self._ctx.admin_db.transaction() as own:
                binding, _ = await self._write_change(
                    own,
                    agent=agent,
                    ref=ref,
                    credential_id=credential_id,
                    change=change,
                    identity=identity,
                    renew=True,
                )
            self._ctx.invalidate_broker_caches(agent_id=agent_id, credential_id=credential_id)
        else:
            binding, _ = await self._write_change(
                session,
                agent=agent,
                ref=ref,
                credential_id=credential_id,
                change=change,
                identity=identity,
                renew=True,
            )
        return await self._changed_view(
            binding, ref=ref, agent_id=agent_id, credential_id=credential_id
        )

    async def get_permissions(self, agent_id: str, *, identity: Identity) -> list[str]:
        await self.get_agent(agent_id, identity=identity)
        async with self._ctx.admin_db.session() as session:
            grants = await ActorPermissionGrantRepository.list_for_actor(
                session, agent_id, actor_type=ActorType.AGENT
            )
        return [g.permission for g in grants]

    async def replace_permissions(
        self, agent_id: str, permissions: list[str], *, identity: Identity
    ) -> list[str]:
        """Replace the agent's permission grants (owner or ``org:admin`` only).

        Newly added permissions are subject to the agent permission ceiling
        (``check_agent_permission_grant``), including the agent owner's
        effective permission ceiling; permissions the agent already holds may
        be kept, so an owner can narrow a set an admin widened.
        """
        permissions = list(dict.fromkeys(permissions))
        async with self._ctx.admin_db.transaction() as session:
            agent = await self._load_owned_agent(
                session, agent_id, identity=identity, for_update=True
            )
            if agent.status == ActorStatus.ARCHIVED:
                raise InvalidTransitionError(agent_id, ActorStatus.ARCHIVED, "replace_permissions")
            existing = [
                g.permission
                for g in await ActorPermissionGrantRepository.list_for_actor(
                    session, agent_id, actor_type=ActorType.AGENT
                )
            ]
            owner_effective = await self._owner_effective(session, agent.owner_id)
            check_agent_permission_grant(
                permissions,
                caller=await PermissionResolver.for_caller(session, identity),
                already_held=existing,
                owner_effective=owner_effective,
            )
            await ActorPermissionGrantRepository.revoke_all(session, agent_id)
            for permission in permissions:
                await ActorPermissionGrantRepository.grant(
                    session,
                    actor_id=agent_id,
                    actor_type=ActorType.AGENT,
                    permission=permission,
                    granted_by=identity.sub,
                    created_by=identity.sub,
                )
            await record_audit(
                session,
                action=AuditAction.GRANT,
                target_type=AuditTargetType.AGENT,
                target_id=agent_id,
                actor_type=identity.actor_type,
                actor_id=identity.sub,
                # Historical rows written before the permission rename still say
                # ``scopes``; new records use the ``permissions`` key.
                before={"permissions": existing},
                after={"permissions": permissions},
                reason="replace_permissions",
                origin=identity.origin.value,
            )
        self._ctx.invalidate_broker_caches(agent_id=agent_id)
        return permissions

    async def update_agent(
        self,
        agent_id: str,
        *,
        update_data: dict[str, Any],
        identity: Identity,
    ) -> AgentView:
        """Partially update an agent; an ``owner_id`` change is a transfer.

        Ownership transfer revokes every active OAuth client grant bound to
        the agent in the SAME transaction (G10, #1222): a grant keys its
        ``:revoke`` predicate on the consenting user, so leaving the old
        owner's consent live would strand a grant the new owner cannot revoke
        self-serve. Fail-safe posture — if the sweep fails, the transfer rolls
        back; the new owner re-consents through the normal flow if the
        connection is still wanted. Active credential bindings to credentials
        outside the new owner's ownership are suspended and permission grants
        above the new owner's ceiling are revoked in the same transaction, so
        the new owner does not inherit active access to the previous owner's
        credentials or permissions; the agent's API key is untouched.

        Only the owner or an ``org:admin`` caller may update the agent (others
        get a uniform 404); changing ``owner_id`` is ``org:admin``-only. An
        empty ``update_data`` is a no-op that returns the agent unchanged,
        after the same ownership check.
        """
        if not update_data:
            async with self._ctx.admin_db.session() as session:
                agent = await self._load_owned_agent(session, agent_id, identity=identity)
                return await self._view(session, agent)
        owner_transferred = False
        try:
            async with self._ctx.admin_db.transaction() as session:
                agent = await self._load_owned_agent(
                    session, agent_id, identity=identity, for_update=True
                )
                if agent.status == ActorStatus.ARCHIVED:
                    raise InvalidTransitionError(agent_id, ActorStatus.ARCHIVED, "update")
                before = {k: _audit_value(getattr(agent, k)) for k in update_data}
                owner_transferred = (
                    "owner_id" in update_data and update_data["owner_id"] != agent.owner_id
                )
                if owner_transferred and ORG_ADMIN not in identity.permissions:
                    raise OwnerTransferForbiddenError(agent_id)
                agent = await AgentRepository.update_agent(session, agent_id, **update_data)
                after = {k: _audit_value(getattr(agent, k)) for k in update_data}
                if owner_transferred:
                    await revoke_active_grants_for_agent(
                        session, agent_id, identity=identity, agent_name=agent.name
                    )
                    await self._suspend_foreign_bindings_on_transfer(
                        session, agent, identity=identity
                    )
                    await self._recap_permissions_on_transfer(session, agent, identity=identity)
                await record_audit(
                    session,
                    action=AuditAction.UPDATE,
                    target_type=AuditTargetType.AGENT,
                    target_id=agent_id,
                    actor_type=identity.actor_type,
                    actor_id=identity.sub,
                    before=before,
                    after=after,
                    origin=identity.origin.value,
                )
                view = await self._view(session, agent)
        except DatabaseIntegrityError:
            raise InvalidOwnerError(update_data.get("owner_id") or "") from None
        if owner_transferred:
            self._ctx.invalidate_broker_caches(agent_id=agent_id)
        return view

    async def _suspend_foreign_bindings_on_transfer(
        self,
        session: AsyncSession,
        agent: Agent,
        *,
        identity: Identity,
    ) -> int:
        """Suspend active bindings on ``agent`` to credentials the new owner does not own.

        Credentials created by ``agent`` itself or by the new ``agent.owner_id``
        stay active; every other active binding is suspended in ``session`` so
        an ownership transfer never hands the new owner an active binding they
        could not create themselves. When the control database is unavailable
        or a bound credential row is missing, fails closed by suspending.
        """
        bindings = await AgentCredentialBindingRepository.list_for_agent(session, agent.id)
        active_bindings = [b for b in bindings if not b.suspended]
        if not active_bindings:
            return 0
        refs: dict[str, CredentialRef] = {}
        if self._ctx.is_db_allowed("control"):
            credential_ids = [b.credential_id for b in active_bindings]
            async with self._ctx.control_db.session() as control_session:
                refs = await CredentialRefRepository.get_refs_for_ids(
                    control_session, credential_ids
                )
        allowed_creators = {agent.id}
        if agent.owner_id is not None:
            allowed_creators.add(agent.owner_id)
        suspended_count = 0
        for binding in active_bindings:
            ref = refs.get(binding.credential_id)
            if ref is not None and ref.created_by in allowed_creators:
                continue
            await AgentCredentialBindingRepository.set_suspended(
                session,
                agent_id=agent.id,
                credential_id=binding.credential_id,
                suspended=True,
            )
            await record_audit(
                session,
                action=AuditAction.DISABLE,
                target_type=AuditTargetType.CREDENTIAL_BINDING,
                target_id=binding.credential_id,
                actor_type=identity.actor_type,
                actor_id=identity.sub,
                target_parent_id=agent.id,
                reason="suspend_credential_binding: agent ownership transferred",
                origin=identity.origin.value,
            )
            credential = summary_label(ref.name if ref is not None else None, binding.credential_id)
            await emit_event_best_effort(
                session,
                type=EventType.CREDENTIAL_UNBOUND_FROM_AGENT,
                severity=EventSeverity.INFO,
                summary=(
                    f"Credential {credential} suspended for agent "
                    f"{summary_label(agent.name, agent.id)} because its owner changed"
                ),
                data={
                    "agent_id": agent.id,
                    "credential_id": binding.credential_id,
                    "reason": "agent_ownership_transferred",
                },
                created_by=agent.id,
                actor_id=identity.sub,
                actor_type=identity.actor_type.value,
            )
            suspended_count += 1
        if suspended_count:
            logger.info(
                "credential_bindings_suspended_on_agent_transfer",
                agent_id=agent.id,
                count=suspended_count,
                actor_id=identity.sub,
            )
        return suspended_count

    @staticmethod
    def _parentage(caller: ActorAuthority) -> tuple[str | None, str | None]:
        """``(owner_id, parent_agent_id)`` for an agent ``caller`` creates or adopts.

        A user owns it. An agent's owner owns it (ownerless if the calling agent
        is ownerless), and the calling agent is its parent. ``owner_id``
        references ``users.id``, so an agent id is never an owner. A caller that
        holds no authority (a non-active agent, or one whose owner is inactive
        or deleted) may not create or adopt an agent.
        """
        if caller.actor_type == ActorType.USER:
            return caller.actor_id, None
        if caller.actor_type == ActorType.AGENT and caller.active:
            return caller.owner_id, caller.actor_id
        raise AgentCreatorNotAllowedError(caller.actor_id)

    async def _owner_effective(
        self, session: AsyncSession, owner_id: str | None
    ) -> set[str] | None:
        """Effective permission set of ``owner_id``; ``None`` when ownerless."""
        if owner_id is None:
            return None
        owner_grants = await UserPermissionGrantRepository.get_grants_for_user(session, owner_id)
        return compute_effective({g.permission for g in owner_grants})

    async def _recap_permissions_on_transfer(
        self,
        session: AsyncSession,
        agent: Agent,
        *,
        identity: Identity,
    ) -> None:
        """Revoke grants on ``agent`` that exceed the new owner's permission ceiling."""
        existing_grants = await ActorPermissionGrantRepository.list_for_actor(
            session, agent.id, actor_type=ActorType.AGENT
        )
        if not existing_grants:
            return
        before_permissions = [g.permission for g in existing_grants]
        owner_effective = await self._owner_effective(session, agent.owner_id)
        allowed = set(cap_agent_permissions(before_permissions, owner_effective))
        revoked = [p for p in before_permissions if p not in allowed]
        if not revoked:
            return
        for permission in revoked:
            await ActorPermissionGrantRepository.revoke(
                session, actor_id=agent.id, permission=permission
            )
        after_permissions = [p for p in before_permissions if p in allowed]
        await record_audit(
            session,
            action=AuditAction.REVOKE,
            target_type=AuditTargetType.AGENT,
            target_id=agent.id,
            actor_type=identity.actor_type,
            actor_id=identity.sub,
            before={"permissions": before_permissions},
            after={"permissions": after_permissions},
            reason="agent ownership transferred: permissions above new owner",
            origin=identity.origin.value,
        )

    async def update_jwks(
        self,
        agent_id: str,
        *,
        jwks: dict[str, object],
        identity: Identity,
    ) -> AgentView:
        """Update an agent's JWKS (public keys for JWT-bearer authentication).

        The agent must be active (not pending, disabled, or archived). The JWKS
        is validated to ensure it contains at least one Ed25519 public key and
        no private key material. Replacing the key set revokes the agent's
        key-channel OAuth token families (``oauth_grant_id IS NULL``) and evicts
        warm in-process broker caches so clients authenticate with the new key.
        """
        validate_jwks(jwks)
        async with self._ctx.admin_db.transaction() as session:
            agent = await self._load_owned_agent(
                session, agent_id, identity=identity, for_update=True
            )
            if agent.status != ActorStatus.ACTIVE:
                raise InvalidTransitionError(agent_id, agent.status, "update_jwks")
            before_jwks = agent.jwks
            agent.jwks = jwks
            await session.flush()
            revoked_access = await AccessTokenRepository.revoke_key_channel_for_agent(
                session, agent_id
            )
            revoked_refresh = await RefreshTokenRepository.revoke_key_channel_for_agent(
                session, agent_id
            )
            await record_audit(
                session,
                action=AuditAction.UPDATE,
                target_type=AuditTargetType.AGENT,
                target_id=agent_id,
                actor_type=identity.actor_type,
                actor_id=identity.sub,
                before={"jwks": "[redacted]" if before_jwks else None},
                after={
                    "jwks": "[redacted]",
                    "revoked_key_channel_access_tokens": revoked_access,
                    "revoked_key_channel_refresh_tokens": revoked_refresh,
                },
                origin=identity.origin.value,
            )
            view = await self._view(session, agent)
        self._ctx.invalidate_broker_caches(agent_id=agent_id)
        return view

    @staticmethod
    async def _view(session: AsyncSession, agent: Agent) -> AgentView:
        """Build the ``AgentView`` for one agent, with ``has_api_key`` filled in."""
        view = AgentView.model_validate(agent)
        view.has_api_key = await AgentCredentialRepository.has_api_key(session, agent.id)
        return view

    async def _load_owned_agent(
        self,
        session: AsyncSession,
        agent_id: str,
        *,
        identity: Identity,
        for_update: bool = False,
    ) -> Agent:
        """Load an agent the caller may mutate: its owner or an ``org:admin``.

        A missing agent and one owned by someone else raise the same
        ``ActorNotFoundError`` so the response does not reveal which agent
        ids exist outside the caller's ownership.
        """
        if for_update:
            agent = await AgentRepository.get_by_id_for_update(session, agent_id)
        else:
            agent = await AgentRepository.get_by_id(session, agent_id)
        if agent is None:
            raise ActorNotFoundError(agent_id)
        if ORG_ADMIN not in identity.permissions and agent.owner_id != identity.sub:
            raise ActorNotFoundError(agent_id)
        return agent

    async def _check_transition(
        self, session: AsyncSession, agent_id: str, verb: ActorVerb, *, identity: Identity
    ) -> Agent:
        """Authorize ``verb`` on the agent, then validate the state transition.

        Every verb, approve/deny included, is owner-or-``org:admin``: an agent
        with an owner is decided by that owner or an admin, and an unowned
        (unclaimed self-registered) agent only by an admin. The ownership check
        runs before the state check so a caller who may not act on the agent
        gets the same 404 whatever its status, never a 409 that confirms it
        exists.
        """
        agent = await self._load_owned_agent(
            session, agent_id, identity=identity, for_update=verb in _ROW_LOCKED_VERBS
        )
        if agent.status == ActorStatus.ARCHIVED:
            raise InvalidTransitionError(agent_id, ActorStatus.ARCHIVED, verb)
        allowed_from = _VALID_TRANSITIONS[verb]
        if agent.status not in allowed_from:
            raise InvalidTransitionError(agent_id, agent.status, verb)
        return agent


def _apply_last_use(view: CredentialBindingView, last_uses: list[ApiLastUseRow]) -> None:
    """Set the binding's per-API "last call to <API>" from execution records.

    The binding's own ``last_attempted_use_at`` (the idle clock) is read from the
    row and is not mixed with these: one is when the agent last tried, the other
    when a call to each API was last recorded.
    """
    own = [r for r in last_uses if r.credential_id == view.credential_id]
    view.last_used_by_api = [
        ApiLastUseView(
            api_vendor=r.api_vendor,
            api_name=r.api_name,
            api_version=r.api_version,
            last_used_at=r.last_used_at,
        )
        for r in sorted(own, key=lambda r: r.last_used_at, reverse=True)
        if r.api_vendor is not None
    ]

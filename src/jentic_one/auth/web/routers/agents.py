"""Agents router — lifecycle CRUD and credential bindings."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, Response
from jentic.problem_details import ProblemDetail
from pydantic import BaseModel

from jentic_one.auth.services.agent_auth_service import AgentAuthService
from jentic_one.auth.services.agent_service import AgentService
from jentic_one.auth.services.schemas.agents import (
    AgentCreatePayload,
    AgentView,
    CredentialBindingView,
    EndingSoonBindingView,
)
from jentic_one.auth.web.deps import get_agent_auth_service, get_agent_service
from jentic_one.auth.web.schemas.agents import (
    AgentCreateRequest,
    AgentListResponse,
    AgentPatchRequest,
    AgentPermissionsRequest,
    AgentPermissionsResponse,
    AgentResponse,
    ApiKeyHistoryEntryResponse,
    ApiKeyHistoryResponse,
    ApiKeyInfoResponse,
    ApiKeyResponse,
    ApiLastUseResponse,
    ClaimRequest,
    CredentialBindingListResponse,
    CredentialBindingPatchRequest,
    CredentialBindingResponse,
    CredentialBindRequest,
    DenyRequest,
    DurationLimitResponse,
    EndingSoonBindingListResponse,
    EndingSoonBindingResponse,
    GrantPolicyLimitsResponse,
    JwksUpdateRequest,
)
from jentic_one.shared.auth.grant_policy import UNSET, AfterExpiry, GrantEndReason
from jentic_one.shared.auth.grant_renewal import GrantRenewalPolicy
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.context import Context
from jentic_one.shared.models import ActorType
from jentic_one.shared.web import get_ctx, get_current_identity
from jentic_one.shared.web import openapi_examples as ex
from jentic_one.shared.web.openapi_responses import conflict, not_found, problem, with_responses

router = APIRouter()

AgentIdPath = Annotated[
    str, Path(description="ID of the agent.", openapi_examples=ex.example(ex.AGENT_ID))
]
CredentialIdPath = Annotated[
    str,
    Path(
        description="ID of the credential bound to the agent.",
        openapi_examples=ex.example(ex.CREDENTIAL_ID),
    ),
]


def _agent_response(view: AgentView) -> AgentResponse:
    return AgentResponse(
        id=view.id,
        name=view.name,
        description=view.description,
        owner_id=view.owner_id,
        registered_by=view.registered_by,
        parent_agent_id=view.parent_agent_id,
        approved_by=view.approved_by,
        status=view.status,
        denial_reason=view.denial_reason,
        denied_by=view.denied_by,
        created_at=view.created_at,
        approved_at=view.approved_at,
        has_api_key=view.has_api_key,
    )


@router.post("/agents", status_code=201, summary="Create an agent")
async def create_agent(
    body: AgentCreateRequest,
    identity: Identity = get_current_identity(required_permissions=["agents:write"]),
    agent_svc: AgentService = Depends(get_agent_service),
) -> AgentResponse:
    """Create an agent owned by the caller, or by the calling agent's owner.

    The agent is `active` immediately. A user caller owns it. When the caller
    is an agent, the new agent is owned by the calling agent's owner (no owner
    if the calling agent has none) and its `parent_agent_id` is the calling
    agent. Supply `name`
    (required), an optional `description`, and optional `permissions`. When
    `permissions` is omitted the agent gets the default agent permission set.
    When supplied, every permission must be one the caller may grant (see
    `grantable_by_caller` on `GET /permissions`); otherwise the request fails
    with 403 (`agent_permission_not_grantable`). Returns the created agent.

    The agent has no way to authenticate yet. Follow up with
    `POST /agents/{agent_id}:generate-api-key` (or `PUT /agents/{agent_id}/jwks`
    for JWT-bearer), and bind credentials with `POST /agents/{agent_id}/credentials`.
    """
    view = await agent_svc.create(
        AgentCreatePayload(
            name=body.name, description=body.description, permissions=body.permissions
        ),
        identity=identity,
    )
    return _agent_response(view)


@router.get("/agents", summary="List visible agents")
async def list_agents(
    identity: Identity = get_current_identity(required_permissions=["agents:read"]),
    agent_svc: AgentService = Depends(get_agent_service),
    cursor: str | None = Query(
        default=None,
        description="Cursor from a previous page's `next_cursor`; omit for the first page.",
        openapi_examples=ex.example(ex.CURSOR),
    ),
    limit: int = Query(
        default=50,
        ge=1,
        le=200,
        description="Maximum number of agents to return (1-200, default 50).",
        openapi_examples=ex.example(25),
    ),
    status: str | None = Query(
        default=None,
        description=(
            "Only return agents in this lifecycle status: `pending`, `active`, `rejected`,"
            " `disabled` or `archived`."
        ),
        openapi_examples=ex.example("active"),
    ),
) -> AgentListResponse:
    """List the agents the caller can see, newest first.

    Visibility is scoped to the caller: `org:admin` sees every agent; anyone
    else sees the agents they own. An agent caller also sees itself, and with
    `owner:agents:read` its owner's agents. Filter by lifecycle `status`
    (`pending`, `active`, `rejected`, `disabled`, `archived`). Results are
    cursor-paginated: pass `next_cursor` from the previous page as `cursor`
    while `has_more` is true.
    """
    page = await agent_svc.list_agents(limit=limit, status=status, cursor=cursor, identity=identity)
    return AgentListResponse(
        data=[_agent_response(a) for a in page.data],
        has_more=page.has_more,
        next_cursor=page.next_cursor,
    )


@router.get(
    "/agents/credentials:policy",
    operation_id="getGrantPolicyLimits",
    summary="Get the org's grant defaults and maximums",
)
async def get_grant_policy_limits(
    identity: Identity = get_current_identity(),
    ctx: Context = Depends(get_ctx),
) -> GrantPolicyLimitsResponse:
    """The org's defaults and maximums for new credential grants.

    A default applies when a request creating a grant sets no
    policy; a maximum refuses (422 `grant_policy_limit_exceeded`) anything
    longer, or no limit at all, on every path that creates or renews one. The
    console preselects the defaults and disables choices above a maximum.
    Readable by any signed-in caller.
    """
    del identity
    cfg = ctx.config.grant_expiry
    return GrantPolicyLimitsResponse(
        expires_in=DurationLimitResponse(default=cfg.default_expires_in, max=cfg.max_expires_in),
        idle_period=DurationLimitResponse(default=cfg.default_idle_period, max=cfg.max_idle_period),
        single_use_by_default=cfg.single_use_by_default,
    )


@router.get(
    "/agents/credentials:ending-soon",
    operation_id="listCredentialBindingsEndingSoon",
    summary="List credential bindings ending soon",
)
async def list_credential_bindings_ending_soon(
    identity: Identity = get_current_identity(required_permissions=["agents:read"]),
    agent_svc: AgentService = Depends(get_agent_service),
) -> EndingSoonBindingListResponse:
    """List bindings that will reach their end date or idle limit soon.

    Only bindings whose owner turned on the warning (`idle_warning`) and which
    have not been suspended or ended, where either the end date is within the
    next 48 hours (for a binding granted for 4 days or more) or the idle
    deadline (`idle_expires_at`) is (for an idle limit of 4 days or more).
    `ends_at` and `ending` give the nearer of the two. The same bindings get a
    `credential_grant.expiring` or `credential_grant.idle_expiring` event, once
    per end date or idle period. Soonest first. Scoped like the agents list: `org:admin` sees
    every agent's bindings, anyone else their own agents'.
    """
    views = await agent_svc.list_bindings_ending_soon(identity=identity)
    return EndingSoonBindingListResponse(data=[_ending_soon_response(v) for v in views])


def _ending_soon_response(view: EndingSoonBindingView) -> EndingSoonBindingResponse:
    return EndingSoonBindingResponse(
        **_credential_binding_response(view).model_dump(),
        agent_name=view.agent_name,
        ends_at=view.ends_at,
        ending="idle" if view.ending == GrantEndReason.IDLE else "end_date",
    )


@router.get(
    "/agents/{agent_id}",
    summary="Get an agent",
    responses=with_responses(
        not_found(
            "No such agent, or an agent outside the caller's visibility "
            "(`actor_not_found`) — a 404 here can mean the agent exists but is not "
            "visible to you, so retrying will not help"
        )
    ),
)
async def get_agent(
    agent_id: AgentIdPath,
    identity: Identity = get_current_identity(allow_expired_password=True),
    agent_svc: AgentService = Depends(get_agent_service),
) -> AgentResponse:
    """Get one agent's profile and lifecycle state.

    Returns the agent's name, description, owner, `status`, approval or
    denial details, and whether it currently has an API key (`has_api_key`).
    Readable by the agent itself, its owner, `org:admin`, and a caller holding
    `agents:read` (implied by `agents:write`); an agent outside the caller's
    visibility answers 404.
    """
    view = await agent_svc.get_readable_agent(agent_id, identity=identity)
    return _agent_response(view)


@router.patch(
    "/agents/{agent_id}",
    status_code=200,
    summary="Update an agent",
    responses=with_responses(
        not_found(
            "No such agent, or a caller who is neither the agent's owner nor an "
            "`org:admin` — anyone else gets 404 (`actor_not_found`), so a 404 here "
            "can mean the agent exists but is not yours to update"
        ),
        conflict("An archived agent cannot be updated (`invalid_transition`)"),
    ),
)
async def update_agent(
    agent_id: AgentIdPath,
    body: AgentPatchRequest,
    identity: Identity = get_current_identity(required_permissions=["agents:write"]),
    agent_svc: AgentService = Depends(get_agent_service),
) -> AgentResponse:
    """Partially update an agent's `name`, `description` or `owner_id`.

    Only the fields present in the body change; an empty body returns the
    agent unchanged. Allowed for the agent's owner or an `org:admin` (anyone
    else gets 404). Changing `owner_id` transfers ownership, is
    `org:admin`-only, revokes every active OAuth client grant bound to the
    agent (so the new owner must re-consent any connected client), suspends
    active credential bindings to credentials outside the new owner's
    ownership, and revokes agent permission grants above the new owner's
    permission ceiling (grant those permissions to the new owner first to
    keep them on the agent). The agent's API key is unaffected. An archived
    agent cannot be updated (409). Returns the updated agent.
    """
    update_data = body.model_dump(exclude_unset=True)
    view = await agent_svc.update_agent(agent_id, update_data=update_data, identity=identity)
    return _agent_response(view)


@router.post(
    "/agents/{agent_id}:approve",
    summary="Approve an agent",
    status_code=200,
    responses=with_responses(
        not_found(
            "No such agent, or a caller who is neither the agent's owner nor an "
            "`org:admin` (and only an `org:admin` for an unowned agent). Returned "
            "whatever the agent's status (`actor_not_found`), so a 404 here can mean "
            "the agent exists but is outside the caller's ownership"
        ),
        conflict(
            "Agent is not pending (`invalid_transition`), or an explicit permission "
            "grant on the agent exceeds the agent owner's permission ceiling "
            "(`agent_permission_exceeds_owner`)"
        ),
    ),
)
async def approve_agent(
    agent_id: AgentIdPath,
    identity: Identity = get_current_identity(required_permissions=["agents:write"]),
    agent_svc: AgentService = Depends(get_agent_service),
) -> AgentResponse:
    """Approve a pending agent.

    Allowed for the agent's owner or an ``org:admin``. An agent with no owner
    (an unclaimed self-registration) can be approved only by an ``org:admin``,
    who becomes its owner. Any other caller gets a 404, whatever the agent's
    status, so the response does not reveal agents outside the caller's
    ownership. Self-requested permissions above the owner's permission ceiling
    are dropped on approval; an explicit grant above the owner's ceiling
    fails with 409 (``agent_permission_exceeds_owner``).
    """
    view = await agent_svc.approve(agent_id, identity=identity)
    return _agent_response(view)


@router.post("/agents/{agent_id}:claim", summary="Claim an agent", status_code=200)
async def claim_agent(
    agent_id: AgentIdPath,
    body: ClaimRequest,
    identity: Identity = get_current_identity(
        allow_expired_password=True, require_actor_type=ActorType.USER
    ),
    agent_svc: AgentService = Depends(get_agent_service),
) -> AgentResponse:
    """Claim ownership of a self-registered agent using its claim token.

    Authenticated by the platform bearer token but requires **no** agent
    permission — the single-use claim token minted at ``/register`` is the proof,
    so the registering human (even a plain member) can take ownership. Sets
    ``owner_id`` to the caller; the existing scoping + approve paths then apply.

    Restricted to ``USER`` actors: ``Agent.owner_id`` is a FK to ``users.id``, so
    only a human can own an agent. The ``require_actor_type`` gate rejects a
    non-user actor (an agent) at the boundary with a 403;
    ``AgentService.claim`` re-checks the same invariant as defense-in-depth.

    ``allow_expired_password=True`` is intentional (matching ``GET /agents/{id}``):
    claiming is an onboarding step a brand-new user may hit before they have
    rotated a temporary password, so a must-change-password state must not block
    it. The claim only sets ownership — it grants no permissions and cannot act as the
    agent — so allowing it under an expired password is low-risk.
    """
    view = await agent_svc.claim(agent_id, token=body.token, identity=identity)
    return _agent_response(view)


@router.post(
    "/agents/{agent_id}:deny",
    summary="Deny an agent",
    status_code=200,
    responses=with_responses(
        not_found(
            "No such agent, or a caller who is neither the agent's owner nor an "
            "`org:admin` (and only an `org:admin` for an unowned agent). Returned "
            "whatever the agent's status (`actor_not_found`), so a 404 here can mean "
            "the agent exists but is outside the caller's ownership"
        )
    ),
)
async def deny_agent(
    agent_id: AgentIdPath,
    body: DenyRequest,
    identity: Identity = get_current_identity(required_permissions=["agents:write"]),
    agent_svc: AgentService = Depends(get_agent_service),
) -> AgentResponse:
    """Deny a pending agent.

    Same authorization as approve: the agent's owner or an ``org:admin``, and
    only an ``org:admin`` for an agent with no owner. Any other caller gets a
    404.
    """
    view = await agent_svc.deny(agent_id, reason=body.reason, identity=identity)
    return _agent_response(view)


@router.post("/agents/{agent_id}:disable", summary="Disable an agent", status_code=204)
async def disable_agent(
    agent_id: AgentIdPath,
    identity: Identity = get_current_identity(required_permissions=["agents:write"]),
    agent_svc: AgentService = Depends(get_agent_service),
) -> Response:
    """Disable an active agent."""
    await agent_svc.disable(agent_id, identity=identity)
    return Response(status_code=204)


@router.post("/agents/{agent_id}:enable", summary="Enable an agent", status_code=204)
async def enable_agent(
    agent_id: AgentIdPath,
    identity: Identity = get_current_identity(required_permissions=["agents:write"]),
    agent_svc: AgentService = Depends(get_agent_service),
) -> Response:
    """Enable a disabled agent."""
    await agent_svc.enable(agent_id, identity=identity)
    return Response(status_code=204)


@router.delete(
    "/agents/{agent_id}",
    summary="Archive an agent",
    status_code=204,
    responses=with_responses(
        conflict(
            "Archive on an already-archived agent (`invalid_transition`); "
            "`purge=true` accepts any status"
        )
    ),
)
async def archive_agent(
    agent_id: AgentIdPath,
    purge: bool = Query(
        default=False,
        description=(
            "Default false: the agent is archived (terminal-but-kept; its row"
            " stays for history). true hard-deletes the agent from any status,"
            " together with its tokens, consent grants, permission grants and"
            " rules, bindings and connect sessions, and cancels its queued and"
            " running jobs. History (audit entries, events, execution records,"
            " finished jobs, notes) and the credentials it created are kept;"
            " once the agent is gone that history is visible to org:admin only."
        ),
        openapi_examples=ex.example(True),
    ),
    identity: Identity = get_current_identity(required_permissions=["agents:write"]),
    agent_svc: AgentService = Depends(get_agent_service),
) -> Response:
    """Archive an agent — or, with ``purge=true``, hard-delete it.

    Archive keeps the row for history, but the action is not reversible and
    the agent's authority is swept: permission grants, credential bindings, and
    OAuth consent grants are revoked. For the reversible kill switch use
    ``:disable`` / ``:enable`` instead.

    Purge removes the agent and its authority and session rows; it archives
    first if needed, so the agent's authority is gone before any cleanup runs,
    and a failed purge leaves the agent archived and can be retried. Archive
    returns 409 for an already-archived agent; purge accepts any status.
    """
    if purge:
        await agent_svc.purge(agent_id, identity=identity)
    else:
        await agent_svc.archive(agent_id, identity=identity)
    return Response(status_code=204)


@router.get(
    "/agents/{agent_id}/permissions",
    summary="List an agent's permissions",
    operation_id="getAgentPermissions",
)
async def get_agent_permissions(
    agent_id: AgentIdPath,
    identity: Identity = get_current_identity(required_permissions=["agents:read"]),
    agent_svc: AgentService = Depends(get_agent_service),
) -> AgentPermissionsResponse:
    """List permissions granted to an agent."""
    permissions = await agent_svc.get_permissions(agent_id, identity=identity)
    return AgentPermissionsResponse(permissions=permissions)


@router.put(
    "/agents/{agent_id}/permissions",
    summary="Replace an agent's permissions",
    operation_id="replaceAgentPermissions",
    responses=with_responses(
        not_found("Agent not found."),
        conflict(
            "Agent is archived, or a newly added permission exceeds the agent owner's "
            "permission ceiling (`agent_permission_exceeds_owner`)."
        ),
    ),
)
async def replace_agent_permissions(
    agent_id: AgentIdPath,
    body: AgentPermissionsRequest,
    identity: Identity = get_current_identity(required_permissions=["agents:write"]),
    agent_svc: AgentService = Depends(get_agent_service),
) -> AgentPermissionsResponse:
    """Replace all permissions for an agent.

    Newly added permissions must be grantable by the caller (403
    `agent_permission_not_grantable`) and within the agent owner's permission
    ceiling (409 `agent_permission_exceeds_owner`).
    """
    permissions = await agent_svc.replace_permissions(agent_id, body.permissions, identity=identity)
    return AgentPermissionsResponse(permissions=permissions)


def _sent(body: BaseModel, name: str) -> Any:
    """The field's value if the body sent it, else ``UNSET`` (absent is never read as null)."""
    return getattr(body, name) if name in body.model_fields_set else UNSET


def _credential_binding_response(view: CredentialBindingView) -> CredentialBindingResponse:
    return CredentialBindingResponse(
        id=view.id,
        agent_id=view.agent_id,
        credential_id=view.credential_id,
        name=view.name,
        bound_at=view.bound_at,
        suspended=view.suspended,
        suspended_reason=view.suspended_reason,
        expires_at=view.expires_at,
        renewal_period=view.renewal_period,
        expired=view.expired,
        expired_reason=view.expired_reason,
        max_idle_period=view.max_idle_period,
        idle_expires_at=view.idle_expires_at,
        renewed_at=view.renewed_at,
        idle_warning=view.idle_warning,
        after_expiry=AfterExpiry(view.after_expiry),
        max_quota=view.max_quota,
        quota_remaining=view.quota_remaining,
        rule_set_id=view.rule_set_id,
        serves=view.serves,
        last_attempted_use_at=view.last_attempted_use_at,
        last_used_by_api=[
            ApiLastUseResponse(
                api_vendor=u.api_vendor,
                api_name=u.api_name,
                api_version=u.api_version,
                last_used_at=u.last_used_at,
            )
            for u in view.last_used_by_api
        ],
    )


@router.get(
    "/agents/{agent_id}/credentials",
    operation_id="listAgentCredentials",
    summary="List an agent's credential bindings",
    responses=with_responses(
        not_found(
            "No such agent, or an agent the caller may not read — readable by the "
            "agent itself, its owner, `org:admin`, and a caller holding "
            "`agents:read`; 404 otherwise (`actor_not_found`), so a 404 here can "
            "mean the agent exists but is not visible to you"
        )
    ),
)
async def list_credentials(
    agent_id: AgentIdPath,
    identity: Identity = get_current_identity(allow_expired_password=True),
    agent_svc: AgentService = Depends(get_agent_service),
) -> CredentialBindingListResponse:
    """List the credentials bound directly to an agent.

    Each binding names the credential, the API it serves, when it was bound,
    whether it is `suspended` (and why), any attached permission
    `rule_set_id`, and `last_attempted_use_at`: when the agent last attempted a
    call through the credential (null if never). Credential secrets are never
    returned. Readable like `GET /agents/{agent_id}`: by the agent itself, its
    owner, `org:admin`, and a caller holding `agents:read` (implied by
    `agents:write`); 404 otherwise. The list is not paginated.
    """
    bindings = await agent_svc.list_credentials(agent_id, identity=identity)
    return CredentialBindingListResponse(data=[_credential_binding_response(b) for b in bindings])


@router.post(
    "/agents/{agent_id}/credentials",
    status_code=201,
    operation_id="bindAgentCredential",
    summary="Bind a credential to an agent",
    responses=with_responses(
        not_found(
            "The agent is not visible to the caller (`actor_not_found`), or a "
            "credential that does not exist or that the caller does not own "
            "(`credential_not_found`)"
        ),
        conflict(
            "The same credential is already bound to this agent "
            "(`credential_binding_conflict`), the credential is managed by an "
            "extension and cannot be bound (`credential_managed`), or an agent binding "
            "itself already holds a suspended (`credential_binding_suspended`) or expired "
            "(`credential_binding_expired`) binding for an API the credential serves"
        ),
    ),
)
async def bind_credential(
    agent_id: AgentIdPath,
    body: CredentialBindRequest,
    identity: Identity = get_current_identity(required_permissions=["agents:write"]),
    agent_svc: AgentService = Depends(get_agent_service),
) -> CredentialBindingResponse:
    """Let an agent use a credential by binding it directly.

    A new binding starts with no permission rules, so the agent can make no
    calls with it until rules are set or a rule set is attached. The caller
    must be able to see the agent and must own the credential (or hold
    `org:admin`). A credential that does not exist or that the caller does
    not own returns 404; binding the same credential twice returns 409
    (`credential_binding_conflict`), and a credential managed by an extension
    returns 409 (`credential_managed`). An agent binding itself is refused with
    409 while it holds a suspended (`credential_binding_suspended`) or expired
    (`credential_binding_expired`) binding for an API the credential also
    serves: only the operator lifts that cut-off, and a second binding would
    route around it (suspension is reported first). An optional `expires_in`
    (how long it lasts) or `expires_at` (future only, otherwise 422; not both)
    ends the binding then; omit both for a binding that never expires. The
    binding stores `renewal_period`, how long each `:renew` grants: `expires_in`
    by default, or the time from now to `expires_at`. An agent binding itself
    while it holds a live, limited binding for an API the credential also
    serves is held within it: a limit it leaves out takes the tighter of the
    existing one and the org default, and an end date or idle limit it sets
    looser than the existing one (or "none" beside one) is refused with 422
    (`grant_policy_limit_exceeded`). Beside a binding with a use count it is
    refused outright (422 on `max_quota`): a second binding's uses would add
    to it, so the agent asks its owner with a connection request instead.
    Returns the new binding.
    """
    binding = await agent_svc.bind_credential(
        agent_id,
        credential_id=body.credential_id,
        # A limit left out of the body is unset: with none set, the org's
        # default policy applies.
        expires_at=_sent(body, "expires_at"),
        expires_in=_sent(body, "expires_in"),
        renewal_period=_sent(body, "renewal_period"),
        max_idle_period=_sent(body, "max_idle_period"),
        idle_warning=body.idle_warning,
        after_expiry=body.after_expiry,
        max_quota=_sent(body, "max_quota"),
        identity=identity,
    )
    return _credential_binding_response(binding)


@router.patch(
    "/agents/{agent_id}/credentials/{credential_id}",
    status_code=200,
    operation_id="updateAgentCredentialBinding",
    summary="Edit a credential binding's limits",
    responses=with_responses(
        not_found(
            "No binding exists (`credential_binding_not_found`), the agent is not "
            "visible to the caller (`actor_not_found`), or the credential is not "
            "owned by the caller (`credential_not_found`)"
        ),
        conflict(
            "The binding has ended and the body would not revive it "
            "(`credential_binding_still_expired`; `expired_reason` names the limit still "
            "reached), or the credential is managed by an extension (`credential_managed`). "
            "Nothing is written."
        ),
        {
            403: {
                "description": (
                    "The caller is the agent itself (`credential_binding_self_renewal`, with a "
                    "`prompt_human` directive), or lacks the permission"
                ),
                "model": ProblemDetail,
            }
        },
    ),
)
async def update_credential_binding(
    agent_id: AgentIdPath,
    credential_id: CredentialIdPath,
    body: CredentialBindingPatchRequest,
    identity: Identity = get_current_identity(required_permissions=["agents:write"]),
    agent_svc: AgentService = Depends(get_agent_service),
) -> CredentialBindingResponse:
    """Change exactly the limits sent; restarting a grant is `:renew`.

    A field left out is never touched, capped or defaulted; `null` clears
    `expires_at`, `renewal_period`, `max_idle_period` and `max_quota` (clearing
    `max_quota` also clears `quota_remaining`). `expires_in` sets `expires_at` to
    now plus a lifetime (not with `expires_at`). `quota_remaining` sets the uses
    left (0 to `max_quota`). The org's maximums apply to the fields sent: an end
    date or `renewal_period` beyond `max_expires_in`, or clearing a limit the org
    requires, is 422 `grant_policy_limit_exceeded`.

    PATCH never changes `renewed_at`, the idle clock, `suspended` or
    `quota_remaining` (except to keep it within a lowered `max_quota`). A binding
    that is live afterwards returns 200, including when this write ends it (a
    shorter idle limit, `quota_remaining: 0`): cutting access short is allowed.
    A body that sets `expires_at`, `expires_in`, `max_idle_period`, `max_quota` or
    `quota_remaining` on an ended binding that stays ended is 409
    `credential_binding_still_expired` (`expired_reason` says which limit), and an
    empty body on an ended binding is the same 409, since nothing in it revives
    the binding: use `POST …:renew`. A body setting only `idle_warning`,
    `after_expiry` and/or `renewal_period` on an ended binding returns 200 with
    `expired: true`. Everything is checked and written in one transaction, so a
    refused PATCH writes nothing.

    It takes the same checks as `:resume`: the caller must own the credential (or
    hold `org:admin`) as well as see the agent. An agent cannot edit its own
    binding (403 `credential_binding_self_renewal`). A credential managed by an
    extension is 409 `credential_managed`, as for bind and `:resume`. Audited;
    broker caches are invalidated, so a shortened deadline is checked on every broker. A separate
    broker may cache a denial until its binding-cache TTL elapses. Returns the
    binding.
    """
    binding = await agent_svc.update_credential_binding(
        agent_id,
        credential_id=credential_id,
        identity=identity,
        change=GrantRenewalPolicy(
            expires_at=_sent(body, "expires_at"),
            expires_in=_sent(body, "expires_in"),
            renewal_period=_sent(body, "renewal_period"),
            max_idle_period=_sent(body, "max_idle_period"),
            idle_warning=_sent(body, "idle_warning"),
            max_quota=_sent(body, "max_quota"),
            quota_remaining=_sent(body, "quota_remaining"),
            after_expiry=_sent(body, "after_expiry"),
        ),
    )
    return _credential_binding_response(binding)


@router.post(
    "/agents/{agent_id}/credentials/{credential_id}:renew",
    status_code=200,
    operation_id="renewAgentCredentialBinding",
    summary="Renew a credential binding",
    responses=with_responses(
        not_found(
            "No binding exists (`credential_binding_not_found`), the agent is not "
            "visible to the caller (`actor_not_found`), or the credential is not "
            "owned by the caller (`credential_not_found`)"
        ),
        conflict(
            "The binding is suspended (`credential_binding_suspended`; use `:resume`), or "
            "its end date has passed and it has no `renewal_period` to move it by "
            "(`credential_binding_no_renewal_period`; PATCH `expires_at` or `renewal_period`), "
            "or the credential is managed by an extension (`credential_managed`). "
            "Nothing is written."
        ),
        {
            422: problem(
                "The binding's `renewal_period` is longer than the org's current "
                "`max_expires_in` (`grant_policy_limit_exceeded`): PATCH a shorter "
                "`renewal_period`, then renew. Nothing is written."
            )
        },
        {
            403: {
                "description": (
                    "The caller is the agent itself (`credential_binding_self_renewal`, with a "
                    "`prompt_human` directive), or lacks the permission"
                ),
                "model": ProblemDetail,
            }
        },
    ),
)
async def renew_credential_binding(
    agent_id: AgentIdPath,
    credential_id: CredentialIdPath,
    identity: Identity = get_current_identity(required_permissions=["agents:write"]),
    agent_svc: AgentService = Depends(get_agent_service),
) -> CredentialBindingResponse:
    """Restart a binding's grant: the one action that does. Takes no body.

    In one transaction: `renewed_at` becomes now (restarting the idle clock),
    `quota_remaining` is restored to `max_quota`, and, when `renewal_period` is
    set, `expires_at` becomes the later of its current value and now plus
    `renewal_period`. Renewing never shortens a grant, so a binding that a PATCH
    extended to 90 days keeps its 90 days. Calling it again is safe: each call
    restarts the grant from now.

    If the org has lowered `max_expires_in` below the binding's `renewal_period`,
    the renewal is refused (422 `grant_policy_limit_exceeded`) and nothing is
    written, rather than granting less than the period says: PATCH a shorter
    `renewal_period`, then renew.

    It never changes `suspended`: a suspended binding is 409
    `credential_binding_suspended` (use `:resume`), since a 200 would read as
    "works again" while the broker still refuses every call. A binding whose end
    date has passed and that has no `renewal_period` is 409
    `credential_binding_no_renewal_period`: PATCH `expires_at` or
    `renewal_period` first. It takes the same checks as `:resume`; an agent cannot
    renew its own binding (403 `credential_binding_self_renewal`). A credential
    managed by an extension is 409 `credential_managed`, as for bind and
    `:resume`. Audited; broker caches are invalidated. Returns the binding.
    """
    binding = await agent_svc.renew_credential(
        agent_id, credential_id=credential_id, identity=identity
    )
    return _credential_binding_response(binding)


@router.delete(
    "/agents/{agent_id}/credentials/{credential_id}",
    status_code=204,
    operation_id="unbindAgentCredential",
    summary="Suspend or remove a credential binding",
    responses=with_responses(
        not_found(
            "The agent is not visible to the caller (`actor_not_found`), or a "
            "missing binding (`credential_binding_not_found`) — also returned when "
            "an agent tries to purge its own binding, which it may only suspend "
            "(even with `org:admin`)"
        )
    ),
)
async def unbind_credential(
    agent_id: AgentIdPath,
    credential_id: CredentialIdPath,
    purge: bool = Query(
        default=False,
        description=(
            "Default false: the binding is suspended (reversible; its permission"
            " rules survive and :resume restores access). true deletes the"
            " binding row outright, together with its inline permission rules."
        ),
        openapi_examples=ex.example(True),
    ),
    identity: Identity = get_current_identity(required_permissions=["agents:write"]),
    agent_svc: AgentService = Depends(get_agent_service),
) -> Response:
    """Stop an agent using a credential: suspend the binding, or purge it.

    By default the binding is **suspended**: the agent loses access at once,
    but the binding and its permission rules are kept, and
    `POST /agents/{agent_id}/credentials/{credential_id}:resume` restores it.
    With `purge=true` the binding and its inline permission rules are deleted
    outright, so a later re-bind starts from deny-all. An agent may suspend
    its own binding but not purge it, even with `org:admin`. Both modes are audited. Returns 204; a
    missing binding returns 404.
    """
    await agent_svc.unbind_credential(
        agent_id, credential_id=credential_id, purge=purge, identity=identity
    )
    return Response(status_code=204)


@router.post(
    "/agents/{agent_id}/credentials/{credential_id}:resume",
    status_code=200,
    operation_id="resumeAgentCredentialBinding",
    summary="Resume a suspended credential binding",
    responses=with_responses(
        not_found(
            "No binding exists (`credential_binding_not_found`), the agent is not "
            "visible to the caller (`actor_not_found`), or the credential is not "
            "owned by the caller — including an agent resuming its own binding, "
            "even one holding `org:admin` (`credential_not_found`)"
        )
    ),
)
async def resume_credential_binding(
    agent_id: AgentIdPath,
    credential_id: CredentialIdPath,
    identity: Identity = get_current_identity(required_permissions=["agents:write"]),
    agent_svc: AgentService = Depends(get_agent_service),
) -> CredentialBindingResponse:
    """Restore an agent's access to a credential whose binding was suspended.

    Reverses the default (non-purge) unbind; a purged binding is gone and must
    be bound again instead. Because resuming re-grants the credential, the
    caller must own the credential (or hold `org:admin`) as well as see the
    agent, and an agent cannot resume its own binding. Returns the binding;
    404 when no binding exists.
    """
    binding = await agent_svc.resume_credential(
        agent_id, credential_id=credential_id, identity=identity
    )
    return _credential_binding_response(binding)


@router.post(
    "/agents/{agent_id}:generate-api-key",
    summary="Generate an agent's API key",
    status_code=200,
)
async def generate_agent_api_key(
    agent_id: AgentIdPath,
    identity: Identity = get_current_identity(required_permissions=["agents:write"]),
    auth_svc: AgentAuthService = Depends(get_agent_auth_service),
) -> ApiKeyResponse:
    """Generate a new API key for an active agent. Rotates any existing key."""
    key = await auth_svc.register_api_key(agent_id, identity=identity)
    return ApiKeyResponse(key=key)


@router.put("/agents/{agent_id}/jwks", summary="Replace an agent's JWKS", status_code=200)
async def update_agent_jwks(
    agent_id: AgentIdPath,
    body: JwksUpdateRequest,
    identity: Identity = get_current_identity(required_permissions=["agents:write"]),
    agent_svc: AgentService = Depends(get_agent_service),
) -> AgentResponse:
    """Update an agent's JWKS (public keys for JWT-bearer authentication).

    The JWKS must contain at least one Ed25519 public key and must not contain
    any private key material. This enables the agent to authenticate via
    JWT-bearer assertions signed with the corresponding private key.
    """
    view = await agent_svc.update_jwks(agent_id, jwks=body.jwks, identity=identity)
    return _agent_response(view)


@router.post(
    "/agents/{agent_id}:revoke-api-key",
    summary="Revoke an agent's API key",
    status_code=204,
)
async def revoke_agent_api_key(
    agent_id: AgentIdPath,
    identity: Identity = get_current_identity(required_permissions=["agents:write"]),
    auth_svc: AgentAuthService = Depends(get_agent_auth_service),
) -> Response:
    """Revoke an agent's API key without generating a new one."""
    await auth_svc.revoke_api_key(agent_id, identity=identity)
    return Response(status_code=204)


@router.get(
    "/agents/{agent_id}/api-key",
    operation_id="getAgentApiKeyInfo",
    summary="Get an agent's API key metadata",
)
async def get_agent_api_key_info(
    agent_id: AgentIdPath,
    identity: Identity = get_current_identity(required_permissions=["agents:read"]),
    auth_svc: AgentAuthService = Depends(get_agent_auth_service),
) -> ApiKeyInfoResponse | None:
    """Describe an agent's API key without revealing it.

    Returns the key record's `id`, `status` (`active`, or `revoked` once
    revoked), `created_at`, `rotated_at` and `created_by`. The plaintext key
    is never returned — it is shown once, by `:generate-api-key`. Metadata
    stays available after revocation; the body is `null` if the agent never
    had a key. Allowed for the agent's owner or an `org:admin`.
    """
    info = await auth_svc.get_api_key_info(agent_id, identity=identity)
    if info is None:
        return None
    return ApiKeyInfoResponse(
        id=info.id,
        status=info.status,
        created_at=info.created_at,
        rotated_at=info.rotated_at,
        created_by=info.created_by,
    )


@router.get(
    "/agents/{agent_id}/api-key/history",
    operation_id="getAgentApiKeyHistory",
    summary="Get an agent's API key history",
)
async def get_agent_api_key_history(
    agent_id: AgentIdPath,
    identity: Identity = get_current_identity(required_permissions=["agents:read"]),
    auth_svc: AgentAuthService = Depends(get_agent_auth_service),
) -> ApiKeyHistoryResponse:
    """List recent API key rotations and revocations for an agent.

    Each entry gives the audit `action`, its `reason` (key rotated or key
    revoked), the acting `actor_id`, and `occurred_at`. Drawn from the agent's
    50 most recent audit entries, newest first, so very old key events may
    not appear; it is not paginated. Allowed for the agent's owner or an
    `org:admin`.
    """
    entries = await auth_svc.get_api_key_history(agent_id, identity=identity)
    return ApiKeyHistoryResponse(
        data=[
            ApiKeyHistoryEntryResponse(
                id=e.id,
                action=e.action,
                reason=e.reason,
                actor_id=e.actor_id,
                occurred_at=e.occurred_at,
            )
            for e in entries
        ]
    )

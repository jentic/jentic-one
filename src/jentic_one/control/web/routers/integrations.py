"""Integration connect-session endpoints.

Error mapping is centralised: connect-session, vendor-registry, and
device-authorization upstream errors are translated to RFC 9457 problem
details by the handlers registered in ``control/web/app.py`` (see
``control/web/errors.py``) — routers here raise/propagate, never build
ad-hoc error ``JSONResponse`` bodies.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime
from typing import Annotated, Any, cast

import structlog
from fastapi import APIRouter, Body, Depends, Path, Query, Request, Response
from jentic.problem_details import BadRequest, Forbidden, TooManyRequests

from jentic_one.control.services.integrations.connect_session_service import (
    ApiTarget,
    AuthCodeConfirmResult,
    ConfirmChecks,
    ConfirmResult,
    ConfirmVariant,
    ConnectedConfirmResult,
    ConnectSessionService,
    DeviceAuthorizationConfirmResult,
    EditReview,
    ExistingCredentialConfirm,
    OwnClientConfirm,
    ReviewData,
    SecretConfirm,
    SessionAmend,
)
from jentic_one.control.services.integrations.edits import EditRequest, RuleAdd
from jentic_one.control.services.integrations.flow_handlers.manual import (
    ApiKeySecret,
    BasicSecret,
    BearerSecret,
)
from jentic_one.control.web.connect_binding import (
    mint_browser_binding,
    set_browser_binding_cookie,
)
from jentic_one.control.web.connect_limits import ROUTE_LIMITER_ATTR, connect_limiter
from jentic_one.control.web.deps import get_connect_session_service
from jentic_one.control.web.schemas.integrations import (
    AmendSessionRequest,
    AmendSessionResponse,
    ApiKeyConfirmSessionRequest,
    AuthCodeConfirmSessionResponse,
    BasicConfirmSessionRequest,
    BearerConfirmSessionRequest,
    ConfirmSessionRequest,
    ConfirmSessionResponse,
    ConnectedConfirmSessionResponse,
    ConnectOptionsResponse,
    ConnectSessionListResponse,
    ConnectSessionState,
    ConnectSessionSummaryResponse,
    DeviceAuthorizationConfirmSessionResponse,
    EditAgentRef,
    EditBindingRef,
    EditConfirmSessionRequest,
    EditConflict,
    EditConnectionRequest,
    EditConnectionResponse,
    EditCurrentAccess,
    EditResultAccess,
    EditRuleSetView,
    EditRulesRequest,
    EditRuleView,
    EditScopesRequest,
    ExistingCredentialConfirmSessionRequest,
    ExistingCredentialResponse,
    IntegrationsConnectRequest,
    IntegrationsConnectResponse,
    OAuthConfirmSessionRequest,
    OwnOAuthClientConfirmSessionRequest,
    ReviewAgentResponse,
    ReviewEditResponse,
    ReviewProvenanceResponse,
    ReviewSchemeResponse,
    ReviewScopeResponse,
    ReviewSessionResponse,
    SessionAgentBindingResponse,
    SessionApiReferenceResponse,
    SessionRevisionListResponse,
    SessionRevisionRef,
    SessionRevisionResponse,
    StatusResponse,
)
from jentic_one.control.web.schemas.permission_rules import PermissionRuleSchema
from jentic_one.shared.auth.grant_limits import NewGrantPolicy, default_grant_policy
from jentic_one.shared.auth.grant_policy import UNSET
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.context import Context
from jentic_one.shared.models import ActorType
from jentic_one.shared.resilience import RateLimiter
from jentic_one.shared.web import get_ctx, get_current_identity
from jentic_one.shared.web import openapi_examples as ex
from jentic_one.shared.web.openapi_responses import (
    conflict,
    not_found,
    too_many_requests,
    with_responses,
)

# The poll token is optional on the session routes: a human who owns the
# session's target agent (holding ``credentials:write`` and ``agents:write``)
# or holds ``org:admin`` may act without it. Every other caller needs it.
_POLL_TOKEN_DESCRIPTION = (
    "Opaque poll capability returned by :connect. Optional for the target "
    "agent's owner (with credentials:write and agents:write) and org:admin. "
    "Deliberately a query parameter: it rides the approval URL a human opens "
    "in a browser, where a header cannot be set. It is a short-lived, "
    "single-session capability, not a reusable credential, and it only "
    "scopes reads/actions on that one connect session."
)

_logger = structlog.get_logger(__name__)

router = APIRouter(tags=["Integrations"])


# ---------------------------------------------------------------------------
# Per-actor rate limit for the vendor-calling endpoints
# ---------------------------------------------------------------------------
#
# Policy and wiring live in ``control/web/connect_limits.py``: one per-actor
# bucket on the configured shared-state backend caps both endpoints.


def _get_connect_limiter(request: Request) -> RateLimiter:
    return connect_limiter(request.app, ROUTE_LIMITER_ATTR)


async def _enforce_connect_rate_limit(request: Request, identity: Identity) -> None:
    """Acquire from the shared per-actor bucket; raise 429 problem+json when exhausted.

    ``TooManyRequests`` routes through the same RFC 9457 problem-details
    handler chain as every other error on this router — the module
    docstring's "routers here raise/propagate, never build ad-hoc error
    ``JSONResponse`` bodies" invariant applies to the rate-limit path
    too.
    """
    limiter = _get_connect_limiter(request)
    outcome = await limiter.acquire(identity.sub)
    if outcome.allowed:
        return
    raise TooManyRequests(
        detail="Rate limit exceeded; slow down and retry after the indicated delay.",
        type="rate_limit_exceeded",
        instance=request.url.path,
        headers={**outcome.headers(), "Retry-After": str(outcome.retry_after_s)},
    )


# ---------------------------------------------------------------------------
# POST /integrations:connect — begin a connect session (agent or UI initiated)
# ---------------------------------------------------------------------------


@router.post(
    "/integrations:connect",
    status_code=201,
    summary="Start an integration connect session",
    response_model=IntegrationsConnectResponse,
    responses=with_responses(
        not_found("Unknown vendor or API, or API targets are not enabled"),
        conflict(
            "The API declares no supported scheme, its hosts cannot be pinned, the agent "
            "is inactive, or the agent's binding for the API is suspended"
        ),
        too_many_requests("Rate limit, open-session cap, or a recent rejection"),
    ),
)
async def integrations_connect(
    body: IntegrationsConnectRequest,
    request: Request,
    identity: Identity = get_current_identity(
        required_permissions=["credentials:connect", "credentials:write"]
    ),
    svc: ConnectSessionService = Depends(get_connect_session_service),
) -> IntegrationsConnectResponse:
    """Both entrypoints (agent + UI) use this endpoint.

    Agent callers: `agent_id` in the payload is refused (the caller *is*
    the agent — spoofing another agent's id is a permission-boundary
    violation). The caller's own identity is injected instead. UI / user
    callers: `agent_id` is optional and must name an agent the caller owns
    (`org:admin` may name any agent); any other id is refused with 400
    `connect_session_agent_not_found`, the same as an unknown agent. Naming
    an owned agent also takes `agents:write`, which confirming for it needs
    (403 `connect_session_confirmation_forbidden` otherwise), and an active
    agent (409 `connect_session_agent_inactive` otherwise). An agent whose
    binding to a credential covering the requested API is suspended gets
    409 `connect_session_binding_suspended`, and one whose binding has
    expired gets 409 `connect_session_binding_expired`: only the operator
    can resume or renew that binding, so a new connect for the same API is
    refused. When named, confirm creates the direct agent-credential
    binding + permission rules; when omitted, the credential connects
    unbound and an agent can be bound later through the credentials API.
    """
    await _enforce_connect_rate_limit(request, identity)

    if identity.actor_type == ActorType.AGENT:
        if body.agent_id is not None:
            raise Forbidden(
                detail="agent callers must not pass agent_id — the caller's identity is used",
                instance="/integrations:connect",
            )
        agent_id: str | None = identity.sub
    else:
        agent_id = body.agent_id or None

    created = await svc.create_session(
        vendor_key=body.vendor or "",
        api_target=(
            ApiTarget(vendor=body.api.vendor, name=body.api.name, version=body.api.version)
            if body.api is not None
            else None
        ),
        auth_type=body.auth_type,
        agent_id=agent_id,
        identity=identity,
        requested_scopes=body.requested_scopes,
        requested_permission_rules=[
            r.model_dump(exclude_none=True) for r in body.requested_permission_rules
        ],
        preferred_flow=body.preferred_flow,
        reason=body.reason,
        credential_name=body.name,
        oauth_app_registration_id=body.oauth_app_registration_id,
        requested_expires_in=body.requested_expires_in,
        requested_max_idle_period=body.requested_max_idle_period,
    )

    return IntegrationsConnectResponse(
        session_id=created.session_id,
        approval_url=created.approval_url,
        poll_token=created.poll_token,
        resolved_flow=created.resolved_flow,
        revision_id=created.revision_id,
    )


# ---------------------------------------------------------------------------
@router.get(
    "/integrations/{vendor}/{name}/{version}/connect-options",
    summary="How a connection to an API would be made",
    response_model=ConnectOptionsResponse,
    responses=with_responses(not_found("The registry holds no such API")),
)
async def integrations_connect_options(
    vendor: Annotated[
        str,
        Path(description="The API's vendor.", openapi_examples=ex.example("googleapis.com")),
    ],
    name: Annotated[str, Path(description="The API's name.", openapi_examples=ex.example("gmail"))],
    version: Annotated[
        str, Path(description="The API's version.", openapi_examples=ex.example("v1"))
    ],
    registration_id: Annotated[
        str | None,
        Query(
            description="Pin a shared OAuth app, as `oauth_app_registration_id` on `:connect`.",
            openapi_examples=ex.example(ex.OAUTH_APP_REGISTRATION_ID),
        ),
    ] = None,
    identity: Identity = get_current_identity(
        required_permissions=["credentials:connect", "credentials:write"]
    ),
    svc: ConnectSessionService = Depends(get_connect_session_service),
) -> ConnectOptionsResponse:
    """List the API's declared security schemes and how `:connect` would collect each.

    Resolved as `:connect` resolves an API target, so a scope marked
    `requestable` is one `requested_scopes` may name: for OAuth, the
    connecting app's scope catalog (the spec's other scopes are listed but
    not requestable); with no app, the spec's scopes. An API the registry
    doesn't hold is 404 `unknown_api`: import it first.
    """
    options = await svc.connect_options(
        ApiTarget(vendor=vendor, name=name, version=version), registration_id=registration_id
    )
    return ConnectOptionsResponse.model_validate(asdict(options))


def _scope_change(scopes: EditScopesRequest | None) -> dict[str, Any]:
    """An edit's scope change as :class:`EditRequest` fields."""
    if scopes is None:
        return {}
    return {
        "add_scopes": list(scopes.add),
        "remove_scopes": list(scopes.remove),
        "set_scopes": list(scopes.set_scopes) if scopes.set_scopes is not None else None,
        "scope_comments": dict(scopes.comments),
    }


# POST /integrations:edit-connection — begin an edit of an existing binding
# ---------------------------------------------------------------------------


@router.post(
    "/integrations:edit-connection",
    status_code=201,
    summary="Ask to change a credential binding",
    response_model=EditConnectionResponse,
    responses=with_responses(
        not_found("No binding the caller may edit for this credential"),
        conflict("The calling agent already has an open edit of this binding; amend it"),
        too_many_requests("Rate limit or open-session cap"),
    ),
)
async def integrations_edit_connection(
    body: EditConnectionRequest,
    request: Request,
    response: Response,
    identity: Identity = get_current_identity(
        required_permissions=["credentials:connect", "credentials:write"]
    ),
    svc: ConnectSessionService = Depends(get_connect_session_service),
    ctx: Context = Depends(get_ctx),
) -> EditConnectionResponse:
    """Open a connect session that edits an existing binding instead of creating one.

    The change (rules to add, remove or replace, and resuming a suspended
    binding) is resolved against the binding as it is now, and a human
    approves it on the review page; nothing changes until then. An agent
    edits its own binding and must omit `agent_id`; a human names the agent
    and must be its owner or an org admin. A change that is already in place
    is 422 `nothing_to_change`, and a rule id the binding does not hold is 422
    `unknown_rule`. A binding can have several open edits, each rebased as
    others land; an agent asking again while its own is open is 409
    `edit_open` with that session's `session_id`, to amend instead.
    """
    await _enforce_connect_rate_limit(request, identity)

    if identity.actor_type == ActorType.AGENT:
        if body.agent_id is not None:
            raise Forbidden(
                detail="agent callers must not pass agent_id — the caller's identity is used",
                instance="/integrations:edit-connection",
            )
        agent_id = identity.sub
    elif body.agent_id is None:
        raise BadRequest(
            detail="agent_id is required: name the agent whose binding to change",
            type="agent_id_required",
            instance="/integrations:edit-connection",
        )
    else:
        agent_id = body.agent_id

    rules = body.rules or EditRulesRequest()
    binding = mint_browser_binding(request)
    created = await svc.create_edit_session(
        credential_id=body.credential_id,
        agent_id=agent_id,
        identity=identity,
        request=EditRequest(
            add=[
                RuleAdd(rule=a.rule.model_dump(exclude_none=True), before=a.before)
                for a in rules.add
            ],
            remove=list(rules.remove),
            set_rules=(
                [r.model_dump(exclude_none=True) for r in rules.set_rules]
                if rules.set_rules is not None
                else None
            ),
            **_scope_change(body.scopes),
            resume=body.resume,
            reason=body.reason,
        ),
        apply=body.apply,
        browser_binding=binding.claim,
    )
    # An applied scope change that signs in by redirect finishes only in this
    # browser, like a confirm's.
    if isinstance(created.challenge, AuthCodeConfirmResult):
        set_browser_binding_cookie(
            response, request, ctx, binding, authorize_url=created.challenge.authorize_url
        )
    return EditConnectionResponse(
        session_id=created.session_id,
        approval_url=created.approval_url,
        poll_token=created.poll_token,
        revision_id=created.revision_id,
        resolved_flow=created.resolved_flow,
        status=("applied" if created.applied else "consenting" if created.challenge else "pending"),
        challenge=_confirm_response(created.challenge) if created.challenge else None,
    )


# ---------------------------------------------------------------------------
# GET /connect-sessions — console list
# ---------------------------------------------------------------------------


@router.get(
    "/connect-sessions",
    summary="List connect sessions",
)
async def list_connect_sessions(
    state: ConnectSessionState | None = Query(
        default=None,
        description="Filter by session state",
        openapi_examples=ex.example("polling"),
    ),
    vendor: str | None = Query(
        default=None,
        description="Filter by vendor registry key",
        openapi_examples=ex.example(ex.VENDOR_KEY),
    ),
    cursor: str | None = Query(
        default=None,
        description="Opaque cursor from a previous page's next_cursor; omit for the first page.",
        openapi_examples=ex.example(ex.CURSOR),
    ),
    limit: int = Query(
        default=50,
        ge=1,
        le=200,
        description="Maximum number of sessions to return (1-200, default 50).",
        openapi_examples=ex.example(25),
    ),
    identity: Identity = get_current_identity(
        required_permissions=["credentials:read", "owner:credentials:read"]
    ),
    svc: ConnectSessionService = Depends(get_connect_session_service),
) -> ConnectSessionListResponse:
    """List connect sessions with cursor-based pagination.

    Rows are slim summaries scoped to the caller (initiator-owned;
    ``org:admin`` sees all; a delegated agent holding
    ``owner:credentials:read`` also sees its owner's sessions). The
    ``poll_token`` capability is never included.
    """
    # A garbage cursor raises InvalidCursorError — mapped to 400 by the
    # surface's cursor_error_handler (see control/web/errors.py).
    page = await svc.list_all(
        cursor=cursor, limit=limit, state=state, vendor=vendor, identity=identity
    )
    return ConnectSessionListResponse(
        data=[
            ConnectSessionSummaryResponse(
                session_id=s.session_id,
                state=s.state,  # type: ignore[arg-type]
                vendor_key=s.vendor_key,
                vendor_display_name=s.vendor_display_name,
                agent_id=s.agent_id,
                requested_by_actor_id=s.requested_by_actor_id,
                reason=s.reason,
                connected_as=s.connected_as,
                error_code=s.error_code,
                created_at=s.created_at,
                credential_id=s.credential_id,
                intent=s.intent,  # type: ignore[arg-type]
            )
            for s in page.data
        ],
        has_more=page.has_more,
        next_cursor=page.next_cursor,
    )


# ---------------------------------------------------------------------------
# GET /connect-sessions/{id} — review-page data
# ---------------------------------------------------------------------------


@router.get(
    "/connect-sessions/{session_id}",
    summary="Get review data for a connect session",
    response_model=ReviewSessionResponse,
    responses=with_responses(conflict("The session's OAuth app changed; start a new session")),
)
async def get_connect_session(
    session_id: Annotated[
        str,
        Path(
            description="ID of the connect session.",
            openapi_examples=ex.example(ex.CONNECT_SESSION_ID),
        ),
    ],
    poll_token: str | None = Query(
        default=None,
        description=_POLL_TOKEN_DESCRIPTION,
        openapi_examples=ex.example(ex.OPAQUE_TOKEN),
    ),
    identity: Identity = get_current_identity(required_permissions=["credentials:write"]),
    svc: ConnectSessionService = Depends(get_connect_session_service),
) -> ReviewSessionResponse:
    """Data the review page needs: vendor display name, resolved flow, the
    scope catalog flagged with default/requested, current state, reason.

    Gated by the session's ``poll_token`` capability (rides the approval
    URL / the ``:connect`` response), or by being the target agent's owner
    or ``org:admin`` — ``credentials:write`` alone must not read arbitrary
    sessions' review data. Missing session, token mismatch and a caller who
    is neither all surface as 403, matching ``/status`` (no session-id
    enumeration oracle).
    """
    data = await svc.get_review_data(session_id, poll_token=poll_token, identity=identity)
    return _review_response(data)


def _review_response(data: ReviewData) -> ReviewSessionResponse:
    return ReviewSessionResponse(
        session_id=data.session_id,
        state=data.state,
        vendor_key=data.vendor_key,
        vendor_display_name=data.vendor_display_name,
        resolved_flow=data.resolved_flow,
        reason=data.reason,
        requested_by_actor_id=data.requested_by_actor_id,
        scopes=[
            ReviewScopeResponse(
                name=s.name,
                classification=s.classification,  # type: ignore[arg-type]
                default=s.default,
                requested=s.requested,
                description=s.description,
            )
            for s in data.scopes
        ],
        # Re-validate through ``PermissionRuleSchema`` on the way out so the
        # response contract stays honest even if the stored JSON is ever
        # hand-edited or migrated from an older shape.
        requested_permission_rules=[
            PermissionRuleSchema.model_validate(r) for r in data.requested_permission_rules
        ],
        revision=(
            SessionRevisionRef(id=data.revision_id, number=data.revision_number)
            if data.revision_id is not None and data.revision_number is not None
            else None
        ),
        last_rejected_at=data.last_rejected_at,
        stale=data.stale,
        api_reference=SessionApiReferenceResponse(
            vendor=data.api_vendor,
            name=data.api_name,
            version=data.api_version,
        ),
        target_kind=data.target_kind,  # type: ignore[arg-type]
        requested_scopes=data.requested_scopes,
        requested_expires_in=data.requested_expires_in,
        requested_max_idle_period=data.requested_max_idle_period,
        provenance=(
            ReviewProvenanceResponse(
                origin=data.provenance.origin,
                catalog_api_id=data.provenance.catalog_api_id,
                submitted_by=data.provenance.submitted_by,
                source_url=data.provenance.source_url,
                revision_id=data.provenance.revision_id,
            )
            if data.provenance is not None
            else None
        ),
        agent=(
            ReviewAgentResponse(
                agent_id=data.agent.agent_id,
                name=data.agent.name,
                owner_id=data.agent.owner_id,
                status=data.agent.status,
            )
            if data.agent is not None
            else None
        ),
        scheme=(
            ReviewSchemeResponse(
                type=data.scheme.type,  # type: ignore[arg-type]
                location=data.scheme.location,
                field_name=data.scheme.field_name,
                authorization_url=data.scheme.authorization_url,
                token_url=data.scheme.token_url,
            )
            if data.scheme is not None
            else None
        ),
        pinned_hosts=data.pinned_hosts,
        digest=data.digest,
        can_confirm=data.can_confirm,
        existing_credentials=[
            ExistingCredentialResponse(
                credential_id=c.credential_id,
                name=c.name,
                type=c.type,
                granted_scopes=c.granted_scopes,
                missing_scopes=c.missing_scopes,
                other_bound_agents=[
                    EditAgentRef(agent_id=a.agent_id, name=a.name) for a in c.other_bound_agents
                ],
                other_bound_agents_truncated=c.other_bound_agents_truncated,
                can_bind=c.can_bind,
                needs_vendor_consent=c.needs_vendor_consent,
                agent_binding=(
                    SessionAgentBindingResponse(
                        expires_at=c.agent_binding.expires_at,
                        max_idle_period=c.agent_binding.max_idle_period,
                        max_quota=c.agent_binding.max_quota,
                        quota_remaining=c.agent_binding.quota_remaining,
                        suspended=c.agent_binding.suspended,
                        expired=c.agent_binding.ended,
                    )
                    if c.agent_binding is not None
                    else None
                ),
            )
            for c in data.existing_credentials
        ],
        edit=_edit_response(data.edit) if data.edit is not None else None,
    )


def _edit_response(edit: EditReview) -> ReviewEditResponse:
    current = edit.current
    rule_set = current.get("rule_set")
    return ReviewEditResponse(
        binding=EditBindingRef(
            agent_id=edit.agent_id,
            credential_id=edit.credential_id,
            credential_name=edit.credential_name,
        ),
        revision=SessionRevisionRef(id=edit.revision_id, number=edit.revision_number),
        current=EditCurrentAccess(
            rules=[EditRuleView.model_validate(r) for r in current["rules"]],
            rule_set=EditRuleSetView.model_validate(rule_set) if rule_set is not None else None,
            suspended=current["suspended"],
            granted_scopes=current.get("granted_scopes"),
        ),
        result=EditResultAccess.model_validate(edit.result),
        widens_access=edit.widens_access,
        needs_vendor_consent=edit.needs_vendor_consent,
        conflicts=[EditConflict.model_validate(c) for c in edit.conflicts],
        other_bound_agents=[
            EditAgentRef(agent_id=a.agent_id, name=a.name) for a in edit.other_bound_agents
        ],
        other_bound_agents_truncated=edit.other_bound_agents_truncated,
    )


@router.get(
    "/connect-sessions/{session_id}/revisions",
    summary="List a connect session's revisions",
    response_model=SessionRevisionListResponse,
)
async def list_connect_session_revisions(
    session_id: Annotated[
        str,
        Path(
            description="ID of the connect session.",
            openapi_examples=ex.example(ex.CONNECT_SESSION_ID),
        ),
    ],
    poll_token: str | None = Query(
        default=None,
        description=_POLL_TOKEN_DESCRIPTION,
        openapi_examples=ex.example(ex.OPAQUE_TOKEN),
    ),
    cursor: str | None = Query(
        default=None,
        description="Opaque cursor from a previous page's `next_cursor`.",
        openapi_examples=ex.example(ex.CURSOR),
    ),
    limit: int = Query(
        default=50,
        ge=1,
        le=200,
        description="Maximum number of revisions to return (1-200, default 50).",
        openapi_examples=ex.example(25),
    ),
    identity: Identity = get_current_identity(required_permissions=["credentials:write"]),
    svc: ConnectSessionService = Depends(get_connect_session_service),
) -> SessionRevisionListResponse:
    """One page of what the session has asked for, oldest first.

    The review shows the current revision against today's access; this is the
    history behind it, one entry per ask and amend. Gated like the review
    read, and bounded like the session list.
    """
    revisions, has_more, next_cursor = await svc.list_revisions(
        session_id, poll_token=poll_token, identity=identity, limit=limit, cursor=cursor
    )
    return SessionRevisionListResponse(
        limit=limit,
        has_more=has_more,
        next_cursor=next_cursor,
        data=[
            SessionRevisionResponse(
                id=r.id,
                number=r.number,
                created_by=r.created_by,
                created_at=r.created_at,
                proposal=dict(r.proposal),
                result=dict(r.result),
            )
            for r in revisions
        ],
    )


# ---------------------------------------------------------------------------
# POST /connect-sessions/{id}:confirm
# ---------------------------------------------------------------------------


@router.post(
    "/connect-sessions/{session_id}:confirm",
    summary="Confirm a connect session",
    response_model=ConfirmSessionResponse,
    responses=with_responses(
        not_found(),
        too_many_requests("Rate limit"),
        conflict(
            "Session not awaiting confirmation, its OAuth app, scheme or hosts changed, "
            "the review is stale, or the agent's binding for the API is suspended"
        ),
    ),
)
async def confirm_connect_session(
    session_id: Annotated[
        str,
        Path(
            description="ID of the connect session.",
            openapi_examples=ex.example(ex.CONNECT_SESSION_ID),
        ),
    ],
    request: Request,
    response: Response,
    body: Annotated[
        ConfirmSessionRequest,
        Body(
            description=(
                "How to complete the session, selected by `kind`. A body without `kind` "
                "is the `oauth` variant."
            )
        ),
    ],
    poll_token: str | None = Query(
        default=None,
        description=_POLL_TOKEN_DESCRIPTION,
        openapi_examples=ex.example(ex.OPAQUE_TOKEN),
    ),
    identity: Identity = get_current_identity(required_permissions=["credentials:write"]),
    svc: ConnectSessionService = Depends(get_connect_session_service),
    ctx: Context = Depends(get_ctx),
) -> ConfirmSessionResponse:
    """Called by the review page after the human confirms selections.

    The body's ``kind`` picks the variant (no ``kind`` is the OAuth
    variant): OAuth scopes, a secret for a ``manual_*`` session
    (``api_key`` / ``bearer`` / ``basic``), the approver's own OAuth client
    for an ``awaiting_app`` session, or a credential the approver already
    holds (``existing_credential``), or an edit session's
    final rules (``edit``, naming the reviewed ``revision_id``). Secrets are write-only:
    they never appear in a response, audit entry or log.

    Shares the ``:connect`` per-actor rate bucket — this is the endpoint
    that actually fires the vendor's device-authorization call, and a
    failed ``begin`` leaves the session retryable, so it must not be
    free to hammer during a vendor incident. Gated like the review read
    (``poll_token`` or owner / ``org:admin``; 403 otherwise). An agent
    whose binding to a credential covering the session's API is suspended
    or expired (including one picked at confirm) is refused with 409
    ``connect_session_binding_suspended`` or
    ``connect_session_binding_expired``.

    A response carrying an ``authorize_url`` also sets a short-lived
    ``HttpOnly`` cookie scoped to the OAuth callback path: the vendor
    sign-in completes only in the approver's browser that called this
    endpoint, whoever opened the session.
    """
    await _enforce_connect_rate_limit(request, identity)
    binding = mint_browser_binding(request)

    result: ConfirmResult
    policy = None if isinstance(body, EditConfirmSessionRequest) else _new_policy(body, ctx)
    if isinstance(body, EditConfirmSessionRequest):
        result = await svc.confirm_edit(
            session_id,
            poll_token=poll_token,
            identity=identity,
            revision_id=body.revision_id,
            permission_rules=[r.model_dump(exclude_none=True) for r in body.permission_rules],
            resume=body.resume,
            confirmed_scopes=body.confirmed_scopes,
            resolve_conflicts=body.resolve_conflicts,
            browser_binding=binding.claim,
        )
    elif isinstance(body, OAuthConfirmSessionRequest):
        result = await svc.confirm(
            session_id,
            poll_token=poll_token,
            confirmed_scopes=body.confirmed_scopes,
            permission_rules=[r.model_dump() for r in body.permission_rules],
            agent_id=body.agent_id,
            identity=identity,
            expected_agent_id=body.expected_agent_id,
            digest=body.digest,
            revision_id=body.revision_id,
            browser_binding=binding.claim,
            expires_at=policy.expires_at if policy else None,
            renewal_period=policy.renewal_period if policy else None,
            max_idle_period=policy.max_idle_period if policy else None,
            idle_warning=body.idle_warning,
            after_expiry=body.after_expiry.value,
            max_quota=policy.max_quota if policy else None,
        )
    else:
        assert policy is not None
        result = await svc.confirm_variant(
            session_id,
            poll_token=poll_token,
            variant=_to_variant(body, policy),
            identity=identity,
            browser_binding=binding.claim,
        )
    if isinstance(result, AuthCodeConfirmResult):
        set_browser_binding_cookie(
            response, request, ctx, binding, authorize_url=result.authorize_url
        )

    return _confirm_response(result)


def _confirm_response(result: ConfirmResult) -> ConfirmSessionResponse:
    """A confirm's outcome on the wire: the vendor step to run, or the connected credential."""
    if isinstance(result, DeviceAuthorizationConfirmResult):
        return DeviceAuthorizationConfirmSessionResponse(
            user_code=result.user_code,
            verification_uri=result.verification_uri,
            verification_uri_complete=result.verification_uri_complete,
            poll_interval_seconds=result.poll_interval_seconds,
        )
    if isinstance(result, AuthCodeConfirmResult):
        return AuthCodeConfirmSessionResponse(authorize_url=result.authorize_url)
    assert isinstance(result, ConnectedConfirmResult)
    return ConnectedConfirmSessionResponse(credential_id=result.credential_id)


def _new_policy(
    body: OAuthConfirmSessionRequest
    | ApiKeyConfirmSessionRequest
    | BearerConfirmSessionRequest
    | BasicConfirmSessionRequest
    | OwnOAuthClientConfirmSessionRequest
    | ExistingCredentialConfirmSessionRequest,
    ctx: Context,
) -> NewGrantPolicy:
    """The new binding's policy: the org's default when the body sets none.

    The maximums are enforced where an agent is bound (the service), not here: a
    confirm that binds no agent has no grant to limit.
    """
    fields = body.model_fields_set
    return default_grant_policy(
        ctx.config.grant_expiry,
        now=datetime.now(UTC),
        expires_at=body.expires_at if "expires_at" in fields else UNSET,
        expires_in=cast(int, body.expires_in) if "expires_in" in fields else UNSET,
        renewal_period=body.renewal_period if "renewal_period" in fields else UNSET,
        max_idle_period=body.max_idle_period if "max_idle_period" in fields else UNSET,
        max_quota=body.max_quota if "max_quota" in fields else UNSET,
    )


def _to_variant(
    body: ApiKeyConfirmSessionRequest
    | BearerConfirmSessionRequest
    | BasicConfirmSessionRequest
    | OwnOAuthClientConfirmSessionRequest
    | ExistingCredentialConfirmSessionRequest,
    policy: NewGrantPolicy,
) -> ConfirmVariant:
    checks = ConfirmChecks(
        permission_rules=[r.model_dump() for r in body.permission_rules],
        expected_agent_id=body.expected_agent_id,
        digest=body.digest,
        agent_id=body.agent_id,
        revision_id=body.revision_id,
        expires_at=policy.expires_at,
        renewal_period=policy.renewal_period,
        max_idle_period=policy.max_idle_period,
        idle_warning=body.idle_warning,
        after_expiry=body.after_expiry.value,
        max_quota=policy.max_quota,
    )
    if isinstance(body, ApiKeyConfirmSessionRequest):
        return SecretConfirm(kind=body.kind, secret=ApiKeySecret(key=body.key), checks=checks)
    if isinstance(body, BearerConfirmSessionRequest):
        return SecretConfirm(kind=body.kind, secret=BearerSecret(token=body.token), checks=checks)
    if isinstance(body, BasicConfirmSessionRequest):
        return SecretConfirm(
            kind=body.kind,
            secret=BasicSecret(username=body.username, password=body.password),
            checks=checks,
        )
    if isinstance(body, OwnOAuthClientConfirmSessionRequest):
        return OwnClientConfirm(
            client_id=body.client_id,
            client_secret=body.client_secret,
            authorize_url=body.authorize_url,
            token_url=body.token_url,
            confirmed_scopes=body.confirmed_scopes,
            checks=checks,
        )
    return ExistingCredentialConfirm(credential_id=body.credential_id, checks=checks)


# ---------------------------------------------------------------------------
# POST /connect-sessions/{id}:amend
# ---------------------------------------------------------------------------


@router.post(
    "/connect-sessions/{session_id}:amend",
    summary="Amend an open connect session's request",
    response_model=AmendSessionResponse,
    responses=with_responses(
        not_found(),
        conflict(
            "The session is closed (`session_closed`), holds every revision it may "
            "(`too_many_revisions`), moved since it was read (`revision_changed`), or the "
            "agent already has an open request for this target (`connect_open`)"
        ),
        too_many_requests("Rate limit"),
    ),
)
async def amend_connect_session(
    session_id: Annotated[
        str,
        Path(
            description="ID of the connect session.",
            openapi_examples=ex.example(ex.CONNECT_SESSION_ID),
        ),
    ],
    body: AmendSessionRequest,
    request: Request,
    identity: Identity = get_current_identity(
        required_permissions=["credentials:connect", "credentials:write"]
    ),
    svc: ConnectSessionService = Depends(get_connect_session_service),
) -> AmendSessionResponse:
    """Change what an open session asks for; the reviewer sees the new revision.

    The session's initiator, or a human who may confirm it (a reviewer
    editing the request; the revision records who made it), while it is open
    (not yet confirmed or ended); a closed session is 409 `session_closed`.
    The fields sent replace those parts of the ask and the rest stay. Edit sessions take `rules` and
    `resume`, relative to the binding as it was when the edit opened; create
    sessions take `requested_permission_rules` and `requested_scopes`, which
    replace the ask outright; both take `reason`. The session id, approval
    URL and poll token stay the same, and any confirm must name the new
    `revision_id`.
    """
    await _enforce_connect_rate_limit(request, identity)
    fields = frozenset(body.model_fields_set)
    rules = body.rules
    amended = await svc.amend_session(
        session_id,
        identity=identity,
        amend=SessionAmend(
            fields=fields,
            rules=(
                EditRequest(
                    add=[
                        RuleAdd(rule=a.rule.model_dump(exclude_none=True), before=a.before)
                        for a in rules.add
                    ],
                    remove=list(rules.remove),
                    set_rules=(
                        [r.model_dump(exclude_none=True) for r in rules.set_rules]
                        if rules.set_rules is not None
                        else None
                    ),
                )
                if rules is not None
                else None
            ),
            resume=bool(body.resume),
            reason=body.reason,
            requested_permission_rules=(
                [r.model_dump(exclude_none=True) for r in body.requested_permission_rules]
                if body.requested_permission_rules is not None
                else None
            ),
            requested_scopes=body.requested_scopes,
            scopes=EditRequest(**_scope_change(body.scopes)) if body.scopes is not None else None,
        ),
    )
    return AmendSessionResponse(
        session_id=amended.session_id,
        revision_id=amended.revision_id,
        revision_number=amended.revision_number,
    )


# ---------------------------------------------------------------------------
# GET /connect-sessions/{id}/status
# ---------------------------------------------------------------------------


@router.get(
    "/connect-sessions/{session_id}/status",
    summary="Poll a connect session's status",
    response_model=StatusResponse,
)
async def poll_connect_session_status(
    session_id: Annotated[
        str,
        Path(
            description="ID of the connect session.",
            openapi_examples=ex.example(ex.CONNECT_SESSION_ID),
        ),
    ],
    poll_token: str | None = Query(
        default=None,
        description=_POLL_TOKEN_DESCRIPTION,
        openapi_examples=ex.example(ex.OPAQUE_TOKEN),
    ),
    # Auth is intentionally lightweight: caller must be authenticated with a
    # credential-touching permission, but the poll_token (or being the agent's
    # owner / org:admin) is the real capability that scopes the response — an
    # agent given the token by :connect can poll without full session-read auth.
    identity: Identity = get_current_identity(
        required_permissions=["credentials:connect", "credentials:write"]
    ),
    svc: ConnectSessionService = Depends(get_connect_session_service),
) -> StatusResponse:
    """Poll the lifecycle status of a connect session.

    Returns the session's current ``status`` and, once it has connected, the
    resulting ``credential_id``, the account it ``connected_as``, and the
    ``bound_scopes``; a failed session carries an ``error_code``. Agents and the
    SPA poll this after ``:connect`` until the status is terminal.

    Auth is intentionally lightweight: the caller must be authenticated with
    ``credentials:connect`` or ``credentials:write``, but the real capability
    that scopes the response is the session's ``poll_token`` (or being the
    target agent's owner / ``org:admin``). An agent handed the token by
    ``:connect`` can poll without full session-read rights. A missing session,
    a ``poll_token`` mismatch, and a caller who is neither all answer a uniform
    403, so the endpoint is not a session-id enumeration oracle.
    """
    # ``get_status`` uniformly raises ``InvalidPollTokenError`` (→ 403 via
    # the registered handler) for "session missing", "poll_token mismatch"
    # and "not the owner / admin" — the uniform 403 is what closes the
    # session-id enumeration oracle; a 404 branch would reintroduce the split.
    result = await svc.get_status(session_id, poll_token=poll_token, identity=identity)
    return StatusResponse(
        status=result.status,  # type: ignore[arg-type]
        connected_as=result.connected_as,
        credential_id=result.credential_id,
        bound_scopes=result.bound_scopes,
        error_code=result.error_code,
        stale=result.stale,
    )


# ---------------------------------------------------------------------------
# POST /connect-sessions/{id}:cancel — user aborts before terminal
# ---------------------------------------------------------------------------


@router.post(
    "/connect-sessions/{session_id}:rebase",
    summary="Resolve an open edit against the binding as it is now",
    response_model=AmendSessionResponse,
    responses=with_responses(
        not_found(),
        conflict(
            "The session is closed (`session_closed`), or holds every revision it may, so it "
            "cannot be brought up to date (`too_many_revisions`)"
        ),
        too_many_requests("Rate limit"),
    ),
)
async def rebase_connect_session(
    session_id: Annotated[
        str,
        Path(
            description="ID of the connect session.",
            openapi_examples=ex.example(ex.CONNECT_SESSION_ID),
        ),
    ],
    request: Request,
    poll_token: str | None = Query(
        default=None,
        description=_POLL_TOKEN_DESCRIPTION,
        openapi_examples=ex.example(ex.OPAQUE_TOKEN),
    ),
    identity: Identity = get_current_identity(
        required_permissions=["credentials:connect", "credentials:write"]
    ),
    svc: ConnectSessionService = Depends(get_connect_session_service),
) -> AmendSessionResponse:
    """Bring an open edit up to date with its binding, as a new revision.

    What a reader asks for when the review or the status reports the session
    `stale`: the ask is re-resolved against the binding as it is now, and any
    part of it the binding no longer fits comes back as a conflict on that
    revision. Reads never do this themselves, so a GET appends nothing.

    Idempotent: a session already current answers with the revision it
    already had. Its initiator, or a human who may confirm it, as an amend
    takes; a closed session is 409 `session_closed`.
    """
    await _enforce_connect_rate_limit(request, identity)
    rebased = await svc.rebase_session(session_id, poll_token=poll_token, identity=identity)
    return AmendSessionResponse(
        session_id=rebased.session_id,
        revision_id=rebased.revision_id,
        revision_number=rebased.revision_number,
    )


@router.post(
    "/connect-sessions/{session_id}:cancel",
    status_code=204,
    summary="Cancel an in-flight connect session",
    response_model=None,
)
async def cancel_connect_session(
    session_id: Annotated[
        str,
        Path(
            description="ID of the connect session.",
            openapi_examples=ex.example(ex.CONNECT_SESSION_ID),
        ),
    ],
    poll_token: str | None = Query(
        default=None,
        description=_POLL_TOKEN_DESCRIPTION,
        openapi_examples=ex.example(ex.OPAQUE_TOKEN),
    ),
    identity: Identity = get_current_identity(
        required_permissions=["credentials:connect", "credentials:write"]
    ),
    svc: ConnectSessionService = Depends(get_connect_session_service),
) -> Response:
    """Terminate a still-active session at the user's request.

    Gated like ``/status`` — the ``poll_token`` the SPA already holds, or
    the target agent's owner / ``org:admin`` without it. The audit entry
    for the cancel names the caller, with the session's initiator alongside.

    A still-existing but already-terminal session is a 204 no-op — a
    "Cancel" click racing the poll scanner doesn't error. A session
    that has already been cascade-deleted (unhappy-terminal path in
    ``_mark_terminal``) surfaces as 403, matching ``/status`` — the
    caller can't distinguish "gone" from "your poll_token is wrong",
    which is the enumeration-oracle guard. The SPA's cancel-on-unmount
    is fire-and-forget and ``.catch``es the 403, so this doesn't leak
    into the UX.
    """
    await svc.cancel_session(session_id, poll_token=poll_token, identity=identity)
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# POST /connect-sessions/{id}:reject — the approver turns the request down
# ---------------------------------------------------------------------------


@router.post(
    "/connect-sessions/{session_id}:reject",
    status_code=204,
    summary="Reject an agent's connect request",
    response_model=None,
)
async def reject_connect_session(
    session_id: Annotated[
        str,
        Path(
            description="ID of the connect session.",
            openapi_examples=ex.example(ex.CONNECT_SESSION_ID),
        ),
    ],
    identity: Identity = get_current_identity(required_permissions=["credentials:write"]),
    svc: ConnectSessionService = Depends(get_connect_session_service),
) -> Response:
    """End the session as rejected — the approve dialog's explicit Reject.

    Only the target agent's owner (holding ``credentials:write`` and
    ``agents:write``) or ``org:admin``; there is no poll-token path and an
    agent can never reject. Everyone else gets the uniform 403. The agent's
    ``/status`` then reports ``failed`` with ``error_code: rejected``. With a
    rejection cooldown set (off by default), its repeat ``:connect`` for the
    same target answers 429 ``recently_rejected`` until it lapses. Closing the dialog
    without rejecting makes no call; an unmount cancel stays ``cancelled``.
    """
    await svc.reject_session(session_id, identity=identity)
    return Response(status_code=204)

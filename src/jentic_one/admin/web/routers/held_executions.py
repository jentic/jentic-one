"""Held executions router — follow, decide, withdraw, explain and collect held calls.

A held execution is a call a require-approval rule parked for a human. The
routes take no ``jobs:*`` permission: who may see one is the service's
visibility rule (the filing agent, the agent's owner, or ``org:admin``), who
may decide one is that same rule minus every agent caller, and who may
withdraw or explain one is the agent that filed it. Jobs are how a held call runs, never
part of this surface: every read goes through the held execution itself.
"""

from __future__ import annotations

from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from fastapi.responses import JSONResponse

from jentic_one.admin.services.held_execution_service import HeldExecutionService
from jentic_one.admin.services.schemas.held_executions import (
    DecideInput,
    HeldExecutionDetailView,
    HeldExecutionView,
)
from jentic_one.admin.web.deps import get_held_execution_service
from jentic_one.admin.web.schemas.held_executions import (
    DecideHeldExecutionRequest,
    ExplainHeldExecutionRequest,
    GrantRenewalRequest,
    HeldExecutionDetailResponse,
    HeldExecutionLinksResponse,
    HeldExecutionListResponse,
    HeldExecutionResponse,
    HeldExecutionResultResponse,
    HeldRequestResponse,
)
from jentic_one.shared.auth.grant_policy import UNSET
from jentic_one.shared.auth.grant_renewal import GrantRenewalPolicy
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.jobs.hold import PROBLEM_CONTENT_TYPE, review_page_path
from jentic_one.shared.models.held_executions import HeldExecutionState
from jentic_one.shared.models.jobs import JobStatus
from jentic_one.shared.web import get_current_identity
from jentic_one.shared.web import openapi_examples as ex
from jentic_one.shared.web.links import build_link
from jentic_one.shared.web.openapi_responses import (
    HELD_EXECUTION_PROBLEM_CONTENT,
    conflict,
    gone,
    not_found,
    with_responses,
)

router = APIRouter()

_HeldExecutionId = Annotated[
    str,
    Path(
        description="ID of the held execution.", openapi_examples=ex.example(ex.HELD_EXECUTION_ID)
    ),
]

#: Execution statuses with a result to collect.
_FINISHED = frozenset({JobStatus.COMPLETED.value, JobStatus.FAILED.value})


def _fields(view: HeldExecutionView, request: Request, identity: Identity) -> dict[str, object]:
    base = f"/executions/holds/{view.id}"
    return {
        **view.model_dump(exclude={"job_id"}),
        # The review page is served under /app beside this API, on the same origin.
        "review_url": build_link(request, review_page_path(view.id)),
        "links": HeldExecutionLinksResponse(
            self_link=build_link(request, base),
            result=(
                build_link(request, f"{base}/result")
                if view.execution_status in _FINISHED
                else None
            ),
            withdraw=(
                build_link(request, f"{base}:withdraw")
                if view.state == HeldExecutionState.PENDING.value
                else None
            ),
            # Only the agent that filed the call may explain it, once.
            explain=(
                build_link(request, f"{base}:explain")
                if view.state == HeldExecutionState.PENDING.value
                and view.agent_reason is None
                and identity.sub == view.agent_id
                else None
            ),
            execution=(
                build_link(request, f"/executions/{view.execution_id}")
                if view.execution_id
                else None
            ),
        ),
    }


def _renewal_policy(renewal: GrantRenewalRequest) -> GrantRenewalPolicy:
    """The overrides applied after ``:renew``: the fields sent, read as PATCH reads them.

    A field left out stays as the renewal left it (``idle_warning`` and
    ``after_expiry`` sent as null too), so an empty renewal is a plain ``:renew``.
    """
    sent = renewal.model_fields_set
    return GrantRenewalPolicy(
        expires_at=renewal.expires_at if "expires_at" in sent else UNSET,
        max_idle_period=renewal.max_idle_period if "max_idle_period" in sent else UNSET,
        idle_warning=renewal.idle_warning if renewal.idle_warning is not None else UNSET,
        max_quota=renewal.max_quota if "max_quota" in sent else UNSET,
        after_expiry=renewal.after_expiry if renewal.after_expiry is not None else UNSET,
    )


def _response(
    view: HeldExecutionView, request: Request, identity: Identity
) -> HeldExecutionResponse:
    """Project a held execution view to its API response."""
    return HeldExecutionResponse.model_validate(_fields(view, request, identity))


def _detail_response(
    view: HeldExecutionDetailView, request: Request, identity: Identity
) -> HeldExecutionDetailResponse:
    """Project a held execution detail view to its API response."""
    held = view.request
    return HeldExecutionDetailResponse.model_validate(
        {
            **_fields(view, request, identity),
            "agent_name": view.agent_name,
            "agent_owner_id": view.agent_owner_id,
            "request": (
                HeldRequestResponse.model_validate(held.model_dump()) if held is not None else None
            ),
        }
    )


@router.get("/executions/holds", summary="List held executions")
async def list_held_executions(
    request: Request,
    identity: Identity = get_current_identity(),
    svc: HeldExecutionService = Depends(get_held_execution_service),
    state: HeldExecutionState | None = Query(
        default=None,
        description="Only return held executions in this decision state, e.g. `pending`.",
        openapi_examples=ex.example("pending"),
    ),
    agent_id: str | None = Query(
        default=None,
        description="Only return held executions filed by this agent.",
        openapi_examples=ex.example(ex.AGENT_ID),
    ),
    cursor: str | None = Query(
        default=None,
        description="Opaque cursor from a previous page's `next_cursor`; omit for the first page.",
        openapi_examples=ex.example(ex.CURSOR),
    ),
    limit: int = Query(
        default=25,
        ge=1,
        le=100,
        description="Maximum number of held executions to return (1-100, default 25).",
        openapi_examples=ex.example(25),
    ),
) -> HeldExecutionListResponse:
    """List the held executions the caller may see, newest first.

    ``org:admin`` sees every one; a user sees those filed by agents they own;
    an agent sees its own. Filter by ``state`` (e.g. ``pending``) or ``agent_id``.
    """
    page = await svc.list_all(
        identity=identity, state=state, agent_id=agent_id, cursor=cursor, limit=limit
    )
    return HeldExecutionListResponse(
        data=[_response(v, request, identity) for v in page.data],
        has_more=page.has_more,
        next_cursor=page.next_cursor,
    )


@router.get(
    "/executions/holds/{held_execution_id}",
    summary="Get a held execution",
    responses=with_responses(not_found()),
)
async def get_held_execution(
    held_execution_id: _HeldExecutionId,
    request: Request,
    identity: Identity = get_current_identity(),
    svc: HeldExecutionService = Depends(get_held_execution_service),
) -> HeldExecutionDetailResponse:
    """One held execution: its decision, where the call stands, and the held request.

    ``execution_status`` follows the call from ``held`` to its outcome; once it
    has finished, ``_links.result`` returns that outcome. A held execution
    outside the caller's visibility answers ``404``.
    """
    view = await svc.get(held_execution_id, identity=identity)
    return _detail_response(view, request, identity)


#: The result is one of two bodies, chosen by whether the call ran, so the
#: ``200`` declares both media types: the execution document for a call that
#: ran, and the RFC 9457 body for one that never did.
_RESULT_200: Final[dict[int | str, dict[str, Any]]] = {
    200: {
        "description": (
            "The finished call's outcome, in one of two bodies.\n\n"
            "- **The call ran** (approved and released): the execution document as "
            "`application/json` — `execution_id`, `status`, `http_status`, `duration_ms` and, "
            "when the upstream returned a body, `body_b64` (base64; the upstream payload is "
            "never inlined as JSON).\n"
            "- **The call never ran** (denied, its approval window lapsed, or its approved "
            "run interrupted): the `application/problem+json` body explaining why, with "
            "`type` `approval_denied`, `approval_expired`, `approval_required` or "
            "`approval_resume_failed`, plus `error_origin`. The first three of those carry a "
            "`held_execution` object (`id`, `state`); `approval_required` names no held row, "
            "so it has none — read `held_execution` only when it is present. The HTTP status "
            "stays `200`; the problem's own `status` member (403, or 409 for an interrupted "
            "approved run) says why.\n\n"
            "Decide which arm arrived from the response `Content-Type`."
        ),
        "model": HeldExecutionResultResponse,
        "content": {PROBLEM_CONTENT_TYPE: HELD_EXECUTION_PROBLEM_CONTENT},
    }
}


@router.get(
    "/executions/holds/{held_execution_id}/result",
    summary="Get a held execution's result",
    responses=with_responses(
        not_found(),
        conflict(),
        gone(
            "The hold ran, but its recorded result is past the retention window and has been "
            "discarded. The outcome is unrecoverable: do not retry, and do not treat this as "
            "the call having failed."
        ),
        _RESULT_200,
    ),
)
async def get_held_execution_result(
    held_execution_id: _HeldExecutionId,
    identity: Identity = get_current_identity(),
    svc: HeldExecutionService = Depends(get_held_execution_service),
) -> Response:
    """The finished call's outcome: the upstream response, or why it never ran.

    A call that ran returns its execution document — ``execution_id``,
    ``status``, ``http_status``, ``duration_ms`` and the upstream body as
    ``body_b64`` — as JSON. A call that never ran (denied, expired, or refused
    at run time) returns the ``application/problem+json`` body explaining why.
    Before the call has finished this answers ``409``; past its retention
    window, ``410``.
    """
    view = await svc.get_result(held_execution_id, identity=identity)
    if view.content_type == PROBLEM_CONTENT_TYPE:
        return Response(content=view.raw_body, media_type=PROBLEM_CONTENT_TYPE)
    return JSONResponse(content=view.body)


@router.post(
    "/executions/holds/{held_execution_id}:decide",
    summary="Approve or deny a held execution",
    responses=with_responses(not_found(), conflict()),
)
async def decide_held_execution(
    held_execution_id: _HeldExecutionId,
    body: DecideHeldExecutionRequest,
    request: Request,
    identity: Identity = get_current_identity(),
    svc: HeldExecutionService = Depends(get_held_execution_service),
) -> HeldExecutionResponse:
    """Decide a pending held execution — the agent's owner or an ``org:admin`` only.

    ``approve`` releases the call, which is re-authorized and run once; ``deny``
    fails it with a permission-denied result. The first decision wins: deciding
    one that is no longer pending (or has expired) answers ``409``. An agent
    caller is always refused (``403``), whatever its permissions.

    A ``grant_renewal`` hold (the agent's binding ended) is approved with
    ``renewal``, the binding's fresh policy, which replaces its old one; with
    ``run: false`` the binding is renewed and the call fails instead of
    running. Only a reviewer who may renew the binding directly (a person who
    owns the agent and the credential, or an ``org:admin``) can approve one
    (``403 held_execution_renewal_forbidden`` otherwise); anyone who can
    decide may deny it. ``renewal`` on any other hold is a ``422``. Where this
    deployment cannot renew from a hold (``renewal.renew_on_decide`` is false on
    the hold), renew the binding through its own endpoint first, then approve
    without ``renewal``; that is accepted once the binding is live again.
    """
    view = await svc.decide(
        held_execution_id,
        DecideInput(
            decision=body.decision,
            reason=body.reason,
            renewal=(_renewal_policy(body.renewal) if body.renewal is not None else None),
            run=body.run,
        ),
        identity=identity,
    )
    return _response(view, request, identity)


@router.post(
    "/executions/holds/{held_execution_id}:withdraw",
    summary="Withdraw a held execution",
    responses=with_responses(not_found(), conflict()),
)
async def withdraw_held_execution(
    held_execution_id: _HeldExecutionId,
    request: Request,
    identity: Identity = get_current_identity(),
    svc: HeldExecutionService = Depends(get_held_execution_service),
) -> HeldExecutionResponse:
    """Abandon a held execution — the agent that filed it only.

    The call becomes ``withdrawn`` and never runs; no result is written. Its
    owner or an ``org:admin`` gets ``403`` and denies it with ``:decide``
    instead; any caller who cannot see the call gets ``404``, as if it did not
    exist. One that is no longer pending (decided, expired or already
    withdrawn) answers ``409``.
    """
    view = await svc.withdraw(held_execution_id, identity=identity)
    return _response(view, request, identity)


@router.post(
    "/executions/holds/{held_execution_id}:explain",
    summary="Explain a held execution",
    responses=with_responses(not_found(), conflict()),
)
async def explain_held_execution(
    held_execution_id: _HeldExecutionId,
    body: ExplainHeldExecutionRequest,
    request: Request,
    identity: Identity = get_current_identity(),
    svc: HeldExecutionService = Depends(get_held_execution_service),
) -> HeldExecutionResponse:
    """Say why a held call is needed — the agent that filed it only, once.

    The reviewer sees the reason beside the request, as the agent's own claim.
    Its owner or an ``org:admin`` gets ``403``; any caller who cannot see the
    call gets ``404``, as if it did not exist. A call that is no longer
    pending, or one already explained, answers ``409``. A reason with no
    readable text left once cleaned answers ``400``.
    """
    view = await svc.explain(held_execution_id, body.reason, identity=identity)
    return _response(view, request, identity)

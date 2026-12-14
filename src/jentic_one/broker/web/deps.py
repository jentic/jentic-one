"""Broker-specific FastAPI dependencies for token validation and authorization.

Credential-binding *selection* happens in the handler (see ``routers/execute``):
it needs the discovered API identity, which is only known after discovery.
These dependencies do auth + permission only; the handler derives bindings through
the injected ``get_credential_deriver`` provider.
"""

from __future__ import annotations

import asyncio
import time
from typing import Annotated

import structlog
from fastapi import Depends, Request
from jentic.problem_details import Forbidden, Unauthorized

from jentic_one.broker.adapters.runners.base import UpstreamRunner
from jentic_one.broker.adapters.runners.registry import RunnerRegistry
from jentic_one.broker.core.errors import RateLimitExceededError
from jentic_one.broker.core.proxy_headers import reconstruct_upstream_url
from jentic_one.broker.core.server_timing import ServerTimingStage, stage_end, stage_start
from jentic_one.broker.services.auth import CompositeTokenValidator
from jentic_one.broker.services.idempotency import SharedStateIdempotencyStore
from jentic_one.broker.services.jobs import BrokerJobService
from jentic_one.shared.auth.api_key_resolver import (
    RETIRED_SERVICE_ACCOUNT_KEY_DETAIL,
    is_retired_service_account_key,
)
from jentic_one.shared.auth.errors import TokenValidationError
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.auth.permission_catalog import BROKER_EXECUTE_PERMISSION
from jentic_one.shared.broker.protocols import (
    AgentRuleEvaluatorProtocol,
    CredentialDeriverProtocol,
)
from jentic_one.shared.context import Context
from jentic_one.shared.events import emit_event
from jentic_one.shared.events.mcp_session import SESSION_ID_HEADER, schedule_mcp_session_emit
from jentic_one.shared.events.repeated_failure import RepeatedFailureCounter
from jentic_one.shared.logging import bind_request_actor
from jentic_one.shared.metrics import get_meter
from jentic_one.shared.models.events import EventSeverity, EventType
from jentic_one.shared.resilience import RateLimiter
from jentic_one.shared.state.backend import StateBackendCapacityError
from jentic_one.shared.web.auth import extract_credential
from jentic_one.shared.web.deps import derive_origin, get_ctx

_logger = structlog.get_logger(__name__)

_meter = get_meter("broker")
_rate_limited_total = _meter.create_counter(
    "broker.rate_limited_total",
    description="Requests rejected with 429 by the per-caller rate limiter.",
)

#: Shared-state key namespaces of the per-actor auth-failure counter and its
#: once-per-window emit claim. Keys are ``<namespace>:<actor>:<minute>``, so
#: every broker process sharing the state backend counts into one window.
AUTH_FAILURE_COUNT_NAMESPACE = "broker-authfail"
AUTH_FAILURE_EMIT_NAMESPACE = "broker-authfail-emit"
#: Outlives the one-minute window it counts, so a late increment in the window
#: never lands on an already-expired (and so restarted) counter.
_AUTH_FAILURE_TTL_S = 120.0

_background_tasks: set[asyncio.Task[None]] = set()


def _minute_bucket() -> int:
    return int(time.time()) // 60


async def _record_auth_failure(actor_sub: str, request: Request) -> None:
    """Count an auth failure for ``actor_sub``; emit an event once the threshold is crossed.

    The counter and the emit claim live on the process's shared-state
    backend (``Context.state_backend``), keyed per actor per wall-clock
    minute, so the threshold and the one-event-per-window guarantee hold
    across every broker process sharing that backend. Best-effort: a backend
    that refuses or fails the write skips the count (logged); it never turns
    the caller's 403 into another error.
    """
    ctx: Context | None = getattr(request.app.state, "ctx", None)
    if ctx is None:
        return
    threshold = ctx.config.security.auth_failure_event_threshold
    bucket = _minute_bucket()
    suffix = f"{actor_sub}:{bucket}"
    store = ctx.state_backend
    try:
        count = await store.incr_with_ttl(
            f"{AUTH_FAILURE_COUNT_NAMESPACE}:{suffix}", ttl_s=_AUTH_FAILURE_TTL_S
        )
        if count < threshold:
            return
        claimed = await store.set_if_absent(
            f"{AUTH_FAILURE_EMIT_NAMESPACE}:{suffix}", b"1", ttl_s=_AUTH_FAILURE_TTL_S
        )
    except StateBackendCapacityError:
        # The memory backend already logs its refusals, rate-limited; a
        # per-failure warning here would let a refused caller flood the log.
        _logger.debug("broker_auth_failure_count_skipped", actor_sub=actor_sub, reason="full")
        return
    except Exception as exc:
        _logger.warning(
            "broker_auth_failure_count_skipped", actor_sub=actor_sub, error=type(exc).__name__
        )
        return
    if not claimed:
        return

    actor_type = getattr(getattr(request.state, "identity", None), "actor_type", None)

    async def _emit() -> None:
        try:
            async with ctx.admin_db.transaction() as session:
                await emit_event(
                    session,
                    type=EventType.UNAUTHORIZED_ACCESS_ATTEMPT,
                    severity=EventSeverity.WARNING,
                    summary=(
                        f"Agent {actor_sub} exceeded authorization failure "
                        f"threshold ({count} in 60s)"
                    ),
                    created_by=actor_sub,
                    actor_id=actor_sub,
                    actor_type=actor_type.value if actor_type else None,
                    requires_action=True,
                )
        except Exception:
            _logger.warning("emit_auth_failure_event_failed", actor_sub=actor_sub)

    task = asyncio.create_task(_emit())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def require_broker_identity(request: Request) -> Identity:
    """Validate the credential (API key, JWT, or opaque token) and return the resolved identity.

    Raises Unauthorized if the credential is missing, unknown, revoked, or expired.
    """
    credential = extract_credential(request)

    validator: CompositeTokenValidator = request.app.state.broker_token_validator
    try:
        resolved = await validator.validate(credential)
    except TokenValidationError as exc:
        raise Unauthorized(
            detail=(
                RETIRED_SERVICE_ACCOUNT_KEY_DETAIL
                if is_retired_service_account_key(credential)
                else "Invalid or expired access token"
            ),
            instance=request.url.path,
            type="unauthorized",
        ) from exc

    resolved.origin = derive_origin(request.headers.get("user-agent"))
    bind_request_actor(resolved.actor_type.value, resolved.sub)

    # Broker half of the two-plane ``mcp.session_started`` emit: an MCP session
    # whose only traffic is ``execute`` never touches the control plane, so it
    # must be detected here too (table-backed dedupe keeps it to one event).
    await schedule_mcp_session_emit(
        getattr(request.app.state, "ctx", None),
        user_agent=request.headers.get("user-agent"),
        session_id=request.headers.get(SESSION_ID_HEADER),
        actor_id=resolved.sub,
        actor_type=resolved.actor_type.value,
    )
    return resolved


async def require_execute_permission(request: Request) -> Identity:
    """Authenticate and require the broker execute permission (no toolkit logic here)."""
    resolved = await require_broker_identity(request)

    # Every executing actor carries BROKER_EXECUTE_PERMISSION via
    # actor_permission_grants — including the successor agents the theme-5
    # Phase 4 retirement job cut for jntc_live_ toolkit keys (the job grants
    # exactly this permission). Anything beyond "may execute" is gated by the
    # permission rules in the handler, not by the grant.
    #
    # The refusal keeps OAuth2's registered vocabulary on the wire:
    # ``insufficient_scope`` is the RFC 6750 error code, so the problem type and
    # its detail stay in scope terms even though the check is on a permission.
    if BROKER_EXECUTE_PERMISSION not in resolved.permissions:
        await _record_auth_failure(resolved.sub, request)
        raise Forbidden(
            detail=f"Insufficient scope: '{BROKER_EXECUTE_PERMISSION}' required",
            instance=request.url.path,
            type="insufficient_scope",
        )

    return resolved


def get_credential_deriver(request: Request) -> CredentialDeriverProtocol:
    """Provide the direct-binding credential deriver (theme-5 Phase 2)."""
    deriver: CredentialDeriverProtocol = request.app.state.broker_credential_deriver
    return deriver


def get_agent_rule_evaluator(request: Request) -> AgentRuleEvaluatorProtocol:
    """Provide the direct-binding rule evaluator (theme-5 Phase 2)."""
    evaluator: AgentRuleEvaluatorProtocol = request.app.state.broker_agent_rule_evaluator
    return evaluator


async def require_execute_within_rate_limit(request: Request) -> Identity:
    """Auth + permission, then enforce the per-caller rate limit keyed on ``sub``.

    Enforced here — a post-auth dependency — because the actor isn't resolved at
    admission time (the admission middleware runs before auth). The limiter lives on
    ``app.state``; when rate limiting is disabled it is ``None`` and this is a
    pure pass-through of ``require_execute_permission``. A deny surfaces directly as a
    ``429`` carrying ``RateLimit-*`` + ``Retry-After`` (we are at the web edge).

    The opt-in ``jentic-auth`` Server-Timing stage is recorded only when every
    check passes (an explicit start/end pair, not the ``finally``-recording
    ``stage()``): the Server-Timing middleware emits nothing unless it is
    recorded, so a rejected caller gets no timing data.
    """
    timing = stage_start()
    resolved = await require_execute_permission(request)

    limiter: RateLimiter | None = getattr(request.app.state, "broker_rate_limiter", None)
    if limiter is None:
        stage_end(ServerTimingStage.AUTH, timing)
        return resolved

    outcome = await limiter.acquire(resolved.sub)
    if not outcome.allowed:
        _rate_limited_total.add(1, {"actor_type": resolved.actor_type.value})
        headers = outcome.headers()
        headers["Retry-After"] = str(outcome.retry_after_s)
        raise RateLimitExceededError(
            detail="Rate limit exceeded; slow down and retry after the indicated delay.",
            type="rate_limit_exceeded",
            headers=headers,
        )
    stage_end(ServerTimingStage.AUTH, timing)
    return resolved


def get_http_runner(request: Request) -> UpstreamRunner:
    """Select the upstream runner for this request via the scheme→runner registry.

    Handlers reach the runner only through this provider (DI convention),
    never by reading ``request.app.state`` inline. The runner is chosen by the
    upstream URL's **scheme** through the :class:`RunnerRegistry`:
    an unsupported scheme raises ``501`` and a degraded runner ``503``, before
    any operation discovery. A test swaps the runner via
    ``app.dependency_overrides[get_http_runner]``.
    """
    registry: RunnerRegistry = request.app.state.broker_runner_registry
    upstream_url = reconstruct_upstream_url(request.scope)
    return registry.select(upstream_url)


def get_idempotency_store(request: Request) -> SharedStateIdempotencyStore | None:
    """Provide the idempotency store, or ``None`` when idempotency is disabled.

    The handler treats ``None`` as "no idempotency": an ``Idempotency-Key`` is
    ignored and the request executes normally. A test swaps the store via
    ``app.dependency_overrides[get_idempotency_store]``.
    """
    return getattr(request.app.state, "broker_idempotency_store", None)


def get_repeated_failure_counter(request: Request) -> RepeatedFailureCounter | None:
    """Provide the repeated-failure scan gate, or ``None`` when none is wired.

    ``None`` keeps the unconditional repeated-failure scan on every failure.
    """
    return getattr(request.app.state, "broker_repeated_failure_counter", None)


def get_broker_job_service(ctx: Context = Depends(get_ctx)) -> BrokerJobService:
    """Provide the caller-scoped broker job service."""
    return BrokerJobService(ctx)


RequireBrokerIdentity = Annotated[Identity, Depends(require_broker_identity)]
RequireJobAccess = Annotated[Identity, Depends(require_execute_permission)]
RequireExecuteAccess = Annotated[Identity, Depends(require_execute_within_rate_limit)]
BrokerJobServiceDep = Annotated[BrokerJobService, Depends(get_broker_job_service)]
CredentialDeriver = Annotated[CredentialDeriverProtocol, Depends(get_credential_deriver)]
AgentRuleEvaluatorDep = Annotated[AgentRuleEvaluatorProtocol, Depends(get_agent_rule_evaluator)]
HttpRunnerDep = Annotated[UpstreamRunner, Depends(get_http_runner)]
IdempotencyStoreDep = Annotated[SharedStateIdempotencyStore | None, Depends(get_idempotency_store)]

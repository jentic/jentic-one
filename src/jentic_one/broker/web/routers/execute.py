"""Broker catch-all proxy route.

A single ``/{upstream_url:path}`` catch-all replaces the six per-method
``/execute`` handlers and all inbound ``Jentic-Api-*`` parsing. ``_handle`` is a
thin **web-edge adapter**: URL reconstruction → upgrade reject → SSRF pre-check →
in-process discovery → credential resolution → header assembly → **delegate to
the shared ``BrokerExecutionPipeline``** → adapt the result to a ``Response``
(mirroring the upstream status, passing headers through, adding ``Jentic-*``).
No resilience/credential/post-processing logic is inlined here — those are
pipeline stages / runner decorators (``services/execution/pipeline.py``,
``adapters/runners/``).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import urlparse, urlsplit

import structlog
from fastapi import APIRouter, Depends, Request, Response
from jentic.problem_details import ProblemDetailException
from starlette import exceptions as starlette_exceptions
from starlette.applications import Starlette
from starlette.datastructures import Headers

from jentic_one.broker.adapters.runners.base import (
    RunnerRequest,
    StreamingUpstreamRunner,
    UpstreamRunner,
)
from jentic_one.broker.core.directives import (
    AgentDirective,
    approval_pending_limit_directive,
    held_execution_directive,
    insecure_upstream_scheme_directive,
    renewal_refused_directive,
    request_override_not_allowed_directive,
    switch_toolkit_directive,
)
from jentic_one.broker.core.encryption_errors import (
    encryption_access_denied_error,
    encryption_unavailable_error,
    map_predispatch_error,
)
from jentic_one.broker.core.errors import (
    ApprovalHoldUnavailableError,
    ApprovalPendingLimitError,
    AsyncCookieEncryptionUnavailableError,
    BrokerError,
    CredentialBindingExpiredError,
    CredentialEncryptionAccessDeniedError,
    CredentialEncryptionUnavailableError,
    IdempotencyConflictError,
    IdempotencyInProgressError,
    PayloadTooLargeError,
    RequestOverrideNotAllowedError,
    UpgradeNotSupportedError,
    UpstreamUrlNotAllowedError,
)
from jentic_one.broker.core.execution import mint_execution_id
from jentic_one.broker.core.headers import (
    JENTIC_REVISION_HEADER,
    REGION_MISMATCH_HINT,
    TRACESTATE_HEADER,
    JenticHeader,
    header_safe_value,
)
from jentic_one.broker.core.idempotency import fingerprint
from jentic_one.broker.core.problem import discovery_error_problem, status_for_broker_error
from jentic_one.broker.core.proxy_headers import (
    PASSTHROUGH_CACHE_CONTROL,
    forward_headers,
    passthrough_response_headers,
    reconstruct_upstream_url,
    replay_headers,
)
from jentic_one.broker.core.request_overrides import find_request_override
from jentic_one.broker.core.revisions import parse_revisions
from jentic_one.broker.core.schemas import (
    AsyncQueuedResponse,
    AsyncQueuedResponseLinks,
    ExecuteRequestContext,
    HeldExecutionAcceptedLinks,
    HeldExecutionAcceptedResponse,
)
from jentic_one.broker.core.server_timing import ServerTimingStage, stage
from jentic_one.broker.services.credentials.orchestrator import CredentialService
from jentic_one.broker.services.credentials.resolver import ResolvedCredential
from jentic_one.broker.services.discovery import (
    discover,
    discover_via_pins,
    resolve_pin_for_api,
)
from jentic_one.broker.services.execution.authorization import (
    ExecutionAuthorization,
    authorize_execution,
)
from jentic_one.broker.services.execution.pipeline import ExecutionOutcome
from jentic_one.broker.services.execution.service import (
    ServerErrorClassifier,
    UnmappedFailure,
    UnmappedFailureRecorder,
    default_broker,
    run_execution,
)
from jentic_one.broker.services.execution.streaming_persistence import (
    _emit_streaming_circuit_event as _emit_streaming_circuit_event,
)
from jentic_one.broker.services.execution.streaming_persistence import (
    _persist_streaming_outcome as _persist_streaming_outcome,
)
from jentic_one.broker.services.execution.streaming_persistence import (
    _persist_unmapped_failure as _persist_unmapped_failure,
)
from jentic_one.broker.services.execution.streaming_persistence import (
    _streaming_persist_failures as _streaming_persist_failures,
)
from jentic_one.broker.services.execution.streaming_persistence import (
    _streaming_persist_gate as _streaming_persist_gate,
)
from jentic_one.broker.services.execution.streaming_persistence import (
    _streaming_persist_pending as _streaming_persist_pending,
)
from jentic_one.broker.services.idempotency import (
    IdempotencyClaimLease,
    IdempotencyOutcome,
    IdempotencyState,
    SharedStateIdempotencyStore,
    StoredResponse,
)
from jentic_one.broker.web.deps import (
    AgentRuleEvaluatorDep,
    CredentialDeriver,
    HttpRunnerDep,
    IdempotencyStoreDep,
    RequireExecuteAccess,
    get_repeated_failure_counter,
)
from jentic_one.broker.web.errors import (
    handle_broker_error,
    handle_database_unavailable,
    handle_discovery_error,
    handle_http_exception,
    handle_validation,
)
from jentic_one.broker.web.streaming import StreamingOutcome
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.broker.broker import Broker
from jentic_one.shared.broker.protocols import (
    AgentRuleEvaluatorProtocol,
    CredentialDeriverProtocol,
    RegistryResolverProtocol,
    ResolveResult,
    RuleVerdict,
)
from jentic_one.shared.config import UpstreamClientConfig
from jentic_one.shared.context import Context
from jentic_one.shared.crypto.contexts import cookie_context, held_payload_context
from jentic_one.shared.crypto.errors import (
    EncryptionAccessDeniedError,
    EncryptionBackendError,
    EncryptionUnavailableError,
)
from jentic_one.shared.crypto.service import backend_name
from jentic_one.shared.db.bounded import transaction_within_deadline
from jentic_one.shared.deadline import (
    RequestDeadlineExpiredError,
    bind_request_deadline,
    ensure_not_expired,
    restart_request_deadline,
    within_deadline,
    within_encryption_deadline,
)
from jentic_one.shared.discovery.errors import DiscoveryError, OperationNotFoundError
from jentic_one.shared.events import (
    emit_event_best_effort,
    mint_trace_id,
    summary_label,
    summary_text,
    valid_trace_id_or_none,
)
from jentic_one.shared.http.injection import (
    apply_injection,
    filter_inbound_cookie,
    format_cookie_scope_key,
    get_current_reflection_guard,
    reset_current_cookie_scope,
    set_current_cookie_scope,
)
from jentic_one.shared.jobs.enqueue import enqueue_job
from jentic_one.shared.jobs.hold import (
    ENCRYPTED_PAYLOAD_KEY,
    GRANT_RENEWAL_AGENT_DIRECTIVE,
    HELD_AGENT_DIRECTIVE,
    HELD_EXPLAINED_AGENT_DIRECTIVE,
    INBOUND_COOKIE_PAYLOAD_KEY,
    PendingApprovalLimitError,
    RenewalDeniedError,
    RenewalPendingError,
    file_hold,
    review_page_path,
)
from jentic_one.shared.jobs.hold import agent_name as held_agent_name
from jentic_one.shared.jobs.protocols import InjectedAuth
from jentic_one.shared.metrics import get_meter
from jentic_one.shared.models.actors import ActorType
from jentic_one.shared.models.events import EventSeverity, EventType
from jentic_one.shared.models.held_executions import HeldExecutionKind
from jentic_one.shared.models.jobs import JobKind
from jentic_one.shared.permissions.evaluation import rule_request_path
from jentic_one.shared.tracing import (
    JENTIC_TRACESTATE_KEY,
    current_trace_id,
    pack_jentic_tracestate,
)
from jentic_one.shared.url import has_host_server_variable
from jentic_one.shared.url_validation import validate_upstream_url_async
from jentic_one.shared.web.background_tasks import BackgroundTaskRegistry, get_background_tasks
from jentic_one.shared.web.deps import get_ctx
from jentic_one.shared.web.errors import (
    encryption_backend_error_handler,
    request_validation_error_handler,
    state_backend_capacity_error_handler,
    unhandled_exception_handler,
)
from jentic_one.shared.web.links import build_link
from jentic_one.shared.web.protocols import UnregisteredUrlHandler

logger = structlog.get_logger(__name__)

_meter = get_meter("broker")
_unregistered_url_handled = _meter.create_counter(
    "broker.unregistered_url.handled",
    description=(
        "Injected UnregisteredUrlHandler invocations, by outcome: "
        "handled (short-circuit), declined (fell through to 404), error (handler raised)"
    ),
)

router = APIRouter()

_BODY_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _unmapped_failure_recorder(
    request: Request, ctx: Context, ctx_req: ExecuteRequestContext, identity: Identity
) -> UnmappedFailureRecorder:
    """Schedule a buffered unmapped-failure write without delaying its 500."""
    background_tasks = get_background_tasks(request.app)
    timeout_s = ctx.config.broker.streaming_persist_timeout_s

    async def _record(failure: UnmappedFailure) -> None:
        if background_tasks is None:
            logger.warning(
                "unmapped_failure_record_skipped",
                execution_id=failure.execution_id,
                trace_id=ctx_req.trace_id,
                reason="no_background_task_registry",
            )
            return
        background_tasks.spawn(
            _persist_unmapped_failure(
                failure,
                ctx,
                ctx_req,
                identity.sub,
                identity.actor_type.value,
                origin=identity.origin.value,
                repeated_failure_counter=get_repeated_failure_counter(request),
            ),
            kind="unmapped_failure_persist",
            timeout_s=timeout_s,
            log_fields={"execution_id": failure.execution_id, "trace_id": ctx_req.trace_id},
        )

    return _record


_FIXED_STATUS_BY_HANDLER: dict[object, int] = {
    handle_validation: 422,
    request_validation_error_handler: 422,
    encryption_backend_error_handler: 503,
    state_backend_capacity_error_handler: 503,
    handle_database_unavailable: 503,
    unhandled_exception_handler: 500,
}


def _handler_maps_to_server_error(
    handler: object, exc: Exception, *, use_declared_status: bool
) -> bool:
    """Classify one selected handler using only its identity and exception metadata."""
    if handler is handle_broker_error and isinstance(exc, BrokerError):
        return status_for_broker_error(exc) == 500
    if handler is handle_discovery_error and isinstance(exc, DiscoveryError):
        return int(discovery_error_problem(exc)["status"]) == 500
    if handler is handle_http_exception and isinstance(exc, starlette_exceptions.HTTPException):
        return exc.status_code == 500
    fixed_status = _FIXED_STATUS_BY_HANDLER.get(handler)
    if fixed_status is not None:
        return fixed_status == 500
    status_code: object = getattr(exc, "status_code", None) if use_declared_status else None
    return not isinstance(status_code, int) or status_code == 500


def _server_error_classifier(app: Starlette) -> ServerErrorClassifier:
    """Match Starlette's handler precedence without invoking the selected handler.

    A class-level extension handler declares a non-500 response with
    ``exc.status_code``. A status-code registration only selects a handler; it
    does not establish that handler's response status, so an unknown one fails
    safe to generic 500 auditing.
    """
    handlers = app.exception_handlers

    def _is_server_error(exc: Exception) -> bool:
        if isinstance(exc, starlette_exceptions.HTTPException) and exc.status_code in handlers:
            return _handler_maps_to_server_error(
                handlers[exc.status_code], exc, use_declared_status=False
            )
        for cls in type(exc).__mro__:
            if cls in handlers:
                return _handler_maps_to_server_error(handlers[cls], exc, use_declared_status=True)
        return True

    return _is_server_error


def _resolve_body_cap(content_type: str | None, cfg: UpstreamClientConfig) -> int:
    """Resolve the body cap for a request from its Content-Type.

    Matched most-specific-first: exact (``application/json``) → wildcard
    (``audio/*``) → global ``max_request_bytes``. A missing/unknown type falls
    back to the global default (never unbounded).
    """
    if content_type:
        mime = content_type.split(";", 1)[0].strip().lower()
        by_type = cfg.max_request_bytes_by_type
        if mime in by_type:
            return by_type[mime]
        prefix = mime.split("/", 1)[0]
        wildcard = f"{prefix}/*"
        if wildcard in by_type:
            return by_type[wildcard]
    return cfg.max_request_bytes


async def _read_capped_body(request: Request, max_bytes: int) -> bytes:
    """Buffer the inbound body, failing fast mid-stream past ``max_bytes`` (413).

    The body is buffered (not streamed) because it's needed after the inbound
    stream is gone (async persistence, idempotency, retries). Works for
    ``Transfer-Encoding: chunked`` too — ``request.stream()`` yields de-chunked
    bytes, so an over-cap chunked upload still fails with 413 (never 411).
    """
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise PayloadTooLargeError(
                detail=f"Request body exceeds the {max_bytes}-byte cap.",
                type="payload_too_large",
            )
        chunks.append(chunk)
    return b"".join(chunks)


async def _read_request_body(request: Request, method: str, ctx: Context) -> bytes | None:
    """Capped body read for body-bearing methods (None otherwise).

    The inbound stream can be read once, so the body is kept on the request:
    a later read (a renewal hold filed after the call lost the race for its
    binding's last use, say) gets the same bytes instead of "Stream consumed".
    """
    if method not in _BODY_METHODS:
        return None
    cached = getattr(request.state, "jentic_body", None)
    if cached is not None:
        return cast(bytes, cached)
    cfg = ctx.config.broker.resilience.upstream
    max_bytes = _resolve_body_cap(request.headers.get("content-type"), cfg)
    body = await _read_capped_body(request, max_bytes)
    request.state.jentic_body = body
    # The client's upload time is not pre-dispatch work: start the request
    # deadline afresh once the body is in, so a slow upload is never a 504.
    restart_request_deadline()
    return body


def _should_async(prefer: str | None) -> bool:
    if prefer is None:
        return False
    return "respond-async" in prefer.lower()


def _revision_header(request: Request) -> str | None:
    """Combine repeated ``Jentic-Revision`` header lines into one comma-joined value.

    The header is multi-valued by repetition *or* comma-separation (OpenAPI
    ``style: simple, explode: false``); joining repeated lines with commas lets
    the pure parser treat both wire forms identically. Returns ``None`` when the
    header is absent.
    """
    values = request.headers.getlist(JENTIC_REVISION_HEADER)
    if not values:
        return None
    return ",".join(values)


def _parse_traceparent(value: str | None) -> str | None:
    """Extract the trace-id field from a W3C ``traceparent`` header value.

    ``version-traceid-spanid-flags`` → the 32-hex ``traceid`` field, or ``None``
    when the header is absent/malformed or carries the all-zeros (invalid per
    W3C) trace id — ``valid_trace_id_or_none`` rejects both.
    """
    if not value:
        return None
    parts = value.split("-")
    if len(parts) < 4:
        return None
    return valid_trace_id_or_none(parts[1].lower())


def _derive_trace_id(headers: Headers) -> str:
    """Derive a valid 32-hex trace id for this request (#903).

    Preference order:

    1. The active OTel span — the inbound instrumentation already parsed the
       W3C ``traceparent`` (or started a fresh trace), so this is the id the
       rest of the platform correlates on. Every production surface is
       instrumented (``attach_http_observability``), so this branch always
       wins there; the rest are fallbacks for uninstrumented contexts
       (tests, embedded use).
    2. The ``traceparent`` header's trace-id field, parsed per W3C (never the
       raw header value, which is not a trace id).
    3. A 32-hex ``x-request-id`` (the #903 workaround header). Superseded by
       the span id on instrumented surfaces — a caller who needs to pick the
       trace id must send ``traceparent``.
    4. A freshly minted random id — never the literal ``"unknown"``, which
       failed event emission and 500'd the whole execute request.
    """
    from_span = current_trace_id()
    if from_span is not None:
        return from_span
    from_traceparent = _parse_traceparent(headers.get("traceparent"))
    if from_traceparent is not None:
        return from_traceparent
    from_request_id = valid_trace_id_or_none((headers.get("x-request-id") or "").lower())
    if from_request_id is not None:
        return from_request_id
    return mint_trace_id()


def _context_from_discovery(
    *, upstream_url: str, method: str, request: Request, resolved: ResolveResult
) -> ExecuteRequestContext:
    headers = request.headers
    return ExecuteRequestContext(
        upstream_url=upstream_url,
        method=method,
        trace_id=_derive_trace_id(headers),
        # toolkit_id is nullable-legacy: nothing sets it since theme-5 Phase 6b
        # deleted toolkit derivation; it survives on the schema so historical
        # execution rows keep their attribution shape.
        toolkit_id=None,
        operation=resolved.operation,
        api_vendor=resolved.api.vendor,
        api_name=resolved.api.name,
        api_version=resolved.api.version,
        prefer=headers.get("prefer"),
        pinned_revisions=None,
        server_variables=dict(resolved.server_variables) or None,
        server_variable_defaults=dict(resolved.server_variable_defaults) or None,
        server_variables_unresolved=resolved.server_variables_unresolved,
    )


def _metadata_headers(ctx_req: ExecuteRequestContext, execution_id: str) -> dict[str, str]:
    meta: dict[str, str] = {JenticHeader.EXECUTION_ID.value: execution_id}
    if ctx_req.operation:
        meta[JenticHeader.OPERATION.value] = ctx_req.operation.id
    if ctx_req.api_vendor:
        meta[JenticHeader.API_VENDOR.value] = ctx_req.api_vendor
    # Credential attribution (#740). Emitted only when the resolver actually
    # picked a stored credential — a broker-origin failure before injection,
    # inline auth, or a credential-less API leaves both ``None`` and both
    # headers absent, so a missing header unambiguously means "no credential".
    # The name is operator-authored free text: sanitize before emission.
    if ctx_req.credential_id:
        meta[JenticHeader.CREDENTIAL_ID.value] = ctx_req.credential_id
    if ctx_req.credential_name:
        meta[JenticHeader.CREDENTIAL_NAME.value] = header_safe_value(ctx_req.credential_name)
    # Echo the jentic= tracestate member (same who/what payload as the outbound
    # request) so a caller can correlate the response to its distributed trace
    # without re-deriving it.
    member = pack_jentic_tracestate(
        execution_id=execution_id,
        toolkit_id=ctx_req.toolkit_id,
        vendor=ctx_req.api_vendor,
        name=ctx_req.api_name,
        version=ctx_req.api_version,
    )
    meta[TRACESTATE_HEADER] = f"{JENTIC_TRACESTATE_KEY}={member}"
    return meta


async def _resolve_credentials(
    ctx_req: ExecuteRequestContext,
    ctx: Context,
    identity: Identity,
    credential_name: str | None = None,
    *,
    preresolved: ResolvedCredential | None = None,
    allowed_credential_ids: list[str] | None = None,
    credential_id: str | None = None,
) -> InjectedAuth:
    """Resolve + inject credentials via the shared ``CredentialService``.

    ``preresolved`` carries the direct path's already-selected credential so
    injection never re-resolves (and cannot pick a different credential than
    the one the rules were evaluated against). ``allowed_credential_ids`` is
    the injection boundary: only these ids may resolve, and an empty list
    resolves nothing. ``credential_id`` (``Jentic-Credential-Id``)
    disambiguates *within* that boundary — it can never select a credential
    outside it.
    """
    return await CredentialService(ctx).inject(
        api_vendor=ctx_req.api_vendor or "",
        api_name=ctx_req.api_name or "",
        api_version=ctx_req.api_version or "",
        identity=identity,
        credential_name=credential_name,
        credential_id=credential_id,
        allowed_credential_ids=allowed_credential_ids,
        trace_id=ctx_req.trace_id,
        preresolved=preresolved,
        request_server_variables=ctx_req.server_variables,
        server_variables_unresolved=ctx_req.server_variables_unresolved,
    )


async def _take_use(
    ctx_req: ExecuteRequestContext, ctx: Context, identity: Identity, injection: InjectedAuth
) -> None:
    """Take the binding's use now the call is about to go out (after injection and egress).

    Only a call handed to the transport uses a quota; a call refused before
    this point (rules, refresh, decryption, egress) takes none.
    """
    if injection.credential_id is None:
        return
    await CredentialService(ctx).take_use(
        identity=identity,
        credential_id=injection.credential_id,
        api_vendor=ctx_req.api_vendor or "",
        api_name=ctx_req.api_name or "",
        api_version=ctx_req.api_version or "",
    )


def _inbound_cookie(request: Request) -> str | None:
    """The caller's ``Cookie`` header, every field line joined with ``; ``.

    HTTP/2 lets a client split cookies over several ``cookie`` fields; joining
    them keeps every cookie rather than only the first line.
    """
    return "; ".join(request.headers.getlist("cookie")) or None


def _apply_injection(
    upstream_url: str,
    injection: InjectedAuth,
    request: Request,
    server_variable_defaults: dict[str, str] | None = None,
    *,
    actor_id: str | None = None,
    credential_id: str | None = None,
) -> tuple[str, dict[str, str]]:
    """The outbound URL and forwarded headers with injected auth applied.

    Filters the inbound headers for forwarding, then applies ``injection``
    through the shared :func:`~jentic_one.shared.http.injection.apply_injection`
    the async worker also uses, so a call sent inline and the same call sent
    with ``Prefer: respond-async`` reach the upstream alike.
    """
    resolved_cred_id = credential_id if credential_id is not None else injection.credential_id
    return apply_injection(
        forward_headers(request.headers, {}),
        upstream_url,
        injection,
        inbound_cookie=_inbound_cookie(request),
        server_variable_defaults=server_variable_defaults,
        actor_id=actor_id,
        credential_id=resolved_cred_id,
    )


def _resolve_broker(request: Request, runner: UpstreamRunner) -> Broker:
    """Select the broker for this request: an injected instance wins over the default.

    An injected ``app.state.broker`` owns its own transport and is used verbatim;
    only its absence falls back to the per-request ``broker_factory`` (default:
    :func:`default_broker`) over the selected runner. Both the buffered and
    streaming sync paths resolve through here so neither can bypass an injected
    broker's controls.
    """
    injected = getattr(request.app.state, "broker", None)
    broker_factory = getattr(request.app.state, "broker_factory", default_broker)
    return injected if injected is not None else broker_factory(runner)


async def _handle_unregistered_url(
    request: Request, *, method: str, upstream_url: str, identity: Identity
) -> Response | None:
    """Run the container-injected unregistered-URL hook, if any (None → 404).

    Only ``_handle``'s *unregistered-URL* miss calls this — it runs after
    ``validate_upstream_url_async``, so the handler only ever sees an egress-approved
    URL (see ``UnregisteredUrlHandler``'s contract). The pinned-revision miss
    never invokes it: the API is registered there, so that miss is a caller pin
    error, not an unregistered flow.

    A short-circuit leaves no execution row and emits no event — the
    outcome-attributed counter is the core-side floor so operators see
    handled/declined/error volumes without a downstream table.

    A broken handler must not change the route's contract for callers: a raised
    exception (other than a deliberate ``ProblemDetailException``) is logged and
    counted here — inside the router, while ``request_id`` is still bound — and
    falls through to the documented 404. Only ``Exception`` is caught, so
    ``CancelledError`` propagates.
    """
    handler: UnregisteredUrlHandler | None = getattr(
        request.app.state, "unregistered_url_handler", None
    )
    if handler is None:
        return None
    try:
        response = await handler(
            method=method, upstream_url=upstream_url, identity=identity, request=request
        )
    except ProblemDetailException:
        # A deliberate downstream problem response — the handler owns it.
        raise
    except Exception:
        _unregistered_url_handled.add(1, {"outcome": "error"})
        logger.exception(
            "unregistered_url_handler_failed",
            handler=f"{type(handler).__module__}.{type(handler).__qualname__}",
            method=method,
        )
        return None
    _unregistered_url_handled.add(1, {"outcome": "handled" if response is not None else "declined"})
    return response


async def _check_egress(url: str, ctx: Context) -> str:
    """Run the egress allowlist check (with DNS resolution) as the egress stage."""
    with stage(ServerTimingStage.EGRESS):
        try:
            return await validate_upstream_url_async(url, ctx.config.broker.egress)
        except ValueError as exc:
            raise UpstreamUrlNotAllowedError(detail=str(exc), type="invalid_upstream_url") from exc


async def _handle(
    request: Request,
    method: str,
    ctx: Context,
    identity: Identity,
    credential_deriver: CredentialDeriverProtocol,
    agent_rule_evaluator: AgentRuleEvaluatorProtocol,
    runner: UpstreamRunner,
    idempotency: SharedStateIdempotencyStore | None,
) -> Response:
    """Bind the request deadline, then run the web-edge adapter — see module docstring.

    An encryption backend failure or an expired deadline that escapes a more specific
    mapping is turned into its broker problem here, so every pre-dispatch path answers
    with the same status, type and agent directive.
    """
    deadline_s = ctx.config.broker.resilience.request_deadline_s
    with bind_request_deadline(deadline_s):
        try:
            return await _handle_within_deadline(
                request,
                method,
                ctx,
                identity,
                credential_deriver,
                agent_rule_evaluator,
                runner,
                idempotency,
            )
        except (EncryptionBackendError, RequestDeadlineExpiredError) as exc:
            raise map_predispatch_error(
                exc, deadline_s=deadline_s, instance=request.url.path
            ) from None


async def _handle_within_deadline(
    request: Request,
    method: str,
    ctx: Context,
    identity: Identity,
    credential_deriver: CredentialDeriverProtocol,
    agent_rule_evaluator: AgentRuleEvaluatorProtocol,
    runner: UpstreamRunner,
    idempotency: SharedStateIdempotencyStore | None,
) -> Response:
    """Thin web-edge adapter — see module docstring."""
    if request.headers.get("upgrade"):
        raise UpgradeNotSupportedError(
            detail="Protocol upgrade not supported by the broker.",
            type="upgrade_not_supported",
        )

    raw_url = reconstruct_upstream_url(request.scope)
    override = find_request_override(method, request.headers, raw_url)
    if override is not None:
        raise RequestOverrideNotAllowedError(
            detail=(
                f"Request override '{override}' is not allowed; send the target HTTP "
                "method and URL directly."
            ),
            type="request_override_not_allowed",
            extra={"header": override},
            directive=request_override_not_allowed_directive(header=override),
            instance=request.url.path,
            pre_send=True,
        )

    upstream_url = await within_deadline(_check_egress(raw_url, ctx))

    resolver: RegistryResolverProtocol = request.app.state.broker_registry_resolver

    # Parse the multi-valued Jentic-Revision header at the edge. A malformed
    # value raises InvalidRevisionPinError (→ 422) here, before any registry
    # lookup — never an uncaught 500 mid-discovery.
    pins = parse_revisions(_revision_header(request))

    async def _discover_all() -> Response | tuple[ResolveResult, dict[str, str] | None]:
        pinned_revisions: dict[str, str] | None = None
        resolved = await discover(resolver, method=method, url=upstream_url)
        if resolved is None and pins:
            # No live revision serves this URL; a pinned (e.g. never-promoted draft)
            # revision still may.
            via_pin = await discover_via_pins(
                resolver, method=method, url=upstream_url, pins=pins, identity=identity
            )
            if via_pin is not None:
                resolved, pinned_revision_id = via_pin
                pinned_revisions = {
                    f"{resolved.api.vendor}:{resolved.api.name}:{resolved.api.version}": str(
                        pinned_revision_id
                    )
                }
        if resolved is None:
            handled = await _handle_unregistered_url(
                request, method=method, upstream_url=upstream_url, identity=identity
            )
            if handled is not None:
                return handled
            raise OperationNotFoundError(detail="Operation not found — unregistered upstream URL.")

        # If a pin applies to the discovered API, translate it to a revision_id
        # in-process (no control-plane HTTP) and re-resolve against the pinned spec.
        if pins and pinned_revisions is None:
            revision_id = await resolve_pin_for_api(
                resolver, api=resolved.api, pins=pins, identity=identity
            )
            if revision_id is not None:
                pinned = await discover(
                    resolver, method=method, url=upstream_url, revision_id=revision_id
                )
                if pinned is None:
                    raise OperationNotFoundError(
                        detail="Operation not found in the pinned revision."
                    )
                resolved = pinned
                pinned_revisions = {
                    f"{resolved.api.vendor}:{resolved.api.name}:{resolved.api.version}": str(
                        revision_id
                    )
                }
        return resolved, pinned_revisions

    with stage(ServerTimingStage.DISCOVER):
        # Discovery, pin resolution and the unregistered-URL hook all read from
        # dependencies that can stall; none may outlive the request deadline.
        discovered = await within_deadline(_discover_all())
    if isinstance(discovered, Response):
        return discovered
    resolved, pinned_revisions = discovered

    if urlsplit(upstream_url).scheme == "http" and not resolved.plaintext_http_allowed:
        raise UpstreamUrlNotAllowedError(
            detail="This API is only served over HTTPS; call it with https://.",
            type="insecure_upstream_scheme",
            directive=insecure_upstream_scheme_directive(),
            instance=request.url.path,
            pre_send=True,
        )

    ctx_req = _context_from_discovery(
        upstream_url=upstream_url, method=method, request=request, resolved=resolved
    )
    ctx_req.pinned_revisions = pinned_revisions
    # Capture whether the spec's host is templated (server variable) *before*
    # credential injection substitutes it — this is the signal that drives the
    # region-mismatch hint on an upstream 401/403 (#638).
    ctx_req.has_server_variable = has_host_server_variable(upstream_url)
    # Direct agent→credential bindings (theme-5): every caller kind rides this
    # path — retired toolkit keys resolve as successor agents. The legacy
    # toolkit-derivation path was deleted in Phase 6b.
    with stage(ServerTimingStage.RULES):
        try:
            authorization = await within_deadline(
                authorize_execution(
                    ctx=ctx,
                    identity=identity,
                    api=resolved.api,
                    operation_id=resolved.operation.id,
                    method=method,
                    path=rule_request_path(
                        resolved.operation.relative_path,
                        upstream_url,
                        operation_id=resolved.operation.id,
                    ),
                    upstream_url=upstream_url,
                    instance=request.url.path,
                    credential_deriver=credential_deriver,
                    agent_rule_evaluator=agent_rule_evaluator,
                    credential_name=request.headers.get("jentic-credential-name"),
                    credential_id=request.headers.get("jentic-credential-id"),
                    request_server_variables=ctx_req.server_variables,
                    server_variables_unresolved=ctx_req.server_variables_unresolved,
                    trace_id=ctx_req.trace_id,
                    operation_path=resolved.operation.path,
                    spec_operation_id=resolved.operation.operation_id,
                )
            )
        except CredentialBindingExpiredError as exc:
            # The agent's binding has ended: hold the call so its owner can
            # re-grant access (D14), when the call can be held at all.
            if not _renewable(ctx, identity, exc):
                raise
            return await _hold_call(
                request,
                ctx_req,
                ctx,
                identity,
                credential_id=exc.ended_credential_id or "",
                allowed_credential_ids=[exc.ended_credential_id or ""],
                matched_rule_id=None,
                ended=exc,
                cookie_scope=format_cookie_scope_key(identity.sub, exc.ended_credential_id),
            )
    selected_credential = authorization.selected_credential
    allowed_credential_ids = authorization.allowed_credential_ids
    if selected_credential is not None:
        # Attribution is known at selection time on the direct path, so the
        # 202/streaming metadata carries it too (the buffered path re-stamps
        # the same values from the injection result).
        ctx_req.credential_id = selected_credential.credential_id
        ctx_req.credential_name = selected_credential.name

    initial_cookie_scope = format_cookie_scope_key(
        identity.sub,
        selected_credential.credential_id if selected_credential is not None else None,
    )
    cookie_scope_token = set_current_cookie_scope(initial_cookie_scope)
    try:
        # A require-approval rule matched — hold the execution before any upstream
        # call. Both the async and sync request paths enter the hold path (async
        # preference makes no difference: the result is always a 202 held envelope).
        if authorization.verdict == RuleVerdict.REQUIRE_APPROVAL:
            return await _handle_hold(
                request,
                ctx_req,
                ctx,
                identity,
                authorization,
                cookie_scope=initial_cookie_scope,
            )

        if _should_async(ctx_req.prefer):
            return await _handle_async(
                request,
                ctx_req,
                ctx,
                identity,
                selected_credential_id=selected_credential.credential_id,
                allowed_credential_ids=allowed_credential_ids,
                cookie_scope=initial_cookie_scope,
            )

        idem_key = request.headers.get("idempotency-key")
        upstream_cfg = ctx.config.broker.resilience.upstream

        # Stream the response straight through for sync, non-idempotent
        # requests — idempotent requests fall to the buffered path below because
        # replay needs the whole body. Disabled requests / non-streaming runners
        # also fall through.
        if (
            upstream_cfg.stream_passthrough_enabled
            and not (idempotency is not None and idem_key)
            and isinstance(runner, StreamingUpstreamRunner)
        ):
            return await _handle_streaming(
                request,
                ctx_req,
                ctx,
                identity,
                runner,
                upstream_cfg,
                preresolved=selected_credential,
                allowed_credential_ids=allowed_credential_ids,
            )

        # Buffer the body once (needed for the idempotency fingerprint and the call).
        with stage(ServerTimingStage.BODY):
            body = await _read_request_body(request, method, ctx)

        # Claim/replay on Idempotency-Key. Async same-job_id replay is future
        # work — only the sync path is idempotent here.
        fp: str | None = None
        claim_lease: IdempotencyClaimLease | None = None
        if idempotency is not None and idem_key:
            # The fingerprint's consumer scope is the selected credential
            # (the toolkit slot on the pre-6b legacy path — same slot,
            # so replay identity is stable across the cutover).
            fp = fingerprint(
                method,
                ctx_req.upstream_url,
                ctx_req.credential_id or "",
                body,
                headers=request.headers,
                cookie=_inbound_cookie(request),
                server_variables=ctx_req.server_variables,
            )
            with stage(ServerTimingStage.IDEMPOTENCY):
                outcome_idem = await _begin_idempotency_within_deadline(
                    idempotency,
                    identity.sub,
                    idem_key,
                    fp,
                    background_tasks=get_background_tasks(request.app),
                    release_timeout_s=ctx.config.broker.streaming_persist_timeout_s,
                )
            if outcome_idem.state is IdempotencyState.CONFLICT:
                raise IdempotencyConflictError(
                    detail="Idempotency-Key reused with a different request.",
                    type="idempotency_conflict",
                )
            if outcome_idem.state is IdempotencyState.IN_PROGRESS:
                raise IdempotencyInProgressError(
                    detail=(
                        "A request with this Idempotency-Key is still in progress; retry shortly."
                    ),
                    type="idempotency_in_progress",
                    headers={"Retry-After": str(outcome_idem.retry_after_s)},
                )
            if outcome_idem.state is IdempotencyState.REPLAY and outcome_idem.stored is not None:
                return _replay_response(outcome_idem.stored)
            claim_lease = idempotency.lease(
                identity.sub,
                idem_key,
                fp,
                outcome_idem.claim_id,
            )

        assembled_response: Response | None = None

        async def _complete_idempotency(outcome_exec: ExecutionOutcome) -> None:
            nonlocal assembled_response
            assembled_response = _assemble_response(outcome_exec, ctx_req)
            if claim_lease is not None:
                raw_pairs = [
                    (k.decode("latin-1"), v.decode("latin-1"))
                    for k, v in assembled_response.raw_headers
                    if k.decode("latin-1").lower() != "content-length"
                ]
                with stage(ServerTimingStage.IDEMPOTENCY):
                    await claim_lease.complete(
                        status_code=assembled_response.status_code,
                        headers=raw_pairs,
                        body=bytes(assembled_response.body),
                    )

        async with claim_lease if claim_lease is not None else contextlib.nullcontext():
            outcome = await _execute_buffered(
                request,
                ctx_req,
                ctx,
                identity,
                runner,
                body,
                selected_credential=selected_credential,
                allowed_credential_ids=allowed_credential_ids,
                on_dispatched=claim_lease.mark_dispatched if claim_lease is not None else None,
                on_pre_send_error=(
                    claim_lease.mark_pre_send_failure if claim_lease is not None else None
                ),
                on_outcome=_complete_idempotency if claim_lease is not None else None,
            )

        return (
            assembled_response
            if assembled_response is not None
            else _assemble_response(outcome, ctx_req)
        )
    except CredentialBindingExpiredError as exc:
        # Losing the race for a binding's last use ends it mid-call, before
        # anything is sent upstream: hold the call for renewal exactly as a
        # binding found ended up front would, when it can be held at all.
        if not _renewable(ctx, identity, exc):
            raise
        return await _hold_call(
            request,
            ctx_req,
            ctx,
            identity,
            credential_id=exc.ended_credential_id or "",
            allowed_credential_ids=[exc.ended_credential_id or ""],
            matched_rule_id=None,
            ended=exc,
            cookie_scope=format_cookie_scope_key(identity.sub, exc.ended_credential_id),
        )
    finally:
        reset_current_cookie_scope(cookie_scope_token)


async def _release_late_claim(
    claim: asyncio.Future[IdempotencyOutcome],
    store: SharedStateIdempotencyStore,
    caller: str,
    key: str,
    fingerprint: str,
) -> None:
    """Give back an idempotency claim that landed after its request timed out."""
    try:
        outcome = await claim
    except Exception:
        return  # the claim write failed: there is nothing to release
    if outcome.state is IdempotencyState.FRESH:
        await store.release(caller, key, fingerprint, claim_id=outcome.claim_id)


async def _begin_idempotency_within_deadline(
    store: SharedStateIdempotencyStore,
    caller: str,
    key: str,
    fingerprint: str,
    *,
    background_tasks: BackgroundTaskRegistry | None,
    release_timeout_s: float,
) -> IdempotencyOutcome:
    """Claim the idempotency key, but not past the request deadline.

    The claim write cannot be undone by cancelling it, so it runs shielded. If
    the deadline passes first the caller gets the deadline error, and a claim
    that lands afterwards is released by a supervised background task, as it is
    when the request is cancelled (e.g. the client disconnects): nothing
    was sent, so a retry must be able to claim the key at once instead of
    waiting out the pending TTL.
    """
    claim = asyncio.ensure_future(store.begin(caller, key, fingerprint))
    try:
        return await within_deadline(asyncio.shield(claim))
    except (RequestDeadlineExpiredError, asyncio.CancelledError):
        # Cancellation (a client disconnect, a server shutdown) leaves the shielded
        # write running just as the deadline does, so both hand it to cleanup. The
        # exception is re-raised, so a cancellation carries on.
        spawned = background_tasks is not None and background_tasks.spawn(
            _release_late_claim(claim, store, caller, key, fingerprint),
            kind="idempotency_late_claim_release",
            timeout_s=release_timeout_s,
        )
        if not spawned:
            logger.warning("idempotency_late_claim_not_released", reason="no_background_registry")
        raise


def _ensure_predispatch_budget(ctx: Context) -> None:
    """Refuse to dispatch once the request deadline has passed (nothing has been sent)."""
    ensure_not_expired()


async def _execute_buffered(
    request: Request,
    ctx_req: ExecuteRequestContext,
    ctx: Context,
    identity: Identity,
    runner: UpstreamRunner,
    body: bytes | None,
    *,
    selected_credential: ResolvedCredential | None = None,
    allowed_credential_ids: list[str] | None = None,
    on_dispatched: Callable[[], None] | None = None,
    on_pre_send_error: Callable[[], None] | None = None,
    on_outcome: Callable[[ExecutionOutcome], Awaitable[None]] | None = None,
) -> ExecutionOutcome:
    """Inject credentials, run the buffered upstream call, and persist its record.

    Injection commits ``credential.accessed`` before the material is used (the
    ``CredentialService.inject`` contract). No admin transaction is open across
    the upstream call: ``run_execution`` opens one for the execution record only
    after the call returns or raises, so a slow upstream never pins an admin
    connection (or, on SQLite, the database write lock).
    """
    credential_name = request.headers.get("jentic-credential-name")
    with stage(ServerTimingStage.CRED):
        injection = await _resolve_credentials(
            ctx_req,
            ctx,
            identity,
            credential_name,
            preresolved=selected_credential,
            allowed_credential_ids=allowed_credential_ids,
            credential_id=request.headers.get("jentic-credential-id"),
        )
        set_current_cookie_scope(format_cookie_scope_key(identity.sub, injection.credential_id))
        ctx_req.upstream_url, forwarded = _apply_injection(
            ctx_req.upstream_url,
            injection,
            request,
            ctx_req.server_variable_defaults,
            actor_id=identity.sub,
            credential_id=injection.credential_id,
        )
    ctx_req.credential_id = injection.credential_id
    ctx_req.credential_name = injection.credential_name
    if injection.server_variables or ctx_req.server_variable_defaults:
        # Resolves the credential's host (DNS): bounded like every pre-dispatch wait.
        await within_deadline(_check_egress(ctx_req.upstream_url, ctx))
    # The request deadline is the cutoff for everything before dispatch. The upstream
    # call then gets the runner's own full budget, so slow credentials cannot shrink it.
    # Checked before the use is taken, so a refused call never spends quota; taking
    # the use is itself deadline-bound and rolls back if the time runs out.
    _ensure_predispatch_budget(ctx)
    await _take_use(ctx_req, ctx, identity, injection)

    broker = _resolve_broker(request, runner)
    return await run_execution(
        ctx_req,
        body=body,
        headers=forwarded,
        admin_db=ctx.admin_db,
        timeout=ctx.config.broker.upstream_timeout_s,
        broker=broker,
        actor_id=identity.sub,
        actor_type=identity.actor_type.value,
        origin=identity.origin.value,
        security_config=ctx.config.security,
        repeated_failure_counter=get_repeated_failure_counter(request),
        signing=injection.signing,
        on_dispatched=on_dispatched,
        on_pre_send_error=on_pre_send_error,
        on_outcome=on_outcome,
        on_unmapped_failure=_unmapped_failure_recorder(request, ctx, ctx_req, identity),
        is_server_error=_server_error_classifier(request.app),
    )


async def _handle_streaming(
    request: Request,
    ctx_req: ExecuteRequestContext,
    ctx: Context,
    identity: Identity,
    runner: StreamingUpstreamRunner,
    upstream_cfg: UpstreamClientConfig,
    *,
    preresolved: ResolvedCredential | None = None,
    allowed_credential_ids: list[str] | None = None,
) -> Response:
    """Sync, non-idempotent streaming passthrough.

    Same credential resolution + header assembly as the buffered path, but the
    upstream body streams straight to the client (no whole-buffering) under the
    response-size cap + transfer deadline + client-disconnect teardown owned by
    ``open_streaming_response``.

    Persistence is best-effort and never holds the response: once the
    streaming body ends — completed, failed mid-body, or cut off by a client
    disconnect — or the stream ends before its response headers (it fails to
    open or is cancelled, recording a FAILED outcome with no upstream status),
    the completion callback schedules ``_persist_streaming_outcome`` exactly
    once on the app's background-task registry and returns, once the request
    has released its admission slot. Neither an aborted response's connection
    nor a pre-header 5xx — a circuit-open fast-fail included — waits on the
    database. A DB failure, timeout or shutdown cancellation is logged +
    counted and never affects the response.
    """
    with stage(ServerTimingStage.BODY):
        body = await _read_request_body(request, ctx_req.method, ctx)
    credential_name = request.headers.get("jentic-credential-name")
    with stage(ServerTimingStage.CRED):
        injection = await _resolve_credentials(
            ctx_req,
            ctx,
            identity,
            credential_name,
            preresolved=preresolved,
            allowed_credential_ids=allowed_credential_ids,
            credential_id=request.headers.get("jentic-credential-id"),
        )
        set_current_cookie_scope(format_cookie_scope_key(identity.sub, injection.credential_id))
        ctx_req.upstream_url, forwarded = _apply_injection(
            ctx_req.upstream_url,
            injection,
            request,
            ctx_req.server_variable_defaults,
            actor_id=identity.sub,
            credential_id=injection.credential_id,
        )
    ctx_req.credential_id = injection.credential_id
    ctx_req.credential_name = injection.credential_name
    if injection.server_variables or ctx_req.server_variable_defaults:
        # Resolves the credential's host (DNS): bounded like every pre-dispatch wait.
        await within_deadline(_check_egress(ctx_req.upstream_url, ctx))
    _ensure_predispatch_budget(ctx)
    await _take_use(ctx_req, ctx, identity, injection)

    execution_id = mint_execution_id()
    started_at = datetime.now(UTC)
    runner_request = RunnerRequest(
        method=ctx_req.method,
        url=ctx_req.upstream_url,
        headers=forwarded,
        body=body,
        timeout_s=ctx.config.broker.upstream_timeout_s,
        signing=injection.signing,
    )

    background_tasks = get_background_tasks(request.app)
    persist_timeout_s = ctx.config.broker.streaming_persist_timeout_s
    persisted = False

    async def _persist_callback(outcome: StreamingOutcome) -> None:
        # One record per execution id, whichever delivery comes first. The
        # default broker delivers once; an injected broker that delivers again
        # breaks the seam's contract, so the drop is logged, not silent.
        nonlocal persisted
        if persisted:
            logger.warning(
                "streaming_outcome_duplicate_ignored",
                execution_id=outcome.execution_id,
                trace_id=ctx_req.trace_id,
            )
            return
        persisted = True
        persist = _persist_streaming_outcome(
            outcome,
            ctx,
            ctx_req,
            started_at,
            identity.sub,
            identity.actor_type.value,
            origin=identity.origin.value,
            repeated_failure_counter=get_repeated_failure_counter(request),
        )
        if background_tasks is None:
            # An app built without a registry (a bare test app) writes inline,
            # still bounded; every app from ``create_surface_app`` has one.
            async with asyncio.timeout(persist_timeout_s):
                await persist
            return
        background_tasks.spawn(
            persist,
            kind="streaming_execution_persist",
            timeout_s=persist_timeout_s,
            log_fields={"execution_id": outcome.execution_id, "trace_id": ctx_req.trace_id},
        )

    broker = _resolve_broker(request, runner)
    # Returns once the upstream response headers are in; the body (and its
    # persistence) follow after this response's headers are sent, so the
    # streaming upstream stage is the header wait and persist is absent.
    with stage(ServerTimingStage.UPSTREAM):
        return await broker.execute_streaming(
            runner,
            runner_request,
            ctx_req,
            execution_id,
            transfer_deadline_s=upstream_cfg.transfer_deadline_s,
            background_callback=_persist_callback,
        )


def _region_mismatch_hint(status_code: int, ctx_req: ExecuteRequestContext) -> str | None:
    """The region-mismatch hint for a templated-host API's upstream 401/403 (#638).

    Returns ``None`` when it does not apply. The hint is surfaced via the
    ``Jentic-Hint`` response header — the mirrored upstream body is left verbatim
    (the passthrough invariant).
    """
    if status_code in (401, 403) and ctx_req.has_server_variable:
        return REGION_MISMATCH_HINT
    return None


def _set_raw_response_headers(
    response: Response, header_items: Sequence[tuple[str, str]]
) -> Response:
    """Populate ``response.raw_headers`` preserving repeated fields and ``content-length``."""
    encoded: list[tuple[bytes, bytes]] = []
    has_content_type = any(k.lower() == "content-type" for k, _ in header_items)
    has_content_length = any(k.lower() == "content-length" for k, _ in header_items)
    for raw_k, raw_v in response.raw_headers:
        lower_k = raw_k.lower()
        if (lower_k == b"content-type" and not has_content_type) or (
            lower_k == b"content-length" and not has_content_length
        ):
            encoded.append((raw_k, raw_v))
    for k, v in header_items:
        encoded.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    response.raw_headers = encoded
    if hasattr(response, "_headers"):
        delattr(response, "_headers")
    return response


def _assemble_response(outcome: ExecutionOutcome, ctx_req: ExecuteRequestContext) -> Response:
    result = outcome.result
    metadata = _metadata_headers(ctx_req, outcome.context.execution_id)
    metadata[JenticHeader.UPSTREAM_STATUS.value] = str(result.status_code)
    if outcome.error_origin is not None:
        metadata[JenticHeader.ERROR_ORIGIN.value] = outcome.error_origin.value
    hint = _region_mismatch_hint(result.status_code, ctx_req)
    if hint is not None:
        metadata[JenticHeader.HINT.value] = hint

    passthrough = passthrough_response_headers(result.headers, upstream_url=ctx_req.upstream_url)
    meta_lower = {k.lower() for k in metadata}
    guard = get_current_reflection_guard()
    suppress_body = bool(guard is not None and guard.secrets and 300 <= result.status_code < 400)
    suppressed_headers = {"content-encoding", "content-type"} if suppress_body else set()
    raw_items = [
        (k, v)
        for k, v in passthrough.raw_headers
        if k.lower() not in meta_lower and k.lower() not in suppressed_headers
    ] + list(metadata.items())
    response = Response(
        content=b"" if suppress_body else result.body,
        status_code=result.status_code,
        media_type=None if suppress_body else result.content_type,
    )
    return _set_raw_response_headers(response, raw_items)


def _replay_response(stored: StoredResponse) -> Response:
    """Re-emit a stored idempotent response, tagged ``Idempotent-Replayed: true``.

    The stored headers (which already carry the original ``Jentic-*`` metadata)
    were scrubbed of sensitive values + body-encoding headers on the original
    completion; an oversized original (``body_omitted``) replays its
    status/headers with an empty body and a marker header so the caller knows the
    body wasn't cached (the no-duplicate-side-effect guarantee still held).
    """
    # A replay re-emits a passthrough body, so it carries the passthrough
    # Cache-Control whatever the stored record holds (#1835).
    source_items = (
        list(stored.header_items) if stored.header_items else list(stored.headers.items())
    )
    dropped = {"cache-control"}
    if stored.body_omitted:
        dropped.add("content-length")
        dropped.add("content-encoding")
    raw_items = [(k, v) for k, v in source_items if k.lower() not in dropped]
    raw_items.append((JenticHeader.IDEMPOTENT_REPLAYED.value, "true"))
    raw_items.append(("cache-control", PASSTHROUGH_CACHE_CONTROL))
    if stored.body_omitted:
        raw_items.append((JenticHeader.IDEMPOTENCY_BODY_OMITTED.value, "true"))
    response = Response(
        content=stored.body,
        status_code=stored.status_code,
    )
    return _set_raw_response_headers(response, raw_items)


def _extract_request_auth_lineage(
    request: Request, identity: Identity
) -> tuple[str | None, str | None]:
    """Derive ``(auth_token_sha256, auth_method)`` from ``identity`` or raw request headers."""
    if identity.auth_token_sha256 is not None:
        return identity.auth_token_sha256, identity.auth_method
    raw = request.headers.get("x-jentic-api-key")
    if not raw:
        auth_header = request.headers.get("authorization") or ""
        if auth_header.startswith("Bearer "):
            raw = auth_header.removeprefix("Bearer ")
    if raw:
        if raw.startswith("at_"):
            return hashlib.sha256(raw.encode()).hexdigest(), "access_token"
        if raw.startswith(("jak_", "jntc_live_")):
            return hashlib.sha256(raw.encode()).hexdigest(), "api_key"
    return None, identity.auth_method


def _async_job_payload(
    ctx_req: ExecuteRequestContext,
    *,
    execution_id: str,
    origin: str,
    selected_credential_id: str | None = None,
    allowed_credential_ids: list[str] | None = None,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    inbound_cookie_enc: str | None = None,
    identity: Identity | None = None,
    auth_token_sha256: str | None = None,
    auth_method: str | None = None,
    oauth_client_id: str | None = None,
    oauth_grant_id: str | None = None,
    session_generation: int | None = None,
) -> dict[str, Any]:
    """Build the job payload for an async (202) execution.

    ``headers`` are the request headers the run replays (see
    ``REPLAY_HEADERS``) — without them a JSON body would reach the upstream
    with no ``Content-Type``. ``inbound_cookie_enc`` is the caller's
    ``Cookie`` as platform-key ciphertext (see :func:`_captured_cookie`); the
    worker decrypts it and applies it like the sync route.

    A standalone builder so the payload contract is unit-testable at the
    producer: the worker seams (handler forwarding, executor rebuild) each
    have their own pins, and this is the third leg.
    """
    payload: dict[str, Any] = {
        "execution_id": execution_id,
        "upstream_url": ctx_req.upstream_url,
        "method": ctx_req.method,
        "trace_id": ctx_req.trace_id,
        "operation": ctx_req.operation.model_dump() if ctx_req.operation else None,
        "api_vendor": ctx_req.api_vendor,
        "api_name": ctx_req.api_name,
        "api_version": ctx_req.api_version,
        "origin": origin,
    }
    if selected_credential_id is not None:
        payload["credential_id"] = selected_credential_id
    if allowed_credential_ids is not None:
        payload["allowed_credential_ids"] = allowed_credential_ids
    if ctx_req.pinned_revisions:
        payload["pinned_revisions"] = ctx_req.pinned_revisions
    if ctx_req.server_variables:
        payload["server_variables"] = ctx_req.server_variables
    if ctx_req.server_variable_defaults:
        payload["server_variable_defaults"] = ctx_req.server_variable_defaults
    if ctx_req.server_variables_unresolved:
        payload["server_variables_unresolved"] = True
    if body:
        payload["body_b64"] = base64.b64encode(body).decode()
    if headers:
        payload["headers"] = dict(headers)
    if inbound_cookie_enc:
        payload[INBOUND_COOKIE_PAYLOAD_KEY] = inbound_cookie_enc
        if not ctx_req.server_variables_unresolved:
            payload["inbound_cookie_scoped"] = True
    effective_token_sha = (
        auth_token_sha256
        if auth_token_sha256 is not None
        else (identity.auth_token_sha256 if identity is not None else None)
    )
    effective_auth_method = (
        auth_method
        if auth_method is not None
        else (identity.auth_method if identity is not None else None)
    )
    effective_client_id = (
        oauth_client_id
        if oauth_client_id is not None
        else (identity.oauth_client_id if identity is not None else None)
    )
    effective_grant_id = (
        oauth_grant_id
        if oauth_grant_id is not None
        else (identity.oauth_grant_id if identity is not None else None)
    )
    effective_sgen = (
        session_generation
        if session_generation is not None
        else (identity.session_generation if identity is not None else None)
    )
    if effective_token_sha is not None:
        payload["auth_token_sha256"] = effective_token_sha
    if effective_auth_method is not None:
        payload["auth_method"] = effective_auth_method
    if effective_client_id is not None:
        payload["oauth_client_id"] = effective_client_id
    if effective_grant_id is not None:
        payload["oauth_grant_id"] = effective_grant_id
    if effective_sgen is not None:
        payload["session_generation"] = effective_sgen
    if identity is not None and identity.expires_at is not None:
        payload["auth_expires_at"] = identity.expires_at.isoformat()
    return payload


async def _captured_cookie(
    request: Request,
    ctx: Context,
    *,
    execution_id: str,
    upstream_url: str | None = None,
    server_variables_unresolved: bool = False,
    scope_key: str | None = None,
) -> str | None:
    """The caller's ``Cookie`` encrypted for an async or held job payload.

    The job sits in the admin DB until a worker claims it, so the cookie is
    kept only as platform-key ciphertext. Without an encryption keyset or when
    encryption fails, the request is refused (503) rather than queued without
    the caller's cookies. When the target URL is already resolved, foreign or
    unscoped cookie pairs are filtered at the web edge before encryption.

    ``execution_id`` must be the id persisted on the job row: the worker reads
    the cookie back under that id.
    """
    cookie = _inbound_cookie(request)
    if cookie is None:
        return None
    if not ctx.encryption_enabled:
        logger.error("async_execution_cookie_not_kept", reason="no_encryption_keyset")
        raise AsyncCookieEncryptionUnavailableError(
            "This call carries a Cookie header, but the deployment has no credentials "
            "encryption keyset to keep it at rest (credentials.encryption)",
            type="async_cookie_encryption_unavailable",
            instance=request.url.path,
            pre_send=True,
        )
    if upstream_url and not server_variables_unresolved:
        cookie = filter_inbound_cookie(cookie, upstream_url, scope_key=scope_key)
        if cookie is None:
            return None
    try:
        return await _encrypt_within_deadline(ctx, cookie, execution_id=execution_id)
    except EncryptionUnavailableError as exc:
        logger.error("async_execution_cookie_not_kept", reason="encryption_unavailable")
        raise _cookie_encryption_unavailable(request, exc) from None
    except EncryptionAccessDeniedError as exc:
        logger.error("async_execution_cookie_not_kept", reason="encryption_access_denied")
        raise _cookie_encryption_access_denied(request, exc) from None
    except RequestDeadlineExpiredError:
        raise
    except Exception as exc:
        logger.error("async_execution_cookie_not_kept", reason="encryption_failed")
        raise AsyncCookieEncryptionUnavailableError(
            "This call carries a Cookie header that could not be encrypted at rest",
            type="async_cookie_encryption_unavailable",
            instance=request.url.path,
            pre_send=True,
        ) from exc


async def _encrypt_within_deadline(ctx: Context, cookie: str, *, execution_id: str) -> str:
    """Encrypt *cookie*, giving up when the request's deadline has no time left."""
    return await within_encryption_deadline(
        ctx.encryption.encrypt(cookie, context=cookie_context(execution_id=execution_id)),
        backend=backend_name(ctx.encryption),
    )


def _cookie_encryption_unavailable(
    request: Request, exc: EncryptionUnavailableError
) -> CredentialEncryptionUnavailableError:
    """The retryable 503 for a temporary outage while keeping a queued call's cookie."""
    return encryption_unavailable_error(
        exc,
        detail=(
            f"The encryption backend '{exc.backend}' is temporarily unavailable, so this "
            "call's Cookie header could not be kept at rest and the call was not queued"
        ),
        instance=request.url.path,
    )


def _cookie_encryption_access_denied(
    request: Request, exc: EncryptionAccessDeniedError
) -> CredentialEncryptionAccessDeniedError:
    """The 503 for a denied key request while keeping a queued call's cookie."""
    return encryption_access_denied_error(
        exc,
        detail=(
            f"The encryption backend '{exc.backend}' refused to protect this call's Cookie "
            "header, so the call was not queued"
        ),
        parameters={"backend": exc.backend},
        instance=request.url.path,
    )


def _review_url(ctx: Context, request: Request, approval_id: str) -> str:
    """Absolute URL of the approval's review page in the web UI.

    The UI is served under ``/app`` beside the admin API, so the admin API's
    public origin (``broker.jobs_api_base_url``) wins, then this deployment's
    ``server.public_base_url``, then the request's own origin (combined
    deployment). The URL carries no credential: the reviewer signs in.
    """
    path = review_page_path(approval_id)
    base = ctx.config.broker.jobs_api_base_url or ctx.config.server.public_base_url
    if base:
        return f"{base.rstrip('/')}{path}"
    return build_link(request, path)


def _renewable(ctx: Context, identity: Identity, exc: CredentialBindingExpiredError) -> bool:
    """Whether an ended binding's call can be held for renewal instead of refused.

    Only an agent's call through a binding the resolver named and set to hold
    after it ends (``after_expiry`` ``hold``), and only where a held request
    can be kept (the platform keyset encrypts it).
    """
    return (
        identity.actor_type == ActorType.AGENT
        and bool(exc.ended_credential_id)
        and exc.holds_for_renewal
        and ctx.encryption_enabled
    )


def _renewal_refusal(
    exc: CredentialBindingExpiredError,
    *,
    detail: str,
    extra: dict[str, object],
    directive: AgentDirective | None = None,
) -> CredentialBindingExpiredError:
    """The ended binding's 403, saying why no renewal was filed this time."""
    refusal = CredentialBindingExpiredError(
        f"{exc.detail}; {detail}",
        extra={**exc.extra, **extra},
        directive=directive or exc.directive,
        instance=exc.instance,
    )
    refusal.ended_credential_id = exc.ended_credential_id
    refusal.holds_for_renewal = exc.holds_for_renewal
    return refusal


async def _handle_hold(
    request: Request,
    ctx_req: ExecuteRequestContext,
    ctx: Context,
    identity: Identity,
    authorization: ExecutionAuthorization,
    *,
    cookie_scope: str | None = None,
) -> Response:
    """File (or join) a require-approval hold on the selected credential (:func:`_hold_call`)."""
    return await _hold_call(
        request,
        ctx_req,
        ctx,
        identity,
        credential_id=authorization.selected_credential.credential_id,
        allowed_credential_ids=authorization.allowed_credential_ids,
        matched_rule_id=authorization.matched_rule_id,
        cookie_scope=cookie_scope,
    )


async def _hold_call(
    request: Request,
    ctx_req: ExecuteRequestContext,
    ctx: Context,
    identity: Identity,
    *,
    credential_id: str,
    allowed_credential_ids: list[str],
    matched_rule_id: str | None,
    ended: CredentialBindingExpiredError | None = None,
    cookie_scope: str | None = None,
) -> Response:
    """File (or join) a require-approval hold and answer the 202 held envelope.

    The held job's payload is the async-job payload encrypted with the platform
    key — it can sit for the whole approval TTL — and the worker decrypts it on
    claim. Filing, the approval row and ``execution.approval_requested`` share
    one admin-DB transaction; an identical pending request joins its existing
    hold (even at the cap), and an agent at its pending cap is otherwise denied
    before anything is written. The fingerprint a join matches on includes the
    inbound ``Cookie`` and semantic headers so only semantically identical
    requests join an existing hold.

    With ``ended`` (the 403 for a binding whose policy has ended), the hold is
    a ``grant_renewal``: its reviewer can re-grant the binding and
    run the call. It never counts against the pending cap. When the binding
    already has a pending renewal, or a reviewer denied one and nobody has
    renewed it since, the 403 is raised instead, saying which (with the
    pending review's link).
    """
    kind = HeldExecutionKind.GRANT_RENEWAL if ended is not None else HeldExecutionKind.EXECUTION
    if not ctx.encryption_enabled:
        raise ApprovalHoldUnavailableError(
            "This call needs human approval, but the deployment has no credentials "
            "encryption keyset to keep the held request in (credentials.encryption)",
            type="approval_hold_unavailable",
            instance=request.url.path,
        )
    cfg = ctx.config.held_executions
    parsed_url = urlparse(ctx_req.upstream_url)
    path = parsed_url.path
    execution_id = mint_execution_id()
    with stage(ServerTimingStage.BODY):
        body = await _read_request_body(request, ctx_req.method, ctx)
    token_sha256, auth_method = _extract_request_auth_lineage(request, identity)
    raw_payload = _async_job_payload(
        ctx_req,
        execution_id=execution_id,
        origin=identity.origin.value,
        selected_credential_id=credential_id,
        allowed_credential_ids=allowed_credential_ids,
        body=body,
        headers=replay_headers(request.headers),
        inbound_cookie_enc=await _captured_cookie(
            request,
            ctx,
            execution_id=execution_id,
            upstream_url=ctx_req.upstream_url,
            server_variables_unresolved=ctx_req.server_variables_unresolved,
            scope_key=cookie_scope,
        ),
        identity=identity,
        auth_token_sha256=token_sha256,
        auth_method=auth_method,
    )
    payload: dict[str, object] = {
        ENCRYPTED_PAYLOAD_KEY: await within_encryption_deadline(
            ctx.encryption.encrypt(
                json.dumps(raw_payload), context=held_payload_context(execution_id=execution_id)
            ),
            backend=backend_name(ctx.encryption),
        )
    }
    # Nothing is filed for a request whose caller has already timed out.
    ensure_not_expired()

    async with (
        stage(ServerTimingStage.PERSIST),
        transaction_within_deadline(ctx.admin_db) as session,
    ):
        try:
            hold = await file_hold(
                session,
                agent_id=identity.sub,
                actor_type=identity.actor_type.value,
                credential_id=credential_id,
                matched_rule_id=matched_rule_id,
                api_vendor=ctx_req.api_vendor or "",
                api_name=ctx_req.api_name or "",
                api_version=ctx_req.api_version or "",
                operation_id=ctx_req.operation_id,
                method=ctx_req.method,
                path=path,
                query=parsed_url.query,
                upstream_url=ctx_req.upstream_url,
                body=body,
                headers=request.headers,
                cookie=_inbound_cookie(request),
                trace_id=valid_trace_id_or_none(ctx_req.trace_id),
                execution_id=execution_id,
                payload=payload,
                ttl_seconds=cfg.ttl_seconds,
                max_pending=cfg.max_pending_per_agent,
                kind=kind,
            )
        except RenewalPendingError as exc:
            assert ended is not None
            review = _review_url(ctx, request, exc.approval_id)
            raise _renewal_refusal(
                ended,
                detail=f"a renewal is waiting for review at {review}",
                extra={"held_execution_id": exc.approval_id, "review_url": review},
            ) from exc
        except RenewalDeniedError as exc:
            assert ended is not None
            when = exc.denied_at.strftime("%Y-%m-%d %H:%M UTC")
            raise _renewal_refusal(
                ended,
                detail=(
                    f"the request to renew it timed out unanswered on {when}, which counts "
                    "as denied"
                    if exc.timed_out
                    else f"renewing it was denied on {when}"
                )
                + ": no new renewal can be requested, and only the owner can renew it now, "
                "from the console",
                extra={
                    "renewal_denied_at": exc.denied_at.isoformat(),
                    "renewal_refusal": "timed_out" if exc.timed_out else "denied",
                },
                directive=renewal_refused_directive(
                    vendor=ctx_req.api_vendor or "",
                    name=ctx_req.api_name or "",
                    version=ctx_req.api_version or "",
                    timed_out=exc.timed_out,
                ),
            ) from exc
        except PendingApprovalLimitError as exc:
            raise ApprovalPendingLimitError(
                f"Agent '{identity.sub}' already has {exc.pending} executions pending "
                f"approval (limit {exc.limit})",
                type="approval_pending_limit_reached",
                extra={"pending": exc.pending, "limit": exc.limit},
                directive=approval_pending_limit_directive(pending=exc.pending, limit=exc.limit),
                instance=request.url.path,
            ) from exc
        review_url = _review_url(ctx, request, hold.approval_id)
        if not hold.joined:
            # An identity resolved from a JWT carries no name; read it from the
            # agent row then, so every approval event names the agent alike.
            name = identity.actor_name or await held_agent_name(session, identity.sub)
            agent = summary_label(name, identity.sub)
            summary = f"Agent {agent} wants to {ctx_req.method} {summary_text(path)}"
            if ended is not None:
                summary = (
                    f"Agent {agent}'s access to {ctx_req.api_vendor} has ended; it asks for "
                    f"access to be re-granted for {ctx_req.method} {summary_text(path)}"
                )
            await emit_event_best_effort(
                session,
                type=EventType.EXECUTION_APPROVAL_REQUESTED,
                severity=EventSeverity.WARNING,
                summary=summary,
                requires_action=True,
                trace_id=valid_trace_id_or_none(ctx_req.trace_id),
                execution_id=execution_id,
                job_id=hold.job_id,
                created_by=identity.sub,
                actor_id=identity.sub,
                actor_type=identity.actor_type.value,
                data={
                    "held_execution_id": hold.approval_id,
                    "agent_id": identity.sub,
                    "method": ctx_req.method,
                    "path": path,
                    "api_vendor": ctx_req.api_vendor,
                    "api_name": ctx_req.api_name,
                    "api_version": ctx_req.api_version,
                    "review_url": review_url,
                    "expires_at": hold.expires_at.isoformat(),
                    "kind": kind.value,
                    **(
                        {
                            "credential_id": credential_id,
                            "expired_reason": ended.extra.get("expired_reason"),
                        }
                        if ended is not None
                        else {}
                    ),
                },
            )

    logger.info(
        "execution_held",
        approval_id=hold.approval_id,
        job_id=hold.job_id,
        joined=hold.joined,
        method=ctx_req.method,
        kind=kind.value,
    )
    base = ctx.config.broker.jobs_api_base_url or ""
    held = f"{base}/executions/holds/{hold.approval_id}"
    resp_body = HeldExecutionAcceptedResponse(
        held_execution_id=hold.approval_id,
        review_url=review_url,
        expires_at=hold.expires_at,
        agent_directive=held_execution_directive(
            held_execution_id=hold.approval_id,
            review_url=review_url,
            # A call held because access ended asks for renewal; a retry joining a
            # call the agent already explained is not asked again.
            instruction=(
                GRANT_RENEWAL_AGENT_DIRECTIVE
                if ended is not None
                else HELD_EXPLAINED_AGENT_DIRECTIVE
                if hold.explained
                else HELD_AGENT_DIRECTIVE
            ),
        ),
        links=HeldExecutionAcceptedLinks(
            self_link=held,
            result=f"{held}/result",
            withdraw=f"{held}:withdraw",
            explain=None if hold.explained else f"{held}:explain",
        ),
    )
    return Response(
        content=resp_body.model_dump_json(by_alias=True),
        status_code=202,
        media_type="application/json",
        headers={
            **_metadata_headers(ctx_req, hold.execution_id or execution_id),
            "Preference-Applied": "respond-async",
        },
    )


async def _handle_async(
    request: Request,
    ctx_req: ExecuteRequestContext,
    ctx: Context,
    identity: Identity,
    *,
    selected_credential_id: str | None = None,
    allowed_credential_ids: list[str] | None = None,
    cookie_scope: str | None = None,
) -> Response:
    """Enqueue an async (202) execution. The worker shares the same pipeline.

    The payload carries the injection boundary (``allowed_credential_ids`` —
    the caller's bound credentials) and the selected credential id, so the worker's
    injection replays the same selection under the same boundary (Q-02) —
    rules were already enforced here at the edge.
    """
    execution_id = mint_execution_id()
    with stage(ServerTimingStage.BODY):
        body = await _read_request_body(request, ctx_req.method, ctx)

    token_sha256, auth_method = _extract_request_auth_lineage(request, identity)
    payload = _async_job_payload(
        ctx_req,
        execution_id=execution_id,
        origin=identity.origin.value,
        selected_credential_id=selected_credential_id,
        allowed_credential_ids=allowed_credential_ids,
        body=body,
        headers=replay_headers(request.headers),
        inbound_cookie_enc=await _captured_cookie(
            request,
            ctx,
            execution_id=execution_id,
            upstream_url=ctx_req.upstream_url,
            server_variables_unresolved=ctx_req.server_variables_unresolved,
            scope_key=cookie_scope,
        ),
        identity=identity,
        auth_token_sha256=token_sha256,
        auth_method=auth_method,
    )

    async with (
        stage(ServerTimingStage.PERSIST),
        transaction_within_deadline(ctx.admin_db) as session,
    ):
        job_id = await enqueue_job(
            session,
            JobKind.EXECUTION,
            created_by=identity.sub,
            actor_type=identity.actor_type,
            execution_id=execution_id,
            payload=payload,
        )

    metadata = _metadata_headers(ctx_req, execution_id)
    job_url = build_link(request, f"/jobs/{job_id}")

    resp_body = AsyncQueuedResponse(
        job_id=job_id,
        links=AsyncQueuedResponseLinks(self_link=job_url),
    )
    return Response(
        content=resp_body.model_dump_json(by_alias=True),
        status_code=202,
        media_type="application/json",
        headers={**metadata, "Preference-Applied": "respond-async"},
    )


@router.api_route(
    "/{upstream_url:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
    summary="Execute an upstream API operation",
)
async def proxy(
    upstream_url: str,
    request: Request,
    identity: RequireExecuteAccess,
    credential_deriver: CredentialDeriver,
    agent_rule_evaluator: AgentRuleEvaluatorDep,
    runner: HttpRunnerDep,
    idempotency: IdempotencyStoreDep,
    ctx: Context = Depends(get_ctx),
) -> Response:
    """Proxy a request to a registered upstream API operation."""
    return await _handle(
        request,
        request.method,
        ctx,
        identity,
        credential_deriver,
        agent_rule_evaluator,
        runner,
        idempotency,
    )


# ``switch_toolkit_directive`` is re-exported here for callers that already
# import this router module.
__all__ = ["router", "switch_toolkit_directive"]

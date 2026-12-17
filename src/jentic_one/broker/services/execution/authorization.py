"""Execution authorization — the single policy both execute callers enforce.

The sync execute route and the async worker ("one pipeline, two callers") must
reach the same allow/deny verdict for the same actor, API and operation. This
module owns that verdict: derive the caller's bindings for the discovered API
(direct agent→credential bindings — the legacy toolkit path was deleted in
theme-5 Phase 6b), select the credential, and evaluate
the binding's permission rules — all **before** any secret is decrypted or
audited. A denial raises the broker domain taxonomy
(``broker/core/errors.py``); the web edge maps it to problem+json and the
worker records it on the job result (see :mod:`.queued_authorization`).
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, NoReturn
from urllib.parse import urlparse

import structlog

from jentic_one.broker.core.denial import DenialReason
from jentic_one.broker.core.directives import (
    AgentDirective,
    credential_binding_expired_directive,
    credential_binding_suspended_directive,
    credential_pending_directive,
    direct_action_denied_directive,
    direct_credential_identity_mismatch_directive,
    no_credential_binding_directive,
    suggested_permission_rules,
)
from jentic_one.broker.core.errors import (
    ActionDeniedError,
    BrokerError,
    CredentialBindingExpiredError,
    CredentialBindingSuspendedError,
    CredentialIdentityMismatchError,
    CredentialPendingError,
)
from jentic_one.broker.repos.operation_scope_repo import OperationScopeRepository
from jentic_one.broker.services.credentials.connect_target import resolve_connect_target
from jentic_one.broker.services.credentials.orchestrator import CredentialService
from jentic_one.broker.services.credentials.provisioning import (
    open_edit_provisioning_url,
    open_session_provisioning_url,
)
from jentic_one.broker.services.credentials.resolver import ResolvedCredential
from jentic_one.shared.access_guidance import ConnectTarget
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.broker.protocols import (
    AgentRuleEvaluatorProtocol,
    ConnectableRegistrationSourceProtocol,
    CredentialDerivation,
    CredentialDeriverProtocol,
    EndedBinding,
    RuleEvaluation,
    RuleVerdict,
)
from jentic_one.shared.context import Context
from jentic_one.shared.db.bounded import transaction_within_deadline
from jentic_one.shared.events import emit_event_best_effort, valid_trace_id_or_none
from jentic_one.shared.iso_duration import format_iso_duration
from jentic_one.shared.metrics import get_meter
from jentic_one.shared.models.api_identity import CredentialScope, canonical_credential_scope
from jentic_one.shared.models.events import EventSeverity, EventType
from jentic_one.shared.permissions.evaluation import PathDivergence
from jentic_one.shared.permissions.operation_resolution import (
    colliding_spec_operation_ids,
    resolve_live_operation,
)
from jentic_one.shared.schemas import APIReference
from jentic_one.shared.url_path import has_ambiguous_traversal, normalize_path

logger = structlog.get_logger(__name__)

_meter = get_meter("broker")
# Denial observability (theme-5): every authorization denial increments this
# counter with a closed-enum ``reason`` (DenialReason) + the API ``vendor`` and
# the authorization ``mode`` (always ``direct`` since Phase 6b removed the
# toolkit path; the label survives so dashboards keep their shape), so denials
# can be watched as a rate delta per reason rather than grepping summaries.
_authz_denied = _meter.create_counter(
    "broker.authorization.denied",
    description="Execute requests denied by the authorization layer, by reason",
)


def _api_connect_enabled(ctx: Context) -> bool:
    """Whether connect sessions may target any registry API on this deployment.

    Mirrors the control-plane gate (``control.connect.manual_flows_enabled``)
    so a directive only suggests ``jentic connect --api`` where ``:connect``
    accepts it; off, the off-registry ask stays with the operator.
    """
    return ctx.config.control.connect.manual_flows_enabled


def _empty_credential_derivation_denial(
    d: CredentialDerivation,
    api: APIReference,
    *,
    instance: str,
    connect: ConnectTarget | None = None,
    suggested_rules: list[dict[str, Any]] | None = None,
    provisioning_url: str | None = None,
    connect_api: bool = False,
) -> BrokerError:
    """Pick the right denial for an empty credential derivation (direct path).

    Two cases, each with its own ``detail`` so the problem+json ``type`` and ``detail``
    never tell different stories:

    - Bound + a bound credential is a near-miss for the API → the credential's
      identity does not cover the operation (#747/#748 twin). Fix the
      *credential*, never request another binding.
    - Otherwise → ``no_credential_binding``, whose recovery (grant a binding
      vs. provision a credential first) is chosen by
      :func:`no_credential_binding_directive` from whether any credential
      serves the API at all.
    """
    if d.agent_bound_any and not d.api_served and d.identity_mismatch is not None:
        _authz_denied.add(
            1,
            {
                "reason": DenialReason.CREDENTIAL_IDENTITY_MISMATCH.value,
                "mode": "direct",
                "vendor": api.vendor,
            },
        )
        return CredentialIdentityMismatchError(
            "A bound credential's identity does not cover this API",
            type="credential_identity_mismatch",
            instance=instance,
            directive=direct_credential_identity_mismatch_directive(mismatch=d.identity_mismatch),
        )
    _authz_denied.add(
        1,
        {
            "reason": DenialReason.NO_CREDENTIAL_BINDING.value,
            "mode": "direct",
            "vendor": api.vendor,
        },
    )
    return ActionDeniedError(
        "No credential binding for this API",
        type="no_credential_binding",
        instance=instance,
        directive=no_credential_binding_directive(
            vendor=api.vendor,
            name=api.name,
            version=api.version,
            api_served=d.api_served,
            connect=connect,
            suggested_rules=suggested_rules,
            provisioning_url=provisioning_url,
            connect_api=connect_api,
        ),
    )


def _suspended_binding_denial(api: APIReference, *, instance: str) -> BrokerError:
    """The denial for an agent whose binding covering the API is suspended.

    Checked before the other empty-set cases: the suspension is why the call
    has no credential, and its recovery is the operator's alone, so the
    directive carries no connect suggestion (and no connect target or open
    session is looked up for it).
    """
    _authz_denied.add(
        1,
        {
            "reason": DenialReason.CREDENTIAL_BINDING_SUSPENDED.value,
            "mode": "direct",
            "vendor": api.vendor,
        },
    )
    return CredentialBindingSuspendedError(
        "The credential binding for this API is suspended",
        instance=instance,
        directive=credential_binding_suspended_directive(
            vendor=api.vendor, name=api.name, version=api.version
        ),
    )


#: The denial's detail for each limit that can end a binding.
_EXPIRED_DETAIL = {
    "end_date": "The credential binding for this API has expired: its end date passed",
    "idle": "The credential binding for this API has expired: it went unused for its idle limit",
    "uses": "The credential binding for this API has expired: its uses have run out",
}


def _ended_binding_for(
    ended: tuple[EndedBinding, ...],
    *,
    credential_id: str | None,
    credential_name: str | None,
) -> EndedBinding | None:
    """The ended binding this call is for, or ``None`` when that is not certain.

    The caller's selector decides, as it would among live bindings:
    ``Jentic-Credential-Id``, then ``Jentic-Credential-Name`` (unique names
    only). With no selector, only a lone eligible binding is it. A binding
    whose credential is inactive is never chosen: it could not run once
    renewed. ``None`` means no hold: a renewal must never be reviewed, or run,
    against an account the call did not name.
    """
    eligible = [e for e in ended if e.active]
    if credential_id:
        return next((e for e in eligible if e.credential_id == credential_id), None)
    if credential_name:
        named = [e for e in eligible if e.name == credential_name]
        return named[0] if len(named) == 1 else None
    return eligible[0] if len(eligible) == 1 else None


def _expired_binding_denial(
    api: APIReference,
    *,
    instance: str,
    reason: str | None = None,
    credential_id: str | None = None,
    holds: bool = True,
    renewal_period: int | None = None,
    candidates: tuple[EndedBinding, ...] = (),
) -> CredentialBindingExpiredError:
    """The denial for an agent whose binding covering the API has ended.

    Like the suspended case, its recovery is the operator's alone (a renewal),
    so the directive carries no connect suggestion. ``expired_reason`` names
    the limit that ended it, so the operator knows what renewing must change.
    ``credential_id`` is the binding a renewal hold may be filed for; without
    one (several ended bindings and no selector naming one), ``candidates``
    are listed so the agent can name the account it means.
    """
    _authz_denied.add(
        1,
        {
            "reason": DenialReason.CREDENTIAL_BINDING_EXPIRED.value,
            "mode": "direct",
            "vendor": api.vendor,
        },
    )
    detail = _EXPIRED_DETAIL.get(reason or "", "The credential binding for this API has expired")
    extra: dict[str, object] = {"expired_reason": reason} if reason else {}
    if renewal_period is not None:
        # What a renewal would grant, so the agent can tell its operator.
        extra["renewal_period"] = format_iso_duration(renewal_period)
    if credential_id is None and len(candidates) > 1:
        detail = (
            "Several of your credential bindings for this API have expired; name the one "
            "you mean with Jentic-Credential-Id"
        )
        extra["expired_credentials"] = [
            {"credential_id": c.credential_id, "name": c.name, "expired_reason": c.reason}
            for c in candidates
        ]
    error = CredentialBindingExpiredError(
        detail,
        extra=extra or None,
        instance=instance,
        directive=credential_binding_expired_directive(
            vendor=api.vendor, name=api.name, version=api.version
        ),
    )
    error.ended_credential_id = credential_id
    error.holds_for_renewal = holds
    return error


def _pending_credential_denial(
    api: APIReference, *, instance: str, provisioning_url: str | None
) -> BrokerError:
    """The denial for a bound credential whose connect flow is incomplete."""
    _authz_denied.add(
        1,
        {
            "reason": DenialReason.CREDENTIAL_PENDING.value,
            "mode": "direct",
            "vendor": api.vendor,
        },
    )
    return CredentialPendingError(
        "The bound credential is waiting for its connection to be completed",
        instance=instance,
        directive=credential_pending_directive(
            vendor=api.vendor,
            name=api.name,
            version=api.version,
            provisioning_url=provisioning_url,
        ),
    )


async def _emit_credential_binding_unserved(
    ctx: Context, *, api: APIReference, identity: Identity, trace_id: str | None = None
) -> None:
    """Emit ``CREDENTIAL_BINDING_UNSERVED`` best-effort (direct-path twin).

    Fires once per denied execute request when nothing serves the API at all —
    the operator-attention case (a credential must be provisioned before any
    binding can be granted). The caller's own retry loop will re-emit —
    acceptable at WARNING severity, and consistent with how
    ``CREDENTIAL_NOT_PROVISIONED`` (424) emits per attempt.
    """
    api_id = "/".join(part for part in (api.vendor, api.name) if part) or api.vendor
    summary = f"No credential serves API '{api_id}' — provision one to enable binding."
    try:
        async with transaction_within_deadline(ctx.admin_db) as session:
            await emit_event_best_effort(
                session,
                type=EventType.CREDENTIAL_BINDING_UNSERVED,
                severity=EventSeverity.WARNING,
                summary=summary,
                trace_id=valid_trace_id_or_none(trace_id),
                created_by=identity.sub,
                actor_id=identity.sub,
                actor_type=identity.actor_type.value,
                data={
                    "api": {
                        "vendor": api.vendor,
                        "name": api.name,
                        "version": api.version,
                    },
                },
            )
    except Exception:
        logger.warning(
            "telemetry_emit_failed",
            event_type=EventType.CREDENTIAL_BINDING_UNSERVED,
            exc_info=True,
        )


async def derive_credential_bindings(
    *,
    deriver: CredentialDeriverProtocol,
    identity: Identity,
    api: APIReference,
    instance: str,
    ctx: Context,
    method: str = "",
    path: str = "",
    trace_id: str | None = None,
    operation_id: str | None = None,
    operation_path: str | None = None,
    connect_registrations: ConnectableRegistrationSourceProtocol | None = None,
    credential_id: str | None = None,
    credential_name: str | None = None,
) -> CredentialDerivation:
    """Derive the caller's credential-binding candidates for this execution.

    ``0 → 403`` (no binding / suspended binding / credential identity
    mismatch). An unserved API emits ``CREDENTIAL_BINDING_UNSERVED``; a served
    API with no binding emits ``PBAC_DENIED`` with the actor, API and operation
    template. Candidate *selection* among
    ``N ≥ 1`` (name header → most-specific-wins → ``Jentic-Credential-Id``
    tie-breaker → 409) is owned by ``CredentialService.select``, which shares
    the resolver with injection so selection and injection can never disagree.

    Non-agent actors (users) follow the **same** derivation rule — no
    implicit bypass. Retired toolkit keys resolve as their successor agents
    and derive here like any other caller.

    ``method`` / ``path`` are the denied request's, for the directive's
    ``suggested_rules``. The connect target is resolved (``config`` entries,
    then active shared OAuth-app registrations via ``connect_registrations``)
    only on the denial path, before the denial is built.
    """
    assert api.vendor and api.name and api.version, (
        "derive_credential_bindings requires a concrete discovered API identity"
    )
    derivation = await deriver.derive_credentials(
        agent_id=identity.sub,
        vendor=api.vendor,
        name=api.name,
        version=api.version,
    )
    if not derivation.credentials:
        if derivation.binding_suspended:
            raise _suspended_binding_denial(api, instance=instance)
        if derivation.binding_expired:
            chosen = _ended_binding_for(
                derivation.ended_bindings,
                credential_id=credential_id,
                credential_name=credential_name,
            )
            raise _expired_binding_denial(
                api,
                instance=instance,
                reason=chosen.reason if chosen else derivation.expired_reason,
                credential_id=chosen.credential_id if chosen else None,
                holds=chosen.holds if chosen else False,
                renewal_period=chosen.renewal_period if chosen else None,
                candidates=tuple(e for e in derivation.ended_bindings if e.active),
            )
        if derivation.binding_pending:
            raise _pending_credential_denial(
                api,
                instance=instance,
                provisioning_url=await open_session_provisioning_url(
                    ctx, identity=identity, api=api
                ),
            )
        denial = _empty_credential_derivation_denial(
            derivation,
            api,
            instance=instance,
            connect=await resolve_connect_target(ctx, api, registrations=connect_registrations),
            suggested_rules=suggested_permission_rules(method=method, path=path),
            provisioning_url=await open_session_provisioning_url(ctx, identity=identity, api=api),
            connect_api=_api_connect_enabled(ctx),
        )
        # The operator-visible pre-binding signal fires only for the plain
        # no-binding + nothing-serves case — an identity mismatch already has
        # its own actionable diagnostic.
        if not derivation.api_served and isinstance(denial, ActionDeniedError):
            await _emit_credential_binding_unserved(
                ctx, api=api, identity=identity, trace_id=trace_id
            )
        elif derivation.api_served and isinstance(denial, ActionDeniedError):
            await _emit_pbac_denied(
                ctx,
                identity=identity,
                api=api,
                reason=DenialReason.NO_CREDENTIAL_BINDING,
                summary="Operation denied: no credential binding covers this API",
                trace_id=trace_id,
                operation_id=operation_id,
                operation_method=method or None,
                operation_path=operation_path,
            )
        raise denial
    if credential_id and not any(c.credential_id == credential_id for c in derivation.credentials):
        # Another binding is live, but the call names one that has ended: say so
        # (and hold it for renewal) rather than reporting it as an unknown id.
        named = next(
            (e for e in derivation.ended_bindings if e.active and e.credential_id == credential_id),
            None,
        )
        if named is not None:
            raise _expired_binding_denial(
                api,
                instance=instance,
                reason=named.reason,
                credential_id=named.credential_id,
                holds=named.holds,
                renewal_period=named.renewal_period,
            )
    return derivation


@dataclass(frozen=True, slots=True)
class ExecutionAuthorization:
    """An allowed-or-held execution's authorization outcome.

    ``allowed_credential_ids`` is the injection boundary (the caller's bound
    credentials for the API) — only these ids may resolve at injection, and an
    empty list resolves nothing. ``selected_credential`` is the credential
    already selected among them.

    ``verdict`` is the tri-state rule result. ALLOW proceeds to execution;
    REQUIRE_APPROVAL routes to the hold path; DENY never reaches here (it
    raises ``ActionDeniedError`` inside ``authorize_execution``).

    ``matched_rule_id`` carries the primary key of the rule that fired when the
    verdict is REQUIRE_APPROVAL — recorded on the ``held_executions`` row.
    """

    allowed_credential_ids: list[str]
    selected_credential: ResolvedCredential
    verdict: RuleVerdict = RuleVerdict.ALLOW
    matched_rule_id: str | None = None


#: One divergence warning per (binding, rule, kind) per window — an agent
#: retrying a denied call must not flood the logs. The counter still counts
#: every occurrence.
_DIVERGENCE_LOG_WINDOW_SECONDS = 300.0
_DIVERGENCE_LOG_MAX_KEYS = 4096
_divergence_last_logged: OrderedDict[tuple[str, str | None, str, int, str], float] = OrderedDict()

_base_path_divergence = _meter.create_counter(
    "broker.authorization.base_path_divergence",
    description=(
        "Requests whose verdict differs from pre-#1424 full-upstream-path matching "
        "because of a rule written with the server base path, by kind"
    ),
)


def _should_log_divergence(key: tuple[str, str | None, str, int, str]) -> bool:
    now = time.monotonic()
    last = _divergence_last_logged.get(key)
    if last is not None and now - last < _DIVERGENCE_LOG_WINDOW_SECONDS:
        return False
    _divergence_last_logged[key] = now
    _divergence_last_logged.move_to_end(key)
    while len(_divergence_last_logged) > _DIVERGENCE_LOG_MAX_KEYS:
        _divergence_last_logged.popitem(last=False)
    return True


def _report_base_path_divergence(
    divergence: PathDivergence,
    *,
    agent_id: str,
    credential_id: str,
    rule_set_id: str | None,
    api: APIReference,
    method: str,
    operation_id: str | None,
) -> None:
    """Name a rule still written with the server base path (#1424 upgrade).

    Diagnostic only — the verdict is already decided. Logs identifiers and
    the offending rule's own (operator-authored) pattern, never the concrete
    request path, which can carry user data.
    """
    _base_path_divergence.add(1, {"kind": divergence.kind.value, "vendor": api.vendor})
    if not _should_log_divergence(
        (agent_id, rule_set_id, credential_id, divergence.rule_index, divergence.kind.value)
    ):
        return
    logger.warning(
        "rule_written_with_server_base_path",
        kind=divergence.kind.value,
        agent_id=agent_id,
        credential_id=credential_id,
        rule_set_id=rule_set_id,
        rule_position=divergence.rule_index + 1,
        rule_path=divergence.rule_path,
        vendor=api.vendor,
        api_name=api.name,
        api_version=api.version,
        method=method,
        operation_id=operation_id,
        actionable_step=(
            "This rule matches the full upstream path (server base path included) "
            "but rules are evaluated on the spec-relative path. Run "
            "'jentic_one rewrite-rule-base-paths --diff-only' and fix the rule."
        ),
    )


async def _emit_pbac_denied(
    ctx: Context,
    *,
    identity: Identity,
    api: APIReference,
    reason: DenialReason,
    summary: str,
    trace_id: str | None,
    operation_id: str | None,
    operation_method: str | None,
    operation_path: str | None,
) -> None:
    """Record actor/API denial evidence without concrete request material."""
    try:
        async with transaction_within_deadline(ctx.admin_db) as session:
            await emit_event_best_effort(
                session,
                type=EventType.PBAC_DENIED,
                severity=EventSeverity.WARNING,
                summary=summary,
                trace_id=valid_trace_id_or_none(trace_id),
                created_by=identity.sub,
                actor_id=identity.sub,
                actor_type=identity.actor_type.value,
                data={
                    "reason": reason.value,
                    "mode": "direct",
                    "api_vendor": api.vendor,
                    "api_name": api.name,
                    "api_version": api.version,
                    "operation_id": operation_id,
                    "operation_method": operation_method,
                    "operation_path": operation_path,
                },
            )
    except Exception:
        logger.warning("telemetry_emit_failed", event_type=EventType.PBAC_DENIED, exc_info=True)


async def _deny(
    ctx: Context,
    *,
    identity: Identity,
    api: APIReference,
    instance: str,
    reason: DenialReason,
    summary: str,
    detail: str,
    trace_id: str | None = None,
    operation_id: str | None = None,
    operation_method: str | None = None,
    operation_path: str | None = None,
    directive: AgentDirective | None = None,
) -> NoReturn:
    """Count, record (``PBAC_DENIED``) and raise a rule-level ``action_denied``.

    The event names what was denied by resolved identity only: the API and the
    operation's id, method and spec path *template* (``/repos/{owner}/{repo}``).
    The concrete request path and query are never recorded — they can carry
    identifiers or secrets.
    """
    _authz_denied.add(
        1,
        {"reason": reason.value, "mode": "direct", "vendor": api.vendor},
    )
    await _emit_pbac_denied(
        ctx,
        identity=identity,
        api=api,
        reason=reason,
        summary=summary,
        trace_id=trace_id,
        operation_id=operation_id,
        operation_method=operation_method,
        operation_path=operation_path,
    )
    raise ActionDeniedError(
        detail=detail,
        type="action_denied",
        instance=instance,
        directive=directive or direct_action_denied_directive(),
    )


async def authorize_execution(
    *,
    ctx: Context,
    identity: Identity,
    api: APIReference,
    operation_id: str | None,
    method: str,
    path: str,
    instance: str,
    credential_deriver: CredentialDeriverProtocol,
    agent_rule_evaluator: AgentRuleEvaluatorProtocol,
    credential_name: str | None = None,
    credential_id: str | None = None,
    request_server_variables: Mapping[str, str] | None = None,
    server_variables_unresolved: bool = False,
    upstream_url: str | None = None,
    trace_id: str | None = None,
    operation_path: str | None = None,
    spec_operation_id: str | None = None,
) -> ExecutionAuthorization:
    """Authorize one execution for ``identity`` against the discovered ``api``.

    ``credential_name`` / ``credential_id`` are the caller's disambiguation
    inputs (``Jentic-Credential-Name`` / ``Jentic-Credential-Id`` on the sync
    path; the enqueue-time selection on the worker). ``request_server_variables``
    are the request URL's concrete server-variable values; credential selection
    skips credentials scoped to other values. ``path`` is the server-relative
    request path the rules match against (``OperationInfo.relative_path``, see
    ``shared.permissions.evaluation.rule_request_path``) and ``instance`` the
    RFC 9457 ``instance`` a denial
    carries. ``upstream_url`` is the raw URL the broker will forward: a path
    that spells a dot segment with escapes or a backslash is denied (its
    meaning depends on
    the upstream stack — see ``shared.url_path.has_ambiguous_traversal``), and
    its normalized full path lets the rules flag one still written with the
    server base path (see :func:`_report_base_path_divergence`; never changes
    the verdict). ``trace_id`` correlates a denial event with the request;
    ``operation_path`` is the operation's spec path template (never the concrete
    ``path``), recorded on the denial event.

    Raises a :class:`BrokerError` (``ActionDeniedError`` /
    ``CredentialIdentityMismatchError`` → 403, ``AmbiguousCredentialMatchError``
    → 409, and the credential-resolution taxonomy from ``CredentialService.select``)
    when the execution is not allowed.
    """
    # Derive candidates (0 → 403 with the right directive), then select the
    # single credential. Applicable same-specificity ties are narrowed by each
    # binding's rules: deny-only candidates cannot block an allowed or held
    # sibling, while multiple usable candidates remain a genuine 409.
    derivation = await derive_credential_bindings(
        deriver=credential_deriver,
        identity=identity,
        api=api,
        instance=instance,
        ctx=ctx,
        method=method,
        path=path,
        trace_id=trace_id,
        operation_id=operation_id,
        operation_path=operation_path,
        credential_id=credential_id,
        credential_name=credential_name,
    )
    allowed_credential_ids = [bc.credential_id for bc in derivation.credentials]
    rule_set_ids = {bc.credential_id: bc.rule_set_id for bc in derivation.credentials}
    raw_upstream_path = urlparse(upstream_url).path if upstream_url is not None else None
    if has_ambiguous_traversal(path) or (
        raw_upstream_path is not None and has_ambiguous_traversal(raw_upstream_path)
    ):
        await _deny(
            ctx,
            identity=identity,
            api=api,
            instance=instance,
            trace_id=trace_id,
            operation_id=operation_id,
            operation_method=method,
            operation_path=operation_path,
            reason=DenialReason.AMBIGUOUS_PATH,
            summary="Operation denied: the request path spells a dot segment ambiguously",
            detail=(
                "The request path contains an encoded path separator, a backslash or an "
                "encoded dot segment (e.g. '%2F..%2F', '..\\', '%2e%2e') whose meaning "
                "depends on the upstream server, so binding rules cannot be enforced on "
                "it. Send the path without encoded or backslash traversal."
            ),
        )
    upstream_path = (
        normalize_path(raw_upstream_path or "/") if raw_upstream_path is not None else None
    )
    candidate_scopes: dict[str, CredentialScope] = {}
    evaluations: dict[str, RuleEvaluation] = {}
    declaring_apis: list[tuple[str, str]] | None = None

    async def _colliding_ids_for(scope: CredentialScope | None) -> frozenset[str]:
        nonlocal declaring_apis
        if (
            scope is None
            or (scope.name is not None and scope.version is not None)
            or spec_operation_id is None
            or not ctx.has_db("registry")
        ):
            return frozenset()
        if declaring_apis is None:
            declaring_apis = await OperationScopeRepository.live_apis_declaring_operation_id(
                ctx.registry_db,
                vendor=scope.vendor,
                spec_operation_id=spec_operation_id,
            )
        return colliding_spec_operation_ids(
            declaring_apis,
            scope=scope,
            spec_operation_id=spec_operation_id,
        )

    async def _evaluate_candidate(
        candidate_id: str, *, scope: CredentialScope | None = None
    ) -> RuleEvaluation:
        resolved_scope = scope if scope is not None else candidate_scopes.get(candidate_id)
        colliding_ids = await _colliding_ids_for(resolved_scope)
        resolved_op = resolve_live_operation(
            spec_operation_id=spec_operation_id,
            registry_operation_id=operation_id,
            colliding_operation_ids=colliding_ids,
        )
        evaluation = await agent_rule_evaluator.evaluate(
            agent_id=identity.sub,
            credential_id=candidate_id,
            rule_set_id=rule_set_ids.get(candidate_id),
            method=method,
            path=path,
            operation_id=resolved_op.operation_id,
            registry_operation_id=resolved_op.registry_operation_id,
            ambiguous_operation_ids=resolved_op.ambiguous_operation_ids,
            upstream_path=upstream_path if upstream_path != path else None,
        )
        evaluations[candidate_id] = evaluation
        return evaluation

    async def _filter_policy_viable(candidate_ids: list[str]) -> list[str]:
        viable: list[str] = []
        for candidate_id in candidate_ids:
            evaluation = await _evaluate_candidate(candidate_id)
            if evaluation.verdict != RuleVerdict.DENY:
                viable.append(candidate_id)
        # The resolver retains the first candidate when this is empty solely so
        # the standard rule-denial path can report it. No denied candidate is
        # returned as a successful ExecutionAuthorization.
        return viable

    selected_credential = await CredentialService(
        ctx, candidate_scopes_out=candidate_scopes
    ).select(
        api_vendor=api.vendor,
        api_name=api.name,
        api_version=api.version,
        identity=identity,
        credential_name=credential_name,
        credential_id=credential_id,
        allowed_credential_ids=allowed_credential_ids,
        request_server_variables=request_server_variables,
        server_variables_unresolved=server_variables_unresolved,
        method=method,
        path=path,
        candidate_filter=None if credential_id is not None else _filter_policy_viable,
    )
    assert selected_credential is not None  # api.vendor is concrete (asserted above)
    rule_set_id = rule_set_ids.get(selected_credential.credential_id)
    selected_scope = (
        canonical_credential_scope(
            vendor=selected_credential.api_vendor or api.vendor,
            name=selected_credential.api_name,
            version=selected_credential.api_version,
        )
        if selected_credential.scope_is_wildcard
        else None
    )
    evaluation = evaluations.get(selected_credential.credential_id)
    if evaluation is None:
        evaluation = await _evaluate_candidate(
            selected_credential.credential_id, scope=selected_scope
        )
    if evaluation.divergence is not None:
        _report_base_path_divergence(
            evaluation.divergence,
            agent_id=identity.sub,
            credential_id=selected_credential.credential_id,
            rule_set_id=rule_set_id,
            api=api,
            method=method,
            operation_id=operation_id,
        )
    if evaluation.verdict == RuleVerdict.REQUIRE_APPROVAL:
        # The matching rule requests a hold rather than an outright deny.
        # Return to the caller so it can enter the hold path — no exception.
        # Filing the hold is an attempted call: it keeps the binding from
        # idling. The use is taken when the approved call runs.
        await CredentialService(ctx).stamp_attempt(
            identity=identity, credential_id=selected_credential.credential_id
        )
        return ExecutionAuthorization(
            allowed_credential_ids=allowed_credential_ids,
            selected_credential=selected_credential,
            verdict=RuleVerdict.REQUIRE_APPROVAL,
            matched_rule_id=evaluation.matched_rule_id,
        )

    if not evaluation.allowed:
        # A refused call is still an attempted call through the binding: it keeps
        # the binding from idling, but takes no use (nothing reaches the upstream).
        await CredentialService(ctx).stamp_attempt(
            identity=identity, credential_id=selected_credential.credential_id
        )
        # Two-variant deny split (#578): an empty rule list (nothing
        # configured for this binding) vs loaded rules where none allowed the
        # request.
        no_rules = evaluation.rules_loaded == 0
        reason = DenialReason.NO_RULES_LOADED if no_rules else DenialReason.NO_RULE_MATCHED
        await _deny(
            ctx,
            identity=identity,
            api=api,
            instance=instance,
            trace_id=trace_id,
            operation_id=operation_id,
            operation_method=method,
            operation_path=operation_path,
            reason=reason,
            summary=(
                "Operation denied by credential-binding permission rules (no rules "
                "configured for this binding)"
                if no_rules
                else "Operation denied by credential-binding permission rules (no rule matched)"
            ),
            detail=(
                "The requested operation is denied — this credential binding has no "
                "permission rules configured. Attach rules under "
                "PUT /credentials/{credential_id}/agents/{agent_id}/permissions "
                "or attach a rule set."
                if no_rules
                else "The requested operation is denied by a credential-binding permission rule."
            ),
            directive=direct_action_denied_directive(
                credential_id=selected_credential.credential_id,
                suggested_rules=suggested_permission_rules(method=method, path=path),
                open_edit_url=await open_edit_provisioning_url(
                    ctx, identity=identity, credential_id=selected_credential.credential_id
                ),
            ),
        )

    return ExecutionAuthorization(
        allowed_credential_ids=allowed_credential_ids,
        selected_credential=selected_credential,
    )

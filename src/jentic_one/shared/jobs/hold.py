"""Held execution jobs: filing a require-approval hold and its terminal results.

The broker execute route calls :func:`file_hold` instead of ``enqueue_job``
when the rule evaluator returns ``REQUIRE_APPROVAL``. Filing writes a ``held``
job (not claimable by the worker) and its ``pending`` ``held_executions``
row in the caller's admin-DB transaction. The problem bodies a denied,
expired, or unreleased hold fails with live here so the admin decide path, the
worker's expiry sweep, and the run-time gate tell the agent the same story.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from jentic_one.admin.core.schema.agent_credential_bindings import AgentCredentialBinding
from jentic_one.admin.core.schema.agents import Agent
from jentic_one.admin.core.schema.held_executions import HeldExecution
from jentic_one.admin.core.schema.job_results import JobResult
from jentic_one.admin.core.schema.jobs import Job
from jentic_one.admin.repos.audit_repo import AuditRepository
from jentic_one.shared.auth.expiry import as_utc
from jentic_one.shared.db.locks import advisory_xact_lock
from jentic_one.shared.db.utils import db_now
from jentic_one.shared.events import emit_event_best_effort, summary_label, summary_text
from jentic_one.shared.models.actors import ActorType, Origin, actor_type_label_from_id
from jentic_one.shared.models.audit import AuditAction, AuditTargetType
from jentic_one.shared.models.events import EventSeverity, EventType
from jentic_one.shared.models.held_executions import HeldExecutionKind, HeldExecutionState
from jentic_one.shared.models.jobs import JobKind, JobStatus

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

APPROVAL_PENDING = HeldExecutionState.PENDING
APPROVAL_APPROVED = HeldExecutionState.APPROVED
APPROVAL_DENIED = HeldExecutionState.DENIED
APPROVAL_EXPIRED = HeldExecutionState.EXPIRED
APPROVAL_WITHDRAWN = HeldExecutionState.WITHDRAWN

#: Problem types a failed held job's result carries. All are 403
#: permission-denied problems: the call never reached the upstream.
APPROVAL_DENIED_TYPE = "approval_denied"
APPROVAL_EXPIRED_TYPE = "approval_expired"
APPROVAL_REQUIRED_TYPE = "approval_required"
APPROVAL_RESUME_FAILED_TYPE = "approval_resume_failed"
APPROVAL_RENEWED_WITHOUT_RUN_TYPE = "approval_renewed_without_run"

PROBLEM_CONTENT_TYPE = "application/problem+json"

#: A held job's payload is ``{ENCRYPTED_PAYLOAD_KEY: <platform-key ciphertext of
#: the JSON payload>}``; the execution handler decrypts it on claim.
ENCRYPTED_PAYLOAD_KEY = "_enc"

#: An async or held execution payload carries the caller's ``Cookie`` under this
#: key as platform-key ciphertext, so the worker applies the same upstream-origin
#: cookie policy as the sync route without the payload holding cookies in plaintext.
INBOUND_COOKIE_PAYLOAD_KEY = "inbound_cookie_enc"

_HELD_SHOW_LINK = (
    "This call needs human approval. Most important: show the user the review_url, "
    "since they cannot approve it without that link, and end your turn so they see it. "
)
_HELD_ASK_REASON = (
    "Before you end your turn, if you can, call explain_held_call once with "
    "held_execution_id and one or two sentences on why you are making this call (over "
    "plain HTTP, POST a JSON body with a reason field to _links.explain instead); the "
    "reviewer sees it next to the request. "
)
_HELD_THEN_POLL = (
    "Do not call get_execution_result until the user replies; then call it once with "
    "held_execution_id. It waits up to 30 seconds (timeout, at most 30). If it is "
    "still held, show the user the review_url again and end your turn again. Do not "
    "re-send the call."
)

#: What a denied or lapsed renewal means for the agent: it is the last ask.
_RENEWAL_IS_FINAL = (
    "If your owner denies this renewal, or nobody decides it before expires_at, you "
    "cannot ask for renewal again: only your owner can renew your access, from the "
    "console. "
)

#: What the agent is told with the 202 for a call held because its access ended.
GRANT_RENEWAL_AGENT_DIRECTIVE = (
    "Your access to this API has ended, so this call is held and your owner has been "
    "asked to renew it. Most important: show the user the review_url, since they "
    "cannot renew it without that link, and end your turn so they see it. "
    + _RENEWAL_IS_FINAL
    + "Do not call "
    "get_execution_result until the user replies; then call it once with "
    "held_execution_id. It waits up to 30 seconds (timeout, at most 30). If it is "
    "still held, show the user the review_url again and end your turn again. Do not "
    "re-send the call."
)
#: What the agent is told to do with a held 202. It is asked, once, to explain
#: the call for the reviewer; the review link stays the first instruction.
HELD_AGENT_DIRECTIVE = _HELD_SHOW_LINK + _HELD_ASK_REASON + _HELD_THEN_POLL

#: The same, for a retry that joins a held call the agent already explained:
#: the reason is given once, so it is not asked again.
HELD_EXPLAINED_AGENT_DIRECTIVE = _HELD_SHOW_LINK + _HELD_THEN_POLL

#: What the agent is told when a poll answers before the call has finished.
STILL_HELD_AGENT_DIRECTIVE = (
    "This call is still waiting on human approval. Show the user the review_url again "
    "and end your turn. When they reply, call get_execution_result once with this "
    "held_execution_id. Do not re-send the call."
)


#: What the agent is told once its explanation of a held call is recorded.
EXPLAINED_AGENT_DIRECTIVE = (
    "The reviewer will see your reason next to the request. Show the user the "
    "review_url if you have not yet, and end your turn. When they reply, call "
    "get_execution_result once with this held_execution_id. Do not re-send the call."
)


def review_page_path(held_execution_id: str) -> str:
    """The web UI's review page for one held execution, relative to the UI origin."""
    return f"/app/agents/approvals/{held_execution_id}"


def held_call_summary(
    *, agent_name: str | None, agent_id: str, method: str, path: str, outcome: str
) -> str:
    """The ``summary`` of a held call's lifecycle event: which call, whose, and its outcome.

    Names the filing agent through :func:`summary_label` (its id when it has no
    name) rather than naming the held execution: the activity feed shows the
    summary as is, and a ``held_…`` id tells a reader nothing. The ids ride in
    the event's ``data``.
    """
    agent = summary_label(agent_name, agent_id)
    return f"Call {method} {summary_text(path)} by agent {agent} {outcome}"


async def _agent_names(session: AsyncSession, agent_ids: set[str]) -> dict[str, str]:
    """``{agent_id: name}`` for the agents that still exist, in one query."""
    if not agent_ids:
        return {}
    result = await session.execute(select(Agent.id, Agent.name).where(Agent.id.in_(agent_ids)))
    return {row[0]: row[1] for row in result.all()}


async def agent_name(session: AsyncSession, agent_id: str) -> str | None:
    """The agent's name, or ``None`` when the agent no longer exists."""
    return (await _agent_names(session, {agent_id})).get(agent_id)


class PendingApprovalLimitError(Exception):
    """The agent already holds ``limit`` pending approvals."""

    def __init__(self, pending: int, limit: int) -> None:
        super().__init__(f"Agent has {pending} pending approvals (limit {limit})")
        self.pending = pending
        self.limit = limit


@dataclass(frozen=True, slots=True)
class HoldOutcome:
    """The held job and approval an execute call filed or joined."""

    job_id: str
    approval_id: str
    expires_at: datetime
    execution_id: str | None
    joined: bool
    #: A joined hold the agent has already explained (``agent_reason`` is set).
    explained: bool = False


def canonical_body(body: bytes | None) -> bytes:
    """The request body in a stable form for fingerprinting.

    JSON bodies are re-serialised with sorted keys and compact separators so
    key order and whitespace do not split identical requests; any other body
    is fingerprinted byte for byte.
    """
    if not body:
        return b""
    try:
        parsed = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return body
    return json.dumps(parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def canonical_query(query: str) -> str:
    """The query string in a stable form for fingerprinting.

    Parameters are sorted (blank values kept) so their order does not split
    identical requests; a different value or parameter files a new hold.
    """
    if not query:
        return ""
    return urlencode(sorted(parse_qsl(query, keep_blank_values=True)))


# Non-semantic headers excluded when fingerprinting a held request's headers.
_VOLATILE_HOLD_HEADERS: frozenset[str] = frozenset(
    {
        "authorization",
        "b3",
        "connection",
        "content-length",
        "cookie",
        "date",
        "forwarded",
        "host",
        "idempotency-key",
        "jentic-credential-id",
        "jentic-credential-name",
        "jentic-revision",
        "jentic-toolkit-id",
        "keep-alive",
        "mcp-session-id",
        "prefer",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "traceparent",
        "tracestate",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "user-agent",
        "via",
        "x-amzn-trace-id",
        "x-b3-flags",
        "x-b3-parentspanid",
        "x-b3-sampled",
        "x-b3-spanid",
        "x-b3-traceid",
        "x-correlation-id",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-port",
        "x-forwarded-proto",
        "x-jentic-api-key",
        "x-real-ip",
        "x-request-id",
    }
)


def canonical_cookie(cookie: str | None) -> str:
    """Return a whitespace-normalised cookie string preserving pair order."""
    if not cookie:
        return ""
    return "; ".join(segment.strip() for segment in cookie.split(";") if segment.strip())


def _canonical_content_type(value: str) -> str:
    segments = [seg.strip() for seg in value.split(";") if seg.strip()]
    if not segments:
        return ""
    media_type = segments[0].lower()
    params: list[str] = []
    for seg in segments[1:]:
        if "=" in seg:
            k, v = seg.split("=", 1)
            k_norm = k.strip().lower()
            v_norm = v.strip()
            if k_norm == "charset":
                v_norm = v_norm.strip('"').lower()
            params.append(f"{k_norm}={v_norm}")
        else:
            params.append(seg.lower())
    params.sort()
    return "; ".join([media_type, *params])


def _connection_nominated_hold_headers(headers: Mapping[str, str] | None) -> frozenset[str]:
    if not headers:
        return frozenset()
    nominated: set[str] = set()
    getlist = getattr(headers, "getlist", None)
    if callable(getlist):
        conn_vals = getlist("connection")
        if isinstance(conn_vals, list):
            for val in conn_vals:
                for token in str(val).split(","):
                    cleaned = token.strip().lower()
                    if cleaned:
                        nominated.add(cleaned)
    for key, val in headers.items():
        if key.strip().lower() == "connection":
            for token in val.split(","):
                cleaned = token.strip().lower()
                if cleaned:
                    nominated.add(cleaned)
    return frozenset(nominated)


def canonical_headers(headers: Mapping[str, str] | None) -> list[tuple[str, str]]:
    """Return sorted ``(lowercase_name, normalised_value)`` pairs for semantic headers."""
    if not headers:
        return []
    nominated = _connection_nominated_hold_headers(headers)
    out: list[tuple[str, str]] = []
    for raw_name, raw_value in headers.items():
        name = raw_name.strip().lower()
        if not name or name in _VOLATILE_HOLD_HEADERS or name in nominated:
            continue
        value = raw_value.strip()
        if name == "accept-encoding":
            value = value.lower()
            if value == "identity":
                # The HTTP runner injects identity when this header is absent.
                continue
        if name == "content-type":
            value = _canonical_content_type(value)
        out.append((name, value))
    out.sort()
    return out


def _canonical_upstream_url(upstream_url: str) -> str:
    """Canonicalize the query embedded in the complete upstream target."""
    if not upstream_url:
        return ""
    parts = urlsplit(upstream_url)
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, canonical_query(parts.query), parts.fragment)
    )


def compute_execution_fingerprint(
    *,
    agent_id: str,
    credential_id: str,
    method: str,
    path: str,
    query: str = "",
    upstream_url: str = "",
    body: bytes | None,
    headers: Mapping[str, str] | None = None,
    cookie: str | None = None,
) -> str:
    """Hash the caller, credential, upstream target, operation, and request content.

    The complete ``upstream_url`` separates approvals for different resolved
    origins even when their server-relative paths and credentials match.

    The query, body, cookie, and semantic headers are canonicalised
    (:func:`canonical_query`, :func:`canonical_body`, :func:`canonical_cookie`,
    :func:`canonical_headers`).
    """
    digest = hashlib.sha256()
    for part in (
        agent_id,
        credential_id,
        method.upper(),
        _canonical_upstream_url(upstream_url),
        path,
        canonical_query(query),
    ):
        digest.update(part.encode())
        digest.update(b"\x00")
    digest.update(canonical_body(body))

    nominated = _connection_nominated_hold_headers(headers)
    effective_cookie = None if "cookie" in nominated else cookie
    if effective_cookie is None and headers and "cookie" not in nominated:
        cookie_vals = [v for k, v in headers.items() if k.strip().lower() == "cookie" and v]
        if cookie_vals:
            effective_cookie = "; ".join(cookie_vals)

    norm_cookie = canonical_cookie(effective_cookie)
    if norm_cookie:
        digest.update(b"\x00cookie\x00")
        digest.update(norm_cookie.encode())

    norm_headers = canonical_headers(headers)
    if norm_headers:
        digest.update(b"\x00headers")
        for name, value in norm_headers:
            digest.update(b"\x00")
            digest.update(name.encode())
            digest.update(b"\x00")
            digest.update(value.encode())

    return digest.hexdigest()


compute_hold_fingerprint = compute_execution_fingerprint


async def _pending_by_fingerprint(session: AsyncSession, fingerprint: str) -> HeldExecution | None:
    result = await session.execute(
        select(HeldExecution).where(
            HeldExecution.request_fingerprint == fingerprint,
            HeldExecution.state == APPROVAL_PENDING,
        )
    )
    return result.scalar_one_or_none()


async def count_pending_by_agent(session: AsyncSession, agent_id: str) -> int:
    """Number of pending approvals the agent holds for its calls.

    Renewal holds don't count: there is at most one per binding, and an agent
    at its cap must still be able to tell its owner that its access ended.
    """
    result = await session.execute(
        select(func.count())
        .select_from(HeldExecution)
        .where(
            HeldExecution.agent_id == agent_id,
            HeldExecution.state == APPROVAL_PENDING,
            HeldExecution.kind == HeldExecutionKind.EXECUTION.value,
        )
    )
    return int(result.scalar_one() or 0)


async def pending_renewal(
    session: AsyncSession, *, agent_id: str, credential_id: str
) -> HeldExecution | None:
    """The binding's pending renewal hold, if one is waiting for review."""
    result = await session.execute(
        select(HeldExecution).where(
            HeldExecution.agent_id == agent_id,
            HeldExecution.credential_id == credential_id,
            HeldExecution.kind == HeldExecutionKind.GRANT_RENEWAL.value,
            HeldExecution.state == APPROVAL_PENDING,
        )
    )
    return result.scalar_one_or_none()


async def _granted_since(
    session: AsyncSession, *, agent_id: str, credential_id: str
) -> tuple[bool, datetime | None]:
    """Whether the binding exists, and when it was last granted (renewed, or bound)."""
    binding = (
        await session.execute(
            select(AgentCredentialBinding.renewed_at, AgentCredentialBinding.bound_at).where(
                AgentCredentialBinding.agent_id == agent_id,
                AgentCredentialBinding.credential_id == credential_id,
            )
        )
    ).first()
    if binding is None:
        return False, None
    return True, binding.renewed_at or binding.bound_at


@dataclass(frozen=True, slots=True)
class RefusedRenewal:
    """The binding's last renewal hold that was denied or timed out."""

    decided_at: datetime
    timed_out: bool


async def refused_renewal(
    session: AsyncSession, *, agent_id: str, credential_id: str
) -> RefusedRenewal | None:
    """The last renewal denied, or timed out undecided, if not renewed since.

    No decision in time means denied: a hold that lapsed (``expired``) stands
    like one a reviewer denied. Either stands until the owner renews the
    binding from the console: until then, no new renewal is filed for it. Only
    a hold filed since the binding was last granted counts: one filed before a
    console renewal and denied after it (cleared from the inbox, say) asked
    about access that has been granted again since. (A pending hold that a
    console renewal superseded is expired too, but was filed before that
    renewal, so it does not count.)
    """
    exists, since = await _granted_since(session, agent_id=agent_id, credential_id=credential_id)
    if not exists:
        return None
    stmt = (
        select(HeldExecution.decided_at, HeldExecution.state)
        .where(
            HeldExecution.agent_id == agent_id,
            HeldExecution.credential_id == credential_id,
            HeldExecution.kind == HeldExecutionKind.GRANT_RENEWAL.value,
            HeldExecution.state.in_((APPROVAL_DENIED, APPROVAL_EXPIRED)),
            HeldExecution.decided_at.is_not(None),
        )
        .order_by(HeldExecution.decided_at.desc())
        .limit(1)
    )
    if since is not None:
        stmt = stmt.where(HeldExecution.created_at > since)
    row = (await session.execute(stmt)).first()
    if row is None:
        return None
    return RefusedRenewal(
        decided_at=as_utc(row.decided_at), timed_out=row.state == APPROVAL_EXPIRED
    )


async def _retire_superseded_renewal(
    session: AsyncSession, *, agent_id: str, credential_id: str
) -> None:
    """Expire the binding's pending renewal hold when it no longer stands for its end.

    One filed before the binding was last granted asked about an end that a
    console renewal has since lifted (it stays approvable while the binding is
    live, to run its call); once the binding ends again, a new call files its
    own renewal. One past its deadline but not yet swept is expired as the
    sweep would. Either way it settles like a lapsed hold: its job fails with
    ``approval_expired``, audited, with an event.
    """
    now = await db_now(session)
    _, since = await _granted_since(session, agent_id=agent_id, credential_id=credential_id)
    stale = HeldExecution.expires_at <= now
    if since is not None:
        stale = stale | (HeldExecution.created_at < since)
    await _expire_pending(
        session,
        now=now,
        where=[
            HeldExecution.agent_id == agent_id,
            HeldExecution.credential_id == credential_id,
            HeldExecution.kind == HeldExecutionKind.GRANT_RENEWAL.value,
            stale,
        ],
        reason="superseded: the access was renewed and has ended again, or the window lapsed",
    )


class RenewalPendingError(Exception):
    """The binding already has a renewal waiting for review."""

    def __init__(self, approval_id: str) -> None:
        super().__init__(f"Renewal {approval_id} is already pending")
        self.approval_id = approval_id


class RenewalDeniedError(Exception):
    """A renewal was denied or timed out, and the binding has not been renewed since.

    ``timed_out`` tells a lapse (no decision before the hold's deadline) from
    a reviewer's denial; both stand until the owner renews the binding.
    """

    def __init__(self, denied_at: datetime, *, timed_out: bool = False) -> None:
        super().__init__(
            f"Renewal {'timed out' if timed_out else 'denied'} at {denied_at.isoformat()}"
        )
        self.denied_at = denied_at
        self.timed_out = timed_out


#: Namespace of the per-agent advisory lock that serialises hold filing.
_HOLD_LOCK_NAMESPACE = "held_executions:agent:"


async def _lock_agent_holds(session: AsyncSession, agent_id: str) -> None:
    """Serialise hold filing per agent until the caller's transaction ends.

    The pending cap is a count followed by an insert; two concurrent filings
    by one agent would both count below the cap and both insert. On
    PostgreSQL a transaction-scoped advisory lock keyed on the agent makes
    the second wait for the first to commit, so its count sees the first
    row. SQLite transactions already take the write lock up front
    (``BEGIN IMMEDIATE``), so they never overlap.
    """
    await advisory_xact_lock(session, hashtext_name=_HOLD_LOCK_NAMESPACE + agent_id)


async def _joined(session: AsyncSession, row: HeldExecution) -> HoldOutcome:
    job = await session.get(Job, row.job_id)
    return HoldOutcome(
        job_id=str(row.job_id),
        approval_id=str(row.id),
        expires_at=row.expires_at,
        execution_id=job.execution_id if job is not None else None,
        joined=True,
        explained=row.agent_reason is not None,
    )


async def file_hold(
    session: AsyncSession,
    *,
    agent_id: str,
    actor_type: str,
    credential_id: str,
    matched_rule_id: str | None,
    api_vendor: str,
    api_name: str,
    api_version: str,
    operation_id: str | None,
    method: str,
    path: str,
    query: str = "",
    upstream_url: str = "",
    body: bytes | None,
    headers: Mapping[str, str] | None = None,
    cookie: str | None = None,
    trace_id: str | None,
    execution_id: str,
    payload: dict[str, Any],
    ttl_seconds: int,
    max_pending: int,
    kind: HeldExecutionKind = HeldExecutionKind.EXECUTION,
) -> HoldOutcome:
    """File (or join) a hold inside the caller's admin-DB transaction.

    Order: the fingerprint join first — an identical pending request returns
    its existing job, so a retry of a call that is already held joins it even
    when the agent is at its cap — then the per-agent pending cap (raises
    :class:`PendingApprovalLimitError`), then the insert of the ``held`` job
    and its ``pending`` approval. A concurrent identical filing that wins the
    partial unique index between the join check and the insert is joined as
    well, so two racing retries never produce two holds. The join and the cap
    run under a per-agent lock held to the end of the transaction, so
    concurrent filings cannot together exceed the cap.

    A ``grant_renewal`` hold skips the cap. After the join, a binding that
    already has a pending renewal raises :class:`RenewalPendingError`, and one
    whose renewal a reviewer denied or that timed out undecided (and nobody
    renewed since) raises :class:`RenewalDeniedError`: neither files a second
    hold.
    """
    fingerprint = compute_execution_fingerprint(
        agent_id=agent_id,
        credential_id=credential_id,
        method=method,
        path=path,
        query=query,
        upstream_url=upstream_url,
        body=body,
        headers=headers,
        cookie=cookie,
    )
    if kind == HeldExecutionKind.GRANT_RENEWAL:
        # A renewal is a different hold from an Ask hold on the same request: it
        # must not join one (the agent would get the renewal directive with no
        # renewal to review), and the pending-fingerprint index would refuse it
        # beside one. Salting the fingerprint keeps the two apart, while an
        # identical retry of the renewal still joins the renewal.
        fingerprint = hashlib.sha256(f"{fingerprint}\x00{kind.value}".encode()).hexdigest()
    await _lock_agent_holds(session, agent_id)
    existing = await _pending_by_fingerprint(session, fingerprint)
    if existing is not None:
        return await _joined(session, existing)

    if kind == HeldExecutionKind.GRANT_RENEWAL:
        await _retire_superseded_renewal(session, agent_id=agent_id, credential_id=credential_id)
        waiting = await pending_renewal(session, agent_id=agent_id, credential_id=credential_id)
        if waiting is not None:
            raise RenewalPendingError(str(waiting.id))
        refused = await refused_renewal(session, agent_id=agent_id, credential_id=credential_id)
        if refused is not None:
            raise RenewalDeniedError(refused.decided_at, timed_out=refused.timed_out)
    else:
        pending = await count_pending_by_agent(session, agent_id)
        if pending >= max_pending:
            raise PendingApprovalLimitError(pending, max_pending)

    # The database clock: the decide path and the expiry sweep compare
    # against it too, wherever they run.
    expires_at = await db_now(session) + timedelta(seconds=ttl_seconds)
    try:
        async with session.begin_nested():
            job: Any = Job(
                kind=str(JobKind.EXECUTION),
                status=JobStatus.HELD,
                execution_id=execution_id,
                payload=dict(payload),
                created_by=agent_id,
                actor_type=actor_type,
            )
            session.add(job)
            await session.flush()
            approval: Any = HeldExecution(
                job_id=job.id,
                agent_id=agent_id,
                credential_id=credential_id,
                api_vendor=api_vendor,
                api_name=api_name,
                api_version=api_version,
                operation_id=operation_id,
                method=method.upper(),
                path=path,
                request_fingerprint=fingerprint,
                matched_rule_id=matched_rule_id,
                state=APPROVAL_PENDING,
                kind=kind.value,
                expires_at=expires_at,
                trace_id=trace_id,
                created_by=agent_id,
            )
            session.add(approval)
            await session.flush()
    except IntegrityError:
        raced = await _pending_by_fingerprint(session, fingerprint)
        if raced is not None:
            return await _joined(session, raced)
        if kind == HeldExecutionKind.GRANT_RENEWAL:
            waiting = await pending_renewal(session, agent_id=agent_id, credential_id=credential_id)
            if waiting is not None:
                raise RenewalPendingError(str(waiting.id)) from None
        raise
    return HoldOutcome(
        job_id=str(job.id),
        approval_id=str(approval.id),
        expires_at=expires_at,
        execution_id=execution_id,
        joined=False,
    )


async def get_approved_by_job_id(session: AsyncSession, job_id: str) -> HeldExecution | None:
    """The ``approved`` approval row for a job, or None."""
    result = await session.execute(
        select(HeldExecution).where(
            HeldExecution.job_id == job_id,
            HeldExecution.state == APPROVAL_APPROVED,
        )
    )
    return result.scalar_one_or_none()


def _approval_problem(
    *, type: str, title: str, detail: str, approval_id: str | None, state: str | None
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "type": type,
        "title": title,
        "status": 403,
        "detail": detail,
        "error_origin": "broker",
    }
    if approval_id is not None:
        body["held_execution"] = {"id": approval_id, "state": state}
    return body


#: Appended to a denied or lapsed renewal hold's result: no second renewal is filed.
_RENEWAL_CLOSED = (
    ". While your access stays ended you cannot ask for renewal again: only your "
    "owner can renew it, from the console. Tell the user, and do not re-send the call "
    "until they have"
)


def approval_denied_problem(
    approval_id: str, reason: str | None, *, renewal: bool = False
) -> dict[str, Any]:
    """Result body for a held job a reviewer denied.

    For a ``grant_renewal`` hold (``renewal``) it says that the denial stands:
    the agent cannot file another renewal until its owner renews the binding.
    """
    detail = "A reviewer denied this held execution"
    if reason:
        detail = f"{detail}: {reason}"
    if renewal:
        detail += _RENEWAL_CLOSED
    return _approval_problem(
        type=APPROVAL_DENIED_TYPE,
        title="Execution approval denied",
        detail=detail,
        approval_id=approval_id,
        state=APPROVAL_DENIED,
    )


def renewed_without_run_problem(approval_id: str) -> dict[str, Any]:
    """Result body for a renewal hold whose reviewer re-granted access but dropped the call."""
    return _approval_problem(
        type=APPROVAL_RENEWED_WITHOUT_RUN_TYPE,
        title="Access renewed; held call not run",
        detail=(
            "A reviewer re-granted this agent access but did not run the held call; "
            "send it again if it is still needed"
        ),
        approval_id=approval_id,
        state=APPROVAL_APPROVED,
    )


def approval_expired_problem(approval_id: str, *, renewal: bool = False) -> dict[str, Any]:
    """Result body for a held job whose approval window lapsed undecided.

    For a ``grant_renewal`` hold (``renewal``) it says that the lapse counts as
    a denial while the access stays ended. (A renewal hold a console renewal
    superseded is expired too; the access is live again then, so the
    condition reads true either way.)
    """
    detail = "No reviewer decided this held execution before its approval expired"
    if renewal:
        detail += _RENEWAL_CLOSED
    return _approval_problem(
        type=APPROVAL_EXPIRED_TYPE,
        title="Execution approval expired",
        detail=detail,
        approval_id=approval_id,
        state=APPROVAL_EXPIRED,
    )


def approval_required_problem(instance: str) -> dict[str, Any]:
    """Run-time gate result for a job that reaches require-approval with no approved row."""
    body = _approval_problem(
        type=APPROVAL_REQUIRED_TYPE,
        title="Execution approval required",
        detail="A permission rule requires approval for this call and the job carries none",
        approval_id=None,
        state=None,
    )
    body["instance"] = instance
    return body


def approval_resume_failed_problem(approval_id: str) -> dict[str, Any]:
    """Result body for an approved job re-claimed after its worker died mid-run.

    The upstream call may already have happened, so the job is failed rather
    than run a second time.
    """
    body = _approval_problem(
        type=APPROVAL_RESUME_FAILED_TYPE,
        title="Approved execution could not resume",
        detail="The worker running this approved execution stopped mid-run; it is not re-run",
        approval_id=approval_id,
        state=APPROVAL_APPROVED,
    )
    body["status"] = 409
    return body


async def fail_held_job(
    session: AsyncSession, *, job_id: str, problem: dict[str, Any], error: str
) -> bool:
    """Fail a ``held`` job with a problem-body result; False when it is no longer held."""
    result = await session.execute(
        update(Job)
        .where(Job.id == job_id, Job.status == JobStatus.HELD)
        .values(status=JobStatus.FAILED, error=error, visible_at=None)
        .returning(Job.created_by)
    )
    created_by = result.scalar_one_or_none()
    if created_by is None:
        return False
    session.add(
        JobResult(
            job_id=job_id,
            kind=str(JobKind.EXECUTION),
            content_type=PROBLEM_CONTENT_TYPE,
            body=problem,
            created_by=created_by,
        )
    )
    await session.flush()
    return True


def _filer_actor_type(agent_id: str) -> str:
    """Actor type of a hold's filer: holds come from agent rule bindings."""
    try:
        return actor_type_label_from_id(agent_id)
    except ValueError:
        return ActorType.AGENT.value


async def expire_lapsed_approvals(session: AsyncSession, *, now: datetime | None = None) -> int:
    """Expire every pending approval past ``expires_at`` and fail its held job.

    ``now`` defaults to the database clock (:func:`db_now`), the clock the
    filing broker set ``expires_at`` from.

    Runs in the caller's transaction, so each approval, its job, its audit
    entry and its ``execution.approval_expired`` event settle together. The
    audit entry is attributed to the agent that filed the hold (there is no
    system actor) with a ``system`` origin. Returns the number expired.
    """
    if now is None:
        now = await db_now(session)
    return await _expire_pending(
        session,
        now=now,
        where=[HeldExecution.expires_at <= now],
        reason="approval window lapsed with no decision",
    )


async def _expire_pending(
    session: AsyncSession, *, now: datetime, where: list[Any], reason: str
) -> int:
    """Expire the pending approvals matching ``where``: fail each job, audit, emit."""
    result = await session.execute(
        update(HeldExecution)
        .where(HeldExecution.state == APPROVAL_PENDING, *where)
        .values(state=APPROVAL_EXPIRED, decided_at=now)
        .returning(
            HeldExecution.id,
            HeldExecution.job_id,
            HeldExecution.agent_id,
            HeldExecution.method,
            HeldExecution.path,
            HeldExecution.trace_id,
            HeldExecution.kind,
        )
        .execution_options(synchronize_session=False)
    )
    expired = list(result.all())
    names = await _agent_names(session, {row.agent_id for row in expired})
    for approval_id, job_id, agent_id, method, path, trace_id, kind in expired:
        await fail_held_job(
            session,
            job_id=job_id,
            problem=approval_expired_problem(
                approval_id, renewal=kind == HeldExecutionKind.GRANT_RENEWAL.value
            ),
            error="approval expired",
        )
        actor_type = _filer_actor_type(agent_id)
        await AuditRepository.record(
            session,
            action=AuditAction.EXPIRE,
            target_type=AuditTargetType.HELD_EXECUTION,
            target_id=approval_id,
            actor_type=actor_type,
            actor_id=agent_id,
            before={"state": APPROVAL_PENDING.value},
            after={"state": APPROVAL_EXPIRED.value},
            job_id=job_id,
            trace_id=trace_id,
            reason=reason,
            origin=Origin.SYSTEM.value,
        )
        await emit_event_best_effort(
            session,
            type=EventType.EXECUTION_APPROVAL_EXPIRED,
            severity=EventSeverity.INFO,
            summary=held_call_summary(
                agent_name=names.get(agent_id),
                agent_id=agent_id,
                method=method,
                path=path,
                outcome="expired",
            ),
            trace_id=trace_id,
            job_id=job_id,
            created_by=agent_id,
            actor_id=agent_id,
            actor_type=actor_type,
            data={
                "held_execution_id": approval_id,
                "agent_id": agent_id,
                "method": method,
                "path": path,
            },
        )
    return len(expired)


async def withdraw_pending_for_agent(
    session: AsyncSession,
    agent_id: str,
    *,
    actor_id: str,
    actor_type: str,
    origin: str,
    reason: str,
) -> int:
    """Withdraw every pending approval ``agent_id`` filed and cancel its held job.

    The agent-archive sweep (archive, and the first step of a purge): an
    archived agent's held calls can never run, so they leave reviewers'
    queues instead of waiting to expire. Runs in the caller's transaction;
    each approval, its job, its audit entry (attributed to the archiving
    actor) and its ``execution.approval_withdrawn`` event settle together.
    Returns the number withdrawn.
    """
    now = await db_now(session)
    result = await session.execute(
        update(HeldExecution)
        .where(HeldExecution.agent_id == agent_id, HeldExecution.state == APPROVAL_PENDING)
        .values(state=APPROVAL_WITHDRAWN, decided_at=now, decided_by=actor_id)
        .returning(
            HeldExecution.id,
            HeldExecution.job_id,
            HeldExecution.method,
            HeldExecution.path,
            HeldExecution.trace_id,
        )
        .execution_options(synchronize_session=False)
    )
    withdrawn = list(result.all())
    filing_agent_name = await agent_name(session, agent_id) if withdrawn else None
    for approval_id, job_id, method, path, trace_id in withdrawn:
        await session.execute(
            update(Job)
            .where(Job.id == job_id, Job.status == JobStatus.HELD)
            .values(status=JobStatus.CANCELLED, visible_at=None)
        )
        await AuditRepository.record(
            session,
            action=AuditAction.WITHDRAW,
            target_type=AuditTargetType.HELD_EXECUTION,
            target_id=approval_id,
            actor_type=actor_type,
            actor_id=actor_id,
            before={"state": APPROVAL_PENDING.value},
            after={"state": APPROVAL_WITHDRAWN.value},
            job_id=job_id,
            trace_id=trace_id,
            reason=reason,
            origin=origin,
        )
        await emit_event_best_effort(
            session,
            type=EventType.EXECUTION_APPROVAL_WITHDRAWN,
            severity=EventSeverity.INFO,
            summary=held_call_summary(
                agent_name=filing_agent_name,
                agent_id=agent_id,
                method=method,
                path=path,
                outcome="withdrawn",
            ),
            trace_id=trace_id,
            job_id=job_id,
            created_by=agent_id,
            actor_id=actor_id,
            actor_type=actor_type,
            data={
                "held_execution_id": approval_id,
                "agent_id": agent_id,
                "method": method,
                "path": path,
            },
        )
    await session.flush()
    return len(withdrawn)


async def set_execution_id_for_job(session: AsyncSession, job_id: str, execution_id: str) -> None:
    """Link an approved job's approval to the execution record its run wrote."""
    await session.execute(
        update(HeldExecution)
        .where(HeldExecution.job_id == job_id, HeldExecution.state == APPROVAL_APPROVED)
        .values(execution_id=execution_id)
        .execution_options(synchronize_session=False)
    )

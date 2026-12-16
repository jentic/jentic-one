"""End-to-end: a call through an ended binding is held for renewal (D14).

Against a real Context (admin and control DBs):

1. the broker's hold path files a ``grant_renewal`` hold for the agent's call
   instead of the 403, and answers the 202 held envelope;
2. while it is pending, another call through the binding gets the 403 with
   the review link, and the pending renewal counts against no cap;
3. a reviewer who may renew the binding approves with a fresh policy: the
   binding is renewed in place, and the worker runs the call once;
4. a denial leaves the binding ended, and later calls get the 403 saying so
   until the owner renews it from the console;
5. a reviewer who may decide but not renew (the credential is someone
   else's) can only deny.

The upstream leg is a recording execution handler, as in the require-approval
end-to-end test.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select, update
from starlette.requests import Request

from jentic_one.admin.core.schema.agent_credential_bindings import AgentCredentialBinding
from jentic_one.admin.core.schema.agents import Agent
from jentic_one.admin.core.schema.events import Event
from jentic_one.admin.core.schema.held_executions import HeldExecution
from jentic_one.admin.core.schema.job_results import JobResult
from jentic_one.admin.core.schema.jobs import Job
from jentic_one.admin.core.schema.users import User
from jentic_one.admin.repos import AgentRepository, UserRepository
from jentic_one.admin.services.held_execution_service import HeldExecutionService
from jentic_one.admin.services.schemas.held_executions import DecideInput
from jentic_one.admin.web.app import create_app
from jentic_one.auth.services.grant_renewer import AgentGrantRenewer
from jentic_one.broker.core.errors import CredentialBindingExpiredError
from jentic_one.broker.core.schemas import ExecuteRequestContext
from jentic_one.broker.repos import CredentialBindingResolver
from jentic_one.broker.services.credentials.orchestrator import CredentialService
from jentic_one.broker.services.execution.authorization import derive_credential_bindings
from jentic_one.broker.web.routers.execute import _hold_call, _renewable
from jentic_one.control.core.schema.credentials import Credential
from jentic_one.shared.auth.expiry import as_utc
from jentic_one.shared.auth.grant_renewal import GrantRenewalPolicy
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.config import WorkerConfig
from jentic_one.shared.context import Context
from jentic_one.shared.crypto.contexts import held_payload_context
from jentic_one.shared.jobs.handlers import JobHandlerRegistry, JobResultPayload
from jentic_one.shared.jobs.hold import (
    ENCRYPTED_PAYLOAD_KEY,
    GRANT_RENEWAL_AGENT_DIRECTIVE,
    expire_lapsed_approvals,
    file_hold,
)
from jentic_one.shared.jobs.worker import WorkerLoop
from jentic_one.shared.models import (
    ActorStatus,
    ActorType,
    InviteState,
    JobKind,
    JobStatus,
    StoredCredentialType,
)
from jentic_one.shared.models.held_executions import ApprovalDecision, HeldExecutionKind
from jentic_one.shared.schemas import APIReference
from jentic_one.shared.web.deps import resolve_identity

pytestmark = pytest.mark.integration

_URL = "https://api.example.com/v1/charges"
_CREDENTIAL = "cred_renew_e2e"
_OTHERS_CREDENTIAL = "cred_renew_others"


@dataclass(frozen=True)
class _Parties:
    owner: Identity
    agent: Identity
    admin: Identity


class _RecordingHandler:
    def __init__(self) -> None:
        self.calls = 0

    async def execute(
        self,
        job_id: str,
        session: Any,
        *,
        payload: dict[str, Any] | None = None,
        created_by: str | None = None,
        actor_type: str | None = None,
    ) -> JobResultPayload:
        self.calls += 1
        return JobResultPayload(
            body={"execution_id": "exec_renew", "status": "completed", "http_status": 200}
        )


@pytest.fixture()
async def parties(integration_context: Context) -> AsyncGenerator[_Parties, None]:
    """An owner, their agent and an admin; two credentials, each bound and ended."""
    ctx = integration_context

    async def _clean() -> None:
        async with ctx.admin_db.transaction() as session:
            await session.execute(delete(HeldExecution))
            await session.execute(delete(JobResult))
            await session.execute(delete(Job))
            await session.execute(delete(Event).where(Event.type.like("execution.approval_%")))
            await session.execute(
                delete(AgentCredentialBinding).where(
                    AgentCredentialBinding.credential_id.in_([_CREDENTIAL, _OTHERS_CREDENTIAL])
                )
            )
        async with ctx.control_db.transaction() as session:
            await session.execute(
                delete(Credential).where(Credential.id.in_([_CREDENTIAL, _OTHERS_CREDENTIAL]))
            )

    await _clean()
    async with ctx.admin_db.transaction() as session:
        owner = await UserRepository.create(
            session,
            email="renew-owner@test.local",
            first_name="Renew",
            last_name="Owner",
            invite_state=InviteState.REDEEMED,
            created_by="usr_test",
        )
        agent = await AgentRepository.create(
            session,
            name="renew-agent",
            owner_id=owner.id,
            registered_by=owner.id,
            created_by=owner.id,
            status=ActorStatus.ACTIVE,
        )
        owner_id, agent_id = owner.id, agent.id
        ended = datetime.now(UTC) - timedelta(days=1)
        for credential_id in (_CREDENTIAL, _OTHERS_CREDENTIAL):
            session.add(
                AgentCredentialBinding(
                    agent_id=agent_id,
                    credential_id=credential_id,
                    created_by=owner_id,
                    bound_at=ended - timedelta(days=30),
                    renewed_at=ended - timedelta(days=30),
                    expires_at=ended,
                )
            )
    async with ctx.control_db.transaction() as session:
        for credential_id, creator in ((_CREDENTIAL, owner_id), (_OTHERS_CREDENTIAL, "usr_else")):
            session.add(
                Credential(
                    id=credential_id,
                    type=StoredCredentialType.API_KEY,
                    name=f"key-{credential_id}",
                    api_vendor="api.example.com",
                    api_name="payments",
                    api_version="1",
                    created_by=creator,
                )
            )
    yield _Parties(
        owner=Identity(
            sub=owner_id,
            email="renew-owner@test.local",
            permissions=["agents:read", "agents:write"],
        ),
        agent=Identity(
            sub=agent_id, permissions=[], actor_type=ActorType.AGENT, parent_actor_id=owner_id
        ),
        admin=Identity(sub="usr_renew_admin", permissions=["org:admin"]),
    )
    await _clean()
    async with ctx.admin_db.transaction() as session:
        await session.execute(delete(Agent).where(Agent.id == agent_id))
        await session.execute(delete(User).where(User.id == owner_id))


def _request(body: bytes = b'{"amount": 500}') -> Request:
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "scheme": "http",
        "server": ("broker.local", 8080),
        "path": "/api.example.com/v1/charges",
        "raw_path": b"/api.example.com/v1/charges",
        "root_path": "",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json"), (b"host", b"broker.local:8080")],
    }
    return Request(scope, receive)


def _ended(credential_id: str) -> CredentialBindingExpiredError:
    """The resolver's 403 for the agent's ended binding to ``credential_id``."""
    error = CredentialBindingExpiredError(
        "The credential binding for this API has expired: its end date passed",
        extra={"expired_reason": "end_date"},
        instance="/api.example.com/v1/charges",
    )
    error.ended_credential_id = credential_id
    return error


async def _call(
    ctx: Context, agent: Identity, *, credential_id: str = _CREDENTIAL, body: bytes = b"{}"
) -> dict[str, Any]:
    ctx_req = ExecuteRequestContext(
        upstream_url=_URL,
        method="POST",
        trace_id="f" * 32,
        api_vendor="api.example.com",
        api_name="payments",
        api_version="1",
    )
    response = await _hold_call(
        _request(body),
        ctx_req,
        ctx,
        agent,
        credential_id=credential_id,
        allowed_credential_ids=[credential_id],
        matched_rule_id=None,
        ended=_ended(credential_id),
    )
    assert response.status_code == 202
    return dict(json.loads(bytes(response.body)))


@asynccontextmanager
async def _admin_client(
    ctx: Context, identity: Identity, *, renewer: bool = True
) -> AsyncIterator[AsyncClient]:
    app = create_app(ctx)
    # A split deployment's admin process cannot read the control DB: no renewer.
    app.state.grant_renewer = AgentGrantRenewer(ctx) if renewer else None
    app.dependency_overrides[resolve_identity] = lambda: identity
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://testserver") as c:
        yield c


def _worker(ctx: Context, handler: _RecordingHandler) -> WorkerLoop:
    registry = JobHandlerRegistry()
    registry.register(JobKind.EXECUTION, handler)
    return WorkerLoop(
        ctx.admin_db,
        registry,
        worker_config=WorkerConfig(max_attempts=5),
        approved_result_retention_seconds=3600,
    )


async def _binding(ctx: Context, credential_id: str = _CREDENTIAL) -> AgentCredentialBinding:
    async with ctx.admin_db.session() as session:
        row = (
            await session.execute(
                select(AgentCredentialBinding).where(
                    AgentCredentialBinding.credential_id == credential_id
                )
            )
        ).scalar_one()
        return row


async def test_approving_a_renewal_renews_the_binding_and_runs_the_call(
    integration_context: Context, parties: _Parties
) -> None:
    ctx = integration_context
    envelope = await _call(ctx, parties.agent)
    held_id = envelope["held_execution_id"]
    assert envelope["status"] == "held"
    assert envelope["agent_directive"]["human_readable_instruction"] == (
        GRANT_RENEWAL_AGENT_DIRECTIVE
    )
    # It warns up front that a denial or a lapse is the last ask.
    assert "you cannot ask for renewal again" in GRANT_RENEWAL_AGENT_DIRECTIVE

    # The same call again joins the hold; a different one gets the 403 with its link.
    assert (await _call(ctx, parties.agent))["held_execution_id"] == held_id
    with pytest.raises(CredentialBindingExpiredError) as other:
        await _call(ctx, parties.agent, body=b'{"amount": 1}')
    assert other.value.extra["held_execution_id"] == held_id
    assert str(other.value.extra["review_url"]).endswith(f"/app/agents/approvals/{held_id}")
    assert other.value.extra["expired_reason"] == "end_date"

    async with _admin_client(ctx, parties.owner) as client:
        detail = (await client.get(f"/executions/holds/{held_id}")).json()
        assert detail["kind"] == "grant_renewal"
        assert detail["renewal"]["expired_reason"] == "end_date"
        assert detail["renewal"]["can_renew"] is True
        # Approving needs the fresh policy.
        bare = await client.post(
            f"/executions/holds/{held_id}:decide", json={"decision": "approve"}
        )
        assert bare.status_code == 422, bare.text
        assert bare.json()["type"].endswith("held_execution_renewal_invalid")
        until = datetime.now(UTC) + timedelta(days=7)
        decided = await client.post(
            f"/executions/holds/{held_id}:decide",
            json={
                "decision": "approve",
                "renewal": {"expires_at": until.isoformat(), "max_quota": 1},
            },
        )
    assert decided.status_code == 200, decided.text
    assert decided.json()["state"] == "approved"
    assert decided.json()["execution_status"] == JobStatus.QUEUED

    binding = await _binding(ctx)
    assert as_utc(binding.expires_at) == until  # type: ignore[arg-type]
    assert (binding.max_quota, binding.quota_remaining) == (1, 1)

    handler = _RecordingHandler()
    worker = _worker(ctx, handler)
    assert await worker._tick() is True
    assert handler.calls == 1


async def test_a_split_deployment_renews_through_the_binding_then_approves(
    integration_context: Context, parties: _Parties
) -> None:
    """Without a renewer, the reviewer renews via the binding's endpoint, then approves."""
    ctx = integration_context
    held_id = (await _call(ctx, parties.agent))["held_execution_id"]
    async with _admin_client(ctx, parties.owner, renewer=False) as client:
        detail = (await client.get(f"/executions/holds/{held_id}")).json()
        assert detail["renewal"]["renew_on_decide"] is False
        # Renewing here is unavailable, and a bare approve can't release an ended binding.
        here = await client.post(
            f"/executions/holds/{held_id}:decide",
            json={"decision": "approve", "renewal": {}},
        )
        assert here.status_code == 503, here.text
        bare = await client.post(
            f"/executions/holds/{held_id}:decide", json={"decision": "approve"}
        )
        assert bare.status_code == 422, bare.text
        # The auth surface's renew endpoint, then the approval.
        await AgentGrantRenewer(ctx).renew(
            identity=parties.owner,
            agent_id=parties.agent.sub,
            credential_id=_CREDENTIAL,
            policy=GrantRenewalPolicy(expires_at=datetime.now(UTC) + timedelta(days=7)),
        )
        decided = await client.post(
            f"/executions/holds/{held_id}:decide", json={"decision": "approve"}
        )
    assert decided.status_code == 200, decided.text
    assert decided.json()["execution_status"] == JobStatus.QUEUED
    handler = _RecordingHandler()
    assert await _worker(ctx, handler)._tick() is True
    assert handler.calls == 1


async def test_renewing_without_running_fails_the_stale_call(
    integration_context: Context, parties: _Parties
) -> None:
    ctx = integration_context
    held_id = (await _call(ctx, parties.agent))["held_execution_id"]
    async with _admin_client(ctx, parties.owner) as client:
        decided = await client.post(
            f"/executions/holds/{held_id}:decide",
            json={"decision": "approve", "renewal": {"expires_at": None}, "run": False},
        )
        assert decided.status_code == 200, decided.text
        assert decided.json()["execution_status"] == JobStatus.FAILED
        result = await client.get(f"/executions/holds/{held_id}/result")
    assert result.json()["type"].endswith("approval_renewed_without_run")
    # Fresh access with no limits: the end date is gone.
    assert (await _binding(ctx)).expires_at is None
    handler = _RecordingHandler()
    assert await _worker(ctx, handler)._tick() is False


async def test_a_denied_renewal_refuses_calls_until_the_owner_renews(
    integration_context: Context, parties: _Parties
) -> None:
    ctx = integration_context
    held_id = (await _call(ctx, parties.agent))["held_execution_id"]
    async with _admin_client(ctx, parties.owner) as client:
        decided = await client.post(
            f"/executions/holds/{held_id}:decide", json={"decision": "deny"}
        )
        assert decided.status_code == 200, decided.text
        result = await client.get(f"/executions/holds/{held_id}/result")
    assert (await _binding(ctx)).expires_at is not None
    # The agent polling its held call learns the denial stands.
    assert "cannot ask for renewal again" in result.json()["detail"]

    with pytest.raises(CredentialBindingExpiredError) as refused:
        await _call(ctx, parties.agent, body=b'{"amount": 2}')
    assert "denied on" in refused.value.detail
    assert "only the owner can renew it now, from the console" in refused.value.detail
    assert refused.value.extra["renewal_denied_at"]
    assert refused.value.extra["renewal_refusal"] == "denied"
    directive = refused.value.directive
    assert directive is not None
    assert directive.parameters["renewal"] == "denied"
    assert "cannot ask for renewal again" in directive.human_readable_instruction

    # The owner renews from the console; when it ends again, a new renewal is filed.
    async with ctx.admin_db.transaction() as session:
        await session.execute(
            update(AgentCredentialBinding)
            .where(AgentCredentialBinding.credential_id == _CREDENTIAL)
            .values(renewed_at=datetime.now(UTC) + timedelta(seconds=1))
        )
    again = await _call(ctx, parties.agent, body=b'{"amount": 3}')
    assert again["held_execution_id"] != held_id


async def _renew_after_filing(ctx: Context, held_id: str) -> None:
    """A console renewal landing after ``held_id`` was filed: live again, granted after it."""
    async with ctx.admin_db.transaction() as session:
        filed = (
            await session.execute(
                select(HeldExecution.created_at).where(HeldExecution.id == held_id)
            )
        ).scalar_one()
        await session.execute(
            update(AgentCredentialBinding)
            .where(AgentCredentialBinding.credential_id == _CREDENTIAL)
            .values(
                renewed_at=as_utc(filed) + timedelta(milliseconds=5),
                expires_at=datetime.now(UTC) + timedelta(days=7),
            )
        )


async def _end_again(ctx: Context) -> None:
    async with ctx.admin_db.transaction() as session:
        await session.execute(
            update(AgentCredentialBinding)
            .where(AgentCredentialBinding.credential_id == _CREDENTIAL)
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )


async def test_denying_a_hold_filed_before_a_console_renewal_blocks_nothing_later(
    integration_context: Context, parties: _Parties
) -> None:
    """The owner renews from the console, then clears the old hold: it asked about past access."""
    ctx = integration_context
    held_id = (await _call(ctx, parties.agent))["held_execution_id"]
    await _renew_after_filing(ctx, held_id)
    async with _admin_client(ctx, parties.owner) as client:
        denied = await client.post(f"/executions/holds/{held_id}:decide", json={"decision": "deny"})
    assert denied.status_code == 200, denied.text
    # Decided after the renewal (the database clock may be whole seconds on SQLite).
    async with ctx.admin_db.transaction() as session:
        await session.execute(
            update(HeldExecution)
            .where(HeldExecution.id == held_id)
            .values(decided_at=(await _binding(ctx)).renewed_at + timedelta(seconds=1))  # type: ignore[operator]
        )

    await _end_again(ctx)
    again = await _call(ctx, parties.agent, body=b'{"amount": 2}')
    assert again["held_execution_id"] != held_id


async def test_a_hold_left_pending_across_a_console_renewal_gives_way_when_access_ends_again(
    integration_context: Context, parties: _Parties
) -> None:
    ctx = integration_context
    held_id = (await _call(ctx, parties.agent))["held_execution_id"]
    await _renew_after_filing(ctx, held_id)
    # While the access is live again, the old hold can still be approved to run its call.
    async with ctx.admin_db.session() as session:
        state = (
            await session.execute(select(HeldExecution.state).where(HeldExecution.id == held_id))
        ).scalar_one()
    assert state == "pending"

    await _end_again(ctx)
    again = await _call(ctx, parties.agent, body=b'{"amount": 2}')

    assert again["held_execution_id"] != held_id
    async with ctx.admin_db.session() as session:
        old_state, old_job = (
            await session.execute(
                select(HeldExecution.state, HeldExecution.job_id).where(HeldExecution.id == held_id)
            )
        ).one()
        job_status = (
            await session.execute(select(Job.status).where(Job.id == old_job))
        ).scalar_one()
    assert old_state == "expired"
    assert job_status == JobStatus.FAILED


async def _lapse(ctx: Context, held_id: str) -> None:
    async with ctx.admin_db.transaction() as session:
        await session.execute(
            update(HeldExecution)
            .where(HeldExecution.id == held_id)
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )


async def test_a_renewal_hold_past_its_window_but_not_yet_swept_counts_as_denied(
    integration_context: Context, parties: _Parties
) -> None:
    ctx = integration_context
    held_id = (await _call(ctx, parties.agent))["held_execution_id"]
    await _lapse(ctx, held_id)

    with pytest.raises(CredentialBindingExpiredError) as refused:
        await _call(ctx, parties.agent, body=b'{"amount": 2}')
    # Said as what happened: nobody answered, which counts as a denial.
    assert "timed out unanswered on" in refused.value.detail
    assert "counts as denied" in refused.value.detail
    assert refused.value.extra["renewal_denied_at"]
    assert refused.value.extra["renewal_refusal"] == "timed_out"
    directive = refused.value.directive
    assert directive is not None
    assert "timed out" in directive.human_readable_instruction
    # The refusal rolls back the filing transaction, so the lapsed hold is left for the
    # sweep, and no second hold was filed beside it.
    async with ctx.admin_db.session() as session:
        ids = (
            (
                await session.execute(
                    select(HeldExecution.id).where(HeldExecution.credential_id == _CREDENTIAL)
                )
            )
            .scalars()
            .all()
        )
    assert [str(i) for i in ids] == [held_id]


async def test_a_timed_out_renewal_hold_is_denied_until_the_owner_renews(
    integration_context: Context, parties: _Parties
) -> None:
    ctx = integration_context
    held_id = (await _call(ctx, parties.agent))["held_execution_id"]
    await _lapse(ctx, held_id)
    async with ctx.admin_db.transaction() as session:
        assert await expire_lapsed_approvals(session) == 1
    async with _admin_client(ctx, parties.owner) as client:
        result = await client.get(f"/executions/holds/{held_id}/result")
    assert result.json()["type"].endswith("approval_expired")
    assert "cannot ask for renewal again" in result.json()["detail"]

    # The agent asks again: no new hold, whichever call it makes.
    for amount in (2, 3):
        with pytest.raises(CredentialBindingExpiredError) as refused:
            await _call(ctx, parties.agent, body=f'{{"amount": {amount}}}'.encode())
        assert refused.value.extra["renewal_denied_at"]
    async with ctx.admin_db.session() as session:
        count = (
            await session.execute(
                select(func.count())
                .select_from(HeldExecution)
                .where(HeldExecution.credential_id == _CREDENTIAL)
            )
        ).scalar_one()
    assert count == 1

    # The owner renews from the console; when it ends again, a new renewal is filed.
    async with ctx.admin_db.transaction() as session:
        await session.execute(
            update(AgentCredentialBinding)
            .where(AgentCredentialBinding.credential_id == _CREDENTIAL)
            .values(renewed_at=datetime.now(UTC) + timedelta(seconds=1))
        )
    again = await _call(ctx, parties.agent, body=b'{"amount": 4}')
    assert again["held_execution_id"] != held_id


async def test_only_a_reviewer_who_may_renew_can_regrant_access(
    integration_context: Context, parties: _Parties
) -> None:
    ctx = integration_context
    held_id = (await _call(ctx, parties.agent, credential_id=_OTHERS_CREDENTIAL))[
        "held_execution_id"
    ]
    until = (datetime.now(UTC) + timedelta(days=7)).isoformat()
    renewal = {"decision": "approve", "renewal": {"expires_at": until, "max_idle_period": "P14D"}}
    # The agent's owner may decide, but the credential is someone else's.
    async with _admin_client(ctx, parties.owner) as client:
        detail = (await client.get(f"/executions/holds/{held_id}")).json()
        assert detail["renewal"]["can_renew"] is False
        refused = await client.post(f"/executions/holds/{held_id}:decide", json=renewal)
    assert refused.status_code == 403, refused.text
    assert refused.json()["type"].endswith("held_execution_renewal_forbidden")
    assert (await _binding(ctx, _OTHERS_CREDENTIAL)).max_idle_period is None

    async with _admin_client(ctx, parties.admin) as client:
        approved = await client.post(f"/executions/holds/{held_id}:decide", json=renewal)
    assert approved.status_code == 200, approved.text
    assert (await _binding(ctx, _OTHERS_CREDENTIAL)).max_idle_period == 14 * 86_400


async def test_regranted_access_respects_the_org_maximum(
    integration_context: Context, parties: _Parties, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = integration_context
    monkeypatch.setattr(ctx.config.grant_expiry, "max_expires_in", 7 * 86_400)
    held_id = (await _call(ctx, parties.agent))["held_execution_id"]
    async with _admin_client(ctx, parties.owner) as client:
        # "No expiry" is refused under a maximum.
        refused = await client.post(
            f"/executions/holds/{held_id}:decide",
            json={"decision": "approve", "renewal": {"expires_at": None}},
        )
        assert refused.status_code == 422, refused.text
        assert refused.json()["type"].endswith("grant_policy_limit_exceeded")
        detail = (await client.get(f"/executions/holds/{held_id}")).json()
        assert detail["state"] == "pending"
        # Left out, the binding renews by its renewal period: this one has none, so
        # the reviewer must choose a new end date, and the hold stays pending.
        kept = await client.post(
            f"/executions/holds/{held_id}:decide",
            json={"decision": "approve", "renewal": {}},
        )
        assert kept.status_code == 409, kept.text
        assert kept.json()["type"].endswith("held_execution_renewal_conflict")
        assert (await client.get(f"/executions/holds/{held_id}")).json()["state"] == "pending"
        approved = await client.post(
            f"/executions/holds/{held_id}:decide",
            json={
                "decision": "approve",
                "renewal": {"expires_at": (datetime.now(UTC) + timedelta(days=3)).isoformat()},
            },
        )
        assert approved.status_code == 200, approved.text
    expires_at = (await _binding(ctx)).expires_at
    assert expires_at is not None
    assert as_utc(expires_at) <= datetime.now(UTC) + timedelta(days=3)


async def test_approving_is_refused_while_the_renewal_period_exceeds_the_org_maximum(
    integration_context: Context, parties: _Parties, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = integration_context
    async with ctx.admin_db.transaction() as session:
        await session.execute(
            update(AgentCredentialBinding)
            .where(AgentCredentialBinding.credential_id == _CREDENTIAL)
            .values(renewal_period=30 * 86_400)
        )
    # The org lowered its maximum after the binding was granted.
    monkeypatch.setattr(ctx.config.grant_expiry, "max_expires_in", 7 * 86_400)
    held_id = (await _call(ctx, parties.agent))["held_execution_id"]
    before = await _binding(ctx)
    async with _admin_client(ctx, parties.owner) as client:
        refused = await client.post(
            f"/executions/holds/{held_id}:decide",
            json={"decision": "approve", "renewal": {}},
        )
        assert refused.status_code == 422, refused.text
        body = refused.json()
        assert body["type"].endswith("grant_policy_limit_exceeded")
        assert "renewal_period with PATCH" in body["detail"]
        # The hold stays pending and the binding is untouched.
        assert (await client.get(f"/executions/holds/{held_id}")).json()["state"] == "pending"
        after = await _binding(ctx)
        assert (after.expires_at, after.renewed_at, after.renewal_period) == (
            before.expires_at,
            before.renewed_at,
            before.renewal_period,
        )

        # An operator shortens the period (PATCH), and the same hold can be approved.
        async with ctx.admin_db.transaction() as session:
            await session.execute(
                update(AgentCredentialBinding)
                .where(AgentCredentialBinding.credential_id == _CREDENTIAL)
                .values(renewal_period=3 * 86_400)
            )
        approved = await client.post(
            f"/executions/holds/{held_id}:decide",
            json={"decision": "approve", "renewal": {}},
        )
        assert approved.status_code == 200, approved.text
    renewed = (await _binding(ctx)).expires_at
    assert renewed is not None
    assert as_utc(renewed) > datetime.now(UTC) + timedelta(days=2)


async def test_approving_is_refused_while_the_binding_breaks_a_maximum_set_after_it(
    integration_context: Context, parties: _Parties, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = integration_context
    # The org set an idle maximum after the binding (which has no idle limit) was made.
    monkeypatch.setattr(ctx.config.grant_expiry, "max_idle_period", 14 * 86_400)
    held_id = (await _call(ctx, parties.agent))["held_execution_id"]
    before = await _binding(ctx)
    end_date = (datetime.now(UTC) + timedelta(days=3)).isoformat()
    async with _admin_client(ctx, parties.owner) as client:
        refused = await client.post(
            f"/executions/holds/{held_id}:decide",
            json={"decision": "approve", "renewal": {"expires_at": end_date}},
        )
        assert refused.status_code == 422, refused.text
        assert refused.json()["type"].endswith("grant_policy_limit_exceeded")
        assert (await client.get(f"/executions/holds/{held_id}")).json()["state"] == "pending"
        after = await _binding(ctx)
        assert (after.expires_at, after.renewed_at, after.max_idle_period) == (
            before.expires_at,
            before.renewed_at,
            before.max_idle_period,
        )

        approved = await client.post(
            f"/executions/holds/{held_id}:decide",
            json={
                "decision": "approve",
                "renewal": {"expires_at": end_date, "max_idle_period": "P7D"},
            },
        )
        assert approved.status_code == 200, approved.text
    assert (await _binding(ctx)).max_idle_period == 7 * 86_400


async def test_an_empty_renewal_recertifies_like_an_empty_patch(
    integration_context: Context, parties: _Parties
) -> None:
    """A binding that ran out of uses comes back with every limit it had, uses restored."""
    ctx = integration_context
    until = datetime.now(UTC) + timedelta(days=9)
    async with ctx.admin_db.transaction() as session:
        await session.execute(
            update(AgentCredentialBinding)
            .where(AgentCredentialBinding.credential_id == _CREDENTIAL)
            .values(
                expires_at=until,
                max_idle_period=14 * 86_400,
                idle_warning=True,
                max_quota=1,
                quota_remaining=0,
                after_expiry="hold",
            )
        )
    held_id = (await _call(ctx, parties.agent))["held_execution_id"]

    async with _admin_client(ctx, parties.owner) as client:
        approved = await client.post(
            f"/executions/holds/{held_id}:decide",
            json={"decision": "approve", "renewal": {}, "run": False},
        )
    assert approved.status_code == 200, approved.text

    binding = await _binding(ctx)
    assert as_utc(binding.expires_at) == until  # type: ignore[arg-type]
    assert (binding.max_idle_period, bool(binding.idle_warning)) == (14 * 86_400, True)
    assert (binding.max_quota, binding.quota_remaining) == (1, 1)
    assert as_utc(binding.renewed_at) > datetime.now(UTC) - timedelta(minutes=1)  # type: ignore[arg-type]


async def test_renewal_holds_never_count_against_the_pending_cap(
    integration_context: Context, parties: _Parties
) -> None:
    ctx = integration_context
    async with ctx.admin_db.transaction() as session:
        hold = await file_hold(
            session,
            agent_id=parties.agent.sub,
            actor_type=ActorType.AGENT.value,
            credential_id=_CREDENTIAL,
            matched_rule_id=None,
            api_vendor="api.example.com",
            api_name="payments",
            api_version="1",
            operation_id=None,
            method="POST",
            path="/v1/charges",
            body=b"{}",
            trace_id=None,
            execution_id="exec_cap",
            payload={},
            ttl_seconds=3600,
            max_pending=0,
            kind=HeldExecutionKind.GRANT_RENEWAL,
        )
    assert hold.joined is False


async def test_a_binding_set_to_refuse_is_never_held(
    integration_context: Context, parties: _Parties
) -> None:
    """``after_expiry: refuse`` keeps the plain 403: the agent asks its owner instead."""
    ended = _ended(_CREDENTIAL)
    assert _renewable(integration_context, parties.agent, ended)
    ended.holds_for_renewal = False
    assert not _renewable(integration_context, parties.agent, ended)


async def _ended_denial(
    ctx: Context,
    agent: Identity,
    *,
    credential_id: str | None = None,
    credential_name: str | None = None,
) -> CredentialBindingExpiredError:
    """The real resolver's 403 for the agent's ended bindings, with the call's selector."""
    with pytest.raises(CredentialBindingExpiredError) as refused:
        await derive_credential_bindings(
            deriver=CredentialBindingResolver(ctx.admin_db, ctx.control_db),
            identity=agent,
            api=APIReference(vendor="api.example.com", name="payments", version="1"),
            instance="/api.example.com/v1/charges",
            ctx=ctx,
            credential_id=credential_id,
            credential_name=credential_name,
        )
    return refused.value


async def test_a_renewal_hold_is_for_the_account_the_call_named(
    integration_context: Context, parties: _Parties
) -> None:
    """Two ended bindings cover the API: the hold, and its replay, use the named one."""
    ctx = integration_context
    by_id = await _ended_denial(ctx, parties.agent, credential_id=_OTHERS_CREDENTIAL)
    assert by_id.ended_credential_id == _OTHERS_CREDENTIAL
    by_name = await _ended_denial(ctx, parties.agent, credential_name=f"key-{_CREDENTIAL}")
    assert by_name.ended_credential_id == _CREDENTIAL

    ctx_req = ExecuteRequestContext(
        upstream_url=_URL,
        method="POST",
        trace_id="f" * 32,
        api_vendor="api.example.com",
        api_name="payments",
        api_version="1",
    )
    response = await _hold_call(
        _request(),
        ctx_req,
        ctx,
        parties.agent,
        credential_id=by_id.ended_credential_id or "",
        allowed_credential_ids=[by_id.ended_credential_id or ""],
        matched_rule_id=None,
        ended=by_id,
    )
    assert response.status_code == 202
    held_id = json.loads(bytes(response.body))["held_execution_id"]
    async with ctx.admin_db.session() as session:
        hold = (
            await session.execute(select(HeldExecution).where(HeldExecution.id == held_id))
        ).scalar_one()
        job = (await session.execute(select(Job).where(Job.id == hold.job_id))).scalar_one()
    assert hold.credential_id == _OTHERS_CREDENTIAL
    assert job.payload is not None
    payload = json.loads(
        await ctx.encryption.decrypt(
            job.payload[ENCRYPTED_PAYLOAD_KEY],
            context=held_payload_context(execution_id=job.execution_id or None, job_id=str(job.id)),
        )
    )
    assert payload["credential_id"] == _OTHERS_CREDENTIAL
    assert payload["allowed_credential_ids"] == [_OTHERS_CREDENTIAL]


async def test_several_ended_accounts_and_no_selector_hold_nothing(
    integration_context: Context, parties: _Parties
) -> None:
    """No guessing between accounts: a plain 403 that lists them, so the agent can name one."""
    ctx = integration_context
    refused = await _ended_denial(ctx, parties.agent)
    assert refused.ended_credential_id is None
    assert not _renewable(ctx, parties.agent, refused)
    assert "name the one you mean" in refused.detail
    assert refused.extra is not None
    assert [c["credential_id"] for c in refused.extra["expired_credentials"]] == sorted(
        [_CREDENTIAL, _OTHERS_CREDENTIAL]
    )
    # A selector naming no ended binding of the agent's holds nothing either.
    assert (
        await _ended_denial(ctx, parties.agent, credential_id="cred_nope")
    ).ended_credential_id is None


async def test_a_deactivated_account_is_never_held(
    integration_context: Context, parties: _Parties
) -> None:
    """Only an active credential could run once renewed."""
    ctx = integration_context
    async with ctx.control_db.transaction() as session:
        await session.execute(
            update(Credential).where(Credential.id == _OTHERS_CREDENTIAL).values(active=False)
        )
    alone = await _ended_denial(ctx, parties.agent)
    assert alone.ended_credential_id == _CREDENTIAL
    named = await _ended_denial(ctx, parties.agent, credential_id=_OTHERS_CREDENTIAL)
    assert named.ended_credential_id is None


_REGRANT = {
    "decision": "approve",
    "renewal": {"expires_at": (datetime.now(UTC) + timedelta(days=7)).isoformat(), "max_quota": 1},
}


async def _ended_policy(ctx: Context) -> tuple[Any, Any, Any]:
    binding = await _binding(ctx)
    return binding.expires_at, binding.max_quota, binding.renewed_at


async def test_an_expired_hold_renews_nothing(
    integration_context: Context, parties: _Parties
) -> None:
    """A hold past its deadline, not yet swept, refuses the approval and keeps access ended."""
    ctx = integration_context
    held_id = (await _call(ctx, parties.agent))["held_execution_id"]
    before = await _ended_policy(ctx)
    async with ctx.admin_db.transaction() as session:
        await session.execute(
            update(HeldExecution)
            .where(HeldExecution.id == held_id)
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )

    async with _admin_client(ctx, parties.owner) as client:
        decided = await client.post(f"/executions/holds/{held_id}:decide", json=_REGRANT)
    assert decided.status_code == 409, decided.text
    assert await _ended_policy(ctx) == before
    async with ctx.admin_db.session() as session:
        state = (
            await session.execute(select(HeldExecution.state).where(HeldExecution.id == held_id))
        ).scalar_one()
    assert state == "pending"


async def test_a_competing_denial_wins_and_nothing_is_renewed(
    integration_context: Context, parties: _Parties, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A denial landing between the approval's checks and its decision leaves access ended."""
    ctx = integration_context
    held_id = (await _call(ctx, parties.agent))["held_execution_id"]
    before = await _ended_policy(ctx)
    plan = HeldExecutionService._plan_renewal
    raced: list[bool] = []

    async def plan_then_lose_the_race(self: HeldExecutionService, *args: Any, **kwargs: Any) -> Any:
        planned = await plan(self, *args, **kwargs)
        if raced:
            return planned  # the competing denial's own planning
        raced.append(True)
        # Another reviewer denies the hold now, before this approval claims it.
        await HeldExecutionService(ctx).decide(
            held_id,
            DecideInput(decision=ApprovalDecision.DENY, reason="not this one"),
            identity=parties.admin,
        )
        return planned

    monkeypatch.setattr(HeldExecutionService, "_plan_renewal", plan_then_lose_the_race)
    async with _admin_client(ctx, parties.owner) as client:
        decided = await client.post(f"/executions/holds/{held_id}:decide", json=_REGRANT)
    assert decided.status_code == 409, decided.text
    assert await _ended_policy(ctx) == before
    async with ctx.admin_db.session() as session:
        state = (
            await session.execute(select(HeldExecution.state).where(HeldExecution.id == held_id))
        ).scalar_one()
    assert state == "denied"


async def test_a_failed_renewal_leaves_the_hold_pending(
    integration_context: Context, parties: _Parties, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The decision rolls back with a renewal that fails after it claimed the hold."""
    ctx = integration_context
    held_id = (await _call(ctx, parties.agent))["held_execution_id"]
    before = await _ended_policy(ctx)

    original = AgentGrantRenewer.renew

    async def wrapped(self: AgentGrantRenewer, **kwargs: Any) -> None:
        await original(self, **kwargs)
        raise RuntimeError("the write after the renewal failed")

    monkeypatch.setattr(AgentGrantRenewer, "renew", wrapped)
    async with _admin_client(ctx, parties.owner) as client:
        with pytest.raises(RuntimeError):
            await client.post(f"/executions/holds/{held_id}:decide", json=_REGRANT)
    assert await _ended_policy(ctx) == before
    async with ctx.admin_db.session() as session:
        state = (
            await session.execute(select(HeldExecution.state).where(HeldExecution.id == held_id))
        ).scalar_one()
    assert state == "pending"


async def _ask(ctx: Context, agent: Identity, *, body: bytes = b"{}") -> dict[str, Any]:
    """An ordinary require-approval hold on the same request ``_call`` would renew."""
    ctx_req = ExecuteRequestContext(
        upstream_url=_URL,
        method="POST",
        trace_id="f" * 32,
        api_vendor="api.example.com",
        api_name="payments",
        api_version="1",
    )
    response = await _hold_call(
        _request(body),
        ctx_req,
        ctx,
        agent,
        credential_id=_CREDENTIAL,
        allowed_credential_ids=[_CREDENTIAL],
        matched_rule_id=None,
    )
    assert response.status_code == 202
    return dict(json.loads(bytes(response.body)))


async def _hold_kind(ctx: Context, held_id: str) -> str:
    async with ctx.admin_db.session() as session:
        return str(
            (
                await session.execute(select(HeldExecution.kind).where(HeldExecution.id == held_id))
            ).scalar_one()
        )


async def test_a_renewal_hold_never_joins_an_ask_hold_on_the_same_request(
    integration_context: Context, parties: _Parties
) -> None:
    """The agent must get a renewal to review, not an Ask hold under the renewal directive."""
    ctx = integration_context
    ask_id = (await _ask(ctx, parties.agent))["held_execution_id"]

    renewal = await _call(ctx, parties.agent)

    assert renewal["held_execution_id"] != ask_id
    assert await _hold_kind(ctx, ask_id) == HeldExecutionKind.EXECUTION.value
    assert await _hold_kind(ctx, renewal["held_execution_id"]) == (
        HeldExecutionKind.GRANT_RENEWAL.value
    )
    # An identical retry of the renewal still joins the renewal, not a second hold.
    again = await _call(ctx, parties.agent)
    assert again["held_execution_id"] == renewal["held_execution_id"]


async def _use_counted(ctx: Context, *, remaining: int, after_expiry: str = "hold") -> None:
    async with ctx.admin_db.transaction() as session:
        await session.execute(
            update(AgentCredentialBinding)
            .where(AgentCredentialBinding.credential_id == _CREDENTIAL)
            .values(
                expires_at=None,
                max_quota=3,
                quota_remaining=remaining,
                after_expiry=after_expiry,
            )
        )


_API = APIReference(vendor="api.example.com", name="payments", version="1")


async def _spend(
    service: CredentialService, identity: Identity, *, use_key: str | None = None
) -> None:
    """The call is about to go out: take a use from the binding's count."""
    await service.take_use(
        identity=identity,
        credential_id=_CREDENTIAL,
        api_vendor=_API.vendor,
        api_name=_API.name,
        api_version=_API.version,
        use_key=use_key,
    )


@pytest.mark.parametrize(("after_expiry", "holds"), [("hold", True), ("refuse", False)])
async def test_losing_the_race_for_the_last_use_is_held_like_any_ended_binding(
    integration_context: Context, parties: _Parties, after_expiry: str, holds: bool
) -> None:
    """The 403 names the ended binding and whether its call is held for renewal."""
    ctx = integration_context
    await _use_counted(ctx, remaining=0, after_expiry=after_expiry)

    with pytest.raises(CredentialBindingExpiredError) as lost:
        await _spend(CredentialService(ctx), parties.agent)

    assert lost.value.ended_credential_id == _CREDENTIAL
    assert lost.value.holds_for_renewal is holds
    assert _renewable(ctx, parties.agent, lost.value) is (holds and ctx.encryption_enabled)


async def _uses_left(ctx: Context) -> int | None:
    return (await _binding(ctx)).quota_remaining


async def test_a_queued_job_is_charged_once_however_often_it_is_attempted(
    integration_context: Context, parties: _Parties
) -> None:
    ctx = integration_context
    await _use_counted(ctx, remaining=3)
    service = CredentialService(ctx)

    for _ in range(3):  # the worker retries the same job
        await _spend(service, parties.agent, use_key="job_retried")

    assert await _uses_left(ctx) == 2


async def test_separate_jobs_and_direct_calls_each_spend_a_use(
    integration_context: Context, parties: _Parties
) -> None:
    ctx = integration_context
    await _use_counted(ctx, remaining=3)
    service = CredentialService(ctx)

    await _spend(service, parties.agent, use_key="job_one")
    await _spend(service, parties.agent, use_key="job_two")
    await _spend(service, parties.agent)

    assert await _uses_left(ctx) == 0


async def test_naming_an_ended_binding_beside_a_live_one_is_told_it_ended(
    integration_context: Context, parties: _Parties
) -> None:
    """Not 'unknown credential id': the named binding ended, and its call is held for renewal."""
    ctx = integration_context
    async with ctx.admin_db.transaction() as session:
        await session.execute(
            update(AgentCredentialBinding)
            .where(AgentCredentialBinding.credential_id == _OTHERS_CREDENTIAL)
            .values(expires_at=None)
        )

    named = await _ended_denial(ctx, parties.agent, credential_id=_CREDENTIAL)

    assert named.ended_credential_id == _CREDENTIAL
    assert _renewable(ctx, parties.agent, named) is ctx.encryption_enabled

    # Naming the live one, or nothing, is not a denial at all.
    derived = await derive_credential_bindings(
        deriver=CredentialBindingResolver(ctx.admin_db, ctx.control_db),
        identity=parties.agent,
        api=APIReference(vendor="api.example.com", name="payments", version="1"),
        instance="/api.example.com/v1/charges",
        ctx=ctx,
        credential_id=_OTHERS_CREDENTIAL,
    )
    assert [bc.credential_id for bc in derived.credentials] == [_OTHERS_CREDENTIAL]


async def test_the_403_for_an_ended_binding_says_what_a_renewal_would_grant(
    integration_context: Context, parties: _Parties
) -> None:
    """The agent can tell its operator how long a renewal gives it, for either way a grant ends."""
    ctx = integration_context
    async with ctx.admin_db.transaction() as session:
        await session.execute(
            update(AgentCredentialBinding)
            .where(AgentCredentialBinding.credential_id == _CREDENTIAL)
            .values(expires_at=datetime.now(UTC) - timedelta(hours=1), renewal_period=30 * 86_400)
        )
    by_end_date = await _ended_denial(ctx, parties.agent, credential_id=_CREDENTIAL)
    assert by_end_date.extra is not None
    assert by_end_date.extra["expired_reason"] == "end_date"
    assert by_end_date.extra["renewal_period"] == "P30D"

    await _use_counted(ctx, remaining=0)
    with pytest.raises(CredentialBindingExpiredError) as lost:
        await _spend(CredentialService(ctx), parties.agent)
    assert lost.value.extra is not None
    assert lost.value.extra["expired_reason"] == "uses"
    assert lost.value.extra["renewal_period"] == "P30D"

"""Unit tests for the broker upstream scheme guard on HTTPS-only operations."""

from __future__ import annotations

import asyncio
import base64
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

import jentic_one.broker.services.execution.service as exec_service_mod
import jentic_one.broker.web.routers.execute as execute_mod
from jentic_one.broker.adapters.runners.http import HttpRunner
from jentic_one.broker.core.headers import JenticHeader
from jentic_one.broker.services.credentials.resolver import ResolvedCredential
from jentic_one.broker.services.execution.authorization import ExecutionAuthorization
from jentic_one.broker.services.idempotency import IdempotencyOutcome, IdempotencyState
from jentic_one.broker.web.errors import install_broker_error_handlers
from jentic_one.broker.web.routers.execute import _handle
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.broker.protocols import ResolveResult, RuleVerdict
from jentic_one.shared.config import AppConfig
from jentic_one.shared.crypto import LocalEncryptionService
from jentic_one.shared.deadline import RequestDeadlineExpiredError, bind_request_deadline
from jentic_one.shared.jobs.protocols import InjectedAuth
from jentic_one.shared.models import ActorType
from jentic_one.shared.models.credentials import CredentialType, StoredCredentialType
from jentic_one.shared.schemas import APIReference, OperationInfo
from jentic_one.shared.web.background_tasks import BackgroundTaskRegistry
from tests.unit.fake_tx import SessionScope


def _build_route_harness(
    monkeypatch: pytest.MonkeyPatch,
    sample_config_dict: dict[str, Any],
    *,
    plaintext_http_allowed: bool,
    verdict: RuleVerdict = RuleVerdict.ALLOW,
    idempotency: Any = None,
    injected_server_variables: dict[str, str] | None = None,
    stream_passthrough: bool = False,
) -> tuple[TestClient, dict[str, int], list[str]]:
    counts = {
        "egress": 0,
        "discover": 0,
        "authorize": 0,
        "hold": 0,
        "enqueue": 0,
        "runner": 0,
    }
    forwarded_urls: list[str] = []

    async def _validate(raw_url: str, egress: Any = None) -> str:
        counts["egress"] += 1
        return raw_url

    class _Resolver:
        async def resolve_operation(
            self, *, method: str, url: str, revision_id: object = None
        ) -> ResolveResult:
            counts["discover"] += 1
            return ResolveResult(
                operation=OperationInfo(
                    id="op-charges",
                    path="/v1/charges",
                    method=method,
                    relative_path="/v1/charges",
                ),
                api=APIReference(vendor="vendor", name="payments", version="v1"),
                path_params={},
                plaintext_http_allowed=plaintext_http_allowed,
            )

    selected = ResolvedCredential(
        credential_id="cred-1",
        name="vendor-cred",
        wire_type=CredentialType.BEARER_TOKEN,
        stored_type=StoredCredentialType.STATIC_BEARER_TOKEN,
        provider="vendor",
    )

    async def _authorize(*_args: Any, **_kwargs: Any) -> ExecutionAuthorization:
        counts["authorize"] += 1
        return ExecutionAuthorization(
            verdict=verdict,
            allowed_credential_ids=[selected.credential_id],
            selected_credential=selected,
            matched_rule_id="rule-1",
        )

    async def _resolve_credentials(*_args: Any, **_kwargs: Any) -> InjectedAuth:
        return InjectedAuth(
            headers={"Authorization": "Bearer upstream-token"},
            query_params={},
            cookies={},
            credential_id=selected.credential_id,
            credential_name=selected.name,
            server_variables=injected_server_variables,
        )

    async def _file_hold(*_args: Any, **_kwargs: Any) -> Any:
        counts["hold"] += 1
        raise AssertionError("file_hold must not be reached")

    async def _enqueue_job(*_args: Any, **_kwargs: Any) -> str:
        counts["enqueue"] += 1
        raise AssertionError("enqueue_job must not be reached")

    def _transport_handler(req: httpx.Request) -> httpx.Response:
        counts["runner"] += 1
        forwarded_urls.append(str(req.url))
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(execute_mod, "validate_upstream_url_async", _validate)
    monkeypatch.setattr(execute_mod, "authorize_execution", _authorize)
    monkeypatch.setattr(execute_mod, "_resolve_credentials", _resolve_credentials)
    monkeypatch.setattr(execute_mod, "_take_use", AsyncMock(return_value=None))
    monkeypatch.setattr(execute_mod, "file_hold", _file_hold)
    monkeypatch.setattr(execute_mod, "enqueue_job", _enqueue_job)
    monkeypatch.setattr(exec_service_mod, "record_execution", AsyncMock(return_value="exec_1"))
    monkeypatch.setattr(exec_service_mod, "emit_event", AsyncMock(return_value="evt_1"))

    cfg_dict = {
        **sample_config_dict,
        "credentials": {
            "encryption": {
                "active_id": "v1",
                "entries": [{"id": "v1", "material": base64.b64encode(b"k" * 32).decode()}],
            }
        },
    }
    cfg = AppConfig.model_validate(cfg_dict)
    cfg.broker.resilience.upstream.stream_passthrough_enabled = stream_passthrough
    assert cfg.credentials.encryption is not None
    encryption = LocalEncryptionService(cfg.credentials.encryption)
    ctx = SimpleNamespace(
        config=cfg,
        admin_db=SessionScope(object()),
        encryption_enabled=True,
        encryption=encryption,
    )

    client = httpx.AsyncClient(transport=httpx.MockTransport(_transport_handler))
    runner = HttpRunner(client)

    app = FastAPI()
    install_broker_error_handlers(app)
    app.state.broker_registry_resolver = _Resolver()

    identity = Identity(
        sub="agnt_test",
        actor_type=ActorType.AGENT,
        permissions=["execute"],
        expires_at=datetime(2999, 1, 1, tzinfo=UTC),
        active=True,
    )

    @app.api_route("/{upstream_url:path}", methods=["GET", "POST"])
    async def proxy(upstream_url: str, request: Request) -> Response:
        return await _handle(
            request,
            request.method,
            ctx,  # type: ignore[arg-type]
            identity,
            SimpleNamespace(),
            SimpleNamespace(),
            runner,
            idempotency,
        )

    return TestClient(app, raise_server_exceptions=False), counts, forwarded_urls


@pytest.mark.parametrize(
    ("extra_headers", "verdict"),
    [
        ({}, RuleVerdict.ALLOW),
        ({"Prefer": "respond-async"}, RuleVerdict.ALLOW),
        ({}, RuleVerdict.REQUIRE_APPROVAL),
    ],
)
def test_http_request_rejected_before_authorization_when_https_only(
    monkeypatch: pytest.MonkeyPatch,
    sample_config_dict: dict[str, Any],
    extra_headers: dict[str, str],
    verdict: RuleVerdict,
) -> None:
    client, counts, forwarded_urls = _build_route_harness(
        monkeypatch,
        sample_config_dict,
        plaintext_http_allowed=False,
        verdict=verdict,
    )

    resp = client.post("/http://api.vendor.example/v1/charges", headers=extra_headers)

    assert resp.status_code == 400, resp.text
    assert resp.headers["content-type"].startswith("application/problem+json")
    assert resp.headers[JenticHeader.ERROR_ORIGIN.value] == "broker"
    body = resp.json()
    assert body["type"] == "insecure_upstream_scheme"
    assert body["status"] == 400
    assert body["detail"] == "This API is only served over HTTPS; call it with https://."
    assert body["error_origin"] == "broker"
    assert body["instance"] == "/http://api.vendor.example/v1/charges"
    assert body["agent_directive"]["strategy"] == "retry"
    assert "https://" in body["agent_directive"]["human_readable_instruction"]
    assert counts == {
        "egress": 1,
        "discover": 1,
        "authorize": 0,
        "hold": 0,
        "enqueue": 0,
        "runner": 0,
    }
    assert forwarded_urls == []


def test_http_request_allowed_when_operation_permits_plaintext_http(
    monkeypatch: pytest.MonkeyPatch,
    sample_config_dict: dict[str, Any],
) -> None:
    client, counts, forwarded_urls = _build_route_harness(
        monkeypatch,
        sample_config_dict,
        plaintext_http_allowed=True,
    )

    resp = client.get("/http://api.vendor.example/v1/charges")

    assert resp.status_code == 200, resp.text
    assert counts["discover"] == 1
    assert counts["authorize"] == 1
    assert counts["runner"] == 1
    assert forwarded_urls == ["http://api.vendor.example/v1/charges"]


def test_https_request_allowed_when_operation_is_https_only(
    monkeypatch: pytest.MonkeyPatch,
    sample_config_dict: dict[str, Any],
) -> None:
    client, counts, forwarded_urls = _build_route_harness(
        monkeypatch,
        sample_config_dict,
        plaintext_http_allowed=False,
    )

    resp = client.get("/https://api.vendor.example/v1/charges")

    assert resp.status_code == 200, resp.text
    assert counts["discover"] == 1
    assert counts["authorize"] == 1
    assert counts["runner"] == 1
    assert forwarded_urls == ["https://api.vendor.example/v1/charges"]


@pytest.mark.parametrize("stalled", ["egress", "discover", "authorize"])
def test_a_stalled_pre_dispatch_phase_is_a_504_within_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
    sample_config_dict: dict[str, Any],
    stalled: str,
) -> None:
    """Egress, discovery and authorization each end at the request deadline."""
    client, counts, _ = _build_route_harness(
        monkeypatch, sample_config_dict, plaintext_http_allowed=True
    )

    async def _hang(*_args: Any, **_kwargs: Any) -> Any:
        await asyncio.sleep(30)

    app = client.app
    if stalled == "egress":
        monkeypatch.setattr(execute_mod, "validate_upstream_url_async", _hang)
    elif stalled == "discover":
        app.state.broker_registry_resolver = SimpleNamespace(resolve_operation=_hang)  # type: ignore[attr-defined]
    else:
        monkeypatch.setattr(execute_mod, "authorize_execution", _hang)
    # Shrink the deadline via the module's config lookup.
    monkeypatch.setattr(
        execute_mod, "bind_request_deadline", lambda _s: bind_request_deadline(0.05)
    )

    start = time.monotonic()
    resp = client.get("/http://api.vendor.example/v1/charges")

    assert time.monotonic() - start < 2.0
    assert resp.status_code == 504, resp.text
    assert resp.json()["type"] == "deadline_exceeded"
    assert counts["runner"] == 0


@pytest.mark.parametrize("stream", [False, True])
def test_a_stalled_credential_host_egress_recheck_is_a_504(
    monkeypatch: pytest.MonkeyPatch,
    sample_config_dict: dict[str, Any],
    stream: bool,
) -> None:
    """The second egress check (the credential's host) ends at the deadline too."""
    client, counts, _ = _build_route_harness(
        monkeypatch,
        sample_config_dict,
        plaintext_http_allowed=True,
        injected_server_variables={"region": "eu"},
        stream_passthrough=stream,
    )
    checks = 0

    async def _hang_on_recheck(raw_url: str, egress: Any = None) -> str:
        nonlocal checks
        checks += 1
        if checks > 1:
            await asyncio.sleep(30)
        return raw_url

    monkeypatch.setattr(execute_mod, "validate_upstream_url_async", _hang_on_recheck)
    monkeypatch.setattr(execute_mod, "bind_request_deadline", lambda _s: bind_request_deadline(0.2))

    start = time.monotonic()
    resp = client.get("/http://api.vendor.example/v1/charges")

    assert time.monotonic() - start < 3.0
    assert resp.status_code == 504, resp.text
    assert checks == 2
    assert counts["runner"] == 0


class _StalledClaimStore:
    """An idempotency store whose claim lands only after the deadline."""

    def __init__(self) -> None:
        self.released: list[str | None] = []
        self.release_seen = asyncio.Event()

    async def begin(self, caller: str, key: str, fingerprint: str) -> Any:
        await asyncio.sleep(0.3)
        return IdempotencyOutcome(IdempotencyState.FRESH, claim_id="claim-1")

    async def release(
        self, caller: str, key: str, fingerprint: str, *, claim_id: str | None
    ) -> bool:
        self.released.append(claim_id)
        self.release_seen.set()
        return True


def test_a_stalled_idempotency_claim_is_a_504_and_a_late_claim_is_released(
    monkeypatch: pytest.MonkeyPatch,
    sample_config_dict: dict[str, Any],
) -> None:
    store = _StalledClaimStore()
    client, counts, _ = _build_route_harness(
        monkeypatch, sample_config_dict, plaintext_http_allowed=True, idempotency=store
    )
    monkeypatch.setattr(
        execute_mod, "bind_request_deadline", lambda _s: bind_request_deadline(0.05)
    )

    start = time.monotonic()
    resp = client.post(
        "/http://api.vendor.example/v1/charges",
        headers={"Idempotency-Key": "k1"},
        content=b"{}",
    )

    assert time.monotonic() - start < 0.3
    assert resp.status_code == 504, resp.text
    assert counts["runner"] == 0


@pytest.mark.asyncio
async def test_a_claim_that_lands_after_the_deadline_is_released() -> None:
    store = _StalledClaimStore()
    registry = BackgroundTaskRegistry()
    with bind_request_deadline(0.05), pytest.raises(RequestDeadlineExpiredError):
        await execute_mod._begin_idempotency_within_deadline(
            store,  # type: ignore[arg-type]
            "caller",
            "k1",
            "fp",
            background_tasks=registry,
            release_timeout_s=5.0,
        )
    await asyncio.wait_for(store.release_seen.wait(), timeout=2)
    assert store.released == ["claim-1"]


@pytest.mark.asyncio
async def test_a_claim_that_lands_after_the_request_is_cancelled_is_released() -> None:
    store = _StalledClaimStore()
    registry = BackgroundTaskRegistry()
    request = asyncio.ensure_future(
        execute_mod._begin_idempotency_within_deadline(
            store,  # type: ignore[arg-type]
            "caller",
            "k1",
            "fp",
            background_tasks=registry,
            release_timeout_s=5.0,
        )
    )
    await asyncio.sleep(0.05)  # the claim write is in flight
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request  # the cancellation carries on
    await asyncio.wait_for(store.release_seen.wait(), timeout=2)
    assert store.released == ["claim-1"]

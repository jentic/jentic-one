"""Unit tests for the broker problem+json builder and error taxonomy mapping."""

from __future__ import annotations

import json
import typing
from datetime import UTC, datetime
from typing import Any, cast

import pytest
import structlog
from fastapi import FastAPI, Request
from fastapi.exception_handlers import websocket_request_validation_exception_handler
from fastapi.exceptions import RequestValidationError, WebSocketRequestValidationError
from fastapi.testclient import TestClient
from jentic.problem_details import ProblemDetailException
from sqlalchemy.exc import DBAPIError
from starlette.exceptions import HTTPException

from jentic_one.__main__ import _expand_allowed_dbs
from jentic_one.broker.core.directives import (
    AgentDirective,
    AgentStrategy,
    ambiguous_credential_binding_directive,
    credential_binding_expired_directive,
    credential_binding_suspended_directive,
    credential_identity_mismatch_directive,
    direct_action_denied_directive,
    direct_credential_identity_mismatch_directive,
    held_execution_directive,
    no_credential_binding_directive,
    suggested_permission_rules,
    switch_toolkit_directive,
)
from jentic_one.broker.core.errors import (
    AmbiguousCredentialMatchError,
    BrokerError,
    CredentialBindingExpiredError,
    CredentialNeedsReconnectError,
    CredentialNotProvisionedError,
    CredentialRefreshTransientError,
    CredentialUndecryptableError,
    DeadlineExceededError,
    UpstreamResponseTooLargeError,
    UpstreamTimeoutError,
    UpstreamTransportError,
)
from jentic_one.broker.core.headers import JenticHeader
from jentic_one.broker.core.problem import STATUS_BY_ERROR, broker_error_problem
from jentic_one.broker.core.schemas import (
    HeldExecutionAcceptedLinks,
    HeldExecutionAcceptedResponse,
)
from jentic_one.broker.web.app import create_app as create_broker_app
from jentic_one.broker.web.errors import (
    handle_broker_error,
    handle_database_unavailable,
    handle_discovery_error,
    handle_http_exception,
    handle_validation,
    install_broker_error_handlers,
    problem_response,
)
from jentic_one.broker.web.routers.execute import _FIXED_STATUS_BY_HANDLER
from jentic_one.control.web.schemas.permission_rules import PermissionRuleSchema
from jentic_one.shared.access_guidance import ConnectTarget
from jentic_one.shared.broker.execution import ErrorOrigin
from jentic_one.shared.broker.protocols import IdentityMismatch
from jentic_one.shared.config import AppConfig
from jentic_one.shared.context import Context
from jentic_one.shared.crypto import EncryptionBackendError
from jentic_one.shared.db.errors import (
    DatabaseCommitOutcomeUnknownError,
    DatabaseUnavailableError,
)
from jentic_one.shared.discovery.errors import (
    AmbiguousMatchError,
    DiscoveryError,
    MethodNotAllowedError,
    OperationNotFoundError,
    TooManyCandidatesError,
)
from jentic_one.shared.jobs.hold import HELD_AGENT_DIRECTIVE
from jentic_one.shared.state.backend import StateBackendCapacityError
from jentic_one.shared.web.app_factory import spa_aware_problem_detail_handler
from jentic_one.shared.web.errors import (
    DB_COMMIT_OUTCOME_UNKNOWN_DETAIL,
    encryption_backend_error_handler,
    request_validation_error_handler,
    state_backend_capacity_error_handler,
    unhandled_exception_handler,
)


def _body(resp: Any) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(bytes(resp.body)))


_ALLOWED_STRATEGIES = set(typing.get_args(AgentStrategy))


def test_directive_factories_emit_known_strategies() -> None:
    """Every directive factory must emit a strategy in the AgentStrategy
    vocabulary. This is the recovery contract autonomous agents depend on; a
    factory drifting to an unknown strategy (or the enum being trimmed) would
    silently break the loop. Go decodes directives into ``ux.Directive``
    (``cli/internal/cli/ux/execute.go``) via ``agentops.ParseAgentDirective``
    (``cli/internal/agentops/classify.go``); Python factories and Go directive
    handling must remain aligned on the wire vocabulary."""
    directives = [
        switch_toolkit_directive(503),
        credential_identity_mismatch_directive(
            mismatch=IdentityMismatch(
                expected_vendor="acme",
                expected_name="widgets",
                expected_version="1.0.0",
                found_vendor="acme",
                found_name="gadgets",
                found_version="1.0.0",
                would_match_if_normalized=False,
            )
        ),
        no_credential_binding_directive(
            vendor="acme", name="widgets", version="1.0.0", api_served=True
        ),
        ambiguous_credential_binding_directive(["cred_a", "cred_b"]),
        direct_credential_identity_mismatch_directive(
            mismatch=IdentityMismatch(
                expected_vendor="acme",
                expected_name="widgets",
                expected_version="1.0.0",
                found_vendor="acme",
                found_name="gadgets",
                found_version="1.0.0",
                would_match_if_normalized=False,
            )
        ),
        direct_action_denied_directive(),
        credential_binding_suspended_directive(vendor="acme", name="widgets", version="1.0.0"),
        credential_binding_expired_directive(vendor="acme", name="widgets", version="1.0.0"),
    ]
    for d in directives:
        assert d.strategy in _ALLOWED_STRATEGIES, d.strategy


def test_credential_binding_suspended_directive_asks_the_operator_only() -> None:
    """A suspended binding is the operator's to lift: no connect leg of any kind."""
    d = credential_binding_suspended_directive(vendor="acme", name="widgets", version="1.0.0")
    assert d.strategy == "prompt_human"
    assert d.parameters == {"api": {"vendor": "acme", "name": "widgets", "version": "1.0.0"}}
    instruction = d.human_readable_instruction
    assert "operator" in instruction
    assert "suspended" in instruction
    assert "jentic connect" not in instruction
    assert "request_connection" not in instruction


def test_credential_binding_expired_directive_asks_the_operator_to_renew() -> None:
    """An expired binding is the operator's to renew: no connect leg of any kind."""
    d = credential_binding_expired_directive(vendor="acme", name="widgets", version="1.0.0")
    assert d.strategy == "prompt_human"
    assert d.parameters == {"api": {"vendor": "acme", "name": "widgets", "version": "1.0.0"}}
    instruction = d.human_readable_instruction
    assert "operator" in instruction
    assert "renew" in instruction
    assert "jentic connect" not in instruction
    assert "request_connection" not in instruction


def test_credential_binding_expired_error_is_a_403() -> None:
    assert CredentialBindingExpiredError.default_type == "credential_binding_expired"
    assert STATUS_BY_ERROR[CredentialBindingExpiredError] == 403


def test_no_credential_binding_directive_names_surviving_commands() -> None:
    """The default-path missing-binding directive routes to the operator.

    Access requests are retired: neither variant may emit a
    ``suggested_command`` naming the removed ``jentic access`` group. Off the
    vendor registry (``connect_vendor=None``, the default) no command is
    fabricated at all: served → ask the operator to bind to the serving
    credential; unserved → ask the operator to connect/provision one first.
    Neither variant may reference the retired toolkit vocabulary.
    """
    served = no_credential_binding_directive(
        vendor="acme", name="widgets", version="1.0.0", api_served=True
    )
    assert served.strategy == "prompt_human"
    assert served.parameters["api_served"] is True
    assert "suggested_command" not in served.parameters
    assert "operator" in served.human_readable_instruction
    assert "toolkit" not in served.human_readable_instruction.lower()

    unserved = no_credential_binding_directive(
        vendor="acme", name="widgets", version="1.0.0", api_served=False
    )
    assert unserved.strategy == "prompt_human"
    assert unserved.parameters["api_served"] is False
    assert "suggested_command" not in unserved.parameters
    instruction = unserved.human_readable_instruction
    assert "operator" in instruction
    assert "provision" in instruction
    assert "toolkit" not in instruction.lower()


def test_no_credential_binding_directive_registry_vendor_suggests_connect() -> None:
    """When a connect target covers the API, the provisioning leg is
    agent-initiable — the directive carries a runnable ``suggested_command``
    (``jentic connect <key>``, the connect key, never the API id), the
    structured ``connect`` object MCP clients fill ``request_connection``
    from, and the prose teaches the relay loop. Approval and the binding
    grant stay human in the wording."""
    unserved = no_credential_binding_directive(
        vendor="github.com",
        name="api.github.com",
        version="1.0.0",
        api_served=False,
        connect=ConnectTarget(vendor_key="github"),
    )
    assert unserved.strategy == "prompt_human"
    assert unserved.parameters["suggested_command"] == "jentic connect github"
    assert unserved.parameters["connect"] == {"vendor_key": "github"}
    instruction = unserved.human_readable_instruction
    assert "jentic connect github" in instruction
    assert "request_connection" in instruction
    assert "approval_url" in instruction

    served = no_credential_binding_directive(
        vendor="github.com",
        name="api.github.com",
        version="1.0.0",
        api_served=True,
        connect=ConnectTarget(vendor_key="github", registration_id="oar_1"),
    )
    # Served keeps the bind-me-first ask; connect is the alternative, pinned
    # to the one shared app the directive names.
    assert served.parameters["suggested_command"] == "jentic connect github --registration oar_1"
    assert "jentic connect github --registration oar_1" in served.human_readable_instruction
    assert served.parameters["connect"] == {"vendor_key": "github", "registration_id": "oar_1"}
    assert "bind" in served.human_readable_instruction


def test_no_credential_binding_directive_carries_suggested_rules() -> None:
    """``suggested_rules`` rides the directive whether or not the agent can
    connect itself: it is the minimal rule to ask for with the credential."""
    rules = suggested_permission_rules(method="post", path="/v1/widgets")
    assert rules == [
        {"effect": "allow", "methods": ["POST"], "path": "/v1/widgets", "match_mode": "exact"}
    ]
    off_registry = no_credential_binding_directive(
        vendor="acme", name="widgets", version="1.0.0", api_served=False, suggested_rules=rules
    )
    assert off_registry.parameters["suggested_rules"] == rules
    assert "connect" not in off_registry.parameters
    assert "suggested_command" not in off_registry.parameters


def test_suggested_permission_rules_match_the_rule_schema() -> None:
    """The suggestion is the shape the permission-rule authoring schema
    accepts, and an unusable path yields no suggestion rather than one the
    schema would refuse."""
    (rule,) = suggested_permission_rules(method="GET", path="/v1/pets/42") or []
    assert PermissionRuleSchema.model_validate(rule).match_mode == "exact"
    assert suggested_permission_rules(method="GET", path="") is None
    assert suggested_permission_rules(method="", path="/v1/pets") is None


@pytest.mark.parametrize("api_served", [False, True])
def test_no_credential_binding_directive_relays_the_open_session(api_served: bool) -> None:
    """With an open connect session, the agent relays its link instead of connecting again."""
    url = "https://j1.example.com/app/agents?approve=cs_1"
    d = no_credential_binding_directive(
        vendor="github.com",
        name="api.github.com",
        version="1.0.0",
        api_served=api_served,
        connect=ConnectTarget(vendor_key="github"),
        suggested_rules=[
            {"effect": "allow", "methods": ["GET"], "path": "/x", "match_mode": "exact"}
        ],
        provisioning_url=url,
    )
    assert d.strategy == "prompt_human"
    assert d.parameters["provisioning_url"] == url
    assert d.parameters["api_served"] is api_served
    # A second connect would only duplicate the pending request.
    assert "suggested_command" not in d.parameters
    assert "connect" not in d.parameters
    # The minimal rule still rides along for the approver.
    assert d.parameters["suggested_rules"][0]["path"] == "/x"
    assert url in d.human_readable_instruction
    assert "Do not start another" in d.human_readable_instruction


def test_no_credential_binding_directive_suggests_api_connect_when_enabled() -> None:
    """With API connect requests enabled (``connect_api``) and no vendor key,
    the directive names the API itself — ``suggested_command`` for the CLI
    and ``connect.api`` for an MCP client's ``request_connection`` — and
    teaches relay-then-end-your-turn. A vendor key still wins."""
    unserved = no_credential_binding_directive(
        vendor="acme",
        name="pets",
        version="v1",
        api_served=False,
        connect_api=True,
    )
    assert unserved.parameters["suggested_command"] == "jentic connect --api acme/pets/v1"
    assert unserved.parameters["connect"] == {
        "api": {"vendor": "acme", "name": "pets", "version": "v1"}
    }
    instruction = unserved.human_readable_instruction
    assert "jentic connect --api acme/pets/v1" in instruction
    assert "request_connection" in instruction
    assert "end your turn" in instruction
    assert "include the auth type" not in instruction

    served = no_credential_binding_directive(
        vendor="acme", name="pets", version="v1", api_served=True, connect_api=True
    )
    assert served.parameters["connect"]["api"]["name"] == "pets"
    assert "bind" in served.human_readable_instruction
    assert "jentic connect --api acme/pets/v1" in served.human_readable_instruction

    vendor_wins = no_credential_binding_directive(
        vendor="github.com",
        name="api.github.com",
        version="1.0.0",
        api_served=False,
        connect=ConnectTarget(vendor_key="github"),
        connect_api=True,
    )
    assert vendor_wins.parameters["suggested_command"] == "jentic connect github"
    assert vendor_wins.parameters["connect"] == {"vendor_key": "github"}

    # An open connect session still wins over the API target.
    pending = no_credential_binding_directive(
        vendor="acme",
        name="pets",
        version="v1",
        api_served=False,
        connect_api=True,
        provisioning_url="https://j1.example.com/app/agents?approve=cs_1",
    )
    assert "connect" not in pending.parameters
    assert "suggested_command" not in pending.parameters

    gate_off = no_credential_binding_directive(
        vendor="acme", name="pets", version="v1", api_served=False
    )
    assert "suggested_command" not in gate_off.parameters
    assert "connect" not in gate_off.parameters
    assert "include the auth type" in gate_off.human_readable_instruction


def test_ambiguous_credential_binding_directive_disambiguates_by_header() -> None:
    """The direct-path 409 twin retries via the Jentic-Credential-Id header.

    ``modify_headers`` + ``parameters.headers`` is the machine contract; the
    prose names ``Jentic-Credential-Name`` as the alternative when names are
    unique.
    """
    d = ambiguous_credential_binding_directive(["cred_a", "cred_b"])
    assert d.strategy == "modify_headers"
    assert d.parameters["candidates"] == ["cred_a", "cred_b"]
    assert d.parameters["headers"] == {"Jentic-Credential-Id": "cred_a"}
    assert "Jentic-Credential-Name" in d.human_readable_instruction


def test_credential_identity_mismatch_directive_has_no_fabricated_command() -> None:
    """The mismatch directive names expected/found but emits no CLI command.

    Fixing a credential is an operator action with no verbatim agent-runnable
    command, so a ``suggested_command`` here would be fiction the CLI prints
    verbatim (review B2)."""
    d = credential_identity_mismatch_directive(
        mismatch=IdentityMismatch(
            expected_vendor="acme",
            expected_name="widgets",
            expected_version="1.0.0",
            found_vendor="acme",
            found_name="gadgets",
            found_version="1.0.0",
            would_match_if_normalized=False,
        )
    )
    assert "suggested_command" not in d.parameters
    assert d.parameters["expected"]["name"] == "widgets"
    assert d.parameters["found"]["name"] == "gadgets"
    assert d.parameters["would_match_if_normalized"] is False
    # Expected/found identities must appear so the operator can act.
    assert "acme/widgets/1.0.0" in d.human_readable_instruction
    assert "acme/gadgets/1.0.0" in d.human_readable_instruction


def test_credential_identity_mismatch_directive_renders_unset_axes() -> None:
    """A vendor-wide (unset name) found identity renders ``vendor/*/version`` (review N6).

    Without the ``*`` placeholder, ``(acme, None, "1.0.0")`` would render as the
    ambiguous ``acme/1.0.0`` — indistinguishable from vendor/name."""
    d = credential_identity_mismatch_directive(
        mismatch=IdentityMismatch(
            expected_vendor="acme",
            expected_name="widgets",
            expected_version="1.0.0",
            found_vendor="acme",
            found_name=None,
            found_version="1.0.0",
            would_match_if_normalized=False,
        )
    )
    assert "acme/*/1.0.0" in d.human_readable_instruction


def test_credential_identity_mismatch_directive_would_normalize_message() -> None:
    """When only normalization differs, the instruction says so (#746 legacy row)."""
    d = credential_identity_mismatch_directive(
        mismatch=IdentityMismatch(
            expected_vendor="acme",
            expected_name="widgets",
            expected_version="1.0.0",
            found_vendor="Acme.com",
            found_name="Widgets",
            found_version="1.0.0",
            would_match_if_normalized=True,
        )
    )
    assert "normaliz" in d.human_readable_instruction.lower()
    assert d.parameters["would_match_if_normalized"] is True


def test_problem_response_defaults() -> None:
    resp = problem_response(404, "not found")
    assert resp.status_code == 404
    assert resp.media_type == "application/problem+json"
    body = _body(resp)
    assert body["type"] == "about:blank"
    assert body["title"] == "not found"
    assert body["detail"] == "not found"
    assert body["status"] == 404
    assert body["error_origin"] == "broker"
    assert "agent_directive" not in body


def test_problem_response_sets_origin_header() -> None:
    resp = problem_response(504, "timeout", origin=ErrorOrigin.UPSTREAM)
    assert resp.headers[JenticHeader.ERROR_ORIGIN.value] == "upstream"
    assert _body(resp)["error_origin"] == "upstream"


def test_problem_response_embeds_directive() -> None:
    directive = switch_toolkit_directive(503)
    resp = problem_response(503, "bad gateway", directive=directive)
    body = _body(resp)
    assert body["agent_directive"]["strategy"] == "switch_toolkit"
    assert body["agent_directive"]["parameters"]["upstream_status"] == 503


def test_problem_response_merges_extra_and_headers() -> None:
    resp = problem_response(
        429,
        "slow down",
        extra={"retry_after_seconds": 5},
        headers={"Retry-After": "5"},
    )
    assert resp.headers["Retry-After"] == "5"
    assert _body(resp)["retry_after_seconds"] == 5


def test_status_table_maps_taxonomy() -> None:
    assert STATUS_BY_ERROR[AmbiguousCredentialMatchError] == 409
    assert STATUS_BY_ERROR[UpstreamTimeoutError] == 504
    assert STATUS_BY_ERROR[UpstreamTransportError] == 502


def test_status_table_maps_credential_errors() -> None:
    # These must map to specific statuses, not fall through to a bare
    # BrokerError -> 500.
    assert STATUS_BY_ERROR[CredentialNotProvisionedError] == 424
    assert STATUS_BY_ERROR[CredentialUndecryptableError] == 424
    # A revoked *stored* grant is a failed dependency, not a challenge to the
    # caller's own bearer token: it shares 424 with its sibling credential
    # failures. A 401 here would tell an SDK to re-authenticate itself, which
    # can never clear a revoked upstream grant.
    assert STATUS_BY_ERROR[CredentialNeedsReconnectError] == 424
    assert STATUS_BY_ERROR[CredentialRefreshTransientError] == 502


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (CredentialNotProvisionedError("nope"), 424),
        (CredentialUndecryptableError("undecryptable"), 424),
        (CredentialNeedsReconnectError("reconnect"), 424),
        (CredentialRefreshTransientError("transient"), 502),
    ],
)
async def test_handler_maps_credential_errors(error: Any, expected_status: int) -> None:
    resp = await handle_broker_error(cast(Any, None), error)
    assert resp.status_code == expected_status


def test_broker_error_carries_contract() -> None:
    err = BrokerError(
        "no match",
        origin=ErrorOrigin.BROKER,
        directive=AgentDirective(strategy="fatal", human_readable_instruction="give up"),
    )
    assert err.detail == "no match"
    assert err.origin is ErrorOrigin.BROKER
    assert err.directive is not None
    assert err.directive.strategy == "fatal"


@pytest.mark.parametrize(
    ("exc", "status", "want_type"),
    [
        (UpstreamTimeoutError("slow"), 504, "upstream_timeout"),
        (DeadlineExceededError("late"), 504, "deadline_exceeded"),
        (CredentialRefreshTransientError("cred_1: Timeout"), 502, "refresh_transient_error"),
        (UpstreamResponseTooLargeError("too big"), 502, "upstream_response_too_large"),
        (UpstreamTransportError("transport"), 502, "upstream_transport_error"),
    ],
    ids=lambda v: type(v).__name__ if isinstance(v, Exception) else str(v),
)
def test_broker_generated_5xx_is_typed_and_broker_origin(exc, status, want_type) -> None:
    """#1675: the 5xx the broker generates itself (no upstream answer exists) are
    stamped ``broker`` and carry a distinct problem type, so the CLI and MCP
    classify them as TRANSPORT_ERROR instead of passing them through."""
    body = broker_error_problem(exc)
    assert body["status"] == status
    assert body["type"] == want_type
    assert body["error_origin"] == "broker"


def test_explicit_type_overrides_the_class_default() -> None:
    assert UpstreamTimeoutError("x", type="upstream_connect_failed").type == (
        "upstream_connect_failed"
    )


def test_database_unavailable_is_a_broker_origin_503_without_internals() -> None:
    """A lost broker-DB connection answers a typed 503, not a bare 500.

    The driver message (host, user, SQL) never reaches the client, and no
    retry directive is offered because the failure may follow dispatch.
    """
    app = FastAPI()
    install_broker_error_handlers(app)

    @app.get("/boom")
    async def boom() -> None:
        raise DatabaseUnavailableError("connection is closed host=db.internal user=broker")

    resp = TestClient(app).get("/boom")

    assert resp.status_code == 503
    assert resp.headers["content-type"].startswith("application/problem+json")
    assert resp.headers[JenticHeader.ERROR_ORIGIN.value] == "broker"
    body = resp.json()
    assert body["type"] == "database_unavailable"
    assert body["error_origin"] == "broker"
    assert "agent_directive" not in body
    assert "db.internal" not in resp.text


def test_database_unavailable_log_has_no_traceback_or_sql() -> None:
    """The 503 log names the error type and a short detail, never the chained SQL.

    The cause is a SQLAlchemy error whose ``str()`` carries the statement and
    bound parameters; a traceback would render it. A subclass (connection lost
    at commit) resolves to the same 503 handler.
    """
    app = FastAPI()
    install_broker_error_handlers(app)

    @app.get("/boom")
    async def boom() -> None:
        cause = DBAPIError(
            "SELECT secret FROM creds WHERE id = %(id)s",
            {"id": "hunter2"},
            Exception("connection is closed"),
            connection_invalidated=True,
        )
        raise DatabaseCommitOutcomeUnknownError("connection is closed") from cause

    with structlog.testing.capture_logs() as logs:
        resp = TestClient(app).get("/boom")

    assert resp.status_code == 503
    assert resp.json()["type"] == "database_unavailable"
    [entry] = [e for e in logs if e["event"] == "broker_database_unavailable"]
    assert entry["log_level"] == "warning"
    assert "exc_info" not in entry
    assert entry["error_type"] == "DatabaseCommitOutcomeUnknownError"
    assert entry["cause"] == "DBAPIError"
    assert entry["error"] == "connection is closed"
    rendered = repr(entry)
    assert "SELECT" not in rendered
    assert "hunter2" not in rendered


def test_commit_outcome_unknown_asks_the_client_to_check_before_retrying() -> None:
    """A write that may have landed gets the shared check-before-retrying detail."""
    app = FastAPI()
    install_broker_error_handlers(app)

    @app.get("/boom")
    async def boom() -> None:
        raise DatabaseCommitOutcomeUnknownError("connection is closed")

    resp = TestClient(app).get("/boom")

    assert resp.status_code == 503
    body = resp.json()
    assert body["type"] == "database_unavailable"
    assert body["detail"] == DB_COMMIT_OUTCOME_UNKNOWN_DETAIL
    assert "agent_directive" not in body


def test_action_denied_directive_offers_the_edit_or_points_at_the_open_one() -> None:
    """A rules denial names the binding and the minimal rule to ask for; with an
    edit already open it links the owner to that one instead."""
    rules = suggested_permission_rules(method="post", path="/v1/send")
    asked = direct_action_denied_directive(credential_id="cred_1", suggested_rules=rules)
    assert asked.strategy == "prompt_human"
    assert asked.parameters["edit"] == {"credential_id": "cred_1", "suggested_rules": rules}
    assert asked.parameters["suggested_command"] == "jentic access edit cred_1"
    assert "request_access_change" in asked.human_readable_instruction

    pending = direct_action_denied_directive(
        credential_id="cred_1",
        suggested_rules=rules,
        open_edit_url="https://one.example/app/agents?approve=cs_1",
    )
    assert pending.parameters == {"provisioning_url": "https://one.example/app/agents?approve=cs_1"}
    assert "amend" in pending.human_readable_instruction


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "status", "want_type"),
    [
        (
            OperationNotFoundError(detail="Operation not found — unregistered upstream URL."),
            404,
            "operation_not_found",
        ),
        (MethodNotAllowedError(["GET", "PUT"]), 405, "method_not_allowed"),
        (AmbiguousMatchError(2), 409, "ambiguous_match"),
        (TooManyCandidatesError(), 503, "too_many_candidates"),
    ],
    ids=lambda v: type(v).__name__ if isinstance(v, Exception) else str(v),
)
async def test_discovery_errors_render_as_broker_problems(
    exc: DiscoveryError, status: int, want_type: str
) -> None:
    """#1962: the shared discovery errors (raised by the broker for an unregistered
    URL, and by the in-process registry resolver) render as broker problems:
    their own status and ``type``, ``broker`` origin, and ``Allow`` on a 405."""
    request = Request(
        {"type": "http", "method": "GET", "path": "/api.example.com/x", "headers": []}
    )
    resp = await handle_discovery_error(request, exc)
    assert resp.status_code == status
    assert resp.media_type == "application/problem+json"
    assert resp.headers[JenticHeader.ERROR_ORIGIN.value] == "broker"
    expected: dict[str, Any] = {
        "type": want_type,
        "title": exc.detail,
        "status": status,
        "detail": exc.detail,
        "error_origin": "broker",
        "instance": "/api.example.com/x",
    }
    if isinstance(exc, MethodNotAllowedError):
        expected["allowed_methods"] = ["GET", "PUT"]
        assert resp.headers["Allow"] == "GET, PUT"
    else:
        assert "Allow" not in resp.headers
    assert _body(resp) == expected


def test_installed_handlers_render_a_raised_discovery_error() -> None:
    """A discovery error escaping a broker route is a typed problem, never a 500."""
    app = FastAPI()
    install_broker_error_handlers(app)

    @app.get("/boom")
    async def boom() -> None:
        raise TooManyCandidatesError()

    resp = TestClient(app).get("/boom")
    assert resp.status_code == 503
    assert resp.json()["type"] == "too_many_candidates"
    assert resp.headers[JenticHeader.ERROR_ORIGIN.value] == "broker"


def test_every_registered_http_handler_has_a_classification_contract(
    sample_config_dict: dict[str, Any],
) -> None:
    """A new broker handler registration must also update failure classification."""
    config = AppConfig.model_validate(sample_config_dict)
    ctx = Context(config, allowed_dbs=_expand_allowed_dbs(["broker"], config))
    app = create_broker_app(ctx)

    assert app.exception_handlers == {
        HTTPException: handle_http_exception,
        RequestValidationError: handle_validation,
        WebSocketRequestValidationError: websocket_request_validation_exception_handler,
        ProblemDetailException: spa_aware_problem_detail_handler,
        EncryptionBackendError: encryption_backend_error_handler,
        StateBackendCapacityError: state_backend_capacity_error_handler,
        Exception: unhandled_exception_handler,
        BrokerError: handle_broker_error,
        DiscoveryError: handle_discovery_error,
        DatabaseUnavailableError: handle_database_unavailable,
    }
    assert {
        handle_validation: 422,
        request_validation_error_handler: 422,
        encryption_backend_error_handler: 503,
        state_backend_capacity_error_handler: 503,
        handle_database_unavailable: 503,
        unhandled_exception_handler: 500,
    } == _FIXED_STATUS_BY_HANDLER


def test_held_execution_directive_is_a_structured_object() -> None:
    """A held 202 carries the same directive object a denial does, not bare prose.

    An agent switching on ``agent_directive.strategy`` must keep working when a
    human decision is required — the one moment the field matters most. The
    prose stays reachable as ``human_readable_instruction``.
    """
    directive = held_execution_directive(
        held_execution_id="held_abc",
        review_url="https://jentic.example/app/agents/approvals/held_abc",
        instruction=HELD_AGENT_DIRECTIVE,
    )
    assert directive.strategy == "prompt_human"
    assert directive.human_readable_instruction == HELD_AGENT_DIRECTIVE
    assert directive.parameters == {
        "held_execution_id": "held_abc",
        "review_url": "https://jentic.example/app/agents/approvals/held_abc",
    }


def test_held_accepted_response_serializes_the_directive_as_an_object() -> None:
    """The 202 body's ``agent_directive`` is an object with the directive's three keys."""
    body = HeldExecutionAcceptedResponse(
        held_execution_id="held_abc",
        review_url="https://jentic.example/app/agents/approvals/held_abc",
        expires_at=datetime(2026, 1, 1, tzinfo=UTC),
        agent_directive=held_execution_directive(
            held_execution_id="held_abc",
            review_url="https://jentic.example/app/agents/approvals/held_abc",
            instruction=HELD_AGENT_DIRECTIVE,
        ),
        links=HeldExecutionAcceptedLinks(
            self_link="/executions/holds/held_abc",
            result="/executions/holds/held_abc/result",
            withdraw="/executions/holds/held_abc:withdraw",
            explain="/executions/holds/held_abc:explain",
        ),
    )
    dumped = json.loads(body.model_dump_json(by_alias=True))
    assert dumped["_links"]["explain"] == "/executions/holds/held_abc:explain"
    assert set(dumped["agent_directive"]) == {
        "strategy",
        "parameters",
        "human_readable_instruction",
    }
    assert dumped["agent_directive"]["strategy"] == "prompt_human"

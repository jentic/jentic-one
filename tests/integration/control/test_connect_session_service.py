"""Integration tests for ConnectSessionService — real control DB, faked HTTP.

Exercises the state-machine transitions and dispatch logic that only
show up when the service is talking to real ORM rows through the
control DB. Vendor HTTP is faked at the seam (``device_authorization`` /
``httpx.AsyncClient``); everything below the service — repositories,
credential rows, aux tables, ``oauth_token`` — is real.

The scope of this file is deliberately the transitions that flow-handler
unit tests can't reach on their own: session/credential dispatch, the
callback path's mark-terminal, and the create + confirm handoffs that
have to leave the DB in a consistent shape for the poll scanner to
find them.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import ANY, AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from jentic.problem_details import ProblemDetailException, problem_detail_exception_handler
from pydantic import SecretStr
from sqlalchemy import delete, event, select, text, update

from jentic_one.admin.core.schema.agent_credential_bindings import AgentCredentialBinding
from jentic_one.admin.core.schema.events import Event
from jentic_one.admin.repos import AgentCredentialBindingRepository
from jentic_one.admin.services.event_service import EventService
from jentic_one.admin.services.schemas.events import EventFilter
from jentic_one.broker.repos.credential_binding_resolver import CredentialBindingResolver
from jentic_one.control.core.schema.connect_nonces import ConnectNonce
from jentic_one.control.core.schema.connect_session_outcomes import ConnectSessionOutcome
from jentic_one.control.core.schema.connect_session_revisions import ConnectSessionRevision
from jentic_one.control.core.schema.connect_sessions import ConnectSession
from jentic_one.control.core.schema.credentials import Credential
from jentic_one.control.core.schema.device_authorization_credentials import (
    DeviceAuthorizationCredential,
)
from jentic_one.control.core.schema.oauth_client_credentials import OAuthClientCredential
from jentic_one.control.core.schema.oauth_tokens import OAuthToken
from jentic_one.control.repos import (
    AgentPermissionRuleRepository,
    CredentialRepository,
    OAuthTokenRepository,
)
from jentic_one.control.repos.connect_session_outcome_repo import (
    ConnectSessionOutcomeRepository,
)
from jentic_one.control.repos.connect_session_repo import ConnectSessionRepository
from jentic_one.control.repos.connect_session_revision_repo import (
    ConnectSessionRevisionRepository,
)
from jentic_one.control.repos.device_authorization_credential_repo import (
    DeviceAuthorizationCredentialRepository,
)
from jentic_one.control.repos.effects_repo import EffectsRepository
from jentic_one.control.repos.prerequisite_repo import PrerequisiteRepository
from jentic_one.control.services.credentials.connect_service import ConnectService
from jentic_one.control.services.credentials.errors import (
    CredentialManagedError,
    CredentialNotFoundError,
)
from jentic_one.control.services.credentials.providers.base import NotConnectableError
from jentic_one.control.services.credentials.schemas.connect import (
    ConnectRequest,
    DeviceAuthorizationChallenge,
)
from jentic_one.control.services.credentials.schemas.credentials import CredentialCreate
from jentic_one.control.services.credentials.schemas.provision import APIReference
from jentic_one.control.services.credentials.service import CredentialService
from jentic_one.control.services.credentials.state import StateReplayedError, new_browser_binding
from jentic_one.control.services.integrations import connect_session_service, identity_echo
from jentic_one.control.services.integrations import device_authorization as df
from jentic_one.control.services.integrations.connect_session_service import (
    ApiTarget,
    AuthCodeConfirmResult,
    ConnectSessionService,
    DeviceAuthorizationConfirmResult,
    SessionAmend,
    StatusResult,
)
from jentic_one.control.services.integrations.edits import EditRequest, RuleAdd
from jentic_one.control.services.integrations.errors import (
    AgentInactiveError,
    AgentNotFoundError,
    AmendFieldsMismatchError,
    BindingSuspendedError,
    ConfirmationForbiddenError,
    ConfirmKindMismatchError,
    ConnectOpenError,
    DeviceFlowInProgressError,
    EditBindingNotFoundError,
    EditOpenError,
    InvalidPollTokenError,
    InvalidStateTransitionError,
    ManualFlowsDisabledError,
    OAuthAppChangedError,
    RevisionChangedError,
    RevisionRequiredError,
    RuleSetConfirmForbiddenError,
    RulesRequiredError,
    ScopesNotSupportedError,
    ScopeValidationError,
    SecuritySchemesLookupUnavailableError,
    SessionClosedError,
    TooManyRevisionsError,
)
from jentic_one.control.services.integrations.flow_handlers.base import StatusReport, SuccessTokens
from jentic_one.control.services.integrations.flow_handlers.device_authorization import (
    DeviceAuthorizationHandler,
)
from jentic_one.control.services.integrations.revisions import revision_digest
from jentic_one.control.web.app import get_exception_handlers
from jentic_one.control.web.connect_limits import install_connect_limiters
from jentic_one.control.web.routers import integrations as integrations_router
from jentic_one.registry.core.schema.api_revisions import ApiRevision
from jentic_one.registry.core.schema.apis import Api
from jentic_one.registry.core.schema.operation_url_index import OperationURLIndex
from jentic_one.registry.core.schema.operations import Operation
from jentic_one.registry.core.schema.security_schemes import SecurityScheme, SecuritySchemeFlow
from jentic_one.registry.core.schema.servers import Server, ServerVariable
from jentic_one.registry.core.schema.spec_files import SpecFile
from jentic_one.registry.services.catalog.service import CatalogEntryView, CatalogService
from jentic_one.registry.services.import_service import ImportHandler
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.auth.permission_catalog import OWNER_CREDENTIALS_READ
from jentic_one.shared.config import (
    DirectOAuth2ProviderConfig,
    VendorAuthConfig,
    VendorAuthorizationCodeFlowConfig,
    VendorDeviceAuthorizationFlowConfig,
    VendorIdentityProbeConfig,
    VendorScopeConfig,
)
from jentic_one.shared.context import Context
from jentic_one.shared.crypto import (
    EncryptionAccessDeniedError,
    EncryptionUnavailableError,
    LocalEncryptionService,
    hash_secret,
    oauth_access_token_context,
    oauth_refresh_token_context,
)
from jentic_one.shared.db.errors import DatabaseIntegrityError
from jentic_one.shared.db.ids import generate_ksuid
from jentic_one.shared.db.session import DatabaseSession
from jentic_one.shared.models import ActorType
from jentic_one.shared.models.credentials import CredentialType
from jentic_one.shared.models.events import EventSeverity, EventType
from jentic_one.shared.pagination import InvalidCursorError, encode_cursor
from jentic_one.shared.web.deps import resolve_identity
from jentic_one.testing.encryption import FakeBackendBehaviour, FakeEncryptionBackend
from jentic_one.wiring import InProcessCatalogAutoImporter
from tests.harness.http_doubles import spec_client

pytestmark = pytest.mark.integration

# The approver's browser; its cookie value accompanies each callback below.
_BINDING = new_browser_binding()


async def _revision(ctx: Context, session_id: str) -> str:
    """The session's current revision, which every confirm names."""
    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, session_id)
    assert row is not None and row.current_revision_id is not None
    return row.current_revision_id


_USER_ID = "usr_alice"
_AGENT_ID = "agnt_scout"
_OTHER_USER_ID = "usr_mallory"

# Confirming for an owned agent needs both write permissions (the bind
# route's own gate is ``agents:write``).
_USER_IDENTITY = Identity(sub=_USER_ID, permissions=["credentials:write", "agents:write"])
_OTHER_USER_IDENTITY = Identity(
    sub=_OTHER_USER_ID, permissions=["credentials:write", "agents:write"]
)
_AGENT_IDENTITY = Identity(
    sub=_AGENT_ID, permissions=["credentials:write"], actor_type=ActorType.AGENT
)


@pytest.fixture()
async def clean_session_tables(control_db: DatabaseSession) -> AsyncGenerator[None, None]:
    """Reset every table this test file writes to, before and after."""
    tables = (
        ConnectNonce,
        ConnectSessionOutcome,
        ConnectSessionRevision,
        ConnectSession,
        OAuthToken,
        OAuthClientCredential,
        DeviceAuthorizationCredential,
        Credential,
    )
    for _phase in ("before", "after"):
        pass  # loop scaffolding; the real cleanup is below

    async with control_db.session() as session:
        for table in tables:
            await session.execute(delete(table))
        await session.commit()
    yield
    async with control_db.session() as session:
        for table in tables:
            await session.execute(delete(table))
        await session.commit()


@pytest.fixture()
async def seed_agent(integration_context: Context) -> AsyncGenerator[None, None]:
    """Seed the admin-DB agent row ``:confirm``'s ownership validation reads.

    Confirm now verifies the bound agent exists and is owned by the
    confirming caller (owner-or-admin) before writing rules/bindings, so
    every test that confirms an agent-carrying session needs this row.
    """
    async with integration_context.admin_db.session() as session:
        # ``agents.owner_id`` FKs to ``users.id`` — seed the owner first.
        await session.execute(
            text(
                "INSERT INTO users (id, email, first_name, last_name) "
                "VALUES (:id, :email, 'Alice', 'Test')"
            ),
            {"id": _USER_ID, "email": "alice@example.test"},
        )
        await session.execute(
            text(
                "INSERT INTO agents (id, name, registered_by, owner_id, status) "
                "VALUES (:id, :name, :registered_by, :owner_id, 'approved')"
            ),
            {
                "id": _AGENT_ID,
                "name": "scout",
                "registered_by": _USER_ID,
                "owner_id": _USER_ID,
            },
        )
        await session.commit()
    yield
    async with integration_context.admin_db.session() as session:
        await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": _AGENT_ID})
        await session.execute(text("DELETE FROM users WHERE id = :id"), {"id": _USER_ID})
        await session.commit()


@pytest.fixture()
def seed_test_vendors(integration_context: Context) -> None:
    """Install a device-flow and an auth-code vendor entry on the live config.

    The vendor registry is a plain dict on ``ctx.config.vendors.entries``,
    so we can add integration-only entries without touching production
    config. Both entries carry the same catalog api_id shape a real
    vendor would (``vendor.tld/api.vendor.tld``) so
    ``canonical_credential_scope`` behaves normally.
    """
    integration_context.config.vendors.entries["testdev"] = VendorAuthConfig(
        vendor="testdev.example/api.testdev.example",
        display_name="Test Device Vendor",
        flows=[
            VendorDeviceAuthorizationFlowConfig(
                client_id="testdev-public-client",
                authorization_endpoint="https://idp.example.com/device/code",
                token_endpoint="https://idp.example.com/token",
            )
        ],
        scopes=[
            VendorScopeConfig(name="repo", classification="write", default=False),
            VendorScopeConfig(name="read:user", classification="read", default=True),
        ],
        identity_probe=VendorIdentityProbeConfig(
            endpoint="https://api.example.com/user",
            identity_field="login",
            display_template="{login}",
        ),
    )
    integration_context.config.vendors.entries["testauth"] = VendorAuthConfig(
        vendor="testauth.example/api.testauth.example",
        display_name="Test Auth Vendor",
        flows=[
            VendorAuthorizationCodeFlowConfig(
                client_id="testauth-confidential-client",
                client_secret=SecretStr("s3cret"),  # pragma: allowlist secret
                authorize_url="https://idp.example.com/authorize",
                token_url="https://idp.example.com/token",
            )
        ],
        scopes=[
            VendorScopeConfig(name="scope-a", classification="read", default=True),
        ],
        identity_probe=VendorIdentityProbeConfig(
            endpoint="https://api.example.com/me",
            identity_field="username",
            display_template="{username}",
        ),
    )
    # Auth-code flow shares the DirectOAuth2Provider redirect_uri — the
    # handler asserts it's set. Seed it if a prior test left it unset.
    integration_context.config.credentials.providers.setdefault(
        "direct_oauth2",
        DirectOAuth2ProviderConfig(
            redirect_uri="https://app.example.com/credentials/oauth/callback",
        ),
    )


# ---------------------------------------------------------------------------
# create_session
# ---------------------------------------------------------------------------


async def test_create_session_device_authorization_seeds_credential_and_aux_row(
    integration_context: Context,
    seed_test_vendors: None,
    clean_session_tables: None,
    seed_agent: None,
) -> None:
    # After create, the DB is in the exact shape the scanner + confirm
    # step both rely on: credential in ``pending``, session in
    # ``created``, device_authorization_credentials aux row present but with no
    # transient state (that lands at confirm time).
    ctx = integration_context
    svc = ConnectSessionService(ctx)

    created = await svc.create_session(
        vendor_key="testdev",
        agent_id=_AGENT_ID,
        identity=_USER_IDENTITY,
        requested_scopes=["repo"],
    )

    assert created.resolved_flow == "device_authorization"
    assert created.session_id
    assert created.poll_token
    # Approval URL points at the SPA's Agents page (where the credential
    # inventory lives) with only the session id: the owner / org:admin acts
    # without the poll token, so the token never rides in a browser URL.
    # Absolute even with no public URL configured: it is relayed out-of-band.
    approval = urlsplit(created.approval_url)
    assert approval.scheme in {"http", "https"}
    assert approval.path == "/app/agents"
    assert approval.query == f"approve={created.session_id}"
    assert "poll_token" not in created.approval_url
    assert created.poll_token not in created.approval_url

    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, created.session_id)
    assert row is not None
    assert row.state == "created"
    assert row.vendor == "testdev"
    assert row.agent_id == _AGENT_ID
    assert row.initiator_actor_id == _USER_ID
    assert row.requested_scopes == ["repo"]
    # Default when caller doesn't pass rules — the round-trip test below
    # pins the non-empty case.
    assert row.requested_permission_rules == []
    # Only the digest of the poll token is persisted; the plaintext is
    # returned once from create and never written to the row.
    assert row.poll_token_hash == hash_secret(created.poll_token)
    assert row.poll_token_hash != created.poll_token


async def test_create_session_persists_requested_permission_rules(
    integration_context: Context,
    seed_test_vendors: None,
    clean_session_tables: None,
    seed_agent: None,
) -> None:
    # Rules the initiator (typically an agent) asks the human owner to
    # approve on the review page: captured verbatim on the session row
    # at ``:connect`` time and surfaced back through ``get_review_data``.
    # NOT written to ``agent_permission_rules`` until ``:confirm``.
    ctx = integration_context
    svc = ConnectSessionService(ctx)

    requested: list[dict[str, object]] = [
        {"effect": "allow", "methods": ["GET"], "path": "/repos", "match_mode": "prefix"},
        {"effect": "deny", "methods": ["DELETE"], "path": "/", "match_mode": "prefix"},
    ]

    created = await svc.create_session(
        vendor_key="testdev",
        agent_id=_AGENT_ID,
        identity=_USER_IDENTITY,
        requested_scopes=["repo"],
        requested_permission_rules=requested,
    )

    # Round-trip on the row itself.
    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, created.session_id)
    assert row is not None
    assert row.requested_permission_rules == requested

    # Round-trip via the review-data path (what the approve page reads).
    review = await svc.get_review_data(
        created.session_id, poll_token=created.poll_token, identity=_USER_IDENTITY
    )
    assert review.requested_permission_rules == requested

    async with ctx.control_db.session() as session:
        credential = await CredentialRepository.get_by_id(session, row.credential_id)
    assert credential is not None
    # The credential shares the platform's ``pending`` bootstrap state
    # with any other in-flight OAuth credential — the scanner + broker
    # both key off this to gate execution.
    assert credential.state == "pending"
    assert credential.catalog_api_id == "testdev.example/api.testdev.example"


async def test_create_session_writes_revision_one_as_the_current_revision(
    integration_context: Context,
    seed_test_vendors: None,
    clean_session_tables: None,
    seed_agent: None,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    requested: list[dict[str, object]] = [
        {"effect": "allow", "methods": ["GET"], "path": "/repos", "match_mode": "prefix"},
    ]

    created = await svc.create_session(
        vendor_key="testdev",
        agent_id=_AGENT_ID,
        identity=_USER_IDENTITY,
        requested_scopes=["repo", "read:user"],
        requested_permission_rules=requested,
        reason="Needs to read repos",
    )

    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, created.session_id)
        revisions = await ConnectSessionRevisionRepository.list_for_session(
            session, created.session_id
        )
    assert row is not None
    assert row.intent == "create"
    assert row.baseline is None
    assert [r.number for r in revisions] == [1]
    first = revisions[0]
    assert row.current_revision_id == first.id
    assert first.id.startswith("csr_")
    assert first.created_by == _USER_ID
    assert first.proposal == {
        "permission_rules": requested,
        "scopes": ["repo", "read:user"],
        "reason": "Needs to read repos",
    }
    assert first.result == {
        "rules": [{**rule, "added_by": _USER_ID} for rule in requested],
        "scopes": ["read:user", "repo"],
    }
    assert first.digest == revision_digest(
        baseline=None, result=first.result, reason="Needs to read repos"
    )


# ---------------------------------------------------------------------------
# create_session — the credential takes the imported API's identity
# ---------------------------------------------------------------------------

_TESTDEV_CATALOG_ID = "testdev.example/api.testdev.example"

_TESTDEV_OPENAPI = json.dumps(
    {
        "openapi": "3.1.0",
        "info": {"title": "Test Device API", "version": "1.0.0"},
        "servers": [{"url": "https://api.testdev.example"}],
        "paths": {
            "/items": {
                "get": {
                    "operationId": "listItems",
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    }
)


@pytest.fixture()
async def clean_registry_and_bindings(
    registry_db: DatabaseSession, admin_db: DatabaseSession
) -> AsyncGenerator[None, None]:
    """Reset the registry tables a catalog import writes and the agent bindings."""

    async def _truncate() -> None:
        async with admin_db.session() as session:
            await session.execute(delete(AgentCredentialBinding))
            await session.commit()
        async with registry_db.session() as session:
            for table in (
                OperationURLIndex,
                SecuritySchemeFlow,
                SecurityScheme,
                ServerVariable,
                Server,
                Operation,
                SpecFile,
            ):
                await session.execute(delete(table))
            await session.execute(update(Api).values(current_revision_id=None))
            await session.execute(delete(ApiRevision))
            await session.execute(delete(Api))
            await session.commit()

    await _truncate()
    yield
    await _truncate()


def _spec_client() -> AsyncClient:
    """An httpx.AsyncClient double serving the test spec for any GET."""
    return spec_client(_TESTDEV_OPENAPI)


async def _import_testdev_from_catalog(ctx: Context, *, name: str | None = None) -> Api:
    """Run the real catalog import of the testdev entry; return the registered Api.

    ``name`` overrides the derived api_name, standing in for a clashing
    manifest entry or an API imported before the sub-segment naming.
    """
    entry = CatalogEntryView(
        api_id=_TESTDEV_CATALOG_ID,
        vendor="testdev.example",
        path=None,
        spec_url="https://catalog.example.com/testdev/openapi.json",
        github_url=None,
        registered=False,
    )
    source = CatalogService(ctx)._to_import_source(
        entry, Identity(sub=_USER_ID, permissions=["org:admin"]), name=name
    )
    with patch("jentic_one.registry.ingest.fetch.httpx.AsyncClient", return_value=_spec_client()):
        await ImportHandler(ctx).execute(
            job_id=str(uuid.uuid4()),
            db=None,
            payload={"sources": [source]},
            created_by=_USER_ID,
        )
    async with ctx.registry_db.session() as session:
        [api] = (
            (await session.execute(select(Api).where(Api.catalog_api_id == _TESTDEV_CATALOG_ID)))
            .scalars()
            .all()
        )
    return api


async def _connect_and_bind(ctx: Context) -> Credential:
    """Vendor-connect ``testdev`` for the agent, finish it, and bind the agent.

    The flow's token exchange is out of scope here: the credential is flipped
    to ``connected`` and bound directly, the shape ``:confirm`` + the poll
    scanner leave behind.
    """
    created = await ConnectSessionService(
        ctx, catalog_auto_importer=InProcessCatalogAutoImporter(ctx)
    ).create_session(vendor_key="testdev", agent_id=_AGENT_ID, identity=_USER_IDENTITY)
    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, created.session_id)
        assert row is not None
        await session.execute(
            update(Credential).where(Credential.id == row.credential_id).values(state="connected")
        )
        await session.commit()
        credential = await CredentialRepository.get_by_id(session, row.credential_id)
    assert credential is not None
    async with ctx.admin_db.session() as session:
        session.add(
            AgentCredentialBinding(
                id=generate_ksuid("acb"), agent_id=_AGENT_ID, credential_id=credential.id
            )
        )
        await session.commit()
    return credential


async def _assert_binding_resolves(ctx: Context, api: Api, credential: Credential) -> None:
    derivation = await CredentialBindingResolver(ctx.admin_db, ctx.control_db).derive_credentials(
        agent_id=_AGENT_ID, vendor=api.vendor, name=api.name, version=api.version
    )
    assert [c.credential_id for c in derivation.credentials] == [credential.id]
    assert derivation.identity_mismatch is None


async def test_vendor_connect_after_catalog_import_resolves_for_the_imported_api(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    # A catalog import names ``testdev.example/api.testdev.example`` by its
    # sub segment; the vendor connect stamps that identity, so the broker
    # resolves the agent's binding for the imported API.
    ctx = integration_context
    api = await _import_testdev_from_catalog(ctx)
    assert (api.vendor, api.name) == ("testdev-example", "api-testdev-example")

    credential = await _connect_and_bind(ctx)

    assert (credential.api_vendor, credential.api_name) == (api.vendor, api.name)
    await _assert_binding_resolves(ctx, api, credential)


async def test_vendor_connect_before_catalog_import_resolves_once_imported(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    # The agent-driven order: the connect mints the credential before the
    # post-connect auto-import lands the API, so the credential carries the
    # identity a first catalog import seeds.
    ctx = integration_context
    credential = await _connect_and_bind(ctx)
    api = await _import_testdev_from_catalog(ctx)

    assert (credential.api_vendor, credential.api_name) == (api.vendor, api.name)
    await _assert_binding_resolves(ctx, api, credential)


async def test_vendor_connect_follows_an_already_imported_apis_registered_name(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    # An API registered under the whole catalog id (a clashing manifest entry,
    # or imported before the sub-segment naming) keeps that name; the connect
    # follows the registered identity rather than the derivation.
    ctx = integration_context
    api = await _import_testdev_from_catalog(ctx, name=_TESTDEV_CATALOG_ID)
    assert api.name == "testdev-example-api-testdev-example"

    credential = await _connect_and_bind(ctx)

    assert (credential.api_vendor, credential.api_name) == (api.vendor, api.name)
    await _assert_binding_resolves(ctx, api, credential)


async def _suspend_binding(ctx: Context, credential_id: str) -> None:
    async with ctx.admin_db.session() as session:
        await session.execute(
            update(AgentCredentialBinding)
            .where(
                AgentCredentialBinding.agent_id == _AGENT_ID,
                AgentCredentialBinding.credential_id == credential_id,
            )
            .values(suspended=True)
        )
        await session.commit()


async def test_vendor_connect_is_refused_while_the_agents_binding_is_suspended(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    ctx = integration_context
    credential = await _connect_and_bind(ctx)
    await _suspend_binding(ctx, credential.id)
    svc = ConnectSessionService(ctx, catalog_auto_importer=InProcessCatalogAutoImporter(ctx))

    with pytest.raises(BindingSuspendedError):
        await svc.create_session(vendor_key="testdev", agent_id=_AGENT_ID, identity=_USER_IDENTITY)
    with pytest.raises(BindingSuspendedError):
        await svc.create_session(vendor_key="testdev", agent_id=_AGENT_ID, identity=_AGENT_IDENTITY)
    # Naming no agent, the owner may still connect the vendor.
    created = await svc.create_session(vendor_key="testdev", agent_id=None, identity=_USER_IDENTITY)
    assert created.session_id


async def test_vendor_connect_with_an_active_binding_is_not_refused(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    ctx = integration_context
    await _connect_and_bind(ctx)
    svc = ConnectSessionService(ctx, catalog_auto_importer=InProcessCatalogAutoImporter(ctx))

    created = await svc.create_session(
        vendor_key="testdev", agent_id=_AGENT_ID, identity=_USER_IDENTITY
    )
    assert created.session_id


async def test_late_bound_vendor_confirm_is_refused_while_the_binding_is_suspended(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    ctx = integration_context
    credential = await _connect_and_bind(ctx)
    await _suspend_binding(ctx, credential.id)
    svc = ConnectSessionService(ctx, catalog_auto_importer=InProcessCatalogAutoImporter(ctx))
    created = await svc.create_session(vendor_key="testdev", agent_id=None, identity=_USER_IDENTITY)

    with pytest.raises(BindingSuspendedError):
        await svc.confirm(
            created.session_id,
            poll_token=created.poll_token,
            confirmed_scopes=[],
            permission_rules=[],
            agent_id=_AGENT_ID,
            identity=_USER_IDENTITY,
            revision_id=created.revision_id,
        )

    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, created.session_id)
    assert row is not None and row.state == "created" and row.agent_id is None


# ---------------------------------------------------------------------------
# confirm — device flow + auth code + self-confirm guard
# ---------------------------------------------------------------------------


async def test_confirm_device_authorization_transitions_to_polling_and_seeds_aux(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testdev",
        agent_id=_AGENT_ID,
        identity=_USER_IDENTITY,
        requested_scopes=["repo"],
    )

    # Vendor's device_authorization endpoint response is faked at the
    # HTTP seam so this test doesn't need network access.
    begin_result = df.BeginResult(
        device_code="dev-code-xyz",
        user_code="ABCD-1234",
        verification_uri="https://idp.example.com/device",
        verification_uri_complete=None,
        expires_in=900,
        interval=5,
    )
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=begin_result)):
        result = await svc.confirm(
            created.session_id,
            revision_id=await _revision(ctx, created.session_id),
            poll_token=created.poll_token,
            confirmed_scopes=["repo"],
            # Canonical ``AgentPermissionRule`` dict shape — the router
            # validates ``PermissionRuleSchema`` upstream, and the
            # service passes the dicts straight through to
            # ``replace_user_rules``. No glob translation here.
            permission_rules=[
                {"effect": "allow", "methods": ["GET"], "path": None, "match_mode": "regex"}
            ],
            identity=_USER_IDENTITY,
            browser_binding=_BINDING.claim,
        )

    assert isinstance(result, DeviceAuthorizationConfirmResult)
    assert result.user_code == "ABCD-1234"
    assert result.poll_interval_seconds == 5

    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, created.session_id)
    assert row is not None
    # After confirm, the session is ``polling`` — the ConnectPollScanner
    # needs this exact state string to advance the flow. Any other value
    # here means the scanner would skip us and the user never sees the
    # code they just entered succeed.
    assert row.state == "polling"


async def test_confirm_auth_code_returns_authorize_url(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testauth",
        agent_id=_AGENT_ID,
        identity=_USER_IDENTITY,
        requested_scopes=["scope-a"],
    )

    result = await svc.confirm(
        created.session_id,
        revision_id=await _revision(ctx, created.session_id),
        poll_token=created.poll_token,
        confirmed_scopes=["scope-a"],
        permission_rules=[],
        identity=_USER_IDENTITY,
        browser_binding=_BINDING.claim,
    )

    assert isinstance(result, AuthCodeConfirmResult)
    assert result.authorize_url.startswith("https://idp.example.com/authorize?")
    # scope+state MUST make it into the redirect URL — they're the two
    # inputs the callback route uses to route back to this session.
    assert "state=" in result.authorize_url
    assert "scope=scope-a" in result.authorize_url


async def test_confirm_rejects_self_confirm_by_initiating_agent(
    integration_context: Context,
    seed_test_vendors: None,
    clean_session_tables: None,
) -> None:
    # Agent-initiated sessions MUST be confirmed by a human — the whole
    # point of the flow is human-in-the-loop scope approval. An agent
    # confirming its own session would bypass the review page.
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testdev",
        agent_id=_AGENT_ID,
        identity=_AGENT_IDENTITY,  # agent initiated
    )
    with pytest.raises(ConfirmationForbiddenError):
        await svc.confirm(
            created.session_id,
            revision_id=await _revision(ctx, created.session_id),
            poll_token=created.poll_token,
            confirmed_scopes=[],
            permission_rules=[],
            identity=_AGENT_IDENTITY,
            browser_binding=_BINDING.claim,
        )


# ---------------------------------------------------------------------------
# get_status
# ---------------------------------------------------------------------------


async def test_get_status_returns_pending_before_confirm(
    integration_context: Context,
    seed_test_vendors: None,
    clean_session_tables: None,
    seed_agent: None,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testdev", agent_id=_AGENT_ID, identity=_USER_IDENTITY
    )
    status = await svc.get_status(
        created.session_id, poll_token=created.poll_token, identity=_USER_IDENTITY
    )
    assert status.status == "pending"


async def test_get_status_rejects_wrong_poll_token(
    integration_context: Context,
    seed_test_vendors: None,
    clean_session_tables: None,
    seed_agent: None,
) -> None:
    # The poll token is the only gate on GET status — it's how the human
    # owner is authenticated on the poller endpoint (no cookie / bearer
    # once the SPA passes them the URL). A weak / missing check here
    # would let anyone with a session_id watch progress.
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testdev", agent_id=_AGENT_ID, identity=_USER_IDENTITY
    )
    with pytest.raises(InvalidPollTokenError):
        await svc.get_status(
            created.session_id, poll_token="not-the-token", identity=_OTHER_USER_IDENTITY
        )


# ---------------------------------------------------------------------------
# mark_terminal_from_callback
# ---------------------------------------------------------------------------


async def test_mark_terminal_from_callback_deletes_credential_and_cascades_session(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    # Callback landings that carry no code (vendor returned ``error=…``,
    # or the user hit Cancel at the IdP) MUST clean up: the ``pending``
    # credential is unusable, and leaving a ``failed`` row behind means
    # the human then has to hand-delete it out of the credentials list.
    # Deleting the credential cascades the ``connect_sessions`` row and
    # every flow-specific aux row (device_authorization_credentials,
    # oauth_client_credentials, oauth_tokens) via SQLAlchemy
    # ``all, delete-orphan`` — one write, everything gone.
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testauth", agent_id=_AGENT_ID, identity=_USER_IDENTITY
    )
    confirmed = await svc.confirm(
        created.session_id,
        revision_id=await _revision(ctx, created.session_id),
        poll_token=created.poll_token,
        confirmed_scopes=["scope-a"],
        permission_rules=[],
        identity=_USER_IDENTITY,
        browser_binding=_BINDING.claim,
    )
    # The error branch consumes the signed state one-shot, exactly like
    # the success branch — so the test drives it with the real state JWT
    # off the authorize URL, not a bare session id.
    assert isinstance(confirmed, AuthCodeConfirmResult)
    raw_state = _state_from_authorize_url(confirmed.authorize_url)
    # Capture the credential id BEFORE the terminal call — the session
    # is about to vanish with the credential.
    async with ctx.control_db.session() as session:
        pre = await ConnectSessionRepository.get_by_id(session, created.session_id)
    assert pre is not None
    credential_id = pre.credential_id

    await svc.mark_terminal_from_callback(
        raw_state=raw_state,
        error="access_denied",
        browser_binding=_BINDING.value,
    )

    async with ctx.control_db.session() as session:
        # Session gone (FK ``ondelete=CASCADE`` from credentials.id).
        assert await ConnectSessionRepository.get_by_id(session, created.session_id) is None
        # Credential gone. The SPA polling ``/status`` will 404 on the
        # next tick and transition to terminal-failed.
        assert await CredentialRepository.get_by_id(session, credential_id) is None
        # The outcome outlives the session row.
        outcome = await ConnectSessionOutcomeRepository.get_by_session_id(
            session, created.session_id
        )
    assert outcome is not None
    assert (outcome.outcome, outcome.error_code) == ("failed", "callback_error")
    assert outcome.poll_token_hash == hash_secret(created.poll_token)


# ---------------------------------------------------------------------------
# advance_polling_target — session vs credential-mode dispatch
# ---------------------------------------------------------------------------


async def test_advance_polling_target_dispatches_to_session_when_live_session_exists(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    # When a live (non-terminal) ConnectSession wraps the credential,
    # the scanner MUST route through advance_polling_session so the
    # session state machine advances (state=polling → connected /
    # failed). Bypassing it would flip credentials.state directly and
    # strand the session in polling forever.
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testdev", agent_id=_AGENT_ID, identity=_USER_IDENTITY
    )
    begin_result = df.BeginResult(
        device_code="dev-code-xyz",
        user_code="ABCD-1234",
        verification_uri="https://idp.example.com/device",
        verification_uri_complete=None,
        expires_in=900,
        interval=5,
    )
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=begin_result)):
        await svc.confirm(
            created.session_id,
            revision_id=await _revision(ctx, created.session_id),
            poll_token=created.poll_token,
            confirmed_scopes=["read:user"],
            permission_rules=[],
            identity=_USER_IDENTITY,
            browser_binding=_BINDING.claim,
        )

    with (
        patch.object(
            ConnectSessionService, "advance_polling_session", new=AsyncMock()
        ) as sess_mock,
        patch.object(
            ConnectSessionService, "advance_polling_credential", new=AsyncMock()
        ) as cred_mock,
    ):
        async with ctx.control_db.session() as session:
            row = await ConnectSessionRepository.get_by_id(session, created.session_id)
            assert row is not None
            credential_id = row.credential_id
        await svc.advance_polling_target(credential_id)

    sess_mock.assert_awaited_once_with(created.session_id)
    cred_mock.assert_not_awaited()


async def test_advance_polling_target_dispatches_to_credential_when_no_live_session(
    integration_context: Context,
    clean_session_tables: None,
) -> None:
    # Raw-credential connect flow (user clicks Connect on a manually
    # created device-flow credential) has no wrapping session — the
    # scanner MUST route to credential-mode instead.
    ctx = integration_context
    svc = ConnectSessionService(ctx)

    async with ctx.control_db.transaction() as session:
        credential = await CredentialRepository.create(
            session,
            type="oauth2",
            name="manual device-flow cred",
            api_vendor="foo",
            api_name="bar",
            api_version="v1",
            provider="device_authorization",
            created_by=_USER_ID,
            state="pending",
        )
    with (
        patch.object(
            ConnectSessionService, "advance_polling_session", new=AsyncMock()
        ) as sess_mock,
        patch.object(
            ConnectSessionService, "advance_polling_credential", new=AsyncMock()
        ) as cred_mock,
    ):
        await svc.advance_polling_target(credential.id)

    cred_mock.assert_awaited_once_with(credential.id)
    sess_mock.assert_not_awaited()


async def test_advance_polling_credential_advances_a_re_connect_of_a_connected_credential(
    integration_context: Context,
    clean_session_tables: None,
) -> None:
    # A user clicking Connect on an already-``connected`` credential
    # starts a fresh device-flow round while the credential row keeps
    # its ``state="connected"``. The scanner MUST NOT gate on that
    # state (it used to — a stale ``state != "pending"`` early-return
    # left the aux row's ``encrypted_device_code`` sitting there until
    # TTL, so the SPA's ``runConnectFlow`` poll loop never observed a
    # transition). The aux row's ``encrypted_device_code`` is the sole
    # "in flight" signal; the scanner query has already filtered by
    # it, so ``advance_polling_credential`` should hand off to
    # ``DeviceAuthorizationHandler.advance`` regardless of the
    # credential's state.
    ctx = integration_context
    svc = ConnectSessionService(ctx)

    async with ctx.control_db.transaction() as session:
        credential = await CredentialRepository.create(
            session,
            type="oauth2",
            name="already-connected device-flow cred",
            api_vendor="foo",
            api_name="bar",
            api_version="v1",
            provider="device_authorization",
            created_by=_USER_ID,
            state="connected",  # ← the re-connect scenario
        )

    with patch.object(
        DeviceAuthorizationHandler,
        "advance",
        new=AsyncMock(return_value=StatusReport(kind="pending")),
    ) as advance_mock:
        await svc.advance_polling_credential(credential.id)

    # The load-bearing assertion: we ACTUALLY called
    # ``DeviceAuthorizationHandler.advance`` — the previous
    # ``state != "pending"`` gate would have returned before this.
    advance_mock.assert_awaited_once_with(credential.id, before_poll=ANY)


async def test_standalone_device_finalise_uses_the_polled_generation(
    integration_context: Context,
    clean_session_tables: None,
) -> None:
    """A reconnect cannot consume the grant or completion of an older poll."""
    ctx = integration_context
    async with ctx.control_db.transaction() as session:
        credential = await CredentialRepository.create(
            session,
            type=CredentialType.OAUTH2,
            name="standalone device credential",
            api_vendor="foo",
            api_name="bar",
            api_version="v1",
            provider="device_authorization",
            created_by=_USER_ID,
            state="pending",
            catalog_api_id="example.com/catalog-api",
        )
        await DeviceAuthorizationCredentialRepository.create(
            session,
            credential_id=credential.id,
            client_id="public-client",
            token_url="https://idp.example.com/token",
            authorization_endpoint="https://idp.example.com/device/code",
            requested_scopes=["read"],
            created_by=_USER_ID,
        )

    connect = ConnectService(ctx)
    catalog_importer = AsyncMock()
    scanner = ConnectSessionService(ctx, catalog_auto_importer=catalog_importer)
    first_begin = df.BeginResult(
        device_code="device-code-a",
        user_code="CODE-A",
        verification_uri="https://idp.example.com/device",
        verification_uri_complete=None,
        expires_in=900,
        interval=1,
    )
    second_begin = df.BeginResult(
        device_code="device-code-b",
        user_code="CODE-B",
        verification_uri="https://idp.example.com/device",
        verification_uri_complete=None,
        expires_in=900,
        interval=1,
    )
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=first_begin)):
        first = await connect.begin(
            credential.id, ConnectRequest(scopes=["read"]), identity=_USER_IDENTITY
        )
    assert isinstance(first, DeviceAuthorizationChallenge)
    assert (
        await connect.get_flow_status(credential.id, first.flow_id, identity=_USER_IDENTITY)
        == "pending"
    )

    second: DeviceAuthorizationChallenge | None = None

    async def replace_flow_during_poll(**_: object) -> df.PollResult:
        nonlocal second
        replacement = await connect.begin(
            credential.id, ConnectRequest(scopes=["read"]), identity=_USER_IDENTITY
        )
        assert isinstance(replacement, DeviceAuthorizationChallenge)
        second = replacement
        return df.PollResult(status="success", access_token="grant-a", expires_in=3600)

    with (
        patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=second_begin)),
        patch.object(df, "poll_device_authorization", new=replace_flow_during_poll),
        patch.object(connect_session_service._logger, "info") as log_info,
    ):
        await scanner.advance_polling_credential(credential.id)

    catalog_importer.ensure_imported.assert_not_awaited()
    assert all(
        call.args[0] != "credential.device_authorization.connected"
        for call in log_info.call_args_list
    )
    assert second is not None
    async with ctx.control_db.session() as session:
        assert await OAuthTokenRepository.get_by_credential(session, credential.id) is None
        current = await DeviceAuthorizationCredentialRepository.get_by_credential(
            session, credential.id
        )
        assert current is not None
        assert current.flow_nonce == second.flow_id
        assert current.encrypted_device_code is not None
    assert (
        await connect.get_flow_status(credential.id, first.flow_id, identity=_USER_IDENTITY)
        == "pending"
    )
    assert (
        await connect.get_flow_status(credential.id, second.flow_id, identity=_USER_IDENTITY)
        == "pending"
    )

    with patch.object(
        df,
        "poll_device_authorization",
        new=AsyncMock(
            return_value=df.PollResult(status="success", access_token="grant-b", expires_in=3600)
        ),
    ):
        await scanner.advance_polling_credential(credential.id)

    catalog_importer.ensure_imported.assert_awaited_once_with(
        api_id="example.com/catalog-api", initiator_actor_id=_USER_ID
    )
    assert (
        await connect.get_flow_status(credential.id, first.flow_id, identity=_USER_IDENTITY)
        == "pending"
    )
    assert (
        await connect.get_flow_status(credential.id, second.flow_id, identity=_USER_IDENTITY)
        == "connected"
    )
    async with ctx.control_db.session() as session:
        assert await OAuthTokenRepository.get_by_credential(session, credential.id) is not None
        nonces = (
            (
                await session.execute(
                    select(ConnectNonce).where(ConnectNonce.credential_id == credential.id)
                )
            )
            .scalars()
            .all()
        )
        by_nonce = {row.nonce: row for row in nonces}
        assert by_nonce[first.flow_id].completed_at is None
        assert by_nonce[second.flow_id].completed_at is not None
        current = await DeviceAuthorizationCredentialRepository.get_by_credential(
            session, credential.id
        )
        assert current is not None
        assert current.encrypted_device_code is None


async def test_standalone_device_terminal_uses_the_polled_generation(
    integration_context: Context,
    clean_session_tables: None,
) -> None:
    """A superseded poll cannot fail or clear the replacement device flow."""
    ctx = integration_context
    async with ctx.control_db.transaction() as session:
        credential = await CredentialRepository.create(
            session,
            type=CredentialType.OAUTH2,
            name="standalone terminal race credential",
            api_vendor="foo",
            api_name="bar",
            api_version="v1",
            provider="device_authorization",
            created_by=_USER_ID,
            state="pending",
        )
        await DeviceAuthorizationCredentialRepository.create(
            session,
            credential_id=credential.id,
            client_id="public-client",
            token_url="https://idp.example.com/token",
            authorization_endpoint="https://idp.example.com/device/code",
            requested_scopes=["read"],
            created_by=_USER_ID,
        )

    connect = ConnectService(ctx)
    scanner = ConnectSessionService(ctx)
    begins = [
        df.BeginResult(
            device_code=f"device-code-{generation}",
            user_code=f"CODE-{generation.upper()}",
            verification_uri="https://idp.example.com/device",
            verification_uri_complete=None,
            expires_in=900,
            interval=1,
        )
        for generation in ("a", "b")
    ]
    second: DeviceAuthorizationChallenge | None = None

    async def deny_after_replacement(**_: object) -> df.PollResult:
        nonlocal second
        replacement = await connect.begin(
            credential.id, ConnectRequest(scopes=["read"]), identity=_USER_IDENTITY
        )
        assert isinstance(replacement, DeviceAuthorizationChallenge)
        second = replacement
        return df.PollResult(status="denied")

    with (
        patch.object(df, "begin_device_authorization", new=AsyncMock(side_effect=begins)),
        patch.object(df, "poll_device_authorization", new=deny_after_replacement),
    ):
        first = await connect.begin(
            credential.id, ConnectRequest(scopes=["read"]), identity=_USER_IDENTITY
        )
        assert isinstance(first, DeviceAuthorizationChallenge)
        await scanner.advance_polling_credential(credential.id)

    assert second is not None
    async with ctx.control_db.session() as session:
        current_credential = await CredentialRepository.get_by_id(session, credential.id)
        assert current_credential is not None
        assert current_credential.state == "pending"
        current = await DeviceAuthorizationCredentialRepository.get_by_credential(
            session, credential.id
        )
        assert current is not None
        assert current.flow_nonce == second.flow_id
        assert current.encrypted_device_code is not None
    for flow_id in (first.flow_id, second.flow_id):
        assert (
            await connect.get_flow_status(credential.id, flow_id, identity=_USER_IDENTITY)
            == "pending"
        )


# ---------------------------------------------------------------------------
# complete_from_callback (auth-code) — end-to-end vault + finalise
# ---------------------------------------------------------------------------


def _state_from_authorize_url(authorize_url: str) -> str:
    """Extract the signed ``state`` query param from an authorize URL.

    Auth-code confirm returns the same URL the SPA would push into
    ``window.location`` — the state JWT that the vendor will echo back
    to ``/credentials/oauth/callback`` is a query param on it. Tests
    that need to drive ``complete_from_callback`` post-confirm read the
    real signed state from here rather than manufacturing a JWT.
    """
    parts = urlsplit(authorize_url)
    q = parse_qs(parts.query)
    return q["state"][0]


async def test_complete_from_callback_vaults_token_and_marks_connected(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    # End-to-end auth-code callback: after the callback route hands us
    # the code, we must (a) exchange it at the token endpoint, (b) vault
    # the token, (c) mark the session ``connected`` with the echoed
    # identity, (d) mark the credential ``active``. All four in one
    # transition — any of them missing leaves the flow half-done.
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testauth", agent_id=_AGENT_ID, identity=_USER_IDENTITY
    )
    confirmed = await svc.confirm(
        created.session_id,
        revision_id=await _revision(ctx, created.session_id),
        poll_token=created.poll_token,
        confirmed_scopes=["scope-a"],
        permission_rules=[],
        identity=_USER_IDENTITY,
        browser_binding=_BINDING.claim,
    )
    # auth-code confirm returns an ``authorize_url`` carrying the
    # signed state the vendor will echo back on the callback.
    assert isinstance(confirmed, AuthCodeConfirmResult)
    raw_state = _state_from_authorize_url(confirmed.authorize_url)

    token_response = httpx.Response(
        200,
        json={
            "access_token": "at_ok",
            "refresh_token": "rt_ok",
            "expires_in": 3600,
            "scope": "scope-a",
        },
    )

    def _vendor(request: httpx.Request) -> httpx.Response:
        return token_response

    identity = identity_echo.IdentityEchoResult(display="alice", raw={"username": "alice"})
    with (
        patch(
            "jentic_one.shared.http.idp_client.build_always_pinned_transport",
            return_value=httpx.MockTransport(_vendor),
        ),
        patch.object(identity_echo, "echo_identity", new=AsyncMock(return_value=identity)),
    ):
        result = await svc.complete_from_callback(
            raw_state=raw_state,
            code="the-code",
            browser_binding=_BINDING.value,
        )

    assert result.status == "connected"
    assert result.connected_as == "alice"

    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, created.session_id)
        assert row is not None
        assert row.state == "connected"
        assert row.connected_as == "alice"
        credential = await CredentialRepository.get_by_id(session, row.credential_id)
        assert credential is not None
        # Credential flips out of ``pending`` on connect so the broker
        # will actually inject tokens for it. Missing this = silently
        # broken execution.
        assert credential.state == "connected"
        outcome = await ConnectSessionOutcomeRepository.get_by_session_id(
            session, created.session_id
        )
    assert outcome is not None
    assert (outcome.outcome, outcome.error_code) == ("connected", None)
    assert (outcome.agent_id, outcome.target_kind, outcome.vendor) == (
        _AGENT_ID,
        "vendor",
        "testauth",
    )


async def test_complete_from_callback_refuses_state_replay(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    # A replayed callback URL (attacker captures + resubmits, or a
    # browser back-navigation lands ``?state=&code=`` twice) MUST NOT
    # double-fire the token exchange. The nonce is consumed
    # atomically in the shared ``consume_callback_state`` prologue;
    # the second call raises ``StateReplayedError`` before the vendor
    # HTTP is even opened. This test pins one-shot nonce semantics on
    # both session and standalone callback paths, with the vendor
    # exchange occurring only on the first callback.
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testauth", agent_id=_AGENT_ID, identity=_USER_IDENTITY
    )
    confirmed = await svc.confirm(
        created.session_id,
        revision_id=await _revision(ctx, created.session_id),
        poll_token=created.poll_token,
        confirmed_scopes=["scope-a"],
        permission_rules=[],
        identity=_USER_IDENTITY,
        browser_binding=_BINDING.claim,
    )
    assert isinstance(confirmed, AuthCodeConfirmResult)
    raw_state = _state_from_authorize_url(confirmed.authorize_url)

    # Count vendor token-endpoint hits — a replay that reaches
    # ``handler.complete_from_callback`` would bump this a second time.
    post_calls = 0

    def _vendor(request: httpx.Request) -> httpx.Response:
        nonlocal post_calls
        post_calls += 1
        return httpx.Response(
            200,
            json={
                "access_token": "at_ok",
                "refresh_token": "rt_ok",
                "expires_in": 3600,
                "scope": "scope-a",
            },
        )

    identity = identity_echo.IdentityEchoResult(display="alice", raw={"username": "alice"})
    with (
        patch(
            "jentic_one.shared.http.idp_client.build_always_pinned_transport",
            return_value=httpx.MockTransport(_vendor),
        ),
        patch.object(identity_echo, "echo_identity", new=AsyncMock(return_value=identity)),
    ):
        result = await svc.complete_from_callback(
            raw_state=raw_state,
            code="the-code",
            browser_binding=_BINDING.value,
        )
        assert result.status == "connected"
        with pytest.raises(StateReplayedError):
            await svc.complete_from_callback(
                raw_state=raw_state,
                code="the-code",
                browser_binding=_BINDING.value,
            )

    # Vendor token endpoint MUST have been hit exactly once — the
    # second attempt failed the nonce-consume gate before any HTTP.
    assert post_calls == 1


async def test_complete_from_callback_backend_outage_makes_no_vendor_call(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The token write is prepared before the code is exchanged. A backend
    # outage there surfaces as itself, the vendor is never called, and the
    # consumed nonce stays spent: a repeated callback is refused.
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testauth", agent_id=_AGENT_ID, identity=_USER_IDENTITY
    )
    confirmed = await svc.confirm(
        created.session_id,
        revision_id=await _revision(ctx, created.session_id),
        poll_token=created.poll_token,
        confirmed_scopes=["scope-a"],
        permission_rules=[],
        identity=_USER_IDENTITY,
        browser_binding=_BINDING.claim,
    )
    assert isinstance(confirmed, AuthCodeConfirmResult)
    raw_state = _state_from_authorize_url(confirmed.authorize_url)

    inner = ctx.encryption
    assert isinstance(inner, LocalEncryptionService)
    behaviour = FakeBackendBehaviour(
        fail_with=lambda: EncryptionUnavailableError("down", backend="test-fake")
    )
    monkeypatch.setattr(ctx, "_encryption", FakeEncryptionBackend(inner, behaviour))

    post_calls = 0

    def _vendor(request: httpx.Request) -> httpx.Response:
        nonlocal post_calls
        post_calls += 1
        return httpx.Response(200, json={"access_token": "at_ok", "scope": "scope-a"})

    with patch(
        "jentic_one.shared.http.idp_client.build_always_pinned_transport",
        return_value=httpx.MockTransport(_vendor),
    ):
        with pytest.raises(EncryptionUnavailableError):
            await svc.complete_from_callback(
                raw_state=raw_state, code="the-code", browser_binding=_BINDING.value
            )
        assert behaviour.calls == ["prepare_write"]
        behaviour.fail_with = None
        with pytest.raises(StateReplayedError):
            await svc.complete_from_callback(
                raw_state=raw_state, code="the-code", browser_binding=_BINDING.value
            )

    assert post_calls == 0
    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, created.session_id)
        assert row is None
        outcome = await ConnectSessionOutcomeRepository.get_by_session_id(
            session, created.session_id
        )
        assert outcome is not None
        assert outcome.error_code == "encryption_unavailable"


# ---------------------------------------------------------------------------
# not-found + poll-token errors
# ---------------------------------------------------------------------------


async def test_get_status_refuses_missing_session_as_403(
    integration_context: Context,
    clean_session_tables: None,
) -> None:
    # ``get_status`` must not distinguish "session doesn't exist" (404)
    # from "session exists but poll_token is wrong" (403): the split
    # would give an unauth'd caller a session-id enumeration oracle.
    # Both branches surface as ``InvalidPollTokenError`` → 403.
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    with pytest.raises(InvalidPollTokenError):
        await svc.get_status(
            "sess_does_not_exist", poll_token="whatever", identity=_OTHER_USER_IDENTITY
        )


# ---------------------------------------------------------------------------
# confirm — capability gate, agent validation, TOCTOU, vendor-failure revert
# ---------------------------------------------------------------------------


async def test_confirm_rejects_wrong_poll_token(
    integration_context: Context,
    seed_test_vendors: None,
    clean_session_tables: None,
) -> None:
    # ``:confirm`` is poll_token-gated like the review read — session ids
    # travel in approval URLs, so holding ``credentials:write`` alone must
    # not be enough to confirm someone else's session.
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testauth", agent_id=None, identity=_USER_IDENTITY
    )
    with pytest.raises(InvalidPollTokenError):
        await svc.confirm(
            created.session_id,
            revision_id=await _revision(ctx, created.session_id),
            poll_token="not-the-token",
            confirmed_scopes=["scope-a"],
            permission_rules=[],
            identity=_USER_IDENTITY,
            browser_binding=_BINDING.claim,
        )


async def test_confirm_rejects_unknown_agent(
    integration_context: Context,
    seed_test_vendors: None,
    clean_session_tables: None,
) -> None:
    # The late-bound ``agent_id`` was never validated — a typo'd or
    # fabricated id must not silently create rules/bindings for nothing.
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testauth", agent_id=None, identity=_USER_IDENTITY
    )
    with pytest.raises(AgentNotFoundError):
        await svc.confirm(
            created.session_id,
            revision_id=await _revision(ctx, created.session_id),
            poll_token=created.poll_token,
            confirmed_scopes=["scope-a"],
            permission_rules=[],
            agent_id="agnt_ghost",
            identity=_USER_IDENTITY,
            browser_binding=_BINDING.claim,
        )
    # Nothing moved: the session is still confirmable.
    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, created.session_id)
    assert row is not None
    assert row.state == "created"
    assert row.agent_id is None


async def test_confirm_rejects_agent_not_owned_by_caller(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    # Owner-or-admin: a caller with ``credentials:write`` must not bind a
    # credential to an agent someone else owns. The refusal is the same as
    # for an agent that does not exist.
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testauth", agent_id=None, identity=_OTHER_USER_IDENTITY
    )
    with pytest.raises(AgentNotFoundError):
        await svc.confirm(
            created.session_id,
            revision_id=await _revision(ctx, created.session_id),
            poll_token=created.poll_token,
            confirmed_scopes=["scope-a"],
            permission_rules=[],
            agent_id=_AGENT_ID,  # owned by usr_alice
            identity=_OTHER_USER_IDENTITY,
            browser_binding=_BINDING.claim,
        )


async def test_second_confirm_loses_the_cas_and_conflicts(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    # The ``created`` guard used to be a plain read (TOCTOU): two
    # concurrent confirms would both fire the vendor ``begin``. The CAS
    # makes the second one lose deterministically.
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testauth", agent_id=_AGENT_ID, identity=_USER_IDENTITY
    )
    first = await svc.confirm(
        created.session_id,
        revision_id=await _revision(ctx, created.session_id),
        poll_token=created.poll_token,
        confirmed_scopes=["scope-a"],
        permission_rules=[],
        identity=_USER_IDENTITY,
        browser_binding=_BINDING.claim,
    )
    assert isinstance(first, AuthCodeConfirmResult)
    with pytest.raises(InvalidStateTransitionError):
        await svc.confirm(
            created.session_id,
            revision_id=await _revision(ctx, created.session_id),
            poll_token=created.poll_token,
            confirmed_scopes=["scope-a"],
            permission_rules=[],
            identity=_USER_IDENTITY,
            browser_binding=_BINDING.claim,
        )


async def test_confirm_vendor_begin_failure_leaves_session_retryable(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    # A vendor-side ``begin`` failure (4xx/5xx at the device-authorization
    # endpoint) must roll the CAS back to ``created`` so the human can
    # retry — and the retry must actually work.
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testdev",
        agent_id=_AGENT_ID,
        identity=_USER_IDENTITY,
        requested_scopes=["repo"],
    )
    with (
        patch.object(
            df,
            "begin_device_authorization",
            new=AsyncMock(side_effect=df.DeviceAuthorizationUpstreamError(404)),
        ),
        pytest.raises(df.DeviceAuthorizationUpstreamError),
    ):
        await svc.confirm(
            created.session_id,
            revision_id=await _revision(ctx, created.session_id),
            poll_token=created.poll_token,
            confirmed_scopes=["repo"],
            permission_rules=[],
            identity=_USER_IDENTITY,
            browser_binding=_BINDING.claim,
        )

    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, created.session_id)
    assert row is not None
    assert row.state == "created"

    begin_result = df.BeginResult(
        device_code="dev-code-retry",
        user_code="WXYZ-5678",
        verification_uri="https://idp.example.com/device",
        verification_uri_complete=None,
        expires_in=900,
        interval=5,
    )
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=begin_result)):
        retry = await svc.confirm(
            created.session_id,
            revision_id=await _revision(ctx, created.session_id),
            poll_token=created.poll_token,
            confirmed_scopes=["repo"],
            permission_rules=[],
            identity=_USER_IDENTITY,
            browser_binding=_BINDING.claim,
        )
    assert isinstance(retry, DeviceAuthorizationConfirmResult)
    assert retry.user_code == "WXYZ-5678"


# ---------------------------------------------------------------------------
# terminal CAS — replay / race protection
# ---------------------------------------------------------------------------


async def test_error_callback_replay_after_connect_cannot_delete_live_credential(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    # The attack the CAS + nonce-consume close: connect succeeds, then the
    # captured callback URL is replayed with ``error=access_denied``. The
    # old error branch skipped the nonce and ``_mark_terminal`` never
    # re-checked state — deleting the live credential, its vaulted token,
    # and the binding. Now the replay dies at the nonce gate and, belt +
    # braces, the CAS refuses the terminal transition anyway.
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testauth", agent_id=_AGENT_ID, identity=_USER_IDENTITY
    )
    confirmed = await svc.confirm(
        created.session_id,
        revision_id=await _revision(ctx, created.session_id),
        poll_token=created.poll_token,
        confirmed_scopes=["scope-a"],
        permission_rules=[],
        identity=_USER_IDENTITY,
        browser_binding=_BINDING.claim,
    )
    assert isinstance(confirmed, AuthCodeConfirmResult)
    raw_state = _state_from_authorize_url(confirmed.authorize_url)

    token_response = httpx.Response(
        200,
        json={"access_token": "at_ok", "expires_in": 3600, "scope": "scope-a"},
    )

    def _vendor(request: httpx.Request) -> httpx.Response:
        return token_response

    identity = identity_echo.IdentityEchoResult(display="alice", raw={"username": "alice"})
    with (
        patch(
            "jentic_one.shared.http.idp_client.build_always_pinned_transport",
            return_value=httpx.MockTransport(_vendor),
        ),
        patch.object(identity_echo, "echo_identity", new=AsyncMock(return_value=identity)),
    ):
        result = await svc.complete_from_callback(
            raw_state=raw_state,
            code="the-code",
            browser_binding=_BINDING.value,
        )
    assert result.status == "connected"

    # Replay the error variant of the same callback URL.
    with pytest.raises(StateReplayedError):
        await svc.mark_terminal_from_callback(
            raw_state=raw_state,
            error="access_denied",
            browser_binding=_BINDING.value,
        )

    # Even a caller that somehow bypasses the nonce (e.g. a second scanner
    # pod racing a stale poll result) is stopped by the CAS.
    marked = await svc._mark_terminal(created.session_id, "failed", "simulated race")
    assert marked is False

    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, created.session_id)
        assert row is not None
        assert row.state == "connected"
        credential = await CredentialRepository.get_by_id(session, row.credential_id)
        assert credential is not None
        assert credential.state == "connected"


# ---------------------------------------------------------------------------
# expire_stale_sessions — flow-agnostic TTL sweep
# ---------------------------------------------------------------------------


async def test_expire_stale_sessions_sweeps_abandoned_sessions_and_credentials(
    integration_context: Context,
    seed_test_vendors: None,
    clean_session_tables: None,
) -> None:
    # A session whose initiator never confirms (state ``created``) has no
    # device-code aux row, so the poll scanner can't see it — the TTL
    # sweep is its only expiry driver, and it must take the orphaned
    # ``pending`` credential with it while leaving fresh sessions alone.
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    stale = await svc.create_session(vendor_key="testauth", agent_id=None, identity=_USER_IDENTITY)
    fresh = await svc.create_session(vendor_key="testauth", agent_id=None, identity=_USER_IDENTITY)
    async with ctx.control_db.session() as session:
        stale_row = await ConnectSessionRepository.get_by_id(session, stale.session_id)
        assert stale_row is not None
        stale_credential_id = stale_row.credential_id
    # Backdate the stale session past the TTL.
    async with ctx.control_db.transaction() as session:
        await session.execute(
            update(ConnectSession)
            .where(ConnectSession.id == stale.session_id)
            .values(created_at=datetime.now(UTC) - timedelta(hours=2))
        )

    expired = await svc.expire_stale_sessions()
    assert expired == 1

    async with ctx.control_db.session() as session:
        # Stale session + its pending credential are gone…
        assert await ConnectSessionRepository.get_by_id(session, stale.session_id) is None
        assert await CredentialRepository.get_by_id(session, stale_credential_id) is None
        # …the fresh one is untouched.
        fresh_row = await ConnectSessionRepository.get_by_id(session, fresh.session_id)
        assert fresh_row is not None
        assert fresh_row.state == "created"
        outcome = await ConnectSessionOutcomeRepository.get_by_session_id(session, stale.session_id)
        assert outcome is not None
        assert outcome.outcome == "expired"
        assert (
            await ConnectSessionOutcomeRepository.get_by_session_id(session, fresh.session_id)
            is None
        )


# ---------------------------------------------------------------------------
# list_all — console list scoping + pagination against real rows
# ---------------------------------------------------------------------------


def _list_identity(
    sub: str,
    permissions: list[str],
    parent_actor_id: str | None = None,
    actor_type: ActorType = ActorType.USER,
) -> Identity:
    return Identity(
        sub=sub,
        email="lister@example.com",
        permissions=permissions,
        actor_type=actor_type,
        parent_actor_id=parent_actor_id,
    )


async def _seed_sessions(svc: ConnectSessionService) -> dict[str, str]:
    """Create three sessions across two initiators; return initiator→session_id."""
    alice = await svc.create_session(vendor_key="testdev", agent_id=None, identity=_USER_IDENTITY)
    mallory = await svc.create_session(
        vendor_key="testdev", agent_id=None, identity=_OTHER_USER_IDENTITY
    )
    agent = await svc.create_session(
        vendor_key="testauth", agent_id=_AGENT_ID, identity=_AGENT_IDENTITY
    )
    return {
        _USER_ID: alice.session_id,
        _OTHER_USER_ID: mallory.session_id,
        _AGENT_ID: agent.session_id,
    }


async def test_list_all_plain_caller_sees_only_own_sessions(
    integration_context: Context,
    seed_test_vendors: None,
    clean_session_tables: None,
) -> None:
    svc = ConnectSessionService(integration_context)
    ids = await _seed_sessions(svc)

    page = await svc.list_all(
        identity=_list_identity(_USER_ID, ["credentials:read"]),
    )
    assert [s.session_id for s in page.data] == [ids[_USER_ID]]
    assert page.has_more is False
    row = page.data[0]
    assert row.requested_by_actor_id == _USER_ID
    assert row.vendor_key == "testdev"
    assert row.vendor_display_name == "Test Device Vendor"
    async with integration_context.control_db.session() as session:
        stored = await ConnectSessionRepository.get_by_id(session, row.session_id)
    assert stored is not None
    assert row.credential_id == stored.credential_id


async def test_list_all_org_admin_sees_all_sessions(
    integration_context: Context,
    seed_test_vendors: None,
    clean_session_tables: None,
) -> None:
    svc = ConnectSessionService(integration_context)
    ids = await _seed_sessions(svc)

    page = await svc.list_all(identity=_list_identity("usr_root", ["org:admin"]))
    assert {s.session_id for s in page.data} == set(ids.values())


async def test_list_all_delegated_agent_sees_owner_sessions(
    integration_context: Context,
    seed_test_vendors: None,
    clean_session_tables: None,
) -> None:
    # An agent holding owner:credentials:read with parent_actor_id set sees
    # its own sessions AND its owner's — but never a stranger's.
    svc = ConnectSessionService(integration_context)
    ids = await _seed_sessions(svc)

    page = await svc.list_all(
        identity=_list_identity(
            _AGENT_ID,
            [OWNER_CREDENTIALS_READ],
            parent_actor_id=_USER_ID,
            actor_type=ActorType.AGENT,
        )
    )
    assert {s.session_id for s in page.data} == {ids[_AGENT_ID], ids[_USER_ID]}


async def test_list_all_filters_by_state_and_paginates(
    integration_context: Context,
    seed_test_vendors: None,
    clean_session_tables: None,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    ids = await _seed_sessions(svc)

    # Flip one session to a terminal state directly at the repo layer.
    async with ctx.control_db.transaction() as session:
        await ConnectSessionRepository.update_fields(
            session, ids[_USER_ID], state="failed", error_code="vendor_denied"
        )

    admin = _list_identity("usr_root", ["org:admin"])

    failed_page = await svc.list_all(state="failed", identity=admin)
    assert [s.session_id for s in failed_page.data] == [ids[_USER_ID]]
    assert failed_page.data[0].error_code == "vendor_denied"

    created_page = await svc.list_all(state="created", identity=admin)
    assert {s.session_id for s in created_page.data} == {ids[_OTHER_USER_ID], ids[_AGENT_ID]}

    # Keyset pagination: page of 1 exposes has_more + a working next_cursor.
    first = await svc.list_all(limit=1, identity=admin)
    assert len(first.data) == 1
    assert first.has_more is True
    assert first.next_cursor is not None
    rest = await svc.list_all(cursor=first.next_cursor, limit=2, identity=admin)
    assert first.data[0].session_id not in {s.session_id for s in rest.data}
    assert len(rest.data) == 2
    assert rest.has_more is False


# ---------------------------------------------------------------------------
# Owner / org:admin access without the poll token (routes, real DB)
# ---------------------------------------------------------------------------

_ADMIN_IDENTITY = Identity(sub="usr_root", permissions=["org:admin"])
_OWNER_WITHOUT_AGENTS_WRITE = Identity(sub=_USER_ID, permissions=["credentials:write"])
_AGENT_CALLER = Identity(
    sub=_AGENT_ID,
    permissions=["credentials:connect", "credentials:write"],
    actor_type=ActorType.AGENT,
)
_CALLERS: dict[str, Identity] = {
    "owner": _USER_IDENTITY,
    "admin": _ADMIN_IDENTITY,
    "owner_without_agents_write": _OWNER_WITHOUT_AGENTS_WRITE,
    "stranger": _OTHER_USER_IDENTITY,
    "agent": _AGENT_CALLER,
}
_ROUTES = ("review", "status", "confirm", "cancel")
_OK = {"review": 200, "status": 200, "confirm": 200, "cancel": 204}


def _session_app(ctx: Context, identity: Identity) -> FastAPI:
    """The real integrations router over the real service; only identity is stubbed."""
    app = FastAPI()
    app.include_router(integrations_router.router)
    app.add_exception_handler(ProblemDetailException, problem_detail_exception_handler)  # type: ignore[arg-type]
    for exc_class, handler in get_exception_handlers():
        app.add_exception_handler(exc_class, handler)
    app.state.ctx = ctx
    install_connect_limiters(app, ctx)
    app.dependency_overrides[resolve_identity] = lambda: identity
    return app


async def _call_route(
    ctx: Context, identity: Identity, route: str, session_id: str, poll_token: str | None
) -> Response:
    params = {"poll_token": poll_token} if poll_token is not None else {}
    transport = ASGITransport(app=_session_app(ctx, identity))
    async with AsyncClient(transport=transport, base_url="https://testserver") as client:
        if route == "review":
            return await client.get(f"/connect-sessions/{session_id}", params=params)
        if route == "status":
            return await client.get(f"/connect-sessions/{session_id}/status", params=params)
        if route == "cancel":
            return await client.post(f"/connect-sessions/{session_id}:cancel", params=params)
        async with ctx.control_db.session() as session:
            row = await ConnectSessionRepository.get_by_id(session, session_id)
        revision_id = row.current_revision_id if row is not None else "csr_unknown"
        return await client.post(
            f"/connect-sessions/{session_id}:confirm",
            params=params,
            json={
                "confirmed_scopes": ["scope-a"],
                "permission_rules": [],
                "revision_id": revision_id,
            },
        )


def _expected_status(caller: str, route: str, *, with_token: bool) -> int:
    """Token holders pass the session gate; without it only owner (both writes) / admin do.

    Confirm then applies its own rules to everyone who got through: an agent
    cannot confirm an agent-started session, and approving for the agent
    needs ownership plus ``credentials:write`` and ``agents:write`` (or
    ``org:admin``).
    """
    approver = caller in ("owner", "admin")
    if not with_token and not approver:
        return 403
    if route == "confirm" and not approver:
        return 403
    return _OK[route]


@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize("caller", sorted(_CALLERS))
@pytest.mark.parametrize("with_token", [True, False], ids=["token", "no_token"])
async def test_session_routes_accept_token_or_owner_or_admin(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    route: str,
    caller: str,
    with_token: bool,
) -> None:
    ctx = integration_context
    created = await ConnectSessionService(ctx).create_session(
        vendor_key="testauth",
        agent_id=_AGENT_ID,
        identity=_AGENT_IDENTITY,
        requested_scopes=["scope-a"],
    )
    resp = await _call_route(
        ctx,
        _CALLERS[caller],
        route,
        created.session_id,
        created.poll_token if with_token else None,
    )
    assert resp.status_code == _expected_status(caller, route, with_token=with_token), resp.text


@pytest.mark.parametrize("route", _ROUTES)
async def test_session_routes_refuse_uniformly_without_token(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    route: str,
) -> None:
    # A stranger probing a real session and an owner probing a missing id
    # get byte-identical 403 bodies: no session-id enumeration oracle.
    ctx = integration_context
    created = await ConnectSessionService(ctx).create_session(
        vendor_key="testauth", agent_id=_AGENT_ID, identity=_AGENT_IDENTITY
    )
    stranger = await _call_route(ctx, _OTHER_USER_IDENTITY, route, created.session_id, None)
    missing = await _call_route(ctx, _USER_IDENTITY, route, "cs_does_not_exist", None)
    wrong = await _call_route(ctx, _OTHER_USER_IDENTITY, route, created.session_id, "nope")
    assert stranger.status_code == missing.status_code == wrong.status_code == 403
    assert stranger.json() == {**missing.json(), "instance": stranger.json()["instance"]}
    assert stranger.json()["detail"] == wrong.json()["detail"]
    assert stranger.json()["type"] == "invalid_poll_token"


async def test_owner_without_token_cannot_act_on_ownerless_agent_session(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    # An unclaimed agent has no owner; only org:admin may act on its sessions.
    ctx = integration_context
    async with ctx.admin_db.session() as session:
        await session.execute(
            text("UPDATE agents SET owner_id = NULL WHERE id = :id"), {"id": _AGENT_ID}
        )
        await session.commit()
    created = await ConnectSessionService(ctx).create_session(
        vendor_key="testauth", agent_id=_AGENT_ID, identity=_AGENT_IDENTITY
    )
    owner = await _call_route(ctx, _USER_IDENTITY, "review", created.session_id, None)
    admin = await _call_route(ctx, _ADMIN_IDENTITY, "review", created.session_id, None)
    assert owner.status_code == 403
    assert admin.status_code == 200


# ---------------------------------------------------------------------------
# Confirm: attribution to the approver, unusable agents refused
# ---------------------------------------------------------------------------


@pytest.fixture()
async def agent_grants(integration_context: Context) -> AsyncGenerator[list[str], None]:
    """Permissions to grant the seeded agent directly (``actor_permission_grants``)."""
    granted: list[str] = []
    yield granted
    async with integration_context.admin_db.session() as session:
        await session.execute(
            text("DELETE FROM actor_permission_grants WHERE actor_id = :id"), {"id": _AGENT_ID}
        )
        await session.commit()


async def _grant_agent(ctx: Context, permission: str) -> None:
    async with ctx.admin_db.session() as session:
        await session.execute(
            text(
                "INSERT INTO actor_permission_grants "
                "(id, actor_id, actor_type, permission, created_by) "
                "VALUES (:grant_id, :id, 'agent', :permission, :created_by)"
            ),
            {
                "grant_id": generate_ksuid("asg"),
                "id": _AGENT_ID,
                "permission": permission,
                "created_by": _USER_ID,
            },
        )
        await session.commit()


async def _credential_created_by(ctx: Context, session_id: str) -> str | None:
    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, session_id)
        assert row is not None
        credential = await CredentialRepository.get_by_id(session, row.credential_id)
    assert credential is not None
    return credential.created_by


@pytest.mark.parametrize(
    ("agent_permissions", "expected_creator"),
    [
        ([], _USER_ID),
        (["credentials:connect"], _USER_ID),
        (["credentials:write"], _USER_ID),
        (["org:admin"], _USER_ID),
    ],
    ids=["no-grants", "connect-only", "credentials-write", "org-admin"],
)
async def test_confirm_attributes_agent_started_credential_to_the_approver(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    agent_grants: list[str],
    clean_session_tables: None,
    agent_permissions: list[str],
    expected_creator: str,
) -> None:
    # The approver always becomes the credential's creator, whatever the
    # initiating agent's own permissions.
    ctx = integration_context
    for permission in agent_permissions:
        await _grant_agent(ctx, permission)
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testauth", agent_id=_AGENT_ID, identity=_AGENT_IDENTITY
    )
    assert await _credential_created_by(ctx, created.session_id) == _AGENT_ID

    await svc.confirm(
        created.session_id,
        revision_id=await _revision(ctx, created.session_id),
        poll_token=None,
        confirmed_scopes=["scope-a"],
        permission_rules=[],
        identity=_USER_IDENTITY,
        browser_binding=_BINDING.claim,
    )
    assert await _credential_created_by(ctx, created.session_id) == expected_creator


async def test_confirm_attributes_user_started_credential_to_the_target_agents_owner(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    # When an org:admin confirms a session for another user's agent, the
    # credential is owned by the target agent's owner while the audit entry
    # records the confirming admin (#1838).
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testauth", agent_id=_AGENT_ID, identity=_USER_IDENTITY
    )
    await svc.confirm(
        created.session_id,
        revision_id=await _revision(ctx, created.session_id),
        poll_token=None,
        confirmed_scopes=["scope-a"],
        permission_rules=[],
        identity=_ADMIN_IDENTITY,
        browser_binding=_BINDING.claim,
    )
    assert await _credential_created_by(ctx, created.session_id) == _USER_ID


@pytest.mark.parametrize("status", ["archived", "disabled", "rejected"])
async def test_confirm_refuses_an_unusable_agent(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    status: str,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testauth", agent_id=_AGENT_ID, identity=_AGENT_IDENTITY
    )
    async with ctx.admin_db.session() as session:
        await session.execute(
            text("UPDATE agents SET status = :status WHERE id = :id"),
            {"status": status, "id": _AGENT_ID},
        )
        await session.commit()

    for identity in (_USER_IDENTITY, _ADMIN_IDENTITY):
        with pytest.raises(AgentInactiveError):
            await svc.confirm(
                created.session_id,
                revision_id=await _revision(ctx, created.session_id),
                poll_token=created.poll_token,
                confirmed_scopes=["scope-a"],
                permission_rules=[],
                identity=identity,
                browser_binding=_BINDING.claim,
            )
    # Nothing moved: no CAS, no binding, credential still the agent's.
    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, created.session_id)
    assert row is not None
    assert row.state == "created"
    assert await _credential_created_by(ctx, created.session_id) == _AGENT_ID


async def test_confirm_with_token_requires_agents_write_for_the_owner(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    # Holding the token is not enough to bind for the agent: the owner
    # approver needs agents:write too (the bind route's own gate).
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testauth", agent_id=_AGENT_ID, identity=_AGENT_IDENTITY
    )
    with pytest.raises(ConfirmationForbiddenError):
        await svc.confirm(
            created.session_id,
            revision_id=await _revision(ctx, created.session_id),
            poll_token=created.poll_token,
            confirmed_scopes=["scope-a"],
            permission_rules=[],
            identity=_OWNER_WITHOUT_AGENTS_WRITE,
            browser_binding=_BINDING.claim,
        )


# ---------------------------------------------------------------------------
# Owner visibility (read-only owned-agent scoping axis)
# ---------------------------------------------------------------------------


async def test_list_all_owner_sees_sessions_of_owned_agents(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    svc = ConnectSessionService(integration_context)
    ids = await _seed_sessions(svc)

    owner_page = await svc.list_all(identity=_list_identity(_USER_ID, ["credentials:read"]))
    assert {s.session_id for s in owner_page.data} == {ids[_USER_ID], ids[_AGENT_ID]}

    stranger_page = await svc.list_all(
        identity=_list_identity(_OTHER_USER_ID, ["credentials:read"])
    )
    assert {s.session_id for s in stranger_page.data} == {ids[_OTHER_USER_ID]}


async def test_owner_reads_but_cannot_write_pending_credential_of_owned_agent(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    ctx = integration_context
    created = await ConnectSessionService(ctx).create_session(
        vendor_key="testauth", agent_id=_AGENT_ID, identity=_AGENT_IDENTITY
    )
    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, created.session_id)
    assert row is not None
    credentials = CredentialService(ctx)
    owner = _list_identity(_USER_ID, ["credentials:read", "credentials:write"])
    stranger = _list_identity(_OTHER_USER_ID, ["credentials:read", "credentials:write"])

    view = await credentials.get(row.credential_id, identity=owner)
    assert view.credential_id == row.credential_id
    assert row.credential_id in {
        c.credential_id for c in (await credentials.list_all(identity=owner)).data
    }
    with pytest.raises(CredentialNotFoundError):
        await credentials.get(row.credential_id, identity=stranger)
    # Read-only: the owned-agent axis never reaches a write path.
    with pytest.raises(CredentialNotFoundError):
        await credentials.delete(row.credential_id, identity=owner)

    # Once the session ends the axis no longer applies.
    async with ctx.control_db.transaction() as session:
        await ConnectSessionRepository.update_fields(session, row.id, state="failed")
    with pytest.raises(CredentialNotFoundError):
        await credentials.get(row.credential_id, identity=owner)


# ---------------------------------------------------------------------------
# connect_session.created rail event
# ---------------------------------------------------------------------------


@pytest.fixture()
async def clean_session_events(integration_context: Context) -> AsyncGenerator[None, None]:
    """Drop the ``connect_session.created`` rows this section writes, before and after."""

    async def _purge() -> None:
        async with integration_context.admin_db.session() as session:
            await session.execute(
                delete(Event).where(Event.type == EventType.CONNECT_SESSION_CREATED)
            )
            await session.commit()

    await _purge()
    yield
    await _purge()


async def _session_created_events(ctx: Context) -> list[Event]:
    async with ctx.admin_db.session() as session:
        result = await session.execute(
            select(Event).where(Event.type == EventType.CONNECT_SESSION_CREATED)
        )
        return list(result.scalars().all())


async def test_agent_started_session_emits_an_informational_event_for_the_owner(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_session_events: None,
) -> None:
    ctx = integration_context
    created = await ConnectSessionService(ctx).create_session(
        vendor_key="testdev", agent_id=_AGENT_ID, identity=_AGENT_IDENTITY
    )

    events = await _session_created_events(ctx)
    assert len(events) == 1
    event = events[0]
    assert event.severity == EventSeverity.INFO
    assert event.requires_action is False
    assert event.summary == "Agent 'scout' asked to connect 'Test Device Vendor'"
    # The agent is the subject, so the owner-scoped event read shows it to
    # the agent's owner; the agent is also who acted.
    assert event.created_by == _AGENT_ID
    assert event.actor_id == _AGENT_ID
    assert event.actor_type == ActorType.AGENT.value
    assert event.data is not None
    assert event.data["session_id"] == created.session_id
    assert event.data["agent_id"] == _AGENT_ID
    assert event.data["vendor_key"] == "testdev"
    # Never the poll token, in any form.
    serialized = f"{event.summary} {event.detail} {event.data}"
    assert created.poll_token not in serialized
    assert hash_secret(created.poll_token) not in serialized

    owner_view = await EventService(ctx).list_all(
        EventFilter(event_type=[EventType.CONNECT_SESSION_CREATED]),
        identity=Identity(sub=_USER_ID, permissions=["events:read"]),
    )
    assert [e.id for e in owner_view.data] == [event.id]
    stranger_view = await EventService(ctx).list_all(
        EventFilter(event_type=[EventType.CONNECT_SESSION_CREATED]),
        identity=Identity(sub=_OTHER_USER_ID, permissions=["events:read"]),
    )
    assert stranger_view.data == []


async def test_user_started_session_emits_no_rail_event(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_session_events: None,
) -> None:
    # A human connecting in the SPA is already looking at the result.
    await ConnectSessionService(integration_context).create_session(
        vendor_key="testdev", agent_id=_AGENT_ID, identity=_USER_IDENTITY
    )
    assert await _session_created_events(integration_context) == []


# ---------------------------------------------------------------------------
# Target kinds, ``awaiting_app`` and terminal outcomes
# ---------------------------------------------------------------------------


async def _seed_api_session(
    ctx: Context,
    *,
    state: str = "created",
    resolved_flow: str = "manual_api_key",
    agent_id: str | None = _AGENT_ID,
    api_version: str = "1.0.0",
    poll_token: str = "api-poll-token",
    initiator_actor_id: str = _AGENT_ID,
) -> str:
    """Write an ``api``-target session and its pending credential directly.

    No code path creates one while ``control.connect.manual_flows_enabled`` is
    off, so the rows are seeded through the repositories.
    """
    async with ctx.control_db.transaction() as session:
        credential = await CredentialRepository.create(
            session,
            type="api_key",
            name="Example API",
            api_vendor="example-com",
            api_name="example",
            api_version=api_version,
            created_by=_AGENT_ID,
            state="pending",
        )
        row = await ConnectSessionRepository.create(
            session,
            credential_id=credential.id,
            target_kind="api",
            vendor="example-com",
            agent_id=agent_id,
            initiator_actor_id=initiator_actor_id,
            state=state,
            resolved_flow=resolved_flow,
            poll_token_hash=hash_secret(f"{poll_token}-{api_version}-{state}"),
            created_by=_AGENT_ID,
        )
        await ConnectSessionRepository.update_fields(
            session,
            row.id,
            api_name="example",
            api_version=api_version,
            scheme_type="apiKey",
            scheme_location="header",
            scheme_field_name="X-Api-Key",
            pinned_hosts=["api.example.com"],
        )
        return row.id


async def test_existing_sessions_default_to_vendor_targets(
    integration_context: Context, seed_test_vendors: None, clean_session_tables: None
) -> None:
    ctx = integration_context
    created = await ConnectSessionService(ctx).create_session(
        vendor_key="testauth", agent_id=None, identity=_USER_IDENTITY
    )
    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, created.session_id)
    assert row is not None
    assert row.target_kind == "vendor"
    assert (row.api_name, row.api_version, row.scheme_type, row.pinned_hosts) == (
        None,
        None,
        None,
        None,
    )


async def test_create_session_refuses_api_target_while_gate_is_off(
    integration_context: Context,
    clean_session_tables: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    target = ApiTarget(vendor="example-com", name="example", version="1.0.0")
    monkeypatch.setattr(ctx.config.control.connect, "manual_flows_enabled", False)
    with pytest.raises(ManualFlowsDisabledError):
        await svc.create_session(
            vendor_key="example-com",
            agent_id=_AGENT_ID,
            identity=_AGENT_IDENTITY,
            api_target=target,
        )
    # With the gate on, a process that cannot read the registry refuses too.
    monkeypatch.setattr(ctx.config.control.connect, "manual_flows_enabled", True)
    with pytest.raises(SecuritySchemesLookupUnavailableError):
        await svc.create_session(
            vendor_key="example-com",
            agent_id=_AGENT_ID,
            identity=_AGENT_IDENTITY,
            api_target=target,
        )
    async with ctx.control_db.session() as session:
        assert (await session.execute(text("SELECT COUNT(*) FROM connect_sessions"))).scalar() == 0


async def test_vendor_entry_reads_refuse_api_targets(
    integration_context: Context,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    session_id = await _seed_api_session(ctx)
    # An API target's review reads the registry; without the seam it refuses.
    with pytest.raises(SecuritySchemesLookupUnavailableError):
        await svc.get_review_data(session_id, poll_token=None, identity=_ADMIN_IDENTITY)
    # The OAuth confirm body does not apply to a manual_* session.
    with pytest.raises(ConfirmKindMismatchError):
        await svc.confirm(
            session_id,
            poll_token=None,
            confirmed_scopes=[],
            permission_rules=[],
            identity=_ADMIN_IDENTITY,
            browser_binding=_BINDING.claim,
        )
    # The refusal leaves the session untouched.
    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, session_id)
    assert row is not None
    assert row.state == "created"

    # The list never resolves an API target as a vendor-registry key.
    page = await svc.list_all(identity=_ADMIN_IDENTITY)
    (summary,) = [s for s in page.data if s.session_id == session_id]
    assert summary.vendor_display_name == "example-com/example"


async def test_awaiting_app_reports_pending_and_cancels_as_cancelled(
    integration_context: Context,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    session_id = await _seed_api_session(ctx, state="awaiting_app", resolved_flow="awaiting_app")
    status = await svc.get_status(session_id, poll_token=None, identity=_ADMIN_IDENTITY)
    assert status.status == "pending"

    await svc.cancel_session(session_id, poll_token=None, identity=_ADMIN_IDENTITY)
    async with ctx.control_db.session() as session:
        assert await ConnectSessionRepository.get_by_id(session, session_id) is None
        outcome = await ConnectSessionOutcomeRepository.get_by_session_id(session, session_id)
    assert outcome is not None
    assert (outcome.outcome, outcome.error_code) == ("cancelled", "cancelled")
    assert (outcome.target_kind, outcome.vendor, outcome.api_name, outcome.api_version) == (
        "api",
        "example-com",
        "example",
        "1.0.0",
    )


async def test_cancel_records_one_cancelled_outcome(
    integration_context: Context, seed_test_vendors: None, clean_session_tables: None
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testauth", agent_id=None, identity=_USER_IDENTITY
    )
    await svc.cancel_session(
        created.session_id, poll_token=created.poll_token, identity=_USER_IDENTITY
    )
    # The session is gone, so a repeat cancel is refused and writes nothing.
    with pytest.raises(InvalidPollTokenError):
        await svc.cancel_session(
            created.session_id, poll_token=created.poll_token, identity=_USER_IDENTITY
        )
    async with ctx.control_db.session() as session:
        outcome = await ConnectSessionOutcomeRepository.get_by_session_id(
            session, created.session_id
        )
        count = (
            await session.execute(text("SELECT COUNT(*) FROM connect_session_outcomes"))
        ).scalar()
    assert outcome is not None
    assert (outcome.outcome, outcome.error_code, outcome.created_by) == (
        "cancelled",
        "cancelled",
        _USER_ID,
    )
    assert count == 1


async def test_app_change_records_a_failed_outcome(
    integration_context: Context, seed_test_vendors: None, clean_session_tables: None
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testauth", agent_id=None, identity=_USER_IDENTITY
    )
    # The config entry the session was created against goes away.
    del ctx.config.vendors.entries["testauth"]
    with pytest.raises(OAuthAppChangedError):
        await svc.get_review_data(
            created.session_id, poll_token=created.poll_token, identity=_USER_IDENTITY
        )
    async with ctx.control_db.session() as session:
        outcome = await ConnectSessionOutcomeRepository.get_by_session_id(
            session, created.session_id
        )
    assert outcome is not None
    assert (outcome.outcome, outcome.error_code) == ("failed", "oauth_app_changed")


async def test_sweep_uses_the_manual_ttl_for_non_oauth_flows(
    integration_context: Context,
    seed_test_vendors: None,
    clean_session_tables: None,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    oauth = await svc.create_session(vendor_key="testauth", agent_id=None, identity=_USER_IDENTITY)
    manual_young = await _seed_api_session(ctx, api_version="1.0.0")
    manual_old = await _seed_api_session(ctx, api_version="2.0.0")
    ttl_hours = ctx.config.control.connect.manual_flows_ttl_hours
    async with ctx.control_db.transaction() as session:
        for session_id, age in (
            (oauth.session_id, timedelta(hours=2)),
            (manual_young, timedelta(hours=2)),
            (manual_old, timedelta(hours=ttl_hours + 1)),
        ):
            await session.execute(
                update(ConnectSession)
                .where(ConnectSession.id == session_id)
                .values(created_at=datetime.now(UTC) - age)
            )

    assert await svc.expire_stale_sessions() == 2

    async with ctx.control_db.session() as session:
        assert await ConnectSessionRepository.get_by_id(session, oauth.session_id) is None
        assert await ConnectSessionRepository.get_by_id(session, manual_old) is None
        young = await ConnectSessionRepository.get_by_id(session, manual_young)
    assert young is not None
    assert young.state == "created"


async def test_sweep_drops_outcomes_past_retention(
    integration_context: Context, seed_test_vendors: None, clean_session_tables: None
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    old = await svc.create_session(vendor_key="testauth", agent_id=None, identity=_USER_IDENTITY)
    recent = await svc.create_session(vendor_key="testauth", agent_id=None, identity=_USER_IDENTITY)
    for created in (old, recent):
        await svc.cancel_session(
            created.session_id, poll_token=created.poll_token, identity=_USER_IDENTITY
        )
    async with ctx.control_db.transaction() as session:
        await session.execute(
            update(ConnectSessionOutcome)
            .where(ConnectSessionOutcome.session_id == old.session_id)
            .values(ended_at=datetime.now(UTC) - timedelta(days=31))
        )

    await svc.expire_stale_sessions()

    async with ctx.control_db.session() as session:
        assert (
            await ConnectSessionOutcomeRepository.get_by_session_id(session, old.session_id) is None
        )
        assert (
            await ConnectSessionOutcomeRepository.get_by_session_id(session, recent.session_id)
            is not None
        )


async def test_open_api_target_dedupe_index(
    integration_context: Context, clean_session_tables: None
) -> None:
    ctx = integration_context
    await _seed_api_session(ctx)
    # A second open session for the same agent and API identity collides.
    with pytest.raises(DatabaseIntegrityError):
        await _seed_api_session(ctx, state="awaiting_app", poll_token="second")
    # A different version, an ended session, or no agent does not.
    await _seed_api_session(ctx, api_version="2.0.0")
    await _seed_api_session(ctx, state="connected", poll_token="third")
    await _seed_api_session(ctx, agent_id=None, poll_token="fourth")
    await _seed_api_session(ctx, agent_id=None, poll_token="fifth")
    # Only the agent's own asks are deduped: sessions a user starts naming the
    # agent sit beside the agent's open one, and beside each other.
    await _seed_api_session(ctx, initiator_actor_id=_USER_ID, poll_token="sixth")
    await _seed_api_session(ctx, initiator_actor_id=_USER_ID, poll_token="seventh")


async def test_repeat_agent_vendor_ask_is_refused_naming_the_open_session(
    integration_context: Context,
    seed_test_vendors: None,
    clean_session_tables: None,
    seed_agent: None,
) -> None:
    # An agent asking again for a vendor it has an open session for, whatever
    # the scopes, is refused with that session: it amends it instead. The open
    # session and its token are untouched. Sessions a user starts are separate.
    svc = ConnectSessionService(integration_context)
    first = await svc.create_session(
        vendor_key="testauth",
        agent_id=_AGENT_ID,
        identity=_AGENT_IDENTITY,
        requested_scopes=["repo", "read:user"],
    )
    for scopes in (["read:user", "repo", "repo"], []):
        with pytest.raises(ConnectOpenError) as refused:
            await svc.create_session(
                vendor_key="testauth",
                agent_id=_AGENT_ID,
                identity=_AGENT_IDENTITY,
                requested_scopes=scopes,
            )
        assert (refused.value.session_id, refused.value.approval_url) == (
            first.session_id,
            first.approval_url,
        )
    status = await svc.get_status(
        first.session_id, poll_token=first.poll_token, identity=_AGENT_IDENTITY
    )
    assert status.status == "pending"

    user_started = await svc.create_session(
        vendor_key="testauth", agent_id=_AGENT_ID, identity=_USER_IDENTITY
    )
    user_again = await svc.create_session(
        vendor_key="testauth", agent_id=_AGENT_ID, identity=_USER_IDENTITY
    )
    assert user_started.session_id != user_again.session_id


async def test_amending_a_create_session_replaces_its_ask(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    # The fields an amend carries replace the ask outright; the rest stay.
    # A confirm must then name the new revision.
    svc = ConnectSessionService(integration_context)
    created = await svc.create_session(
        vendor_key="testauth",
        agent_id=_AGENT_ID,
        identity=_AGENT_IDENTITY,
        requested_scopes=["repo"],
        reason="read issues",
    )
    first = await _revision(integration_context, created.session_id)
    rules: list[dict[str, object]] = [
        {"effect": "allow", "methods": ["GET"], "path": "/issues", "match_mode": "prefix"}
    ]
    amended = await svc.amend_session(
        created.session_id,
        identity=_AGENT_IDENTITY,
        amend=SessionAmend(
            fields=frozenset({"requested_scopes", "requested_permission_rules"}),
            requested_scopes=["repo", "read:user"],
            requested_permission_rules=rules,
        ),
    )
    assert amended.revision_number == 2
    review = await svc.get_review_data(created.session_id, poll_token=None, identity=_USER_IDENTITY)
    assert review.revision_id == amended.revision_id
    assert review.requested_scopes == ["repo", "read:user"]
    assert review.requested_permission_rules == rules
    assert review.reason == "read issues"

    # The amended scopes keep the open session the agent's one ask for the vendor.
    with pytest.raises(ConnectOpenError):
        await svc.create_session(
            vendor_key="testauth",
            agent_id=_AGENT_ID,
            identity=_AGENT_IDENTITY,
            requested_scopes=["repo", "read:user"],
        )
    with pytest.raises(RevisionChangedError):
        await svc.confirm(
            created.session_id,
            poll_token=None,
            confirmed_scopes=["repo"],
            permission_rules=rules,
            identity=_USER_IDENTITY,
            revision_id=first,
        )
    with pytest.raises(RevisionRequiredError):
        await svc.confirm(
            created.session_id,
            poll_token=None,
            confirmed_scopes=["repo"],
            permission_rules=rules,
            identity=_USER_IDENTITY,
        )
    with pytest.raises(AmendFieldsMismatchError):
        await svc.amend_session(
            created.session_id,
            identity=_AGENT_IDENTITY,
            amend=SessionAmend(fields=frozenset({"resume"}), resume=True),
        )


async def test_a_revision_chain_is_read_page_by_page(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    """A chain longer than one page is read whole by following the cursor."""
    svc = ConnectSessionService(integration_context)
    created = await svc.create_session(
        vendor_key="testdev", agent_id=_AGENT_ID, identity=_AGENT_IDENTITY
    )
    for number in range(2, 6):
        await svc.amend_session(
            created.session_id,
            identity=_AGENT_IDENTITY,
            amend=SessionAmend(fields=frozenset({"reason"}), reason=f"take {number}"),
        )

    seen: list[int] = []
    cursor: str | None = None
    while True:
        page, has_more, cursor = await svc.list_revisions(
            created.session_id,
            poll_token=created.poll_token,
            identity=_AGENT_IDENTITY,
            limit=2,
            cursor=cursor,
        )
        seen.extend(r.number for r in page)
        assert len(page) <= 2
        if not has_more:
            break
        assert cursor is not None
    assert seen == [1, 2, 3, 4, 5]


async def test_a_page_boundary_never_skips_a_revision_the_clock_disagrees_about(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    """The page is keyed on ``number``, the one order the chain guarantees.

    ``created_at`` is stamped by the application clock on one revision writer
    and by the database clock on another, so a chain can hold two revisions
    whose timestamps disagree with the order they were written in. A page
    boundary taken there drops one.
    """
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testdev", agent_id=_AGENT_ID, identity=_AGENT_IDENTITY
    )
    for number in range(2, 6):
        await svc.amend_session(
            created.session_id,
            identity=_AGENT_IDENTITY,
            amend=SessionAmend(fields=frozenset({"reason"}), reason=f"take {number}"),
        )
    # The timestamps now run backwards against the numbers.
    base = datetime(2026, 1, 1, tzinfo=UTC)
    async with ctx.control_db.transaction() as session:
        rows = (
            (
                await session.execute(
                    select(ConnectSessionRevision).where(
                        ConnectSessionRevision.session_id == created.session_id
                    )
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            await session.execute(
                update(ConnectSessionRevision)
                .where(ConnectSessionRevision.id == row.id)
                .values(created_at=base - timedelta(minutes=row.number))
            )

    seen: list[int] = []
    cursor: str | None = None
    while True:
        page, has_more, cursor = await svc.list_revisions(
            created.session_id,
            poll_token=created.poll_token,
            identity=_AGENT_IDENTITY,
            limit=2,
            cursor=cursor,
        )
        seen.extend(r.number for r in page)
        if not has_more:
            break
        assert cursor is not None
    assert seen == [1, 2, 3, 4, 5]


async def test_an_amend_losing_to_a_concurrent_writer_is_a_conflict(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    """A revision index collision is the conflict it is, not an internal error.

    An integrity handler that asserts a dedupe key an edit's write never sets
    raises out of the app on any collision there, instead of telling the
    caller its ask has moved.
    """
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)
    created = await svc.create_edit_session(
        credential_id=credential_id,
        agent_id=_AGENT_ID,
        identity=_AGENT_IDENTITY,
        request=EditRequest(add=[RuleAdd(_WRITE_RULE)]),
    )
    # A revision already holds the number this amend would take.
    async with ctx.control_db.transaction() as session:
        await ConnectSessionRevisionRepository.append(
            session,
            session_id=created.session_id,
            proposal={"rules": {"add": [], "remove": []}, "scopes": {}, "resume": False},
            result={"rules": [], "scopes": [], "target": "binding", "suspended": False},
            digest="d" * 64,
            created_by=None,
        )
    async with ctx.control_db.transaction() as session:
        await session.execute(
            text("UPDATE connect_sessions SET current_revision_id = :rid WHERE id = :sid"),
            {"rid": created.revision_id, "sid": created.session_id},
        )

    with pytest.raises(RevisionChangedError):
        await svc.amend_session(
            created.session_id,
            identity=_AGENT_IDENTITY,
            amend=SessionAmend(fields=frozenset({"reason"}), reason="mine"),
        )


async def test_an_agentless_scope_amend_losing_the_race_is_a_conflict_too(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    """The other arm of the same handler: a session with no agent.

    Its amend carries a dedupe key, and the dedupe index is partial on
    ``agent_id IS NOT NULL``, so the only index a collision can come from is
    the revision one. Reading it as a moved ask is sound for that reason, not
    by luck, and the arm had no test to say so.
    """
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testdev", agent_id=None, identity=_USER_IDENTITY, requested_scopes=["repo"]
    )
    first = await _revision(ctx, created.session_id)
    # A revision already holds the number this amend would take.
    async with ctx.control_db.transaction() as session:
        await ConnectSessionRevisionRepository.append(
            session,
            session_id=created.session_id,
            proposal={"requested_scopes": ["repo", "read:user"]},
            result={"requested_scopes": ["repo", "read:user"]},
            digest="e" * 64,
            created_by=None,
        )
    async with ctx.control_db.transaction() as session:
        await session.execute(
            text("UPDATE connect_sessions SET current_revision_id = :rid WHERE id = :sid"),
            {"rid": first, "sid": created.session_id},
        )

    with pytest.raises(RevisionChangedError):
        await svc.amend_session(
            created.session_id,
            identity=_USER_IDENTITY,
            amend=SessionAmend(
                fields=frozenset({"requested_scopes"}), requested_scopes=["repo", "read:user"]
            ),
        )


async def test_a_session_holds_only_so_many_revisions(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chain is capped, and every accepted amend also writes an audit row."""
    monkeypatch.setattr(connect_session_service, "_MAX_SESSION_REVISIONS", 3)
    svc = ConnectSessionService(integration_context)
    created = await svc.create_session(
        vendor_key="testdev", agent_id=_AGENT_ID, identity=_AGENT_IDENTITY
    )
    for number in (2, 3):
        amended = await svc.amend_session(
            created.session_id,
            identity=_AGENT_IDENTITY,
            amend=SessionAmend(fields=frozenset({"reason"}), reason=f"take {number}"),
        )
        assert amended.revision_number == number
    with pytest.raises(TooManyRevisionsError) as capped:
        await svc.amend_session(
            created.session_id,
            identity=_AGENT_IDENTITY,
            amend=SessionAmend(fields=frozenset({"reason"}), reason="once more"),
        )
    assert capped.value.limit == 3


async def test_only_the_initiator_or_an_approver_amends_a_users_own_session(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    """A session with no agent has no approver but its initiator.

    Any other human would otherwise rewrite the ask a reviewer then approves,
    so the amend takes the approver gate, not the ``can_confirm`` view helper
    (which answers True for every human once a session names no agent).
    """
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    mine = await svc.create_session(
        vendor_key="testdev", agent_id=None, identity=_USER_IDENTITY, requested_scopes=["repo"]
    )
    rewrite = SessionAmend(
        fields=frozenset({"requested_scopes"}), requested_scopes=["repo", "read:user"]
    )
    for stranger in (_OTHER_USER_IDENTITY, _AGENT_IDENTITY):
        with pytest.raises(InvalidPollTokenError):
            await svc.amend_session(mine.session_id, identity=stranger, amend=rewrite)
    # Bidirectional: the other user's own session is just as closed to this one.
    theirs = await svc.create_session(
        vendor_key="testdev", agent_id=None, identity=_OTHER_USER_IDENTITY
    )
    with pytest.raises(InvalidPollTokenError):
        await svc.amend_session(theirs.session_id, identity=_USER_IDENTITY, amend=rewrite)

    # The initiator still amends, and an org admin may act on any session.
    amended = await svc.amend_session(mine.session_id, identity=_USER_IDENTITY, amend=rewrite)
    assert amended.revision_number == 2
    by_admin = await svc.amend_session(
        mine.session_id,
        identity=_ADMIN_IDENTITY,
        amend=SessionAmend(fields=frozenset({"reason"}), reason="admin note"),
    )
    assert by_admin.revision_number == 3

    # A person's own request has no agent, and the change still reaches the
    # rail: dropped for want of one, it belonged nowhere. The summary and the
    # created_by fall back to the initiator.
    async with ctx.admin_db.session() as session:
        events = [
            e
            for e in (await session.execute(select(Event))).scalars().all()
            if e.type == EventType.CONNECT_SESSION_AMENDED
            and (e.data or {}).get("session_id") == mine.session_id
        ]
    assert [(e.created_by, e.actor_id, (e.data or {})["number"]) for e in events] == [
        (_USER_ID, _USER_ID, 2),
        (_USER_ID, _ADMIN_IDENTITY.sub, 3),
    ]
    assert all(e.data is not None and e.data["agent_id"] is None for e in events)
    assert all("connect request changed" in e.summary for e in events)


async def test_a_human_who_does_not_own_the_credential_cannot_resume_a_binding(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    """An agent transferred to a new owner keeps the first owner's cut-off.

    The direct resume route requires credential ownership for this reason, so
    the edit path requires it too: otherwise the new owner lifts a suspension
    on someone else's secret.
    """
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)
    async with ctx.admin_db.transaction() as session:
        await AgentCredentialBindingRepository.set_suspended(
            session, agent_id=_AGENT_ID, credential_id=credential_id, suspended=True
        )
    # The agent's owner did not create the credential.
    async with ctx.control_db.transaction() as session:
        await CredentialRepository.set_created_by(session, credential_id, created_by="usr_else")

    for request in (EditRequest(resume=True), EditRequest(add=[RuleAdd(_WRITE_RULE)])):
        with pytest.raises(EditBindingNotFoundError):
            await svc.create_edit_session(
                credential_id=credential_id,
                agent_id=_AGENT_ID,
                identity=_USER_IDENTITY,
                request=request,
                apply=True,
            )


async def test_the_reviewer_edits_a_new_connection_request_as_a_revision_of_their_own(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    # The approver's rule changes land as a revision they made; each rule
    # records who asked for it, and only an approver may amend.
    svc = ConnectSessionService(integration_context)
    issues: dict[str, object] = {
        "effect": "allow",
        "methods": ["GET"],
        "path": "/issues",
        "match_mode": "prefix",
    }
    pulls: dict[str, object] = {**issues, "path": "/pulls"}
    created = await svc.create_session(
        vendor_key="testauth",
        agent_id=_AGENT_ID,
        identity=_AGENT_IDENTITY,
        requested_scopes=["repo"],
        requested_permission_rules=[issues],
    )
    with pytest.raises(InvalidPollTokenError):
        await svc.amend_session(
            created.session_id,
            identity=_OTHER_USER_IDENTITY,
            amend=SessionAmend(
                fields=frozenset({"requested_permission_rules"}),
                requested_permission_rules=[pulls],
            ),
        )
    amended = await svc.amend_session(
        created.session_id,
        identity=_USER_IDENTITY,
        amend=SessionAmend(
            fields=frozenset({"requested_permission_rules"}),
            requested_permission_rules=[issues, pulls],
        ),
    )
    async with integration_context.control_db.session() as session:
        revision = await ConnectSessionRevisionRepository.get_by_id(session, amended.revision_id)
    assert revision is not None and revision.created_by == _USER_ID
    assert [r["added_by"] for r in revision.result["rules"]] == [_AGENT_ID, _USER_ID]

    review = await svc.get_review_data(created.session_id, poll_token=None, identity=_USER_IDENTITY)
    assert review.requested_permission_rules == [issues, pulls]
    assert review.requested_scopes == ["repo"]
    assert review.revision_id == amended.revision_id


# ---------------------------------------------------------------------------
# Edit sessions that add scopes: a vendor consent on the credential's own flow
# ---------------------------------------------------------------------------

_DEVICE_BEGIN = df.BeginResult(
    device_code="dev-code-edit",
    user_code="EDIT-1234",
    verification_uri="https://idp.example.com/device",
    verification_uri_complete=None,
    expires_in=900,
    interval=5,
)
_READ_RULE: dict[str, object] = {
    "effect": "allow",
    "methods": ["GET"],
    "path": "/repos",
    "match_mode": "prefix",
}
_WRITE_RULE: dict[str, object] = {
    "effect": "allow",
    "methods": ["POST"],
    "path": "/repos",
    "match_mode": "prefix",
}


def _success(scopes: list[str]) -> StatusReport:
    return StatusReport(
        kind="success",
        tokens=SuccessTokens(
            access_token="at_" + "_".join(scopes),
            refresh_token="rt",
            expires_in=3600,
            scope=" ".join(scopes),
            granted_scopes=scopes,
        ),
    )


async def _connected_device_credential(ctx: Context, svc: ConnectSessionService) -> str:
    """A device-flow credential the agent is bound to, granted ``read:user``."""
    created = await svc.create_session(
        vendor_key="testdev", agent_id=_AGENT_ID, identity=_USER_IDENTITY
    )
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        await svc.confirm(
            created.session_id,
            revision_id=await _revision(ctx, created.session_id),
            poll_token=created.poll_token,
            confirmed_scopes=["read:user"],
            permission_rules=[_READ_RULE],
            identity=_USER_IDENTITY,
        )
    echo = identity_echo.IdentityEchoResult(display="octo", raw={"login": "octo"})
    with (
        patch.object(
            DeviceAuthorizationHandler,
            "advance",
            new=AsyncMock(return_value=_success(["read:user"])),
        ),
        patch.object(identity_echo, "echo_identity", new=AsyncMock(return_value=echo)),
    ):
        await svc.advance_polling_session(created.session_id)
    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, created.session_id)
    assert row is not None and row.state == "connected"
    return row.credential_id


async def test_standalone_device_begin_cannot_replace_a_live_session_flow(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    """A standalone begin cannot take a session's grant or transient state."""
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testdev", agent_id=_AGENT_ID, identity=_USER_IDENTITY
    )
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        await svc.confirm(
            created.session_id,
            revision_id=await _revision(ctx, created.session_id),
            poll_token=created.poll_token,
            confirmed_scopes=["read:user"],
            permission_rules=[],
            identity=_USER_IDENTITY,
            browser_binding=_BINDING.claim,
        )
    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, created.session_id)
    assert row is not None
    credential_id = row.credential_id

    connect = ConnectService(ctx)
    refused: NotConnectableError | None = None

    async def begin_standalone_during_poll(**_: object) -> df.PollResult:
        nonlocal refused
        try:
            await connect.begin(
                credential_id, ConnectRequest(scopes=["read:user"]), identity=_USER_IDENTITY
            )
        except NotConnectableError as exc:
            refused = exc
        return df.PollResult(status="success", access_token="session-grant", expires_in=3600)

    echo = identity_echo.IdentityEchoResult(display="octo", raw={"login": "octo"})
    with (
        patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)),
        patch.object(df, "poll_device_authorization", new=begin_standalone_during_poll),
        patch.object(identity_echo, "echo_identity", new=AsyncMock(return_value=echo)),
    ):
        await svc.advance_polling_target(credential_id)

    assert refused is not None
    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, created.session_id)
        result = await session.execute(
            select(ConnectNonce).where(ConnectNonce.credential_id == credential_id)
        )
        nonces = result.scalars().all()
    assert row is not None and row.state == "connected"
    assert nonces == []


async def test_edit_device_begin_cannot_replace_a_standalone_flow(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    """An edit confirm leaves an in-flight standalone flow and its grant intact."""
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)
    edit = await svc.create_edit_session(
        credential_id=credential_id,
        agent_id=_AGENT_ID,
        identity=_AGENT_IDENTITY,
        request=EditRequest(add_scopes=["repo"]),
    )
    connect = ConnectService(ctx)
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        standalone = await connect.begin(
            credential_id, ConnectRequest(scopes=["read:user"]), identity=_USER_IDENTITY
        )
    assert isinstance(standalone, DeviceAuthorizationChallenge)

    refused: DeviceFlowInProgressError | None = None

    async def confirm_edit_during_poll(**_: object) -> df.PollResult:
        nonlocal refused
        try:
            await svc.confirm_edit(
                edit.session_id,
                poll_token=None,
                identity=_USER_IDENTITY,
                revision_id=edit.revision_id,
                permission_rules=[_READ_RULE],
                resume=False,
                confirmed_scopes=["read:user", "repo"],
            )
        except DeviceFlowInProgressError as exc:
            refused = exc
        return df.PollResult(status="success", access_token="standalone-grant", expires_in=3600)

    with (
        patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)),
        patch.object(df, "poll_device_authorization", new=confirm_edit_during_poll),
    ):
        await svc.advance_polling_target(credential_id)

    assert refused is not None
    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, edit.session_id)
        current = await DeviceAuthorizationCredentialRepository.get_by_credential(
            session, credential_id
        )
    assert row is not None and row.state == "created"
    assert current is not None
    assert current.flow_nonce == standalone.flow_id
    assert current.encrypted_device_code is None
    assert (
        await connect.get_flow_status(credential_id, standalone.flow_id, identity=_USER_IDENTITY)
        == "connected"
    )


async def _token_scope(ctx: Context, credential_id: str) -> str | None:
    async with ctx.control_db.session() as session:
        token = await OAuthTokenRepository.get_by_credential(session, credential_id)
    return token.scope if token is not None else None


async def test_an_edit_adding_scopes_lands_with_the_device_grant(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)

    edit = await svc.create_edit_session(
        credential_id=credential_id,
        agent_id=_AGENT_ID,
        identity=_AGENT_IDENTITY,
        request=EditRequest(add=[RuleAdd(_WRITE_RULE)], add_scopes=["repo"]),
    )
    assert edit.resolved_flow == "device_authorization"
    review = await svc.get_review_data(edit.session_id, poll_token=None, identity=_USER_IDENTITY)
    assert review.edit is not None and review.edit.needs_vendor_consent is True
    assert review.edit.result["scopes"] == ["read:user", "repo"]

    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        challenge = await svc.confirm_edit(
            edit.session_id,
            poll_token=None,
            identity=_USER_IDENTITY,
            revision_id=edit.revision_id,
            permission_rules=[_READ_RULE, _WRITE_RULE],
            resume=False,
            confirmed_scopes=["read:user", "repo"],
        )
    assert isinstance(challenge, DeviceAuthorizationConfirmResult)
    assert challenge.user_code == "EDIT-1234"
    # Until the grant lands the binding keeps its rules and token.
    assert await _token_scope(ctx, credential_id) == "read:user"
    status = await svc.get_status(
        edit.session_id, poll_token=edit.poll_token, identity=_AGENT_IDENTITY
    )
    assert status.status == "pending"

    echo = identity_echo.IdentityEchoResult(display="octo", raw={"login": "octo"})
    with (
        patch.object(
            DeviceAuthorizationHandler,
            "advance",
            new=AsyncMock(return_value=_success(["read:user", "repo"])),
        ),
        patch.object(identity_echo, "echo_identity", new=AsyncMock(return_value=echo)),
    ):
        await svc.advance_polling_target(credential_id)

    assert await _token_scope(ctx, credential_id) == "read:user repo"
    async with ctx.control_db.session() as session:
        rules = await AgentPermissionRuleRepository.list_rules(session, _AGENT_ID, credential_id)
    assert [r.methods for r in rules if not r.is_system] == [["GET"], ["POST"]]
    status = await svc.get_status(
        edit.session_id, poll_token=edit.poll_token, identity=_AGENT_IDENTITY
    )
    assert (status.status, status.credential_id) == ("applied", credential_id)


async def test_a_human_applying_added_scopes_goes_straight_to_the_vendor_sign_in(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)

    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        applied = await svc.create_edit_session(
            credential_id=credential_id,
            agent_id=_AGENT_ID,
            identity=_USER_IDENTITY,
            request=EditRequest(add_scopes=["repo"]),
            apply=True,
        )
    assert not applied.applied
    assert isinstance(applied.challenge, DeviceAuthorizationConfirmResult)
    assert applied.challenge.user_code == "EDIT-1234"
    status = await svc.get_status(
        applied.session_id, poll_token=applied.poll_token, identity=_USER_IDENTITY
    )
    assert status.status == "pending"


async def test_adding_scopes_runs_beside_an_open_agent_edit(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)
    open_edit = await svc.create_edit_session(
        credential_id=credential_id,
        agent_id=_AGENT_ID,
        identity=_AGENT_IDENTITY,
        request=EditRequest(add=[RuleAdd(_WRITE_RULE)]),
    )
    # A binding holds any number of open edits: the admin's sign-in doesn't wait.
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        applied = await svc.create_edit_session(
            credential_id=credential_id,
            agent_id=_AGENT_ID,
            identity=_USER_IDENTITY,
            request=EditRequest(add_scopes=["repo"]),
            apply=True,
        )
    assert isinstance(applied.challenge, DeviceAuthorizationConfirmResult)
    review = await svc.get_review_data(
        open_edit.session_id, poll_token=None, identity=_USER_IDENTITY
    )
    assert review.state == "created"
    # The agent asking again still amends its own.
    with pytest.raises(EditOpenError) as again:
        await svc.create_edit_session(
            credential_id=credential_id,
            agent_id=_AGENT_ID,
            identity=_AGENT_IDENTITY,
            request=EditRequest(add=[RuleAdd(_READ_RULE)]),
        )
    assert again.value.session_id == open_edit.session_id


async def _land_grant(
    svc: ConnectSessionService,
    credential_id: str,
    granted: list[str] | None = None,
) -> None:
    """The vendor answers the poll, granting ``granted`` (``read:user repo`` by default)."""
    echo = identity_echo.IdentityEchoResult(display="octo", raw={"login": "octo"})
    with (
        patch.object(
            DeviceAuthorizationHandler,
            "advance",
            new=AsyncMock(return_value=_success(granted or ["read:user", "repo"])),
        ),
        patch.object(identity_echo, "echo_identity", new=AsyncMock(return_value=echo)),
    ):
        await svc.advance_polling_target(credential_id)


async def _paths(ctx: Context, credential_id: str) -> list[str | None]:
    async with ctx.control_db.session() as session:
        rules = await AgentPermissionRuleRepository.list_rules(session, _AGENT_ID, credential_id)
    return [r.path for r in rules if not r.is_system]


async def test_rules_changed_while_a_grant_is_out_are_kept_and_the_rest_reopens(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)
    edit = await svc.create_edit_session(
        credential_id=credential_id,
        agent_id=_AGENT_ID,
        identity=_AGENT_IDENTITY,
        request=EditRequest(add=[RuleAdd(_WRITE_RULE)], add_scopes=["repo"]),
    )
    review = await svc.get_review_data(edit.session_id, poll_token=None, identity=_USER_IDENTITY)
    assert review.edit is not None
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        await svc.confirm_edit(
            edit.session_id,
            poll_token=None,
            identity=_USER_IDENTITY,
            revision_id=review.edit.revision_id,
            permission_rules=list(review.edit.result["rules"]),
            resume=False,
            confirmed_scopes=["read:user", "repo"],
        )
    # While the grant is out, an admin changes the rules.
    other = _READ_RULE | {"path": "/orgs"}
    await svc.create_edit_session(
        credential_id=credential_id,
        agent_id=_AGENT_ID,
        identity=_USER_IDENTITY,
        request=EditRequest(set_rules=[other]),
        apply=True,
    )

    await _land_grant(svc, credential_id)
    # The scopes land; the admin's rules aren't overwritten.
    assert await _token_scope(ctx, credential_id) == "read:user repo"
    assert await _paths(ctx, credential_id) == ["/orgs"]
    # The agent's rule change waits on its review again, on today's rules.
    status = await svc.get_status(
        edit.session_id, poll_token=edit.poll_token, identity=_AGENT_IDENTITY
    )
    assert status.status == "pending"
    again = await svc.get_review_data(edit.session_id, poll_token=None, identity=_USER_IDENTITY)
    assert again.edit is not None and again.state == "created"
    assert again.edit.needs_vendor_consent is False
    assert [r["path"] for r in again.edit.result["rules"]] == ["/orgs", "/repos"]
    # The grant that landed is on the rail, like any applied change.
    applied = await EventService(ctx).list_all(
        EventFilter(event_type=[EventType.CREDENTIAL_PERMISSION_RULE_SET]),
        identity=Identity(sub=_USER_ID, permissions=["events:read"]),
    )
    assert [e.data.get("credential_id") for e in applied.data].count(credential_id) >= 1


async def test_a_cursor_from_another_session_is_refused_not_answered_empty(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    """A cursor names a revision of this session, and only this session.

    One from another decodes cleanly and resolves to nothing, so the page
    comes back empty: a caller following it reads a session with no history,
    which is indistinguishable from one that has none.
    """
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    mine = await svc.create_session(
        vendor_key="testdev", agent_id=_AGENT_ID, identity=_AGENT_IDENTITY
    )
    theirs = await svc.create_session(
        vendor_key="testauth", agent_id=_AGENT_ID, identity=_AGENT_IDENTITY
    )
    foreign = encode_cursor(datetime.now(UTC), await _revision(ctx, theirs.session_id))
    with pytest.raises(InvalidCursorError):
        await svc.list_revisions(
            mine.session_id,
            poll_token=mine.poll_token,
            identity=_AGENT_IDENTITY,
            limit=50,
            cursor=foreign,
        )


async def test_a_rebase_of_a_session_in_its_vendor_step_is_the_documented_409(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    """``:rebase`` takes an open edit, and only before its vendor step.

    Once a confirm has sent the approver to the vendor, the ask is settled and
    the rules are waiting on the grant, so re-resolving it would move what is
    already being written. The route documents that 409 and the vendored
    clients carry it.
    """
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)
    edit = await svc.create_edit_session(
        credential_id=credential_id,
        agent_id=_AGENT_ID,
        identity=_AGENT_IDENTITY,
        request=EditRequest(add=[RuleAdd(_WRITE_RULE)], add_scopes=["repo"]),
    )
    review = await svc.get_review_data(edit.session_id, poll_token=None, identity=_USER_IDENTITY)
    assert review.edit is not None
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        await svc.confirm_edit(
            edit.session_id,
            poll_token=None,
            identity=_USER_IDENTITY,
            revision_id=review.edit.revision_id,
            permission_rules=list(review.edit.result["rules"]),
            resume=False,
            confirmed_scopes=["read:user", "repo"],
        )
    with pytest.raises(SessionClosedError):
        await svc.rebase_session(edit.session_id, poll_token=None, identity=_USER_IDENTITY)


async def test_rules_moving_under_the_landing_write_never_reports_a_change_it_dropped(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    """Whether the rules moved is decided under the lock the write takes.

    Read before the transaction, the answer can change under the write: the
    landing then keeps the rules it finds, records the change as applied and
    deletes the session, so the rule change its approver made is lost with
    nothing left to recover it from. Here the move is injected inside the
    lock, where only the in-transaction answer can see it.
    """
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)
    edit = await svc.create_edit_session(
        credential_id=credential_id,
        agent_id=_AGENT_ID,
        identity=_AGENT_IDENTITY,
        request=EditRequest(add=[RuleAdd(_WRITE_RULE)], add_scopes=["repo"]),
    )
    review = await svc.get_review_data(edit.session_id, poll_token=None, identity=_USER_IDENTITY)
    assert review.edit is not None
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        await svc.confirm_edit(
            edit.session_id,
            poll_token=None,
            identity=_USER_IDENTITY,
            revision_id=review.edit.revision_id,
            permission_rules=list(review.edit.result["rules"]),
            resume=False,
            confirmed_scopes=["read:user", "repo"],
        )
    with patch.object(ConnectSessionService, "_rules_moved_in", new=AsyncMock(return_value=True)):
        await _land_grant(svc, credential_id)

    # The grant is in, the rules are not written, and the ask is back on its
    # review rather than closed as applied.
    assert await _token_scope(ctx, credential_id) == "read:user repo"
    assert await _paths(ctx, credential_id) == ["/repos"]
    again = await svc.get_review_data(edit.session_id, poll_token=None, identity=_USER_IDENTITY)
    assert again.edit is not None and again.state == "created"
    assert again.edit.needs_vendor_consent is False


async def test_a_scopes_only_landing_closes_even_when_the_rules_moved(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    """Nothing is lost when the approver changed no rule, so nothing reopens.

    The other arm of the same decision: the rules are kept, the grant lands,
    and the session closes applied, rather than sending a scopes-only ask
    back for a review with nothing left to decide.
    """
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)
    edit = await svc.create_edit_session(
        credential_id=credential_id,
        agent_id=_AGENT_ID,
        identity=_AGENT_IDENTITY,
        request=EditRequest(add_scopes=["repo"]),
    )
    review = await svc.get_review_data(edit.session_id, poll_token=None, identity=_USER_IDENTITY)
    assert review.edit is not None
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        await svc.confirm_edit(
            edit.session_id,
            poll_token=None,
            identity=_USER_IDENTITY,
            revision_id=review.edit.revision_id,
            permission_rules=list(review.edit.result["rules"]),
            resume=False,
            confirmed_scopes=["read:user", "repo"],
        )
    with patch.object(ConnectSessionService, "_rules_moved_in", new=AsyncMock(return_value=True)):
        await _land_grant(svc, credential_id)

    assert await _token_scope(ctx, credential_id) == "read:user repo"
    status = await svc.get_status(
        edit.session_id, poll_token=edit.poll_token, identity=_AGENT_IDENTITY
    )
    assert status.status == "applied"


async def test_a_refused_apply_leaves_no_open_session_behind(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    """A refusal must not spend the agent's open-session quota.

    Written before the checks that refuse it, each refused request leaves one
    open: a handful of them and the agent can open no further request at
    all.
    """
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)
    # The binding is governed by a shared rule set someone else owns, so a
    # change to it is refused — after the scope check, late in the apply.
    rule_set, _ = await CredentialService(ctx).create_rule_set(
        name=f"quota shared set {uuid.uuid4().hex[:8]}",
        description=None,
        rules=[_READ_RULE],
        identity=Identity(sub=_OTHER_USER_ID, permissions=["credentials:write"]),
    )
    async with ctx.admin_db.transaction() as session:
        await PrerequisiteRepository.set_binding_rule_set(
            session, agent_id=_AGENT_ID, credential_id=credential_id, rule_set_id=rule_set.id
        )

    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        for _ in range(3):
            with pytest.raises(RuleSetConfirmForbiddenError):
                await svc.create_edit_session(
                    credential_id=credential_id,
                    agent_id=_AGENT_ID,
                    identity=_USER_IDENTITY,
                    request=EditRequest(add_scopes=["repo"]),
                    apply=True,
                )
    async with ctx.control_db.session() as session:
        assert await ConnectSessionRepository.count_open(session, agent_ids=[_AGENT_ID]) == 0


async def test_a_widening_apply_that_strips_every_rule_spends_no_quota(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    """The pre-check carries every refusal the widening branch can raise.

    Stripping the rules is default deny, and it is refused while building the
    change the widening branch writes the session for first. A pre-check
    covering only the scope and rule-set refusals leaves this one to refuse
    after the write, with an open session behind it against the agent's quota.
    """
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)

    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        for _ in range(3):
            with pytest.raises(RulesRequiredError):
                await svc.create_edit_session(
                    credential_id=credential_id,
                    agent_id=_AGENT_ID,
                    identity=_USER_IDENTITY,
                    request=EditRequest(add_scopes=["repo"], set_rules=[]),
                    apply=True,
                )
    async with ctx.control_db.session() as session:
        assert await ConnectSessionRepository.count_open(session, agent_ids=[_AGENT_ID]) == 0


async def test_a_rebase_is_for_an_edit_and_an_unknown_scope_is_refused_before_the_session(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    """Two bounds on the apply path and the rebase beside it.

    ``:rebase`` resolves an edit's ask against its binding, so a vendor
    connect — which has no binding to resolve against — is refused on its
    kind. And the pre-check validates the scopes the consent would ask for,
    not only the rule-set authority: refused later, the apply leaves an open
    session against the agent's quota.
    """
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testdev", agent_id=_AGENT_ID, identity=_AGENT_IDENTITY
    )
    with pytest.raises(ConfirmKindMismatchError):
        await svc.rebase_session(created.session_id, poll_token=None, identity=_USER_IDENTITY)
    await svc.cancel_session(
        created.session_id, poll_token=created.poll_token, identity=_AGENT_IDENTITY
    )

    credential_id = await _connected_device_credential(ctx, svc)
    with (
        patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)),
        pytest.raises(ScopeValidationError),
    ):
        await svc.create_edit_session(
            credential_id=credential_id,
            agent_id=_AGENT_ID,
            identity=_USER_IDENTITY,
            request=EditRequest(add_scopes=["not:a:scope"]),
            apply=True,
        )
    async with ctx.control_db.session() as session:
        assert await ConnectSessionRepository.count_open(session, agent_ids=[_AGENT_ID]) == 0


async def test_a_grant_that_moved_under_an_open_edit_reads_as_stale(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    """A confirm must not silently drop a scope the reviewer was never shown.

    The sign-in asks the vendor for the scopes the session holds, so resolved
    against a grant that has moved it would drop whatever widened it since,
    for every agent bound to the credential.
    """
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)
    edit = await svc.create_edit_session(
        credential_id=credential_id,
        agent_id=_AGENT_ID,
        identity=_AGENT_IDENTITY,
        request=EditRequest(add=[RuleAdd(_WRITE_RULE)]),
    )
    review = await svc.get_review_data(edit.session_id, poll_token=None, identity=_USER_IDENTITY)
    assert review.stale is False
    assert review.edit is not None and review.edit.current["granted_scopes"] == ["read:user"]

    # Someone else widens the shared grant while this edit waits.
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        await svc.create_edit_session(
            credential_id=credential_id,
            agent_id=_AGENT_ID,
            identity=_USER_IDENTITY,
            request=EditRequest(add_scopes=["repo"]),
            apply=True,
        )
    await _land_grant(svc, credential_id)

    stale = await svc.get_review_data(edit.session_id, poll_token=None, identity=_USER_IDENTITY)
    assert stale.stale is True
    await svc.rebase_session(edit.session_id, poll_token=None, identity=_USER_IDENTITY)
    current = await svc.get_review_data(edit.session_id, poll_token=None, identity=_USER_IDENTITY)
    assert current.edit is not None
    assert current.edit.current["granted_scopes"] == ["read:user", "repo"]
    assert current.edit.result["scopes"] == ["read:user", "repo"]


async def test_a_session_cancelled_mid_exchange_does_not_keep_the_widened_grant(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    """The grant and the session's state swap commit together.

    Written first, a grant outlived the cancellation: the callback reported
    failure while the wider token stayed on the credential, reaching every
    agent bound to it.
    """
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        edit = await svc.create_edit_session(
            credential_id=credential_id,
            agent_id=_AGENT_ID,
            identity=_USER_IDENTITY,
            request=EditRequest(add_scopes=["repo"]),
            apply=True,
        )

    # The approver gives up while the vendor exchange is in flight: the
    # session ends between the exchange starting and the grant coming back.
    async def cancel_then_succeed(*args: object, **kwargs: object) -> StatusReport:
        await svc.cancel_session(
            edit.session_id, poll_token=edit.poll_token, identity=_USER_IDENTITY
        )
        return _success(["read:user", "repo"])

    echo = identity_echo.IdentityEchoResult(display="octo", raw={"login": "octo"})
    with (
        patch.object(DeviceAuthorizationHandler, "advance", new=cancel_then_succeed),
        patch.object(identity_echo, "echo_identity", new=AsyncMock(return_value=echo)),
    ):
        await svc.advance_polling_session(edit.session_id)

    # The cancellation stands: the credential keeps the grant it had.
    assert await _token_scope(ctx, credential_id) == "read:user"


async def test_scopes_the_vendor_adds_of_its_own_are_not_a_kept_removal(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    """A vendor that appends its own scope (``openid``) hasn't kept a removed one.

    Only a scope the change removes counts, so the wider grant lands.
    """
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        edit = await svc.create_edit_session(
            credential_id=credential_id,
            agent_id=_AGENT_ID,
            identity=_USER_IDENTITY,
            request=EditRequest(add_scopes=["repo"]),
            apply=True,
        )
    await _land_grant(svc, credential_id, ["read:user", "repo", "openid"])

    assert await _token_scope(ctx, credential_id) == "read:user repo openid"
    status = await svc.get_status(
        edit.session_id, poll_token=edit.poll_token, identity=_USER_IDENTITY
    )
    assert (status.status, status.error_code) == ("applied", None)


async def test_an_agent_bound_while_the_grant_is_out_holds_the_wider_token_back(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    """A wider grant reaches every bound agent, so it waits for another review.

    The approver saw who the credential served; an agent bound while the
    vendor sign-in was out was not part of that.
    """
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        edit = await svc.create_edit_session(
            credential_id=credential_id,
            agent_id=_AGENT_ID,
            identity=_USER_IDENTITY,
            request=EditRequest(add_scopes=["repo"]),
            apply=True,
        )
    async with ctx.admin_db.transaction() as session:
        await session.execute(
            text(
                "INSERT INTO agents (id, name, registered_by, owner_id, status) "
                "VALUES ('agnt_late_bound', 'late', :u, :u, 'approved')"
            ),
            {"u": _USER_ID},
        )
        await EffectsRepository.bind_agent_to_credential(
            session,
            agent_id="agnt_late_bound",
            credential_id=credential_id,
            rule_set_id=None,
            created_by=_USER_ID,
        )
    try:
        await _land_grant(svc, credential_id)

        # The credential keeps the grant it had: nothing was widened.
        assert await _token_scope(ctx, credential_id) == "read:user"
        status = await svc.get_status(
            edit.session_id, poll_token=edit.poll_token, identity=_USER_IDENTITY
        )
        assert (status.status, status.error_code) == ("failed", "binding_now_shared")
    finally:
        async with ctx.admin_db.transaction() as session:
            await session.execute(
                text("DELETE FROM agent_credential_bindings WHERE agent_id = 'agnt_late_bound'")
            )
            await session.execute(text("DELETE FROM agents WHERE id = 'agnt_late_bound'"))


async def test_a_grant_holding_a_scope_the_catalog_dropped_is_still_editable(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    """Only what a change adds is validated, at the ask and at the confirm.

    A grant carrying a scope the vendor's catalog no longer offers would
    otherwise open an edit that could never be confirmed.
    """
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)
    # The vendor's last grant carried a scope its catalog doesn't list.
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        await svc.create_edit_session(
            credential_id=credential_id,
            agent_id=_AGENT_ID,
            identity=_USER_IDENTITY,
            request=EditRequest(add_scopes=["repo"]),
            apply=True,
        )
    # It granted one of its own instead, and not the one that was asked for.
    await _land_grant(svc, credential_id, ["read:user", "legacy:thing"])
    assert await _token_scope(ctx, credential_id) == "read:user legacy:thing"

    edit = await svc.create_edit_session(
        credential_id=credential_id,
        agent_id=_AGENT_ID,
        identity=_AGENT_IDENTITY,
        request=EditRequest(add_scopes=["repo"]),
    )
    review = await svc.get_review_data(edit.session_id, poll_token=None, identity=_USER_IDENTITY)
    assert review.edit is not None
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        challenge = await svc.confirm_edit(
            edit.session_id,
            poll_token=None,
            identity=_USER_IDENTITY,
            revision_id=review.edit.revision_id,
            permission_rules=list(review.edit.result["rules"]),
            resume=False,
            confirmed_scopes=review.edit.result["scopes"],
        )
    assert isinstance(challenge, DeviceAuthorizationConfirmResult)


async def test_a_scopes_only_change_lands_beside_rules_changed_meanwhile(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        applied = await svc.create_edit_session(
            credential_id=credential_id,
            agent_id=_AGENT_ID,
            identity=_USER_IDENTITY,
            request=EditRequest(add_scopes=["repo"]),
            apply=True,
        )
    await svc.create_edit_session(
        credential_id=credential_id,
        agent_id=_AGENT_ID,
        identity=_USER_IDENTITY,
        request=EditRequest(set_rules=[_READ_RULE | {"path": "/orgs"}]),
        apply=True,
    )

    await _land_grant(svc, credential_id)
    assert await _token_scope(ctx, credential_id) == "read:user repo"
    assert await _paths(ctx, credential_id) == ["/orgs"]
    status = await svc.get_status(
        applied.session_id, poll_token=applied.poll_token, identity=_USER_IDENTITY
    )
    assert status.status == "applied"


async def test_an_edit_replaces_the_scopes_with_a_fresh_sign_in(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)

    # The agent asks to swap a scope: removing one runs the sign-in too.
    edit = await svc.create_edit_session(
        credential_id=credential_id,
        agent_id=_AGENT_ID,
        identity=_AGENT_IDENTITY,
        request=EditRequest(add_scopes=["repo"], remove_scopes=["read:user"]),
    )
    review = await svc.get_review_data(edit.session_id, poll_token=None, identity=_USER_IDENTITY)
    assert review.edit is not None and review.edit.needs_vendor_consent is True
    assert review.edit.result["scopes"] == ["repo"]
    begin = AsyncMock(return_value=_DEVICE_BEGIN)
    with patch.object(df, "begin_device_authorization", new=begin):
        challenge = await svc.confirm_edit(
            edit.session_id,
            poll_token=None,
            identity=_USER_IDENTITY,
            revision_id=review.edit.revision_id,
            permission_rules=list(review.edit.result["rules"]),
            resume=False,
            confirmed_scopes=review.edit.result["scopes"],
        )
    assert isinstance(challenge, DeviceAuthorizationConfirmResult)
    # The sign-in asks for exactly the new set, not the old one plus it.
    assert begin.await_args is not None and begin.await_args.kwargs["scopes"] == ["repo"]

    echo = identity_echo.IdentityEchoResult(display="octo", raw={"login": "octo"})
    with (
        patch.object(
            DeviceAuthorizationHandler, "advance", new=AsyncMock(return_value=_success(["repo"]))
        ),
        patch.object(identity_echo, "echo_identity", new=AsyncMock(return_value=echo)),
    ):
        await svc.advance_polling_target(credential_id)
    assert await _token_scope(ctx, credential_id) == "repo"
    status = await svc.get_status(
        edit.session_id, poll_token=edit.poll_token, identity=_AGENT_IDENTITY
    )
    assert status.status == "applied"


async def test_a_grant_that_keeps_a_removed_scope_changes_nothing(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        applied = await svc.create_edit_session(
            credential_id=credential_id,
            agent_id=_AGENT_ID,
            identity=_USER_IDENTITY,
            request=EditRequest(set_scopes=["repo"]),
            apply=True,
        )
    # The vendor carries the earlier scope into the new grant.
    await _land_grant(svc, credential_id)

    assert await _token_scope(ctx, credential_id) == "read:user"
    status = await svc.get_status(
        applied.session_id, poll_token=applied.poll_token, identity=_USER_IDENTITY
    )
    assert (status.status, status.error_code) == ("failed", "scopes_not_removed")


async def test_rules_in_a_change_still_land_when_the_vendor_keeps_a_removed_scope(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)
    rules_before = await _paths(ctx, credential_id)
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        applied = await svc.create_edit_session(
            credential_id=credential_id,
            agent_id=_AGENT_ID,
            identity=_USER_IDENTITY,
            request=EditRequest(add=[RuleAdd(_WRITE_RULE)], set_scopes=["repo"]),
            apply=True,
        )
    # The vendor carries the earlier scope into the new grant.
    await _land_grant(svc, credential_id)

    # The rules land; only the scope change is reverted.
    assert await _paths(ctx, credential_id) == [*rules_before, "/repos"]
    assert await _token_scope(ctx, credential_id) == "read:user"
    status = await svc.get_status(
        applied.session_id, poll_token=applied.poll_token, identity=_USER_IDENTITY
    )
    assert (status.status, status.error_code) == ("applied", "scopes_not_removed")


async def test_a_failed_consent_leaves_the_credential_as_it_was(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)
    edit = await svc.create_edit_session(
        credential_id=credential_id,
        agent_id=_AGENT_ID,
        identity=_AGENT_IDENTITY,
        request=EditRequest(add_scopes=["repo"]),
    )
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        await svc.confirm_edit(
            edit.session_id,
            poll_token=None,
            identity=_USER_IDENTITY,
            revision_id=edit.revision_id,
            permission_rules=[_READ_RULE],
            resume=False,
            confirmed_scopes=["read:user", "repo"],
        )
    with patch.object(
        DeviceAuthorizationHandler,
        "advance",
        new=AsyncMock(return_value=StatusReport(kind="failed", error_code="access_denied")),
    ):
        await svc.advance_polling_session(edit.session_id)

    assert await _token_scope(ctx, credential_id) == "read:user"
    async with ctx.control_db.session() as session:
        credential = await CredentialRepository.get_by_id(session, credential_id)
        aux = await session.get(DeviceAuthorizationCredential, credential_id)
        assert await ConnectSessionRepository.get_by_id(session, edit.session_id) is None
    assert credential is not None and credential.state == "connected"
    assert aux is not None and aux.encrypted_device_code is None
    async with ctx.admin_db.session() as session:
        bound = await session.execute(
            select(AgentCredentialBinding).where(
                AgentCredentialBinding.agent_id == _AGENT_ID,
                AgentCredentialBinding.credential_id == credential_id,
            )
        )
    assert bound.scalars().first() is not None


async def test_editing_a_credential_someone_else_owns_is_refused(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)
    async with ctx.admin_db.transaction() as session:
        await session.execute(
            text(
                "INSERT INTO agents (id, name, registered_by, owner_id, status) "
                "VALUES ('agnt_other_bound', 'other', :u, :u, 'approved')"
            ),
            {"u": _USER_ID},
        )
        await EffectsRepository.bind_agent_to_credential(
            session,
            agent_id="agnt_other_bound",
            credential_id=credential_id,
            rule_set_id=None,
            created_by=_USER_ID,
        )
    # The credential belongs to someone else now.
    async with ctx.control_db.transaction() as session:
        await CredentialRepository.set_created_by(session, credential_id, created_by="usr_else")
    edit = await svc.create_edit_session(
        credential_id=credential_id,
        agent_id=_AGENT_ID,
        identity=_AGENT_IDENTITY,
        request=EditRequest(add_scopes=["repo"]),
    )
    review = await svc.get_review_data(edit.session_id, poll_token=None, identity=_USER_IDENTITY)
    assert review.edit is not None
    assert [a.agent_id for a in review.edit.other_bound_agents] == ["agnt_other_bound"]
    # The agent's owner does not own the credential, so the rules and scopes
    # it is bound by are not theirs to change: the same not-found refusal the
    # direct rule write and the direct resume give.
    with pytest.raises(EditBindingNotFoundError):
        await svc.confirm_edit(
            edit.session_id,
            poll_token=None,
            identity=_USER_IDENTITY,
            revision_id=edit.revision_id,
            permission_rules=[_READ_RULE],
            resume=False,
            confirmed_scopes=["read:user", "repo"],
        )
    async with ctx.admin_db.transaction() as session:
        await session.execute(
            text("DELETE FROM agent_credential_bindings WHERE agent_id = 'agnt_other_bound'")
        )
        await session.execute(text("DELETE FROM agents WHERE id = 'agnt_other_bound'"))


async def test_scopes_cannot_be_added_to_a_static_credential(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    ctx = integration_context
    created = await CredentialService(ctx).create(
        CredentialCreate(
            type=CredentialType.BEARER_TOKEN,
            name="static",
            api=APIReference(vendor="test-vendor", name="test-api", version="v1"),
            token="sk-static",
        ),
        identity=_USER_IDENTITY,
    )
    async with ctx.admin_db.transaction() as session:
        await EffectsRepository.bind_agent_to_credential(
            session,
            agent_id=_AGENT_ID,
            credential_id=created.credential_id,
            rule_set_id=None,
            created_by=_USER_ID,
        )
    with pytest.raises(ScopesNotSupportedError):
        await ConnectSessionService(ctx).create_edit_session(
            credential_id=created.credential_id,
            agent_id=_AGENT_ID,
            identity=_AGENT_IDENTITY,
            request=EditRequest(add_scopes=["repo"]),
        )
    addable = await ConnectSessionService(ctx).scope_options(created.credential_id)
    assert (addable.supported, addable.catalog) == (False, None)


async def test_an_edit_adds_only_scopes_the_vendor_offers(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    credential_id = await _connected_device_credential(ctx, svc)

    addable = await svc.scope_options(credential_id)
    assert addable.supported and addable.catalog is not None
    assert "repo" in {scope.name for scope in addable.catalog}

    # Checked when the edit opens and when it's amended, not only at confirm.
    with pytest.raises(ScopeValidationError) as unknown:
        await svc.create_edit_session(
            credential_id=credential_id,
            agent_id=_AGENT_ID,
            identity=_AGENT_IDENTITY,
            request=EditRequest(add_scopes=["repo", "not-a-scope"]),
        )
    assert unknown.value.unknown == ["not-a-scope"]
    edit = await svc.create_edit_session(
        credential_id=credential_id,
        agent_id=_AGENT_ID,
        identity=_AGENT_IDENTITY,
        request=EditRequest(add_scopes=["repo"]),
    )
    with pytest.raises(ScopeValidationError):
        await svc.amend_session(
            edit.session_id,
            identity=_AGENT_IDENTITY,
            amend=SessionAmend(
                fields=frozenset({"scopes"}), scopes=EditRequest(add_scopes=["not-a-scope"])
            ),
        )


class _TokenClient:
    """Vendor token endpoint answering the token exchange."""

    def __init__(self, scope: str) -> None:
        self._response = Response(
            200,
            json={
                "access_token": "at_" + scope.replace(" ", "_"),
                "refresh_token": "rt",
                "expires_in": 3600,
                "scope": scope,
            },
        )

    def handle(self, request: httpx.Request) -> Response:
        return self._response


async def _callback(
    svc: ConnectSessionService, authorize_url: str, *, scope: str, account: str
) -> StatusResult:
    echo = identity_echo.IdentityEchoResult(display=account, raw={"username": account})
    with (
        patch(
            "jentic_one.shared.http.idp_client.build_always_pinned_transport",
            return_value=httpx.MockTransport(_TokenClient(scope).handle),
        ),
        patch.object(identity_echo, "echo_identity", new=AsyncMock(return_value=echo)),
    ):
        return await svc.complete_from_callback(
            raw_state=_state_from_authorize_url(authorize_url),
            code="the-code",
            browser_binding=_BINDING.value,
        )


async def test_an_edit_adding_scopes_lands_with_the_auth_code_grant_of_the_same_account(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    clean_registry_and_bindings: None,
) -> None:
    ctx = integration_context
    ctx.config.vendors.entries["testauth"].scopes.append(
        VendorScopeConfig(name="scope-b", classification="write", default=False)
    )
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testauth", agent_id=_AGENT_ID, identity=_USER_IDENTITY
    )
    confirmed = await svc.confirm(
        created.session_id,
        revision_id=await _revision(ctx, created.session_id),
        poll_token=created.poll_token,
        confirmed_scopes=["scope-a"],
        permission_rules=[_READ_RULE],
        identity=_USER_IDENTITY,
        browser_binding=_BINDING.claim,
    )
    assert isinstance(confirmed, AuthCodeConfirmResult)
    assert (
        await _callback(svc, confirmed.authorize_url, scope="scope-a", account="alice")
    ).status == "connected"
    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, created.session_id)
    assert row is not None
    credential_id = row.credential_id

    async def _edit_and_consent(account: str) -> tuple[Any, StatusResult]:
        edit = await svc.create_edit_session(
            credential_id=credential_id,
            agent_id=_AGENT_ID,
            identity=_AGENT_IDENTITY,
            request=EditRequest(add_scopes=["scope-b"]),
        )
        assert edit.resolved_flow == "authorization_code"
        challenge = await svc.confirm_edit(
            edit.session_id,
            poll_token=None,
            identity=_USER_IDENTITY,
            revision_id=edit.revision_id,
            permission_rules=[_READ_RULE, _WRITE_RULE],
            resume=False,
            confirmed_scopes=["scope-a", "scope-b"],
            browser_binding=_BINDING.claim,
        )
        assert isinstance(challenge, AuthCodeConfirmResult)
        return edit, await _callback(
            svc, challenge.authorize_url, scope="scope-a scope-b", account=account
        )

    # Consenting as another vendor account never swaps whose account it is.
    _, refused = await _edit_and_consent("mallory")
    assert (refused.status, refused.error_code) == ("failed", "account_changed")
    assert await _token_scope(ctx, credential_id) == "scope-a"

    edit, landed = await _edit_and_consent("alice")
    assert landed.status == "applied"
    assert await _token_scope(ctx, credential_id) == "scope-a scope-b"
    async with ctx.control_db.session() as session:
        rules = await AgentPermissionRuleRepository.list_rules(session, _AGENT_ID, credential_id)
    assert [r.methods for r in rules if not r.is_system] == [["GET"], ["POST"]]
    status = await svc.get_status(
        edit.session_id, poll_token=edit.poll_token, identity=_AGENT_IDENTITY
    )
    assert status.status == "applied"


# ---------------------------------------------------------------------------
# WP-07-03: review query budget and bound-agent snapshot
# ---------------------------------------------------------------------------


async def _seed_connected_testdev_credential(
    ctx: Context,
    *,
    name: str,
    scope: str = "read:user",
    bound_agents: list[tuple[str, str]] | tuple[tuple[str, str], ...] = (),
) -> str:
    """Seed one connected OAuth credential for ``testdev`` and bind ``bound_agents``."""
    credential_id = generate_ksuid("cred")
    async with ctx.control_db.transaction() as session:
        session.add(
            Credential(
                id=credential_id,
                type="OAUTH2_DEVICE_CODE",
                provider="device_authorization",
                name=name,
                api_vendor="testdev-example",
                api_name="api-testdev-example",
                catalog_api_id="testdev.example/api.testdev.example",
                created_by=_USER_ID,
                state="connected",
            )
        )
        await session.flush()
        session.add(
            DeviceAuthorizationCredential(
                id=credential_id,
                authorization_endpoint="https://idp.example.com/device/code",
                token_url="https://idp.example.com/token",
                client_id="testdev-public-client",
                granted_scopes=[scope],
                created_by=_USER_ID,
            )
        )
        session.add(
            OAuthToken(
                id=generate_ksuid("otok"),
                credential_id=credential_id,
                encrypted_access_token=await ctx.encryption.encrypt(
                    f"at_{name}", context=oauth_access_token_context(credential_id)
                ),
                encrypted_refresh_token=await ctx.encryption.encrypt(
                    f"rt_{name}", context=oauth_refresh_token_context(credential_id)
                ),
                scope=scope,
                created_by=_USER_ID,
            )
        )
    if bound_agents:
        async with ctx.admin_db.transaction() as session:
            for agent_id, agent_name in bound_agents:
                await session.execute(
                    text(
                        "INSERT INTO agents (id, name, registered_by, owner_id, status) "
                        "VALUES (:id, :name, :u, :u, 'approved') "
                        "ON CONFLICT (id) DO NOTHING"
                    ),
                    {"id": agent_id, "name": agent_name, "u": _USER_ID},
                )
                await EffectsRepository.bind_agent_to_credential(
                    session,
                    agent_id=agent_id,
                    credential_id=credential_id,
                    rule_set_id=None,
                    created_by=_USER_ID,
                )
    return credential_id


async def _cleanup_test_agents(ctx: Context, prefix: str) -> None:
    async with ctx.admin_db.transaction() as session:
        await session.execute(
            text("DELETE FROM agent_credential_bindings WHERE agent_id LIKE :p"),
            {"p": f"{prefix}%"},
        )
        await session.execute(
            text("DELETE FROM agents WHERE id LIKE :p"),
            {"p": f"{prefix}%"},
        )


async def test_review_existing_candidates_query_budget(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    """Review batches candidate token reads and uses the joined agent rows."""
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    other_agents = [
        ("agnt_qbud_1", "alpha"),
        ("agnt_qbud_2", "beta"),
        ("agnt_qbud_3", "gamma"),
    ]
    try:
        cred_ids = [
            await _seed_connected_testdev_credential(
                ctx, name=f"cand-{idx}", bound_agents=other_agents
            )
            for idx in range(3)
        ]
        created = await svc.create_session(
            vendor_key="testdev",
            agent_id=None,
            identity=_USER_IDENTITY,
            requested_scopes=["read:user"],
        )

        control_statements: list[str] = []
        admin_statements: list[str] = []

        def _on_control(*args: object) -> None:
            control_statements.append(str(args[2]))

        def _on_admin(*args: object) -> None:
            admin_statements.append(str(args[2]))

        control_sync = ctx.control_db.engine.sync_engine
        admin_sync = ctx.admin_db.engine.sync_engine
        event.listen(control_sync, "before_cursor_execute", _on_control)
        event.listen(admin_sync, "before_cursor_execute", _on_admin)
        try:
            review = await svc.get_review_data(
                created.session_id,
                poll_token=created.poll_token,
                identity=_USER_IDENTITY,
            )
        finally:
            event.remove(control_sync, "before_cursor_execute", _on_control)
            event.remove(admin_sync, "before_cursor_execute", _on_admin)

        token_reads = [
            s
            for s in control_statements
            if "SELECT oauth_tokens.id, oauth_tokens.credential_id" in s
        ]
        agent_reads = [s for s in admin_statements if "FROM agents WHERE id =" in s]

        assert len(token_reads) <= 1, f"expected <= 1 token reads, got {len(token_reads)}"
        assert len(agent_reads) == 0, f"expected 0 agent reads, got {len(agent_reads)}"

        assert {c.credential_id for c in review.existing_credentials} == set(cred_ids)
        expected_agents = [
            ("agnt_qbud_1", "alpha", _USER_ID, "approved"),
            ("agnt_qbud_2", "beta", _USER_ID, "approved"),
            ("agnt_qbud_3", "gamma", _USER_ID, "approved"),
        ]
        for cand in review.existing_credentials:
            assert cand.other_bound_agents_truncated is False
            assert [
                (a.agent_id, a.name, a.owner_id, a.status) for a in cand.other_bound_agents
            ] == expected_agents
    finally:
        await _cleanup_test_agents(ctx, "agnt_qbud_")


async def test_review_bound_agent_window_unchanged_at_cap(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windowing at ``_BOUND_AGENTS_LIMIT`` keeps the smallest-id agent and ``truncated=True``."""
    monkeypatch.setattr(connect_session_service, "_BOUND_AGENTS_LIMIT", 1)
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    try:
        cred_id = await _seed_connected_testdev_credential(
            ctx,
            name="capped",
            bound_agents=[
                (_AGENT_ID, "scout"),
                ("agnt_qcap_2", "cap-two"),
                ("agnt_qcap_1", "cap-one"),
            ],
        )
        created = await svc.create_session(
            vendor_key="testdev",
            agent_id=_AGENT_ID,
            identity=_USER_IDENTITY,
            requested_scopes=["read:user"],
        )

        admin_statements: list[tuple[str, object]] = []

        def _on_admin(*args: object) -> None:
            admin_statements.append((str(args[2]), args[3]))

        admin_sync = ctx.admin_db.engine.sync_engine
        event.listen(admin_sync, "before_cursor_execute", _on_admin)
        try:
            review = await svc.get_review_data(
                created.session_id,
                poll_token=created.poll_token,
                identity=_USER_IDENTITY,
            )
        finally:
            event.remove(admin_sync, "before_cursor_execute", _on_admin)

        (cand,) = [c for c in review.existing_credentials if c.credential_id == cred_id]
        assert cand.other_bound_agents_truncated is True
        assert [(a.agent_id, a.name, a.owner_id, a.status) for a in cand.other_bound_agents] == [
            ("agnt_qcap_1", "cap-one", _USER_ID, "approved")
        ]
        other_agent_reads = [
            s
            for s, params in admin_statements
            if "FROM agents WHERE id =" in s and "agnt_qcap_" in str(params)
        ]
        assert other_agent_reads == []
    finally:
        await _cleanup_test_agents(ctx, "agnt_qcap_")


async def test_review_deleted_agent_between_reads(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
) -> None:
    """An agent deleted before review is omitted; joined rows need no second read."""
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    try:
        cred_id = await _seed_connected_testdev_credential(
            ctx,
            name="deleted-agent-cand",
            bound_agents=[
                ("agnt_qdel_1", "gone-before-review"),
                ("agnt_qdel_2", "kept-at-join"),
            ],
        )
        # Delete agnt_qdel_1 from agents before review (leaving the FK-less binding row).
        async with ctx.admin_db.transaction() as session:
            await session.execute(text("DELETE FROM agents WHERE id = 'agnt_qdel_1'"))

        created = await svc.create_session(
            vendor_key="testdev",
            agent_id=None,
            identity=_USER_IDENTITY,
            requested_scopes=["read:user"],
        )

        admin_statements: list[str] = []

        def _on_admin(*args: object) -> None:
            admin_statements.append(str(args[2]))

        admin_sync = ctx.admin_db.engine.sync_engine
        event.listen(admin_sync, "before_cursor_execute", _on_admin)
        try:
            review = await svc.get_review_data(
                created.session_id,
                poll_token=created.poll_token,
                identity=_USER_IDENTITY,
            )
        finally:
            event.remove(admin_sync, "before_cursor_execute", _on_admin)

        (cand,) = [c for c in review.existing_credentials if c.credential_id == cred_id]
        # agnt_qdel_1 (deleted before review) is omitted; agnt_qdel_2 comes from the join snapshot.
        assert [(a.agent_id, a.name, a.owner_id, a.status) for a in cand.other_bound_agents] == [
            ("agnt_qdel_2", "kept-at-join", _USER_ID, "approved")
        ]
        assert [s for s in admin_statements if "FROM agents WHERE id =" in s] == []
    finally:
        await _cleanup_test_agents(ctx, "agnt_qdel_")


async def _standalone_device_credential(ctx: Context) -> str:
    async with ctx.control_db.transaction() as session:
        credential = await CredentialRepository.create(
            session,
            type=CredentialType.OAUTH2,
            name="standalone device credential",
            api_vendor="foo",
            api_name="bar",
            api_version="v1",
            provider="device_authorization",
            created_by=_USER_ID,
        )
        await DeviceAuthorizationCredentialRepository.create(
            session,
            credential_id=credential.id,
            client_id="public-client",
            token_url="https://idp.example.com/token",
            authorization_endpoint="https://idp.example.com/device/code",
            requested_scopes=["read"],
            created_by=_USER_ID,
        )
        return credential.id


async def _mark_managed(ctx: Context, credential_id: str) -> None:
    async with ctx.control_db.transaction() as session:
        credential = await CredentialRepository.get_by_id(session, credential_id)
        assert credential is not None
        credential.managed_by_kind = "example_connection"
        credential.managed_by_ref = "conn_1"


async def _begin_device_flow(ctx: Context, credential_id: str) -> None:
    begin = df.BeginResult(
        device_code="device-code-a",
        user_code="CODE-A",
        verification_uri="https://idp.example.com/device",
        verification_uri_complete=None,
        expires_in=900,
        interval=1,
    )
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=begin)):
        challenge = await ConnectService(ctx).begin(
            credential_id, ConnectRequest(scopes=["read"]), identity=_USER_IDENTITY
        )
    assert isinstance(challenge, DeviceAuthorizationChallenge)


async def _device_flow_state(ctx: Context, credential_id: str) -> tuple[bool, str | None]:
    """(a token is stored, the in-flight device code ciphertext)."""
    async with ctx.control_db.session() as session:
        token = await OAuthTokenRepository.get_by_credential(session, credential_id)
        aux = await DeviceAuthorizationCredentialRepository.get_by_credential(
            session, credential_id
        )
    assert aux is not None
    return token is not None, aux.encrypted_device_code


async def test_device_connect_refuses_a_managed_credential(
    integration_context: Context, clean_session_tables: None
) -> None:
    ctx = integration_context
    credential_id = await _standalone_device_credential(ctx)
    await _mark_managed(ctx, credential_id)
    begin = AsyncMock()
    with (
        patch.object(df, "begin_device_authorization", new=begin),
        pytest.raises(CredentialManagedError),
    ):
        await ConnectService(ctx).begin(
            credential_id, ConnectRequest(scopes=["read"]), identity=_USER_IDENTITY
        )
    begin.assert_not_awaited()
    assert await _device_flow_state(ctx, credential_id) == (False, None)


async def test_device_flow_in_flight_on_a_managed_credential_stores_no_grant(
    integration_context: Context, clean_session_tables: None
) -> None:
    """A flow begun before the credential counted as managed is ended unpolled."""
    ctx = integration_context
    credential_id = await _standalone_device_credential(ctx)
    await _begin_device_flow(ctx, credential_id)
    await _mark_managed(ctx, credential_id)

    poll = AsyncMock(
        return_value=df.PollResult(status="success", access_token="grant-a", expires_in=3600)
    )
    with patch.object(df, "poll_device_authorization", new=poll):
        await ConnectSessionService(ctx).advance_polling_credential(credential_id)

    poll.assert_not_awaited()
    assert await _device_flow_state(ctx, credential_id) == (False, None)


async def test_device_finalise_rechecks_the_marker_before_storing_the_grant(
    integration_context: Context, clean_session_tables: None
) -> None:
    """Marked managed while the vendor was polled: the grant is discarded."""
    ctx = integration_context
    credential_id = await _standalone_device_credential(ctx)
    await _begin_device_flow(ctx, credential_id)

    async def poll_then_manage(**_: object) -> df.PollResult:
        await _mark_managed(ctx, credential_id)
        return df.PollResult(status="success", access_token="grant-a", expires_in=3600)

    with patch.object(df, "poll_device_authorization", new=poll_then_manage):
        await ConnectSessionService(ctx).advance_polling_credential(credential_id)

    assert await _device_flow_state(ctx, credential_id) == (False, None)


@pytest.mark.parametrize(
    ("error", "expect_state"),
    [
        (EncryptionAccessDeniedError("denied", backend="test-fake"), None),
        (EncryptionUnavailableError("down", backend="test-fake"), "polling"),
    ],
    ids=["access-denied-ends-the-session", "unavailable-keeps-polling"],
)
async def test_device_poll_backend_error_is_handled_by_the_session(
    integration_context: Context,
    seed_test_vendors: None,
    seed_agent: None,
    clean_session_tables: None,
    error: Exception,
    expect_state: str | None,
) -> None:
    # A backend failure while preparing the token write before a vendor poll:
    # access denied ends the session with its error code (the user sees it);
    # a transient outage leaves the session polling for the next tick.
    ctx = integration_context
    svc = ConnectSessionService(ctx)
    created = await svc.create_session(
        vendor_key="testdev", agent_id=_AGENT_ID, identity=_USER_IDENTITY
    )
    with patch.object(df, "begin_device_authorization", new=AsyncMock(return_value=_DEVICE_BEGIN)):
        await svc.confirm(
            created.session_id,
            revision_id=await _revision(ctx, created.session_id),
            poll_token=created.poll_token,
            confirmed_scopes=["read:user"],
            permission_rules=[_READ_RULE],
            identity=_USER_IDENTITY,
        )

    with patch.object(DeviceAuthorizationHandler, "advance", new=AsyncMock(side_effect=error)):
        await svc.advance_polling_session(created.session_id)

    async with ctx.control_db.session() as session:
        row = await ConnectSessionRepository.get_by_id(session, created.session_id)
        outcome = await ConnectSessionOutcomeRepository.get_by_session_id(
            session, created.session_id
        )
    if expect_state is None:
        assert row is None
        assert outcome is not None
        assert outcome.error_code == "encryption_access_denied"
    else:
        assert row is not None and row.state == expect_state
        assert outcome is None

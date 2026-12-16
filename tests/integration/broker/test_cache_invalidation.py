"""Integration tests for in-process broker cache invalidation (#1837).

Verifies that when ``install_broker_auth`` is wired onto a shared ``Context``,
mutating paths in ``AgentService``, ``AgentAuthService``, ``TokenService``,
``CredentialService`` and ``UserService`` immediately evict the affected entries in:
- ``CachingCredentialDeriver``
- ``AgentRuleEvaluator``
- ``CachedTokenValidator`` (opaque tokens + API keys)
- ``CachedActorStatus`` (JWT path)
with zero wait for the cache TTL.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import delete, select

from jentic_one.admin.core.schema.access_tokens import AccessToken
from jentic_one.admin.core.schema.actor_permission_grants import ActorPermissionGrant
from jentic_one.admin.core.schema.agent_credential_bindings import AgentCredentialBinding
from jentic_one.admin.core.schema.agent_credentials import AgentCredential
from jentic_one.admin.core.schema.agents import Agent
from jentic_one.admin.core.schema.user_permission_grants import UserPermissionGrant
from jentic_one.admin.core.schema.users import User
from jentic_one.admin.repos import UserPermissionGrantRepository, UserRepository
from jentic_one.admin.services.user_service import UserService
from jentic_one.auth.services.agent_auth_service import AgentAuthService
from jentic_one.auth.services.agent_service import AgentService
from jentic_one.auth.services.schemas.agents import AgentCreatePayload
from jentic_one.broker.core.setup import install_broker_auth
from jentic_one.control.core.schema.agent_permission_rules import AgentPermissionRule
from jentic_one.control.core.schema.credentials import Credential
from jentic_one.control.core.schema.token_value_credentials import TokenValueCredential
from jentic_one.control.services.credentials.schemas.credentials import (
    CredentialCreate,
    CredentialUpdate,
)
from jentic_one.control.services.credentials.schemas.provision import APIReference
from jentic_one.control.services.credentials.service import CredentialService
from jentic_one.control.services.integrations.connect_session_service import (
    ConnectSessionService,
)
from jentic_one.control.services.integrations.edits import EditRequest
from jentic_one.shared.auth.errors import TokenValidationError
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.auth.permission_catalog import BROKER_EXECUTE_PERMISSION, ORG_ADMIN
from jentic_one.shared.broker.protocols import RuleVerdict
from jentic_one.shared.config import AppConfig
from jentic_one.shared.context import Context
from jentic_one.shared.db.ids import generate_ksuid
from jentic_one.shared.models.credentials import CredentialType

pytestmark = pytest.mark.integration

_OWNER = Identity(
    sub="usr_cache_inv_owner",
    email="owner@cache-inv.test",
    permissions=[ORG_ADMIN],
)


@pytest.fixture()
async def clean_state(integration_context: Context) -> AsyncGenerator[None, None]:
    async def _clean() -> None:
        async with integration_context.admin_db.session() as session:
            await session.execute(delete(AgentCredentialBinding))
            await session.execute(delete(AgentCredential))
            await session.execute(delete(AccessToken))
            await session.execute(delete(ActorPermissionGrant))
            await session.execute(delete(Agent).where(Agent.owner_id == _OWNER.sub))
            await session.execute(delete(User).where(User.id == _OWNER.sub))
            await session.commit()
        async with integration_context.control_db.session() as session:
            await session.execute(delete(AgentPermissionRule))
            await session.execute(delete(TokenValueCredential))
            await session.execute(delete(Credential))
            await session.commit()

    await _clean()
    async with integration_context.admin_db.session() as session:
        session.add(
            User(
                id=_OWNER.sub,
                email=_OWNER.email,
                first_name="Cache",
                last_name="Owner",
                active=True,
                created_by=_OWNER.sub,
            )
        )
        await session.commit()
    yield
    await _clean()


async def test_unbind_disable_revoke_and_credential_delete_immediately_invalidate_broker_caches(
    integration_context: Context, clean_state: None
) -> None:
    """In a single process, unbind, rule edit, credential deactivate/delete, API-key
    revoke, and agent disable take effect immediately without waiting for the TTL (#1837)."""
    app = FastAPI()
    install_broker_auth(app, integration_context)

    token_validator = app.state.broker_token_validator
    deriver = app.state.broker_credential_deriver
    rule_evaluator = app.state.broker_agent_rule_evaluator

    agent_svc = AgentService(integration_context)
    auth_svc = AgentAuthService(integration_context)
    cred_svc = CredentialService(integration_context)

    agent = await agent_svc.create(
        AgentCreatePayload(
            name="cache-inv-agent",
            permissions=[BROKER_EXECUTE_PERMISSION],
        ),
        identity=_OWNER,
    )
    api_key = await auth_svc.register_api_key(agent.id, identity=_OWNER)

    # 1. Warm the API-key token cache; then revoke the API key -> immediate 401.
    resolved = await token_validator.validate(api_key)
    assert resolved.sub == agent.id

    await auth_svc.revoke_api_key(agent.id, identity=_OWNER)
    with pytest.raises(TokenValidationError):
        await token_validator.validate(api_key)

    # Re-issue a new API key, warm cache, then disable the agent -> immediate 401.
    api_key_2 = await auth_svc.register_api_key(agent.id, identity=_OWNER)
    assert (await token_validator.validate(api_key_2)).sub == agent.id

    await agent_svc.disable(agent.id, identity=_OWNER)
    with pytest.raises(TokenValidationError):
        await token_validator.validate(api_key_2)

    # Re-enable the agent -> immediate recovery (negative cache entry evicted).
    await agent_svc.enable(agent.id, identity=_OWNER)
    assert (await token_validator.validate(api_key_2)).sub == agent.id

    # 2. Create a credential, bind it, and warm the binding deriver + rule evaluator caches.
    cred = await cred_svc.create(
        CredentialCreate(
            type=CredentialType.BEARER_TOKEN,
            name="CacheInvCred",
            api=APIReference(vendor="acme-com", name="widgets", version="v1"),
            token="sk-cache-inv-secret-12345",
        ),
        identity=_OWNER,
    )
    await agent_svc.bind_credential(agent.id, credential_id=cred.credential_id, identity=_OWNER)
    await cred_svc.replace_agent_permissions(
        cred.credential_id,
        agent.id,
        [{"effect": "allow", "methods": ["GET"], "path": "/items", "match_mode": "exact"}],
        identity=_OWNER,
    )

    derived = await deriver.derive_credentials(
        agent_id=agent.id, vendor="acme-com", name="widgets", version="v1"
    )
    assert len(derived.credentials) == 1
    assert derived.credentials[0].credential_id == cred.credential_id

    eval_ok = await rule_evaluator.evaluate(
        agent_id=agent.id,
        credential_id=cred.credential_id,
        rule_set_id=None,
        method="GET",
        path="/items",
        operation_id=None,
    )
    assert eval_ok.verdict == RuleVerdict.ALLOW

    # Replace rules with deny -> rule cache invalidated immediately.
    await cred_svc.replace_agent_permissions(
        cred.credential_id,
        agent.id,
        [{"effect": "deny", "methods": ["GET"], "path": "/items", "match_mode": "exact"}],
        identity=_OWNER,
    )
    eval_denied = await rule_evaluator.evaluate(
        agent_id=agent.id,
        credential_id=cred.credential_id,
        rule_set_id=None,
        method="GET",
        path="/items",
        operation_id=None,
    )
    assert eval_denied.verdict == RuleVerdict.DENY

    # A connect-session edit is the other way rules are written, and it must
    # evict the same cache: an operator narrowing access this way cannot be
    # left serving the old policy until the TTL lapses.
    await ConnectSessionService(integration_context).create_edit_session(
        credential_id=cred.credential_id,
        agent_id=agent.id,
        identity=_OWNER,
        request=EditRequest(
            set_rules=[
                {"effect": "allow", "methods": ["GET"], "path": "/items", "match_mode": "exact"}
            ]
        ),
        apply=True,
    )
    eval_after_edit = await rule_evaluator.evaluate(
        agent_id=agent.id,
        credential_id=cred.credential_id,
        rule_set_id=None,
        method="GET",
        path="/items",
        operation_id=None,
    )
    assert eval_after_edit.verdict == RuleVerdict.ALLOW

    # 3. Suspend (unbind) the binding -> deriver cache invalidated immediately.
    await agent_svc.unbind_credential(
        agent.id, credential_id=cred.credential_id, purge=False, identity=_OWNER
    )
    derived_after_unbind = await deriver.derive_credentials(
        agent_id=agent.id, vendor="acme-com", name="widgets", version="v1"
    )
    assert derived_after_unbind.credentials == ()

    # Resume binding -> deriver cache invalidated immediately.
    await agent_svc.resume_credential(agent.id, credential_id=cred.credential_id, identity=_OWNER)
    derived_after_resume = await deriver.derive_credentials(
        agent_id=agent.id, vendor="acme-com", name="widgets", version="v1"
    )
    assert len(derived_after_resume.credentials) == 1

    # 4. Deactivate credential -> deriver cache invalidated immediately.
    await cred_svc.update(
        cred.credential_id,
        CredentialUpdate(type=CredentialType.BEARER_TOKEN, active=False),
        identity=_OWNER,
    )
    derived_after_deactivate = await deriver.derive_credentials(
        agent_id=agent.id, vendor="acme-com", name="widgets", version="v1"
    )
    assert derived_after_deactivate.credentials == ()

    # Re-activate credential, warm cache, then delete credential -> invalidated immediately.
    await cred_svc.update(
        cred.credential_id,
        CredentialUpdate(type=CredentialType.BEARER_TOKEN, active=True),
        identity=_OWNER,
    )
    assert (
        len(
            (
                await deriver.derive_credentials(
                    agent_id=agent.id, vendor="acme-com", name="widgets", version="v1"
                )
            ).credentials
        )
        == 1
    )
    await cred_svc.delete(cred.credential_id, identity=_OWNER)
    derived_after_delete = await deriver.derive_credentials(
        agent_id=agent.id, vendor="acme-com", name="widgets", version="v1"
    )
    assert derived_after_delete.credentials == ()


_USER_MARKER = "user-cache-inv"
# Far longer than any test run: a verdict that changes is one the lifecycle
# service evicted, never one that expired.
_LONG_TTL_S = 3600.0
_BROKER_JWT_SECRET = "user-cache-inv-broker-jwt-secret-0123456789"  # pragma: allowlist secret


@pytest.fixture()
async def jwt_broker_context(integration_config: AppConfig) -> AsyncGenerator[Context, None]:
    """A ``Context`` whose broker verifies JWTs, so the actor-status cache is wired."""
    broker = integration_config.broker.model_copy(
        update={
            "jwt_secret": SecretStr(_BROKER_JWT_SECRET),
            "resolve_cache_ttl_seconds": _LONG_TTL_S,
        }
    )
    async with Context(integration_config.model_copy(update={"broker": broker})) as ctx:
        yield ctx


@pytest.fixture()
async def user_lifecycle_state(jwt_broker_context: Context) -> AsyncGenerator[None, None]:
    ctx = jwt_broker_context

    async def _clean() -> None:
        user_ids = select(User.id).where(User.created_by == _USER_MARKER)
        async with ctx.admin_db.session() as session:
            agent_ids = select(Agent.id).where(Agent.owner_id.in_(user_ids))
            await session.execute(delete(AccessToken).where(AccessToken.actor_id.in_(user_ids)))
            await session.execute(
                delete(AgentCredential).where(AgentCredential.agent_id.in_(agent_ids))
            )
            await session.execute(
                delete(ActorPermissionGrant).where(ActorPermissionGrant.actor_id.in_(agent_ids))
            )
            await session.execute(delete(Agent).where(Agent.owner_id.in_(user_ids)))
            await session.execute(
                delete(UserPermissionGrant).where(UserPermissionGrant.user_id.in_(user_ids))
            )
            await session.execute(delete(User).where(User.created_by == _USER_MARKER))
            await session.commit()

    await _clean()
    yield
    await _clean()


async def _seed_user(ctx: Context, name: str, *, permissions: set[str] | None = None) -> str:
    async with ctx.admin_db.transaction() as session:
        user = await UserRepository.create(
            session,
            email=f"{name}-{generate_ksuid('x')}@user-cache-inv.test",
            first_name="Cache",
            last_name=name,
            active=True,
            created_by=_USER_MARKER,
        )
        if permissions:
            await UserPermissionGrantRepository.set_permissions(
                session, user.id, permissions=permissions, created_by=_USER_MARKER
            )
        return user.id


async def _issue_user_access_token(ctx: Context, user_id: str) -> str:
    """Store an opaque access token for ``user_id`` and return its plaintext."""
    token = f"at_{secrets.token_urlsafe(32)}"
    async with ctx.admin_db.transaction() as session:
        session.add(
            AccessToken(
                token_hash=hashlib.sha256(token.encode()).hexdigest(),
                actor_id=user_id,
                actor_type="user",
                scopes=["apis:read"],
                token_family_id=generate_ksuid("fam"),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                created_by=_USER_MARKER,
            )
        )
    return token


async def test_user_disable_delete_and_enable_immediately_invalidate_broker_caches(
    jwt_broker_context: Context, user_lifecycle_state: None
) -> None:
    """Disabling, re-enabling and deleting a user reach the broker's cached verdicts
    for the user and the agents it owns without waiting for the TTL (#1959)."""
    ctx = jwt_broker_context
    app = FastAPI()
    install_broker_auth(app, ctx)
    token_validator = app.state.broker_token_validator
    actor_status = app.state.broker_cache_invalidator.actor_status
    assert actor_status is not None

    admin_id = await _seed_user(ctx, "admin", permissions={ORG_ADMIN})
    admin = Identity(sub=admin_id, permissions=[ORG_ADMIN])
    user_id = await _seed_user(ctx, "owner")
    # Created by the owner (who becomes its owner); BROKER_EXECUTE_PERMISSION is
    # in the default agent baseline, so any user may grant it.
    agent = await AgentService(ctx).create(
        AgentCreatePayload(name="user-cache-inv-agent", permissions=[BROKER_EXECUTE_PERMISSION]),
        identity=Identity(sub=user_id),
    )
    api_key = await AgentAuthService(ctx).register_api_key(agent.id, identity=admin)
    user_token = await _issue_user_access_token(ctx, user_id)
    users = UserService(ctx)

    async def assert_live(expected: bool) -> None:
        assert await actor_status.is_active(actor_id=user_id, actor_type="user") is expected
        assert await actor_status.is_active(actor_id=agent.id, actor_type="agent") is expected
        for token, sub in ((user_token, user_id), (api_key, agent.id)):
            if expected:
                assert (await token_validator.validate(token)).sub == sub
            else:
                with pytest.raises(TokenValidationError):
                    await token_validator.validate(token)

    # Warm every cache with a positive verdict.
    await assert_live(True)

    await users.disable(user_id, identity=admin)
    await assert_live(False)

    # Re-enabling evicts the negative verdicts cached while disabled for the
    # user and its owned agents; the user's pre-disable opaque OAuth token stays
    # revoked (swept on disable), while the owned agent's API key resumes.
    await users.enable(user_id, identity=admin)
    assert await actor_status.is_active(actor_id=user_id, actor_type="user") is True
    assert await actor_status.is_active(actor_id=agent.id, actor_type="agent") is True
    assert (await token_validator.validate(api_key)).sub == agent.id
    with pytest.raises(TokenValidationError):
        await token_validator.validate(user_token)
    fresh_user_token = await _issue_user_access_token(ctx, user_id)
    assert (await token_validator.validate(fresh_user_token)).sub == user_id
    user_token = fresh_user_token

    await users.delete(user_id, identity=admin)
    await assert_live(False)

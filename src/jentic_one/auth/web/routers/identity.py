"""Identity router — GET /me endpoint."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from jentic.problem_details import Unauthorized

from jentic_one.admin.services.errors import UserNotFoundError
from jentic_one.admin.services.user_service import UserService
from jentic_one.auth.services.agent_service import AgentService
from jentic_one.auth.services.errors import ActorNotFoundError
from jentic_one.auth.web.deps import get_agent_service, get_user_service
from jentic_one.auth.web.schemas.identity import (
    CredentialBindingEntry,
    MeAgent,
    MeResponse,
    MeUser,
)
from jentic_one.shared.auth.grant_policy import AfterExpiry
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.models import ActorStatus
from jentic_one.shared.web import get_current_identity

router = APIRouter()


@router.get("/me", summary="Get the caller's identity", response_model=MeResponse)
async def get_me(
    request: Request,
    identity: Identity = get_current_identity(allow_expired_password=True),
    user_svc: UserService = Depends(get_user_service),
    agent_svc: AgentService = Depends(get_agent_service),
) -> MeUser | MeAgent:
    """Return the caller's identity and context, discriminated by actor type."""
    sub = identity.sub

    if sub.startswith("usr_"):
        return await _resolve_user(request, identity, user_svc)
    elif sub.startswith("agnt_"):
        return await _resolve_agent(request, identity, agent_svc)
    else:
        raise Unauthorized(
            detail="Unrecognised actor type in token subject",
            instance=request.url.path,
            type="unauthorized",
        )


async def _resolve_user(request: Request, identity: Identity, user_svc: UserService) -> MeUser:
    try:
        user = await user_svc.get_by_id(identity.sub)
    except UserNotFoundError:
        raise Unauthorized(
            detail="User referenced by token no longer exists",
            instance=request.url.path,
            type="unauthorized",
        ) from None
    return MeUser(
        id=user.id,
        name=user.name,
        email=user.email,
        admin="org:admin" in identity.permissions,
        status=ActorStatus.ACTIVE if user.active else ActorStatus.DISABLED,
        permissions=identity.permissions,
        must_change_password=identity.must_change_password,
    )


async def _resolve_agent(request: Request, identity: Identity, agent_svc: AgentService) -> MeAgent:
    try:
        agent = await agent_svc.get_agent(identity.sub, identity=identity)
        credentials = await agent_svc.list_credentials(identity.sub, identity=identity)
        # Read the live grants rather than echoing the token's permissions, so an
        # approved grant shows up here immediately even when the presented token
        # was minted before the grant (#673). `token_permissions` exposes the
        # token's own view so the agent can detect (and act on) the staleness gap.
        granted_permissions = await agent_svc.get_permissions(identity.sub, identity=identity)
    except ActorNotFoundError:
        raise Unauthorized(
            detail="Agent referenced by token no longer exists",
            instance=request.url.path,
            type="unauthorized",
        ) from None
    return MeAgent(
        id=agent.id,
        name=agent.name,
        status=agent.status,
        permissions=granted_permissions,
        token_permissions=identity.permissions,
        parent_agent_id=agent.parent_agent_id,
        approved_by=agent.approved_by,
        credential_bindings=[
            CredentialBindingEntry(
                credential_id=cb.credential_id,
                name=cb.name,
                state=cb.state,
                bound_at=cb.bound_at,
                suspended=cb.suspended,
                suspended_reason=cb.suspended_reason,
                expires_at=cb.expires_at,
                renewal_period=cb.renewal_period,
                expired=cb.expired,
                expired_reason=cb.expired_reason,
                max_idle_period=cb.max_idle_period,
                idle_warning=cb.idle_warning,
                after_expiry=AfterExpiry(cb.after_expiry),
                max_quota=cb.max_quota,
                quota_remaining=cb.quota_remaining,
                idle_expires_at=cb.idle_expires_at,
                last_attempted_use_at=cb.last_attempted_use_at,
                rule_set_id=cb.rule_set_id,
                serves=cb.serves,
            )
            for cb in credentials
        ],
    )

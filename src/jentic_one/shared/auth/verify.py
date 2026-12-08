"""Pure token verification producing an Identity."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

import structlog

from jentic_one.shared.auth.actor_status import (
    SESSION_GENERATION_CLAIM,
    read_agent_status,
    read_user_status,
)
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.auth.owner_status import log_agent_owner_inactive
from jentic_one.shared.auth.tokens import InvalidTokenError, decode_jwt
from jentic_one.shared.db.errors import DatabaseUnavailableError
from jentic_one.shared.models import ActorType

if TYPE_CHECKING:
    # Annotations only: importing Context at runtime closes the cycle
    # shared.context -> shared.events -> admin.repos -> shared.auth -> here.
    from jentic_one.shared.context import Context

logger = structlog.get_logger(__name__)


async def _ensure_user_accepts_token(ctx: Context, user_id: str, generation: int) -> None:
    """Refuse a user token whose ``users`` row is missing, deleted, inactive, or a newer generation.

    One primary-key read — the same per-verdict cost the opaque ``at_`` path
    pays to re-check its actor row (#1136). Deliberately uncached: a login JWT
    stays valid for ``jwt_ttl_seconds``, so the users row is the only thing
    that can end it early, and a disable (or a delete, which also clears
    ``active``) must take effect on the very next request.

    ``generation`` is the token's ``sgen`` claim (absent → ``0``). The row's
    generation moves on at disable, delete, password change/reset and a
    permission edit that narrows the user's effective set, so a token minted
    before any of those stays refused even once the account is active again;
    the bundle a password change returns carries the new value.
    """
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
        logger.warning("jwt_session_generation_invalid", sub=user_id)
        raise InvalidTokenError("Token declares an invalid session generation")
    try:
        status = await read_user_status(ctx.admin_db, user_id)
    except DatabaseUnavailableError:
        logger.warning("jwt_user_status_unavailable", sub=user_id)
        raise
    # Every refusal is the same uniform 401 as any other bad token; the reason
    # is logged server-side so an operator can tell a deleted or forged
    # subject from a disabled user or a revoked session.
    if status is None:
        logger.warning("jwt_user_inactive", sub=user_id, reason="missing")
        raise InvalidTokenError("Token subject is not an active user")
    if status.deleted:
        logger.warning("jwt_user_inactive", sub=user_id, reason="deleted")
        raise InvalidTokenError("Token subject is not an active user")
    if not status.active:
        logger.warning("jwt_user_inactive", sub=user_id, reason="inactive")
        raise InvalidTokenError("Token subject is not an active user")
    if generation != status.session_generation:
        logger.warning("jwt_user_inactive", sub=user_id, reason="revoked")
        raise InvalidTokenError("Token belongs to a revoked login session")


async def _ensure_agent_accepts_token(
    ctx: Context, agent_id: str, parent_actor_id: str | None
) -> None:
    """Refuse an agent token when the agent or its human owner is not active."""
    try:
        status = await read_agent_status(ctx.admin_db, agent_id)
    except DatabaseUnavailableError:
        logger.warning("jwt_agent_status_unavailable", sub=agent_id)
        raise
    if status is None:
        logger.warning("jwt_agent_inactive", sub=agent_id, reason="missing")
        raise InvalidTokenError("Token subject is not an active agent")
    if status.archived:
        logger.warning("jwt_agent_inactive", sub=agent_id, reason="archived")
        raise InvalidTokenError("Token subject is not an active agent")
    if not status.accepts_credentials:
        logger.warning("jwt_agent_inactive", sub=agent_id, reason=status.status)
        raise InvalidTokenError("Token subject is not an active agent")
    if (
        status.owner_id is not None
        and parent_actor_id is not None
        and parent_actor_id != status.owner_id
    ):
        logger.warning(
            "jwt_agent_inactive",
            sub=agent_id,
            reason="owner_mismatch",
            owner_id=status.owner_id,
            parent_actor_id=parent_actor_id,
        )
        raise InvalidTokenError("Token parent_actor_id does not match agent owner")

    owner_id = status.owner_id if status.owner_id is not None else parent_actor_id
    if owner_id is not None:
        try:
            owner_status = await read_user_status(ctx.admin_db, owner_id)
        except DatabaseUnavailableError:
            logger.warning("jwt_agent_status_unavailable", sub=agent_id, owner_id=owner_id)
            raise
        if owner_status is None or not owner_status.accepts_credentials:
            log_agent_owner_inactive(agent_id, owner_id)
            logger.warning(
                "jwt_agent_inactive", sub=agent_id, reason="owner_inactive", owner_id=owner_id
            )
            raise InvalidTokenError("Token subject's owner is not an active user")


def scopes_to_permissions(scopes: Sequence[object]) -> list[str]:
    """Translate OAuth2 scopes carried on a token into internal permissions.

    **The** place where this deployment's OAuth2 wire vocabulary crosses into its
    internal authorization vocabulary. A token minted by this deployment's
    authorization server carries its grant as scopes — in the ``scopes`` claim of a
    JWT, or in the ``access_tokens.scopes`` snapshot behind an opaque token;
    everything downstream of verification — route guards,
    :class:`~jentic_one.shared.auth.identity.Identity`, query scoping — reasons in
    permissions only. Callers: :func:`verify_token` below and
    :class:`jentic_one.broker.repos.token_resolver.InProcessTokenResolver`.

    Two other places depend on the same identity without converting through here:
    :data:`jentic_one.shared.auth.permission_catalog.MCP_TOOL_SCOPES` (an OAuth2
    ceiling defined as a permission baseline) and
    :func:`jentic_one.auth.web.scope_descriptions.scope_to_permission_description`
    (consent copy looked up in the permission catalogue). Changing the translation
    here means revisiting both.

    The translation is identity today: the two formats use the same colon-form
    strings, so a scope *is* a permission name. Keeping it a named function means
    the day they diverge (a scope prefix, an audience qualifier, a coarser wire
    grant) there is exactly one function to change rather than an inlined
    ``list(...)`` to find.
    """
    return [str(s) for s in scopes]


async def resolve_permissions_for_actor(
    ctx: Context,
    actor_type: ActorType,
    actor_id: str,
    parent_actor_id: str | None = None,
) -> list[str]:
    """Resolve native permissions for an actor by type."""
    # NOTE: Moving this to module-level would cause a circular dependency (shared -> admin).
    # A test-arch exception will handle this lazy import until permission
    # resolution is extracted out of the admin surface.
    from jentic_one.admin.services.permission_service import PermissionService

    _ = parent_actor_id
    if actor_type == ActorType.USER:
        svc = PermissionService(ctx)
        view = await svc.get_effective_for_user(actor_id)
        return view.effective

    return []


async def verify_token(token: str, *, secret: str, ctx: Context) -> Identity:
    """Decode and verify a JWT, returning the Identity.

    Fail-closed on the actor type (#862): every JWT we mint carries an
    explicit ``actor_type`` claim, so a validly-signed token without one —
    or with a value we don't recognise — is refused rather than assumed to
    be a USER (the most-privileged interpretation). Raises the same
    ``InvalidTokenError`` as a bad signature; the web layer maps it to 401.

    User tokens re-check the ``users`` row on every verification (#1139): a
    disabled, deleted or missing user, or a token from a revoked login session
    (its ``sgen`` claim behind ``users.session_generation``), is refused with ``InvalidTokenError``
    (uniform 401). Disabling a user therefore ends their outstanding login JWTs
    on the next verification rather than at ``jwt_ttl_seconds``, and
    re-enabling them does not bring those tokens back. A long-lived response
    (the ``/events/stream`` SSE feed) re-verifies its credential while open. An
    admin DB that cannot answer raises ``DatabaseUnavailableError`` (503), not
    a 401 — the caller is not admitted either way.

    When the JWT already embeds ``permissions`` in its claims (e.g. login
    JWTs), those are trusted directly — no permission lookup. For a login JWT
    that is sound because narrowing a user's permissions revokes their login
    sessions (``PermissionService.set_assigned``), so the generation check
    above refuses any token whose embedded set is wider than the user's
    current grants. Otherwise falls back to the database-resolved permission
    path for backwards compatibility.
    """
    claims = decode_jwt(token, secret)
    actor_type_claim = claims.get("actor_type")
    if actor_type_claim is None:
        # The wire response is deliberately uniform with any other bad token
        # (401, no oracle for forgers) — log the real cause so an operator
        # can tell a claim-less token from a bad signature or wrong secret.
        logger.warning("jwt_actor_type_missing", sub=claims.get("sub"))
        raise InvalidTokenError("Token does not declare an actor_type")
    try:
        actor_type = ActorType(actor_type_claim)
    except ValueError as exc:
        # Typed, deliberate rejection instead of relying on the web layer's
        # catch-all to absorb a ValueError from the enum constructor.
        logger.warning(
            "jwt_actor_type_unknown", sub=claims.get("sub"), actor_type=str(actor_type_claim)
        )
        raise InvalidTokenError("Token declares an unknown actor_type") from exc
    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        logger.warning("jwt_subject_invalid", actor_type=actor_type.value)
        raise InvalidTokenError("Token does not declare a valid subject")

    parent_actor_id = claims.get("parent_actor_id")
    if parent_actor_id is not None and (
        not isinstance(parent_actor_id, str) or not parent_actor_id.strip()
    ):
        logger.warning("jwt_parent_actor_invalid", sub=sub, actor_type=actor_type.value)
        raise InvalidTokenError("Token declares an invalid parent_actor_id")

    session_generation: int | None = None
    if actor_type == ActorType.USER:
        sgen_raw = claims.get(SESSION_GENERATION_CLAIM, 0)
        if isinstance(sgen_raw, bool) or not isinstance(sgen_raw, int) or sgen_raw < 0:
            logger.warning("jwt_session_generation_invalid", sub=sub)
            raise InvalidTokenError("Token declares an invalid session generation")
        session_generation = sgen_raw
        await _ensure_user_accepts_token(ctx, sub, session_generation)
    elif actor_type == ActorType.AGENT and ctx.is_db_allowed("admin"):
        await _ensure_agent_accepts_token(ctx, sub, parent_actor_id)

    embedded_permissions = claims.get("permissions")
    if embedded_permissions is not None and isinstance(embedded_permissions, list):
        permissions = [str(p) for p in embedded_permissions]
    else:
        permissions = await resolve_permissions_for_actor(ctx, actor_type, sub, parent_actor_id)

    # A token minted by this deployment's own authorization server carries its
    # grant as OAuth2 scopes; fold them into the permission set the rest of the
    # platform enforces on. Order-preserving dedup so a scope that duplicates a
    # resolved permission does not appear twice on the Identity.
    scopes_raw = claims.get("scopes")
    if isinstance(scopes_raw, list):
        permissions = list(dict.fromkeys(permissions + scopes_to_permissions(scopes_raw)))

    return Identity(
        sub=sub,
        email=claims.get("email", ""),
        permissions=permissions,
        must_change_password=claims.get("must_change_password", False),
        actor_type=actor_type,
        parent_actor_id=parent_actor_id,
        auth_method="jwt",
        session_generation=session_generation,
    )

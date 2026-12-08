"""Credentials router — CRUD + connect flow for credential management."""

from __future__ import annotations

from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, Path, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import Field

from jentic_one.control.core.schema.agent_permission_rules import AgentPermissionRule
from jentic_one.control.core.schema.permission_rule_sets import (
    PermissionRuleSet,
    PermissionRuleSetRule,
)
from jentic_one.control.services.credentials.connect_service import (
    ConnectFlowError,
    ConnectService,
)
from jentic_one.control.services.credentials.errors import (
    CredentialManagedError,
    CredentialNotFoundError,
)
from jentic_one.control.services.credentials.providers.base import (
    NotConnectableError,
    ProviderError,
)
from jentic_one.control.services.credentials.schemas.connect import (
    AuthCodeChallenge,
    ConnectCallback,
    ConnectRequest,
    ConnectState,
)
from jentic_one.control.services.credentials.schemas.credentials import (
    CredentialCreate,
    CredentialRedactedView,
    CredentialUpdate,
)
from jentic_one.control.services.credentials.schemas.provision import APIReference
from jentic_one.control.services.credentials.service import BindingAccess, CredentialService
from jentic_one.control.services.credentials.state import (
    OAUTH_CALLBACK_PATH,
    StateError,
    decode_state,
)
from jentic_one.control.services.integrations.connect_session_service import (
    ConnectSessionService,
    ScopeOptions,
)
from jentic_one.control.web.connect_binding import (
    clear_browser_binding_cookie,
    loopback_alias_redirect,
    mint_browser_binding,
    read_browser_binding_cookie,
    set_browser_binding_cookie,
)
from jentic_one.control.web.deps import (
    get_connect_service,
    get_connect_session_service,
    get_credential_service,
)
from jentic_one.control.web.schemas.credentials import (
    APIReferenceResponse,
    AuthCodeConnectChallengeResponse,
    ConnectChallengeResponse,
    ConnectFlowStatusResponse,
    ConnectRequestBody,
    CredentialAgentListResponse,
    CredentialAgentResponse,
    CredentialCreateRequest,
    CredentialCreateResponse,
    CredentialListResponse,
    CredentialRedactedResponse,
    CredentialUpdateRequest,
    DeviceAuthorizationConnectChallengeResponse,
    ManagedByResponse,
    ProviderDiscoveryEntryResponse,
    ProviderDiscoveryResponse,
    RuleSetAttachRequest,
    RuleSetCreateRequest,
    RuleSetListResponse,
    RuleSetResponse,
    RuleSetSummaryResponse,
    RuleSetUpdateRequest,
)
from jentic_one.control.web.schemas.permission_rules import (
    BindingAccessResponse,
    BindingRuleSetSchema,
    PermissionRuleListResponse,
    PermissionRuleReadSchema,
    PermissionRuleSchema,
    PermissionsPatchRequest,
    PermissionTestRequest,
    PermissionTestResponse,
    ScopeOptionSchema,
)
from jentic_one.shared.auth.grant_policy import AfterExpiry, grant_end_reason, idle_deadline
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.context import Context
from jentic_one.shared.crypto.errors import EncryptionAccessDeniedError, EncryptionBackendError
from jentic_one.shared.models.credentials import CredentialType
from jentic_one.shared.web import get_ctx, get_current_identity
from jentic_one.shared.web import openapi_examples as ex
from jentic_one.shared.web.links import public_base_url
from jentic_one.shared.web.openapi_responses import conflict, not_found, problem, with_responses
from jentic_one.shared.web.static import SPA_MOUNT_PATH

router = APIRouter()

_logger = structlog.get_logger(__name__)


def _connect_callback_url(request: Request, ctx: Context) -> str:
    """The deployment-default OAuth connect callback for this request.

    ``server.public_base_url`` (else the request origin) + the callback path.
    The provider applies its own explicit ``redirect_uri`` override on top;
    derived here because only the web layer sees the request origin.
    """
    return f"{public_base_url(ctx.config, request)}{OAUTH_CALLBACK_PATH}"


def _to_redacted_response(view: CredentialRedactedView) -> CredentialRedactedResponse:
    """Project a service CredentialRedactedView to a web response."""
    api = view.api
    details = view.details
    return CredentialRedactedResponse(
        credential_id=view.credential_id,
        type=view.type,
        name=view.name,
        api=APIReferenceResponse(vendor=api.vendor, name=api.name, version=api.version),
        catalog_api_id=view.catalog_api_id,
        provider=view.provider,
        provider_account_ref=view.provider_account_ref,
        active=view.active,
        created_by=view.created_by,
        created_at=view.created_at,
        updated_at=view.updated_at,
        details=details.model_dump(exclude_none=True) if details else None,
        server_variables=view.server_variables,
        oauth_app_registration_id=view.oauth_app_registration_id,
        oauth_app_registration_name=view.oauth_app_registration_name,
        managed_by=(
            ManagedByResponse(kind=view.managed_by.kind, ref=view.managed_by.ref)
            if view.managed_by is not None
            else None
        ),
    )


# OR-lists ``owner:credentials:read`` for parity with the other credential reads
# (list / get): a delegated agent is minted the owner scope, not the bare one, so
# gating providers on ``credentials:read`` alone would 403 an agent that can
# already read its owner's credentials. Provider discovery returns static config
# metadata (no ``build_access_filters``, nothing owner-scoped), so admitting the
# delegated agent here leaks nothing — it just keeps the credential reads uniform.
@router.get("/credentials/providers", summary="List credential providers")
async def list_providers(
    request: Request,
    identity: Identity = get_current_identity(
        required_permissions=["credentials:read", "owner:credentials:read"]
    ),
    svc: CredentialService = Depends(get_credential_service),
    ctx: Context = Depends(get_ctx),
) -> ProviderDiscoveryResponse:
    """Return discovery metadata for all configured credential providers."""
    default_callback_url = _connect_callback_url(request, ctx)
    entries = svc.list_providers(default_callback_url=default_callback_url)
    return ProviderDiscoveryResponse(
        providers=[
            ProviderDiscoveryEntryResponse(
                id=e.id,
                label=e.label,
                managed=e.managed,
                types=e.types,
                configured=e.configured,
                callback_url=e.callback_url,
            )
            for e in entries
        ]
    )


@router.post("/credentials", status_code=201, summary="Create credential")
async def create_credential(
    body: CredentialCreateRequest,
    identity: Identity = get_current_identity(required_permissions=["credentials:write"]),
    svc: CredentialService = Depends(get_credential_service),
) -> CredentialCreateResponse:
    """Create a new credential. The secret is returned once and never readable again."""
    payload = CredentialCreate(
        type=CredentialType(body.type),
        name=body.name,
        api=APIReference(
            vendor=body.api.vendor,
            name=body.api.name,
            version=body.api.version,
        ),
        catalog_api_id=body.api.catalog_api_id,
        provider=body.provider,
        server_variables=body.server_variables,
        token=getattr(body, "token", None),
        key=getattr(body, "key", None),
        location=getattr(body, "location", None),
        field_name=getattr(body, "field_name", None),
        username=getattr(body, "username", None),
        password=getattr(body, "password", None),
        grant_type=getattr(body, "grant_type", None),
        token_url=getattr(body, "token_url", None),
        authorize_url=getattr(body, "authorize_url", None),
        client_id=getattr(body, "client_id", None),
        client_secret=getattr(body, "client_secret", None),
        scopes=getattr(body, "scopes", None),
        access_key_id=getattr(body, "access_key_id", None),
        secret_access_key=getattr(body, "secret_access_key", None),
        session_token=getattr(body, "session_token", None),
        aws_region=getattr(body, "aws_region", None),
        aws_service=getattr(body, "aws_service", None),
    )
    result = await svc.create(payload, identity=identity)

    redacted_api = APIReferenceResponse(
        vendor=result.api.vendor, name=result.api.name, version=result.api.version
    )
    redacted = CredentialRedactedResponse(
        credential_id=result.credential_id,
        type=result.type,
        name=result.name,
        api=redacted_api,
        catalog_api_id=result.catalog_api_id,
        provider=result.provider,
        active=result.active,
        created_by=result.created_by,
        created_at=result.created_at,
        server_variables=result.server_variables,
    )
    return CredentialCreateResponse(
        credential=redacted,
        secret=result.secret.model_dump(),
        warnings=result.warnings,
    )


@router.get("/credentials", summary="List credentials")
async def list_credentials(
    identity: Identity = get_current_identity(
        required_permissions=["credentials:read", "owner:credentials:read"]
    ),
    svc: CredentialService = Depends(get_credential_service),
    cursor: str | None = Query(
        default=None,
        description="Opaque cursor from a previous page's next_cursor; omit for the first page.",
        openapi_examples=ex.example(ex.CURSOR),
    ),
    limit: int = Query(
        default=50,
        ge=1,
        le=200,
        description="Maximum number of credentials to return (1-200, default 50).",
        openapi_examples=ex.example(25),
    ),
    vendor: str | None = Query(
        default=None,
        description="Filter to credentials for this API vendor (exact match).",
        openapi_examples=ex.example(ex.API_VENDOR),
    ),
) -> CredentialListResponse:
    """List credentials with cursor-based pagination."""
    page = await svc.list_all(cursor=cursor, limit=limit, vendor=vendor, identity=identity)
    return CredentialListResponse(
        data=[_to_redacted_response(v) for v in page.data],
        has_more=page.has_more,
        next_cursor=page.next_cursor,
    )


# The OAuth popup the SPA opened lands back here after the IdP round-trip.
# Rather than render product UI from the API (the backend has no business
# emitting HTML, and any inline copy would be served as the API's content
# type), we 302-redirect the popup to a tiny public SPA route that owns the
# user-facing "you can close this" experience and runs window.close().
#
# Only the status and an optional fixed recovery action travel in the URL.
# The parent reads the authoritative outcome from the API.
#
# Served same-origin in every deploy mode (the SPA bundle is mounted under
# ``SPA_MOUNT_PATH``, see shared/web/static.py), so a root-absolute path reaches
# the SPA without knowing the host. The ``/app`` prefix is owned by
# ``SPA_MOUNT_PATH`` (the backend's single source, mirroring the UI's router
# basename) — derived here, never hand-written, so the two can't drift. Kept in
# lockstep with the public route registered in ui/src/App.tsx (which, under
# React Router ``basename="/app"``, declares it as ``/oauth/connected`` relative
# to the basename = ``/app/oauth/connected``).
_CONNECT_RETURN_PATH = f"{SPA_MOUNT_PATH}/oauth/connected"


def _oauth_callback_success() -> RedirectResponse:
    # 303 See Other: force the popup to GET the SPA return route regardless of
    # how it arrived, and avoid any body on the API origin.
    return RedirectResponse(f"{_CONNECT_RETURN_PATH}?status=ok", status_code=303)


def _oauth_encryption_error(exc: EncryptionBackendError) -> RedirectResponse:
    # Only bounded, public recovery actions may appear in browser history.
    recovery = "contact_operator" if isinstance(exc, EncryptionAccessDeniedError) else "try_later"
    return RedirectResponse(
        f"{_CONNECT_RETURN_PATH}?status=error&recovery={recovery}", status_code=303
    )


def _oauth_callback_error() -> RedirectResponse:
    return RedirectResponse(f"{_CONNECT_RETURN_PATH}?status=error", status_code=303)


@router.get(OAUTH_CALLBACK_PATH, summary="OAuth connect callback", include_in_schema=False)
async def oauth_callback(
    request: Request,
    code: str | None = Query(
        default=None,
        description="Authorization code issued by the identity provider.",
        openapi_examples=ex.example(ex.AUTHORIZATION_CODE),
    ),
    state: str | None = Query(
        default=None,
        description="Signed state value issued when the connect flow began.",
        openapi_examples=ex.example(ex.OAUTH_STATE),
    ),
    error: str | None = Query(
        default=None,
        description="OAuth error code from the identity provider when authorization failed.",
        openapi_examples=ex.example("access_denied"),
    ),
    account_id: str | None = Query(
        default=None,
        description="Connected account identifier returned by hosted connect providers.",
    ),
    ctx: Context = Depends(get_ctx),
    svc: ConnectService = Depends(get_connect_service),
    session_svc: ConnectSessionService = Depends(get_connect_session_service),
) -> Response:
    """Handle the OAuth callback from the IdP.

    This endpoint carries no platform credential — it receives redirects
    from external IdPs. It is bound instead by the signed, time-limited
    state JWT, which ties the callback to a specific credential and caller,
    and by the browser-binding cookie set on the browser that started the
    flow (``control/web/connect_binding.py``): a callback without the
    matching cookie changes nothing and leaves the flow open.

    Redirects the popup the SPA opened to a public SPA route
    (``/app/oauth/connected``) that owns the user-facing "you can close this"
    experience and self-closes. Two variants, distinguished only by a coarse
    ``status`` query param:

      * Success: ``?status=ok``.
      * Failure: ``?status=error`` — no protocol or provider detail is
        exposed in the redirect URL.

    The parent SPA still learns the real outcome by polling
    ``GET /credentials/{id}`` — never from this redirect. The actual cause
    (missing state, connect failure, provider error, etc.) is recorded via
    structured logging for operators.
    """
    if not state:
        # Almost certainly someone hand-typed/probed the URL (the IdP always
        # echoes state). Don't go through the service — there's nothing to
        # complete.
        _logger.warning(
            "oauth_callback.missing_state",
            has_code=bool(code),
            has_error=bool(error),
            error=error,
        )
        return _oauth_callback_error()

    # Peek the state (signature + TTL only) to route the callback and find
    # its browser-binding cookie. The ``sid`` claim is set by
    # ``AuthCodeFlowHandler.begin`` — its presence routes completion to
    # ``ConnectSessionService.complete_from_callback`` instead of the
    # standalone-credential path. One URL, two consumers; whichever service
    # we dispatch to re-verifies the state, checks the binding cookie and
    # consumes the one-shot nonce, so the peek is never a bypass.
    state_secret = ctx.config.credentials.connect.state_secret.get_secret_value()
    peeked: ConnectState | None
    try:
        peeked = decode_state(state_secret, state)
    except StateError:
        # Fall through to the standalone path — it'll re-verify + surface
        # the canonical error.
        peeked = None

    alias = loopback_alias_redirect(request, peeked)
    if alias is not None:
        # Local deploy reached on the other loopback alias: the binding
        # cookie lives on the host the browser started on, so hop there.
        return RedirectResponse(alias, status_code=303)

    binding = read_browser_binding_cookie(request, ctx, peeked)
    response = await _complete_oauth_callback(
        raw_state=state,
        session_id=peeked.session_id if peeked is not None else None,
        code=code,
        account_id=account_id,
        error=error,
        binding=binding,
        svc=svc,
        session_svc=session_svc,
    )
    # One attempt per binding: cleared on success and on every refusal. A
    # refused callback leaves the flow itself live (nothing is consumed), so
    # the initiator can still finish it from the browser holding the cookie.
    clear_browser_binding_cookie(response, request, ctx, peeked)
    return response


async def _complete_oauth_callback(
    *,
    raw_state: str,
    session_id: str | None,
    code: str | None,
    account_id: str | None = None,
    error: str | None,
    binding: str | None,
    svc: ConnectService,
    session_svc: ConnectSessionService,
) -> RedirectResponse:
    """Dispatch a verified-shape callback to its service; map the outcome to a redirect."""
    if session_id is not None:
        if error or not code:
            # Pass the raw state so the error branch runs the same
            # ``consume_callback_state`` prologue (signature verify, binding
            # check, one-shot nonce consume) as the success branch — a
            # replayed callback URL carrying ``error=access_denied`` must not
            # be able to terminate (and cascade-delete) a session that
            # already connected.
            try:
                await session_svc.mark_terminal_from_callback(
                    raw_state=raw_state,
                    error=error or "no_code_returned",
                    browser_binding=binding,
                )
            except StateError as exc:
                _logger.warning(
                    "oauth_callback.connect_session.state_invalid",
                    session_id=session_id,
                    error=str(exc),
                    error_type=type(exc).__name__,
                )
            except Exception as exc:
                _logger.warning(
                    "oauth_callback.connect_session_error",
                    session_id=session_id,
                    error=str(exc),
                )
            return _oauth_callback_error()
        try:
            # Pass the raw state so ``complete_from_callback`` runs the
            # shared ``consume_callback_state`` prologue — never trust the
            # sid peeked above as a bypass around replay protection.
            result = await session_svc.complete_from_callback(
                raw_state=raw_state, code=code, browser_binding=binding
            )
        except EncryptionBackendError as exc:
            return _oauth_encryption_error(exc)
        except StateError as exc:
            _logger.warning(
                "oauth_callback.connect_session.state_invalid",
                session_id=session_id,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            return _oauth_callback_error()
        except Exception as exc:
            _logger.warning(
                "oauth_callback.connect_session_error", session_id=session_id, error=str(exc)
            )
            return _oauth_callback_error()
        if result.status != "connected":
            # The exchange failed or the session ended meanwhile.
            _logger.warning(
                "oauth_callback.connect_session.not_connected",
                session_id=session_id,
                status=result.status,
                error_code=result.error_code,
            )
            return _oauth_callback_error()
        _logger.info("oauth_callback.connect_session.connected", session_id=session_id)
        return _oauth_callback_success()

    callback = ConnectCallback(code=code, account_id=account_id, error=error)

    try:
        credential_id = await svc.complete(raw_state, callback, browser_binding=binding)
    except EncryptionBackendError as exc:
        return _oauth_encryption_error(exc)
    except ConnectFlowError as exc:
        # ``error_type`` names the underlying cause (e.g.
        # ``StateBrowserMismatchError`` for a callback from another browser),
        # as the session branch logs it, so refusals alert the same way.
        cause = exc.__cause__ if exc.__cause__ is not None else exc
        _logger.warning(
            "oauth_callback.connect_flow_error",
            error=str(exc),
            error_type=type(cause).__name__,
            callback_error=error,
        )
        return _oauth_callback_error()
    except CredentialNotFoundError:
        _logger.warning("oauth_callback.credential_not_found")
        return _oauth_callback_error()
    except CredentialManagedError:
        _logger.warning("oauth_callback.credential_managed")
        return _oauth_callback_error()
    except ProviderError as exc:
        _logger.warning("oauth_callback.provider_error", error=str(exc))
        return _oauth_callback_error()

    _logger.info("oauth_callback.connected", credential_id=credential_id)
    return _oauth_callback_success()


@router.get("/credentials/{credential_id}", summary="Get credential", responses=not_found())
async def get_credential(
    credential_id: Annotated[
        str,
        Path(description="ID of the credential.", openapi_examples=ex.example(ex.CREDENTIAL_ID)),
    ],
    identity: Identity = get_current_identity(
        required_permissions=["credentials:read", "owner:credentials:read"]
    ),
    svc: CredentialService = Depends(get_credential_service),
) -> CredentialRedactedResponse:
    """Get a single credential with redacted secrets."""
    view = await svc.get(credential_id, identity=identity)
    return _to_redacted_response(view)


@router.get(
    "/credentials/{credential_id}/agents",
    summary="List agents bound to credential",
    responses=not_found(),
)
async def list_credential_agents(
    credential_id: Annotated[
        str,
        Path(description="ID of the credential.", openapi_examples=ex.example(ex.CREDENTIAL_ID)),
    ],
    identity: Identity = get_current_identity(
        required_permissions=["credentials:read", "owner:credentials:read"]
    ),
    svc: CredentialService = Depends(get_credential_service),
    cursor: str | None = Query(
        default=None,
        description="Opaque cursor from a previous page's next_cursor; omit for the first page.",
        openapi_examples=ex.example(ex.CURSOR),
    ),
    limit: int = Query(
        default=50,
        ge=1,
        le=200,
        description="Maximum number of agents to return (1-200, default 50).",
        openapi_examples=ex.example(25),
    ),
) -> CredentialAgentListResponse:
    """List agents directly bound to a credential with cursor-based pagination.

    The reverse lookup for the credential-detail "Agents" view: every agent
    whose direct binding points at this credential, filtered to the agents
    the caller may see.
    Suspended bindings are included with their flag set and, when known, the
    reason (`api_deleted` when the credential's API was deleted).
    Expired bindings are included too, with `expires_at` and `expired` set.
    Each row carries `last_attempted_use_at`: when that agent last attempted a
    call through this credential (null if never), and `renewal_period`: what
    `:renew` would grant.
    """
    data, has_more, next_cursor = await svc.list_agents(
        credential_id, cursor=cursor, limit=limit, identity=identity
    )
    return CredentialAgentListResponse(
        data=[
            CredentialAgentResponse(
                agent_id=row.agent_id,
                agent_name=row.agent_name,
                owner_id=row.agent_owner_id,
                status=row.agent_status,
                bound_at=row.bound_at,
                suspended=row.suspended,
                suspended_reason=row.suspended_reason,
                rule_set_id=row.rule_set_id,
                expires_at=row.expires_at,
                renewal_period=row.renewal_period,
                expired=(reason := grant_end_reason(row.policy())) is not None,
                expired_reason=reason,
                max_idle_period=row.max_idle_period,
                idle_expires_at=idle_deadline(row.policy()),
                idle_warning=row.idle_warning,
                after_expiry=AfterExpiry(row.after_expiry),
                max_quota=row.max_quota,
                quota_remaining=row.quota_remaining,
                last_attempted_use_at=row.last_attempted_use_at,
            )
            for row in data
        ],
        has_more=has_more,
        next_cursor=next_cursor,
    )


# --- Per-binding permission rules (theme 5 phase 1) ---


def _to_permission_rule(
    rule: AgentPermissionRule | PermissionRuleSetRule,
) -> PermissionRuleReadSchema:
    return PermissionRuleReadSchema.model_validate(
        {
            "id": rule.id,
            "effect": rule.effect,
            "methods": rule.methods,
            "path": rule.path,
            "match_mode": rule.match_mode,
            "operations": rule.operations,
            "_system": rule.is_system,
            "_comment": rule.comment,
        }
    )


def binding_access_response(
    access: BindingAccess, scopes: ScopeOptions | None = None
) -> BindingAccessResponse:
    """Project a binding's access onto the wire shape (shared with the MCP mount)."""
    rule_set = None
    if access.rule_set is not None:
        rule_set = BindingRuleSetSchema(
            id=access.rule_set.id,
            name=access.rule_set.name,
            curated=access.rule_set.curated,
            rules=[_to_permission_rule(r) for r in access.rule_set_rules],
        )
    return BindingAccessResponse(
        data=[_to_permission_rule(r) for r in access.rules],
        rule_set=rule_set,
        granted_scopes=access.granted_scopes,
        suspended=access.suspended,
        expires_at=access.expires_at,
        expired=(access_reason := grant_end_reason(access.policy)) is not None,
        expired_reason=access_reason,
        scopes_editable=scopes.supported if scopes is not None else False,
        scope_catalog=(
            [
                ScopeOptionSchema(
                    name=scope.name,
                    classification=scope.classification,
                    description=scope.description,
                )
                for scope in scopes.catalog
            ]
            if scopes is not None and scopes.catalog is not None
            else None
        ),
    )


@router.get(
    "/credentials/{credential_id}/agents/{agent_id}/permissions",
    operation_id="listAgentCredentialPermissions",
    summary="List binding permission rules",
    responses=not_found(),
)
async def list_agent_permissions(
    credential_id: Annotated[
        str,
        Path(description="ID of the credential.", openapi_examples=ex.example(ex.CREDENTIAL_ID)),
    ],
    agent_id: Annotated[
        str,
        Path(
            description="ID of the agent bound to the credential.",
            openapi_examples=ex.example(ex.AGENT_ID),
        ),
    ],
    identity: Identity = get_current_identity(
        required_permissions=["credentials:read", "owner:credentials:read"]
    ),
    svc: CredentialService = Depends(get_credential_service),
    sessions: ConnectSessionService = Depends(get_connect_session_service),
) -> BindingAccessResponse:
    """List the ordered PBAC rules for a direct `(agent, credential)` binding.

    Also returns the rest of what the binding grants: the shared rule set it
    points at (whose rules apply instead of `data`), the credential's granted
    OAuth scopes and the ones an edit can add, and whether the binding is
    suspended. The bound agent can read its own binding.
    """
    access = await svc.get_binding_access(credential_id, agent_id, identity=identity)
    return binding_access_response(access, await sessions.scope_options(credential_id))


@router.put(
    "/credentials/{credential_id}/agents/{agent_id}/permissions",
    operation_id="replaceAgentCredentialPermissions",
    summary="Replace binding permission rules",
    responses=not_found(),
)
async def replace_agent_permissions(
    credential_id: Annotated[
        str,
        Path(description="ID of the credential.", openapi_examples=ex.example(ex.CREDENTIAL_ID)),
    ],
    agent_id: Annotated[
        str,
        Path(
            description="ID of the agent bound to the credential.",
            openapi_examples=ex.example(ex.AGENT_ID),
        ),
    ],
    body: Annotated[list[PermissionRuleSchema], Field(max_length=100)],
    identity: Identity = get_current_identity(required_permissions=["credentials:write"]),
    svc: CredentialService = Depends(get_credential_service),
) -> PermissionRuleListResponse:
    """Replace the full set of permission rules for a binding (idempotent PUT)."""
    rules_data = [r.model_dump(exclude_none=True) for r in body]
    rules = await svc.replace_agent_permissions(
        credential_id, agent_id, rules_data, identity=identity
    )
    return PermissionRuleListResponse(data=[_to_permission_rule(r) for r in rules])


@router.patch(
    "/credentials/{credential_id}/agents/{agent_id}/permissions",
    operation_id="patchAgentCredentialPermissions",
    summary="Patch binding permission rules",
    responses=not_found(),
)
async def patch_agent_permissions(
    credential_id: Annotated[
        str,
        Path(description="ID of the credential.", openapi_examples=ex.example(ex.CREDENTIAL_ID)),
    ],
    agent_id: Annotated[
        str,
        Path(
            description="ID of the agent bound to the credential.",
            openapi_examples=ex.example(ex.AGENT_ID),
        ),
    ],
    body: PermissionsPatchRequest,
    identity: Identity = get_current_identity(required_permissions=["credentials:write"]),
    svc: CredentialService = Depends(get_credential_service),
) -> PermissionRuleListResponse:
    """Additively add and/or remove permission rules on a binding."""
    add_data = None
    if body.add:
        add_data = [r.model_dump(exclude_none=True) for r in body.add]
    rules = await svc.patch_agent_permissions(
        credential_id, agent_id, identity=identity, add=add_data, remove=body.remove
    )
    return PermissionRuleListResponse(data=[_to_permission_rule(r) for r in rules])


@router.post(
    "/credentials/{credential_id}/agents/{agent_id}/permissions:test",
    operation_id="testAgentCredentialPermissions",
    summary="Dry-run permission evaluation",
    responses=not_found(),
)
async def test_agent_permissions(
    credential_id: Annotated[
        str,
        Path(description="ID of the credential.", openapi_examples=ex.example(ex.CREDENTIAL_ID)),
    ],
    agent_id: Annotated[
        str,
        Path(
            description="ID of the agent bound to the credential.",
            openapi_examples=ex.example(ex.AGENT_ID),
        ),
    ],
    body: PermissionTestRequest,
    identity: Identity = get_current_identity(
        required_permissions=["credentials:read", "owner:credentials:read"]
    ),
    svc: CredentialService = Depends(get_credential_service),
) -> PermissionTestResponse:
    """Answer "what would the broker do for this request?" without calling upstream.

    Unlike the toolkit `:test` there is **no vendor pooling**: the direct
    binding's rules are one ordered first-match-wins list, so the result is
    exactly this binding's policy. Default-deny when nothing matches.
    """
    result = await svc.test_agent_permissions(
        credential_id,
        agent_id,
        method=body.method,
        path=body.path,
        operation_id=body.operation_id,
        identity=identity,
    )
    return PermissionTestResponse(
        allowed=result.allowed,
        matched=result.matched,
        effect=result.effect,
        rule_index=result.rule_index,
        credential_id=result.credential_id,
        is_system=result.is_system,
    )


# --- Shared permission rule sets (theme 5 phase 1, Q-04) ---


@router.put(
    "/credentials/{credential_id}/agents/{agent_id}/rule-set",
    operation_id="attachAgentCredentialRuleSet",
    status_code=204,
    summary="Attach rule set to binding",
    responses=not_found(),
)
async def attach_agent_rule_set(
    credential_id: Annotated[
        str,
        Path(description="ID of the credential.", openapi_examples=ex.example(ex.CREDENTIAL_ID)),
    ],
    agent_id: Annotated[
        str,
        Path(
            description="ID of the agent bound to the credential.",
            openapi_examples=ex.example(ex.AGENT_ID),
        ),
    ],
    body: RuleSetAttachRequest,
    identity: Identity = get_current_identity(required_permissions=["credentials:write"]),
    svc: CredentialService = Depends(get_credential_service),
) -> Response:
    """Point the binding at a shared rule set (idempotent PUT).

    While attached, the set's ordered list is the binding's effective policy
    and its inline rules are dormant — `permissions:test` evaluates the set.
    The set must exist (404 `rule_set_not_found`). The caller must be the
    set's creator or an org admin, unless the set is curated (created by an
    org admin), which any caller who may write the binding's rules can
    attach; otherwise 403 `rule_set_attach_denied`. Re-attaching the set the
    binding already points at is a no-op.
    """
    await svc.attach_binding_rule_set(credential_id, agent_id, body.rule_set_id, identity=identity)
    return Response(status_code=204)


@router.delete(
    "/credentials/{credential_id}/agents/{agent_id}/rule-set",
    operation_id="detachAgentCredentialRuleSet",
    status_code=204,
    summary="Detach rule set from binding",
    responses=not_found(),
)
async def detach_agent_rule_set(
    credential_id: Annotated[
        str,
        Path(description="ID of the credential.", openapi_examples=ex.example(ex.CREDENTIAL_ID)),
    ],
    agent_id: Annotated[
        str,
        Path(
            description="ID of the agent bound to the credential.",
            openapi_examples=ex.example(ex.AGENT_ID),
        ),
    ],
    identity: Identity = get_current_identity(required_permissions=["credentials:write"]),
    svc: CredentialService = Depends(get_credential_service),
) -> Response:
    """Detach the binding's shared rule set — its inline rules apply again.

    Idempotent: detaching a binding already on inline rules is a no-op 204.
    """
    await svc.detach_binding_rule_set(credential_id, agent_id, identity=identity)
    return Response(status_code=204)


def _to_rule_set_response(
    rule_set: PermissionRuleSet, rules: list[PermissionRuleSetRule], binding_count: int
) -> RuleSetResponse:
    return RuleSetResponse(
        rule_set_id=rule_set.id,
        name=rule_set.name,
        description=rule_set.description,
        rules=[_to_permission_rule(r) for r in rules],
        binding_count=binding_count,
        curated=rule_set.curated,
        created_by=rule_set.created_by,
        created_at=rule_set.created_at,
    )


@router.get(
    "/permission-rule-sets",
    operation_id="listPermissionRuleSets",
    summary="List permission rule sets",
)
async def list_rule_sets(
    identity: Identity = get_current_identity(
        required_permissions=["credentials:read", "owner:credentials:read"]
    ),
    svc: CredentialService = Depends(get_credential_service),
    cursor: str | None = Query(
        default=None,
        description="Opaque cursor from a previous page's next_cursor; omit for the first page.",
        openapi_examples=ex.example(ex.CURSOR),
    ),
    limit: int = Query(
        default=50,
        ge=1,
        le=200,
        description="Maximum number of rule sets to return (1-200, default 50).",
        openapi_examples=ex.example(25),
    ),
) -> RuleSetListResponse:
    """List shared rule sets with per-set rule counts (cursor-paginated)."""
    data, has_more, next_cursor = await svc.list_rule_sets(
        cursor=cursor, limit=limit, identity=identity
    )
    return RuleSetListResponse(
        data=[
            RuleSetSummaryResponse(
                rule_set_id=rs.id,
                name=rs.name,
                description=rs.description,
                rule_count=count,
                curated=rs.curated,
                created_by=rs.created_by,
                created_at=rs.created_at,
            )
            for rs, count in data
        ],
        has_more=has_more,
        next_cursor=next_cursor,
    )


@router.post(
    "/permission-rule-sets",
    operation_id="createPermissionRuleSet",
    status_code=201,
    summary="Create permission rule set",
    responses=conflict(),
)
async def create_rule_set(
    body: RuleSetCreateRequest,
    identity: Identity = get_current_identity(required_permissions=["credentials:write"]),
    svc: CredentialService = Depends(get_credential_service),
) -> RuleSetResponse:
    """Create a named, reusable list of permission rules.

    Attach the set to any number of agent-credential bindings
    (`PUT /credentials/{credential_id}/agents/{agent_id}/rule-set`); editing
    its rules later updates every attached binding at once, so a policy
    change such as "block this operation everywhere" is a single edit.
    Supply a unique `name`, an optional `description`, and optional initial
    ordered `rules`. A set created by an `org:admin` is *curated*: any
    `credentials:write` holder may attach it, but only an `org:admin` may
    edit it. Returns the set with its rules; 409 (`rule_set_name_conflict`)
    if the name is taken.
    """
    rule_set, rules = await svc.create_rule_set(
        name=body.name,
        description=body.description,
        rules=[r.model_dump(exclude_none=True) for r in body.rules],
        identity=identity,
    )
    return _to_rule_set_response(rule_set, rules, binding_count=0)


@router.get(
    "/permission-rule-sets/{rule_set_id}",
    operation_id="getPermissionRuleSet",
    summary="Get permission rule set",
    responses=not_found(),
)
async def get_rule_set(
    rule_set_id: Annotated[
        str,
        Path(
            description="ID of the permission rule set.",
            openapi_examples=ex.example(ex.RULE_SET_ID),
        ),
    ],
    identity: Identity = get_current_identity(
        required_permissions=["credentials:read", "owner:credentials:read"]
    ),
    svc: CredentialService = Depends(get_credential_service),
) -> RuleSetResponse:
    """Get a rule set with its ordered rules and referencing-binding count."""
    rule_set, rules, binding_count = await svc.get_rule_set(rule_set_id, identity=identity)
    return _to_rule_set_response(rule_set, rules, binding_count)


@router.patch(
    "/permission-rule-sets/{rule_set_id}",
    operation_id="updatePermissionRuleSet",
    summary="Rename or re-describe a permission rule set",
    responses={
        **not_found(),
        **conflict(
            "Another rule set in the same scope already uses the new name "
            "(`rule_set_name_conflict`). Nothing was renamed."
        ),
    },
)
async def update_rule_set(
    rule_set_id: Annotated[
        str,
        Path(
            description="ID of the permission rule set.",
            openapi_examples=ex.example(ex.RULE_SET_ID),
        ),
    ],
    body: RuleSetUpdateRequest,
    identity: Identity = get_current_identity(required_permissions=["credentials:write"]),
    svc: CredentialService = Depends(get_credential_service),
) -> RuleSetResponse:
    """Change a rule set's `name` and/or `description`.

    The rules themselves are replaced separately, with
    `PUT /permission-rule-sets/{rule_set_id}/rules`. A curated set is editable
    only by an `org:admin`; any other set by its creator or an `org:admin`
    (403 `rule_set_access_denied` otherwise). Returns the updated set with
    its rules and the number of bindings referencing it; 409
    (`rule_set_name_conflict`) if the new name is taken.
    """
    await svc.update_rule_set(
        rule_set_id, identity=identity, name=body.name, description=body.description
    )
    rule_set, rules, binding_count = await svc.get_rule_set(rule_set_id, identity=identity)
    return _to_rule_set_response(rule_set, rules, binding_count)


@router.put(
    "/permission-rule-sets/{rule_set_id}/rules",
    operation_id="replacePermissionRuleSetRules",
    summary="Replace all rules in a permission rule set",
    responses=not_found(),
)
async def replace_rule_set_rules(
    rule_set_id: Annotated[
        str,
        Path(
            description="ID of the permission rule set.",
            openapi_examples=ex.example(ex.RULE_SET_ID),
        ),
    ],
    body: Annotated[list[PermissionRuleSchema], Field(max_length=100)],
    identity: Identity = get_current_identity(required_permissions=["credentials:write"]),
    svc: CredentialService = Depends(get_credential_service),
) -> PermissionRuleListResponse:
    """Replace a rule set's entire ordered rule list with the body.

    This is a full replacement, not a merge: user rules missing from the body
    are removed, and an empty list clears them. Platform-managed system rules
    (`_system: true`) are kept. The request is idempotent.
    Every binding attached to the set enforces the new rules immediately.
    Same edit permission as updating the set (403 `rule_set_access_denied`).
    Returns the stored rules in order.
    """
    rules_data = [r.model_dump(exclude_none=True) for r in body]
    rules = await svc.replace_rule_set_rules(rule_set_id, rules_data, identity=identity)
    return PermissionRuleListResponse(
        data=[
            PermissionRuleReadSchema.model_validate(
                {
                    "effect": r.effect,
                    "methods": r.methods,
                    "path": r.path,
                    "match_mode": r.match_mode,
                    "operations": r.operations,
                    "_system": r.is_system,
                    "_comment": r.comment,
                }
            )
            for r in rules
        ]
    )


@router.delete(
    "/permission-rule-sets/{rule_set_id}",
    operation_id="deletePermissionRuleSet",
    status_code=204,
    summary="Delete permission rule set",
    responses=with_responses(not_found(), conflict()),
)
async def delete_rule_set(
    rule_set_id: Annotated[
        str,
        Path(
            description="ID of the permission rule set.",
            openapi_examples=ex.example(ex.RULE_SET_ID),
        ),
    ],
    identity: Identity = get_current_identity(required_permissions=["credentials:write"]),
    svc: CredentialService = Depends(get_credential_service),
) -> Response:
    """Permanently delete a rule set that no binding uses.

    Detach the set from every binding first: while any binding still
    references it the delete fails with 409 (`rule_set_in_use`) and nothing
    changes. Same edit permission as updating the set (403
    `rule_set_access_denied`). Returns 204.
    """
    await svc.delete_rule_set(rule_set_id, identity=identity)
    return Response(status_code=204)


@router.patch(
    "/credentials/{credential_id}",
    summary="Update or rotate credential",
    responses=with_responses(
        not_found(),
        conflict(
            "The credential is managed by an extension and is changed only through it "
            "(`credential_managed`), or an immutable field changed (`immutable_field`)"
        ),
    ),
)
async def update_credential(
    credential_id: Annotated[
        str,
        Path(description="ID of the credential.", openapi_examples=ex.example(ex.CREDENTIAL_ID)),
    ],
    body: CredentialUpdateRequest,
    identity: Identity = get_current_identity(required_permissions=["credentials:write"]),
    svc: CredentialService = Depends(get_credential_service),
) -> CredentialRedactedResponse:
    """Update or rotate a credential.

    A credential managed by an extension (`managed_by` set) returns 409
    `credential_managed`: the extension that manages it changes it.
    """
    payload = CredentialUpdate(
        type=CredentialType(body.type),
        name=body.name,
        active=body.active,
        server_variables=body.server_variables,
        token=getattr(body, "token", None),
        key=getattr(body, "key", None),
        location=getattr(body, "location", None),
        field_name=getattr(body, "field_name", None),
        username=getattr(body, "username", None),
        password=getattr(body, "password", None),
        client_secret=getattr(body, "client_secret", None),
        token_url=getattr(body, "token_url", None),
        scopes=getattr(body, "scopes", None),
        access_key_id=getattr(body, "access_key_id", None),
        secret_access_key=getattr(body, "secret_access_key", None),
        session_token=getattr(body, "session_token", None),
        clear_session_token=getattr(body, "clear_session_token", False),
        aws_region=getattr(body, "aws_region", None),
        aws_service=getattr(body, "aws_service", None),
    )
    view = await svc.update(credential_id, payload, identity=identity)
    return _to_redacted_response(view)


@router.delete(
    "/credentials/{credential_id}",
    status_code=204,
    summary="Delete credential",
    responses=with_responses(
        not_found(),
        conflict(
            "The credential is managed by an extension; only an `org:admin` may "
            "delete it here (`credential_managed`)"
        ),
    ),
)
async def delete_credential(
    credential_id: Annotated[
        str,
        Path(description="ID of the credential.", openapi_examples=ex.example(ex.CREDENTIAL_ID)),
    ],
    identity: Identity = get_current_identity(required_permissions=["credentials:write"]),
    svc: CredentialService = Depends(get_credential_service),
) -> Response:
    """Delete a credential.

    A credential managed by an extension (`managed_by` set) returns 409
    `credential_managed` unless the caller holds `org:admin`.
    """
    await svc.delete(credential_id, identity=identity)
    return Response(status_code=204)


@router.get(
    "/credentials/{credential_id}/connect/{flow_id}/status",
    summary="Read OAuth connect flow status",
    responses=not_found(),
    response_model=ConnectFlowStatusResponse,
)
async def get_connect_flow_status(
    credential_id: Annotated[
        str,
        Path(description="ID of the credential.", openapi_examples=ex.example(ex.CREDENTIAL_ID)),
    ],
    flow_id: Annotated[
        str,
        Path(
            description="Opaque identifier returned by begin connect.",
            openapi_examples=ex.example(ex.OPAQUE_TOKEN),
        ),
    ],
    identity: Identity = get_current_identity(
        required_permissions=["credentials:read", "owner:credentials:read"]
    ),
    svc: ConnectService = Depends(get_connect_service),
) -> ConnectFlowStatusResponse:
    """Read one flow's committed outcome, not a credential-wide timestamp."""
    return ConnectFlowStatusResponse(
        status=await svc.get_flow_status(credential_id, flow_id, identity=identity)
    )


@router.post(
    "/credentials/{credential_id}/connect",
    summary="Begin OAuth connect flow",
    responses=with_responses(
        {
            403: problem("Connecting this credential requires human review"),
            422: problem("Request validation failed or scope widening requires review"),
        },
        not_found(),
        conflict(
            "Credential is not connectable, or it is managed by an extension and is "
            "changed only through it (`credential_managed`)"
        ),
    ),
    response_model=ConnectChallengeResponse,
)
async def connect_credential(
    credential_id: Annotated[
        str,
        Path(description="ID of the credential.", openapi_examples=ex.example(ex.CREDENTIAL_ID)),
    ],
    body: ConnectRequestBody,
    request: Request,
    response: Response,
    identity: Identity = get_current_identity(required_permissions=["credentials:write"]),
    svc: ConnectService = Depends(get_connect_service),
    ctx: Context = Depends(get_ctx),
) -> ConnectChallengeResponse | JSONResponse:
    """Initiate the OAuth connect flow for a write-owned credential.

    Requires write ownership of the credential (creator or ``org:admin``);
    an agent that can only read the credential through owner delegation must
    use the reviewed connect-session flow (403 ``connect_requires_review``).
    Requested ``scopes`` may only narrow the credential's stored scopes;
    widening scopes requires a connect session (422
    ``scope_widening_requires_review``).
    A credential managed by an extension (`managed_by` set) returns 409
    ``credential_managed``, even for its owner or ``org:admin``.

    Discriminates on the provider's returned challenge: OAuth2
    authorization-code providers return an ``authorize_url`` for popup
    redirect; device-flow providers return ``user_code`` /
    ``verification_uri`` for the RFC 8628 human step.

    An ``authorize_url`` response also sets a short-lived ``HttpOnly``
    cookie scoped to the OAuth callback path: the callback completes only
    in the browser that called this endpoint, so call it from the browser
    that opens the ``authorize_url``.
    """
    connect_req = ConnectRequest(scopes=body.scopes, extra=body.extra)
    redirect_uri = _connect_callback_url(request, ctx)
    # Bind the callback to this browser: the cookie is set on this response
    # and only its hash enters the signed state.
    binding = mint_browser_binding(request)
    try:
        challenge = await svc.begin(
            credential_id,
            connect_req,
            identity=identity,
            redirect_uri=redirect_uri,
            browser_binding=binding.claim,
        )
    except NotConnectableError as exc:
        return JSONResponse(status_code=409, content={"detail": str(exc)})
    except ProviderError as exc:
        return JSONResponse(status_code=400, content={"detail": str(exc)})
    if isinstance(challenge, AuthCodeChallenge):
        set_browser_binding_cookie(
            response, request, ctx, binding, authorize_url=challenge.authorize_url
        )
        return AuthCodeConnectChallengeResponse(
            authorize_url=challenge.authorize_url,
            state=challenge.state,
            flow_id=challenge.flow_id,
        )
    return DeviceAuthorizationConnectChallengeResponse(
        flow_id=challenge.flow_id,
        user_code=challenge.user_code,
        verification_uri=challenge.verification_uri,
        verification_uri_complete=challenge.verification_uri_complete,
        poll_interval_seconds=challenge.poll_interval_seconds,
    )

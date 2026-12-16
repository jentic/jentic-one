"""Service-error to Problem Details mapping for the auth web layer."""

from __future__ import annotations

import math

import structlog
from fastapi import Request
from fastapi.responses import JSONResponse

from jentic_one.admin.services.errors import PasswordHasherBusyError
from jentic_one.auth.services.errors import (
    ActorNotFoundError,
    AgentAlreadyOwnedError,
    AgentCreatorNotAllowedError,
    AgentPermissionExceedsOwnerError,
    ClaimActorNotAllowedError,
    ClaimTokenInvalidError,
    CredentialBindingConflictError,
    CredentialBindingNoRenewalPeriodError,
    CredentialBindingNotFoundError,
    CredentialBindingSelfRenewalError,
    CredentialBindingStillExpiredError,
    CredentialBindingSuspendedForRenewalError,
    CredentialNotBindableError,
    CredentialNotVisibleError,
    InvalidClientMetadataError,
    InvalidGrantError,
    InvalidIntrospectionRequestError,
    InvalidOwnerError,
    InvalidRevocationRequestError,
    InvalidTransitionError,
    NoApiKeyError,
    OAuthGrantAccessDeniedError,
    OAuthGrantNotFoundError,
    OperationNotSupportedError,
    OwnerTransferForbiddenError,
    PermissionNotGrantableError,
    RateLimitExceededError,
    RegistrationAccessDeniedError,
    SelfBindOverExpiredBindingError,
    SelfBindOverSuspendedBindingError,
    UnknownPermissionError,
)
from jentic_one.shared.db.errors import DatabaseUnavailableError
from jentic_one.shared.metrics import get_meter
from jentic_one.shared.pagination import InvalidCursorError
from jentic_one.shared.web.errors import DB_UNAVAILABLE_SAFE_DETAILS, make_service_error_handler

_logger = structlog.get_logger(__name__)
_meter = get_meter("jentic_one.auth")
_rate_limit_counter = _meter.create_counter(
    "auth_rate_limited_requests",
    description="Count of auth-surface requests rejected by the rate limiter",
)

_ERROR_MAP: dict[type[Exception], tuple[int, str]] = {
    ActorNotFoundError: (404, "actor_not_found"),
    AgentAlreadyOwnedError: (409, "agent_already_owned"),
    AgentCreatorNotAllowedError: (403, "agent_creator_not_allowed"),
    ClaimActorNotAllowedError: (403, "claim_actor_not_allowed"),
    ClaimTokenInvalidError: (400, "invalid_claim_token"),
    InvalidGrantError: (400, "invalid_grant"),
    InvalidClientMetadataError: (400, "invalid_client_metadata"),
    InvalidIntrospectionRequestError: (400, "invalid_request"),
    InvalidOwnerError: (422, "invalid_owner"),
    InvalidRevocationRequestError: (400, "invalid_request"),
    InvalidTransitionError: (409, "invalid_transition"),
    NoApiKeyError: (409, "no_api_key"),
    OAuthGrantAccessDeniedError: (403, "oauth_grant_access_denied"),
    OAuthGrantNotFoundError: (404, "oauth_grant_not_found"),
    CredentialBindingConflictError: (409, "credential_binding_conflict"),
    # An agent binding itself beside its own suspended or expired binding for
    # the same API: only the operator lifts the cut-off.
    SelfBindOverSuspendedBindingError: (409, "credential_binding_suspended"),
    SelfBindOverExpiredBindingError: (409, "credential_binding_expired"),
    CredentialBindingNotFoundError: (404, "credential_binding_not_found"),
    # Renew and PATCH: an agent never edits its own binding (403); a body that
    # leaves the binding ended, or a renewal with nothing to renew by, conflicts
    # with the binding's state (409), whatever the body says.
    CredentialBindingSelfRenewalError: (403, "credential_binding_self_renewal"),
    CredentialBindingStillExpiredError: (409, "credential_binding_still_expired"),
    CredentialBindingNoRenewalPeriodError: (409, "credential_binding_no_renewal_period"),
    CredentialBindingSuspendedForRenewalError: (409, "credential_binding_suspended"),
    CredentialNotVisibleError: (404, "credential_not_found"),
    CredentialNotBindableError: (409, "credential_managed"),
    RateLimitExceededError: (429, "rate_limit_exceeded"),
    RegistrationAccessDeniedError: (401, "registration_access_denied"),
    OperationNotSupportedError: (403, "operation_not_supported"),
    OwnerTransferForbiddenError: (403, "owner_transfer_forbidden"),
    AgentPermissionExceedsOwnerError: (409, "agent_permission_exceeds_owner"),
    PermissionNotGrantableError: (403, "agent_permission_not_grantable"),
    UnknownPermissionError: (422, "unknown_agent_permission"),
    PasswordHasherBusyError: (503, "password_hasher_busy"),
}


def _rate_limit_response_hook(
    request: Request,
    exc: Exception,
    status_code: int,
    response: JSONResponse,
) -> JSONResponse:
    """Propagate Retry-After on 429/503 and bump the rate-limited-requests metric."""
    if isinstance(exc, RateLimitExceededError):
        retry_after_s = max(1, math.ceil(exc.retry_after))
        response.headers["Retry-After"] = str(retry_after_s)
        _rate_limit_counter.add(1, {"path": request.url.path})
    elif isinstance(exc, PasswordHasherBusyError):
        response.headers["Retry-After"] = str(exc.retry_after_s)
    return response


def record_rate_limited_request(path: str) -> None:
    """Bump the rate-limited-requests metric for a 429 built outside this handler.

    The RFC 7009 form arm of ``POST /oauth/revoke`` reshapes its 429 into the
    RFC 6749 §5.2 error dialect in the router (it must not answer Problem
    Details), bypassing :func:`_rate_limit_response_hook` — this keeps the
    metric consistent across both paths.
    """
    _rate_limit_counter.add(1, {"path": path})


service_error_handler = make_service_error_handler(
    _ERROR_MAP, response_hook=_rate_limit_response_hook
)

# A transient DB failure that survives the in-transaction retry budget (e.g. a
# SQLite write-lock outlasting busy_timeout on the token-mint path) is infra,
# not a client fault: map it to a retryable 503 so CLIs/clients can back off,
# rather than a bare 500 that aborts `jentic setup`.
_DB_ERROR_MAP: dict[type[Exception], tuple[int, str]] = {
    DatabaseUnavailableError: (503, "database_unavailable"),
}

# `DatabaseUnavailableError` wraps the raw SQLAlchemy `OperationalError`, whose
# `str()` carries the full SQL statement, every bound parameter, and the
# connection URL. Echoing that into the response body leaks internals to the
# caller (CWE-209), so send a static, generic detail and log the raw message
# server-side (handled by the factory).
_DB_SAFE_DETAILS: dict[type[Exception], str] = {
    **DB_UNAVAILABLE_SAFE_DETAILS,
}

database_error_handler = make_service_error_handler(_DB_ERROR_MAP, safe_details=_DB_SAFE_DETAILS)

# A tampered/garbage pagination cursor on `GET /agents/{id}/oauth-grants` is a
# client fault, not a server one: map it to a 400 like the admin surface
# (`admin/web/errors.py`) and the registry routers do. Registered as its own
# handler because `InvalidCursorError` lives outside the `AuthServiceError`
# hierarchy (it's a shared pagination error, ultimately a ValueError). Without
# this, the standalone auth deployment 500s on `?cursor=garbage` — combined
# mode was rescued only because the admin surface registers the handler on the
# shared app.
_CURSOR_ERROR_MAP: dict[type[Exception], tuple[int, str]] = {
    InvalidCursorError: (400, "invalid_cursor"),
}

cursor_error_handler = make_service_error_handler(_CURSOR_ERROR_MAP)

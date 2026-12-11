"""Web request/response models for the credentials API."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from jentic_one.control.web.schemas.permission_rules import (
    PermissionRuleReadSchema,
    PermissionRuleSchema,
)
from jentic_one.shared.auth.grant_policy import (
    LAST_ATTEMPTED_USE_DESCRIPTION,
    AfterExpiry,
    GrantEndReason,
)
from jentic_one.shared.iso_duration import IdlePeriodResponse, IsoDurationResponse
from jentic_one.shared.models.credentials import CredentialLocation, CredentialType
from jentic_one.shared.schemas import APIReference as APIReferenceResponse
from jentic_one.shared.schemas import APIReferenceRequest
from jentic_one.shared.web import openapi_examples as ex
from jentic_one.shared.web.sensitive import SENSITIVE

__all__ = ["APIReferenceRequest", "APIReferenceResponse"]

_MAX_SERVER_VARS = 20
_MAX_SERVER_VAR_KEY_LEN = 128
_MAX_SERVER_VAR_VALUE_LEN = 512


class RuntimeConfig(BaseModel):
    """Optional per-upstream-call overrides."""

    headers: dict[str, str] | None = Field(
        default=None,
        description="Header overrides for upstream calls.",
        examples=[{"Stripe-Version": ex.API_VERSION}],
    )
    query_params: dict[str, str] | None = Field(
        default=None,
        description="Query-parameter overrides for upstream calls.",
        examples=[{"locale": "en-GB"}],
    )


def _validate_server_variables(v: dict[str, str] | None) -> dict[str, str] | None:
    if v is None:
        return None
    if len(v) > _MAX_SERVER_VARS:
        raise ValueError(f"server_variables may contain at most {_MAX_SERVER_VARS} entries")
    for key, value in v.items():
        if len(key) > _MAX_SERVER_VAR_KEY_LEN:
            raise ValueError(f"server_variables key exceeds {_MAX_SERVER_VAR_KEY_LEN} characters")
        if len(value) > _MAX_SERVER_VAR_VALUE_LEN:
            raise ValueError(
                f"server_variables value exceeds {_MAX_SERVER_VAR_VALUE_LEN} characters"
            )
    return v


# C0 controls (incl. CR/LF/TAB/NUL) and DEL. These values are injected verbatim
# into upstream request headers / query parameters, where a control character is
# either illegal (the HTTP client rejects the request) or a header-splitting
# vector, so reject them at the edge.
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _reject_control_chars(v: str | None, info: ValidationInfo) -> str | None:
    """Reject control characters in a value injected into an upstream request.

    The message names the field only — never the value, which may be a secret.
    """
    if v is not None and _CONTROL_CHARS.search(v):
        raise ValueError(f"{info.field_name} must not contain control characters")
    return v


# --- Create request models (per type) ---


class BearerTokenCreateRequest(BaseModel):
    """Create request for bearer_token credentials."""

    type: Literal["bearer_token"] = Field(
        description="Credential type; always `bearer_token`.", examples=["bearer_token"]
    )
    name: str = Field(
        description="Human-readable label for the credential.", examples=["Stripe live key"]
    )
    api: APIReferenceRequest
    provider: str = Field(
        default="static",
        description="Credential provider; 'static' for stored secrets.",
        examples=["static"],
    )
    runtime_config: RuntimeConfig | None = Field(
        default=None, description="Per-upstream-call overrides; reserved and not currently applied."
    )
    server_variables: dict[str, str] | None = Field(
        default=None,
        examples=[{"region": "eu"}],
        description="OpenAPI server-variable values for URL template substitution (at most 20).",
    )
    token: str = Field(
        description="The bearer token secret. Stored encrypted; never returned after create.",
        json_schema_extra=SENSITIVE,
        examples=["example-secret"],  # pragma: allowlist secret
    )

    _check_server_variables = field_validator("server_variables")(_validate_server_variables)
    _check_control_chars = field_validator("token")(_reject_control_chars)


class ApiKeyCreateRequest(BaseModel):
    """Create request for api_key credentials."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "type": "api_key",
                    "name": "Stripe live key",
                    "api": {"vendor": "stripe.com", "name": "stripe", "version": "2024-04-10"},
                    "provider": "static",
                    "key": "sk_live_…",
                    "location": "header",
                    "field_name": "Authorization",
                }
            ]
        }
    )

    type: Literal["api_key"] = Field(
        description="Credential type; always `api_key`.", examples=["api_key"]
    )
    name: str = Field(
        description="Human-readable label for the credential.", examples=["Stripe live key"]
    )
    api: APIReferenceRequest = Field(
        description="Loose (vendor, name, version) API identity tuple."
    )
    provider: str = Field(
        default="static",
        description="Credential provider; 'static' for stored secrets.",
        examples=["static"],
    )
    runtime_config: RuntimeConfig | None = Field(
        default=None, description="Per-upstream-call overrides; reserved and not currently applied."
    )
    server_variables: dict[str, str] | None = Field(
        default=None,
        examples=[{"region": "eu"}],
        description="OpenAPI server-variable values for URL template substitution (at most 20).",
    )
    key: str = Field(
        description="The API key secret. Stored encrypted; never returned after create.",
        json_schema_extra=SENSITIVE,
        examples=["example-secret"],  # pragma: allowlist secret
    )
    location: CredentialLocation = Field(
        description="Where to inject the key on upstream calls.", examples=["header"]
    )
    field_name: str = Field(
        description="Header or query-parameter name carrying the key.", examples=["Authorization"]
    )

    _check_server_variables = field_validator("server_variables")(_validate_server_variables)
    _check_control_chars = field_validator("key", "field_name")(_reject_control_chars)


class BasicAuthCreateRequest(BaseModel):
    """Create request for basic credentials."""

    type: Literal["basic"] = Field(
        description="Credential type; always `basic`.", examples=["basic"]
    )
    name: str = Field(
        description="Human-readable label for the credential.", examples=["Stripe live key"]
    )
    api: APIReferenceRequest
    provider: str = Field(
        default="static",
        description="Credential provider; 'static' for stored secrets.",
        examples=["static"],
    )
    runtime_config: RuntimeConfig | None = Field(
        default=None, description="Per-upstream-call overrides; reserved and not currently applied."
    )
    server_variables: dict[str, str] | None = Field(
        default=None,
        examples=[{"region": "eu"}],
        description="OpenAPI server-variable values for URL template substitution (at most 20).",
    )
    username: str = Field(
        description="Username sent with HTTP Basic auth.", examples=["svc-reporting"]
    )
    password: str = Field(
        description="Password for HTTP Basic auth. Stored encrypted; never returned after create.",
        json_schema_extra=SENSITIVE,
        examples=["example-secret"],  # pragma: allowlist secret
    )

    _check_server_variables = field_validator("server_variables")(_validate_server_variables)


class OAuth2CreateRequest(BaseModel):
    """Create request for oauth2 credentials.

    For managed providers (e.g. pipedream, direct_oauth2), token_url/client_id/client_secret
    are optional — the connect flow handles authentication without caller-supplied client details.
    """

    type: Literal["oauth2"] = Field(
        description="Credential type; always `oauth2`.", examples=["oauth2"]
    )
    name: str = Field(
        description="Human-readable label for the credential.", examples=["Stripe live key"]
    )
    api: APIReferenceRequest
    provider: str = Field(
        default="static",
        description="Credential provider; 'static' for stored secrets.",
        examples=["static"],
    )
    runtime_config: RuntimeConfig | None = Field(
        default=None, description="Per-upstream-call overrides; reserved and not currently applied."
    )
    server_variables: dict[str, str] | None = Field(
        default=None,
        examples=[{"region": "eu"}],
        description="OpenAPI server-variable values for URL template substitution (at most 20).",
    )
    grant_type: str = Field(
        default="client_credentials",
        examples=["client_credentials"],
        description="OAuth2 grant type (e.g. client_credentials, authorization_code, device_code).",
    )
    token_url: str | None = Field(
        default=None,
        examples=["https://connect.stripe.com/oauth/token"],
        description="Token endpoint URL; required for non-managed providers.",
    )
    authorize_url: str | None = Field(
        default=None,
        examples=["https://connect.stripe.com/oauth/authorize"],
        description=(
            "Authorization endpoint URL; for the device_code grant, the device "
            "authorization endpoint."
        ),
    )
    client_id: str | None = Field(
        default=None,
        description="OAuth client ID; required for non-managed providers.",
        examples=["ca_example123"],
    )
    client_secret: str | None = Field(
        default=None,
        description=(
            "OAuth client secret; required for non-managed providers except the device_code "
            "grant. Stored encrypted; never returned after create."
        ),
        json_schema_extra=SENSITIVE,
        examples=["example-secret"],  # pragma: allowlist secret
    )
    scopes: list[str] | None = Field(
        default=None, description="OAuth scopes to request.", examples=[["read_write"]]
    )

    _check_server_variables = field_validator("server_variables")(_validate_server_variables)


class NoAuthCreateRequest(BaseModel):
    """Create request for no_auth credentials.

    A no-auth credential carries no secret — it represents "this API is called
    without authentication". It still exists as a credential row so an agent
    binding (and its permission rules) can hang off it, and the broker resolves
    it as a no-op auth (see broker credential resolver / injection).
    """

    type: Literal["no_auth"] = Field(
        description="Credential type; always `no_auth`.", examples=["no_auth"]
    )
    name: str = Field(
        description="Human-readable label for the credential.", examples=["Stripe live key"]
    )
    api: APIReferenceRequest
    provider: str = Field(
        default="static",
        description="Credential provider; 'static' for stored secrets.",
        examples=["static"],
    )
    runtime_config: RuntimeConfig | None = Field(
        default=None, description="Per-upstream-call overrides; reserved and not currently applied."
    )
    server_variables: dict[str, str] | None = Field(
        default=None,
        examples=[{"region": "eu"}],
        description="OpenAPI server-variable values for URL template substitution (at most 20).",
    )

    _check_server_variables = field_validator("server_variables")(_validate_server_variables)


class Sigv4CreateRequest(BaseModel):
    """Create request for sigv4 (AWS Signature V4) credentials."""

    type: Literal["sigv4"] = Field(
        description="Credential type; always `sigv4`.", examples=["sigv4"]
    )
    name: str = Field(
        description="Human-readable label for the credential.", examples=["Stripe live key"]
    )
    api: APIReferenceRequest = Field(
        description="Loose (vendor, name, version) API identity tuple."
    )
    provider: str = Field(
        default="static",
        description="Credential provider; 'static' for stored secrets.",
        examples=["static"],
    )
    runtime_config: RuntimeConfig | None = Field(
        default=None, description="Per-upstream-call overrides; reserved and not currently applied."
    )
    server_variables: dict[str, str] | None = Field(
        default=None,
        examples=[{"region": "eu"}],
        description="OpenAPI server-variable values for URL template substitution (at most 20).",
    )
    access_key_id: str = Field(
        description="AWS access key id (public identifier).",
        examples=["AKIAIOSFODNN7EXAMPLE"],  # pragma: allowlist secret
    )
    secret_access_key: str = Field(
        description="AWS secret access key. Stored encrypted; never returned after create.",
        json_schema_extra=SENSITIVE,
        examples=["example-secret"],  # pragma: allowlist secret
    )
    session_token: str | None = Field(
        default=None,
        description=(
            "Optional temporary-credential session token (STS). Expires; re-save when it does."
        ),
        json_schema_extra=SENSITIVE,
        examples=["example-secret"],  # pragma: allowlist secret
    )
    aws_region: str = Field(description="Signing region, e.g. 'us-east-1'.", examples=["us-east-1"])
    aws_service: str = Field(
        description="Signing service, e.g. 'aoss', 'execute-api', 's3'.", examples=["execute-api"]
    )

    _check_server_variables = field_validator("server_variables")(_validate_server_variables)
    # Region/service ride the ``Authorization`` credential scope, so they are
    # header material too.
    _check_control_chars = field_validator(
        "access_key_id", "session_token", "aws_region", "aws_service"
    )(_reject_control_chars)


CredentialCreateRequest = Annotated[
    BearerTokenCreateRequest
    | ApiKeyCreateRequest
    | BasicAuthCreateRequest
    | OAuth2CreateRequest
    | NoAuthCreateRequest
    | Sigv4CreateRequest,
    Field(discriminator="type"),
]


# --- Update request models ---


class BearerTokenUpdateRequest(BaseModel):
    """Update request for bearer_token credentials."""

    type: Literal["bearer_token"] = Field(
        description="Credential type; always `bearer_token`.", examples=["bearer_token"]
    )
    name: str | None = Field(
        default=None,
        min_length=1,
        description="New label for the credential; omit to leave unchanged.",
        examples=["Stripe live key"],
    )
    active: bool | None = Field(
        default=None,
        examples=[True],
        description="Enable or disable the credential for injection; omit to leave unchanged.",
    )
    runtime_config: RuntimeConfig | None = Field(
        default=None, description="Per-upstream-call overrides; reserved and not currently applied."
    )
    server_variables: dict[str, str] | None = Field(
        default=None,
        examples=[{"region": "eu"}],
        description="Replacement OpenAPI server-variable values; omit to leave unchanged.",
    )
    token: str | None = Field(
        default=None,
        min_length=1,
        description="Replacement bearer token; omit to leave unchanged.",
        json_schema_extra=SENSITIVE,
        examples=["example-secret"],  # pragma: allowlist secret
    )

    _check_server_variables = field_validator("server_variables")(_validate_server_variables)
    _check_control_chars = field_validator("token")(_reject_control_chars)


class ApiKeyUpdateRequest(BaseModel):
    """Update request for api_key credentials."""

    type: Literal["api_key"] = Field(
        description="Credential type; always `api_key`.", examples=["api_key"]
    )
    name: str | None = Field(
        default=None,
        min_length=1,
        description="New label for the credential; omit to leave unchanged.",
        examples=["Stripe live key"],
    )
    active: bool | None = Field(
        default=None,
        examples=[True],
        description="Enable or disable the credential for injection; omit to leave unchanged.",
    )
    runtime_config: RuntimeConfig | None = Field(
        default=None, description="Per-upstream-call overrides; reserved and not currently applied."
    )
    server_variables: dict[str, str] | None = Field(
        default=None,
        examples=[{"region": "eu"}],
        description="Replacement OpenAPI server-variable values; omit to leave unchanged.",
    )
    key: str | None = Field(
        default=None,
        min_length=1,
        description="Replacement API key; omit to leave unchanged.",
        json_schema_extra=SENSITIVE,
        examples=["example-secret"],  # pragma: allowlist secret
    )
    location: CredentialLocation | None = Field(
        default=None,
        examples=["header"],
        description=(
            "Immutable after create. Accepted for backward compatibility; if "
            "provided it must equal the stored value, otherwise the request is "
            "rejected. Recreate the credential to change the injection binding."
        ),
    )
    field_name: str | None = Field(
        default=None,
        examples=["Authorization"],
        description=(
            "Immutable after create. Accepted for backward compatibility; if "
            "provided it must equal the stored value, otherwise the request is "
            "rejected. Recreate the credential to change the parameter name."
        ),
    )

    _check_server_variables = field_validator("server_variables")(_validate_server_variables)
    _check_control_chars = field_validator("key", "field_name")(_reject_control_chars)


class BasicAuthUpdateRequest(BaseModel):
    """Update request for basic credentials."""

    type: Literal["basic"] = Field(
        description="Credential type; always `basic`.", examples=["basic"]
    )
    name: str | None = Field(
        default=None,
        min_length=1,
        description="New label for the credential; omit to leave unchanged.",
        examples=["Stripe live key"],
    )
    active: bool | None = Field(
        default=None,
        examples=[True],
        description="Enable or disable the credential for injection; omit to leave unchanged.",
    )
    runtime_config: RuntimeConfig | None = Field(
        default=None, description="Per-upstream-call overrides; reserved and not currently applied."
    )
    server_variables: dict[str, str] | None = Field(
        default=None,
        examples=[{"region": "eu"}],
        description="Replacement OpenAPI server-variable values; omit to leave unchanged.",
    )
    username: str | None = Field(
        default=None,
        min_length=1,
        description="Replacement username; omit to leave unchanged.",
        examples=["svc-reporting"],
    )
    password: str | None = Field(
        default=None,
        min_length=1,
        description="Replacement password; omit to leave unchanged.",
        json_schema_extra=SENSITIVE,
        examples=["example-secret"],  # pragma: allowlist secret
    )

    _check_server_variables = field_validator("server_variables")(_validate_server_variables)


class OAuth2UpdateRequest(BaseModel):
    """Update request for oauth2 credentials."""

    type: Literal["oauth2"] = Field(
        description="Credential type; always `oauth2`.", examples=["oauth2"]
    )
    name: str | None = Field(
        default=None,
        min_length=1,
        description="New label for the credential; omit to leave unchanged.",
        examples=["Stripe live key"],
    )
    active: bool | None = Field(
        default=None,
        examples=[True],
        description="Enable or disable the credential for injection; omit to leave unchanged.",
    )
    runtime_config: RuntimeConfig | None = Field(
        default=None, description="Per-upstream-call overrides; reserved and not currently applied."
    )
    server_variables: dict[str, str] | None = Field(
        default=None,
        examples=[{"region": "eu"}],
        description="Replacement OpenAPI server-variable values; omit to leave unchanged.",
    )
    client_secret: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Replacement client secret; omit to leave unchanged. Required when `token_url` "
            "moves to a different origin. Rejected with 400 on `device_code` credentials "
            "(public client) and on credentials that use a shared app registration."
        ),
        json_schema_extra=SENSITIVE,
        examples=["example-secret"],  # pragma: allowlist secret
    )
    token_url: str | None = Field(
        default=None,
        min_length=1,
        examples=["https://connect.stripe.com/oauth/token"],
        description=(
            "Replacement token endpoint URL; omit to leave unchanged. A change of origin "
            "(scheme, host or port) requires `client_secret` in the same request and "
            "disconnects the credential until it is reconnected; on `device_code` "
            "credentials it is rejected with 400. Rejected with 400 on credentials that "
            "use a shared app registration, and on `device_code` credentials while a "
            "device flow is pending."
        ),
    )
    scopes: list[str] | None = Field(
        default=None,
        examples=[["read_write"]],
        description=(
            "Replacement OAuth scopes; omit to leave unchanged, send `[]` to clear them. "
            "Each item is a single non-empty scope token without whitespace. Rejected with "
            "400 on credentials that use a shared app registration, and on `device_code` "
            "credentials while a device flow is pending."
        ),
    )

    _check_server_variables = field_validator("server_variables")(_validate_server_variables)


class NoAuthUpdateRequest(BaseModel):
    """Update request for no_auth credentials (label, enablement, server variables)."""

    type: Literal["no_auth"] = Field(
        description="Credential type; always `no_auth`.", examples=["no_auth"]
    )
    name: str | None = Field(
        default=None,
        min_length=1,
        description="New label for the credential; omit to leave unchanged.",
        examples=["Open-Meteo"],
    )
    active: bool | None = Field(
        default=None,
        examples=[True],
        description="Enable or disable the credential for injection; omit to leave unchanged.",
    )
    runtime_config: RuntimeConfig | None = Field(
        default=None, description="Per-upstream-call overrides; reserved and not currently applied."
    )
    server_variables: dict[str, str] | None = Field(
        default=None,
        examples=[{"region": "eu"}],
        description="Replacement OpenAPI server-variable values; omit to leave unchanged.",
    )

    _check_server_variables = field_validator("server_variables")(_validate_server_variables)


class Sigv4UpdateRequest(BaseModel):
    """Update request for sigv4 credentials (key rotation / scope edit)."""

    type: Literal["sigv4"] = Field(
        description="Credential type; always `sigv4`.", examples=["sigv4"]
    )
    name: str | None = Field(
        default=None,
        min_length=1,
        description="New label for the credential; omit to leave unchanged.",
        examples=["Stripe live key"],
    )
    active: bool | None = Field(
        default=None,
        examples=[True],
        description="Enable or disable the credential for injection; omit to leave unchanged.",
    )
    runtime_config: RuntimeConfig | None = Field(
        default=None, description="Per-upstream-call overrides; reserved and not currently applied."
    )
    server_variables: dict[str, str] | None = Field(
        default=None,
        examples=[{"region": "eu"}],
        description="Replacement OpenAPI server-variable values; omit to leave unchanged.",
    )
    access_key_id: str | None = Field(
        default=None,
        min_length=1,
        examples=["AKIAIOSFODNN7EXAMPLE"],  # pragma: allowlist secret
        description="Replacement AWS access key ID; must be sent with secret_access_key.",
    )
    secret_access_key: str | None = Field(
        default=None,
        min_length=1,
        description="Replacement AWS secret access key; must be sent with access_key_id.",
        json_schema_extra=SENSITIVE,
        examples=["example-secret"],  # pragma: allowlist secret
    )
    session_token: str | None = Field(
        default=None,
        min_length=1,
        description="Replacement STS session token; omit to leave unchanged.",
        json_schema_extra=SENSITIVE,
        examples=["example-secret"],  # pragma: allowlist secret
    )
    clear_session_token: bool = Field(
        default=False,
        examples=[False],
        description="Remove the stored session token; takes precedence over session_token.",
    )
    aws_region: str | None = Field(
        default=None,
        min_length=1,
        description="Replacement signing region; omit to leave unchanged.",
        examples=["us-east-1"],
    )
    aws_service: str | None = Field(
        default=None,
        min_length=1,
        description="Replacement signing service; omit to leave unchanged.",
        examples=["execute-api"],
    )

    _check_server_variables = field_validator("server_variables")(_validate_server_variables)
    # Region/service ride the ``Authorization`` credential scope, so they are
    # header material too.
    _check_control_chars = field_validator(
        "access_key_id", "session_token", "aws_region", "aws_service"
    )(_reject_control_chars)


CredentialUpdateRequest = Annotated[
    BearerTokenUpdateRequest
    | ApiKeyUpdateRequest
    | BasicAuthUpdateRequest
    | OAuth2UpdateRequest
    | NoAuthUpdateRequest
    | Sigv4UpdateRequest,
    Field(discriminator="type"),
]


# --- Response models ---


class ManagedByResponse(BaseModel):
    """The object an extension uses to manage a credential."""

    kind: str = Field(
        description="Kind of the managing object, chosen by the extension.",
        examples=["example_connection"],
    )
    ref: str = Field(
        description="Id of the managing object within its kind.",
        examples=["conn_2bYkT0x9Qp"],
    )


class CredentialRedactedResponse(BaseModel):
    """Redacted credential response (for read/list/patch)."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "credential_id": "cred_01HZX9...",
                    "type": "api_key",
                    "name": "Stripe live key",
                    "api": {"vendor": "stripe.com", "name": "stripe", "version": "2024-04-10"},
                    "provider": "static",
                    "active": True,
                    "created_at": "2026-01-15T09:30:00Z",
                    "details": {
                        "location": "header",
                        "field_name": "Authorization",
                        "hint": "…live_abcd",
                    },
                }
            ]
        }
    )

    credential_id: str = Field(
        description="Stable credential identifier, prefixed `cred_`.", examples=[ex.CREDENTIAL_ID]
    )
    type: CredentialType = Field(
        description="Credential auth type (api_key, bearer_token, basic, oauth2).",
        examples=["oauth2"],
    )
    name: str = Field(description="Human-readable label.", examples=["Stripe Connect"])
    api: APIReferenceResponse = Field(
        description="The (vendor, name, version) API this credential targets."
    )
    catalog_api_id: str | None = Field(
        default=None,
        examples=[ex.CATALOG_API_ID],
        description=(
            "Catalog identity slug of the target API (`domain[/sub-api]`), when "
            "recorded at create time. Display-only; null for older credentials."
        ),
    )
    provider: str = Field(
        description="Credential provider; 'static' for stored secrets.",
        examples=["direct_oauth2"],
    )
    provider_account_ref: str | None = Field(
        default=None,
        description="Opaque reference to the provider account, when applicable.",
        examples=["acct_1Nv0FGQ9RKHgCVdK"],
    )
    active: bool = Field(
        description="Whether the credential is enabled for injection.", examples=[True]
    )
    created_by: str | None = Field(
        default=None,
        description="Identity that created the credential (its owner).",
        examples=[ex.USER_ID],
    )
    created_at: datetime = Field(
        description="Creation timestamp (UTC).", examples=["2026-01-15T09:30:00Z"]
    )
    updated_at: datetime | None = Field(
        default=None,
        description="Last update timestamp (UTC).",
        examples=["2026-01-20T14:05:00Z"],
    )
    details: dict[str, Any] | None = Field(
        default=None,
        examples=[
            {
                "client_id": "ca_example123",
                "token_url": "https://connect.stripe.com/oauth/token",
                "grant_type": "authorization_code",
                "scopes": ["read_write"],
                "connected": True,
            }
        ],
        description=(
            "Redacted, type-specific projection (hints/last-N chars; never the "
            "secret). For oauth2: client_id, token_url, grant_type "
            "(authorization_code | client_credentials), scopes, and — for "
            "authorization_code only — `connected`, whether the interactive "
            "sign-in completed and is still usable (null for other grants)."
        ),
    )
    server_variables: dict[str, str] | None = Field(
        default=None,
        examples=[{"region": "eu"}],
        description="OpenAPI server-variable values for URL template substitution.",
    )
    oauth_app_registration_id: str | None = Field(
        default=None,
        examples=[ex.OAUTH_APP_REGISTRATION_ID],
        description=(
            "Id of the shared ``oauth_app_registrations`` row this credential "
            "was minted through, if any. Null for legacy embedded OAuth "
            "credentials and every non-OAuth type."
        ),
    )
    oauth_app_registration_name: str | None = Field(
        default=None,
        examples=["MyOrg Stripe"],
        description=(
            "Admin-facing name of the shared OAuth app registration this "
            "credential was minted through. Null when the credential is not "
            "backed by a shared registration."
        ),
    )
    managed_by: ManagedByResponse | None = Field(
        default=None,
        description=(
            "Set when an extension manages this credential: the kind and id of "
            "the managing object. Read-only; it is set when the extension creates "
            "the credential and never changes. A managed credential cannot be bound "
            "to an agent, is never injected into agent calls, and returns 409 "
            "`credential_managed` on edit, OAuth reconnect or delete (an "
            "`org:admin` may still delete it). Null for every other credential. Unrelated to the "
            "provider-level `managed` flag of `GET /credentials/providers`."
        ),
    )


class CredentialCreateResponse(BaseModel):
    """Create response: redacted + secret shown once."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "credential": {
                        "credential_id": "cred_01HZX9...",
                        "type": "api_key",
                        "name": "Stripe live key",
                        "api": {"vendor": "stripe-com", "name": "stripe", "version": "2024-04-10"},
                        "provider": "static",
                        "active": True,
                        "created_at": "2026-01-15T09:30:00Z",
                    },
                    "secret": {"key": "sk_live_…"},
                    "warnings": None,
                },
                {
                    "credential": {
                        "credential_id": "cred_01HZXA...",
                        "type": "bearer_token",
                        "name": "PostHog personal key",
                        "api": {"vendor": "posthog-com", "name": "posthog-api", "version": "1.0"},
                        "provider": "static",
                        "active": True,
                        "created_at": "2026-01-15T09:31:00Z",
                    },
                    "secret": {"token": "phx_…"},
                    "warnings": [
                        "API scope 'posthog-com/posthog-api/1.0' matches no imported API — "
                        "executions using this credential will fail. Import a matching API, "
                        "or delete this credential and re-create it scoped to an imported "
                        "identity; imported APIs for this vendor: "
                        "posthog-com/posthog-com-posthog-api (1.0)"
                    ],
                },
            ]
        }
    )

    credential: CredentialRedactedResponse
    secret: dict[str, Any] = Field(
        description="Type-specific secret material, returned only in this create response.",
        json_schema_extra=SENSITIVE,
        examples=[{"key": "example-secret"}],  # pragma: allowlist secret
    )
    warnings: list[str] | None = Field(
        default=None,
        examples=[["API scope 'stripe.com/stripe/2024-04-10' matches no imported API."]],
        description=(
            "Advisory warnings from create — e.g. the credential's API scope "
            "matches no imported API identity, so execution through it would "
            "fail until a matching API is imported. The credential is created "
            "regardless; null when there is nothing to flag."
        ),
    )


class CredentialListResponse(BaseModel):
    """Paginated list of credentials."""

    data: list[CredentialRedactedResponse] = Field(description="The page of credentials.")
    has_more: bool = Field(
        description="Whether more results exist after this page.", examples=[True]
    )
    next_cursor: str | None = Field(
        default=None,
        description="Cursor for the next page; null when there are no more results.",
        examples=[ex.CURSOR],
    )


# --- Connect flow models ---


class ConnectRequestBody(BaseModel):
    """Request body for initiating a credential connect flow."""

    scopes: list[str] = Field(
        default_factory=list, description="OAuth scopes to request.", examples=[["read_write"]]
    )
    extra: dict[str, str] = Field(
        default_factory=dict,
        description="Additional provider-specific connect parameters.",
        examples=[{"prompt": "consent"}],
    )


class AuthCodeConnectChallengeResponse(BaseModel):
    """Authorization-code redirect challenge.

    Client opens ``authorize_url`` in a popup; completion lands
    server-side via ``/credentials/oauth/callback``.
    """

    kind: Literal["authorization_code"] = "authorization_code"
    flow_id: str | None = Field(
        default=None,
        description="Opaque identifier for reading this flow's completion status.",
        examples=[ex.OPAQUE_TOKEN],
    )
    authorize_url: str = Field(
        description="Vendor authorization URL to open in the browser that called this endpoint.",
        examples=["https://vendor.example.com/oauth/authorize?client_id=…&state=…"],
    )
    state: str = Field(
        description=(
            "Opaque CSRF state bound to this challenge; the callback accepts it only "
            "from the browser that started the flow."
        ),
        examples=["Jq8Yk2mN4pR7sT1vW3xZ"],
    )


class DeviceAuthorizationConnectChallengeResponse(BaseModel):
    """RFC 8628 device-code challenge.

    Client shows ``user_code`` at ``verification_uri`` and polls this flow's
    status endpoint while the scanner drives completion server-side.
    """

    kind: Literal["device_authorization"] = "device_authorization"
    flow_id: str = Field(
        description="Opaque identifier for reading this flow's completion status.",
        examples=[ex.OPAQUE_TOKEN],
    )
    user_code: str = Field(
        description="Code the user types at `verification_uri`.",
        examples=["WDJB-MJHT"],
    )
    verification_uri: str = Field(
        description="Where the user enters `user_code`.",
        examples=["https://vendor.example.com/device"],
    )
    verification_uri_complete: str | None = Field(
        default=None,
        description=(
            "`verification_uri` with `user_code` already embedded, when the vendor "
            "supplies it (RFC 8628 §3.3.1); null when it does not."
        ),
        examples=["https://vendor.example.com/device?user_code=WDJB-MJHT"],
    )
    poll_interval_seconds: int | None = Field(
        default=None,
        description=(
            "Minimum seconds to wait between polls, when the vendor supplies it; "
            "null means use your own default."
        ),
        examples=[5],
    )


class ConnectFlowStatusResponse(BaseModel):
    """Authoritative terminal completion of one connect challenge."""

    status: Literal["pending", "connected"] = Field(examples=["connected"])


ConnectChallengeResponse = Annotated[
    AuthCodeConnectChallengeResponse | DeviceAuthorizationConnectChallengeResponse,
    Field(discriminator="kind"),
]


class ProviderDiscoveryEntryResponse(BaseModel):
    """Discovery metadata for a single credential provider."""

    id: str = Field(description="Provider identifier (registry key).", examples=[ex.PROVIDER_NAME])
    label: str = Field(description="Human-readable provider name.", examples=["Pipedream"])
    managed: bool = Field(
        description="Whether the provider handles vendor sign-in on behalf of the user.",
        examples=[True],
    )
    types: list[CredentialType] = Field(
        description="Wire-level credential types this provider supports.",
        examples=[["oauth2", "api_key"]],
    )
    configured: bool = Field(
        description="Whether the provider is fully configured and operational.", examples=[True]
    )
    callback_url: str | None = Field(
        default=None,
        examples=["https://jentic.example.com/api/v1/credentials/oauth/callback"],
        description=(
            "OAuth2 redirect URI for providers that require it. When no explicit "
            "redirect_uri is configured, this is derived from the deployment's "
            "public origin (server.public_base_url or the request origin), so it "
            "reflects the exact callback the connect flow will register with the "
            "IdP. Add this URL to your OAuth app's allowed redirect URIs."
        ),
    )


class ProviderDiscoveryResponse(BaseModel):
    """Discovery response listing all available credential providers."""

    providers: list[ProviderDiscoveryEntryResponse] = Field(
        description="The available credential providers."
    )


class CredentialAgentResponse(BaseModel):
    """Agent directly bound to a credential."""

    agent_id: str = Field(description="ID of the bound agent.", examples=[ex.AGENT_ID])
    agent_name: str = Field(description="Name of the bound agent.", examples=["billing-assistant"])
    owner_id: str | None = Field(
        default=None,
        examples=[ex.USER_ID],
        description=(
            "ID of the user who owns the bound agent; null for an unclaimed "
            "self-registration. Changing the binding (suspending, resuming or "
            "renewing it) takes the agent's owner or an `org:admin`, on top of "
            "the credential's own checks."
        ),
    )
    status: str = Field(description="Status of the bound agent.", examples=["active"])
    bound_at: datetime = Field(
        description="When the agent was bound to the credential (RFC 3339).",
        examples=["2026-01-15T09:30:00Z"],
    )
    suspended: bool = Field(
        examples=[False],
        description=(
            "True when the binding is soft-suspended (reversible cut-off): the "
            "binding and its rules survive, but the agent cannot execute "
            "through this credential until resumed."
        ),
    )
    suspended_reason: str | None = Field(
        default=None,
        examples=["api_deleted"],
        description=(
            "Why the binding is suspended: `api_deleted` when the API the "
            "credential serves was deleted; null for an active binding or a "
            "manual suspension. Cleared on resume."
        ),
    )
    rule_set_id: str | None = Field(
        default=None,
        examples=[ex.RULE_SET_ID],
        description=(
            "Shared permission rule set this binding points at, if any. While "
            "attached, the set's ordered list is the binding's effective "
            "policy; null means the binding's inline rules apply."
        ),
    )
    expires_at: datetime | None = Field(
        default=None,
        examples=["2026-12-31T23:59:00Z"],
        description=(
            "When the binding stops authorizing calls (RFC 3339); null if it never "
            "expires. Independent of `suspended`."
        ),
    )
    renewal_period: IsoDurationResponse | None = Field(
        default=None,
        examples=["P30D"],
        description=(
            "How long each renewal grants (an ISO 8601 duration): `:renew` moves "
            "`expires_at` to now plus this. Null: a renewal cannot extend the end date."
        ),
    )
    expired: bool = Field(
        default=False,
        examples=[False],
        description=(
            "Whether any limit of the binding has been reached: the agent cannot execute "
            "through this credential until the binding is renewed."
        ),
    )
    expired_reason: GrantEndReason | None = Field(
        default=None,
        examples=[None],
        description=(
            "Which limit ended the binding while `expired` is true: `end_date`"
            " (`expires_at` passed), `idle` (unused for `max_idle_period`) or `uses`"
            " (no uses left). Null while the binding holds."
        ),
    )
    max_idle_period: IdlePeriodResponse | None = Field(
        default=None,
        examples=["P14D"],
        description=(
            "Idle limit (an ISO 8601 duration, e.g. P14D): the binding ends once it goes"
            " this long without a call."
            " Null when it has none."
        ),
    )
    idle_expires_at: datetime | None = Field(
        default=None,
        examples=["2026-12-31T23:59:00Z"],
        description=(
            "When the idle limit ends the binding if it is not used before then (RFC 3339);"
            " null without an idle limit."
        ),
    )
    idle_warning: bool = Field(
        default=False,
        examples=[False],
        description="Whether the agent's owner is warned before the binding ends (its end"
        " date or idle limit).",
    )
    after_expiry: AfterExpiry = Field(
        default=AfterExpiry.HOLD,
        examples=["hold"],
        description="What a call through the binding gets once it has ended: `hold` holds"
        " the first call for the owner to renew; `refuse` answers"
        " `403 credential_binding_expired`.",
    )
    max_quota: int | None = Field(
        default=None,
        examples=[1],
        description="How many calls the binding allows before it ends; null for unlimited.",
    )
    quota_remaining: int | None = Field(
        default=None,
        examples=[1],
        description="How many calls it still allows; null without a use count.",
    )
    last_attempted_use_at: datetime | None = Field(
        default=None,
        examples=["2026-02-03T14:05:00Z"],
        description=LAST_ATTEMPTED_USE_DESCRIPTION,
    )


class CredentialAgentListResponse(BaseModel):
    """Paginated list of agents directly bound to a credential."""

    data: list[CredentialAgentResponse] = Field(description="The page of bound agents.")
    has_more: bool = Field(
        description="Whether more results exist after this page.", examples=[True]
    )
    next_cursor: str | None = Field(
        default=None,
        description="Cursor for the next page; null when there are no more results.",
        examples=[ex.CURSOR],
    )


class RuleSetAttachRequest(BaseModel):
    """Point a direct agent↔credential binding at a shared rule set."""

    rule_set_id: str = Field(
        description="Id (`prs_…`) of the rule set to attach.", examples=[ex.RULE_SET_ID]
    )


class RuleSetCreateRequest(BaseModel):
    """Create a shared permission rule set (theme 5 phase 1, Q-04)."""

    name: str = Field(
        max_length=255, description="Unique human-readable name.", examples=["Stripe read-only"]
    )
    description: str | None = Field(
        default=None,
        max_length=1000,
        description="Optional free-text description of the set.",
        examples=["Allows GET requests to the Stripe API; denies everything else."],
    )
    rules: Annotated[list[PermissionRuleSchema], Field(max_length=100)] = Field(
        default_factory=list,
        description="Initial ordered rule list (first-match-wins, default-deny).",
    )


class RuleSetUpdateRequest(BaseModel):
    """Rename or re-describe a rule set."""

    name: str | None = Field(
        default=None,
        max_length=255,
        description="New unique name; omit to leave unchanged.",
        examples=["Stripe read-only"],
    )
    description: str | None = Field(
        default=None,
        max_length=1000,
        description="New description; omit to leave unchanged.",
        examples=["Allows GET requests to the Stripe API; denies everything else."],
    )


class RuleSetSummaryResponse(BaseModel):
    """Rule set list entry."""

    rule_set_id: str = Field(
        description="Unique ID of the rule set (`prs_…`).", examples=[ex.RULE_SET_ID]
    )
    name: str = Field(
        description="Unique human-readable name of the rule set.", examples=["Stripe read-only"]
    )
    description: str | None = Field(
        default=None,
        description="Free-text description of the rule set; null if unset.",
        examples=["Allows GET requests to the Stripe API; denies everything else."],
    )
    rule_count: int = Field(description="Number of rules in the set.", examples=[2])
    curated: bool = Field(
        examples=[True],
        description=(
            "True when an org admin created the set. A curated set can be attached by any "
            "caller allowed to write a binding's rules and edited only by an org admin; "
            "any other set is attachable and editable by its creator or an org admin."
        ),
    )
    created_by: str | None = Field(
        default=None,
        description="ID of the actor that created the rule set.",
        examples=[ex.USER_ID],
    )
    created_at: datetime = Field(
        description="When the rule set was created (RFC 3339).",
        examples=["2026-01-15T09:30:00Z"],
    )


class RuleSetResponse(BaseModel):
    """Rule set detail — the ordered rules plus its referencing-binding count."""

    rule_set_id: str = Field(
        description="Unique ID of the rule set (`prs_…`).", examples=[ex.RULE_SET_ID]
    )
    name: str = Field(
        description="Unique human-readable name of the rule set.", examples=["Stripe read-only"]
    )
    description: str | None = Field(
        default=None,
        description="Free-text description of the rule set; null if unset.",
        examples=["Allows GET requests to the Stripe API; denies everything else."],
    )
    rules: list[PermissionRuleReadSchema] = Field(
        description="Ordered rule list (first-match-wins, default-deny)."
    )
    binding_count: int = Field(
        description="How many agent-credential bindings currently point at this set.",
        examples=[3],
    )
    curated: bool = Field(
        examples=[True],
        description=(
            "True when an org admin created the set. A curated set can be attached by any "
            "caller allowed to write a binding's rules and edited only by an org admin; "
            "any other set is attachable and editable by its creator or an org admin."
        ),
    )
    created_by: str | None = Field(
        default=None,
        description="ID of the actor that created the rule set.",
        examples=[ex.USER_ID],
    )
    created_at: datetime = Field(
        description="When the rule set was created (RFC 3339).",
        examples=["2026-01-15T09:30:00Z"],
    )


class RuleSetListResponse(BaseModel):
    """Paginated list of rule sets."""

    data: list[RuleSetSummaryResponse] = Field(description="The page of rule sets.")
    has_more: bool = Field(
        description="Whether more results exist after this page.", examples=[True]
    )
    next_cursor: str | None = Field(
        default=None,
        description="Cursor for the next page; null when there are no more results.",
        examples=[ex.CURSOR],
    )

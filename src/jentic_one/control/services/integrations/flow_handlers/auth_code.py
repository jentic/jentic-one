"""Authorization-code (OAuth 2.0) handler for the connect-session state machine.

Owns the state-JWT signing done at confirm time, PKCE (RFC 7636) verifier
generation + persistence, and the server-side callback exchange. Between
confirm and callback the session sits in state=``polling``: the handler's
``poll`` reports pending, because completion is server-driven — the
human's browser lands on ``/credentials/oauth/callback`` after they
consent at the vendor.

Two OAuth-app sources are supported behind one seam (``SessionApp``):
* **Config** — writes the legacy ``oauth_client_credentials`` aux row at
  ``prepare`` time; ``complete_from_callback`` reads it back for the
  code exchange.
* **DB registration** — sets ``credentials.oauth_app_registration_id`` at
  ``prepare`` time; skips the aux row.
  ``complete_from_callback`` dereferences the shared registration via
  its ``authorization_code_details`` extension.

Refresh path stays on ``DirectOAuth2Provider``.
"""

from __future__ import annotations

import dataclasses
import secrets
from datetime import UTC, datetime
from typing import Any, ClassVar
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import structlog

from jentic_one.control.core.schema.connect_sessions import ConnectSession
from jentic_one.control.repos import CredentialRepository
from jentic_one.control.repos.connect_session_repo import ConnectSessionRepository
from jentic_one.control.repos.oauth_app_registration_repo import (
    OAuthAppRegistrationRepository,
)
from jentic_one.control.repos.oauth_client_credential_repo import (
    OAuthClientCredentialRepository,
)
from jentic_one.control.services.credentials.providers.base import ProviderError
from jentic_one.control.services.credentials.providers.oauth2 import parse_oauth_expires_in
from jentic_one.control.services.credentials.schemas.connect import ConnectState
from jentic_one.control.services.credentials.state import (
    OAUTH_CALLBACK_PATH,
    BrowserBindingClaim,
    encode_state,
    generate_nonce,
    pkce_challenge_s256,
)
from jentic_one.control.services.integrations.errors import ConnectSessionServiceError
from jentic_one.control.services.integrations.flow_handlers.base import (
    AuthCodeBeginResult,
    BeginResult,
    SuccessTokens,
)
from jentic_one.control.services.integrations.flow_handlers.session_app import SessionApp
from jentic_one.shared.config import bind_origin, resolved_control_egress
from jentic_one.shared.context import Context
from jentic_one.shared.crypto import (
    EncryptionContext,
    app_registration_client_secret_context,
    credential_client_secret_context,
)
from jentic_one.shared.http.idp_client import IdpResponse, IdpTransportError, idp_request
from jentic_one.shared.models.actors import actor_type_label_from_id
from jentic_one.shared.models.credentials import StoredCredentialType

_logger = structlog.get_logger(__name__)


class AuthCodeExchangeError(ConnectSessionServiceError):
    """Raised when the vendor token endpoint refuses the authorization code."""


class RegistrationInactiveError(ConnectSessionServiceError):
    """Raised when the credential references a disabled ``oauth_app_registrations`` row."""


#: ``credential.provider`` value shared with the existing DirectOAuth2Provider —
#: keeps refresh dispatch on the same code path (no broker changes needed).
_PROVIDER_ID = "direct_oauth2"

_ALLOWED_OAUTH_ERRORS: frozenset[str] = frozenset(
    {
        "invalid_request",
        "invalid_client",
        "invalid_grant",
        "unauthorized_client",
        "unsupported_grant_type",
        "invalid_scope",
        "access_denied",
        "server_error",
        "temporarily_unavailable",
    }
)


def _extract_oauth_error_slug(response: IdpResponse) -> str | None:
    """Extract a strictly allowlisted RFC 6749 error slug from a JSON error response."""
    if not response.body:
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    raw_error = body.get("error")
    if not isinstance(raw_error, str):
        return None
    slug = raw_error.strip().lower()
    return slug if slug in _ALLOWED_OAUTH_ERRORS else None


def _merge_authorize_url(base_url: str, params: dict[str, str]) -> str:
    """Merge *params* into *base_url*, overriding colliding endpoint query keys."""
    parts = urlsplit(base_url)
    existing = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key not in params
    ]
    merged = existing + list(params.items())
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(merged), parts.fragment))


def _parse_expires_in(raw: object) -> int:
    """Parse a bounded positive ``expires_in`` value for the embedded flow."""
    try:
        seconds = parse_oauth_expires_in(raw)
    except ProviderError as exc:
        raise AuthCodeExchangeError("invalid expires_in in token response") from exc
    return seconds


async def seal_client_secret(ctx: Context, app: SessionApp, *, credential_id: str) -> SessionApp:
    """Encrypt a config-source auth-code app's client secret for *credential_id*.

    Call before opening the transaction that runs
    :meth:`AuthCodeFlowHandler.prepare`, so encryption backend I/O never holds a
    connection or a row lock. Any other app (a DB registration or device
    flow) is returned unchanged.
    """
    if (
        app.flow_kind != "authorization_code"
        or app.registration_id is not None
        or app.client_secret_provider is None
    ):
        return app
    encrypted = await ctx.encryption.encrypt(
        await app.client_secret_provider(),
        context=credential_client_secret_context(credential_id),
    )
    return dataclasses.replace(app, encrypted_client_secret=encrypted)


class AuthCodeFlowHandler:
    """OAuth 2.0 authorization-code flow handler."""

    kind: ClassVar[str] = "authorization_code"
    stored_type: ClassVar[StoredCredentialType] = StoredCredentialType.OAUTH2_AUTHORIZATION_CODE
    provider_id: ClassVar[str] = _PROVIDER_ID

    def __init__(self, ctx: Context) -> None:
        self._ctx = ctx

    async def prepare(
        self,
        db_session: Any,
        *,
        credential_id: str,
        app: SessionApp,
        requested_scopes: list[str],
        created_by: str,
    ) -> None:
        if app.registration_id is not None:
            # Shared-registration path: stamp the FK on the credential row and
            # skip the legacy embedded aux write. All client material
            # is dereferenced through ``oauth_app_registrations`` at
            # complete-callback / refresh time.
            await CredentialRepository.set_oauth_app_registration(
                db_session, credential_id, registration_id=app.registration_id
            )
            return

        # Legacy embedded path — copy the operator-config OAuth app into
        # ``oauth_client_credentials`` (same schema a manually-created
        # direct_oauth2 credential uses).
        assert app.authorize_url is not None and app.token_url is not None, (
            "config-source SessionApp for authorization_code must carry authorize_url + token_url"
        )
        if app.encrypted_client_secret is None:
            # Encrypting here would wait on the encryption backend inside the
            # caller's write transaction; the caller seals it beforehand.
            raise ValueError(
                "config-source authorization_code app has no sealed client secret; "
                "call seal_client_secret before opening the transaction"
            )
        await OAuthClientCredentialRepository.create(
            db_session,
            credential_id=credential_id,
            token_url=app.token_url,
            client_id=app.client_id,
            encrypted_client_secret=app.encrypted_client_secret,
            authorize_url=app.authorize_url,
            scope=" ".join(requested_scopes) if requested_scopes else None,
            created_by=created_by,
        )

    async def begin(
        self,
        row: ConnectSession,
        *,
        app: SessionApp,
        confirmed_scopes: list[str],
        browser_binding: BrowserBindingClaim | None = None,
    ) -> BeginResult:
        assert app.authorize_url is not None, "authorize_url required for authorization_code"

        redirect_uri = self._redirect_uri()

        # PKCE (RFC 7636 §4.1): generate a fresh code_verifier and derive the
        # S256 code_challenge. Persist the verifier on the session row —
        # the state JWT transits the browser, so it is not a safe carrier
        # for the verifier. Older in-flight sessions that don't have a
        # verifier persisted will simply skip the ``code_verifier`` param at
        # exchange time (see ``complete_from_callback``), preserving legacy
        # behaviour for anything created before PKCE landed.
        code_verifier = secrets.token_urlsafe(64)[:96]
        code_challenge = pkce_challenge_s256(code_verifier)
        async with self._ctx.control_db.transaction() as session:
            await ConnectSessionRepository.update_fields(
                session, row.id, pkce_code_verifier=code_verifier
            )

        # Sign a state JWT that binds the callback back to this session +
        # actor. The ``sid`` claim is what the callback route uses to decide
        # "this belongs to a connect-session" rather than the standalone-
        # credential ConnectService path.
        connect_state = ConnectState(
            credential_id=row.credential_id,
            provider=_PROVIDER_ID,
            actor_id=row.initiator_actor_id,
            actor_type=actor_type_label_from_id(row.initiator_actor_id),
            issued_at=datetime.now(UTC),
            nonce=generate_nonce(),
            session_id=row.id,
            # The approver's browser — the one that goes to the vendor. An
            # unbound state is refused at the callback.
            browser_binding_hash=browser_binding.digest if browser_binding else None,
            browser_host=browser_binding.host if browser_binding else None,
        )
        state_secret = self._ctx.config.credentials.connect.state_secret.get_secret_value()
        ttl = self._ctx.config.credentials.connect.state_ttl_seconds
        signed_state = encode_state(state_secret, connect_state, ttl)

        params: dict[str, str] = {
            "response_type": "code",
            "client_id": app.client_id,
            "redirect_uri": redirect_uri,
            "state": signed_state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        if confirmed_scopes:
            params["scope"] = " ".join(confirmed_scopes)
        authorize_url = _merge_authorize_url(app.authorize_url, params)

        return AuthCodeBeginResult(authorize_url=authorize_url)

    async def on_finalise(
        self,
        db_session: Any,
        *,
        credential_id: str,
    ) -> None:
        # No per-session transient state to clear — the oauth_client_credentials
        # row (legacy path) is the credential's permanent auth-code descriptor,
        # and the DB-registration path has no aux row at all.
        return

    async def complete_from_callback(
        self,
        row: ConnectSession,
        *,
        code: str,
    ) -> SuccessTokens:
        """Exchange ``code`` for tokens at the vendor's token endpoint.

        Reads client material through the credential's
        ``oauth_app_registration_id`` when set (shared-registration path); else
        from the ``oauth_client_credentials`` row seeded at ``prepare`` time
        (legacy embedded path). Includes the PKCE ``code_verifier`` from the
        session row when present.
        """
        async with self._ctx.control_db.session() as session:
            credential = await CredentialRepository.get_by_id(session, row.credential_id)
            if credential is None:
                raise AuthCodeExchangeError(
                    f"credential {row.credential_id!r} not found for callback exchange"
                )

            client_id: str
            token_url: str
            encrypted_client_secret: str
            secret_context: EncryptionContext
            if credential.oauth_app_registration_id is not None:
                registration = await OAuthAppRegistrationRepository.get_by_id(
                    session, credential.oauth_app_registration_id
                )
                if registration is None or registration.authorization_code_details is None:
                    raise AuthCodeExchangeError(
                        "referenced oauth_app_registration is missing its "
                        "authorization_code_details extension"
                    )
                if not registration.is_active:
                    raise RegistrationInactiveError(
                        f"oauth_app_registration {registration.id!r} is inactive"
                    )
                client_id = registration.client_id
                token_url = registration.authorization_code_details.token_url
                encrypted_client_secret = (
                    registration.authorization_code_details.encrypted_client_secret
                )
                secret_context = app_registration_client_secret_context(registration.id)
            else:
                occ = await OAuthClientCredentialRepository.get_by_credential(
                    session, row.credential_id
                )
                if occ is None:
                    raise AuthCodeExchangeError(
                        f"no oauth_client_credentials for credential {row.credential_id!r}"
                    )
                client_id = occ.client_id
                token_url = occ.token_url
                encrypted_client_secret = occ.encrypted_client_secret
                secret_context = credential_client_secret_context(row.credential_id)

        client_secret = await self._ctx.encryption.decrypt(
            encrypted_client_secret, context=secret_context
        )
        redirect_uri = self._redirect_uri()

        payload = {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
        }
        if row.pkce_code_verifier:
            payload["code_verifier"] = row.pkce_code_verifier
        # ``idp_request`` re-validates the URL (SSRF guard), pins the
        # connection, and bounds the exchange by a total deadline and a body cap.
        egress = resolved_control_egress(self._ctx.config)
        try:
            response = await idp_request(
                "POST",
                token_url,
                egress=egress,
                data=payload,
                headers={"Accept": "application/json"},
            )
        except IdpTransportError as exc:
            if exc.kind == "unsafe_url":
                raise AuthCodeExchangeError(f"unsafe upstream URL: {exc.detail}") from None
            raise AuthCodeExchangeError(f"token endpoint {exc.kind}") from None
        if response.status_code != 200:
            _logger.warning(
                "auth_code.token_exchange_failed",
                status=response.status_code,
                error=_extract_oauth_error_slug(response),
            )
            raise AuthCodeExchangeError(f"token exchange failed: HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise AuthCodeExchangeError("token endpoint returned non-JSON") from exc
        if not isinstance(data, dict):
            raise AuthCodeExchangeError("token endpoint returned non-object JSON")

        access_token = data.get("access_token")
        if not isinstance(access_token, str) or not access_token.strip():
            raise AuthCodeExchangeError("token endpoint returned no access_token")

        expires_in = _parse_expires_in(data["expires_in"]) if "expires_in" in data else None

        refresh_token = data.get("refresh_token")
        scope_raw = data.get("scope")
        scope = scope_raw if isinstance(scope_raw, str) else None
        return SuccessTokens(
            access_token=access_token,
            refresh_token=refresh_token if isinstance(refresh_token, str) else None,
            expires_in=expires_in,
            scope=scope,
            # Auth-code: the server tells us what was granted.
            granted_scopes=scope.split() if scope else None,
            token_url=token_url,
        )

    def _redirect_uri(self) -> str:
        return platform_redirect_uri(self._ctx)


def platform_redirect_uri(ctx: Context) -> str:
    """Resolve the platform redirect URI, the same one standalone connect uses.

    An explicit ``credentials.providers.direct_oauth2.redirect_uri`` wins,
    so the vendor OAuth app only ever needs one redirect_uri whitelisted
    for both entry points (connect-session flow and standalone credential
    connect). Otherwise it derives from ``server.public_base_url`` (else
    the serving bind), as the web connect endpoint does; there's no request
    here to take an origin from. Deterministic, so the token exchange
    replays exactly what the authorize request sent (RFC 6749 §4.1.3).
    """
    provider_cfg = ctx.config.credentials.providers.get("direct_oauth2")
    configured = getattr(provider_cfg, "redirect_uri", None)
    if configured:
        return str(configured)
    config = ctx.config
    return f"{config.server.public_base_url or bind_origin(config)}{OAUTH_CALLBACK_PATH}"

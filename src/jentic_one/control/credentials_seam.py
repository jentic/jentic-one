"""Public credentials seam for in-process extensions.

An extension that runs in the same process as the control surface or the
broker uses this module to read stored credentials' headers and to keep
credentials of its own ("managed" credentials). It is the only supported way
for extension code to touch credentials: everything an extension needs is
exported here, so it imports nothing internal from ``jentic_one.control``.

Using a managed credential
--------------------------
``apply_credential`` attaches a credential the extension manages to an
outgoing ``httpx.Request`` and returns a new request; the input is never
changed. An API key goes in the header, query parameter or cookie stored with
it (the broker's own placement); a SigV4 credential signs the final method, URL
and body. No public function returns decrypted material: the secret exists only
inside the call.

Every use is scoped to the caller's ``ManagedBy`` marker: only a credential
whose stored marker equals it (``kind`` and ``ref``) is applied. A missing,
unmanaged or foreign-managed credential raises the same
``CredentialUnavailableError`` with reason ``"not found"``, so a forwarded id
reveals nothing about credentials the extension does not manage. The extension
still decides that its own caller may use the credential. It is a Python API
only: no route exposes it.

Managed credentials
-------------------
``create_managed_credential`` stores a credential with a ``ManagedBy`` marker
(the kind and id of the extension object that owns it). The marker is set at
creation and never changes; no HTTP request can set it. A managed credential:

- cannot be bound to an agent (409 ``credential_managed``) and is never offered
  as an existing credential in a connect session;
- is never resolved by the broker for an agent call, even when named by
  ``Jentic-Credential-Id``;
- returns 409 ``credential_managed`` on ``PATCH``/``DELETE /credentials/{id}``
  (an ``org:admin`` may still delete it) and on an OAuth reconnect
  (``POST /credentials/{id}/connect``), and no connect flow stores a grant on it;
- is changed or deleted only through ``update_managed_credential`` and
  ``delete_managed_credential`` with the same marker.

Create, update and delete run through the same service as the HTTP API, so
validation, owner scoping (``created_by`` is the identity passed in), audit
records (with ``*_rotated`` markers on a secret rotation) and broker cache
invalidation are identical. The seam never caches or logs secret material.

See ``docs/development/extending-jentic-one.md`` (Managed credentials).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import unquote, unquote_plus

import httpx

from jentic_one.control.core.schema.credentials import Credential
from jentic_one.control.core.schema.customer_api_keys import CustomerAPIKey
from jentic_one.control.core.schema.sigv4_credentials import Sigv4Credential
from jentic_one.control.repos import CredentialRepository
from jentic_one.control.services.credentials.errors import (
    CredentialManagedError,
    CredentialNotFoundError,
    InvalidCredentialInputError,
)
from jentic_one.control.services.credentials.mapping import to_wire
from jentic_one.control.services.credentials.schemas.credentials import (
    CredentialCreate,
    CredentialUpdate,
    ManagedBy,
    managed_by_of,
)
from jentic_one.control.services.credentials.schemas.provision import APIReference
from jentic_one.control.services.credentials.service import CredentialService
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.aws.sigv4 import SigV4Material, merge_signed_headers, sign_request
from jentic_one.shared.context import Context
from jentic_one.shared.credentials.placement import api_key_placement
from jentic_one.shared.crypto import DecryptionError
from jentic_one.shared.crypto.contexts import (
    FIELD_API_KEY,
    FIELD_SECRET_ACCESS_KEY,
    FIELD_SESSION_TOKEN,
    credential_secret_context,
)
from jentic_one.shared.http.injection import strip_colliding_query_params
from jentic_one.shared.models.credentials import CredentialType, StoredCredentialType
from jentic_one.shared.url_validation import reject_url_userinfo

__all__ = [
    "APIReference",
    "Credential",
    "CredentialCreate",
    "CredentialHeader",
    "CredentialManagedError",
    "CredentialNotFoundError",
    "CredentialType",
    "CredentialUnavailableError",
    "CredentialUpdate",
    "InvalidCredentialInputError",
    "ManagedBy",
    "apply_credential",
    "create_managed_credential",
    "delete_managed_credential",
    "get_credential_header",
    "update_managed_credential",
]

# The credential types ``apply_credential`` can apply.
_MATERIAL_TYPES = frozenset({CredentialType.API_KEY, CredentialType.SIGV4})


@dataclass(frozen=True, slots=True)
class CredentialHeader:
    """A credential's non-secret header. Never carries secret material.

    ``revision`` is the row's ``updated_at`` (``created_at`` when it was never
    updated): it moves on every persisted change, including a secret rotation,
    so it can key a cache of anything derived from the secret.
    """

    id: str
    type: str
    name: str
    api_vendor: str
    created_by: str | None
    active: bool
    state: str
    managed_by: ManagedBy | None
    revision: datetime


@dataclass(frozen=True, slots=True)
class _ApiKeyMaterial:
    """A decrypted API key and where the broker would inject it. Private.

    Carries **decrypted** secret material: it never leaves the seam.
    ``__repr__`` elides the key, like ``SigV4Material``.
    """

    key: str
    field_name: str
    location: str

    def __repr__(self) -> str:
        return (
            f"_ApiKeyMaterial(key='***', field_name={self.field_name!r}, "
            f"location={self.location!r})"
        )


class CredentialUnavailableError(Exception):
    """The credential cannot be applied: it is missing or not managed by the
    caller's marker (reason ``"not found"``), or it is the caller's own but
    inactive, not connected, of another type than expected, or its secret
    failed to decrypt.

    The message names the credential id and the reason, never secret material.
    """

    def __init__(self, credential_id: str, reason: str) -> None:
        super().__init__(f"Credential '{credential_id}' is unavailable: {reason}")
        self.credential_id = credential_id
        self.reason = reason


def _header(credential: Credential) -> CredentialHeader:
    return CredentialHeader(
        id=credential.id,
        type=to_wire(StoredCredentialType(credential.type)).value,
        name=credential.name,
        api_vendor=credential.api_vendor,
        created_by=credential.created_by,
        active=credential.active,
        state=credential.state,
        managed_by=managed_by_of(credential.managed_by_kind, credential.managed_by_ref),
        revision=credential.updated_at or credential.created_at,
    )


async def get_credential_header(ctx: Context, credential_id: str) -> CredentialHeader | None:
    """The credential's header, or ``None`` when no such credential exists.

    No identity check: the caller decides who may learn about the credential.
    """
    async with ctx.control_db.read_session() as session:
        credential = await CredentialRepository.get_header(session, credential_id)
        return _header(credential) if credential is not None else None


async def _resolve_material(
    ctx: Context,
    credential_id: str,
    *,
    managed_by: ManagedBy,
    expected_type: CredentialType,
) -> _ApiKeyMaterial | SigV4Material:
    """Decrypt the secret of a credential ``managed_by`` manages. Private.

    The marker check runs first: a missing, unmanaged or foreign-managed
    credential raises ``CredentialUnavailableError(id, "not found")`` before
    any other check. For the caller's own credential, applies the broker's own
    filter (``active`` and ``connected``) and checks the type against
    ``expected_type``. Nothing is cached or logged here. The decrypts run
    after the read session closes, so no pooled connection is held across a
    backend call.

    Raises ``TypeError`` when ``managed_by`` is not a ``ManagedBy`` (``None``
    must never match an unmanaged credential) and ``ValueError`` for an
    ``expected_type`` other than ``API_KEY`` and ``SIGV4``.
    """
    if not isinstance(managed_by, ManagedBy):
        raise TypeError("managed_by must be a ManagedBy")
    if expected_type not in _MATERIAL_TYPES:
        raise ValueError(f"No material is resolved for credential type '{expected_type}'")
    # Read the row and copy out what decrypting needs, then leave the session:
    # the decrypts are backend calls (network I/O on a remote backend), and a
    # pooled connection must not stay checked out across them.
    stored: CustomerAPIKey | Sigv4Credential | None
    async with ctx.control_db.read_session() as session:
        credential = await CredentialRepository.get_header(session, credential_id)
        # Marker first, one reason for every mismatch: no existence oracle.
        if (
            credential is None
            or managed_by_of(credential.managed_by_kind, credential.managed_by_ref) != managed_by
        ):
            raise CredentialUnavailableError(credential_id, "not found")
        if not credential.active:
            raise CredentialUnavailableError(credential_id, "inactive")
        if credential.state != "connected":
            raise CredentialUnavailableError(credential_id, "not connected")
        if to_wire(StoredCredentialType(credential.type)) != expected_type:
            raise CredentialUnavailableError(credential_id, f"not a {expected_type} credential")
        await CredentialRepository.load_material(session, [credential])
        if expected_type == CredentialType.API_KEY:
            stored = credential.customer_api_key
            if stored is None:
                raise CredentialUnavailableError(credential_id, "no stored key")
        else:
            stored = credential.sigv4_credential
            if stored is None:
                raise CredentialUnavailableError(credential_id, "no stored keys")
    # Loaded attributes stay readable after the session closes (it does not
    # expire them); nothing below touches a lazy relationship.
    try:
        if isinstance(stored, CustomerAPIKey):
            return _ApiKeyMaterial(
                key=await ctx.encryption.decrypt(
                    stored.encrypted_key,
                    context=credential_secret_context(credential_id, FIELD_API_KEY),
                ),
                field_name=stored.field_name,
                location=stored.location,
            )
        return SigV4Material(
            access_key_id=stored.access_key_id,
            secret_access_key=await ctx.encryption.decrypt(
                stored.encrypted_secret_access_key,
                context=credential_secret_context(credential_id, FIELD_SECRET_ACCESS_KEY),
            ),
            region=stored.region,
            service=stored.service,
            session_token=(
                await ctx.encryption.decrypt(
                    stored.encrypted_session_token,
                    context=credential_secret_context(credential_id, FIELD_SESSION_TOKEN),
                )
                if stored.encrypted_session_token
                else None
            ),
        )
    except DecryptionError:
        # ``from None``: the decryption error carries nothing the caller
        # needs, and the chain must not drag ciphertext context along.
        raise CredentialUnavailableError(credential_id, "decryption failed") from None


def _merge_cookie_header(inbound: str | None, cookies: Mapping[str, str]) -> str:
    """``inbound`` without the cookies named in ``cookies``, then ``name=value`` for each."""
    kept: list[str] = []
    for pair in (inbound or "").split(";"):
        pair = pair.strip()
        if not pair:
            continue
        name = pair.partition("=")[0].strip()
        if name in cookies or unquote(name) in cookies or unquote_plus(name) in cookies:
            continue
        kept.append(pair)
    kept.extend(f"{name}={value}" for name, value in cookies.items())
    return "; ".join(kept)


def _apply_material(
    request: httpx.Request, material: _ApiKeyMaterial | SigV4Material, body: bytes | None
) -> httpx.Request:
    """A new request carrying ``material``; ``request`` is left unchanged.

    ``body`` is the request's read content for SigV4 (its payload hash is
    signed) and ``None`` for an API key, whose request keeps the input's body
    stream. Raises ``UpstreamUrlInvalidError`` (a ``ValueError``) for a URL that
    carries userinfo, before anything is placed or signed.
    """
    reject_url_userinfo(str(request.url))
    headers = request.headers.copy()
    extensions = dict(request.extensions)
    if isinstance(material, _ApiKeyMaterial):
        header_values, query_params, cookies = api_key_placement(
            material.key, material.field_name, material.location
        )
        url = request.url
        if query_params:
            query = strip_colliding_query_params(url.query.decode("ascii"), query_params)
            url = url.copy_with(query=query.encode("ascii"))
        for name, value in header_values.items():
            headers[name] = value
        if cookies:
            inbound = "; ".join(headers.get_list("cookie")) or None
            headers["Cookie"] = _merge_cookie_header(inbound, cookies)
        return httpx.Request(
            request.method, url, headers=headers, stream=request.stream, extensions=extensions
        )
    payload = body or b""
    # The body is now a fixed byte string: send it with a length, not chunked.
    if "transfer-encoding" in headers:
        del headers["transfer-encoding"]
    # Send only what is signed. The signer signs the URL's host, so a caller's
    # Host is replaced by the one httpx derives from the URL (the broker drops a
    # caller's Host the same way). A caller's session token is dropped: the
    # signer adds the credential's own, if it has one.
    headers["Host"] = httpx.Request(request.method, request.url).headers["host"]
    if "x-amz-security-token" in headers:
        del headers["x-amz-security-token"]
    if payload or "content-length" in headers:
        headers["Content-Length"] = str(len(payload))
    sig_headers = sign_request(
        method=request.method, url=str(request.url), body=payload, material=material
    )
    return httpx.Request(
        request.method,
        request.url,
        headers=merge_signed_headers(headers, sig_headers),
        stream=httpx.ByteStream(payload),
        extensions=extensions,
    )


async def apply_credential(
    ctx: Context,
    credential_id: str,
    request: httpx.Request,
    *,
    managed_by: ManagedBy,
    expected_type: CredentialType,
) -> httpx.Request:
    """Return a copy of ``request`` with a credential ``managed_by`` manages applied.

    Only a credential whose stored marker equals ``managed_by`` (both ``kind``
    and ``ref``) is used; a missing, unmanaged or foreign-managed credential
    raises ``CredentialUnavailableError`` with reason ``"not found"``, before
    any other check. The caller's own credential must be ``active`` and
    ``connected`` and of ``expected_type`` (``CredentialType.API_KEY`` or
    ``CredentialType.SIGV4``), else ``CredentialUnavailableError`` names the
    reason.

    - **API key**: placed in the header, query parameter or cookie stored with
      it, as the broker places it. A caller query parameter or cookie of the
      same name is replaced; other query segments stay byte-exact.
    - **SigV4**: the body is read once (``await request.aread()``) and the final
      method, URL and body are signed; ``x-amz-security-token`` is added for a
      session token. A caller's ``Host`` is replaced by the URL's host and a
      caller's ``x-amz-security-token`` is dropped, so only signed values are
      sent. Build the request completely first: any change after this
      call breaks the signature. Call again on every retry (fresh
      ``x-amz-date``).

    The input request is never changed; its ``extensions`` carry over. Send the
    result with ``follow_redirects=False`` (or re-apply per hop): httpx keeps a
    custom header on a cross-origin redirect. Raises ``TypeError`` when
    ``managed_by`` is not a ``ManagedBy``, ``ValueError`` for another
    ``expected_type`` or a URL that carries userinfo.
    """
    if not isinstance(request, httpx.Request):
        raise TypeError("request must be an httpx.Request")
    material = await _resolve_material(
        ctx, credential_id, managed_by=managed_by, expected_type=expected_type
    )
    body = await request.aread() if isinstance(material, SigV4Material) else None
    return _apply_material(request, material, body)


async def _require_header(ctx: Context, credential_id: str) -> CredentialHeader:
    header = await get_credential_header(ctx, credential_id)
    if header is None:
        raise CredentialNotFoundError(credential_id)
    return header


async def create_managed_credential(
    ctx: Context, payload: CredentialCreate, *, identity: Identity, managed_by: ManagedBy
) -> CredentialHeader:
    """Create a credential managed by ``managed_by``, owned by ``identity``.

    Runs the same validation, audit and event path as ``POST /credentials``.
    Raises ``InvalidCredentialInputError`` (and the service's other errors)
    for an invalid payload.
    """
    view = await CredentialService(ctx).create(payload, identity=identity, managed_by=managed_by)
    return await _require_header(ctx, view.credential_id)


async def update_managed_credential(
    ctx: Context,
    credential_id: str,
    payload: CredentialUpdate,
    *,
    identity: Identity,
    managed_by: ManagedBy,
) -> CredentialHeader:
    """Update or rotate a credential this extension manages.

    ``managed_by`` must be the credential's own marker, else
    ``CredentialManagedError``. ``identity`` must be able to write the
    credential (its owner, or ``org:admin``), else ``CredentialNotFoundError``.
    A secret rotation is audited with ``*_rotated`` markers and invalidates the
    broker's caches, as ``PATCH /credentials/{id}`` does.
    """
    await CredentialService(ctx).update(
        credential_id, payload, identity=identity, managed_by=managed_by
    )
    return await _require_header(ctx, credential_id)


async def delete_managed_credential(
    ctx: Context, credential_id: str, *, identity: Identity, managed_by: ManagedBy
) -> bool:
    """Delete a credential this extension manages.

    Returns ``False`` when no credential with this id is visible to
    ``identity`` for writing (already gone, or not theirs), ``True`` once it
    is deleted. Raises ``CredentialManagedError`` when the credential does not
    carry ``managed_by``.
    """
    try:
        await CredentialService(ctx).delete(credential_id, identity=identity, managed_by=managed_by)
    except CredentialNotFoundError:
        return False
    return True

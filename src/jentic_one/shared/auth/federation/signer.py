"""Federation token signers: the protocol, the built-in PEM ES256 signer and the registry.

The seam builds the JWS itself (``b64url(header).b64url(payload)``) and asks
the signer only for the signature over those bytes, so a signer backed by a
remote key service (a KMS or an HSM) implements one async call and never hands
its private key to this process.

Signers are selected by name (``auth.federation.signer``). ``pem`` is built in
and signs with the first ``auth.federation.signing`` entry. An extension
registers another with :func:`register_federation_signer` at import time,
before the app is built; an unknown name fails at app assembly.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Callable, Mapping
from typing import Protocol, runtime_checkable

from pydantic import SecretStr

from jentic_one.shared.auth.federation.documents import federation_documents
from jentic_one.shared.auth.federation.errors import FederationConfigError
from jentic_one.shared.auth.jwks import CachedJWKSPublisher
from jentic_one.shared.config import FEDERATION_PEM_SIGNER, AuthConfig, FederationConfig
from jentic_one.shared.crypto.signing import (
    P256PrivateKey,
    ec_public_key_to_jwk,
    es256_sign,
    load_p256_private_key_pem,
)

__all__ = [
    "FederationSigner",
    "FederationSignerBuilder",
    "PemFederationSigner",
    "check_federation_signer",
    "get_federation_signer",
    "register_federation_signer",
    "registered_federation_signers",
    "verify_federation_signer",
]


@runtime_checkable
class FederationSigner(Protocol):
    """Signs federation tokens with one key.

    ``kid`` and ``alg`` go into the JWS header; ``public_jwk`` is the public
    half, as published in a JWKS. ``sign`` returns the JWS signature bytes for
    ``alg`` (for ES256 the raw 64-byte ``r || s``, not DER).
    """

    kid: str
    alg: str

    def public_jwk(self) -> dict[str, str]: ...

    async def sign(self, signing_input: bytes) -> bytes: ...


#: Builds a signer from the ``auth.federation`` section; called once per process
#: per distinct configuration.
FederationSignerBuilder = Callable[[FederationConfig], FederationSigner]


class PemFederationSigner:
    """ES256 signer over an in-process PEM EC P-256 private key."""

    alg = "ES256"

    def __init__(self, kid: str, private_key_pem: str) -> None:
        self.kid = kid
        self._key: P256PrivateKey = load_p256_private_key_pem(
            private_key_pem, label=f"federation signing key {kid!r}"
        )

    def __repr__(self) -> str:
        return f"PemFederationSigner(kid={self.kid!r})"

    def public_jwk(self) -> dict[str, str]:
        return ec_public_key_to_jwk(self._key.public_key(), self.kid)

    async def sign(self, signing_input: bytes) -> bytes:
        return es256_sign(self._key, signing_input)


def _build_pem(config: FederationConfig) -> FederationSigner:
    if not config.signing:
        raise FederationConfigError(
            "the pem federation signer needs auth.federation.signing on this process"
        )
    first = config.signing[0]
    return PemFederationSigner(first.kid, first.private_key_pem.get_secret_value())


_SIGNER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_KID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
#: JWK members that identify the key itself (EC and RSA); ``kid``/``alg``/``use`` excluded.
_KEY_MEMBERS = ("kty", "crv", "x", "y", "n", "e")
_BUILTIN: dict[str, FederationSignerBuilder] = {FEDERATION_PEM_SIGNER: _build_pem}
_REGISTRY: dict[str, FederationSignerBuilder] = dict(_BUILTIN)
#: One built signer per name: ``(config fingerprint, builder, signer)``. A
#: different ``auth.federation`` section (a key rotation, another key selected
#: by a custom builder) or a re-registered builder replaces the instance.
_BUILT: dict[str, tuple[str, FederationSignerBuilder, FederationSigner]] = {}
_LOCK = threading.Lock()


def _config_fingerprint(config: FederationConfig) -> str:
    """A digest of the whole ``auth.federation`` section, secrets included.

    A builder receives the whole section, so any field may select its key;
    hashing it (rather than keeping the secrets in a cache key) keeps no second
    copy of a private key in the cache.
    """

    def reveal(value: object) -> object:
        if isinstance(value, SecretStr):
            return value.get_secret_value()
        raise TypeError(type(value).__name__)

    canonical = json.dumps(config.model_dump(), default=reveal, sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def register_federation_signer(name: str, builder: FederationSignerBuilder) -> None:
    """Register a federation signer under ``name``, selectable as ``auth.federation.signer``.

    Call at import time, before the app is built. Idempotent for the same
    ``(name, builder)``.

    Raises:
        ValueError: ``name`` is not lowercase letters, digits, ``-`` and ``_``,
            is built in, or is already registered to another builder.
    """
    if not _SIGNER_NAME_RE.match(name):
        raise ValueError(
            f"invalid federation signer name {name!r}: use lowercase letters, digits, "
            "'-' and '_', starting with a letter or digit"
        )
    if name in _BUILTIN:
        raise ValueError(f"federation signer {name!r} is built in and cannot be re-registered")
    with _LOCK:
        existing = _REGISTRY.get(name)
        if existing is not None and existing is not builder:
            raise ValueError(f"federation signer {name!r} is already registered to {existing!r}")
        _REGISTRY[name] = builder


def registered_federation_signers() -> tuple[str, ...]:
    """The names ``auth.federation.signer`` may take, sorted."""
    with _LOCK:
        return tuple(sorted(_REGISTRY))


def unregister_federation_signer(name: str) -> None:
    """Remove a registered (non-built-in) signer and its built instances. For tests only."""
    if name in _BUILTIN:
        raise ValueError(f"federation signer {name!r} is built in and cannot be unregistered")
    with _LOCK:
        _REGISTRY.pop(name, None)
        _BUILT.pop(name, None)


def _lookup(name: str) -> FederationSignerBuilder:
    with _LOCK:
        builder = _REGISTRY.get(name)
        names = sorted(_REGISTRY)
    if builder is None:
        raise FederationConfigError(
            f"unknown federation signer {name!r} (auth.federation.signer); registered "
            f"signers: {', '.join(names)}. Register others with "
            "jentic_one.shared.auth.federation.register_federation_signer before the "
            "app is built."
        )
    return builder


def get_federation_signer(config: FederationConfig) -> FederationSigner:
    """The process's signer for ``config``, built on first use and then reused.

    The instance is reused only while the whole ``auth.federation`` section and
    the registered builder stay the same; any change builds a new one.

    Raises:
        FederationConfigError: the signer is unknown or its builder refused the config.
    """
    builder = _lookup(config.signer)
    fingerprint = _config_fingerprint(config)
    with _LOCK:
        cached = _BUILT.get(config.signer)
    if cached is not None and cached[0] == fingerprint and cached[1] is builder:
        return cached[2]
    try:
        signer = builder(config)
    except FederationConfigError:
        raise
    except Exception as exc:
        raise FederationConfigError(
            f"federation signer {config.signer!r} could not be built ({type(exc).__name__})"
        ) from exc
    with _LOCK:
        _BUILT[config.signer] = (fingerprint, builder, signer)
    return signer


def _key_material(jwk: Mapping[str, object]) -> tuple[object, ...]:
    return tuple(jwk.get(member) for member in _KEY_MEMBERS)


_login_jwks_cache: dict[str, list[dict[str, str]]] = {}


def _login_jwks(auth: AuthConfig) -> list[dict[str, str]]:
    """The public JWKs of ``auth.id_signing``, built once per distinct key set."""
    if not auth.id_signing:
        return []
    digest = hashlib.sha256(
        json.dumps(
            [(k.kid, k.private_key_pem.get_secret_value()) for k in auth.id_signing]
        ).encode()
    ).hexdigest()
    with _LOCK:
        cached = _login_jwks_cache.get(digest)
    if cached is None:
        cached = CachedJWKSPublisher(auth).get_jwks()["keys"]
        with _LOCK:
            _login_jwks_cache.clear()
            _login_jwks_cache[digest] = cached
    return cached


def verify_federation_signer(signer: FederationSigner, auth: AuthConfig) -> None:
    """Refuse a signer whose key is not the dedicated, published federation key.

    Checked before every mint, whatever the signer: its ``kid`` must be
    well-formed and must not be an ``auth.id_signing`` kid; its public key must
    not be an ``auth.id_signing`` key; and the federation JWKS must publish
    exactly that public key under that ``kid``, with the signer's ``alg``. So a
    relying party trusting the federation issuer can verify every token, and a
    login signing key can never sign one.

    Raises:
        FederationConfigError: one of the checks failed (no key material in the message).
    """
    kid = signer.kid
    if not isinstance(kid, str) or not _KID_RE.match(kid):
        raise FederationConfigError("the federation signer's kid must match [a-zA-Z0-9_-]+")
    try:
        material = _key_material(signer.public_jwk())
    except Exception as exc:
        raise FederationConfigError(
            f"the federation signer's public key is unavailable ({type(exc).__name__})"
        ) from exc
    login_jwks = _login_jwks(auth)
    if any(k["kid"] == kid for k in login_jwks):
        raise FederationConfigError(
            f"the federation signer's kid {kid!r} is an auth.id_signing kid"
        )
    if any(_key_material(k) == material for k in login_jwks):
        raise FederationConfigError(
            f"the federation signer {kid!r} uses an auth.id_signing key; "
            "federation keys must be dedicated"
        )
    # The exact document relying parties fetch (rendered once per key set).
    published = {
        k["kid"]: k for k in json.loads(federation_documents(auth.federation).jwks)["keys"]
    }
    expected = published.get(kid)
    if expected is None:
        raise FederationConfigError(
            f"the federation signer's kid {kid!r} is not in the federation JWKS "
            "(add its public key to auth.federation.published)"
        )
    if _key_material(expected) != material:
        raise FederationConfigError(
            f"the federation signer's public key differs from the published key {kid!r}"
        )
    if signer.alg != expected.get("alg"):
        raise FederationConfigError(
            f"the federation signer's alg {signer.alg!r} differs from the published "
            f"key's {expected.get('alg')!r}"
        )


def check_federation_signer(auth: AuthConfig) -> None:
    """Fail app assembly on an unusable federation signer while federation is enabled.

    The signer name must be registered. The built-in ``pem`` signer is built
    and verified only where ``signing`` keys are set (the minting process): a
    process that only serves the documents holds no private key. A registered
    signer is built and verified on first mint, so a process without access
    to its key service can still serve the documents.
    """
    config = auth.federation
    if not config.enabled:
        return
    _lookup(config.signer)
    if config.signer == FEDERATION_PEM_SIGNER and config.signing:
        verify_federation_signer(get_federation_signer(config), auth)

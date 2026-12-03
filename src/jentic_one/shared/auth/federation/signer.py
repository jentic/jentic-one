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

import re
import threading
from collections.abc import Callable
from typing import Protocol, runtime_checkable

from jentic_one.shared.auth.federation.errors import FederationConfigError
from jentic_one.shared.config import FEDERATION_PEM_SIGNER, FederationConfig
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
_BUILTIN: dict[str, FederationSignerBuilder] = {FEDERATION_PEM_SIGNER: _build_pem}
_REGISTRY: dict[str, FederationSignerBuilder] = dict(_BUILTIN)
_BUILT: dict[tuple[object, ...], FederationSigner] = {}
_LOCK = threading.Lock()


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
        for key in [k for k in _BUILT if k[0] == name]:
            del _BUILT[key]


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

    Raises:
        FederationConfigError: the signer is unknown or its builder refused the config.
    """
    builder = _lookup(config.signer)
    key: tuple[object, ...] = (
        config.signer,
        builder,
        tuple((k.kid, k.private_key_pem.get_secret_value()) for k in config.signing),
    )
    with _LOCK:
        signer = _BUILT.get(key)
    if signer is not None:
        return signer
    try:
        signer = builder(config)
    except FederationConfigError:
        raise
    except Exception as exc:
        raise FederationConfigError(
            f"federation signer {config.signer!r} could not be built ({type(exc).__name__})"
        ) from exc
    with _LOCK:
        return _BUILT.setdefault(key, signer)


def check_federation_signer(config: FederationConfig) -> None:
    """Fail app assembly on an unusable federation signer while federation is enabled.

    The signer name must be registered. The built-in ``pem`` signer is built
    only where ``signing`` are set (the minting process): a process that
    only serves the documents holds no private key. A registered signer is
    built on first mint, so a process without access to its key service can
    still serve the documents.
    """
    if not config.enabled:
        return
    _lookup(config.signer)
    if config.signer == FEDERATION_PEM_SIGNER and config.signing:
        get_federation_signer(config)

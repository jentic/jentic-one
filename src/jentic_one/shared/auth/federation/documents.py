"""The federation issuer's discovery document and JWKS, as the bytes served or published.

The routes (``auth/web/routers/federation.py``) and the ``jentic-one
federation-documents`` command both render through :func:`federation_documents`,
so a statically hosted copy is byte-identical to what the auth surface serves.
Both documents hold public material only.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from typing import Any

from jentic_one.shared.auth.jwks import build_federation_jwks
from jentic_one.shared.config import FederationConfig

__all__ = [
    "DISCOVERY_PATH",
    "JWKS_PATH",
    "FederationDocuments",
    "federation_documents",
]

#: Paths of the two documents relative to the issuer URL.
DISCOVERY_PATH = ".well-known/openid-configuration"
JWKS_PATH = "jwks.json"

_DEFAULT_ALG = "ES256"
_CLAIMS_SUPPORTED = ["iss", "sub", "aud", "iat", "nbf", "exp", "jti", "act"]


@dataclass(frozen=True)
class FederationDocuments:
    """The rendered documents (UTF-8 JSON bytes)."""

    discovery: bytes
    jwks: bytes

    def by_path(self) -> dict[str, bytes]:
        """The documents keyed by their path relative to the issuer."""
        return {DISCOVERY_PATH: self.discovery, JWKS_PATH: self.jwks}


def _render(doc: dict[str, Any]) -> bytes:
    return (json.dumps(doc, indent=2) + "\n").encode()


def _discovery(issuer: str, jwks: dict[str, list[dict[str, str]]]) -> dict[str, Any]:
    algs = sorted({key["alg"] for key in jwks["keys"] if key.get("alg")}) or [_DEFAULT_ALG]
    return {
        "issuer": issuer,
        "jwks_uri": f"{issuer}/{JWKS_PATH}",
        "response_types_supported": ["id_token"],
        "subject_types_supported": ["public"],
        "id_token_signing_alg_values_supported": algs,
        "claims_supported": _CLAIMS_SUPPORTED,
    }


_cache: dict[tuple[object, ...], FederationDocuments] = {}
_cache_lock = threading.Lock()


def _cache_key(config: FederationConfig) -> tuple[object, ...]:
    return (
        config.issuer,
        tuple((k.kid, k.public_pem) for k in config.published),
        tuple((k.kid, k.private_key_pem.get_secret_value()) for k in config.signing),
    )


def federation_documents(config: FederationConfig) -> FederationDocuments:
    """Render (once per distinct issuer and key set) the discovery document and the JWKS.

    Raises:
        ValueError: ``auth.federation.issuer`` is not set.
    """
    if not config.issuer:
        raise ValueError("auth.federation.issuer is not set")
    key = _cache_key(config)
    with _cache_lock:
        cached = _cache.get(key)
    if cached is not None:
        return cached
    jwks = build_federation_jwks(config)
    documents = FederationDocuments(
        discovery=_render(_discovery(config.issuer, jwks)), jwks=_render(jwks)
    )
    with _cache_lock:
        return _cache.setdefault(key, documents)

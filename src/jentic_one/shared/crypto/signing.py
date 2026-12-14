"""ES256 signing key management — loads PEM keys and produces JWK representations.

This module is permitted to import ``cryptography`` (exempted in the arch test
alongside encryption.py). All other code needing EC key operations must use
this facade.
"""

from __future__ import annotations

import base64
import hashlib

from cryptography.hazmat.primitives.asymmetric.ec import (
    ECDSA,
    SECP256R1,
    EllipticCurvePrivateKey,
    EllipticCurvePublicKey,
)
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
    load_pem_private_key,
    load_pem_public_key,
)

from jentic_one.shared.config import SigningKeyConfig

#: An EC P-256 private key, for callers outside this facade that hold one.
P256PrivateKey = EllipticCurvePrivateKey


def load_es256_private_key(key_config: SigningKeyConfig) -> EllipticCurvePrivateKey:
    """Load and validate an ES256 private key from PEM config."""
    pem_bytes = key_config.private_key_pem.get_secret_value().encode()
    key = load_pem_private_key(pem_bytes, password=None)
    if not isinstance(key, EllipticCurvePrivateKey):
        raise ValueError(f"Key '{key_config.kid}' is not an EC private key")
    if not isinstance(key.curve, SECP256R1):
        raise ValueError(f"Key '{key_config.kid}' must use P-256 curve for ES256")
    return key


def load_p256_private_key_pem(pem: str, *, label: str) -> EllipticCurvePrivateKey:
    """Load an unencrypted PEM EC P-256 private key; ``label`` names it in errors.

    Raises ``ValueError`` (never echoing the key material) when the PEM does not
    parse, is not an EC key, or is not on P-256.
    """
    try:
        key = load_pem_private_key(pem.encode(), password=None)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{label}: not a valid unencrypted PEM private key") from exc
    if not isinstance(key, EllipticCurvePrivateKey) or not isinstance(key.curve, SECP256R1):
        raise ValueError(f"{label}: must be an EC P-256 private key")
    return key


def load_p256_public_key_pem(pem: str, *, label: str) -> EllipticCurvePublicKey:
    """Load a PEM (SubjectPublicKeyInfo) EC P-256 public key; ``label`` names it in errors."""
    try:
        key = load_pem_public_key(pem.encode())
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{label}: not a valid PEM public key") from exc
    if not isinstance(key, EllipticCurvePublicKey) or not isinstance(key.curve, SECP256R1):
        raise ValueError(f"{label}: must be an EC P-256 public key")
    return key


def public_key_spki_fingerprint(pub: EllipticCurvePublicKey) -> str:
    """SHA-256 fingerprint of a public key's SPKI (same value as for its private key)."""
    spki = pub.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(spki).hexdigest()


def es256_sign(key: EllipticCurvePrivateKey, signing_input: bytes) -> bytes:
    """ES256-sign ``signing_input`` and return the raw ``r || s`` JWS signature (64 bytes).

    ``cryptography`` returns a DER-encoded ECDSA signature; JWS (RFC 7518 §3.4)
    needs the two 32-byte big-endian integers concatenated instead.
    """
    der = key.sign(signing_input, ECDSA(SHA256()))
    r, s = decode_dss_signature(der)
    return r.to_bytes(32, byteorder="big") + s.to_bytes(32, byteorder="big")


def signing_key_spki_fingerprint(pem: str) -> str:
    """SHA-256 fingerprint of the public-key SPKI, stable across PEM encodings."""
    key = load_pem_private_key(pem.encode(), password=None)
    spki = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(spki).hexdigest()


def ec_public_key_to_jwk(pub: EllipticCurvePublicKey, kid: str) -> dict[str, str]:
    """Convert an EC public key to a JWK dict suitable for JWKS publication."""
    numbers = pub.public_numbers()
    x_bytes = numbers.x.to_bytes(32, byteorder="big")
    y_bytes = numbers.y.to_bytes(32, byteorder="big")
    return {
        "kty": "EC",
        "crv": "P-256",
        "use": "sig",
        "alg": "ES256",
        "kid": kid,
        "x": base64.urlsafe_b64encode(x_bytes).rstrip(b"=").decode(),
        "y": base64.urlsafe_b64encode(y_bytes).rstrip(b"=").decode(),
    }

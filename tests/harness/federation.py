"""Test helpers for workload identity federation: throwaway P-256 keys and configs."""

from __future__ import annotations

from typing import Any

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from jentic_one.shared.config import (
    AppConfig,
    FederationConfig,
    FederationPublishedKeyConfig,
    FederationSigningKeyConfig,
)

ISSUER = "https://id.example.com/federation/test"
AUDIENCE = "sts.amazonaws.com"


def p256_keypair() -> tuple[str, str]:
    """A fresh EC P-256 key as ``(private PKCS#8 PEM, public SPKI PEM)``."""
    key = ec.generate_private_key(ec.SECP256R1())
    private_pem = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()
    public_pem = (
        key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode()
    )
    return private_pem, public_pem


def signing_key(kid: str, private_pem: str) -> FederationSigningKeyConfig:
    return FederationSigningKeyConfig.model_validate({"kid": kid, "private_key_pem": private_pem})


def published_key(kid: str, public_pem: str) -> FederationPublishedKeyConfig:
    return FederationPublishedKeyConfig(kid=kid, public_pem=public_pem)


def federation_config(**overrides: Any) -> FederationConfig:
    """An enabled federation config with one fresh signing key unless overridden."""
    values: dict[str, Any] = {"enabled": True, "issuer": ISSUER}
    if "signing" not in overrides and "published" not in overrides:
        private_pem, _ = p256_keypair()
        values["signing"] = [{"kid": "fed-1", "private_key_pem": private_pem}]
    values.update(overrides)
    return FederationConfig.model_validate(values)


def with_federation(config: AppConfig, federation: FederationConfig) -> AppConfig:
    """``config`` with ``auth.federation`` replaced (validators already ran on ``federation``)."""
    auth = config.auth.model_copy(update={"federation": federation})
    return config.model_copy(update={"auth": auth})

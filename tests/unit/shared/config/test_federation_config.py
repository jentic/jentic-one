"""Unit tests for ``auth.federation`` (workload identity federation config)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from jentic_one.shared.config import AuthConfig, ConfigError, FederationConfig, load_config
from tests.harness.federation import ISSUER, federation_config, p256_keypair

#: A complete base config (no external services); env vars layer on top.
_BASE_CONFIG = Path(__file__).resolve().parents[4] / "config" / "local-sqlite.yaml"

#: Synthetic, unparseable key material for the refusal tests.
_NOT_A_PEM = "not a pem"
_BOGUS_PEM = (
    "-----BEGIN PRIVATE KEY-----\n"  # pragma: allowlist secret
    "c2VjcmV0LW1hdGVyaWFs\n-----END PRIVATE KEY-----\n"
)


def test_defaults_are_off_with_sts_audience() -> None:
    config = FederationConfig()
    assert config.enabled is False
    assert config.issuer == ""
    assert config.serve_discovery is False
    assert config.signer == "pem"
    assert config.signing == []
    assert config.published == []
    assert config.allowed_audiences == ["sts.amazonaws.com"]
    assert config.max_ttl_seconds == 900
    assert AuthConfig().federation == config


@pytest.mark.parametrize(
    "issuer",
    [
        "https://id.example.com",
        "https://id.example.com/federation/aws",
        "https://id.example.com:8443/deep/path/v1",
    ],
)
def test_issuer_accepts_https_with_or_without_path(issuer: str) -> None:
    assert federation_config(issuer=issuer).issuer == issuer


@pytest.mark.parametrize(
    ("issuer", "message"),
    [
        ("http://id.example.com/federation/aws", "https"),
        ("id.example.com/federation/aws", "https"),
        ("https://id.example.com/federation/aws/", "slash"),
        ("https://id.example.com/", "slash"),
        ("https://id.example.com/x?y=1", "query"),
        ("https://id.example.com/x#frag", "fragment"),
        ("https://user:pw@id.example.com/x", "userinfo"),  # pragma: allowlist secret
    ],
)
def test_issuer_rejects_malformed(issuer: str, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        federation_config(issuer=issuer)


def test_enabled_requires_issuer() -> None:
    with pytest.raises(ValidationError, match="issuer is required"):
        FederationConfig(enabled=True)


@pytest.mark.parametrize(
    "issuer",
    ["https://id.example.com/federation/aws", "https://id.example.com/federation/a-1"],
)
def test_serve_discovery_accepts_federation_path(issuer: str) -> None:
    assert federation_config(issuer=issuer, serve_discovery=True).serve_discovery is True


@pytest.mark.parametrize(
    "issuer",
    [
        "https://id.example.com",
        "https://id.example.com/other/aws",
        "https://id.example.com/federation/aws/extra",
        "https://id.example.com/federation/AWS",
        "https://id.example.com/federation/",
    ],
)
def test_serve_discovery_requires_federation_path(issuer: str) -> None:
    with pytest.raises(ValidationError):
        federation_config(issuer=issuer, serve_discovery=True)


def test_allowed_audiences_must_not_be_empty_when_enabled() -> None:
    with pytest.raises(ValidationError, match="allowed_audiences"):
        federation_config(allowed_audiences=[])
    with pytest.raises(ValidationError, match="must not be empty"):
        federation_config(allowed_audiences=["sts.amazonaws.com", " "])


def test_allowed_audiences_accepts_csv() -> None:
    config = federation_config(allowed_audiences="sts.amazonaws.com, api://relying-party")
    assert config.allowed_audiences == ["sts.amazonaws.com", "api://relying-party"]


@pytest.mark.parametrize("ttl", [59, 3601])
def test_max_ttl_bounds(ttl: int) -> None:
    with pytest.raises(ValidationError):
        federation_config(max_ttl_seconds=ttl)


def test_signing_key_must_be_p256() -> None:
    with pytest.raises(ValidationError, match="private key"):
        federation_config(signing=[{"kid": "k", "private_key_pem": _NOT_A_PEM}])


def test_signing_key_error_does_not_echo_material() -> None:
    bogus = _BOGUS_PEM
    with pytest.raises(ValidationError) as exc_info:
        federation_config(signing=[{"kid": "k", "private_key_pem": bogus}])
    assert "c2VjcmV0LW1hdGVyaWFs" not in str(exc_info.value)


def test_published_key_must_be_p256_public() -> None:
    private_pem, _ = p256_keypair()
    with pytest.raises(ValidationError, match="public key"):
        federation_config(published=[{"kid": "k", "public_pem": private_pem}])


def test_kid_shape() -> None:
    private_pem, public_pem = p256_keypair()
    with pytest.raises(ValidationError, match="kid"):
        federation_config(signing=[{"kid": "bad kid", "private_key_pem": private_pem}])
    with pytest.raises(ValidationError, match="kid"):
        federation_config(published=[{"kid": "bad/kid", "public_pem": public_pem}])


def test_duplicate_kids_refused() -> None:
    a, _ = p256_keypair()
    b, _ = p256_keypair()
    with pytest.raises(ValidationError, match="duplicate kid"):
        federation_config(
            signing=[{"kid": "k", "private_key_pem": a}, {"kid": "k", "private_key_pem": b}]
        )
    _, pa = p256_keypair()
    _, pb = p256_keypair()
    with pytest.raises(ValidationError, match="duplicate kid"):
        federation_config(
            published=[{"kid": "k", "public_pem": pa}, {"kid": "k", "public_pem": pb}]
        )


def test_same_kid_in_signing_and_published_must_be_same_key() -> None:
    private_pem, public_pem = p256_keypair()
    config = federation_config(
        signing=[{"kid": "k", "private_key_pem": private_pem}],
        published=[{"kid": "k", "public_pem": public_pem}],
    )
    assert config.signing[0].kid == config.published[0].kid
    _, other_public = p256_keypair()
    with pytest.raises(ValidationError, match="different keys"):
        federation_config(
            signing=[{"kid": "k", "private_key_pem": private_pem}],
            published=[{"kid": "k", "public_pem": other_public}],
        )


def test_published_only_config_is_valid() -> None:
    _, public_pem = p256_keypair()
    config = federation_config(published=[{"kid": "k", "public_pem": public_pem}])
    assert config.signing == []


def _auth(id_private: str, federation: dict[str, object]) -> AuthConfig:
    return AuthConfig.model_validate(
        {
            "id_signing": [{"kid": "login-1", "private_key_pem": id_private}],
            "federation": {"enabled": True, "issuer": ISSUER, **federation},
        }
    )


def test_refuses_reuse_of_id_signing_key_material() -> None:
    id_private, id_public = p256_keypair()
    with pytest.raises(ValidationError, match=r"is an auth\.id_signing key"):
        _auth(id_private, {"signing": [{"kid": "fed-1", "private_key_pem": id_private}]})
    with pytest.raises(ValidationError, match=r"is an auth\.id_signing key"):
        _auth(id_private, {"published": [{"kid": "fed-1", "public_pem": id_public}]})


def test_refuses_reuse_of_id_signing_kid() -> None:
    id_private, _ = p256_keypair()
    fed_private, _ = p256_keypair()
    with pytest.raises(ValidationError, match=r"reuses an auth\.id_signing kid"):
        _auth(id_private, {"signing": [{"kid": "login-1", "private_key_pem": fed_private}]})


def test_dedicated_keys_accepted_next_to_id_signing() -> None:
    id_private, _ = p256_keypair()
    fed_private, _ = p256_keypair()
    auth = _auth(id_private, {"signing": [{"kid": "fed-1", "private_key_pem": fed_private}]})
    assert auth.federation.signing[0].kid == "fed-1"


def test_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    private_pem, public_pem = p256_keypair()
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__ENABLED", "true")
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__ISSUER", "https://id.example.com/federation/aws")
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__SERVE_DISCOVERY", "true")
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__SIGNING__0__KID", "fed-1")
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__SIGNING__0__PRIVATE_KEY_PEM", private_pem)
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__PUBLISHED__0__KID", "fed-0")
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__PUBLISHED__0__PUBLIC_PEM", public_pem)
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__ALLOWED_AUDIENCES", "sts.amazonaws.com,other")
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__MAX_TTL_SECONDS", "600")
    federation = load_config(_BASE_CONFIG).auth.federation
    assert federation.enabled is True
    assert federation.issuer == "https://id.example.com/federation/aws"
    assert federation.serve_discovery is True
    assert [k.kid for k in federation.signing] == ["fed-1"]
    assert [k.kid for k in federation.published] == ["fed-0"]
    assert federation.allowed_audiences == ["sts.amazonaws.com", "other"]
    assert federation.max_ttl_seconds == 600


def test_env_override_invalid_issuer_fails_load(monkeypatch: pytest.MonkeyPatch) -> None:
    load_config(_BASE_CONFIG)  # the base config alone loads
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__ISSUER", "http://id.example.com")
    with pytest.raises(ConfigError, match="https"):
        load_config(_BASE_CONFIG)

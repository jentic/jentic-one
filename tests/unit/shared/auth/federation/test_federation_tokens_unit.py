"""Unit tests for the federation signer and the mint checks that run before the subject check.

The full mint (subject check against a real ``users`` row, signature verified
against the published JWKS) is covered by
``tests/integration/shared/auth/test_federation_mint.py``.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import jwt
import pytest
from structlog.testing import capture_logs
from tests.harness.federation import AUDIENCE, federation_config, p256_keypair, with_federation

from jentic_one.shared.auth.federation import (
    AWS_TAGS_CLAIM,
    FederationAudienceError,
    FederationClaimsError,
    FederationConfigError,
    FederationDisabledError,
    FederationSubjectError,
    FederationTtlError,
    aws_session_tags_claim,
    mint_federation_token,
    register_federation_signer,
)
from jentic_one.shared.auth.federation.signer import (
    PemFederationSigner,
    check_federation_signer,
    get_federation_signer,
    registered_federation_signers,
    unregister_federation_signer,
    verify_federation_signer,
)
from jentic_one.shared.auth.jwks import build_federation_jwks
from jentic_one.shared.config import AuthConfig, FederationConfig, load_config
from jentic_one.shared.context import Context

_BASE_CONFIG = Path(__file__).resolve().parents[5] / "config" / "local-sqlite.yaml"


def _ctx(federation: FederationConfig) -> Context:
    # Never connected: every check below refuses before the subject check reads the DB.
    return Context(with_federation(load_config(_BASE_CONFIG), federation))


@pytest.fixture()
def fake_signer_name() -> Iterator[str]:
    yield "fake-remote"
    unregister_federation_signer("fake-remote")


async def test_pem_signer_signature_verifies_against_its_jwk() -> None:
    private_pem, _ = p256_keypair()
    signer = PemFederationSigner("fed-1", private_pem)
    assert signer.alg == "ES256"
    assert "PRIVATE" not in repr(signer)
    header = base64.urlsafe_b64encode(b'{"alg":"ES256","kid":"fed-1"}').rstrip(b"=")
    payload = base64.urlsafe_b64encode(b'{"sub":"x"}').rstrip(b"=")
    signing_input = header + b"." + payload
    signature = await signer.sign(signing_input)
    assert len(signature) == 64  # raw r || s, not DER
    token = (signing_input + b"." + base64.urlsafe_b64encode(signature).rstrip(b"=")).decode()
    key = jwt.PyJWK(signer.public_jwk()).key
    assert jwt.decode(token, key=key, algorithms=["ES256"]) == {"sub": "x"}


def test_jwks_contains_published_then_signing_public_halves_only() -> None:
    private_pem, public_pem = p256_keypair()
    other_private, _ = p256_keypair()
    config = federation_config(
        published=[{"kid": "old", "public_pem": public_pem}],
        signing=[
            {"kid": "new", "private_key_pem": other_private},
            {"kid": "old", "private_key_pem": private_pem},
        ],
    )
    jwks = build_federation_jwks(config)
    assert [k["kid"] for k in jwks["keys"]] == ["old", "new"]
    for key in jwks["keys"]:
        assert set(key) == {"kty", "crv", "use", "alg", "kid", "x", "y"}
        assert key["alg"] == "ES256"


def test_signer_registry_rejects_bad_names_and_builtin() -> None:
    with pytest.raises(ValueError, match="invalid"):
        register_federation_signer("Bad Name", lambda config: PemFederationSigner("k", ""))
    with pytest.raises(ValueError, match="built in"):
        register_federation_signer("pem", lambda config: PemFederationSigner("k", ""))
    assert "pem" in registered_federation_signers()


def test_unknown_signer_fails_assembly_check() -> None:
    config = federation_config(signer="nope")
    with pytest.raises(FederationConfigError, match="registered signers: pem"):
        check_federation_signer(AuthConfig(federation=config))
    # Disabled federation checks nothing.
    check_federation_signer(AuthConfig(federation=FederationConfig(signer="nope")))


def test_pem_signer_without_keys_is_fine_for_a_serving_process() -> None:
    _, public_pem = p256_keypair()
    config = federation_config(published=[{"kid": "k", "public_pem": public_pem}])
    check_federation_signer(AuthConfig(federation=config))  # documents only: no private key
    with pytest.raises(FederationConfigError, match="signing"):
        get_federation_signer(config)


def test_signer_is_built_once_per_config(fake_signer_name: str) -> None:
    built: list[FederationConfig] = []
    private_pem, _ = p256_keypair()

    def builder(config: FederationConfig) -> PemFederationSigner:
        built.append(config)
        return PemFederationSigner("remote-1", private_pem)

    register_federation_signer(fake_signer_name, builder)
    register_federation_signer(fake_signer_name, builder)  # idempotent
    with pytest.raises(ValueError, match="already registered"):
        register_federation_signer(fake_signer_name, lambda config: builder(config))
    config = federation_config(signer=fake_signer_name, signing=[])
    first = get_federation_signer(config)
    assert get_federation_signer(config) is first
    assert len(built) == 1


@pytest.mark.parametrize(
    ("overrides", "kwargs", "error"),
    [
        ({"enabled": False}, {}, FederationDisabledError),
        ({}, {"audience": "https://elsewhere.example"}, FederationAudienceError),
        ({}, {"ttl_seconds": 59}, FederationTtlError),
        ({"max_ttl_seconds": 600}, {"ttl_seconds": 601}, FederationTtlError),
        ({}, {"extra_claims": {"sub": "usr_other"}}, FederationClaimsError),
        ({}, {"extra_claims": {"act": {"sub": "x"}}}, FederationClaimsError),
        ({}, {"extra_claims": {"exp": 1}}, FederationClaimsError),
        ({}, {"subject": "agnt_0123"}, FederationSubjectError),
    ],
)
async def test_mint_refusals_before_the_database(
    overrides: dict[str, Any], kwargs: dict[str, Any], error: type[Exception]
) -> None:
    values: dict[str, Any] = {"issuer": "https://id.example.com/federation/test"}
    values.update(overrides)
    federation = federation_config(**values)
    call: dict[str, Any] = {"subject": "usr_0123", "audience": AUDIENCE, "ttl_seconds": 300}
    call.update(kwargs)
    with capture_logs() as logs, pytest.raises(error):
        await mint_federation_token(_ctx(federation), **call)
    refused = [entry for entry in logs if entry["event"] == "federation_token_refused"]
    assert len(refused) == 1
    # An audience outside the allow-list never becomes a metric/log label.
    assert refused[0]["aud"] in {AUDIENCE, "other"}


async def test_unknown_signer_refused_at_mint() -> None:
    with pytest.raises(FederationConfigError):
        await mint_federation_token(
            _ctx(federation_config(signer="nope")),
            subject="usr_0123",
            audience=AUDIENCE,
            ttl_seconds=300,
        )


def test_aws_session_tags_claim_shape() -> None:
    claim = aws_session_tags_claim({"team": "a", "user": "usr_1"}, transitive=["team"])
    assert claim == {
        "principal_tags": {"team": ["a"], "user": ["usr_1"]},
        "transitive_tag_keys": ["team"],
    }
    assert aws_session_tags_claim({"k": ""}) == {"principal_tags": {"k": [""]}}
    assert AWS_TAGS_CLAIM == "https://aws.amazon.com/tags"


@pytest.mark.parametrize(
    ("tags", "transitive"),
    [
        ({f"k{i}": "v" for i in range(51)}, ()),
        ({"k" * 129: "v"}, ()),
        ({"": "v"}, ()),
        ({"k": "v" * 257}, ()),
        ({"aws:k": "v"}, ()),
        ({"AWS:k": "v"}, ()),
        ({"k!": "v"}, ()),
        ({"k": "v#"}, ()),
        ({"Team": "a", "team": "b"}, ()),
        ({"k": "v"}, ("other",)),
    ],
)
def test_aws_session_tags_claim_limits(tags: dict[str, str], transitive: tuple[str, ...]) -> None:
    with pytest.raises(FederationClaimsError):
        aws_session_tags_claim(tags, transitive)


def test_aws_session_tags_claim_accepts_limits() -> None:
    tags = {f"k{i}": "v" for i in range(50)}
    tags["k0"] = "v" * 256
    tags["k" * 128] = tags.pop("k1")
    assert len(aws_session_tags_claim(tags)["principal_tags"]) == 50
    assert aws_session_tags_claim({"a.b:c/d=e+f-g@h i_j": "Ünïcödé 1"})


# --- The signer must hold the dedicated, published federation key ----------------


class _StaticSigner:
    """A custom signer over a given PEM key, with a free ``kid`` and ``alg``."""

    def __init__(self, kid: str, private_pem: str, alg: str = "ES256") -> None:
        self._inner = PemFederationSigner("unused", private_pem)
        self.kid = kid
        self.alg = alg

    def public_jwk(self) -> dict[str, str]:
        return {**self._inner.public_jwk(), "kid": self.kid}

    async def sign(self, signing_input: bytes) -> bytes:
        return await self._inner.sign(signing_input)


def _auth_with_login_key() -> tuple[AuthConfig, str, str]:
    """An auth config whose federation publishes an unrelated key; returns the login PEM."""
    login_private, _ = p256_keypair()
    _, published_public = p256_keypair()
    auth = AuthConfig.model_validate(
        {
            "id_signing": [{"kid": "login-1", "private_key_pem": login_private}],
            "federation": {
                "enabled": True,
                "issuer": "https://id.example.com/federation/test",
                "signer": "fake-remote",
                "published": [{"kid": "fed-1", "public_pem": published_public}],
            },
        }
    )
    return auth, login_private, published_public


async def _mint_with(auth: AuthConfig) -> None:
    ctx = Context(load_config(_BASE_CONFIG).model_copy(update={"auth": auth}))
    await mint_federation_token(ctx, subject="usr_0123", audience=AUDIENCE, ttl_seconds=300)


@pytest.mark.parametrize("kid", ["fed-1", "login-1", "other"])
async def test_custom_signer_with_the_login_key_is_refused(fake_signer_name: str, kid: str) -> None:
    """Regression: a custom signer holding the login key cannot mint, whatever kid it claims."""
    auth, login_private, _ = _auth_with_login_key()
    register_federation_signer(fake_signer_name, lambda config: _StaticSigner(kid, login_private))
    with capture_logs() as logs, pytest.raises(FederationConfigError, match="id_signing"):
        await _mint_with(auth)
    (refused,) = [e for e in logs if e["event"] == "federation_token_refused"]
    assert refused["reason"] == "config_error"
    assert not [e for e in logs if e["event"] == "federation_token_minted"]


async def test_custom_signer_key_must_be_published(fake_signer_name: str) -> None:
    auth, _, _ = _auth_with_login_key()
    unrelated_private, _ = p256_keypair()
    register_federation_signer(
        fake_signer_name, lambda config: _StaticSigner("fed-2", unrelated_private)
    )
    with pytest.raises(FederationConfigError, match="not in the federation JWKS"):
        await _mint_with(auth)


async def test_custom_signer_key_must_match_the_published_key(fake_signer_name: str) -> None:
    auth, _, _ = _auth_with_login_key()
    unrelated_private, _ = p256_keypair()
    register_federation_signer(
        fake_signer_name, lambda config: _StaticSigner("fed-1", unrelated_private)
    )
    with pytest.raises(FederationConfigError, match="differs from the published key"):
        await _mint_with(auth)


def _matching_auth(alg: str, kid: str = "fed-1") -> tuple[AuthConfig, _StaticSigner]:
    private_pem, public_pem = p256_keypair()
    auth = AuthConfig(
        federation=federation_config(
            signer="fake-remote", published=[{"kid": "fed-1", "public_pem": public_pem}]
        )
    )
    return auth, _StaticSigner(kid, private_pem, alg=alg)


def test_verify_accepts_the_published_key() -> None:
    auth, signer = _matching_auth("ES256")
    verify_federation_signer(signer, auth)


@pytest.mark.parametrize(
    ("alg", "kid", "message"),
    [
        ("RS256", "fed-1", "alg"),
        ("ES256", "bad kid", "kid must match"),
        ("ES256", "", "kid must match"),
    ],
)
def test_verify_refuses_alg_or_kid_mismatch(alg: str, kid: str, message: str) -> None:
    auth, signer = _matching_auth(alg, kid)
    with pytest.raises(FederationConfigError, match=message):
        verify_federation_signer(signer, auth)


def test_verify_refuses_a_signer_without_a_public_key() -> None:
    auth, signer = _matching_auth("ES256")

    def broken() -> dict[str, str]:
        raise RuntimeError("key service down")

    signer.public_jwk = broken  # type: ignore[method-assign]
    with pytest.raises(FederationConfigError, match="unavailable"):
        verify_federation_signer(signer, auth)


def test_pem_signer_passes_verification_at_assembly() -> None:
    check_federation_signer(AuthConfig(federation=federation_config()))


# --- The built signer follows the configuration ----------------------------------


def test_custom_signer_rebuilt_when_published_key_changes(fake_signer_name: str) -> None:
    """Regression: a builder that selects its key from config sees every config change."""
    keys = {kid: p256_keypair() for kid in ("key-a", "key-b")}

    def builder(config: FederationConfig) -> _StaticSigner:
        kid = config.published[0].kid
        return _StaticSigner(kid, keys[kid][0])

    register_federation_signer(fake_signer_name, builder)

    def config_for(kid: str) -> FederationConfig:
        return federation_config(
            signer=fake_signer_name, published=[{"kid": kid, "public_pem": keys[kid][1]}]
        )

    a = get_federation_signer(config_for("key-a"))
    assert a.kid == "key-a"
    assert get_federation_signer(config_for("key-a")) is a
    b = get_federation_signer(config_for("key-b"))
    assert b.kid == "key-b"
    assert b is not a
    verify_federation_signer(b, AuthConfig(federation=config_for("key-b")))
    # Any field change counts, not only key lists.
    widened = config_for("key-b").model_copy(update={"max_ttl_seconds": 600})
    assert get_federation_signer(widened) is not b


def test_pem_signer_follows_rotation() -> None:
    old_private, _ = p256_keypair()
    new_private, _ = p256_keypair()
    before = federation_config(signing=[{"kid": "old", "private_key_pem": old_private}])
    after = federation_config(
        signing=[
            {"kid": "new", "private_key_pem": new_private},
            {"kid": "old", "private_key_pem": old_private},
        ]
    )
    assert get_federation_signer(before).kid == "old"
    assert get_federation_signer(after).kid == "new"
    assert get_federation_signer(before).kid == "old"


def test_re_registered_builder_is_not_served_a_stale_signer(fake_signer_name: str) -> None:
    private_pem, public_pem = p256_keypair()
    config = federation_config(
        signer=fake_signer_name, published=[{"kid": "fed-1", "public_pem": public_pem}]
    )
    register_federation_signer(fake_signer_name, lambda c: _StaticSigner("fed-1", private_pem))
    first = get_federation_signer(config)
    unregister_federation_signer(fake_signer_name)
    register_federation_signer(fake_signer_name, lambda c: _StaticSigner("fed-1", private_pem))
    assert get_federation_signer(config) is not first

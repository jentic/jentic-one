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
)
from jentic_one.shared.auth.jwks import build_federation_jwks
from jentic_one.shared.config import FederationConfig, load_config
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
        check_federation_signer(config)
    # Disabled federation checks nothing.
    check_federation_signer(FederationConfig(signer="nope"))


def test_pem_signer_without_keys_is_fine_for_a_serving_process() -> None:
    _, public_pem = p256_keypair()
    config = federation_config(published=[{"kid": "k", "public_pem": public_pem}])
    check_federation_signer(config)  # documents only: no private key needed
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

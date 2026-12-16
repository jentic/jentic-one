"""Drift guard: the public ``jentic_one.shared.auth.federation`` API.

Extensions mint federation tokens, plug in signers and exchange tokens at AWS
STS through this module only, so its exports and their signatures are a
compatibility contract. This gate pins ``__all__``, the parameter shape of
each function, the fields of each exported dataclass, the protocol members of
``FederationSigner``, the error hierarchy, and that the re-exports are the
internal objects themselves.
"""

from __future__ import annotations

import dataclasses
import inspect

import pytest

import jentic_one.shared.auth.federation as seam
from jentic_one.shared.auth.federation import errors, signer, tokens
from jentic_one.shared.aws import sts

pytestmark = pytest.mark.arch

_P = inspect.Parameter

EXPECTED_ALL = [
    "AWS_SOURCE_IDENTITY_CLAIM",
    "AWS_TAGS_CLAIM",
    "AssumedRoleCredentials",
    "FederationAudienceError",
    "FederationClaimsError",
    "FederationConfigError",
    "FederationDisabledError",
    "FederationError",
    "FederationSigner",
    "FederationSignerBuilder",
    "FederationSignerError",
    "FederationSubjectError",
    "FederationToken",
    "FederationTtlError",
    "StsError",
    "assume_role_with_web_identity",
    "aws_session_tags_claim",
    "mint_federation_token",
    "register_federation_signer",
]

EXPECTED_ASYNC_PARAMETERS: dict[str, list[tuple[str, inspect._ParameterKind]]] = {
    "mint_federation_token": [
        ("ctx", _P.POSITIONAL_OR_KEYWORD),
        ("subject", _P.KEYWORD_ONLY),
        ("audience", _P.KEYWORD_ONLY),
        ("ttl_seconds", _P.KEYWORD_ONLY),
        ("actor", _P.KEYWORD_ONLY),
        ("extra_claims", _P.KEYWORD_ONLY),
    ],
    "assume_role_with_web_identity": [
        ("client", _P.POSITIONAL_OR_KEYWORD),
        ("region", _P.KEYWORD_ONLY),
        ("role_arn", _P.KEYWORD_ONLY),
        ("role_session_name", _P.KEYWORD_ONLY),
        ("web_identity_token", _P.KEYWORD_ONLY),
        ("duration_seconds", _P.KEYWORD_ONLY),
        ("endpoint_url", _P.KEYWORD_ONLY),
    ],
}

EXPECTED_SYNC_PARAMETERS: dict[str, list[tuple[str, inspect._ParameterKind]]] = {
    "aws_session_tags_claim": [
        ("tags", _P.POSITIONAL_OR_KEYWORD),
        ("transitive", _P.POSITIONAL_OR_KEYWORD),
    ],
    "register_federation_signer": [
        ("name", _P.POSITIONAL_OR_KEYWORD),
        ("builder", _P.POSITIONAL_OR_KEYWORD),
    ],
}

#: Parameters whose defaults are part of the contract.
EXPECTED_DEFAULTS: dict[tuple[str, str], object] = {
    ("mint_federation_token", "actor"): None,
    ("mint_federation_token", "extra_claims"): None,
    ("assume_role_with_web_identity", "endpoint_url"): None,
    ("aws_session_tags_claim", "transitive"): (),
}

EXPECTED_FIELDS: dict[str, list[str]] = {
    "FederationToken": ["token", "jti", "kid", "issued_at", "expires_at"],
    "AssumedRoleCredentials": [
        "access_key_id",
        "secret_access_key",
        "session_token",
        "expiration",
    ],
}

#: Dataclass fields that must stay out of ``repr``.
HIDDEN_FIELDS: dict[str, set[str]] = {
    "FederationToken": {"token"},
    "AssumedRoleCredentials": {"secret_access_key", "session_token"},
}

FEDERATION_ERRORS = [
    "FederationAudienceError",
    "FederationClaimsError",
    "FederationConfigError",
    "FederationDisabledError",
    "FederationSignerError",
    "FederationSubjectError",
    "FederationTtlError",
]


def test_federation_seam_all() -> None:
    """``__all__`` is exactly the documented contract, and every name resolves."""
    assert list(seam.__all__) == EXPECTED_ALL
    for name in EXPECTED_ALL:
        assert hasattr(seam, name), name


def test_federation_seam_reexports_are_the_internal_objects() -> None:
    assert seam.mint_federation_token is tokens.mint_federation_token
    assert seam.FederationToken is tokens.FederationToken
    assert seam.aws_session_tags_claim is tokens.aws_session_tags_claim
    assert seam.FederationSigner is signer.FederationSigner
    assert seam.FederationSignerBuilder is signer.FederationSignerBuilder
    assert seam.register_federation_signer is signer.register_federation_signer
    assert seam.assume_role_with_web_identity is sts.assume_role_with_web_identity
    assert seam.AssumedRoleCredentials is sts.AssumedRoleCredentials
    assert seam.StsError is sts.StsError
    assert seam.FederationError is errors.FederationError
    for name in FEDERATION_ERRORS:
        assert getattr(seam, name) is getattr(errors, name)


def test_federation_seam_claim_names() -> None:
    assert seam.AWS_TAGS_CLAIM == "https://aws.amazon.com/tags"
    assert seam.AWS_SOURCE_IDENTITY_CLAIM == "https://aws.amazon.com/source_identity"


def test_federation_seam_signatures() -> None:
    for name, expected in EXPECTED_ASYNC_PARAMETERS.items():
        fn = getattr(seam, name)
        assert inspect.iscoroutinefunction(fn), f"{name} must be async"
        actual = [(p.name, p.kind) for p in inspect.signature(fn).parameters.values()]
        assert actual == expected, f"federation.{name} signature drifted: {actual}"
    for name, expected in EXPECTED_SYNC_PARAMETERS.items():
        fn = getattr(seam, name)
        assert not inspect.iscoroutinefunction(fn), f"{name} must be sync"
        actual = [(p.name, p.kind) for p in inspect.signature(fn).parameters.values()]
        assert actual == expected, f"federation.{name} signature drifted: {actual}"
    for (name, param), default in EXPECTED_DEFAULTS.items():
        assert inspect.signature(getattr(seam, name)).parameters[param].default == default


def test_federation_seam_dataclass_fields() -> None:
    for name, expected in EXPECTED_FIELDS.items():
        cls = getattr(seam, name)
        assert isinstance(cls, type) and dataclasses.is_dataclass(cls), name
        assert cls.__dict__["__dataclass_params__"].frozen, f"{name} must be frozen"
        fields = dataclasses.fields(cls)
        assert [f.name for f in fields] == expected, name
        hidden = {f.name for f in fields if not f.repr}
        assert hidden == HIDDEN_FIELDS[name], name


def test_federation_signer_protocol_members() -> None:
    proto = seam.FederationSigner
    assert set(proto.__annotations__) == {"kid", "alg"}
    assert inspect.iscoroutinefunction(proto.sign)
    assert not inspect.iscoroutinefunction(proto.public_jwk)
    assert [p.name for p in inspect.signature(proto.sign).parameters.values()] == [
        "self",
        "signing_input",
    ]


def test_federation_error_hierarchy() -> None:
    for name in FEDERATION_ERRORS:
        assert issubclass(getattr(seam, name), seam.FederationError), name
    assert issubclass(seam.FederationError, Exception)
    assert not issubclass(seam.StsError, seam.FederationError)
    err = seam.StsError("x", code="AccessDenied", http_status=403)
    assert (err.code, err.http_status) == ("AccessDenied", 403)

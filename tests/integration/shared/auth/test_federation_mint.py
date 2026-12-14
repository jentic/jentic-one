"""Integration tests: minting federation tokens against real ``users`` rows.

The subject check reads the admin database (``read_user_status``), so these
run on the integration fixtures. The end-to-end test mints a token, fetches
the JWKS from the real route, and exchanges the token at a fake STS endpoint
(``httpx.MockTransport``) that verifies ``iss``, ``aud``, ``kid`` and the
signature exactly as a relying party would.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator, Iterator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete, update
from structlog.testing import capture_logs

from jentic_one.admin.core.schema.users import User
from jentic_one.admin.repos import UserRepository
from jentic_one.auth.web.routers import federation as federation_router
from jentic_one.shared.auth.federation import (
    AWS_SOURCE_IDENTITY_CLAIM,
    AWS_TAGS_CLAIM,
    FederationClaimsError,
    FederationSubjectError,
    assume_role_with_web_identity,
    aws_session_tags_claim,
    mint_federation_token,
    register_federation_signer,
)
from jentic_one.shared.auth.federation import tokens as tokens_module
from jentic_one.shared.auth.federation.signer import (
    PemFederationSigner,
    unregister_federation_signer,
)
from jentic_one.shared.config import AppConfig, FederationConfig
from jentic_one.shared.context import Context
from tests.harness.federation import AUDIENCE, federation_config, p256_keypair, with_federation

pytestmark = pytest.mark.integration

_SEED_MARKER = "usr_federation_seed"
_ISSUER = "https://id.example.com/federation/aws"
_ROLE = "arn:aws:iam::123456789012:role/federated"


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[int, dict[str, Any]]] = []

    def add(self, amount: int, attributes: dict[str, Any]) -> None:
        self.calls.append((amount, attributes))


@pytest.fixture()
def counter(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    recorder = _Recorder()
    monkeypatch.setattr(tokens_module, "_minted_counter", recorder)
    return recorder


@pytest.fixture()
def federation() -> FederationConfig:
    return federation_config(issuer=_ISSUER, serve_discovery=True)


@pytest.fixture()
async def fed_ctx(
    integration_config: AppConfig, federation: FederationConfig
) -> AsyncGenerator[Context, None]:
    async with Context(with_federation(integration_config, federation)) as ctx:
        yield ctx
        async with ctx.admin_db.session() as session:
            await session.execute(delete(User).where(User.created_by == _SEED_MARKER))
            await session.commit()


async def _seed_user(ctx: Context, *, active: bool = True, deleted: bool = False) -> str:
    user_id = f"usr_{uuid.uuid4().hex[:24]}"
    async with ctx.admin_db.session() as session:
        await UserRepository.create(
            session,
            id=user_id,
            email=f"{user_id}@federation.test",
            first_name="Fed",
            last_name="Test",
            active=active,
            created_by=_SEED_MARKER,
        )
        if deleted:
            await session.execute(
                update(User).where(User.id == user_id).values(deleted_at=datetime.now(UTC))
            )
        await session.commit()
    return user_id


def _jwks_from_route(ctx: Context) -> dict[str, Any]:
    app = FastAPI()
    app.include_router(federation_router.router)
    app.state.ctx = ctx
    response = TestClient(app).get("/federation/aws/jwks.json")
    assert response.status_code == 200
    jwks: dict[str, Any] = response.json()
    return jwks


def _verify(token: str, jwks: dict[str, Any]) -> dict[str, Any]:
    kid = jwt.get_unverified_header(token)["kid"]
    (jwk,) = [k for k in jwks["keys"] if k["kid"] == kid]
    claims: dict[str, Any] = jwt.decode(
        token,
        key=jwt.PyJWK(jwk).key,
        algorithms=["ES256"],
        audience=AUDIENCE,
        issuer=_ISSUER,
        options={"require": ["iss", "sub", "aud", "iat", "nbf", "exp", "jti"]},
    )
    return claims


async def test_active_user_mints_a_verifiable_token(fed_ctx: Context, counter: _Recorder) -> None:
    user_id = await _seed_user(fed_ctx)
    tags = aws_session_tags_claim({"jentic_user_id": user_id})
    with capture_logs() as logs:
        minted = await mint_federation_token(
            fed_ctx,
            subject=user_id,
            audience=AUDIENCE,
            ttl_seconds=300,
            actor="agnt_0123456789abcdef01234567",
            extra_claims={AWS_TAGS_CLAIM: tags, AWS_SOURCE_IDENTITY_CLAIM: user_id},
        )
    header = jwt.get_unverified_header(minted.token)
    assert header == {"alg": "ES256", "kid": "fed-1", "typ": "JWT"}
    claims = _verify(minted.token, _jwks_from_route(fed_ctx))
    assert claims["sub"] == user_id
    assert claims["nbf"] == claims["iat"]
    assert claims["exp"] - claims["iat"] == 300
    assert claims["jti"] == minted.jti
    assert len(minted.jti) >= 22  # 128 random bits, base64url
    assert claims["act"] == {"sub": "agnt_0123456789abcdef01234567"}
    assert claims[AWS_TAGS_CLAIM] == {"principal_tags": {"jentic_user_id": [user_id]}}
    assert claims[AWS_SOURCE_IDENTITY_CLAIM] == user_id
    assert minted.kid == "fed-1"
    assert int(minted.expires_at.timestamp()) == claims["exp"]
    assert minted.token not in repr(minted)

    (minted_log,) = [e for e in logs if e["event"] == "federation_token_minted"]
    assert minted_log["jti"] == minted.jti
    assert minted_log["sub"] == user_id
    assert minted_log["aud"] == AUDIENCE
    assert minted_log["kid"] == "fed-1"
    assert minted_log["exp"] == claims["exp"]
    assert minted_log["act"] == "agnt_0123456789abcdef01234567"
    signature = minted.token.rsplit(".", 1)[1]
    assert not any(signature in json.dumps(entry, default=str) for entry in logs)
    assert counter.calls == [(1, {"audience": AUDIENCE, "outcome": "minted"})]


async def test_each_mint_has_a_fresh_jti(fed_ctx: Context) -> None:
    user_id = await _seed_user(fed_ctx)
    first = await mint_federation_token(fed_ctx, subject=user_id, audience=AUDIENCE, ttl_seconds=60)
    second = await mint_federation_token(
        fed_ctx, subject=user_id, audience=AUDIENCE, ttl_seconds=60
    )
    assert first.jti != second.jti


@pytest.mark.parametrize("state", ["disabled", "deleted", "missing", "not_a_user"], ids=lambda s: s)
async def test_subject_must_be_an_active_user(
    fed_ctx: Context, counter: _Recorder, state: str
) -> None:
    if state == "disabled":
        subject = await _seed_user(fed_ctx, active=False)
    elif state == "deleted":
        subject = await _seed_user(fed_ctx, deleted=True)
    elif state == "missing":
        subject = f"usr_{uuid.uuid4().hex[:24]}"
    else:
        subject = "agnt_0123456789abcdef01234567"
    with pytest.raises(FederationSubjectError):
        await mint_federation_token(fed_ctx, subject=subject, audience=AUDIENCE, ttl_seconds=300)
    assert counter.calls == [(1, {"audience": AUDIENCE, "outcome": "subject_refused"})]


async def test_oversized_token_refused(fed_ctx: Context) -> None:
    user_id = await _seed_user(fed_ctx)
    with pytest.raises(FederationClaimsError, match="exceed"):
        await mint_federation_token(
            fed_ctx,
            subject=user_id,
            audience=AUDIENCE,
            ttl_seconds=300,
            extra_claims={"blob": "x" * 9000},
        )


class _RemoteSigner:
    """A stand-in for a key-service signer: the private key never leaves 'the service'."""

    alg = "ES256"

    def __init__(self) -> None:
        private_pem, self.public_pem = p256_keypair()
        self._inner = PemFederationSigner("remote-1", private_pem)
        self.kid = "remote-1"
        self.calls = 0

    def public_jwk(self) -> dict[str, str]:
        return self._inner.public_jwk()

    async def sign(self, signing_input: bytes) -> bytes:
        self.calls += 1
        return await self._inner.sign(signing_input)


@pytest.fixture()
def remote_signer() -> Iterator[_RemoteSigner]:
    signer = _RemoteSigner()
    register_federation_signer("test-remote", lambda config: signer)
    yield signer
    unregister_federation_signer("test-remote")


async def test_registered_signer_is_used_when_selected(
    integration_config: AppConfig, remote_signer: _RemoteSigner
) -> None:
    # The serving side publishes the remote key's public half; no private key in config.
    federation = federation_config(
        issuer=_ISSUER,
        signer="test-remote",
        published=[{"kid": "remote-1", "public_pem": remote_signer.public_pem}],
    )
    async with Context(with_federation(integration_config, federation)) as ctx:
        user_id = await _seed_user(ctx)
        try:
            minted = await mint_federation_token(
                ctx, subject=user_id, audience=AUDIENCE, ttl_seconds=120
            )
        finally:
            async with ctx.admin_db.session() as session:
                await session.execute(delete(User).where(User.id == user_id))
                await session.commit()
    assert remote_signer.calls == 1
    assert minted.kid == "remote-1"
    claims = _verify(minted.token, {"keys": [remote_signer.public_jwk()]})
    assert claims["sub"] == user_id


async def test_end_to_end_token_exchanged_at_fake_sts(fed_ctx: Context) -> None:
    user_id = await _seed_user(fed_ctx)
    jwks = _jwks_from_route(fed_ctx)
    expiry = int(datetime.now(UTC).timestamp()) + 900

    def sts(request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        try:
            claims = _verify(form["WebIdentityToken"], jwks)
        except jwt.PyJWTError:
            return httpx.Response(400, json={"Error": {"Code": "InvalidIdentityToken"}})
        assert claims["sub"] == user_id
        assert form["RoleArn"] == _ROLE
        assert form["DurationSeconds"] == "900"
        return httpx.Response(
            200,
            json={
                "AssumeRoleWithWebIdentityResponse": {
                    "AssumeRoleWithWebIdentityResult": {
                        "Credentials": {
                            "AccessKeyId": "ASIAFEDERATED",
                            "SecretAccessKey": "temp-secret",  # pragma: allowlist secret
                            "SessionToken": "temp-session",
                            "Expiration": expiry,
                        }
                    }
                }
            },
        )

    minted = await mint_federation_token(
        fed_ctx, subject=user_id, audience=AUDIENCE, ttl_seconds=300
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(sts)) as client:
        creds = await assume_role_with_web_identity(
            client,
            region="us-east-1",
            role_arn=_ROLE,
            role_session_name=f"j-{user_id}",
            web_identity_token=minted.token,
            duration_seconds=900,
        )
        assert creds.access_key_id == "ASIAFEDERATED"
        assert int(creds.expiration.timestamp()) == expiry

        # A token signed by a key the JWKS does not publish is refused by the RP.
        rogue = federation_config(issuer=_ISSUER)
        async with Context(with_federation(fed_ctx.config, rogue)) as rogue_ctx:
            forged = await mint_federation_token(
                rogue_ctx, subject=user_id, audience=AUDIENCE, ttl_seconds=300
            )
        from_sts = await client.post(
            "https://sts.us-east-1.amazonaws.com/",
            content=f"WebIdentityToken={forged.token}&RoleArn={_ROLE}&DurationSeconds=900",
        )
        assert from_sts.status_code == 400

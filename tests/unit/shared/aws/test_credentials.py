"""The shared AWS credential chain: sources, refresh, invalidation, and the FULL_URI guard.

All HTTP goes through ``httpx.MockTransport``; the environment is passed in, so
ambient AWS variables never reach these tests.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from jentic_one.shared.aws.credentials import (
    AwsCredentialChain,
    AwsCredentials,
    CredentialResolutionError,
    signing_material,
)

_SECRET = "secret-example"  # pragma: allowlist secret


def _chain(
    env: dict[str, str],
    handler: Callable[[httpx.Request], httpx.Response] | None = None,
    **kwargs: object,
) -> AwsCredentialChain:
    transport = httpx.MockTransport(handler or (lambda request: httpx.Response(500)))
    return AwsCredentialChain(
        environ=env,
        http=httpx.AsyncClient(transport=transport),
        **kwargs,  # type: ignore[arg-type]
    )


def _container_doc(key: str = "AKIACONT", expires: str = "2099-01-01T00:00:00Z") -> dict[str, str]:
    return {"AccessKeyId": key, "SecretAccessKey": _SECRET, "Token": "tok", "Expiration": expires}


async def test_no_source_raises() -> None:
    with pytest.raises(CredentialResolutionError, match="no AWS credential source"):
        await _chain({}).get()


async def test_static_environment_wins_over_other_sources() -> None:
    creds = await _chain(
        {
            "AWS_ACCESS_KEY_ID": "AKIASTATIC",
            "AWS_SECRET_ACCESS_KEY": _SECRET,
            "AWS_SESSION_TOKEN": "tok",
            "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/creds",
        }
    ).get()
    assert (creds.access_key_id, creds.session_token, creds.source) == (
        "AKIASTATIC",
        "tok",
        "static_env",
    )
    assert creds.expires_at is None


async def test_container_credentials_with_a_token_file(tmp_path: Path) -> None:
    token_file = tmp_path / "token"
    token_file.write_text("pod-identity-token\n")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_container_doc())

    creds = await _chain(
        {
            "AWS_CONTAINER_CREDENTIALS_FULL_URI": "http://169.254.170.23/v1/credentials",
            "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE": str(token_file),
        },
        handler,
    ).get()
    assert creds.source == "container"
    assert creds.expires_at == datetime(2099, 1, 1, tzinfo=UTC)
    [request] = seen
    assert str(request.url) == "http://169.254.170.23/v1/credentials"
    assert request.headers["authorization"] == "pod-identity-token"


async def test_the_relative_uri_goes_to_the_ecs_endpoint() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=_container_doc())

    await _chain({"AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/creds"}, handler).get()
    assert seen == ["http://169.254.170.2/v2/creds"]


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8901/creds",
        "http://localhost/creds",
        "http://[::1]/creds",
        "http://169.254.170.2/creds",
        "http://[fd00:ec2::23]/creds",
        "https://creds.example.com/creds",
    ],
)
async def test_full_uri_hosts_the_sdks_allow(url: str) -> None:
    creds = await _chain(
        {"AWS_CONTAINER_CREDENTIALS_FULL_URI": url},
        lambda request: httpx.Response(200, json=_container_doc()),
    ).get()
    assert creds.access_key_id == "AKIACONT"


@pytest.mark.parametrize(
    "url",
    [
        "http://creds.example.com/creds",
        "http://10.0.0.5/creds",
        "http://169.254.169.254/latest/meta-data",
        "ftp://127.0.0.1/creds",
    ],
)
async def test_other_full_uri_hosts_are_refused_without_a_request(url: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    with pytest.raises(CredentialResolutionError, match="FULL_URI"):
        await _chain(
            {
                "AWS_CONTAINER_CREDENTIALS_FULL_URI": url,
                "AWS_CONTAINER_AUTHORIZATION_TOKEN": "secret-token",
            },
            handler,
        ).get()


async def test_web_identity_uses_the_configured_sts_region_then_the_environment(
    tmp_path: Path,
) -> None:
    token_file = tmp_path / "token"
    token_file.write_text("oidc-token")
    seen: list[httpx.Request] = []
    expiry = (datetime.now(UTC) + timedelta(hours=1)).timestamp()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "AssumeRoleWithWebIdentityResponse": {
                    "AssumeRoleWithWebIdentityResult": {
                        "Credentials": {
                            "AccessKeyId": "AKIAIRSA",
                            "SecretAccessKey": _SECRET,
                            "SessionToken": "irsa",
                            "Expiration": expiry,
                        }
                    }
                }
            },
        )

    env = {
        "AWS_WEB_IDENTITY_TOKEN_FILE": str(token_file),
        "AWS_ROLE_ARN": "arn:aws:iam::123456789012:role/kms",
        "AWS_REGION": "eu-west-1",
        "AWS_DEFAULT_REGION": "us-west-2",
    }
    creds = await _chain(env, handler, role_session_name="kms-rotation").get()
    assert creds.source == "web_identity"
    assert creds.expires_at is not None
    assert str(seen[0].url) == "https://sts.eu-west-1.amazonaws.com/"
    assert b"RoleSessionName=kms-rotation" in seen[0].content
    assert b"WebIdentityToken=oidc-token" in seen[0].content

    await _chain(env, handler, sts_region="ap-south-1").get()
    assert str(seen[1].url) == "https://sts.ap-south-1.amazonaws.com/"
    del env["AWS_REGION"]
    await _chain(env, handler).get()
    assert str(seen[2].url) == "https://sts.us-west-2.amazonaws.com/"


async def test_web_identity_without_a_region_is_refused(tmp_path: Path) -> None:
    token_file = tmp_path / "token"
    token_file.write_text("oidc-token")
    with pytest.raises(CredentialResolutionError, match="STS region"):
        await _chain(
            {
                "AWS_WEB_IDENTITY_TOKEN_FILE": str(token_file),
                "AWS_ROLE_ARN": "arn:aws:iam::123456789012:role/kms",
            }
        ).get()


async def test_credentials_are_refreshed_before_they_expire() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        soon = (datetime.now(UTC) + timedelta(seconds=200)).isoformat()
        return httpx.Response(200, json=_container_doc(f"AKIA{calls}", soon))

    env = {"AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/creds"}
    eager = _chain(env, handler, refresh_before_s=300)
    assert (await eager.get()).access_key_id == "AKIA1"
    assert (await eager.get()).access_key_id == "AKIA2"  # within the margin: resolved again

    calls = 0
    relaxed = _chain(env, handler, refresh_before_s=60)
    await relaxed.get()
    await relaxed.get()
    assert calls == 1  # outside the margin: cached


async def test_invalidate_drops_only_the_rejected_set() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=_container_doc(f"AKIA{calls}"))

    chain = _chain({"AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/creds"}, handler)
    first = await chain.get()
    chain.invalidate(first)
    second = await chain.get()
    assert second.access_key_id == "AKIA2"
    chain.invalidate(first)  # an older set: the newer one stays
    assert (await chain.get()) is second


async def test_a_failing_container_endpoint_raises() -> None:
    with pytest.raises(CredentialResolutionError, match="container credential endpoint"):
        await _chain({"AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/creds"}).get()


def test_repr_never_shows_the_secret_or_token() -> None:
    creds = AwsCredentials("AKIAX", _SECRET, "session-token")
    assert _SECRET not in repr(creds)
    assert "session-token" not in repr(creds)


def test_signing_material_binds_region_and_service_per_request() -> None:
    creds = AwsCredentials("AKIAX", _SECRET, "tok")
    material = signing_material(creds, region="eu-west-1", service="kms")
    assert (material.region, material.service, material.session_token) == (
        "eu-west-1",
        "kms",
        "tok",
    )


async def test_aclose_closes_only_a_client_it_created() -> None:
    shared = httpx.AsyncClient()
    chain = AwsCredentialChain(environ={}, http=shared)
    await chain.aclose()
    assert not shared.is_closed
    await shared.aclose()
    owned = AwsCredentialChain(environ={})
    await owned.aclose()
    await owned.aclose()  # idempotent

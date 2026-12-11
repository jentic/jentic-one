"""Unit tests for the async, unsigned STS ``AssumeRoleWithWebIdentity`` helper."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from jentic_one.shared.aws.sts import (
    AssumedRoleCredentials,
    StsError,
    assume_role_with_web_identity,
)

_TOKEN = "header.payload.signature"
_ROLE = "arn:aws:iam::123456789012:role/example"
_EXPIRY = 1_900_000_000


def _ok(expiration: Any = _EXPIRY) -> dict[str, Any]:
    return {
        "AssumeRoleWithWebIdentityResponse": {
            "AssumeRoleWithWebIdentityResult": {
                "Credentials": {
                    "AccessKeyId": "ASIAEXAMPLE",
                    "SecretAccessKey": "secret-value",  # pragma: allowlist secret
                    "SessionToken": "session-token-value",
                    "Expiration": expiration,
                }
            }
        }
    }


async def _call(handler: Any, **overrides: Any) -> AssumedRoleCredentials:
    kwargs: dict[str, Any] = {
        "region": "eu-west-1",
        "role_arn": _ROLE,
        "role_session_name": "j-usr_1",
        "web_identity_token": _TOKEN,
        "duration_seconds": 900,
    }
    kwargs.update(overrides)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await assume_role_with_web_identity(client, **kwargs)


async def test_request_form_and_regional_endpoint() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_ok())

    creds = await _call(handler)
    (request,) = seen
    assert request.method == "POST"
    assert str(request.url) == "https://sts.eu-west-1.amazonaws.com/"
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert request.headers["accept"] == "application/json"
    assert "authorization" not in request.headers  # unsigned
    form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
    assert form == {
        "Action": "AssumeRoleWithWebIdentity",
        "Version": "2011-06-15",
        "RoleArn": _ROLE,
        "RoleSessionName": "j-usr_1",
        "WebIdentityToken": _TOKEN,
        "DurationSeconds": "900",
    }
    assert creds.access_key_id == "ASIAEXAMPLE"
    assert creds.secret_access_key == "secret-value"  # pragma: allowlist secret
    assert creds.session_token == "session-token-value"
    assert creds.expiration == datetime.fromtimestamp(_EXPIRY, tz=UTC)
    assert "secret-value" not in repr(creds)
    assert "session-token-value" not in repr(creds)


async def test_endpoint_override() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=_ok())

    await _call(handler, endpoint_url="https://vpce-1.sts.eu-west-1.vpce.amazonaws.com/")
    assert seen == ["https://vpce-1.sts.eu-west-1.vpce.amazonaws.com/"]


@pytest.mark.parametrize("endpoint_url", ["http://sts.local/", "not a url"])
async def test_endpoint_override_must_be_https(endpoint_url: str) -> None:
    with pytest.raises(ValueError, match="https"):
        await _call(lambda r: httpx.Response(200, json=_ok()), endpoint_url=endpoint_url)


@pytest.mark.parametrize("region", ["", "evil.example.com/x", "EU-WEST-1", "eu-west"])
async def test_region_validated(region: str) -> None:
    with pytest.raises(ValueError, match="region"):
        await _call(lambda r: httpx.Response(200, json=_ok()), region=region)


async def test_iso_expiration_parsed() -> None:
    creds = await _call(lambda r: httpx.Response(200, json=_ok("2030-03-17T12:00:00Z")))
    assert creds.expiration == datetime(2030, 3, 17, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, "InvalidIdentityToken"),
        (400, "IDPCommunicationError"),
        (403, "AccessDenied"),
        (400, "ExpiredTokenException"),
        (400, "ValidationError"),
    ],
)
async def test_error_code_extracted_message_dropped(status: int, code: str) -> None:
    message = "Not authorized for role arn:aws:iam::123456789012:role/example sub usr_1"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            json={"Error": {"Code": code, "Message": message, "Type": "Sender"}, "RequestId": "r"},
        )

    with pytest.raises(StsError) as exc_info:
        await _call(handler)
    err = exc_info.value
    assert err.code == code
    assert err.http_status == status
    assert message not in str(err)
    assert "usr_1" not in repr(err)


async def test_xml_error_code_extracted() -> None:
    body = (
        "<ErrorResponse><Error><Type>Sender</Type><Code>InvalidIdentityToken</Code>"
        "<Message>secret detail</Message></Error></ErrorResponse>"
    )
    with pytest.raises(StsError) as exc_info:
        await _call(lambda r: httpx.Response(400, text=body))
    assert exc_info.value.code == "InvalidIdentityToken"
    assert "secret detail" not in str(exc_info.value)


async def test_unrecognisable_error_code_dropped() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"Error": {"Code": "<script>bad code</script>"}})

    with pytest.raises(StsError) as exc_info:
        await _call(handler)
    assert exc_info.value.code is None
    assert exc_info.value.http_status == 500


@pytest.mark.parametrize(
    "body",
    [
        {"ErrorResponse": "bad gateway"},
        {"ErrorResponse": ["bad gateway"]},
        {"ErrorResponse": {"Error": "bad gateway"}},
        {"Error": "bad gateway"},
        ["bad gateway"],
        "bad gateway",
    ],
)
async def test_malformed_error_body_raises_sts_error(body: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json=body)

    with pytest.raises(StsError) as exc_info:
        await _call(handler)
    assert exc_info.value.code is None
    assert exc_info.value.http_status == 502


async def test_error_response_wrapped_code_extracted() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"ErrorResponse": {"Error": {"Code": "AccessDenied"}}})

    with pytest.raises(StsError) as exc_info:
        await _call(handler)
    assert exc_info.value.code == "AccessDenied"


async def test_transport_error_wrapped() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(StsError) as exc_info:
        await _call(handler)
    assert exc_info.value.code is None
    assert exc_info.value.http_status is None
    assert exc_info.value.__cause__ is None


@pytest.mark.parametrize(
    "body", [{}, {"AssumeRoleWithWebIdentityResponse": {}}, _ok(expiration=None), "not json"]
)
async def test_unexpected_shape(body: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(body, str):
            return httpx.Response(200, text=body)
        return httpx.Response(200, json=body)

    with pytest.raises(StsError, match="unexpected STS response shape"):
        await _call(handler)

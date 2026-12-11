"""Unit tests for the credentials seam: value types, the HTTP create body and the request
rebuild behind ``apply_credential`` (no DB)."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import httpx
import pytest
from pydantic import TypeAdapter

from jentic_one.control import credentials_seam as seam
from jentic_one.control.web.schemas.credentials import CredentialCreateRequest
from jentic_one.shared.aws.sigv4 import SigV4Material, sign_request
from jentic_one.shared.url_validation import UpstreamUrlInvalidError

_KEY = "sk-unit-seam-secret-0001"  # pragma: allowlist secret


def test_api_key_material_repr_elides_the_key() -> None:
    material = seam._ApiKeyMaterial(key=_KEY, field_name="X-Api-Key", location="header")
    assert _KEY not in repr(material)
    assert "X-Api-Key" in repr(material)
    assert _KEY not in str(material)


def test_credential_unavailable_error_names_id_and_reason() -> None:
    exc = seam.CredentialUnavailableError("cred_1", "inactive")
    assert exc.credential_id == "cred_1"
    assert exc.reason == "inactive"
    assert "cred_1" in str(exc)


@pytest.mark.parametrize(
    ("kind", "ref"),
    [("", "ref"), ("kind", ""), ("k" * 51, "ref"), ("kind", "r" * 256)],
)
def test_managed_by_rejects_empty_or_oversized_values(kind: str, ref: str) -> None:
    with pytest.raises(ValueError, match="managed_by"):
        seam.ManagedBy(kind=kind, ref=ref)


def test_managed_by_is_a_value() -> None:
    assert seam.ManagedBy(kind="a", ref="b") == seam.ManagedBy(kind="a", ref="b")
    assert seam.ManagedBy(kind="a", ref="b") != seam.ManagedBy(kind="a", ref="c")


def test_http_create_body_drops_a_managed_by_field() -> None:
    """No request model accepts the marker: a client cannot set it."""
    body = TypeAdapter(CredentialCreateRequest).validate_python(
        {
            "type": "api_key",
            "name": "Forged",
            "api": {"vendor": "example.com"},
            "key": _KEY,
            "location": "header",
            "field_name": "X-Api-Key",
            "managed_by": {"kind": "x", "ref": "y"},
            "managed_by_kind": "x",
            "managed_by_ref": "y",
        }
    )
    dumped = body.model_dump()
    assert "managed_by" not in dumped
    assert "managed_by_kind" not in dumped
    assert "managed_by_ref" not in dumped
    assert "managed_by" not in seam.CredentialCreate.model_fields


# --- request rebuild (``apply_credential`` without the DB) -----------------------------

_SIGV4 = SigV4Material(
    access_key_id="AKIDUNITSEAMEXAMPLE",  # pragma: allowlist secret
    secret_access_key="unit/seam/secret/EXAMPLEKEY0000000000",  # pragma: allowlist secret
    region="eu-west-1",
    service="execute-api",
    session_token="unit-session-token",  # pragma: allowlist secret
)


def _key(location: str, field_name: str) -> seam._ApiKeyMaterial:
    return seam._ApiKeyMaterial(key=_KEY, field_name=field_name, location=location)


def test_header_key_replaces_a_caller_header_case_insensitively() -> None:
    request = httpx.Request("GET", "https://api.example.com/v1", headers={"x-api-key": "caller"})
    out = seam._apply_material(request, _key("header", "X-Api-Key"), None)
    assert out.headers.get_list("x-api-key") == [_KEY]
    assert request.headers["x-api-key"] == "caller"


def test_query_key_replaces_a_colliding_param_and_keeps_raw_segments() -> None:
    request = httpx.Request("GET", "https://api.example.com/v1/a%2Fb?x=%2F1&api_key=caller&y=a+b")
    out = seam._apply_material(request, _key("query", "api_key"), None)
    assert out.url.raw_path == f"/v1/a%2Fb?x=%2F1&y=a+b&api_key={_KEY}".encode()
    assert "api_key=caller" in str(request.url)


def test_cookie_key_merges_with_the_caller_cookie_and_drops_a_same_name_one() -> None:
    request = httpx.Request(
        "GET", "https://api.example.com/v1", headers={"Cookie": "a=1; session=caller; b=2"}
    )
    out = seam._apply_material(request, _key("cookie", "session"), None)
    assert out.headers.get_list("cookie") == [f"a=1; b=2; session={_KEY}"]
    assert request.headers["cookie"] == "a=1; session=caller; b=2"


def test_api_key_request_keeps_the_body_stream_and_extensions() -> None:
    request = httpx.Request(
        "POST", "https://api.example.com/v1", content=b"payload", extensions={"timeout": {}}
    )
    out = seam._apply_material(request, _key("header", "X-Api-Key"), None)
    assert out.stream is request.stream
    assert out.extensions == {"timeout": {}}
    assert out.extensions is not request.extensions
    assert out.read() == b"payload"


def test_sigv4_signs_the_final_request_without_changing_the_input() -> None:
    request = httpx.Request(
        "POST",
        "https://api.example.com/v1/items?b=2&a=1",
        headers={"Authorization": "Bearer stale", "Accept": "application/json"},
        content=b'{"x": 1}',
    )
    out = seam._apply_material(request, _SIGV4, request.read())
    expected = sign_request(
        method="POST",
        url=str(request.url),
        body=b'{"x": 1}',
        material=_SIGV4,
        now=datetime.strptime(out.headers["x-amz-date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC),
    )
    assert out.headers.get_list("authorization") == [expected["authorization"]]
    assert out.headers["x-amz-security-token"] == "unit-session-token"
    assert out.headers["accept"] == "application/json"
    assert out.headers["content-length"] == "8"
    assert out.read() == b'{"x": 1}'
    assert request.headers["authorization"] == "Bearer stale"
    assert "x-amz-date" not in request.headers


async def test_sigv4_over_a_streamed_body_sends_it_with_a_length() -> None:
    async def chunks() -> AsyncIterator[bytes]:
        yield b"part-1/"
        yield b"part-2"

    request = httpx.Request("PUT", "https://api.example.com/v1", content=chunks())
    assert request.headers["transfer-encoding"] == "chunked"
    out = seam._apply_material(request, _SIGV4, await request.aread())
    assert "transfer-encoding" not in out.headers
    assert out.headers["content-length"] == str(len(b"part-1/part-2"))
    assert out.headers["x-amz-content-sha256"] == hashlib.sha256(b"part-1/part-2").hexdigest()


def _signed_headers(request: httpx.Request) -> str:
    return request.headers["authorization"].split("SignedHeaders=")[1].split(",")[0]


@pytest.mark.parametrize(
    ("url", "wire_host"),
    [
        ("https://api.example.com/v1", "api.example.com"),
        ("https://api.example.com:8443/v1", "api.example.com:8443"),
    ],
)
@pytest.mark.parametrize("caller_host", ["other.example.com", "API.EXAMPLE.COM", None])
def test_sigv4_sends_the_host_it_signs(url: str, wire_host: str, caller_host: str | None) -> None:
    headers = {"Host": caller_host} if caller_host else {}
    request = httpx.Request("GET", url, headers=headers)
    out = seam._apply_material(request, _SIGV4, b"")
    expected = sign_request(
        method="GET",
        url=url,
        body=b"",
        material=_SIGV4,
        now=datetime.strptime(out.headers["x-amz-date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC),
    )
    # The signature covers the URL's host, and that is the only Host sent.
    assert out.headers.get_list("host") == [wire_host]
    assert out.headers["authorization"] == expected["authorization"]
    assert "host" in _signed_headers(out).split(";")
    if caller_host:
        assert request.headers["host"] == caller_host


@pytest.mark.parametrize("name", ["x-amz-security-token", "X-Amz-Security-Token"])
def test_sigv4_drops_a_stale_session_token_when_the_credential_has_none(name: str) -> None:
    no_token = SigV4Material(
        access_key_id=_SIGV4.access_key_id,
        secret_access_key=_SIGV4.secret_access_key,
        region=_SIGV4.region,
        service=_SIGV4.service,
    )
    request = httpx.Request("GET", "https://api.example.com/v1", headers={name: "stale-token"})
    out = seam._apply_material(request, no_token, b"")
    assert out.headers.get_list("x-amz-security-token") == []
    assert "x-amz-security-token" not in _signed_headers(out)
    assert request.headers["x-amz-security-token"] == "stale-token"


def test_sigv4_replaces_a_stale_session_token_with_the_credentials() -> None:
    request = httpx.Request(
        "GET", "https://api.example.com/v1", headers={"X-Amz-Security-Token": "stale-token"}
    )
    out = seam._apply_material(request, _SIGV4, b"")
    assert out.headers.get_list("x-amz-security-token") == ["unit-session-token"]
    assert "x-amz-security-token" in _signed_headers(out).split(";")


@pytest.mark.parametrize("material", [_key("header", "X-Api-Key"), _SIGV4])
def test_url_userinfo_is_rejected_before_anything_is_applied(
    material: seam._ApiKeyMaterial | SigV4Material,
) -> None:
    request = httpx.Request("GET", "https://user:pw@api.example.com/v1")
    with pytest.raises(UpstreamUrlInvalidError, match="userinfo"):
        seam._apply_material(request, material, b"")

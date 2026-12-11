"""AWS STS ``AssumeRoleWithWebIdentity`` over ``httpx`` (no boto3).

``AssumeRoleWithWebIdentity`` accepts **unsigned** requests: the web-identity
token is the proof, so exchanging a token needs no AWS credentials at all. The
helper is async and runs on a caller-supplied ``httpx.AsyncClient`` (tests stub
it with ``httpx.MockTransport``; production shares the caller's pooled client).

Secret hygiene: the token travels only in the request body, and the returned
credentials hide their secrets in ``repr``. On failure only the AWS error
*code* is kept (``StsError.code``). The AWS error message is dropped, because
it can name the identity (role, provider, subject) behind the request.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx

__all__ = ["AssumedRoleCredentials", "StsError", "assume_role_with_web_identity"]

_STS_API_VERSION = "2011-06-15"
_REGION_RE = re.compile(r"^[a-z]{2}(-[a-z0-9]+)+-\d+$")
# AWS error codes are short identifiers (``InvalidIdentityToken``,
# ``IDPCommunicationError``, ``ExpiredTokenException``); anything else is
# dropped rather than echoed.
_ERROR_CODE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9.]{0,63}$")
_XML_ERROR_CODE_RE = re.compile(r"<Code>\s*([^<]{1,64}?)\s*</Code>")


class StsError(Exception):
    """An STS call failed.

    ``code`` is the AWS error code when STS returned one (``None`` for a
    transport failure or an unreadable response); ``http_status`` is the HTTP
    status (``None`` when no response arrived). The message never carries the
    AWS error message or the token.
    """

    def __init__(self, message: str, *, code: str | None = None, http_status: int | None = None):
        super().__init__(message)
        self.code = code
        self.http_status = http_status

    def __repr__(self) -> str:
        return f"StsError(code={self.code!r}, http_status={self.http_status!r})"


@dataclass(frozen=True)
class AssumedRoleCredentials:
    """Temporary AWS credentials returned by STS; ``repr`` hides the secrets."""

    access_key_id: str
    secret_access_key: str = field(repr=False)
    session_token: str = field(repr=False)
    #: Timezone-aware UTC expiry, as STS reported it.
    expiration: datetime


def _endpoint(region: str, endpoint_url: str | None) -> str:
    if endpoint_url is not None:
        parsed = urlparse(endpoint_url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("STS endpoint_url must be an absolute https:// URL")
        return endpoint_url
    if not _REGION_RE.match(region):
        raise ValueError(f"invalid AWS region {region!r}")
    return f"https://sts.{region}.amazonaws.com/"


def _error_code(response: httpx.Response) -> str | None:
    code: Any = None
    try:
        doc = response.json()
    except ValueError:
        match = _XML_ERROR_CODE_RE.search(response.text)
        code = match.group(1) if match else None
    else:
        # Read the two known shapes directly; any other shape leaves code=None.
        try:
            code = doc["Error"]["Code"] if "Error" in doc else doc["ErrorResponse"]["Error"]["Code"]
        except (KeyError, TypeError, AttributeError):
            code = None
    if isinstance(code, str) and _ERROR_CODE_RE.match(code):
        return code
    return None


def _expiration(value: Any) -> datetime:
    # STS's JSON serialisation gives an epoch number; the XML one an ISO string.
    if isinstance(value, int | float) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, tz=UTC)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    raise ValueError("missing Expiration")


async def assume_role_with_web_identity(
    client: httpx.AsyncClient,
    *,
    region: str,
    role_arn: str,
    role_session_name: str,
    web_identity_token: str,
    duration_seconds: int,
    endpoint_url: str | None = None,
) -> AssumedRoleCredentials:
    """Exchange ``web_identity_token`` for temporary credentials of ``role_arn``.

    The request goes to ``https://sts.<region>.amazonaws.com/``, or to
    ``endpoint_url`` (an ``https://`` URL, for example an STS VPC interface
    endpoint) when given.

    Raises:
        ValueError: ``region`` or ``endpoint_url`` is malformed (nothing is sent).
        StsError: the call failed: a transport error, a non-2xx answer (with
            STS's error code when it gave one), or an unreadable response.
    """
    url = _endpoint(region, endpoint_url)
    body = urlencode(
        {
            "Action": "AssumeRoleWithWebIdentity",
            "Version": _STS_API_VERSION,
            "RoleArn": role_arn,
            "RoleSessionName": role_session_name,
            "WebIdentityToken": web_identity_token,
            "DurationSeconds": str(duration_seconds),
        }
    )
    try:
        response = await client.post(
            url,
            content=body,
            headers={
                "content-type": "application/x-www-form-urlencoded",
                "accept": "application/json",
            },
        )
    except httpx.HTTPError as exc:
        raise StsError(f"STS request failed ({type(exc).__name__})") from None
    if not response.is_success:
        raise StsError(
            "STS AssumeRoleWithWebIdentity was refused",
            code=_error_code(response),
            http_status=response.status_code,
        )
    try:
        credentials = response.json()["AssumeRoleWithWebIdentityResponse"][
            "AssumeRoleWithWebIdentityResult"
        ]["Credentials"]
        return AssumedRoleCredentials(
            access_key_id=str(credentials["AccessKeyId"]),
            secret_access_key=str(credentials["SecretAccessKey"]),
            session_token=str(credentials["SessionToken"]),
            expiration=_expiration(credentials.get("Expiration")),
        )
    except (ValueError, KeyError, TypeError):
        raise StsError("unexpected STS response shape", http_status=response.status_code) from None

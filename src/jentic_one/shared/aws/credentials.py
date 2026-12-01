"""AWS credentials from the standard runtime sources, without boto3.

The chain resolves credentials the way the AWS SDKs' default chain does for
workloads, on ``httpx`` and the standard library:

1. **Static environment** — ``AWS_ACCESS_KEY_ID`` + ``AWS_SECRET_ACCESS_KEY``
   (and ``AWS_SESSION_TOKEN``). Never expires.
2. **Container credentials** — the ECS/Fargate task role and EKS Pod Identity,
   from ``AWS_CONTAINER_CREDENTIALS_RELATIVE_URI`` or ``…_FULL_URI``, with
   ``AWS_CONTAINER_AUTHORIZATION_TOKEN`` or ``…_TOKEN_FILE``.
3. **Web identity** — EKS IRSA: ``AWS_WEB_IDENTITY_TOKEN_FILE`` +
   ``AWS_ROLE_ARN``, exchanged at the regional STS endpoint with
   ``AssumeRoleWithWebIdentity`` (an unsigned call: the token is the proof).

It never reads shared config files, profiles or instance metadata.

Credentials are separate from signing: :meth:`AwsCredentialChain.get` returns
:class:`AwsCredentials`, and :func:`signing_material` binds a region and
service per request, so one chain serves calls to several regions.

Temporary credentials are cached and refreshed shortly before they expire,
with one resolution at a time. :meth:`AwsCredentialChain.invalidate` drops a
set AWS rejected. Secret values are never logged or rendered by ``repr``.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlencode, urlsplit

import httpx
import structlog

from jentic_one.shared.aws.sigv4 import SigV4Material

__all__ = [
    "AwsCredentialChain",
    "AwsCredentials",
    "CredentialResolutionError",
    "signing_material",
]

_log = structlog.get_logger(__name__)

#: The link-local host serving ECS/Fargate task-role credentials for RELATIVE_URI.
_ECS_CREDENTIALS_HOST: Final = "http://169.254.170.2"
#: Hosts a plain-HTTP FULL_URI may name, as the AWS SDKs allow: loopback, the
#: ECS endpoint and the EKS Pod Identity agent. Anything else could receive the
#: authorization token, so it is refused before any request.
_CONTAINER_LINK_LOCAL: Final = frozenset(
    {
        ipaddress.ip_address("169.254.170.2"),
        ipaddress.ip_address("169.254.170.23"),
        ipaddress.ip_address("fd00:ec2::23"),
    }
)
_DEFAULT_TIMEOUT_S: Final = 2.0
_DEFAULT_REFRESH_BEFORE_S: Final = 300.0


class CredentialResolutionError(Exception):
    """No AWS credential source is configured, or the matching source failed."""


@dataclass(frozen=True, slots=True)
class AwsCredentials:
    """One set of AWS credentials. ``repr`` never renders the secret or token.

    Attributes:
        source: Which source produced them: ``static_env``, ``container`` or
            ``web_identity``.
        expires_at: When temporary credentials expire; ``None`` for static ones.
    """

    access_key_id: str
    secret_access_key: str = field(repr=False)
    session_token: str | None = field(default=None, repr=False)
    expires_at: datetime | None = None
    source: str = "static_env"


def signing_material(creds: AwsCredentials, *, region: str, service: str) -> SigV4Material:
    """SigV4 material for one request to *service* in *region*."""
    return SigV4Material(
        access_key_id=creds.access_key_id,
        secret_access_key=creds.secret_access_key,
        region=region,
        service=service,
        session_token=creds.session_token,
    )


def _full_uri_allowed(url: str) -> bool:
    parts = urlsplit(url)
    if parts.scheme == "https":
        return bool(parts.hostname)
    if parts.scheme != "http" or not parts.hostname:
        return False
    if parts.hostname == "localhost":
        return True
    try:
        address = ipaddress.ip_address(parts.hostname)
    except ValueError:
        return False
    return address.is_loopback or address in _CONTAINER_LINK_LOCAL


def _parse_expiry(value: object) -> datetime | None:
    """An expiry as ISO-8601 text or epoch seconds (STS's JSON form)."""
    if value is None or value == "":
        return None
    if isinstance(value, int | float):
        return datetime.fromtimestamp(value, UTC)
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    raise ValueError("unrecognised expiration")


@dataclass(slots=True)
class _Cached:
    credentials: AwsCredentials
    #: ``time.monotonic()`` after which to resolve again; ``None`` never.
    refresh_at: float | None


class AwsCredentialChain:
    """Resolves and caches AWS credentials from the runtime sources above.

    Args:
        environ: Environment to read. Defaults to ``os.environ``, read at each
            resolution so a changed environment is picked up on refresh.
        http: Client for the container and STS endpoints. One is created (and
            closed by :meth:`aclose`) if omitted.
        sts_region: Region of the STS endpoint for web identity. Defaults to
            ``AWS_REGION``, then ``AWS_DEFAULT_REGION``.
        role_session_name: ``RoleSessionName`` for web identity.
        refresh_before_s: Resolve temporary credentials again this many seconds
            before they expire, so no request is signed with a set AWS rejects.
        timeout_s: Timeout of each container or STS request.
    """

    def __init__(
        self,
        *,
        environ: Mapping[str, str] | None = None,
        http: httpx.AsyncClient | None = None,
        sts_region: str | None = None,
        role_session_name: str = "jentic-one",
        refresh_before_s: float = _DEFAULT_REFRESH_BEFORE_S,
        timeout_s: float = _DEFAULT_TIMEOUT_S,
    ) -> None:
        self._environ = environ
        self._http = http
        self._owns_http = http is None
        self._sts_region = sts_region
        self._role_session_name = role_session_name
        self._refresh_before_s = refresh_before_s
        self._timeout_s = timeout_s
        self._cached: _Cached | None = None
        self._lock = asyncio.Lock()

    async def get(self) -> AwsCredentials:
        """Current credentials, resolving them when absent or about to expire.

        Raises:
            CredentialResolutionError: No source is configured, or it failed.
        """
        cached = self._fresh()
        if cached is not None:
            return cached
        async with self._lock:
            cached = self._fresh()
            if cached is not None:
                return cached
            credentials = await self._resolve()
            self._cached = _Cached(credentials, self._refresh_at(credentials.expires_at))
            _log.info("aws_credentials_resolved", source=credentials.source)
            return credentials

    def invalidate(self, stale: AwsCredentials) -> None:
        """Drop *stale* so the next :meth:`get` resolves again.

        Call it when AWS rejects the credentials (expired token, bad signature,
        unknown key id). A newer set another caller resolved meanwhile is kept.
        """
        if self._cached is not None and self._cached.credentials is stale:
            self._cached = None

    async def aclose(self) -> None:
        """Close the HTTP client if this chain created it. Idempotent."""
        if self._owns_http and self._http is not None:
            await self._http.aclose()
            self._http = None

    # -- internals -------------------------------------------------------------

    def _env(self) -> Mapping[str, str]:
        return self._environ if self._environ is not None else os.environ

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            # Never follow a redirect: it could carry the authorization token
            # to a host the FULL_URI check never saw.
            self._http = httpx.AsyncClient(timeout=self._timeout_s, follow_redirects=False)
        return self._http

    def _fresh(self) -> AwsCredentials | None:
        cached = self._cached
        if cached is None:
            return None
        if cached.refresh_at is not None and time.monotonic() >= cached.refresh_at:
            return None
        return cached.credentials

    def _refresh_at(self, expires_at: datetime | None) -> float | None:
        if expires_at is None:
            return None
        remaining = (expires_at - datetime.now(UTC)).total_seconds()
        return time.monotonic() + max(remaining - self._refresh_before_s, 0.0)

    async def _resolve(self) -> AwsCredentials:
        env = self._env()
        if env.get("AWS_ACCESS_KEY_ID") and env.get("AWS_SECRET_ACCESS_KEY"):
            return AwsCredentials(
                access_key_id=env["AWS_ACCESS_KEY_ID"],
                secret_access_key=env["AWS_SECRET_ACCESS_KEY"],
                session_token=env.get("AWS_SESSION_TOKEN") or None,
                source="static_env",
            )
        if env.get("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI") or env.get(
            "AWS_CONTAINER_CREDENTIALS_FULL_URI"
        ):
            return await self._from_container(env)
        if env.get("AWS_WEB_IDENTITY_TOKEN_FILE") and env.get("AWS_ROLE_ARN"):
            return await self._from_web_identity(env)
        raise CredentialResolutionError(
            "no AWS credential source configured (checked static env, container "
            "credentials, web identity)"
        )

    def _container_authorization(self, env: Mapping[str, str]) -> str | None:
        token_file = env.get("AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE")
        if token_file:
            try:
                return Path(token_file).read_text().strip() or None
            except OSError as exc:
                raise CredentialResolutionError(
                    "container authorization token file unreadable"
                ) from exc
        return env.get("AWS_CONTAINER_AUTHORIZATION_TOKEN") or None

    async def _from_container(self, env: Mapping[str, str]) -> AwsCredentials:
        relative = env.get("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI")
        if relative:
            url = _ECS_CREDENTIALS_HOST + relative
        else:
            url = env["AWS_CONTAINER_CREDENTIALS_FULL_URI"]
            if not _full_uri_allowed(url):
                raise CredentialResolutionError(
                    "AWS_CONTAINER_CREDENTIALS_FULL_URI must be https, or http to a "
                    "loopback, ECS or EKS Pod Identity host"
                )
        headers: dict[str, str] = {}
        token = self._container_authorization(env)
        if token:
            headers["authorization"] = token
        try:
            response = await self._client().get(url, headers=headers)
            response.raise_for_status()
            doc: dict[str, Any] = response.json()
            return AwsCredentials(
                access_key_id=doc["AccessKeyId"],
                secret_access_key=doc["SecretAccessKey"],
                session_token=doc.get("Token"),
                expires_at=_parse_expiry(doc.get("Expiration")),
                source="container",
            )
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            raise CredentialResolutionError(
                f"container credential endpoint request failed ({type(exc).__name__})"
            ) from None

    async def _from_web_identity(self, env: Mapping[str, str]) -> AwsCredentials:
        region = self._sts_region or env.get("AWS_REGION") or env.get("AWS_DEFAULT_REGION")
        if not region:
            raise CredentialResolutionError(
                "web identity needs an STS region: set AWS_REGION or AWS_DEFAULT_REGION"
            )
        try:
            token = Path(env["AWS_WEB_IDENTITY_TOKEN_FILE"]).read_text().strip()
        except OSError as exc:
            raise CredentialResolutionError("web identity token file unreadable") from exc
        body = urlencode(
            {
                "Action": "AssumeRoleWithWebIdentity",
                "Version": "2011-06-15",
                "RoleArn": env["AWS_ROLE_ARN"],
                "RoleSessionName": self._role_session_name,
                "WebIdentityToken": token,
            }
        )
        try:
            response = await self._client().post(
                f"https://sts.{region}.amazonaws.com/",
                content=body,
                headers={
                    "content-type": "application/x-www-form-urlencoded",
                    "accept": "application/json",
                },
            )
            response.raise_for_status()
            doc = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise CredentialResolutionError("STS AssumeRoleWithWebIdentity failed") from exc
        try:
            credentials = doc["AssumeRoleWithWebIdentityResponse"][
                "AssumeRoleWithWebIdentityResult"
            ]["Credentials"]
            return AwsCredentials(
                access_key_id=credentials["AccessKeyId"],
                secret_access_key=credentials["SecretAccessKey"],
                session_token=credentials.get("SessionToken"),
                expires_at=_parse_expiry(credentials.get("Expiration")),
                source="web_identity",
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise CredentialResolutionError("unexpected STS response shape") from exc

"""Minting federation tokens: claims, checks, the JWS, the mint log and the metric."""

from __future__ import annotations

import base64
import json
import re
import secrets
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import structlog

from jentic_one.shared.auth.actor_status import read_user_status
from jentic_one.shared.auth.federation.errors import (
    FederationAudienceError,
    FederationClaimsError,
    FederationConfigError,
    FederationDisabledError,
    FederationError,
    FederationSignerError,
    FederationSubjectError,
    FederationTtlError,
)
from jentic_one.shared.auth.federation.signer import (
    get_federation_signer,
    verify_federation_signer,
)
from jentic_one.shared.context import Context
from jentic_one.shared.metrics import get_meter

__all__ = [
    "AWS_SOURCE_IDENTITY_CLAIM",
    "AWS_TAGS_CLAIM",
    "MAX_TOKEN_BYTES",
    "MIN_TOKEN_TTL_SECONDS",
    "REGISTERED_CLAIMS",
    "FederationToken",
    "aws_session_tags_claim",
    "mint_federation_token",
]

_log = structlog.get_logger(__name__)
_meter = get_meter("jentic_one.auth")
_minted_counter = _meter.create_counter(
    "auth.federation.tokens_minted",
    description=(
        "Federation token mint attempts by requested audience (``other`` when "
        "outside the allow-list) and outcome"
    ),
)

#: The claim AWS STS reads session tags from (``principal_tags`` and
#: ``transitive_tag_keys``); build its value with :func:`aws_session_tags_claim`.
AWS_TAGS_CLAIM = "https://aws.amazon.com/tags"
#: The claim AWS STS reads the session's source identity from.
AWS_SOURCE_IDENTITY_CLAIM = "https://aws.amazon.com/source_identity"

#: Claims the seam sets itself; ``extra_claims`` may not redefine them.
REGISTERED_CLAIMS: frozenset[str] = frozenset(
    {"iss", "sub", "aud", "iat", "nbf", "exp", "jti", "act"}
)
MIN_TOKEN_TTL_SECONDS = 60
#: Upper bound on the encoded token (AWS STS accepts up to 20,000 characters).
MAX_TOKEN_BYTES = 8192

_USER_ID_PREFIX = "usr_"
_AWS_MAX_TAGS = 50
_AWS_TAG_KEY_MAX = 128
_AWS_TAG_VALUE_MAX = 256
# AWS tag character set: Unicode letters, digits, whitespace and ``_ . : / = + - @``.
_AWS_TAG_CHARS_RE = re.compile(r"^[\w\s.:/=+\-@]*$")


@dataclass(frozen=True)
class FederationToken:
    """A minted federation token; ``repr`` hides the token itself."""

    token: str = field(repr=False)
    jti: str
    kid: str
    issued_at: datetime
    expires_at: datetime


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _json(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":"), allow_nan=False, ensure_ascii=False).encode()


def _check_aws_tag_text(kind: str, text: str, *, min_len: int, max_len: int) -> None:
    if not isinstance(text, str) or not (min_len <= len(text) <= max_len):
        raise FederationClaimsError(
            f"AWS session tag {kind}s must be strings of {min_len} to {max_len} characters"
        )
    if not _AWS_TAG_CHARS_RE.match(text):
        raise FederationClaimsError(
            f"AWS session tag {kind} contains a character outside the AWS tag character set"
        )


def aws_session_tags_claim(
    tags: Mapping[str, str], transitive: Iterable[str] = ()
) -> dict[str, Any]:
    """The value of :data:`AWS_TAGS_CLAIM` for ``tags``, checked against AWS's limits.

    Returns ``{"principal_tags": {key: [value]}, "transitive_tag_keys": [...]}``
    (``transitive_tag_keys`` only when non-empty).

    Raises:
        FederationClaimsError: more than 50 tags, a key outside 1 to 128 or a
            value outside 0 to 256 characters, a character outside the AWS tag
            set, an ``aws:`` key prefix, keys equal ignoring case, or a
            transitive key that is not a tag.
    """
    if len(tags) > _AWS_MAX_TAGS:
        raise FederationClaimsError(f"at most {_AWS_MAX_TAGS} AWS session tags are allowed")
    seen: set[str] = set()
    for key, value in tags.items():
        _check_aws_tag_text("key", key, min_len=1, max_len=_AWS_TAG_KEY_MAX)
        _check_aws_tag_text("value", value, min_len=0, max_len=_AWS_TAG_VALUE_MAX)
        if key.lower().startswith("aws:"):
            raise FederationClaimsError("AWS session tag keys must not start with 'aws:'")
        if key.lower() in seen:
            raise FederationClaimsError("AWS session tag keys must be unique ignoring case")
        seen.add(key.lower())
    transitive_keys = list(transitive)
    for key in transitive_keys:
        if key not in tags:
            raise FederationClaimsError("every transitive AWS tag key must be one of the tags")
    claim: dict[str, Any] = {"principal_tags": {k: [v] for k, v in tags.items()}}
    if transitive_keys:
        claim["transitive_tag_keys"] = transitive_keys
    return claim


def _record(audience: str, outcome: str) -> None:
    _minted_counter.add(1, {"audience": audience, "outcome": outcome})


async def _check_subject(ctx: Context, subject: str) -> None:
    if not subject.startswith(_USER_ID_PREFIX):
        raise FederationSubjectError("the federation subject must be a user id (usr_...)")
    # DatabaseUnavailableError propagates: "could not ask" is not a refusal.
    status = await read_user_status(ctx.admin_db, subject)
    if status is None or not status.accepts_credentials:
        raise FederationSubjectError("the federation subject is not an active user")


async def mint_federation_token(
    ctx: Context,
    *,
    subject: str,
    audience: str,
    ttl_seconds: int,
    actor: str | None = None,
    extra_claims: Mapping[str, Any] | None = None,
) -> FederationToken:
    """Mint a short-lived federation token for ``subject``, signed by the federation signer.

    The token's claims are ``iss`` (``auth.federation.issuer``), ``sub``,
    ``aud``, ``iat``, ``nbf`` (= ``iat``), ``exp``, a random 128-bit ``jti``,
    ``act`` (``{"sub": actor}``, RFC 8693) when ``actor`` is given, and
    ``extra_claims``. The header carries the signer's ``alg`` and ``kid`` and
    ``typ: JWT``.

    **No authorization beyond the subject check.** The seam re-checks on every
    call that ``subject`` is an active, non-deleted user; the caller decides
    beforehand that the request may act for that user. Every mint is logged
    (``federation_token_minted``: ``jti``, ``sub``, ``aud``, ``kid``, ``exp``,
    ``act``; never the token) and counted (``auth.federation.tokens_minted``).

    Raises:
        FederationDisabledError: ``auth.federation.enabled`` is off.
        FederationAudienceError: ``audience`` is not allowed.
        FederationTtlError: ``ttl_seconds`` is outside 60 to ``max_ttl_seconds``.
        FederationClaimsError: an extra claim redefines a registered claim, a
            value is not JSON, or the token would exceed 8 KiB.
        FederationSubjectError: ``subject`` is not an active, non-deleted user.
        FederationConfigError: no usable signer on this process.
        FederationSignerError: the signer failed.
        DatabaseUnavailableError: the subject check could not reach the database.
    """
    config = ctx.config.auth.federation
    metric_audience = audience if audience in config.allowed_audiences else "other"
    try:
        token = await _mint(
            ctx,
            subject=subject,
            audience=audience,
            ttl_seconds=ttl_seconds,
            actor=actor,
            extra_claims=extra_claims,
        )
    except FederationError as exc:
        _record(metric_audience, _OUTCOMES.get(type(exc), "refused"))
        _log.warning(
            "federation_token_refused",
            reason=_OUTCOMES.get(type(exc), "refused"),
            sub=subject,
            aud=metric_audience,
        )
        raise
    _record(metric_audience, "minted")
    return token


async def _mint(
    ctx: Context,
    *,
    subject: str,
    audience: str,
    ttl_seconds: int,
    actor: str | None,
    extra_claims: Mapping[str, Any] | None,
) -> FederationToken:
    config = ctx.config.auth.federation
    if not config.enabled:
        raise FederationDisabledError("workload identity federation is disabled")
    if audience not in config.allowed_audiences:
        raise FederationAudienceError("the requested audience is not allowed")
    if not (MIN_TOKEN_TTL_SECONDS <= ttl_seconds <= config.max_ttl_seconds):
        raise FederationTtlError(
            f"ttl_seconds must be between {MIN_TOKEN_TTL_SECONDS} and {config.max_ttl_seconds}"
        )
    extras = dict(extra_claims or {})
    reserved = sorted(REGISTERED_CLAIMS.intersection(extras))
    if reserved:
        raise FederationClaimsError(f"extra claims may not redefine {', '.join(reserved)}")
    signer = get_federation_signer(config)
    verify_federation_signer(signer, ctx.config.auth)
    await _check_subject(ctx, subject)

    issued_at = int(time.time())
    expires_at = issued_at + ttl_seconds
    jti = secrets.token_urlsafe(16)
    claims: dict[str, Any] = {
        "iss": config.issuer,
        "sub": subject,
        "aud": audience,
        "iat": issued_at,
        "nbf": issued_at,
        "exp": expires_at,
        "jti": jti,
    }
    if actor is not None:
        claims["act"] = {"sub": actor}
    claims.update(extras)
    header = {"alg": signer.alg, "kid": signer.kid, "typ": "JWT"}
    try:
        signing_input = f"{_b64url(_json(header))}.{_b64url(_json(claims))}".encode("ascii")
    except (TypeError, ValueError) as exc:
        raise FederationClaimsError("extra claim values must be JSON-serialisable") from exc
    # A signature is at most a few hundred bytes (512 for RSA-4096); refuse
    # before signing so an oversized request never reaches a remote signer.
    if len(signing_input) + 700 > MAX_TOKEN_BYTES:
        raise FederationClaimsError(f"the token would exceed {MAX_TOKEN_BYTES} bytes")
    try:
        signature = await signer.sign(signing_input)
    except Exception as exc:
        raise FederationSignerError(f"the federation signer failed ({type(exc).__name__})") from exc
    token = f"{signing_input.decode('ascii')}.{_b64url(signature)}"
    if len(token) > MAX_TOKEN_BYTES:
        raise FederationClaimsError(f"the token would exceed {MAX_TOKEN_BYTES} bytes")
    _log.info(
        "federation_token_minted",
        jti=jti,
        sub=subject,
        aud=audience,
        kid=signer.kid,
        exp=expires_at,
        act=actor,
    )
    return FederationToken(
        token=token,
        jti=jti,
        kid=signer.kid,
        issued_at=datetime.fromtimestamp(issued_at, tz=UTC),
        expires_at=datetime.fromtimestamp(expires_at, tz=UTC),
    )


_OUTCOMES: dict[type[FederationError], str] = {
    FederationDisabledError: "disabled",
    FederationAudienceError: "audience_refused",
    FederationTtlError: "ttl_refused",
    FederationClaimsError: "claims_refused",
    FederationSubjectError: "subject_refused",
    FederationSignerError: "signer_error",
    FederationConfigError: "config_error",
}

"""Central secret redaction.

A single, app-wide guard so secrets/tokens/decrypted credentials never reach
logs, traces, or error messages. The redaction is *defence in depth*: callers
should still avoid logging credentials, but if one slips into a log call's
key/value pair, the structlog processor here scrubs it before any renderer
(stdout or the JSON file sink) ever serialises it.

Two complementary strategies:

* **Key-based** — any mapping key whose lowercased name *contains* one of
  :data:`SENSITIVE_KEY_SUBSTRINGS` has its value replaced wholesale with
  :data:`REDACTED`. This catches structured fields (``authorization``,
  ``api_key``, ``set-cookie``, ``client_secret`` …) regardless of their value
  shape.
* **Value-based** — free-text strings are scanned for embedded auth material
  (``Bearer <token>``, ``Basic <b64>``, compact JWTs, bare platform tokens such
  as ``jak_``/``at_`` keys and ``inv_`` invite tokens, common provider key
  shapes such as ``sk-`` and ``AKIA`` keys) so a credential that lands in an
  otherwise-innocuous field (an error message, a URL) is still masked.

Both are applied recursively across nested dicts / lists / tuples so the whole
``event_dict`` is covered, not just its top level.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, MutableMapping
from typing import Any, Final
from urllib.parse import SplitResult, urlsplit, urlunsplit

REDACTED: Final = "***REDACTED***"

# Lowercased substrings; a mapping key matches if it *contains* any of these.
# Substring (not exact) matching deliberately catches variants like
# ``x-api-key``, ``client_secret``, ``db_password``, ``refresh_token`` without
# enumerating every spelling.
#
# Note: ``_token`` / ``-token`` (not bare ``token``) to avoid blanking non-secret
# metadata keys like ``token_type``, ``token_count``, ``token_type_hint``.
SENSITIVE_KEY_SUBSTRINGS: Final[frozenset[str]] = frozenset(
    {
        "authorization",
        "auth_token",
        "_token",
        "-token",
        "secret",
        "password",
        "passwd",
        "passphrase",
        "api_key",
        "apikey",
        "api-key",
        "cookie",
        "credential",
        "private_key",
        "private-key",
        "privatekey",
        "encrypted_secret",
        "encrypted_password",
        "session_key",
        "code_verifier",
        "device_code",
        "assertion",
    }
)

# Keys that are sensitive only as an exact (case-insensitive) match.
# Bare "token" is sensitive (it IS the credential), but as a substring it
# over-matches (token_type, token_count).
_SENSITIVE_EXACT_KEYS: Final[frozenset[str]] = frozenset({"token"})

# Inline auth material embedded in free-text values. The scheme/label is kept so
# the log still reads sensibly ("Bearer ***REDACTED***"); only the secret part
# is masked. Compact JWS strings are replaced wholesale with REDACTED.
_VALUE_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9\-._~+/]+=*"), rf"\1 {REDACTED}"),
    (re.compile(r"(?i)\b(Basic)\s+[A-Za-z0-9+/]+=*"), rf"\1 {REDACTED}"),
    (
        re.compile(
            r"(?im)\b((?:proxy-)?authorization|x-api-key|api-key|x-auth-token)"
            r"\s*:\s*(?!Bearer\b|Basic\b|\*\*\*REDACTED\*\*\*)"
            r"(?:(?:token|apikey|digest|bot|ssws)\s+(?!\*\*\*REDACTED\*\*\*))?\S+"
        ),
        rf"\1: {REDACTED}",
    ),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+"),
        REDACTED,
    ),
    # Bare platform tokens: agent API keys (``jak_``), client secrets (``jcs_``),
    # OAuth access/refresh tokens (``at_``/``rt_``) and registration access
    # tokens (``rat_``). Each is the prefix plus ``secrets.token_urlsafe(32)``,
    # exactly 43 URL-safe base64 characters, so the match is anchored on that
    # length with no identifier character on either side. That keeps ordinary
    # words and identifiers (``created_at_x``, ``format_v2``, a 27-character
    # KSUID behind a short prefix) out of it. The prefix is kept so a log still
    # says which kind of token was masked.
    (
        re.compile(r"(?<![A-Za-z0-9_-])(jak|jcs|at|rt|rat)_[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])"),
        rf"\1_{REDACTED}",
    ),
    # Invite tokens (``inv_``): the prefix plus 32 random bytes as lowercase,
    # unpadded base32, exactly 52 characters of ``a-z2-7``. Anyone holding one
    # can accept the invite, so it is masked like the other platform tokens.
    (
        re.compile(r"(?<![A-Za-z0-9_-])inv_[a-z2-7]{52}(?![A-Za-z0-9_-])"),
        f"inv_{REDACTED}",
    ),
    # Common upstream provider key shapes. ``sk-`` keys (``sk-...``,
    # ``sk-proj-...``, ``sk-ant-...``) need a long body that contains a digit,
    # so kebab-case words that happen to start with ``sk-`` are left alone. AWS
    # access key ids are ``AKIA``/``ASIA`` plus 16 uppercase alphanumerics.
    (
        re.compile(r"(?<![A-Za-z0-9_-])sk-(?=[A-Za-z0-9_-]*[0-9])[A-Za-z0-9_-]{20,}"),
        f"sk-{REDACTED}",
    ),
    (
        re.compile(r"(?<![A-Za-z0-9])(AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])"),
        rf"\1{REDACTED}",
    ),
)

# JSON-encoded and form-urlencoded secret fields embedded inside ordinary strings
# (such as raw or truncated HTTP response bodies or exception messages).
_SENSITIVE_FIELD_NAME_PATTERN: Final[str] = (
    r"(?:[A-Za-z0-9_.-]*(?:_token|-token|secret|password|passwd|passphrase|api_key|apikey|api-key"
    r"|cookie|credential|private_key|private-key|privatekey|session_key|code_verifier|assertion)"
    r"|token|authorization|device_code|code_verifier|client_assertion|assertion|code)"
)
_JSON_SECRET_FIELD_PATTERN: Final[re.Pattern[str]] = re.compile(
    rf"(?i)(?P<prefix>[\"']{_SENSITIVE_FIELD_NAME_PATTERN}[\"']\s*:\s*)"
    rf"(?P<value_quote>[\"'])"
    rf"(?:\\.|(?!(?P=value_quote))[^\\])*(?P<closing>(?P=value_quote)|$)"
)
_FORM_SECRET_FIELD_PATTERN: Final[re.Pattern[str]] = re.compile(
    rf"(?i)(?<![A-Za-z0-9_.-])({_SENSITIVE_FIELD_NAME_PATTERN}=)([^\s&;\"'<>]+)"
)
_URL_USERINFO_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?i)(\b[a-z][a-z0-9+.-]*://)([^/\s:@]+:[^/\s@]+@)"
)


_MAX_REDACT_DEPTH: Final[int] = 32


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in _SENSITIVE_EXACT_KEYS:
        return True
    return any(sub in lowered for sub in SENSITIVE_KEY_SUBSTRINGS)


def _redact_str(value: str) -> str:
    """Mask any embedded auth material in a free-text string."""
    redacted = value
    for pattern, replacement in _VALUE_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    redacted = _URL_USERINFO_PATTERN.sub(rf"\1{REDACTED}@", redacted)
    redacted = _JSON_SECRET_FIELD_PATTERN.sub(
        rf"\g<prefix>\g<value_quote>{REDACTED}\g<closing>", redacted
    )
    redacted = _FORM_SECRET_FIELD_PATTERN.sub(rf"\g<1>{REDACTED}", redacted)
    return redacted


def redact_value(value: Any, *, _depth: int = 0) -> Any:
    """Recursively redact ``value``, masking sensitive-keyed entries and auth material.

    Containers are rebuilt rather than mutated in place, so the caller's
    original object is left untouched (important when the same structure is
    also returned to a client or persisted).
    """
    if _depth >= _MAX_REDACT_DEPTH:
        return REDACTED
    if isinstance(value, Mapping):
        return {key: _redact_member(key, member, _depth) for key, member in value.items()}
    if isinstance(value, list):
        return [redact_value(item, _depth=_depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item, _depth=_depth + 1) for item in value)
    if isinstance(value, str):
        return _redact_str(value)
    return value


def _redact_member(key: Any, value: Any, _depth: int = 0) -> Any:
    """Redact a single mapping entry: mask the whole value if its key is sensitive."""
    if isinstance(key, str) and _is_sensitive_key(key):
        return REDACTED
    return redact_value(value, _depth=_depth + 1)


def redact_url_query(url: str) -> str:
    """Mask every query-string value (and any userinfo) in ``url``.

    Keeps scheme, host, port, path and the parameter *names*, so an outbound
    request stays identifiable in a log line or span; the values are replaced
    with :data:`REDACTED` because the broker injects ``location=query`` API keys
    there. Names are kept verbatim (not re-encoded); a bare pair without ``=``
    and any fragment are masked whole. A URL that cannot be parsed is replaced
    wholesale rather than passed through.
    """
    try:
        parts = urlsplit(url)
        netloc = parts.netloc.rsplit("@", 1)[-1]
        return urlunsplit(
            SplitResult(
                parts.scheme,
                netloc,
                parts.path,
                redact_query_string(parts.query),
                parts.fragment and REDACTED,
            )
        )
    except ValueError:
        return REDACTED


def redact_query_string(query: str) -> str:
    """Mask every value in a bare query string (``a=1&b`` -> ``a=***&***``).

    The names are kept; a bare pair without ``=`` may itself be the secret, so
    it is masked whole. Shared by :func:`redact_url_query` and callers that hold
    only the query component (e.g. a span's ``url.query`` attribute).
    """
    if not query:
        return query
    return "&".join(
        (f"{pair.split('=', 1)[0]}={REDACTED}" if "=" in pair else REDACTED) if pair else pair
        for pair in query.split("&")
    )


def redact_mapping(data: Mapping[str, Any]) -> dict[str, Any]:
    """Public helper: redact a mapping (e.g. a headers dict) for safe logging."""
    return {key: _redact_member(key, value) for key, value in data.items()}


def redact_event(
    _logger: Any, _method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """structlog processor: redact secrets from every log event before rendering.

    Wired into the ``ProcessorFormatter`` chain (after ``remove_processors_meta``,
    before the renderer) for both the stdout and JSON-file sinks. Every record —
    whether emitted via structlog or routed through stdlib ``logging`` — passes
    through the formatter, so this is the single app-wide redaction chokepoint.
    """
    return {key: _redact_member(key, value) for key, value in event_dict.items()}


def secret_preview(cleartext: str) -> str:
    """Return a redacted preview of a secret: an ellipsis plus its last 3 characters.

    Secrets of 3 characters or fewer are fully masked. Stored next to a
    credential so a user can recognise it without revealing it.
    """
    if len(cleartext) <= 3:
        return "…***"
    return "…" + cleartext[-3:]

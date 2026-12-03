"""Errors raised by the workload identity federation seam.

Every refusal is a :class:`FederationError` subclass, so a caller can catch the
base class and map it to its own error. A database that cannot answer the
subject check raises ``DatabaseUnavailableError`` instead (retryable, not a
refusal). No message carries a token or key material.
"""

from __future__ import annotations

__all__ = [
    "FederationAudienceError",
    "FederationClaimsError",
    "FederationConfigError",
    "FederationDisabledError",
    "FederationError",
    "FederationSignerError",
    "FederationSubjectError",
    "FederationTtlError",
]


class FederationError(Exception):
    """Base class: a federation token could not be minted."""


class FederationDisabledError(FederationError):
    """``auth.federation.enabled`` is off."""


class FederationConfigError(FederationError):
    """The federation config cannot mint (unknown signer, no signing key)."""


class FederationAudienceError(FederationError):
    """The requested ``aud`` is not in ``auth.federation.allowed_audiences``."""


class FederationTtlError(FederationError):
    """The requested lifetime is below 60 s or above ``max_ttl_seconds``."""


class FederationSubjectError(FederationError):
    """The subject is not an active, non-deleted user."""


class FederationClaimsError(FederationError):
    """Extra claims are invalid: a registered claim, non-JSON values, or too large."""


class FederationSignerError(FederationError):
    """The signer failed to sign."""

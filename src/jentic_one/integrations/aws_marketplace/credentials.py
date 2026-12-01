"""AWS signing material for the entitlement check, from the shared credential chain.

The credential sources (static environment, ECS/EKS container credentials, EKS
IRSA web identity) live in :mod:`jentic_one.shared.aws.credentials`. This
module binds them to the one region and service the license client signs for,
and keeps the entitlement-specific settings: a 120-second refresh margin and
the ``jentic-entitlement`` role session name.
"""

from __future__ import annotations

from typing import Final

import httpx

from jentic_one.shared.aws.credentials import (
    AwsCredentialChain,
    CredentialResolutionError,
    signing_material,
)
from jentic_one.shared.aws.sigv4 import SigV4Material

__all__ = ["CredentialProvider", "CredentialResolutionError"]

#: Refresh temporary credentials this many seconds before they expire, so an
#: in-flight check never signs with material AWS already rejects.
_EXPIRY_SKEW_S: Final = 120.0
_ROLE_SESSION_NAME: Final = "jentic-entitlement"


class CredentialProvider:
    """Resolves and caches SigV4 material for one (region, service) pair.

    One instance is owned by the license client, so the cache and its
    single-flight lock are shared across the checker's refresh calls. The
    ``httpx.AsyncClient`` is injected (not owned): tests stub the container and
    STS endpoints with ``httpx.MockTransport``, and production shares the
    client the license client already holds.
    """

    def __init__(self, http: httpx.AsyncClient, *, region: str, service: str) -> None:
        self._region = region
        self._service = service
        self._chain = AwsCredentialChain(
            http=http,
            sts_region=region,
            role_session_name=_ROLE_SESSION_NAME,
            refresh_before_s=_EXPIRY_SKEW_S,
        )

    async def resolve(self) -> SigV4Material:
        """Return valid signing material, re-resolving expired temporaries.

        Raises :class:`CredentialResolutionError` when no source is configured
        or the matching source fails. The checker maps that to an ``UNKNOWN``
        verdict, never a crash.
        """
        credentials = await self._chain.get()
        return signing_material(credentials, region=self._region, service=self._service)

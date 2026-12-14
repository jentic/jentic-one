"""Public workload identity federation seam for in-process extensions.

Jentic One can act as an OIDC issuer for **outbound** federation: an extension
running in the same process mints a short-lived token for a user with
:func:`mint_federation_token` and presents it to a relying party that trusts
the issuer, for example AWS STS (``AssumeRoleWithWebIdentity``, helper
:func:`assume_role_with_web_identity`). The relying party verifies the token
against the issuer's discovery document and JWKS, served by the auth surface
(``auth.federation.serve_discovery``) or published as static files
(``jentic-one federation-documents``).

The issuer (``auth.federation.issuer``) and its keys are dedicated: a login ID
token (``auth.id_signing``) is never a federation token, and a federation key
that reuses an ``auth.id_signing`` key or ``kid`` fails config load.

Everything an extension needs is exported here; it imports nothing else from
``jentic_one.shared.auth`` or ``jentic_one.shared.aws``. The exports are a
compatibility contract pinned by ``tests/arch/test_federation_seam_public_api.py``.

See ``docs/development/extending-jentic-one.md`` (Workload identity federation)
and ``docs/guides/workload-identity-federation.md``.
"""

from __future__ import annotations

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
    FederationSigner,
    FederationSignerBuilder,
    register_federation_signer,
)
from jentic_one.shared.auth.federation.tokens import (
    AWS_SOURCE_IDENTITY_CLAIM,
    AWS_TAGS_CLAIM,
    FederationToken,
    aws_session_tags_claim,
    mint_federation_token,
)
from jentic_one.shared.aws.sts import (
    AssumedRoleCredentials,
    StsError,
    assume_role_with_web_identity,
)

__all__ = [
    "AWS_SOURCE_IDENTITY_CLAIM",
    "AWS_TAGS_CLAIM",
    "AssumedRoleCredentials",
    "FederationAudienceError",
    "FederationClaimsError",
    "FederationConfigError",
    "FederationDisabledError",
    "FederationError",
    "FederationSigner",
    "FederationSignerBuilder",
    "FederationSignerError",
    "FederationSubjectError",
    "FederationToken",
    "FederationTtlError",
    "StsError",
    "assume_role_with_web_identity",
    "aws_session_tags_claim",
    "mint_federation_token",
    "register_federation_signer",
]

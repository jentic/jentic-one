"""Auth surface configuration: signing keys, IdP, platform clients, trusted proxies, and login."""

from __future__ import annotations

import ipaddress
import os
import re
from typing import Any
from urllib.parse import urlparse

import structlog
from pydantic import BaseModel, Field, PrivateAttr, SecretStr, field_validator, model_validator

from jentic_one.shared.config._common import ConfigError, _csv_to_list, _normalize_optional_base_url
from jentic_one.shared.config.encryption import _KEY_ID_RE

_logger = structlog.get_logger(__name__)


class SigningKeyConfig(BaseModel):
    """A single ES256 signing key for ID token issuance."""

    kid: str = Field(
        description=(
            "Key id published in the JWKS and stamped in the ``kid`` header of ID "
            "tokens signed with this key (``[a-zA-Z0-9_-]+``)."
        ),
    )
    private_key_pem: SecretStr = Field(
        description="PEM-encoded EC P-256 private key used for ES256 signing.",
    )

    @field_validator("kid")
    @classmethod
    def _validate_kid(cls, v: str) -> str:
        if not _KEY_ID_RE.match(v):
            raise ValueError("kid must match [a-zA-Z0-9_-]+")
        return v


class IdpConfig(BaseModel):
    """External OIDC identity provider configuration."""

    enabled: bool = Field(
        default=False,
        description=(
            "Enable login via an external OIDC identity provider. When false no "
            "IdP adapter is built; /authorize stays routed and (unless "
            "auth.local_login.enabled provides the password form) ends in an "
            "OAuth server_error redirect because no sign-in path exists."
        ),
    )
    provider: str = Field(
        default="oidc",
        description=(
            "Adapter selector: ``google`` supplies Google's well-known endpoints "
            "and ``hd`` claim handling; any other value uses the generic "
            "standards-compliant OIDC adapter."
        ),
    )
    issuer: str = Field(
        default="",
        description=(
            "OIDC issuer base URL. Default authorization/token/userinfo "
            "endpoints are derived from it when the explicit ``*_endpoint`` "
            "keys are unset."
        ),
    )
    client_id: str = Field(
        default="",
        description="OAuth client ID registered with the identity provider.",
    )
    client_secret: SecretStr = Field(
        default=SecretStr(""),
        description="OAuth client secret, sent on the authorization-code exchange.",
    )
    scopes: list[str] = Field(
        default_factory=lambda: ["openid", "email", "profile"],
        description="OAuth scopes requested on the IdP authorization redirect.",
    )
    authorization_endpoint: str | None = Field(
        default=None,
        description=(
            "Explicit IdP authorization endpoint URL; overrides the "
            "issuer-derived or provider well-known default."
        ),
    )
    exchange_endpoint: str | None = Field(
        default=None,
        description=(
            "Explicit IdP token (code-exchange) endpoint URL; overrides the "
            "issuer-derived or provider well-known default."
        ),
    )
    userinfo_endpoint: str | None = Field(
        default=None,
        description=(
            "Explicit IdP userinfo endpoint URL; overrides the issuer-derived "
            "or provider well-known default."
        ),
    )
    hosted_domain: str | None = Field(
        default=None,
        description=(
            "Google ``hd`` (hosted-domain) hint. **Not an access control in "
            "the OSS build**: the claim is surfaced (see "
            "IdpClaims.hosted_domain) but never compared — the default "
            "admission policy admits every brand-new email (with zero "
            "permissions until an operator grants some). Restricting sign-in "
            "to a domain requires configuring it at the IdP or installing a "
            "custom admission policy."
        ),
    )


class PlatformClientConfig(BaseModel):
    """A static first-party OAuth client (e.g. the operator SPA).

    Platform clients authenticate via PKCE only — no client secret. They are
    defined in config (not the oauth_clients DB table) because they are
    deployment-time constants, not admin-managed dynamic registrations.
    """

    client_id: str = Field(description="OAuth client id the first-party client presents.")
    redirect_uris: list[str] = Field(
        min_length=1,
        description=(
            "Allowed absolute redirect URIs (exact match). ``https`` is required "
            "except for ``localhost`` / ``127.0.0.1``, where ``http`` is accepted."
        ),
    )

    @field_validator("redirect_uris", mode="after")
    @classmethod
    def _validate_redirect_uris(cls, uris: list[str]) -> list[str]:
        for uri in uris:
            parsed = urlparse(uri)
            if not parsed.scheme or not parsed.netloc:
                msg = f"invalid platform redirect_uri (must be an absolute URL): {uri}"
                raise ValueError(msg)
            if parsed.scheme not in ("https", "http"):
                msg = f"platform redirect_uri must use https or http: {uri}"
                raise ValueError(msg)
            if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1"):
                msg = f"http redirect_uri only allowed for localhost: {uri}"
                raise ValueError(msg)
        return uris


_SPA_CLIENT_ID = "jentic-one-spa"
_SPA_CALLBACK_PATH = "/app/auth/callback"

_LOCAL_DEV_KEY_FINGERPRINT = "d35355bfb727b96b885e0ff817efd947bc5d8a88f169cabfa764932b57b3f3db"
_LOCAL_DEV_KEY_KID = "local-dev-key"

TrustedProxyNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

_IPV4_MAPPED_NETWORK = ipaddress.IPv6Network("::ffff:0:0/96")

# Address space no arbitrary internet host can hold. A trusted-proxy network
# outside it lets any host in that range pick its own rate-limit identity via
# ``X-Forwarded-For``, so such an entry is warned about at load.
_NON_PUBLIC_IPV4_NETWORKS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("100.64.0.0/10"),
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("169.254.0.0/16"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)
_NON_PUBLIC_IPV6_NETWORKS: tuple[ipaddress.IPv6Network, ...] = (
    ipaddress.IPv6Network("::1/128"),
    ipaddress.IPv6Network("fc00::/7"),
    ipaddress.IPv6Network("fe80::/10"),
)

# Networks already warned about: config is validated more than once per
# process, and one warning per network is enough.
_warned_public_trusted_proxies: set[str] = set()


def parse_trusted_proxy(entry: str) -> TrustedProxyNetwork:
    """Parse one ``trusted_proxies`` entry into the network it trusts.

    A bare address becomes a /32 (IPv4) or /128 (IPv6); host bits in a CIDR
    are ignored (``10.1.2.3/8`` is ``10.0.0.0/8``). An IPv4-mapped IPv6 entry
    is unmapped to IPv4, matching how request addresses are compared. Zone IDs
    are rejected: matching is by address only, so a zone would silently trust
    that range on every interface.
    """
    if "%" in entry:
        raise ValueError(
            f"invalid auth.oauth_rate_limit.trusted_proxies entry {entry!r}: "
            "zone IDs ('%' suffix) are not supported"
        )
    try:
        network = ipaddress.ip_network(entry, strict=False)
    except ValueError as exc:
        raise ValueError(
            f"invalid auth.oauth_rate_limit.trusted_proxies entry {entry!r}: "
            "expected an IP address or CIDR network (e.g. 10.0.0.0/8)"
        ) from exc
    if isinstance(network, ipaddress.IPv6Network) and network.subnet_of(_IPV4_MAPPED_NETWORK):
        mapped = int(network.network_address) & 0xFFFFFFFF
        return ipaddress.IPv4Network((mapped, network.prefixlen - 96))
    return network


def _is_non_public_network(network: TrustedProxyNetwork) -> bool:
    if isinstance(network, ipaddress.IPv4Network):
        return any(network.subnet_of(allowed) for allowed in _NON_PUBLIC_IPV4_NETWORKS)
    return any(network.subnet_of(allowed) for allowed in _NON_PUBLIC_IPV6_NETWORKS)


def _warn_public_trusted_proxy_once(entry: str, network: TrustedProxyNetwork) -> None:
    if str(network) in _warned_public_trusted_proxies:
        return
    _warned_public_trusted_proxies.add(str(network))
    _logger.warning(
        "trusted_proxies_network_includes_public_addresses",
        entry=entry,
        network=str(network),
        detail=(
            "any host inside a trusted proxy network can set X-Forwarded-For "
            "and so choose its own OAuth rate-limit identity; list only the "
            "addresses your reverse proxies hold"
        ),
    )


class OAuthRateLimitConfig(BaseModel):
    """Pre-auth rate limit tunables for OAuth endpoints."""

    authorize_rpm: int = Field(
        default=30,
        description=(
            "Sustained requests/minute allowed per client network (IPv4 "
            "address or IPv6 /64) across the unauthenticated authorization "
            "flow: ``/authorize``, the IdP callback, the consent page, its "
            "submit and inline agent create, and the local-login form share "
            "one bucket, whatever "
            "``client_id`` they name. A sign-in spends two to six requests "
            "(more after a mistyped password), so the defaults admit at "
            "least five back-to-back sign-ins and then at least five a minute "
            "per network; raise both for a large shared NAT or egress IP. "
            "Behind a proxy, set "
            "``auth.oauth_rate_limit.trusted_proxies`` or every client "
            "shares the proxy's bucket."
        ),
    )
    authorize_burst: int = Field(
        default=30,
        description="Burst allowance on top of ``authorize_rpm``.",
    )
    exchange_rpm: int = Field(
        default=60,
        description=(
            "Sustained requests/minute allowed per ``client_id`` + client "
            "network (IPv4 address or IPv6 /64) on the token endpoint (also "
            "reused per client network for token revocation)."
        ),
    )
    exchange_burst: int = Field(
        default=60,
        description="Burst allowance on top of ``exchange_rpm``.",
    )
    registration_rpm: int = Field(
        default=10,
        description=(
            "Sustained requests/minute allowed per client network (IPv4 "
            "address or IPv6 /64) on anonymous dynamic client registration "
            "(``POST /oauth-clients``) and agent self-registration "
            "(``POST /register``), in its own bucket."
        ),
    )
    registration_burst: int = Field(
        default=5,
        description="Burst allowance on top of ``registration_rpm``.",
    )
    trusted_proxies: list[str] = Field(
        default_factory=list,
        description=(
            "Reverse proxies whose ``X-Forwarded-For`` header is honored when "
            "deriving the per-client rate-limit identity: IP addresses or CIDR "
            "networks (e.g. ``10.0.0.0/8``, ``fd00::/8``), matched against the "
            "socket address and each forwarded hop by network membership. "
            "Accepts a YAML list or a comma-separated string. Invalid entries "
            "fail config load. Empty (default) means the socket address is used "
            "as-is — behind a reverse proxy every request then carries the "
            "proxy's IP and all clients share one bucket, so list the proxy "
            "IPs or pod CIDR when deploying behind one. Only list ranges your "
            "proxies alone hold: any host inside a trusted network can choose "
            "its own rate-limit identity."
        ),
    )
    approval_status_rpm: int = Field(
        default=120,
        description=(
            "Sustained requests/minute allowed on the approval-pending status "
            "poll (``GET /oauth/approval/status``). Its own namespace, so "
            "polling can never drain the ``/authorize`` or registration "
            "quota: one pending tab polls at 12 rpm, so the default keeps "
            "~10 concurrent pending tabs behind one NAT inside the bucket, "
            "and the page honors ``Retry-After`` with backoff, so saturation "
            "degrades to a slower cadence rather than a thundering retry."
        ),
    )
    approval_status_burst: int = Field(
        default=60,
        description="Burst allowance on top of ``approval_status_rpm``.",
    )

    # (entries, parsed networks): keyed on the entries so an assignment or a
    # ``model_copy(update=...)`` after load can never leave a stale trust set.
    _trusted_networks_cache: tuple[tuple[str, ...], tuple[TrustedProxyNetwork, ...]] = PrivateAttr(
        default=((), ())
    )

    @field_validator("trusted_proxies", mode="before")
    @classmethod
    def _split_trusted_proxies(cls, value: Any) -> Any:
        # The env var arrives as one string; a YAML list passes through.
        return _csv_to_list(value) if isinstance(value, str) else value

    @field_validator("trusted_proxies", mode="after")
    @classmethod
    def _validate_trusted_proxies(cls, value: list[str]) -> list[str]:
        entries = [entry.strip() for entry in value]
        for entry in entries:
            network = parse_trusted_proxy(entry)
            if not _is_non_public_network(network):
                _warn_public_trusted_proxy_once(entry, network)
        return entries

    def model_post_init(self, __context: object) -> None:
        """Parse ``trusted_proxies`` at load so request-time matching never parses it."""
        entries = tuple(self.trusted_proxies)
        self._trusted_networks_cache = (entries, tuple(parse_trusted_proxy(e) for e in entries))

    @property
    def trusted_networks(self) -> tuple[TrustedProxyNetwork, ...]:
        """The parsed ``trusted_proxies`` networks, for ``client_ip`` matching.

        Parsed once per distinct entry list; a request only compares the
        entries against the cache key.
        """
        entries = tuple(self.trusted_proxies)
        cached_entries, networks = self._trusted_networks_cache
        if entries != cached_entries:
            networks = tuple(parse_trusted_proxy(e.strip()) for e in entries)
            self._trusted_networks_cache = (entries, networks)
        return networks


class LocalLoginConfig(BaseModel):
    """Local-account login form on the ``/authorize`` flow (no external IdP).

    Default **off**: ``/authorize`` behaviour is byte-identical (including the
    ``server_error`` redirect when no IdP is configured) and ``GET|POST /login``
    answer the framework's plain 404. Enabling it makes the standards-track
    native-app sign-in flow (RFC 8252: DCR + system browser + loopback redirect
    + PKCE) work against the first-party password account store, without any
    client ever handling a password. An external IdP always wins: when
    ``auth.idp.enabled`` is true the login form is never offered (no mixed
    mode in v1).
    """

    enabled: bool = Field(
        default=False,
        description=(
            "Offer a first-party password login form on the /authorize flow. "
            "Off by default; when auth.idp.enabled is true the external IdP "
            "always wins and the form is never offered."
        ),
    )


#: ``auth.federation.issuer`` path shape when this process serves the documents:
#: ``/federation/<name>``, one lowercase segment (the route's ``{name}``).
FEDERATION_ISSUER_PATH_RE = re.compile(r"^/federation/([a-z0-9-]+)$")

#: The built-in federation signer (PEM keys from ``auth.federation.signing``).
FEDERATION_PEM_SIGNER = "pem"

_FEDERATION_DEFAULT_AUDIENCE = "sts.amazonaws.com"


class FederationSigningKeyConfig(BaseModel):
    """A private EC P-256 key the built-in ``pem`` signer signs federation tokens with."""

    kid: str = Field(
        description=(
            "Key id stamped in the ``kid`` header of federation tokens signed with "
            "this key and published in the federation JWKS (``[a-zA-Z0-9_-]+``)."
        ),
    )
    private_key_pem: SecretStr = Field(
        description=(
            "PEM-encoded EC P-256 private key (ES256). Set it only on the process "
            "that mints federation tokens; never reuse an ``auth.id_signing`` key."
        ),
    )

    @field_validator("kid")
    @classmethod
    def _validate_kid(cls, v: str) -> str:
        if not _KEY_ID_RE.match(v):
            raise ValueError("kid must match [a-zA-Z0-9_-]+")
        return v

    @field_validator("private_key_pem")
    @classmethod
    def _validate_private_key(cls, v: SecretStr) -> SecretStr:
        # Lazy: shared.crypto.signing imports this package.
        from jentic_one.shared.crypto.signing import load_p256_private_key_pem

        load_p256_private_key_pem(v.get_secret_value(), label="federation signing key")
        return v


class FederationPublishedKeyConfig(BaseModel):
    """A public EC P-256 key published in the federation JWKS without its private half."""

    kid: str = Field(
        description="Key id of the published key in the federation JWKS (``[a-zA-Z0-9_-]+``).",
    )
    public_pem: str = Field(
        description="PEM-encoded (SubjectPublicKeyInfo) EC P-256 public key.",
    )

    @field_validator("kid")
    @classmethod
    def _validate_kid(cls, v: str) -> str:
        if not _KEY_ID_RE.match(v):
            raise ValueError("kid must match [a-zA-Z0-9_-]+")
        return v

    @field_validator("public_pem")
    @classmethod
    def _validate_public_key(cls, v: str) -> str:
        from jentic_one.shared.crypto.signing import load_p256_public_key_pem

        load_p256_public_key_pem(v, label="federation published key")
        return v


def _validate_federation_issuer(issuer: str, *, serve_discovery: bool) -> str:
    """Check a federation issuer URL and return it unchanged.

    ``https://host[:port][/path]`` with no query, fragment, userinfo or trailing
    slash. When this process serves the documents the path must be
    ``/federation/<name>``.
    """
    parsed = urlparse(issuer)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("auth.federation.issuer must be an absolute https:// URL")
    if parsed.query or parsed.fragment or "?" in issuer or "#" in issuer:
        raise ValueError("auth.federation.issuer must not carry a query or a fragment")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("auth.federation.issuer must not carry userinfo")
    if issuer.endswith("/"):
        raise ValueError("auth.federation.issuer must not end with a slash")
    if serve_discovery and not FEDERATION_ISSUER_PATH_RE.match(parsed.path):
        raise ValueError(
            "auth.federation.serve_discovery requires the issuer path to be "
            "/federation/<name> (one segment of [a-z0-9-]); use static hosting "
            "for any other path"
        )
    return issuer


class FederationConfig(BaseModel):
    """Workload identity federation: a dedicated OIDC issuer for outbound federation tokens.

    Off by default. When on, an in-process extension can mint short-lived
    tokens (``jentic_one.shared.auth.federation.mint_federation_token``) that a
    relying party such as a cloud provider's STS trusts through this issuer's
    discovery document and JWKS. The issuer and its keys are separate from the
    login issuer and ``auth.id_signing``: a login ID token is never a
    federation token.
    """

    enabled: bool = Field(
        default=False,
        description=(
            "Enable federation token minting and, with "
            "``auth.federation.serve_discovery``, the issuer's discovery and JWKS "
            "routes (both answer a plain 404 when off)."
        ),
    )
    issuer: str = Field(
        default="",
        description=(
            "Federation issuer URL (``https://``, a path allowed, no query, "
            "fragment or trailing slash), stamped as ``iss``. Required when "
            "enabled. With ``serve_discovery`` its path must be "
            "``/federation/<name>``."
        ),
    )
    serve_discovery: bool = Field(
        default=False,
        description=(
            "Serve ``<issuer>/.well-known/openid-configuration`` and "
            "``<issuer>/jwks.json`` from this process (auth surface). Off: "
            "publish them as static files (``jentic-one federation-documents``)."
        ),
    )
    signer: str = Field(
        default=FEDERATION_PEM_SIGNER,
        description=(
            "Name of the registered federation signer "
            "(``register_federation_signer``). ``pem`` signs with "
            "``signing``. An unknown name fails at startup."
        ),
    )
    signing: list[FederationSigningKeyConfig] = Field(
        default_factory=list,
        description=(
            "EC P-256 private keys for the ``pem`` signer; the first entry signs. "
            "Set only on the process that mints tokens. Their public halves are "
            "published too."
        ),
    )
    published: list[FederationPublishedKeyConfig] = Field(
        default_factory=list,
        description=(
            "EC P-256 public keys published in the federation JWKS, so the "
            "serving process holds no private key. A ``kid`` also in "
            "``signing`` must carry the same key."
        ),
    )
    allowed_audiences: list[str] = Field(
        default_factory=lambda: [_FEDERATION_DEFAULT_AUDIENCE],
        description=(
            "The ``aud`` values a caller may request; any other is refused. "
            "Accepts a YAML list or a comma-separated string. Must not be empty "
            "when enabled."
        ),
    )
    max_ttl_seconds: int = Field(
        default=900,
        ge=60,
        le=3600,
        description="Longest lifetime (seconds) of a minted federation token (60 to 3600).",
    )

    @field_validator("allowed_audiences", mode="before")
    @classmethod
    def _split_audiences(cls, value: Any) -> Any:
        return _csv_to_list(value) if isinstance(value, str) else value

    @field_validator("allowed_audiences", mode="after")
    @classmethod
    def _validate_audiences(cls, value: list[str]) -> list[str]:
        audiences = [a.strip() for a in value]
        if any(not a for a in audiences):
            raise ValueError("auth.federation.allowed_audiences entries must not be empty")
        return audiences

    @model_validator(mode="after")
    def _validate_federation(self) -> FederationConfig:
        if self.issuer:
            _validate_federation_issuer(self.issuer, serve_discovery=self.serve_discovery)
        if self.enabled:
            if not self.issuer:
                raise ValueError("auth.federation.issuer is required when federation is enabled")
            if not self.allowed_audiences:
                raise ValueError("auth.federation.allowed_audiences must not be empty when enabled")
        self._check_key_ids()
        return self

    def _check_key_ids(self) -> None:
        signing = self._fingerprints(published=False)
        published = self._fingerprints(published=True)
        for kid, fingerprint in published.items():
            if kid in signing and signing[kid] != fingerprint:
                raise ValueError(
                    f"auth.federation: kid {kid!r} names different keys in signing and published"
                )

    def _fingerprints(self, *, published: bool) -> dict[str, str]:
        # Lazy: shared.crypto.signing imports this package.
        from jentic_one.shared.crypto.signing import (
            load_p256_private_key_pem,
            load_p256_public_key_pem,
            public_key_spki_fingerprint,
        )

        out: dict[str, str] = {}
        field = "published" if published else "signing"
        entries: list[FederationSigningKeyConfig] | list[FederationPublishedKeyConfig]
        entries = self.published if published else self.signing
        for key in entries:
            if key.kid in out:
                raise ValueError(f"auth.federation.{field}: duplicate kid {key.kid!r}")
            if isinstance(key, FederationPublishedKeyConfig):
                pub = load_p256_public_key_pem(key.public_pem, label=f"key {key.kid!r}")
            else:
                pub = load_p256_private_key_pem(
                    key.private_key_pem.get_secret_value(), label=f"key {key.kid!r}"
                ).public_key()
            out[key.kid] = public_key_spki_fingerprint(pub)
        return out

    def key_fingerprints(self) -> dict[str, str]:
        """SPKI fingerprint of every configured federation key, by ``kid``."""
        return {**self._fingerprints(published=True), **self._fingerprints(published=False)}


class AuthConfig(BaseModel):
    """Platform-actors OAuth surface configuration."""

    # Unvalidated: path-insertion metadata URLs derived from a path-bearing
    # issuer are not served (root and /mcp docs alike).
    canonical_base_url: str = Field(
        default="",
        description=(
            "Public origin of the auth surface (``scheme://host[:port]``, no path), "
            "used for the OIDC issuer, the JWT-Bearer assertion audience and the "
            "SPA login callback. Unset falls back to ``server.public_base_url``, "
            "then the request or bind origin. A value with a path breaks the "
            "OAuth well-known discovery routes."
        ),
    )
    access_ttl_seconds: int = Field(
        default=3600,
        description="Lifetime (seconds) of an OAuth access token issued by the auth surface.",
    )
    refresh_ttl_seconds: int = Field(
        default=604800,
        description=(
            "Lifetime (seconds, default 7 days) of an OAuth refresh token; each "
            "refresh rotates it and the new token gets a fresh lifetime."
        ),
    )
    refresh_family_max_age_seconds: int | None = Field(
        default=7776000,
        ge=60,
        description=(
            "Maximum absolute lifetime (seconds, default 90 days) of an OAuth "
            "refresh-token family from initial mint, across rotations. Set to "
            "null to disable the family cap."
        ),
    )
    rat_ttl_seconds: int = Field(
        default=900,
        description=(
            "Lifetime (seconds) of the registration access token returned when an "
            "agent registers, which the agent uses to check its registration status."
        ),
    )
    # See auth/core/claim.py.
    claim_ttl_seconds: int = Field(
        default=900,
        description=(
            "Lifetime (seconds) of the agent-ownership claim token minted at agent "
            "registration. Has no effect unless a claim-token minter is installed; "
            "the default build mints none."
        ),
    )
    assertion_max_ttl_seconds: int = Field(
        default=300,
        description=(
            "Furthest in the future (seconds) a JWT-Bearer client assertion's "
            "``exp`` may be; assertions expiring later are rejected."
        ),
    )
    auth_code_ttl_seconds: int = Field(
        default=300,
        description=(
            "Lifetime (seconds) of an OAuth authorization code before it must be exchanged."
        ),
    )
    id_signing: list[SigningKeyConfig] = Field(
        default_factory=list,
        description=(
            "ES256 keys for signing OIDC ID tokens. The first entry signs; every "
            "entry is published in the JWKS, so append the next key and later move "
            "it first to rotate. The local-dev key is rejected in production."
        ),
    )
    idp: IdpConfig = Field(default_factory=IdpConfig)
    local_login: LocalLoginConfig = Field(default_factory=LocalLoginConfig)
    platform_clients: list[PlatformClientConfig] = Field(
        default_factory=list,
        description=(
            "Static first-party OAuth clients that authenticate with PKCE only (no "
            "secret). When ``auth.canonical_base_url`` is set, the operator SPA "
            "(``jentic-one-spa``) is added automatically if not listed."
        ),
    )
    oauth_rate_limit: OAuthRateLimitConfig = Field(default_factory=OAuthRateLimitConfig)
    federation: FederationConfig = Field(default_factory=FederationConfig)

    @model_validator(mode="after")
    def _federation_keys_are_not_id_signing_keys(self) -> AuthConfig:
        """Refuse a federation key that is (or shares a ``kid`` with) an ``auth.id_signing`` key.

        A relying party trusting the federation issuer must never accept a
        login ID token, so the two key sets stay disjoint by id and by key.
        """
        federation = self.federation
        if not federation.signing and not federation.published:
            return self
        from jentic_one.shared.crypto.signing import signing_key_spki_fingerprint

        id_kids = {k.kid for k in self.id_signing}
        id_fingerprints = {
            signing_key_spki_fingerprint(k.private_key_pem.get_secret_value())
            for k in self.id_signing
        }
        for kid, fingerprint in federation.key_fingerprints().items():
            if kid in id_kids:
                raise ValueError(
                    f"auth.federation key {kid!r} reuses an auth.id_signing kid; "
                    "federation keys must be dedicated"
                )
            if fingerprint in id_fingerprints:
                raise ValueError(
                    f"auth.federation key {kid!r} is an auth.id_signing key; "
                    "federation keys must be dedicated"
                )
        return self

    def model_post_init(self, __context: object) -> None:
        """Ensure the SPA platform client is always registered.

        If no platform_clients entry exists for the operator SPA and a
        canonical_base_url is configured, synthesise one so existing
        deployments continue to work without a config change on upgrade.
        """
        if os.environ.get("JENTIC_ENV", "development") == "production":
            from jentic_one.shared.crypto.signing import signing_key_spki_fingerprint

            for sk in self.id_signing:
                if sk.kid == _LOCAL_DEV_KEY_KID:
                    raise ConfigError(
                        f"auth.id_signing[kid={sk.kid!r}] uses the local-dev key id "
                        "which must not be used in production"
                    )
                fp = signing_key_spki_fingerprint(sk.private_key_pem.get_secret_value())
                if fp == _LOCAL_DEV_KEY_FINGERPRINT:
                    raise ConfigError(
                        f"auth.id_signing[kid={sk.kid!r}] contains the local-dev "
                        "signing key material which must not be used in production"
                    )
        spa_present = any(pc.client_id == _SPA_CLIENT_ID for pc in self.platform_clients)
        if not spa_present and self.canonical_base_url:
            base = self.canonical_base_url.rstrip("/")
            self.platform_clients.append(
                PlatformClientConfig(
                    client_id=_SPA_CLIENT_ID,
                    redirect_uris=[f"{base}{_SPA_CALLBACK_PATH}"],
                )
            )

    _normalize_canonical_base_url = field_validator("canonical_base_url")(
        _normalize_optional_base_url
    )

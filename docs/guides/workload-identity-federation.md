# Workload identity federation

Jentic One can act as an **OIDC issuer for outbound federation**. An in-process
extension mints a short-lived token for a Jentic One user and presents it to a
relying party that trusts the issuer, typically a cloud provider's token
service. With AWS, the extension exchanges the token at STS
(`AssumeRoleWithWebIdentity`) for temporary credentials of an IAM role. No
static cloud credentials are stored anywhere, and each user gets their own
cloud session.

The feature is **off by default** and does nothing on its own. It provides the
issuer (its discovery document and JWKS) and the minting seam. An extension
decides when to mint and what to do with the token. The seam's Python contract
is in [Extending Jentic One → Workload identity federation](../development/extending-jentic-one.md#workload-identity-federation).

## How it fits together

```mermaid
sequenceDiagram
    participant E as Extension (minting process)
    participant S as Federation seam
    participant STS as Relying party (e.g. AWS STS)
    participant I as Issuer documents (auth surface or static hosting)
    E->>S: mint_federation_token(subject=usr_…, audience, ttl)
    S->>S: audience allow-list, TTL cap, subject is an active user, sign
    S-->>E: JWT (iss = federation issuer, kid)
    E->>STS: AssumeRoleWithWebIdentity(role, token)
    STS->>I: GET <issuer>/.well-known/openid-configuration, jwks_uri
    STS-->>E: temporary credentials
```

## A dedicated issuer and dedicated keys

The federation issuer is **not** the login issuer, and its keys are **not**
`auth.id_signing` keys. If a relying party trusted the login issuer, any login
ID token could be exchanged for cloud access, and a leaked login key would
become cloud access. Config load fails when a federation key reuses an
`auth.id_signing` key or `kid`.

The issuer URL may carry a path (`https://id.example.com/federation/aws`), so
one host can run several issuers. Keep it stable: the relying party pins it.

## Configuration

`auth.federation` (full reference: [config reference](../reference/config.md)):

| Key | Default | Meaning |
| --- | ------- | ------- |
| `enabled` | `false` | Minting and the routes. Off: every mint is refused and the routes answer a plain 404. |
| `issuer` | `""` | `https://` URL, path allowed, no query, fragment or trailing slash. Required when enabled. |
| `serve_discovery` | `false` | Serve the two documents from this process's auth surface. The issuer path must then be `/federation/<name>`. |
| `signer` | `pem` | The registered signer. `pem` signs with `signing`. |
| `signing` | `[]` | `{kid, private_key_pem}` EC P-256 keys. The first signs. **Only on the minting process.** |
| `published` | `[]` | `{kid, public_pem}` EC P-256 public keys published without their private halves. |
| `allowed_audiences` | `["sts.amazonaws.com"]` | The `aud` values a caller may request. |
| `max_ttl_seconds` | `900` | Longest token lifetime (60 to 3600). |

Generate a key with OpenSSL:

```bash
openssl ecparam -name prime256v1 -genkey -noout \
  | openssl pkcs8 -topk8 -nocrypt > federation-key.pem
openssl ec -in federation-key.pem -pubout > federation-key.pub.pem
```

Put the private key **only** in the secrets of the process that runs the
minting extension:

```yaml
# minting process
auth:
  federation:
    enabled: true
    issuer: https://id.example.com/federation/aws
    signing:
      - kid: fed-2026-01
        # Better from a secret store, as the env var
        # JENTIC__AUTH__FEDERATION__SIGNING__0__PRIVATE_KEY_PEM.
        private_key_pem: |
          -----BEGIN PRIVATE KEY-----
          ...
          -----END PRIVATE KEY-----
```

The process that serves the documents publishes only the public key:

```yaml
# auth surface that serves the documents
auth:
  federation:
    enabled: true
    issuer: https://id.example.com/federation/aws
    serve_discovery: true
    published:
      - kid: fed-2026-01
        public_pem: |
          -----BEGIN PUBLIC KEY-----
          ...
          -----END PUBLIC KEY-----
```

A `kid` listed in both `signing` and `published` must name the same key.

## Publishing the issuer documents

The relying party fetches `<issuer>/.well-known/openid-configuration` and the
`jwks_uri` it names (`<issuer>/jwks.json`) over **public HTTPS with a publicly
trusted certificate**. Choose one of:

1. **Served by Jentic One.** Set `serve_discovery: true` on the auth surface,
   with an issuer `https://<public host>/federation/<name>`. The routes are
   `GET /federation/<name>/.well-known/openid-configuration` and
   `GET /federation/<name>/jwks.json`, unauthenticated, with
   `Cache-Control: public, max-age=300`. Any other `<name>`, and every path
   while the feature or `serve_discovery` is off, answers the framework's plain
   404. In the split deployment the gateway routes `/federation/` to the auth
   surface.
2. **Static hosting.** Run
   `jentic-one federation-documents --out dist/` with the same config, and
   upload the two files under the issuer's path (for example to an object
   store behind a CDN at `https://id.example.com/federation/aws`), served as
   `application/json`. The command reads public material only and opens no
   database, so Jentic One itself can stay private. With static hosting the
   issuer path is free-form.

Both produce byte-identical documents.

## Trusting the issuer in AWS

Create an IAM OIDC identity provider for the issuer and a role that trusts it.
A generic Terraform example:

```hcl
resource "aws_iam_openid_connect_provider" "jentic" {
  url            = "https://id.example.com/federation/aws"
  client_id_list = ["sts.amazonaws.com"]
}

data "aws_iam_policy_document" "trust" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity", "sts:TagSession"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.jentic.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "id.example.com/federation/aws:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringLike"
      variable = "id.example.com/federation/aws:sub"
      values   = ["usr_*"]
    }
  }
}
```

Add `sts:SetSourceIdentity` to the actions when the extension sends a source
identity claim, and keep the role's permission policy as narrow as the
extension's use. The token's `sub` is always a Jentic One user id (`usr_…`).

The seam exports the claim names AWS reads: `AWS_TAGS_CLAIM`
(`https://aws.amazon.com/tags`, built with `aws_session_tags_claim`, which
checks AWS's tag limits) and `AWS_SOURCE_IDENTITY_CLAIM`
(`https://aws.amazon.com/source_identity`).

## Key rotation

1. Generate the new key. Add its public half to `published` (and to the static
   copy) **first**.
2. Wait for relying parties to refresh the JWKS. AWS caches it; allow at least
   an hour.
3. Put the new key **first** in the minting process's `signing`.
4. Keep the old `kid` published until every token it signed has expired
   (`max_ttl_seconds` at most) plus the cache margin, then remove it.

**If a key leaks:** remove its `kid` from the JWKS, rotate, and revoke the
active sessions of the roles that trust the issuer. Anyone holding the key can
mint tokens as any user for every role that trusts the issuer until then.

## Hardening

- A dedicated key, configured only on the minting process.
- `allowed_audiences` and `max_ttl_seconds` as narrow as the use allows.
- Narrow trust policies (`aud`, `sub` pattern) and permission policies.
- A custom signer backed by a key service (`register_federation_signer`), so
  the private key never enters process memory. Publish its public key in
  `published`: before every mint, the seam refuses a signer whose key is not
  published under its `kid`, or that uses an `auth.id_signing` key or kid.

## Observability

- Every mint is logged as `federation_token_minted` with `jti`, `sub`, `aud`,
  `kid`, `exp` and `act` (never the token), so it can be correlated with the
  relying party's audit log (for AWS, CloudTrail `AssumeRoleWithWebIdentity`).
  Refusals are logged as `federation_token_refused` with a `reason`.
- The counter `auth.federation.tokens_minted` carries `audience` (`other` for
  an audience outside the allow-list) and `outcome` (`minted`, `disabled`,
  `audience_refused`, `ttl_refused`, `claims_refused`, `subject_refused`,
  `config_error`, `signer_error`).

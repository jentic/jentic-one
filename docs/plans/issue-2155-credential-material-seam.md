# Plan: credential material seam hardening

Tracking issue: [#2155](https://github.com/jentic/jentic-one/issues/2155) (work lands on
[PR #2156](https://github.com/jentic/jentic-one/pull/2156), which carries the
managed-credentials work of [#2175](https://github.com/jentic/jentic-one/pull/2175))

This plan answers suggested changes 1 and 2 of ren-jentic's review comment on PR #2156
("`resolve_credential_material` exports plaintext secrets more widely than it needs to"). The
reviewer asked for at least (1) before merge. Changes 3 (audit reads) and 4 (defer) are covered
only in section 7.

Line references are to the PR head `5659fb78`.

## 1. Approach and trade-offs

### The problem

`resolve_credential_material(ctx, credential_id, *, expected_type)`
(`src/jentic_one/control/credentials_seam.py:166`) decrypts the secret of **any** active,
connected API-key or SigV4 credential. It loads the row with
`CredentialRepository.get_header` (no scoping, `control/repos/credential_repo.py:147`), then
checks only `active`, `state` and type (`credentials_seam.py:183-198`). It never looks at
`managed_by_kind`/`managed_by_ref`. So this seam, whose whole purpose is "keep credentials of
your own", also hands out every user's ordinary agent-bound credential. An extension route that
forwards a caller-supplied id here would leak any stored secret, and the only guard is the
docstring (`credentials_seam.py:9-12`). The function returns the plaintext
(`ApiKeyMaterial.key`, `SigV4Material.secret_access_key`), and `sign_request`/`SigV4Material`
are re-exported (`credentials_seam.py:60`, `__all__` at `:65`) so the caller can sign by hand.
Its signature is pinned as public API by `tests/arch/test_credentials_seam_public_api.py:65-69`.

### Chosen approach

**(1) Require the marker.** Every material read takes a required `managed_by: ManagedBy`. The
seam refuses unless the stored marker equals it exactly (`kind` and `ref`). That marker check
runs **before** any other check, and any mismatch reads as "not found". An extension can then
only use the credentials it created, which closes the forwarded-id hole.

**(2) Use the credential instead of returning it.** A new seam function applies the credential
to an outgoing request inside the seam:

```python
async def apply_credential(
    ctx: Context,
    credential_id: str,
    request: httpx.Request,
    *,
    managed_by: ManagedBy,
    expected_type: CredentialType,
) -> httpx.Request
```

It returns a **new** `httpx.Request`:
- An API key is placed in the header, query parameter or cookie that was stored with it.
- A SigV4 credential signs the final method, URL and body.

The decrypted secret exists only inside the call. The SigV4 secret access key never leaves the
seam, and nothing reusable is returned.

To be precise about what (2) buys: an API key is sent verbatim, so it is readable in the
returned request's header or query, as it is in any request that carries it. The gain is that
the secret only travels inside a request bound for one URL. The caller gets no material object
to cache, log, forward or reuse elsewhere, and the seam owns placement and signing, so an
extension cannot get them subtly wrong.

**Raw export (recommended; decision D1 in section 7).** Remove `resolve_credential_material`
from the public API. It becomes the private `_resolve_material`, marker-scoped as in (1), and
used only by `apply_credential`. `ApiKeyMaterial`, `SigV4Material` and `sign_request` leave
`__all__` too, since no remaining public function returns or takes them. Nobody has named a
consumer that needs raw material. Adding a marker-scoped `resolve_credential_material` back
later is an additive, non-breaking change. Removing it after release would be a breaking
change to a pinned contract. Requirement (1) holds either way, because the only path to
material is marker-scoped.

### Shape choices

- **Request type: `httpx.Request`** (decision D3). httpx is already a runtime dependency
  (`pyproject.toml:15`) and the broker's transport. The SigV4 signer already canonicalises from
  httpx's wire form (`shared/aws/sigv4.py:85-98`, `_wire_target`). An extension builds the
  request with `client.build_request(...)`, passes it through the seam and sends it with
  `client.send(...)`. Rejected: a neutral `OutboundRequest` dataclass. It is one more public
  type to pin, every caller would have to convert to and from it, and the wire-form URL
  semantics SigV4 depends on would have to be restated. `RunnerRequest`
  (`shared/broker/execution.py:40`) is also rejected: it is broker plumbing with a `signing`
  slot that carries plaintext, which is the very thing this change removes.
- **Return a new request; never mutate the input.** The caller's unsigned request object stays
  clean, so retrying means calling `apply_credential` again on the original, which re-signs
  with a fresh `x-amz-date`. The broker does the same for each retry
  (`broker/adapters/runners/sigv4.py:1-14`).
- **`expected_type` stays required.** The caller says what it expects to apply, and the seam
  fails closed when the stored type differs, instead of placing a key the caller did not
  expect.
- **Types supported: API key and SigV4**, the same set as today (`_MATERIAL_TYPES`,
  `credentials_seam.py:88`). Bearer and basic would be easy to add (see Out of scope). Any
  other `expected_type` raises `ValueError`, as now (`:183-184`).

### Reuse of the broker's injection and signing code

`control` may not import `broker` (`tests/arch/test_module_boundaries.py:57-59`), so the seam
cannot call `broker/core/injection.py` or `SigV4SigningRunner` directly. The pure pieces move to
`shared`, and both the broker and the seam call them. That keeps one implementation of where a
key goes and how signed headers merge:

| Logic | Today | Moves to | Used by |
| --- | --- | --- | --- |
| API-key placement (default location `header`, default field `Authorization`, `query`/`cookie`) | `broker/core/injection.py:65-76` (`_inject_api_key`, the part after decrypt) | `shared/credentials/placement.py`: `api_key_placement(key, field_name, location) -> (headers, query_params, cookies)` | `_inject_api_key`, `apply_credential` |
| Case-insensitive merge of SigV4 headers over the outbound headers | `broker/adapters/runners/sigv4.py:61-78` (inside `_signed`) | `shared/aws/sigv4.py`: `merge_signed_headers(headers, sig_headers) -> dict[str, str]` | `SigV4SigningRunner._signed`, `apply_credential` |
| Replace caller query params that collide with an injected name, keeping the other raw segments byte-exact | `shared/http/injection.py:601` (`_strip_colliding_query_params`, private) | same module, made public as `strip_colliding_query_params` (the private name kept as an alias, or every caller updated) | `apply_injection`, `apply_credential` |
| URL userinfo rejection before signing | `shared/url_validation.py:59` (`reject_url_userinfo`) | unchanged | `SigV4SigningRunner`, `apply_credential` |
| SigV4 signer | `shared/aws/sigv4.py:146` (`sign_request`) | unchanged | both |

Not reused: `shared/http/injection.apply_injection` (`shared/http/injection.py:652`). It sets
broker contextvars (the reflection guard and the current upstream URL, `:686-704`) and filters
the caller's `Cookie` through the broker's process-wide per-actor cookie scopes (`_merge_cookie`
-> `filter_inbound_cookie`, `:724-745`). Called from an extension, it would drop the
extension's own cookies and could leak state into a broker request running on the same task.
The seam merges a cookie credential itself: it drops any caller cookie with the same name and
appends `name=value`.

```mermaid
sequenceDiagram
    participant Ext as Extension code
    participant Seam as credentials_seam.apply_credential
    participant DB as control DB
    participant Shared as shared helpers
    participant Up as Upstream
    Ext->>Ext: req = client.build_request(...)
    Ext->>Seam: apply_credential(ctx, id, req, managed_by=m, expected_type=t)
    Seam->>DB: get_header(id)
    alt missing, or marker != m
        Seam-->>Ext: CredentialUnavailableError("not found")
    else marker matches
        Seam->>Seam: active / connected / type checks, load_material, decrypt
        Seam->>Shared: api_key_placement / strip_colliding_query_params<br/>or sign_request + merge_signed_headers
        Seam-->>Ext: new httpx.Request (credential applied)
    end
    Ext->>Up: client.send(new_req, follow_redirects=False)
```

### Options rejected

- **(1) alone, keeping raw export public.** It closes the scope hole, which was the reviewer's
  minimum, but keeps plaintext as a stable public contract with no named consumer. This is the
  fallback if D1 goes the other way.
- **Defer: drop the function from this PR (suggestion 4).** Then an extension has no supported
  way to use the credentials it manages, which is the feature #2175 adds. The broker walls them
  off on purpose (`docs/development/extending-jentic-one.md:470-472`). `apply_credential` gives
  extensions that path without exporting plaintext.
- **Return the headers to add, or a signed-headers dict.** For an API key, that returns the
  plaintext under another name. For SigV4 it splits signing from sending, so query placement
  and URL changes would invalidate the signature.

## 2. Affected components, data, and interfaces

| File | Change |
| --- | --- |
| `src/jentic_one/control/credentials_seam.py` | Add `apply_credential`. Rename `resolve_credential_material` to the private `_resolve_material(ctx, credential_id, *, managed_by, expected_type)` with the marker check first. Change `__all__` (`:65-86`): add `apply_credential`; remove `resolve_credential_material`, `ApiKeyMaterial`, `SigV4Material`, `sign_request` (if D1 = remove). `ApiKeyMaterial` stays as a private value type (its masked `__repr__` kept). Rewrite the module docstring (`:9-12`) and add a "Using a managed credential" paragraph. Import `httpx`. |
| `src/jentic_one/shared/credentials/placement.py` (new), `shared/credentials/__init__.py` | `api_key_placement` (pure, no I/O, no decrypt). |
| `src/jentic_one/broker/core/injection.py:65-76` | `_inject_api_key` calls `api_key_placement` after decrypting. Behaviour unchanged. |
| `src/jentic_one/shared/aws/sigv4.py` | Add `merge_signed_headers`. |
| `src/jentic_one/broker/adapters/runners/sigv4.py:51-79` | `_signed` calls `merge_signed_headers`. Behaviour unchanged. |
| `src/jentic_one/shared/http/injection.py:601` | Make `strip_colliding_query_params` public. |
| `tests/arch/test_credentials_seam_public_api.py` | New `EXPECTED_ALL`, `EXPECTED_PARAMETERS` and `EXPECTED_FIELDS`, and fewer re-export identities (section 5). |
| `tests/unit/control/test_credentials_seam.py` | Update `ApiKeyMaterial` repr test to the private type, or move it. Add unit tests for request rebuilding that need no DB (section 5). |
| `tests/unit/shared/` (new `test_credential_placement.py`), `tests/unit/shared/test_sigv4.py`, `tests/unit/broker/test_injection.py` | Tests for the extracted helpers. The existing broker injection and signing tests must pass unchanged. |
| `tests/integration/control/test_credential_managed_by.py:301-306, 371-424` | Replace the `resolve_credential_material` tests with `apply_credential` positive and negative tests (section 5). |
| `docs/development/extending-jentic-one.md:32` (seams table row), `:415-453` (example), `:488-495` (no-authorization paragraph) | Document `apply_credential`, the marker scope, retries and redirects. Drop the `SigV4Material`/`sign_request` re-export mention. |
| `docs/operations/upgrade-notes.md:18-31` (Unreleased) | One clause: an extension applies a credential it manages through the seam, scoped to its own marker. The seam itself is unreleased, so there is no upgrade step. |

No schema, migration, HTTP route, OpenAPI, UI or config change. No new dependency.

## 3. Codebase invariants to introduce or preserve

- **Marker scope (new).** Material is decrypted only for a credential whose stored
  `managed_by_of(kind, ref)` equals the caller's `managed_by`, compared as the frozen dataclass
  `ManagedBy` (`control/services/credentials/schemas/credentials.py:19-40`). Both `kind` and
  `ref` must match. This is the same equality that `_check_managed_by` uses
  (`control/services/credentials/service.py:1654-1661`).
- **`None` never matches (new; guards against a subtle bypass).** `managed_by_of(None, None)`
  is `None` for an unmanaged row. A caller that passes `managed_by=None` at runtime (mypy-strict
  forbids it, extension code may not be type-checked) would compare `None == None` and match
  every unmanaged credential. The seam checks `isinstance(managed_by, ManagedBy)` first and
  raises `TypeError` otherwise. A test pins this.
- **No existence oracle (new).** If the credential is missing, unmanaged, or carries another
  marker, the seam raises one indistinguishable error, `CredentialUnavailableError(id, "not
  found")`, before it checks `active`, `state` or type, and before it loads material. A
  forwarded id then reveals nothing about other credentials. The reasons `inactive`, `not
  connected`, `not a … credential`, `no stored key(s)` and `decryption failed` are reported only
  for the caller's own credentials. Decision D2 covers why this is not `CredentialManagedError`.
- **Plaintext stays in the seam (new).** No public seam function returns decrypted material.
  The seam never caches or logs material (preserved from `credentials_seam.py:33-34`).
  `DecryptionError` is re-raised `from None` (preserved, `:220-223`). Error messages name the
  id and reason only.
- **The input request is not mutated.** `apply_credential` builds a new `httpx.Request`. The
  input request's `extensions` are carried over, and its body is reused: the stream object for
  API keys; for SigV4, the bytes read with `await request.aread()` once, since signing needs
  the payload hash.
- **SigV4 signs the final request.** Query-param placement happens before signing, and nothing
  in the seam changes the URL after it. The userinfo check (`reject_url_userinfo`) runs before
  signing, as in the broker. Docs: build the request completely first, call `apply_credential`
  last, and call it again on every retry (fresh `x-amz-date`).
- **Broker behaviour unchanged.** Injection and signing produce byte-identical output after the
  extraction. The existing `tests/unit/broker/test_injection.py`, `tests/unit/shared/test_sigv4.py`
  (including the AWS test-suite vectors) and broker integration tests must pass without edits.
- **Module boundaries.** `control` imports `shared` only, never `broker`
  (`tests/arch/test_module_boundaries.py`). Extensions import only
  `jentic_one.control.credentials_seam` (`docs/development/extending-jentic-one.md:411-413`).
- **Managed credentials stay walled off from the broker.** Nothing here changes the resolver
  exclusion or the 409s from #2175.
- **Redirects (documented, not enforced).** An API key in a custom header is not stripped by
  httpx on a cross-origin redirect. Docs tell extensions to send with `follow_redirects=False`
  or to re-apply the credential per hop, as the broker's own outbound policy does
  (`tests/arch/test_outbound_redirect_policy.py`).
- **Security exposure.** After the change, in-process code that holds a `ManagedBy` can attach
  that one credential to a request it sends anywhere. It can still send the key to a URL of
  its choosing (decision D4). Trusted in-process code could already read the DB and
  `ctx.encryption` (the reviewer's "to be fair" point). What narrows is the supported, pinned
  API, from "read every secret in the org" to "use your own credential on a request".
- Repo conventions: mypy strict, ruff, 100-column lines, pytest functions, no DB mocking
  (`tests/arch/test_no_db_mocking.py`). Commit subjects in `type(scope): subject` form. This is
  unshipped branch code, so use `refactor`/`feat`, not `fix` (`CLAUDE.md`, Workflow).

## 4. Implementation steps and PR boundaries

**One PR: these commits land on PR #2156's existing branch, `feat/broker-extension-seams`, as a
review-fix round.** No boundary needs a split: the change touches one repository, has no
migration, Terraform apply or deploy step, and the seam is unmerged, so it has no external
callers to keep compatible. The reviewer's fix belongs in the PR under review.

Suggested commits, in order. Each one leaves `make check` and the tests green.

1. `refactor(shared): move api-key placement and sigv4 header merge into shared`. Add
   `shared/credentials/placement.py` (`api_key_placement`) and `merge_signed_headers` in
   `shared/aws/sigv4.py`, and make `strip_colliding_query_params` public. Switch
   `broker/core/injection.py:_inject_api_key` and `SigV4SigningRunner._signed` to them. Add unit
   tests for the helpers. Broker tests unchanged.
2. `feat(control): scope credential material reads to the managed-by marker`. Make
   `resolve_credential_material` take `managed_by`:
   - marker check first, with the `isinstance` guard;
   - one "not found" error for any mismatch;
   - integration negative tests.

   If D1 = keep raw export, this commit also updates the arch test and docs, and step 3 adds
   `apply_credential` alongside.
3. `feat(control): apply managed credentials to outgoing requests in the seam`. Add
   `apply_credential`. Make the resolver private (`_resolve_material`) and remove
   `resolve_credential_material`, `ApiKeyMaterial`, `SigV4Material` and `sign_request` from
   `__all__`. Update `tests/arch/test_credentials_seam_public_api.py`, the unit and integration
   tests, and the module docstring.
4. `docs(extensions): document apply_credential and the marker scope`. Update
   `extending-jentic-one.md` (table row, example, the paragraph that replaces "performs no
   authorization", retries and redirects) and the Unreleased upgrade note.

After pushing, Factory updates the PR description (the "`resolve_credential_material` does no
authorization" bullet and the test plan) and replies to the review.

```mermaid
graph LR
    pr2156["PR #2156: marker-scoped, apply-only credential seam (fix round)"]
```

## 5. Validation and approval gates

### Tests

**Arch: `tests/arch/test_credentials_seam_public_api.py`** (with D1 = remove)
- `EXPECTED_ALL`: drop `ApiKeyMaterial`, `SigV4Material`, `resolve_credential_material` and
  `sign_request`; add `apply_credential`. Keep it sorted.
- `EXPECTED_PARAMETERS["apply_credential"]`:
  - `ctx`, `credential_id` and `request`: `POSITIONAL_OR_KEYWORD`;
  - `managed_by` and `expected_type`: `KEYWORD_ONLY`.
- `EXPECTED_FIELDS`: drop `ApiKeyMaterial`.
- Re-export identities: drop the `SigV4Material` and `sign_request` asserts.
- Add `test_no_public_seam_function_returns_material`: for every public function, the return
  annotation names neither `ApiKeyMaterial` nor `SigV4Material`. This keeps a later raw export
  from slipping back in unreviewed.

With D1 = keep: `resolve_credential_material` gets `managed_by` (`KEYWORD_ONLY`) before
`expected_type`, and the rest stays.

**Unit tests (no DB)**
- `api_key_placement` gives the same results as the broker did before: the default header
  `Authorization`, the `query` and `cookie` locations, and an explicit header name.
- `merge_signed_headers` replaces an existing `Authorization` regardless of case and keeps the
  other headers.
- The `apply_credential` request rebuild, through a small pure helper the seam uses:
  - a query param replaces a colliding caller param, and the other raw segments stay
    byte-exact;
  - a cookie is merged with the caller's `Cookie`, and a same-name caller cookie is dropped;
  - the input request is not mutated;
  - `extensions` are carried over;
  - a URL with userinfo is rejected before signing (`ValueError`, or the shared
    `UpstreamUrlInvalidError`, to be fixed in the implementation and pinned by a test).

**Integration tests: `tests/integration/control/test_credential_managed_by.py`** (real DBs)

Positive:
- A managed API-key credential is applied in each of `header`, `query` and `cookie` (create it
  through `create_managed_credential` with `_MARKER`).
- A managed SigV4 credential is signed. Check the signature by parsing `x-amz-date` from the
  result, recomputing `jentic_one.shared.aws.sigv4.sign_request(..., now=<that>)` with the
  test's known material, and comparing `authorization`. Also check `x-amz-security-token` when
  the credential has a session token.
- A body sent as a stream is read once, and the payload hash matches.
- After `update_managed_credential` rotates the secret, `apply_credential` signs with the new
  one. This replaces the `resolve_credential_material` check at `:301-306`.

Negative, all `CredentialUnavailableError` with reason `"not found"`:
- an **unmanaged** credential (also when it is inactive, which proves no state leaks);
- a credential managed by **another ref** (`_OTHER_MARKER`, `:58`);
- one managed by **another kind** with the same ref;
- a missing id.

Other negatives:
- `managed_by=None` raises `TypeError` and decrypts nothing.
- A managed credential that is **inactive**, **pending** or of the **wrong type** gives the
  existing reasons (`inactive`, `not connected`, `not a api_key credential`): the reasons from
  `:390-424`, moved under the marker.
- `expected_type=BASIC` raises `ValueError`.

**Commands**
- `make check` (lint, mypy, secrets audit, arch tests).
- `make test-fast`.
- `make test-integration` for `tests/integration/control/test_credential_managed_by.py` and
  the broker integration tests (after `sf-repo-setup` loads the fixtures).
- The full `tests/unit/broker` and `tests/unit/shared` directories, to confirm the extraction
  changed nothing.

### Acceptance criteria

1. No public seam function decrypts a credential unless the stored marker equals the caller's
   `ManagedBy` in both `kind` and `ref`. An unmanaged, foreign or missing credential gives the
   same error and reason, and `None` is refused with `TypeError`.
2. With D1 = remove, no name in `credentials_seam.__all__` returns or takes decrypted material.
   `apply_credential` is the only way to use a managed credential, and it never mutates its
   input.
3. A request from `apply_credential` reaches the upstream with the same placement the broker
   would use (same field, location and collision handling), and a SigV4 request verifies
   against the AWS signer.
4. Broker injection and signing output is unchanged (existing tests untouched and green).
5. The docs and the arch test describe the new contract; nothing says "performs no
   authorization" any more.

### Gate

ren-jentic re-reviews PR #2156 and confirms (1) and (2) are addressed; human approval of the PR
is as usual. There is only one PR, so no combined check is needed.

## 6. Rollout, monitoring, and recovery

- **Rollout:** ships with PR #2156 (squash merge). The seam is new in this unmerged PR, so it
  has no external callers, no deprecation window and no flag. Nothing needs to be turned on.
- **What shows it works:** the integration tests. Operators see no runtime behaviour change:
  no in-tree code calls the seam's material path, and the broker's output is byte-identical.
- **What shows it fails:** an extension gets `CredentialUnavailableError("not found")` for a
  credential it believes it owns (a wrong marker), or an upstream 403 on SigV4 (a request
  changed after signing). The docs cover both.
- **Recovery:** revert the fix-round commits on the branch before merge, or the squash commit
  after it. There is no data to restore.

## 7. Risks and open decisions

### Risks

- **The broker refactor changes injection output.** Mitigated: only pure code moves, the
  existing broker unit tests (including the AWS SigV4 vectors) and the integration tests run
  unchanged, and commit 1 is reviewable on its own.
- **SigV4 over a streamed body.** `aread()` buffers the body in memory. That is acceptable for
  the API calls an extension makes. The docs say so, and very large uploads are out of scope
  (see below).
- **An extension changes the request after `apply_credential`.** The SigV4 signature breaks
  (fails closed with an upstream 403). Documented.
- **API-key leakage through a redirect or the extension's own logging of the request.** It is
  inherent in sending a key. It is documented (send with `follow_redirects=False`), and httpx
  does not log headers by default.
- **The need for raw export comes back later** (for example, an AWS SDK client or a websocket
  handshake that cannot take an `httpx.Request`). A marker-scoped `resolve_credential_material`
  can be added then, additively, with the arch test pinning it.

### Open decisions for a human

- **D1: raw export.** Option A, **recommended**: remove `resolve_credential_material` (and
  `ApiKeyMaterial`, `SigV4Material`, `sign_request`) from the public API, keeping only the
  marker-scoped `apply_credential`. Option B: keep it public, marker-scoped. Trade-off:
  - B serves a consumer that cannot hand over an `httpx.Request` (an AWS SDK client, gRPC, a
    websocket), but nobody has named one.
  - A keeps plaintext out of a pinned public contract, and B can still be added later without
    breaking anyone.
- **D2: refusal error for a marker mismatch.** **Recommended:** `CredentialUnavailableError(id,
  "not found")`, the same as a missing id, so a forwarded id does not reveal that a user's
  credential exists. The alternative is `CredentialManagedError`, which `update_`/
  `delete_managed_credential` raise (`credentials_seam.py:246-281`). It is clearer to debug,
  but it confirms existence. The read path takes no identity to scope that disclosure; the
  write paths do. If the reviewer prefers `CredentialManagedError`, raise it for every
  mismatch, unmanaged credentials included, never only for managed ones.
- **D3: request type.** **Recommended:** `httpx.Request` (section 1). The alternative is a
  neutral frozen dataclass `(method, url, headers, body)`, if the maintainers do not want httpx
  in a pinned contract.
- **D4: bind the credential to a destination?** `apply_credential` places the key on any URL
  the extension gives it. Checking the URL host against the credential's API (its vendor or
  servers) would also stop a buggy extension from sending its own key to a user-supplied URL.
  But the vendor is not always the host, and doing it properly needs the registry.
  **Recommended:** leave it out of this round and track it as a follow-up if the reviewer
  wants it.

### Out of scope

- **Suggested change 3: audit reads** (`credential_material_read`). With (2), `apply_credential`
  is the single choke point, so the code is easy to place: one `record_audit_best_effort` call
  (`shared/audit/__init__.py:83`). It is not free, though:
  - the seam takes no caller identity (an actor would have to be added to the signature, or
    the entry recorded as the extension kind);
  - it needs a new `AuditAction` value (`shared/models/audit.py:6`), and the audit views and
    filters checked for it;
  - it writes one admin-DB row per upstream call, which the broker does not do for its own
    injections (it records executions instead).

  It does not come cheaply with (2). It is a small follow-up once the actor and volume are
  decided.
- **Suggested change 4: defer.** Not taken: (1) and (2) make the function safe enough to keep
  the managed-credential feature usable.
- Bearer and basic credentials in `apply_credential` (a few lines with `api_key_placement`-style
  helpers; add them when an extension needs them).
- Destination binding (D4) and per-request audit.
- SigV4 streaming/chunked payload signing (`STREAMING-AWS4-HMAC-SHA256-PAYLOAD`).

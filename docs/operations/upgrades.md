# Upgrades

The contract is the same on every install shape; only the commands differ.
What changes in each release — breaking changes, required steps, rollback
notes — is in the [upgrade notes](upgrade-notes.md); read every section
between your version and the target before you start.

## The contract

1. **Snapshot first — the [backup](backup-restore.md) *is* the rollback.**
   Migrations are forward-only; nothing below is safe to attempt without a
   pre-upgrade snapshot.
2. **Pin the new version** wherever your install pins it (image tag, env
   file, Helm values) — don't run `latest` in anything you care about.
3. **Run migrations before the new code serves traffic.**
   `python -m jentic_one.migrations.run` applies them — run it inside the
   image, not on the host (the host needs no Python): e.g.
   `docker run --rm --env-file … <image> python -m jentic_one.migrations.run`,
   or the compose file's `migrate` service. Appending `--check` inspects
   without modifying: it prints an
   `OVERALL current|uninitialized|pending|unknown` verdict and exits `0` for
   `current`, `3` for `uninitialized` or `pending`, and `5` for `unknown`
   (the step ledger could not be read), so scripts can branch on it. A full run (all
   databases, no `--target`) also performs the release's **upgrade steps** —
   data changes that span databases — and prints an
   `==> upgrade step <name>: <action>` line for each. Most steps run once per
   install (`already_done` afterwards); a repeatable step runs on every full
   upgrade. `rule_sets_mark_curated` is repeatable: it marks the shared
   permission rule sets an `org:admin` or a system job created as curated
   (so they stay attachable by every credential writer), including sets an
   older release created after the step last ran (for example while that
   release was redeployed on the newer schema).
   A step that leaves blocking work undone exits `4`: fix the logged cause
   and re-run before starting the new version (`--skip-upgrade-step <name>`
   defers one step deliberately; on Helm, via `migrate.extraArgs`).
   Non-blocking follow-ups print as `==> WARNING` lines — read them (see
   [Cross-owner rule set attachments](#cross-owner-rule-set-attachments)).
   A step that has never run — after `--skip-upgrade-steps`, or a partial
   run such as `--db control` — is reported by a `--check` that covers the
   control, admin, and registry databases (the default) as a
   `STATUS upgrade-step:<name> pending` line and `OVERALL pending` (exit
   `3`), once every database is at head; a full run clears it. If the
   schemas are at head but the step ledger cannot be read, `--check` prints
   `OVERALL unknown` and exits `5`. `jenticctl start` refuses to start
   while a step is pending, naming `jenticctl update --stack-only`, and
   carries on when the verdict is `unknown`. The run
   lock these steps take is a Postgres session-level advisory lock, so point
   the migration at the database directly, not through a transaction-mode
   pooler (pgbouncer `pool_mode=transaction`).
4. **Restart both roles** (app and broker) on the new version — don't run
   them split across releases.
5. **Keep the CLIs on the same release** as the server:
   `jenticctl update` updates the binaries and checks the stack.
6. **Review what the upgrade carried over.** The upgrade steps keep
   existing access intact and report, rather than remove, admin-level grants
   copied onto successor agents and cross-owner credential bindings — see
   [Reviewing grants and bindings carried over by the upgrade](upgrade-notes.md#reviewing-grants-and-bindings-carried-over-by-the-upgrade)
   for the read-only audit queries.

Rolling *back* the app version is supported only together with restoring the
matching pre-upgrade snapshot — old code on a newer schema is not a supported
state. A schema downgrade path exists
(`python -m jentic_one.migrations.run --db <name> --direction down --target <revision>`),
but it is a break-glass tool, not a supported rollback path — know its sharp
edges before touching it: `--target` is required and revision/relative targets
apply to a single `--db` (so you must pass the exact target revision for every
database a release touched; mid-run failures exit `6` with `DOWNGRADE_STATUS`
lines naming any partial rollback), and several `down` bodies are deliberate
no-ops or irreversible guards that do not restore dropped data. Restore the
snapshot instead, or roll forward to a fixed release. The version
number's exact promises while in beta: [VERSIONING.md](../../VERSIONING.md).

## If a migration run fails mid-flight

The run is **not atomic**. It walks the three databases sequentially (a
failure on one leaves the earlier ones already at head) and applies each
revision in its own transaction (a failure at revision N leaves 1…N−1
committed). Two revisions additionally commit mid-revision to build indexes
`CONCURRENTLY` — a run killed during one of those can leave an `INVALID`
index and an unstamped revision. This is also why the run's *time budget*
matters: Helm's default `--timeout` (5 m) `SIGTERM`s an overrunning hook,
so the Helm guides set an explicit `--timeout 30m` — keep it. The systemd
migrate unit is `Type=oneshot`, which has no start timeout by default; the
unit pins `TimeoutStartSec=infinity` so nothing reintroduces one.

Diagnose before touching anything:
`python -m jentic_one.migrations.run --check` prints one
`STATUS <db> <state> current=<rev> head=<rev>` line **per database** ahead
of the `OVERALL` verdict — that per-database line is the post-failure entry
point, telling you which database stopped where. Recovery is the
[snapshot restore](backup-restore.md#postgresql-installs) into
emptied schemas, then re-run the migration with the cause fixed. Do not
re-run blind: a run that died inside a `CONCURRENTLY` revision can fail its
retry with `column already exists`, which is the signature of exactly this
state — restore, don't patch.

## Cross-owner rule set attachments

Only a shared permission rule set's creator or an `org:admin` may attach a
set that is not curated, because the creator can edit its rules — and so the
policy of every binding attached to it. An attachment made before that rule
existed, or one an `org:admin` made, is left in place. Every full upgrade
lists each binding on a non-curated set created by someone other than the
agent or its owner as `==> WARNING (rule_sets_mark_curated)` lines on
stderr: a summary with the remediation, then one line per binding (the
first 50, then `...and N more`) naming the binding, agent (id and name), the
agent's owner, the credential, the rule set (id and name) and the set's
creator. The full count is `cross_owner_bindings` in the step's JSON
summary. Nothing is detached automatically; resolve each binding with one of:

- the agent's owner attaches a set they created or a curated set, or
  detaches the set so the binding's inline rules apply;
- an `org:admin` attaches a curated set (one an `org:admin` created);
- an `org:admin` marks the set curated, after which only an `org:admin` can
  edit it. There is no API for this; in the control database (`control` is
  your control `schema_name`; drop the prefix on SQLite):
  `UPDATE control.permission_rule_sets SET curated = true WHERE id = '<rule set id>';`
  A raw-SQL change leaves no audit record — note it in your change log.

For an agent with no owner only the `org:admin` options apply. The warning
repeats on each full upgrade until no such binding remains. If the listing
itself fails (for example a query error on the admin database), the step
still marks the sets, prints one `could not list cross-owner bindings`
warning, and reports `cross_owner_bindings: null`; the upgrade does not
fail on it.

## Broker JWTs must name an active, registered agent

A signed JWT presented to the broker (`broker.jwt_secret` or
`broker.jwt_verification.trusted_issuers`) is accepted only when its `sub`
is the id of an agent registered on the platform, that agent is `active`,
and, for an owned agent, its owner is active. Check before upgrading:

- **`sub` must be an existing agent id.** An issuer that signs `sub` values
  which are not platform agent ids gets a `401` on every call. Register the
  agents and sign their ids as `sub`.
- **Inactive agents and owners are refused.** Suspending or archiving an
  agent, or disabling or deleting its owner, refuses that agent's JWTs
  within `broker.resolve_cache_ttl_seconds`, the same bound the opaque
  token path has.
- **The admin database must be reachable.** The broker reads the agent's
  status from it on a cache miss; if it cannot, the JWT call fails rather
  than being let through.

A refused token logs a `jwt_refused` WARNING with
`reason: jwt_actor_inactive`; look for it after upgrading.

## Binding rules written against the full upstream path

The broker evaluates binding permission rules on the request path relative
to the API's server URL — the spec's path, which the rule editor, its
preview and `permissions:test` all show. A `prefix`/`exact` rule written with
the server's base path included (`/api/v3/pet` for a server
`https://host/api/v3`, `/eu/widgets` for a server `http://host/{region}`)
matches nothing on that basis. That cuts both ways:

- an **`allow`** rule stops allowing — those calls fail with `403
  action_denied`;
- a **`deny`** rule stops denying — a later, broader `allow` (for example
  `allow /`) now **lets those calls through**.

**Run the rewrite job before (or immediately after) upgrading** any
deployment whose rules include a server base path. Preview first:

```sh
jentic_one rewrite-rule-base-paths --diff-only --report rewrite-preview.jsonl
jentic_one rewrite-rule-base-paths --report rewrite.jsonl
```

The broker also flags affected rules as calls hit them: a
`rule_written_with_server_base_path` warning (at most once per rule per five
minutes) names the binding (`agent_id`, `credential_id`, `rule_set_id`), the
rule's position and pattern, and a `kind` — `legacy_allow_no_longer_matches`
(now denied) or `legacy_deny_no_longer_matches` (now **allowed**). The
`broker.authorization.base_path_divergence` counter counts every occurrence.

The job rewrites a rule only when stripping one of the bound API's **static**
server base paths gives a path that applies to a real operation and the
rule's current path applies to none. Each rewrite is audited against the
binding (or rule set) — if the audit write fails the rule is left unchanged —
and a re-run changes nothing. The command exits `1` while any rule still
needs manual review. Report lines with `"category": "skipped"` need a manual
fix in the rule editor; their `reason` says why:

| `reason` | Meaning |
| -------- | ------- |
| `server_variable_base` | The base path has a server variable (`/{region}`). `/eu/widgets` allowed only `eu`; `/widgets` would allow every region, so this is never automatic. Rules can't express a server-variable value — scope the region with the credential's server variables instead, then write the rule as `/widgets`. |
| `spec_path_or_base_qualified` | The path fits an operation as written **and** after stripping the base (e.g. `prefix /api/v3` against `/{owner}/{repo}`). Decide which you meant. |
| `regex_not_rewritable` | `regex` rules are never rewritten; check whether the pattern includes the base path. |
| `matches_no_operation` | Stripping the base path leaves a path no operation uses. |
| `ambiguous_base` | More than one server base path fits, with different results. |
| `rule_set_mixed_apis` | A shared rule set is attached to bindings on APIs that need different rewrites. |
| `rule_set_not_attached` | The rule set is attached to no binding, so there is no API to judge it against. |
| `binding_not_found` | An inline rule whose agent↔credential binding no longer exists (it is never evaluated). |
| `credential_not_api_scoped` | The credential is vendor-wide (no single API), so there is no base path to strip. |
| `credential_not_found` | The rule's credential no longer exists. |
| `api_not_found` | The bound credential's API has no live revision in the registry. |

A `"category": "conflict"` line means the rule was edited while the job ran
(`changed_concurrently`) or the write and its audit entry failed together
(`write_failed`); re-run it.

### Encoded path traversal is refused

Rule enforcement no longer decodes `%2F` / `%5C`, and a request whose path
spells a dot segment with escapes or a backslash (`/admin%2F..%2Fusers`,
`/admin/%2e%2e/users`, `/admin\..\users`)
is denied with `403 action_denied` (`reason: ambiguous_path`): different
upstream servers resolve such a path differently, so no rule check on it is
sound.

## OAuth connects finish only in the browser that started them

An OAuth connect (the UI's **Connect** / **Reconnect**, or approving an
agent's request) completes only when the vendor's redirect lands in the
browser that started it: the start sets a short-lived cookie on the API host,
and `GET /credentials/oauth/callback` requires it. A callback without it ends
on the generic error page and changes nothing. Three cases are affected:

- **Callback on another host.** If
  `credentials.providers.direct_oauth2.redirect_uri` names a different host
  from `server.public_base_url` (a dedicated callback domain, or an old
  hostname kept for the vendor app registration), the browser never sends
  the cookie to the callback and **every** OAuth connect fails. Serve the
  callback on the public host (or unset `redirect_uri` so it derives from
  `public_base_url`) and update the redirect URI registered with each vendor
  OAuth app. Startup logs an `oauth_callback_host_mismatch` WARNING for this
  case. `localhost` and `127.0.0.1` count as one host.
- **Connect started outside the browser.** A flow started with `curl`, a
  script or an API key and then opened in a browser cannot finish. Start it
  from the browser that opens `authorize_url`.
- **Connects in flight during the rollout.** A connect started before or
  during the upgrade, up to `credentials.connect.state_ttl_seconds` (600 s
  by default), ends on the error page once, because its state predates the
  browser check. Nothing is written; start it again after the rollout.

A refused callback logs `oauth_callback.connect_flow_error` (credential
connect) or `oauth_callback.connect_session.state_invalid` (agent request)
with `error_type: StateBrowserMismatchError`; alert on that to catch either
case.

## Free-form server hosts use credential-supplied values

An API whose server host contains a free-form or undeclared template no longer
resolves requests to arbitrary concrete hosts. Legacy arbitrary-host index rows
are ignored at lookup. Provide concrete values through the credential's
`server_variables` and use the literal `{name}` host template URL so discovery
can pair it with those values. Declared variable defaults and enum members
continue to resolve directly; a direct request to an arbitrary concrete host
outside those declared values now returns `operation_not_found`.

Re-importing byte-identical content does **not** rebuild an active revision's
URL index: the import fails with `A revision with identical content already
exists for this API version` before index construction. Rebuilding requires a
new revision with changed specification content. Make the intended spec update
while retaining the API's `vendor/name/version` identity, then:

1. Import it with `jentic apis import <file|url>`; a manual import creates a
   draft and builds that draft's URL index with the literal host templates.
2. Find the new draft with `jentic apis revisions <vendor/name/version>`.
3. Promote it with
   `jentic apis promote <vendor/name/version> <revision_id>` so its index
   serves requests; the previous live revision is archived.

The equivalent HTTP flow is `POST /apis`, followed by
`POST /apis/{vendor}/{name}/{version}/revisions/{revision_id}:promote`. See
[Import APIs](../guides/importing-apis.md#re-import-revisions-and-promote) for
job polling, revision inspection, and host-change promotion requirements.

## Where the commands live, per install

| Install | Upgrade steps |
| ------- | ------------- |
| Docker (`docker run`) | [docker.md → Upgrading](../installation/docker.md#upgrading) |
| systemd | [systemd.md → Upgrading](../installation/systemd.md#upgrading) |
| Helm | [helm.md → Upgrading](../installation/helm.md#upgrading) |
| CLI-managed (`jenticctl install`) | `jenticctl update`, or the step-by-step [agent runbook](../agent/operate.md#upgrade) |

## What an upgrade never does

- It never rotates the credential-encryption keyset or other generated
  secrets — rotating during an upgrade without a coordinated keyset rollout
  would orphan existing ciphertext. Key rotation is an explicit multi-step
  procedure:
  1. Add the new key entry to `credentials.encryption.entries` while retaining
     the old entry, and set `credentials.encryption.active_id` to the new key
     ID so all new writes use the new key immediately.
  2. Roll out the updated keyset across every control, broker, admin, and
     worker replica and allow any in-flight transient token or pending
     approval write window to drain so no process still encrypts with the old
     key.
  3. See what remains on the old key. This writes nothing:

     ```sh
     jentic_one keys status
     ```

     It inventories every encrypted value by key id and storage family across
     the control database (credential secrets, OAuth app registrations and
     tokens) and the admin database (provider configs, async job cookies and
     held-execution payloads).
  4. Re-encrypt everything with the new key:

     ```sh
     jentic_one keys rotate --report rotation.json
     ```

     The command rewrites values in batches (`--batch-size`, default 100),
     each committed separately, so it is safe to interrupt and re-run: values
     already on the new key are skipped. `--max-batches N` stops after N
     batches (exit `4`), and `--max-rps N` holds encryption backend calls to N
     per second. After rewriting it scans storage again and exits `0` only
     when every value is on its current write key and nothing failed to
     decrypt. Each run records one `rotate` audit row (target type
     `encryption_key`); `--actor` (or `JENTIC_OPERATOR`) names who ran it.
     `keys rotate --dry-run` gives the verdict without rewriting.
  5. Confirm the old key is no longer referenced. This writes nothing:

     ```sh
     jentic_one keys verify-retired <old-key-id>
     ```

     It exits `0` only when no stored value references `<old-key-id>`, the
     scan covered both databases and read every value, and the key is not a
     current write key.
  6. Remove the old entry from `credentials.encryption.entries` only after
     step 5 passes. Keep a copy of the old key for as long as any retained
     database backup was taken before the rotation.
  The `keys` commands exit `0` on success, `1` when the check fails (with
  the reasons in the report and on stderr), `2` on a usage error, `3` when
  the encryption backend is not ready or fails during the scan, and `4` when
  `--max-batches` stopped a rotation early. They start encryption strictly:
  a backend key that is not ready stops the command before it scans, and a
  backend failure mid-scan stops the run; batches already written are kept.
  `jentic_one rotate-encryption-keys` still works with its old flags but is
  deprecated in favour of the `keys` commands.
- It never migrates *down*. `--check` before, snapshot always.

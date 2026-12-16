# Pitfalls, quick reference, and verification — read this when something is off, or you want the cheatsheet

This file carries the lane-labelled pitfall lists, the shared denial-code
taxonomy (what each broker denial means, in either lane), the command/tool
cheatsheets, and the verification checklists for the Jentic loop in
`SKILL.md`. The shared, lane-neutral pitfalls (decide access first, never
approve yourself, verify the backend before diagnosing) live in `SKILL.md`;
this file adds the lane-specific detail.

## Pitfalls — CLI session

- Executing before the agent is registered/approved fails — there is no
  usable identity. Check `jentic doctor`; if the Identity section warns, ask
  your operator to run `jentic register` (with `--url <install URL>` on a
  fresh machine) and approve you.
- An execute failure is not always an access problem. A DNS or TLS error
  means the **broker target** is misconfigured (see `references/cli.md`
  step 5); connection refused on a **local** target usually means the
  instance is **stopped** — run `jenticctl status`, and if it's down tell
  the user to `jenticctl start`, then retry rather than abandoning the task.
  Only a broker **denial** (an `agent_directive` on stderr, exit **2**) is
  an access/credential issue; the code names the recovery. Follow the
  directive; don't keep re-sending the same execute.
- A `RESOLVE_FAILED` ending in "upstream URL resolves to a blocked address
  range" means the target is a private or loopback address, which the broker
  blocks by default. Nothing in your request is wrong, so re-inspecting the
  contract or rewriting the host (`localhost`, another private IP) won't
  help; ask your operator to allow that range
  (`broker.egress.allowed_private_subnets`), then retry.
- An empty search result (`{"data": []}`) usually means **nothing is
  imported yet**, not that you lack access. Go through the catalog
  (`jentic catalog search`/`import`), then search again. Both reading the
  registry and importing a cataloged API need no grant — an approved agent
  already holds `apis:read` and `catalog:import` by default. (Importing
  arbitrary URL/inline specs via `POST /apis` is the only import path that
  needs `apis:write`.) Don't invent other "catalog read" permissions; they're
  rejected.
- Address operations by a search hit's `target` — pass it verbatim. It is
  the `METHOD:url` pair (or, when the hit's url is host-relative because the
  spec declares no absolute server, the registry `operation_id` — such an
  operation is inspect-only; execute refuses it, as there is no upstream
  host to proxy to). The
  spec `operationId` from `catalog show` also resolves, as a fallback.
  Never build targets by hand and never guess ids.
- A `METHOD:url` that matches more than one operation fails with an
  ambiguous-match error (HTTP 409): pin the revision (`--revision`) or fall
  back to the hit's `operation_id`, which always names exactly one
  operation.
- Backend mismatch shows as *silent wrong answers*, not errors: verify with
  `jentic api GET /instance` / `jentic context view` before concluding
  anything is missing, and stick to one surface for the whole task.

## Pitfalls — MCP session

- `whoami` errors or reports a pending status — relay to your operator;
  nothing you can call completes an approval.
- Never re-send an execute while its job is pending — poll
  `get_execution_result` with the job id; approval happens out-of-band and
  re-sending duplicates the side effect.
- A 424 `credential_not_provisioned` error means no account is connected
  yet. If the denial's directive carries a `provisioning_url`, a connect
  request you opened is still waiting: relay that link to your operator
  and don't call `request_connection` again. Otherwise, if it carries a
  connect target, call `request_connection` with it —
  `parameters.connect.api` as `api`, or the registry key
  (`parameters.connect.vendor_key`, or the one in `suggested_command`) as
  `vendor` — and relay the returned `approval_url` to your operator;
  otherwise report the gap so they can connect the account. Either way a
  human approves; no tool you can call completes the connection.
- Don't call `get_started` on the HTTP mount — it isn't there. Its absence
  is a transport tell (you're on the daemon mount), not an outage; don't
  retry it or report it as a failure.
- When an error envelope's `actionable_step` names a `jentic` CLI verb or a
  tool your session doesn't have, relay it to the operator as guidance
  instead of inventing a tool call.
- A `RESOLVE_FAILED` ending in "upstream URL resolves to a blocked address
  range" means the target is a private or loopback address the broker blocks
  by default — ask your operator to allow the range instead of following
  `next_tool` or changing the host.
- An empty `search_apis` result means nothing matching is imported yet —
  run `search_catalog` → `import_api`, then search again; no grant needed.
- Backend mismatch: compare the `instance` stamp (`backend`/`host`/
  `instance_id`) on tool results before diagnosing "missing" data — two MCP
  servers (or an MCP server and a CLI) can each be bound to a different
  backend.

## Denial codes — what each one means (both lanes)

A denied execute carries the same coded taxonomy in both lanes — the CLI
delivers it as a stderr `agent_directive` plus exit code 2, an MCP session
as a coded error envelope. The meanings below are surface-independent; the
CLI delivery mechanics (flags, exit codes) live in
`references/cli.md` step 2, the MCP envelope caveats in `references/mcp.md`
step 5. **Approval is always your operator's** — but for the
credential-*provisioning* denials below you can start the fix yourself
whenever the directive names a connect target: run its `suggested_command`
(`jentic connect <vendor>` or `jentic connect --api <vendor/name/version>`,
CLI) or call `request_connection` with `parameters.connect` (MCP), naming
only scopes `inspect_api` (`jentic apis auth`) marks requestable, relay
the returned `approval_url` to your operator, confirm with `whoami` once
they approve, then retry. When a human must enter the credential (a
`manual_*` or `awaiting_app` flow), end your turn after relaying the URL
and retry later; after a rejection, don't ask again — tell your user.
For a **rules** denial (`action_denied`) you can likewise ask for the rule
change yourself; a human approves it. Everything else (binding an existing
credential, permission grants) is performed by your operator in the Jentic
One dashboard — relay the right ask, then retry once they confirm.

**Asking for an access change.** Read your access first (`jentic access show
<credential_id>` / `show_access`): the rules with their ids, the shared rule
set, the granted scopes and the scopes the vendor offers (`scope_catalog`; add
only those). Then put **every** change you need in one request
(`jentic access edit` / `request_access_change`) and relay its
`approval_url`. To change an open request — yours, for a new connection or an
access change — amend it (`jentic access amend <session_id>` /
`amend_request`) instead of asking again: asking again while one is open
returns that open request (`already_open`). When a request is refused with an
`agent_directive` whose strategy is `check_access`, your picture of your
access is wrong: check it, then retry. Your human can change your access while
a request is open; it follows their change unless it no longer fits (a rule it
names is gone), and then it waits on you: `jentic access edit --wait` says it
conflicts. Read your access again and amend the request to fit. After the human replies, check once
(`jentic access show` / `show_access`) before retrying the blocked call.

- **`no_credential_binding` (403)** — no credential binding of yours covers
  this API. If the directive carries a `provisioning_url`, a connect
  request you opened for this API is still waiting for your operator:
  relay that link to them instead of starting another connect, and retry
  once they approve. Otherwise the ask forks on the directive/envelope's
  `api_served` field:
  - `false` — **no** credential is provisioned for this API at all. If the
    directive carries a connect target (`suggested_command` /
    `parameters.connect`), start the connect session yourself — with the
    directive's `suggested_rules` and your reason — and relay its
    `approval_url`; otherwise ask your operator to connect or provision a
    credential for the API and bind you to it — include the auth type you
    read from the spec and the directive's `suggested_rules` (the minimal
    rule for the denied call) so they can set it up in one pass.
  - `true` — a credential already serves this API and you just aren't bound
    to it; ask your operator to bind you to the existing credential
    (binding is always theirs). When the directive carries a connect
    target, starting it also works — the approver can bind you to the
    existing credential from the approval page.
- **`credential_not_provisioned` (424)** — you're bound, but no
  credential (account) is connected. If the directive carries a
  `provisioning_url`, your earlier connect request is still waiting: relay
  that link to your operator instead of starting another. Otherwise, if it
  carries a connect target (`suggested_command` / `parameters.connect`),
  start the reconnect yourself (run that command, or call
  `request_connection` with the target it names) and relay the
  `approval_url`; otherwise ask your operator to connect the account. Then
  retry.
- Both provisioning denials also carry the connect target as data:
  `parameters.connect` — `{vendor_key, registration_id?}` (the key
  `jentic connect` / `request_connection` takes, and the shared OAuth app
  when exactly one covers the API) or, where the deployment takes connect
  requests for any registry API, `{api: {vendor, name, version}}` — and
  `parameters.suggested_rules` (the minimal permission rule allowing the
  denied call). Read the target from `connect` rather than parsing
  `suggested_command`. A denial that carries a `provisioning_url` omits
  `connect` and `suggested_command`.
- **`credential_server_variable_mismatch` (424)** — a credential is
  connected and covers the API, but it is scoped to different OpenAPI
  server-variable values than your request (for example a `region=eu-west-1`
  credential against a `us-east-1` host). `conflicting_variables` names the
  variables that disagree and the directive's `covered_scopes` the values the
  existing credentials do cover. Do not start a connect flow on its own — a
  credential already exists; ask your operator to provision one for the value
  you need or to widen the existing one. Calling a host the existing
  credential covers also works, but check with a human first: switching region
  moves data to another jurisdiction.
- **`credential_server_variables_unresolved` (424)** — a scoped credential
  exists, but your URL does not say which server-variable values it targets,
  so every scoped credential is ruled out. Send the host's templated form
  (for example `{region}`) and the credential supplies the value.
- **`action_denied` (403)** — you are bound to a credential for this API,
  but its permission rules deny this call. `parameters.edit` names the
  binding and the minimal rule to ask for (`{credential_id,
  suggested_rules}`, an allow rule for the exact denied method and path):
  ask for the change with `jentic access edit <credential_id> --add
  '<suggested_rules>'` / `request_access_change` (widen the rule if the task
  needs more, and include every other change you need), and relay the
  `approval_url`. If the directive carries a `provisioning_url` instead, a
  change you asked for is still waiting: relay that link, or amend that
  request if it doesn't cover this call.
- **`credential_undecryptable` (424)** — a credential *is* connected, but
  its stored secret can no longer be decrypted (typically the deployment's
  encryption key rotated underneath it, e.g. a reinstall over existing
  data). This is not agent-recoverable and retrying will not fix it — ask
  your operator to remove and re-add the credential, then retry.
- **`credential_binding_suspended` (403)** — your operator suspended your
  binding to the credential that serves this API. Only they can resume it.
  Do not start a new connect for the same API (it is refused while the
  suspension stands); ask your operator, then retry once they resume it.
- **`credential_binding_expired` (403)** — your binding to the credential
  that serves this API has ended. A binding ends when any one of its limits
  is reached: its end date passed, it went unused for its idle limit, or its
  uses ran out (the problem's `expired_reason` is `end_date`, `idle` or
  `uses`). Only your operator can renew it. Do not start a new connect for
  the same API (it is refused with 409 `connect_session_binding_expired`
  while the ended binding stands), and don't ask for a rule change:
  `show_access` reports the binding with `expired: true`, and
  `request_access_change` is refused for it. Ask your operator, then retry
  once they renew it. If the problem carries a `renewal_period` (an ISO 8601
  duration such as `P30D`), tell your operator it is what a renewal would
  give you.

  **By default you get a 202 first, not this 403.** The first call through
  an ended binding is *held for renewal*: the response is the held envelope
  (a `held_execution_id` and a `review_url`) and its directive says your
  access has ended. It is handled like any held call: show the user the
  `review_url` (they cannot renew without it), end your turn, then poll once
  with the `held_execution_id` after they reply, and never re-send the call.
  There is nothing to explain to the reviewer; the review page already says
  why access ended. If the owner approves, access is renewed and the call
  runs once (they may instead renew it without running the call, which then
  fails as stale: send it again). You get the 403 above instead when the binding is set to refuse
  after it ends, when a renewal is already waiting for review (the 403 names
  its `review_url`), when the owner denied the renewal (only they can renew
  it from the console now), or when several of your bindings for the API
  have ended and the call doesn't say which (the 403 lists them as
  `expired_credentials`; name one with `Jentic-Credential-Id`).
- **`credential_identity_mismatch` (403)** — a binding exists and a
  credential *is* connected, but that credential's stored identity doesn't
  cover this API (e.g. it targets a different name/version, or was stored
  in a non-canonical form). The binding already exists, so no new binding
  helps. `parameters.expected` vs `parameters.found`
  name the mismatch; if `parameters.would_match_if_normalized` is `true`
  the credential just needs re-provisioning to canonicalize its identity.
  Either way, ask your operator to fix or re-provision the credential so it
  targets `expected`, then retry.
- **`ambiguous_credential_binding` (409)** — multiple credentials you're
  bound to cover this API. The recovery lists `candidates` and carries
  `parameters.headers`; resend the same execute disambiguated with a
  `Jentic-Credential-Id: <credential_id>` header — the authoritative
  tie-breaker (`Jentic-Credential-Name: <name>` also works when credential
  names are unique; the CLI adds either via `--header`).

## Quick Reference — CLI session

- The authoritative CLI command + flag reference is **generated from the
  CLI itself**, not this file: run `jentic --help` / `jentic <command>
  --help` (always current, works offline), or open the platform docs at
  `/app/docs` on the control plane (Reference → CLI) — the same reference
  rendered for humans, next to the HTTP API and Broker API references.
- `jentic context view` — the active context (environment + identity +
  base_url); start here in a CLI session.
- `jentic whoami` — your identity, status, permissions, and credential
  bindings with the APIs each one **serves** (check this before executing;
  it renders the same `GET /me` view `jentic api GET /me` returns). When
  access is missing, start the connect yourself (`jentic connect <vendor>`
  or `jentic connect --api <vendor/name/version>`) or report the gap to
  your operator — approval, binding, and permission grants happen in the
  dashboard.
- `jentic access show <credential_id>` — what your binding to the credential
  lets you do: rules with their ids, the shared rule set (whose rules apply
  instead), granted scopes, the scopes the vendor offers, suspension.
- `jentic access edit <credential_id>` — ask for a change to that binding
  (`--add` rules, optionally `--before <rule id>`; `--remove <rule id>`;
  `--set` the whole list; scopes the same way with `--add-scopes`,
  `--remove-scopes` or `--set-scopes`, and `--scope-comment scope=reason` to
  say why; `--resume`); give a rule a `comment` to say why you need it; prints the
  `approval_url` a human approves. `jentic access amend <session_id>` changes
  an open request instead of asking again.
- `jentic connect <vendor>` / `jentic connect --api <vendor/name/version>`
  — start a connect session for a registry vendor or any registry API:
  prints the `approval_url` a human approves in the browser (`--reason`,
  `--rules`, `--scopes`, `--auth-type` shape the ask; `--wait` polls until
  it connects or ends, and returns at once for a human-entry `manual_*` /
  `awaiting_app` flow unless `--timeout` is set). You never open or approve
  the URL yourself.
- `jentic catalog search "<query>"` / `jentic catalog import <vendor/name>`
  — find and import APIs (import first; `search` only sees imported
  operations).
- `jentic search "<query>"` → `jentic inspect <target>` →
  `jentic execute <target>` — discover, inspect, and
  call operations through the broker (use the full upstream URL; the broker
  is a forward proxy, not a path router).
- `jentic api GET /apis/{vendor}/{name}/{version}/security-schemes` —
  every security scheme the API declares (with OAuth flow URLs), when you
  need the auth type for an access report and `jentic inspect`'s per-operation
  `auth` is not enough.
- `jentic register` / `jentic setup` — operator commands that create and
  approve this identity (they block on human approval; not for autonomous
  use).
- `jentic doctor` — read-only self-check of THIS agent's setup
  (config/state dirs, resolvable identity, a usable token, control-plane
  reachability, clock skew). Run it first when something is off but you're
  not sure what; it never mints tokens or writes anything. `--json` for a
  parseable report. (This is the agent-side sibling of `jenticctl doctor`,
  which needs operator tooling.)
- `jentic api <METHOD> <path>` — a `gh api`-style authenticated passthrough
  to the control plane for endpoints without a dedicated command. It
  self-describes: `jentic api ops` lists available operations and
  `jentic api describe <METHOD> <path>` prints one operation's parameters,
  so you can discover a new route and its inputs without leaving the CLI.
  Pass a JSON body with `-d '<json>'`, `-d @file`, or piped stdin.
- `jentic history export --trace <trace_id>` — export the execution history
  of one trace (JSON envelope with `schema_version`/`trace_id`), for
  auditing what you have run. `--trace` is required; take the id from an
  `execute --json` response or from `jentic events watch`.
- `jentic events watch` — stream live execution/approval events for this
  identity (long-running; Ctrl-C to stop).
- `--dry-run` / `--export-plan` — on a mutating CLI command (`execute`,
  `apis import`), validate and print the request that WOULD be sent (a
  machine plan with `--export-plan`) **without** sending it.
- `jenticctl status` / `jenticctl start` — health-check and restart the
  local deployment; check this first when a local target refuses
  connections.
- Add `--json` to force machine-readable output on a terminal. It exists on
  **leaf** commands (`search`, `execute`, `inspect`, `apis list`,
  `doctor`); the bare group commands reject it. Non-TTY
  output is not automatically JSON: `register` persists `mode: human`,
  which wins over TTY detection — set `JENTIC_MODE=agent` (or pass
  `--json`) when you need parseable output. (`context view` has no
  `--json` flag at all — it follows the same mode rules.)
- Correlation & retries: export `JENTIC_SESSION_ID=<your session id>` so
  every request carries `X-Jentic-Session-Id`; pass `--idempotency-key
  <uuid>` when retrying a mutating `execute`.

## Quick Reference — MCP session

The mount serves exactly thirteen tools; the stdio server adds `get_started`.
Each maps onto the loop — the one-line whens and the structural facts (the
`instance` stamp; the CLI verbs that do **not** exist on the mount) are in
`references/mcp.md`, which is the authoritative lane reference. In short:
`whoami` (identity + bindings; decide access from it) → when a credential
is missing, `request_connection` by `vendor` or `api` (relay the
`approval_url` to your operator; where that isn't available, report the
gap); when a rule denies a call, `show_access` → `request_access_change`
(and `amend_request` to change an open request) → `search_catalog`
→ `import_api`
→ `search_apis` → `inspect_operation` → `execute` / `execute_read` (prefer
`execute_read` for reads) → `get_execution_result` (poll jobs; never
re-send while pending).

## Verification — CLI session

- `jentic doctor` shows a resolvable identity with a valid token.
- After `jentic catalog import <vendor/name>`, `jentic search "<something
  in that API>"` returns at least one result.
- A known-allowed `jentic execute …` (pointed at the right broker) returns
  a 2xx response body.

## Verification — MCP session

- `whoami` answers with your identity (id, status, permissions, bindings) and an
  `instance` stamp.
- After `import_api`, `search_apis` finds operations from that API.
- A known-allowed `execute_read` returns a 2xx response body.

# Executions requiring approval

A permission rule with the **Ask** effect (`require-approval` on the wire)
holds an agent's matching call instead of running it. The call waits until a
human approves or denies it, or the approval expires. The agent is told the
call is held and where a reviewer decides it; it never re-sends the call.

Approval authority never comes from the agent: an agent cannot decide its own
calls (or any others), whatever scopes it holds.

## Write an Ask rule

Ask is a third effect beside Allow and Block (`allow` / `deny`). Pick **Ask**
in any rule editor — an agent's credential binding, a permission rule set, or
the rules an agent requests while connecting a credential.

- An Ask rule must constrain at least one of methods, path, or operations; a
  condition-less Ask rule is refused, since it would hold every call.
- Rules are evaluated first-match-wins, as for Allow and Block: a call matching
  an Ask rule is held, one matching a Block rule is refused, one matching an
  Allow rule runs, and one matching no rule is refused.
- The **Effective access** preview and the rule tester mark operations an Ask
  rule covers as **ask**.

Through the API, an Ask rule is an ordinary permission rule with
`"effect": "require-approval"`:

```json
{ "effect": "require-approval", "methods": ["POST"], "path": "/v1/charges", "match_mode": "prefix" }
```

## What the agent sees

### Over HTTP (CLI, SDKs, direct broker calls)

A held call answers **202 Accepted** with the held envelope:

```json
{
  "status": "held",
  "held_execution_id": "held_…",
  "review_url": "https://<host>/app/agents/approvals/held_…",
  "expires_at": "…",
  "agent_directive": "This call needs human approval. …",
  "_links": {
    "self": "https://<host>/executions/holds/held_…",
    "result": "https://<host>/executions/holds/held_…/result",
    "withdraw": "https://<host>/executions/holds/held_…:withdraw",
    "explain": "https://<host>/executions/holds/held_…:explain"
  }
}
```

The agent shows the user `review_url`. If it can, it first tells the reviewer
why it is making the call: `POST {"reason": "…"}` to `_links.explain` (see
[The agent's reason](#the-agents-reason)). Then it follows `_links.self`
(`GET /executions/holds/{held_execution_id}`) until `execution_status` says the
call has finished, and reads `_links.result`
(`GET /executions/holds/{held_execution_id}/result`):

| `execution_status` | Meaning | Result |
| --- | --- | --- |
| `held` | Waiting for a reviewer | — |
| `queued` / `running` | Approved; the call is about to run or running | — |
| `completed` | Approved and run | The upstream response |
| `failed` | Denied, expired, or the approved run failed | A problem: `approval_denied`, `approval_expired`, or the run's failure |
| `cancelled` | Withdrawn by the agent | — |

Following its own held call needs no permission beyond being the agent that
made it.

An identical call while one is pending joins the existing held execution (same
`held_execution_id`) instead of filing another, even when the agent is at its cap. Each
agent may have at most `held_executions.max_pending_per_agent` pending
approvals; past that a new held call is refused with **403**
`approval_pending_limit_reached`.

The held run sends the request as the agent did: its body, `Content-Type`,
`Accept`, conditional (`If-*`) and API version headers (`Notion-Version`,
`Stripe-Version`, `X-GitHub-Api-Version`, any `<name>-Version`). The agent's
own credentials and other headers are not kept; the run injects the bound
credential itself.

### From the CLI (`jentic execute`)

`jentic execute` prints the held envelope as its data, shows the review link
on stderr and exits **3** (`TIMEOUT_PENDING`).
`jentic executions explain <held_execution_id> "<reason>"` tells the reviewer
why the call is needed.
`jentic executions poll <held_execution_id> [--timeout 30s]` then waits for the
decision and prints the outcome exactly as `execute` prints a call that ran at
once: the upstream response (exit 0) or the denial or expiry (exit 2).
`jentic execute --wait [--timeout 30s]` does both in one command. `--timeout`
defaults to 30 seconds and accepts up to 5 minutes (`90s`, `2m`, or bare
seconds); `0` checks once. Neither re-sends the call. If the call is still held
when the timeout lapses, either exits 3 again and prints the
`held_execution_id`, the `review_url` and the command to poll again.

### Over MCP (`/mcp` and `jentic mcp`)

Both MCP servers relay the held envelope unchanged, so the agent gets the same
`review_url` and directive:

- **Every client** gets the held result at once from `execute`. The directive
  asks the agent to show the user the review link and end its turn, then —
  once the user replies — call `get_execution_result` with the
  `held_execution_id`. Before it ends its turn it may call
  `explain_held_call` with the `held_execution_id` and a `reason`.
- **`get_execution_result`** takes an optional `timeout` in seconds (default
  and maximum 30; `0` checks once): the server re-polls the held execution and
  returns as soon as the call has finished, or where it stands when the timeout
  lapses. Every answer names the `held_execution_id`, the `review_url` and
  `expires_at`; one that comes back before the call has finished also carries
  an `agent_directive` to show the user the review link again and end the turn.
- **Clients declaring URL-mode elicitation** (`elicitation.url`) are instead
  asked to open the review page for the user. The client's accept only means
  the link was opened — it never decides the approval. The retry reads the
  job, waiting briefly for the decision.

### The agent's reason

The held envelope's directive asks the agent, once, to say why it is making
the call. The agent answers with one or two sentences:

- **HTTP:** `POST /executions/holds/{held_execution_id}:explain` with
  `{"reason": "…"}` (the envelope's `_links.explain`).
- **CLI:** `jentic executions explain <held_execution_id> "<reason>"`.
- **MCP:** `explain_held_call` with `held_execution_id` and `reason`.

Only the agent that made the call can explain it, once, while it waits for a
decision. Control and text-direction characters are removed, and the text is
cut to 1024 characters. The reviewer sees it next to the request, labelled as
the agent's own claim; it is never sent to the upstream API. Every read of the
held execution carries it as `agent_reason` (`null` when the agent gave none).
Explaining is optional: a call with no reason is reviewed as before.

## Review a held call

Held calls are listed under **Agents → Approvals** (`/app/agents/approvals`);
each opens its review page at `/app/agents/approvals/{id}` — the
`review_url` the agent relays. The page shows the agent and its owner, the
matched rule, and the exact request that runs if approved (method, URL and
body). The page needs the reviewer's own sign-in; the URL carries no token.

- **Who reviews:** the agent's owner, or any org admin. An agent without an
  owner is reviewable by org admins only. Anyone else is told who can review.
- **Approve and run** releases the call; it runs once, re-checked against the
  agent's current permissions. **Deny** (with an optional reason) fails it
  with a permission-denied result. The first decision wins; later ones are
  refused.
- A held execution in the **Monitor**'s jobs view links to its review page
  (**Review**). It has no Cancel action: a held call settles only through its
  approval.

The same actions are available over the admin API. None of these routes
needs a `jobs:*` permission: each caller sees the held executions of agents it
owns (an org admin sees all, an agent sees its own), and who may act is
checked per call.

| Route | Who | Effect |
| --- | --- | --- |
| `GET /executions/holds` | The filing agent, its owner, or an org admin | List, filterable by `state` and `agent_id` |
| `GET /executions/holds/{id}` | The filing agent, its owner, or an org admin | The decision, where the call stands, and the held request |
| `GET /executions/holds/{id}/result` | The filing agent, its owner, or an org admin | The outcome once finished (**409** before) |
| `POST /executions/holds/{id}:decide` | The owner or an org admin (never an agent) | `{"decision": "approve" \| "deny", "reason": "…"}` |
| `POST /executions/holds/{id}:withdraw` | The agent that filed it | Withdraw a pending held execution; it never runs |
| `POST /executions/holds/{id}:explain` | The agent that filed it | `{"reason": "…"}`: tell the reviewer why, once, while it is pending |

Withdrawing or explaining is for the filing agent only: the agent's owner or
an org admin gets **403** (a reviewer denies the call with `:decide`
instead), and anyone who can't see the held execution gets **404**.
Deciding, withdrawing or explaining a settled held execution answers **409**,
as does explaining one twice. Each decision, withdrawal, explanation and expiry
is audit-logged and emits an event (`execution.approval_requested` when filed,
`execution.approval_decided`, `execution.approval_withdrawn`,
`execution.approval_reason_added`, `execution.approval_expired`).

## Calls held because access ended

When an agent calls through a credential binding that has ended (its end
date passed, it went unused for its idle limit, or its uses ran out), the
call is held the same way, with `kind: grant_renewal`, instead of being
refused. This is the binding's default (`after_expiry: hold`, **Hold first
denied request** in the console). A binding set to `after_expiry: refuse`
(**Let the agent ask**) is never held: every call gets
`403 credential_binding_expired`, telling the agent to ask its owner to
renew, and the owner renews it from the console. The agent gets the same `202` held envelope, telling it that its
access ended and its owner has been asked to renew it.

- **One pending renewal per binding.** The same call again joins it; any
  other call through the binding gets `403 credential_binding_expired` with
  the pending review's `review_url` and `held_execution_id`. Renewal holds do
  not count against `held_executions.max_pending_per_agent`. A pending
  renewal filed before the binding was renewed from the console can still be
  approved to run its call while the binding is live; once the binding ends
  again, the next call expires it (`approval_expired`) and files its own, as
  it does for a pending renewal past its window that the sweep hasn't reached.
- **A renewal is its own hold.** If the same call is also waiting under a
  require-approval rule, the renewal does not join that hold: it is filed
  beside it, and the agent gets the renewal's own review. An identical retry
  of the renewal still joins the renewal.
- **Which calls are held.** The first call after the binding ends; the call
  that loses the race for a binding's last use to a concurrent call
  (synchronous calls only: a queued call that loses it fails its job instead);
  and a call that names an ended binding with `Jentic-Credential-Id` while
  another of the agent's bindings is still live.
- **Deciding.** Approving renews the binding as
  `POST /agents/{agent_id}/credentials/{credential_id}:renew` does, then
  applies what the renewal changes, read as
  `PATCH /agents/{agent_id}/credentials/{credential_id}` reads its body:
  `{"decision": "approve", "renewal": {"expires_at": "…", "max_idle_period": "P14D"}}`.
  Each limit sent is set (`null` clears it); each left out stays as the renewal
  left it. `"renewal": {}` is a plain renewal: it brings back a binding that ran
  out of uses or sat idle too long, and moves the end date to now plus the
  binding's `renewal_period`. A binding with a passed end date and no
  `renewal_period` cannot be renewed that way: the answer is
  `409 held_execution_renewal_conflict`, the hold stays pending, and the
  reviewer sends `expires_at` instead. The binding's rules
  stay, its idle clock restarts and its uses are restored, then the call runs. Add `"run": false`
  to renew without running a stale call (it fails with
  `approval_renewed_without_run`). **Deny** leaves the binding ended.
- **Who may approve:** someone who could renew the binding directly — a person
  with `agents:write` who owns the agent and the credential, or an org admin
  (`403 held_execution_renewal_forbidden` otherwise; the review read says so
  in `renewal.can_renew`). Anyone who may review may deny.
- **Split deployments.** Where the admin surface runs apart from the control
  database, it cannot renew from a hold: the review read reports
  `renewal.renew_on_decide: false`, and approving with `renewal` is a
  `503 held_execution_renewal_unavailable`. Renew the binding through
  `POST /agents/{agent_id}/credentials/{credential_id}:renew` (the console's
  review page does this for you), then approve without `renewal`; that is accepted
  once the binding holds again. If that approval then fails, the page says the
  binding was already renewed and retrying approves the call alone, so uses
  and the idle clock are not reset a second time.
- **After a denial**, later calls get the `403` saying when it was denied,
  and no new renewal is filed until the binding is renewed from the console.
  Only a renewal filed since the binding was last granted counts: denying one
  filed before a console renewal blocks nothing later.
- A call whose agent no longer holds the binding at run time, or whose
  renewal did not land, is refused when it runs: the run re-checks access.

## Lifecycle

| `state` | `execution_status` | How |
| --- | --- | --- |
| `pending` | `held` | The broker files the hold |
| `approved` | `held` → `queued` → `running` → `completed` / `failed` | A reviewer approves |
| `denied` | `held` → `failed` | A reviewer denies |
| `expired` | `held` → `failed` | Nobody decided within `held_executions.ttl_seconds` |
| `withdrawn` | `held` → `cancelled` | The agent withdraws |

An approved call runs at most once: it gets a single attempt, and a run cut
off mid-flight is failed (`approval_resume_failed`) rather than re-run. Its
result stays readable for `held_executions.result_retention_seconds`. The
held request is stored encrypted until it runs.

## Configuration

| Key | Default | Env var |
| --- | --- | --- |
| `held_executions.ttl_seconds` | `86400` (24 h) | `JENTIC__HELD_EXECUTIONS__TTL_SECONDS` |
| `held_executions.max_pending_per_agent` | `10` | `JENTIC__HELD_EXECUTIONS__MAX_PENDING_PER_AGENT` |
| `held_executions.result_retention_seconds` | `86400` (24 h) | `JENTIC__HELD_EXECUTIONS__RESULT_RETENTION_SECONDS` |

When the broker runs as its own service (without the admin app), set
`broker.jobs_api_base_url` to the admin API and web UI origin. Otherwise the
`review_url` and `_links` point at the broker, which serves neither; the broker
logs `broker_jobs_api_base_url_unset` at startup when this applies.

See the [configuration reference](../reference/config.md) for every key.

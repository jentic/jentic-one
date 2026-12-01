# Monitoring & logs

What a running deployment exposes, and where the records live.

## Health

Every surface answers an unauthenticated `GET /health`; the two you normally
probe are the two published ports:

```bash
curl -fsS http://127.0.0.1:8000/health         # app     → {"status":"ok","version":"…"}
curl -fsS http://127.0.0.1:8100/health         # broker  → {"status":"ok","surface":"broker",…}
curl -fsS http://127.0.0.1:8000/admin/health   # adds setup_required (first-run state)
```

These are what the Docker healthchecks, Helm probes, and `jenticctl status`
poll. Know what they measure: **process liveness only**. `/health` is
deliberately dependency-free, and `/admin/health` swallows database errors
and still reports ok — all three stay green with the database down. Real
monitoring needs two more probes:

- **Broker readiness: `GET /ready`** (port 8100, unauthenticated). Returns
  `503` while the broker is draining or when sustained in-flight load nears
  the admission cap (default: 0.9 of the cap), so a load balancer sheds the
  instance before the broker starts shedding requests. Note the Helm chart's
  broker readinessProbe currently defaults to `/health` — point it at
  `/ready` to get saturation-aware draining.
- **A database-sensitive check.** No unauthenticated endpoint fails on a
  database outage, so an uptime monitor pointed only at `/health` cannot
  detect one. Use an authenticated read that does, e.g.
  `GET /executions?limit=1` with a token holding `executions:read`.

## Logs

Both roles log structured JSON to stdout — collect them the way you collect
any container/service logs (`docker logs`, `journalctl`, your cluster's log
pipeline). A file sink can be enabled alongside stdout with the
[`logging.*` config keys](../reference/config.md#logging)
(`file_enabled`, `file_dir`, rotation size/count); CLI-managed installs
(`jenticctl install`) enable it under `~/.jentic/logs/`.

Log hygiene is enforced, not aspirational: secrets are carried in masked
types, so a stored secret can't leak into a log line or a repr (an
architectural test gates this).

## What agents did: executions and the audit trail

Two append-only records, both in the **admin database** (which is why
[backups](backup-restore.md) must include it):

- **Execution records** — one per brokered call: agent, operation, verdict,
  latency, and the credential used (by id — never the secret). In the UI
  under **Monitor**; over the API via `GET /executions` (requires
  `executions:read`), which is **scoped to the caller** via
  `build_access_filters` — non-admin users see executions for themselves and
  agents they own, agents see their own `actor_id` rows, and `org:admin`
  callers see records across the whole instance — and via
  `GET /monitoring/executions` + `GET /monitoring/usage` (instance-wide
  operator aggregates, gated behind `org:admin`); from the CLI via
  `jentic history`.
- **Audit entries** — one per admin/control-plane mutation: actor (type, id,
  session), action, target, timestamp, and trace id. Credential reads add
  `credential.list` and `credential.read` entries per
  `credentials.read_audit.policy` (default `cross_owner`: only reads that
  return another owner's credentials), carrying the returned credential ids;
  an identical read by the same actor within `dedupe_seconds` is recorded
  once. Append-only by
  construction (the table carries no update column). Over the API via
  `GET /audit` (requires `audit:read`), which filters on `target_type`,
  `target_id`, `actor_id`, `origin`, `since`, and `until` (cursor-paginated
  via `cursor`/`limit`); in the UI under **Monitor → Audit**. Credential
  *use* is not an audit row — it surfaces as a `credential.accessed` event
  and in Executions.

For durability, ship them like any other database rows: they are ordinary
tables in the admin database, so your normal
[backup](backup-restore.md) covers them — or export periodically via the
endpoints above if your compliance story wants an external copy. These
tables (`execution_records`, `audit_entries`, `events`) are append-only and
grow unbounded — there is no pruning or retention mechanism. Size your
database and disk for growth; export-then-trim is the operator's job today.

Live event stream (imports, approvals, catalog updates): `jentic events`
from the CLI, or the notifications surface in the UI.

### Event severity

Every event carries one of four severities. The boundary between them is a
qualitative one, not just an ordering:

| Severity   | Meaning                                                              |
| ---------- | --------------------------------------------------------------------- |
| `info`     | Routine: a lifecycle step happened as intended (import completed, credential connected, agent registration approved). |
| `warning`  | Needs attention soon; nothing has failed *yet* — an advisory, a denial, a credential approaching expiry (`credential.expiring_soon`, `broker.pbac_denied`, an unserved binding). |
| `error`    | One thing failed (an execution, an import, a permanently dead-lettered job, an expired credential, an encryption key the backend refused: `encryption.access_denied`). |
| `critical` | A failure *pattern* crossed an operator-configured threshold — not one failure but many of the same kind in a short window. |

`encryption.access_denied` is deduplicated rather than emitted per request: a
refused encryption grant fails every request that needs it, so each process
raises one requires-action event per backend, key label, purpose, surface and
operation every 5 minutes. It belongs to no user, so org admins see it. The
requests themselves still get `503 encryption_access_denied`.

`critical` is reserved to a single event type today,
`execution.repeated_failure`: it emits `error` once an actor+credential+
operation's failures cross `security.execution_repeated_failure_threshold`
within `security.execution_repeated_failure_window_s`, and escalates to
`critical` only past the higher
`security.execution_repeated_failure_critical_threshold` (defaults: 5 failures
in 300s for `error`, 20 for `critical` — see [config
reference](../reference/config.md)). That means `critical` is rare **by
design** — filtering the Events tab or `GET /events?severity=critical` and
seeing few or no rows is expected, not a sign the classification is broken.
Tune the thresholds if your deployment's failure volume should escalate to
`critical` sooner.

The full type-by-severity mapping is enforced in code:
`EVENT_TYPE_SEVERITIES` in `shared/models/events.py` is the single source of
truth, checked by `tests/unit/shared/test_event_type_severities.py` against
every event type the platform defines.

## Metrics and traces

OpenTelemetry wiring (OTLP metrics/traces, the optional Prometheus exporter
and scrape annotations, collector sidecars) is covered in the
[chart docs](../../deploy/helm/README.md#metrics-exporter). The Prometheus
exporter itself is not Helm-specific: setting
`observability.metrics.exporter: prometheus` mounts `/metrics` on every
surface on any install shape — scrape it as **`/metrics/`** (with the
trailing slash; the bare path answers with a 307 redirect some scrapers
won't follow). Anonymous product telemetry is gated by `telemetry.enabled`:
off when the block is omitted, on in the shipped install examples — set it to
`false` to opt out. The OTel exporters default
to `otlp` targeting a local collector; without one, nothing is delivered
anywhere — set `observability.metrics.exporter: none` to silence the export
attempts.

With `observability.tracing.exporter: none` no span is recorded at all, so no
span is built, attributed or snapshotted on the request path. Trace ids still
flow: an inbound `traceparent` is honoured (a fresh trace id is minted when
there is none), outbound upstream requests carry `traceparent` and the
`jentic=` `tracestate` member, and execution records, events and log lines
keep their `trace_id`. Because this process records nothing, the outbound
`traceparent` always has the sampled flag unset (`-00`), even when the caller
sent `-01`; an upstream that follows its parent's flag will not sample those
calls.

With `otlp`, `observability.tracing.sample_ratio` (default `1.0`) caps the
fraction of traces recorded and exported. The cap also applies to a request
that arrives with a sampled `traceparent` (the CLI and MCP send one on every
call, and any caller can), so no caller can force full recording. The decision
is deterministic on the trace id, so services sharing a ratio keep the same
traces whole. A request whose `traceparent` is unsampled stays unsampled. A
sampled request that the ratio drops is forwarded upstream with the sampled
flag unset (`-00`), as with `exporter: none`. The
standard `OTEL_TRACES_SAMPLER` / `OTEL_TRACES_SAMPLER_ARG` variables replace
the ratio when set; a `tracing_sampler_env_overrides_sample_ratio` warning is
logged at startup if `sample_ratio` is not `1.0`. The SDK treats an
unrecognised `OTEL_TRACES_SAMPLER` value as `parentbased_always_on`, so a typo
means every trace is recorded.

Each request yields one inbound server span (no per-message ASGI
`http send`/`http receive` spans), one CLIENT span per outbound upstream call
(the broker's dispatch to the target API), and one span per SQL statement,
recorded by the SQLAlchemy instrumentation with the statement and
connection-pool context, plus a `connect` span per connection checkout.
Transaction control (COMMIT/ROLLBACK) and pool pre-ping round trips are not
traced; pre-ping time sits inside the `connect` span. To count those round
trips, use `make perf-dbcost` (per-call statements and transactions per DB
plane).

Exported spans never carry request material. Inbound and outbound HTTP
spans mask query-string values in the recorded URL and query attributes
(`http.url`, `url.full`, `http.target`, `url.query`), keeping parameter names,
path and route. Captured headers are limited to a safe-listed set of
structural headers, even when header capture is switched on through the
`OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_*` variables. When a span records
a failure, the export keeps the exception type (`exception.type`,
`error.type`), the status code and the traceback's frame locations that point
at real source files. The exception message, status description text and
source lines are replaced before export. To see the full message, use the structured logs, which
correlate with traces by `trace_id`.

A few instruments are worth alerting on by name:
`broker.streaming_execution.persist_failures` (an off-request execution record
was not written because of a database failure, a timeout or a shutdown cut-off —
the only signal that happened; `kind="streaming"` and
`kind="unmapped_failure"` separate streamed outcomes from buffered generic
failures, while `reason` separates `write_error` from `backlog_timeout`, no
slot within `broker.streaming_persist_acquire_timeout_s`, and `cancelled`, a
timeout or shutdown drain; the matching log lines are
`streaming_execution_persist_failed` / `streaming_execution_persist_abandoned`
or `unmapped_failure_persist_failed` / `unmapped_failure_persist_abandoned`,
whose `stage="writing"` means the record may still have landed),
`broker.streaming_execution.persist_pending` (persists of either `kind` waiting
for, or holding, one of the `broker.streaming_persist_max_concurrency` slots —
a steadily rising `state="waiting"` series means admin writes can't keep up;
these persists run after the response is complete or the client has
disconnected, and are not counted in `broker.admission.in_flight`),
`app.background_tasks` with `outcome` `failed`, `timed_out`, `cancelled` or
`rejected` (work handed off after a response — streaming execution records and
buffered generic-failure records — that failed its write or acquire wait, hit
its budget, or was cut off by a shutdown drain; in particular, an unmapped
failure whose slot wait times out has `kind="unmapped_failure_persist"` and
`outcome="failed"`),
`broker.admission.in_flight` (the number the `/ready` shedding threshold is
0.9 of), `broker.circuit.open_total`, `broker.retry.exhausted_total`,
`broker.deadline.exceeded_total`, `broker.rate_limited_total`, and
`audit.events`.

Request-latency histograms are exported with explicit bucket boundaries, by
default 1, 2, 5, 10, 15, 20, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000
and 30000 ms, so `histogram_quantile` p50/p99 resolve sub-25 ms latencies and
the tail reaches the default 30 s upstream timeout. Other histograms keep the
OpenTelemetry default buckets. The histograms that get these buckets, with
their Prometheus bucket series:

| Instrument | Unit | Prometheus series |
| ---------- | ---- | ----------------- |
| `http.server.duration` | ms (whole) | `http_server_duration_milliseconds_bucket` |
| `http.server.request.duration` | s | `http_server_request_duration_seconds_bucket` |
| `broker.execution.duration_ms` | ms (fractional) | `broker_execution_duration_ms_milliseconds_bucket` |

The inbound HTTP instrumentation emits `http.server.duration` by default,
`http.server.request.duration` under `OTEL_SEMCONV_STABILITY_OPT_IN=http`, and
both under `OTEL_SEMCONV_STABILITY_OPT_IN=http/dup` — each gets the buckets.
Each view matches on the instrument's unit as well as its name, so an
instrument with one of these names recorded in a different unit keeps the
default buckets.

Tune the boundaries with
[`observability.metrics.latency_buckets_ms`](../reference/config.md#observability)
(milliseconds, strictly increasing, all > 0, at most 64), or as a
comma-separated env var:

```yaml
observability:
  metrics:
    latency_buckets_ms: [1, 2, 5, 10, 25, 50, 100, 500, 1000, 5000, 30000]
```

```bash
JENTIC__OBSERVABILITY__METRICS__LATENCY_BUCKETS_MS=1,2,5,10,25,50,100,500,1000,5000,30000
```

The one list drives every latency histogram; the seconds-unit
`http.server.request.duration` uses it divided by 1000. Things to keep in mind
when changing it:

- **Keep it identical everywhere it is aggregated.** Dashboards sum buckets
  across instances (`sum by (le)`), so every replica and surface whose series
  are aggregated together must use the same list. While lists differ —
  including for the whole of a rolling deploy that changes it, or under a
  per-surface env override — `histogram_quantile` results are wrong.
- **Resolution differs per instrument.** The HTTP instrumentation records
  `http.server.duration` in whole milliseconds, so non-integer boundaries
  (such as `0.5`) only take effect on `http.server.request.duration` and
  `broker.execution.duration_ms`, which record fractional values.
- **Cardinality.** Each boundary adds one `_bucket` series per label set.
  `http.server.duration` is labelled by method, status, host, port, target
  and more; `broker.execution.duration_ms` by `operation`.
- **Cover the upstream timeout.** The default tail stops at 30000 ms, matching
  the default `broker.upstream_timeout_s`. If you raise that timeout, extend
  the list to match so slow calls don't all collapse into `+Inf`.

### Per-request stage timing (`Server-Timing`)

To see where one broker request spends its time without a profiler, set
`broker.server_timing: true` (`JENTIC__BROKER__SERVER_TIMING=true`). Execute
responses to authenticated callers then carry a W3C
[`Server-Timing`](https://www.w3.org/TR/server-timing/) header — durations in
milliseconds, fixed stage names only (never URLs, ids or secrets):

```text
Server-Timing: jentic-auth;dur=1.4, jentic-egress;dur=0.3, jentic-discover;dur=0.9, jentic-rules;dur=2.1, jentic-body;dur=0.1, jentic-cred;dur=3.0, jentic-upstream;dur=84.2, jentic-persist;dur=4.7, jentic-total;dur=97.6
```

Only the stages a request ran are listed. A stage that fails is still
reported, so a slow failure shows where the time went.

| Stage | Covers |
| ----- | ------ |
| `jentic-auth` | Token validation, the execute-permission check and the rate limit |
| `jentic-egress` | The egress allowlist check of the upstream URL, DNS resolution included — on entry, and again after credential injection when server variables rewrite the host |
| `jentic-discover` | Operation discovery, including `Jentic-Revision` pin resolution and any unregistered-URL handler |
| `jentic-rules` | Credential-binding derivation and permission-rule evaluation |
| `jentic-body` | Reading (and size-capping) the request body |
| `jentic-idempotency` | The `Idempotency-Key` claim and completion round-trips to shared state |
| `jentic-cred` | Credential resolution and injection |
| `jentic-upstream` | The upstream call (buffered: the whole exchange, retries and backoff included; streaming: until the upstream response headers arrive) |
| `jentic-persist` | The request's admin-database write: the execution record and lifecycle events (including the `FAILED` record written when the upstream call fails), the queued job of an async call, or the hold of an approval-gated call |
| `jentic-total` | From the broker's middleware stack admitting the request (inside admission control) to the response headers |

`jentic-total` minus the other stages is routing, response assembly and the
middleware itself. Time spent outside the broker's middleware stack (the
admission gate, the ASGI server) is not included.

`jentic-upstream` wraps the whole pipeline call, so on the buffered path it
is at least the `broker.execution.duration_ms` the runner records for the
same call: that metric is the final attempt's own round trip, while the stage
also covers earlier retry attempts, backoff and the circuit-breaker check.

On the streaming fast path the headers are sent before the body, and the
execution record is written after it, so `jentic-persist` is absent there.

**Namespacing and upstream timing.** Every broker name carries the `jentic-`
prefix, so the broker's entries can't be confused with an upstream's own
`total` or `db` metrics. If the upstream sent its own `Server-Timing`, it is
passed through and the broker's entries follow as a second header field. An
upstream entry that claims the `jentic-` prefix is dropped while the broker
emits its own field, so every `jentic-*` metric a client sees comes from the
broker. An idempotent replay doesn't call the upstream, so the stored
response is kept without its upstream `Server-Timing`. The replay's broker
field has no `jentic-upstream`.

**Who sees what.** Requests rejected before the caller is fully admitted carry
no broker timing at all: a `401`, a `403` for a missing execute permission, a
rate-limit `429`, a load-shed `503`. An error the broker raises after
admission but before calling the upstream lists the stages that ran **without
durations**, for example `jentic-auth, jentic-egress, jentic-discover,
jentic-total` on a `404 operation_not_found`. This covers a `404`, a rule-deny
`403`, a `409`, a `424` and a replayed upstream error. Those responses are
where an authenticated caller could compare server-side branches (an unknown
revision pin versus another caller's draft), and a server-measured duration
strips the network noise that otherwise hides the difference. Once the
upstream was called, the durations are reported in full: success, an upstream
error status, or a transport failure such as `504`. `jentic-upstream` includes
the circuit-breaker check, so a circuit-open `503` also carries durations even
though no upstream request was sent.

The flag is **off by default** and should stay off on deployments exposed to
callers you don't trust with it. On successful calls, per-stage latencies
still help fingerprint the deployment and can tell a cache hit from a
database read (for example in `jentic-auth` or `jentic-rules`).

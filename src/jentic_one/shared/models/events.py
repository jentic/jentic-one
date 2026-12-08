"""Event-related enums shared across modules."""

import platform
from enum import StrEnum

from jentic_one.shared.models.actors import Origin


class EventSeverity(StrEnum):
    """Severity level for platform events."""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


class EventType:
    """Namespaced event type constants."""

    IMPORT_COMPLETED = "import.completed"
    IMPORT_FAILED = "import.failed"
    EXECUTION_COMPLETED = "execution.completed"
    EXECUTION_FAILED = "execution.failed"
    EXECUTION_REPEATED_FAILURE = "execution.repeated_failure"
    CREDENTIAL_EXPIRING_SOON = "credential.expiring_soon"
    CREDENTIAL_EXPIRED = "credential.expired"
    #: A credential grant (an agent's binding) with the idle warning on will
    #: reach its idle limit within 48 hours; addressed to the agent's owner.
    CREDENTIAL_GRANT_IDLE_EXPIRING = "credential_grant.idle_expiring"
    #: A credential grant with the warning on will reach its end date within
    #: 48 hours; addressed to the agent's owner.
    CREDENTIAL_GRANT_EXPIRING = "credential_grant.expiring"
    #: An operator renewed a credential grant (``:renew`` or an approved
    #: ``grant_renewal`` hold): its end date moved out by its renewal period.
    #: Distinct from ``CREDENTIAL_BOUND_TO_AGENT`` so "a new binding" reactions
    #: do not fire on renewals.
    CREDENTIAL_GRANT_RENEWED = "credential_grant.renewed"
    #: An operator changed a credential grant's limits with PATCH (end date,
    #: idle limit, use count, renewal period or after-expiry behaviour).
    CREDENTIAL_GRANT_UPDATED = "credential_grant.updated"
    CREDENTIAL_ACCESSED = "credential.accessed"
    # A credential was created whose API scope covers no imported registry API
    # identity — the create succeeds (importing the API later is a legitimate
    # order of operations), but every execute through it would 403 with
    # ``no_toolkit_binding`` until the identity matches (#1020). Advisory,
    # warning severity; ``detail`` carries a nearest-identity hint when the
    # vendor has other imported APIs, and ``data`` the canonical scope, which an
    # import landing a covered identity uses to acknowledge (settle) the event.
    CREDENTIAL_UNMATCHED_API = "credential.unmatched_api"
    # The four ``access_request.*`` kinds were retired in theme 7 (the
    # access-request flow is gone). Stored event rows still carry those kind
    # strings — the events table is append-only history — so read paths
    # (``admin/web/routers/events.py``, the UI stream) must tolerate them;
    # only emission stopped.
    UPSTREAM_CIRCUIT_OPEN = "upstream.circuit_open"
    JOB_FAILED_PERMANENTLY = "job.failed_permanently"
    UNAUTHORIZED_ACCESS_ATTEMPT = "security.unauthorized_access_attempt"
    # A registered catalog/imported API's upstream spec changed (detected by the
    # update-notify sweep). Emitted with requires_action=True — the operator resolves
    # it by re-importing the upstream spec (one-click in the UI / `jentic catalog
    # outdated` in the CLI), which drops the API out of the outdated set. Deduped on
    # the observed spec digest so it fires once
    # per real change, not every sweep.
    CATALOG_UPDATE_AVAILABLE = "catalog.update_available"
    # A registered API's upstream spec changed AND that change collides with a
    # confirmed overlay's *base* (the overlay was materialized over an older base;
    # the upstream now differs from that base). Distinct from CATALOG_UPDATE_AVAILABLE
    # because the resolution differs: adopting the upstream would *supersede* the
    # operator's overlay, so this is an operator decision (re-import → auto-deprecate,
    # gated) rather than a routine "update available" nudge. Emitted by the Flow-3
    # sweep once per (digest, class) pair.
    CATALOG_UPDATE_CONFLICTS_OVERLAY = "catalog.update_conflicts_overlay"

    # An overlay's lifecycle changed in a way a human should see beyond the audit log
    # (L2/L3): today emitted when an authorized catalog re-import auto-deprecates a
    # live confirmed overlay (A4b). Carries the deprecating actor + reason so the
    # overlay author is attributed/notified and the UI can surface "deprecated by
    # re-import on <date>" rather than a silent status flip behind the audit log.
    # requires_action=False — it is a notification, not an inbox item.
    OVERLAY_DEPRECATED = "overlay.deprecated"

    # --- Product-telemetry event types (issue #446) ----------------------
    # These flow through emit_event (the single entry point) like any other
    # internal event; the ones present in TELEMETRY_EVENTS are also forwarded
    # to the anonymous product-telemetry sink when telemetry is enabled.
    INSTANCE_INITIALIZED = "instance.initialized"
    INSTANCE_BOOTED = "instance.booted"
    CREDENTIAL_STORED = "credential.stored"
    CREDENTIAL_CONNECTED = "credential.connected"
    CREDENTIAL_CONNECTION_FAILED = "credential.connection_failed"
    CREDENTIAL_REFRESH_FAILED = "credential.refresh_failed"
    CREDENTIAL_NOT_PROVISIONED = "credential.not_provisioned"
    CREDENTIAL_UNDECRYPTABLE = "credential.undecryptable"
    # The encryption backend refused an operation, so an operator must restore
    # access to a key (an IAM grant, or a disabled or deleted key). One event
    # per (backend, key label, purpose, surface, operation) per process per
    # window, not one per request; requires_action, owned by no user, so it
    # reaches org admins' Action Inbox. Distinct from CREDENTIAL_UNDECRYPTABLE,
    # whose fix is to re-add the credential.
    ENCRYPTION_ACCESS_DENIED = "encryption.access_denied"
    # Direct agent↔credential bindings (theme 5). The toolkit-binding twins
    # (``toolkit.*``, ``credential.*_toolkit``) were deleted with the toolkit
    # surface in Phase 6b — historical event rows keep their stored string
    # types (the read surface treats ``type`` as an opaque string).
    CREDENTIAL_BOUND_TO_AGENT = "credential.bound_to_agent"
    CREDENTIAL_UNBOUND_FROM_AGENT = "credential.unbound_from_agent"
    CREDENTIAL_PERMISSION_RULE_SET = "credential.permission_rule_set"
    AGENT_CREATED = "agent.created"
    AGENT_SELF_REGISTERED = "agent.self_registered"
    AGENT_REGISTRATION_APPROVED = "agent.registration_approved"
    AGENT_REGISTRATION_DENIED = "agent.registration_denied"
    PBAC_DENIED = "broker.pbac_denied"
    # Emitted when the broker denies an execute with 403
    # ``no_credential_binding`` AND no credential yet serves the requested API —
    # the operator must provision a credential before any binding can be
    # granted. The *pre-binding* signal, giving operators visibility into
    # agent-needed APIs. Distinct from ``CREDENTIAL_NOT_PROVISIONED`` (424,
    # fires when a bound credential is unresolvable at inject time).
    CREDENTIAL_BINDING_UNSERVED = "broker.credential_binding_unserved"
    # An agent opened a connect session asking its owner to approve a new
    # credential. Informational (requires_action=False): the open session is
    # the live signal — the attention inbox and the Agents page read it, and
    # the event row deep-links to its approval page. ``created_by`` is the
    # agent, so its owner sees the row under owner-scoped event reads.
    CONNECT_SESSION_CREATED = "connect_session.created"
    # An agent opened an edit session asking its owner to change one of its
    # credential bindings (rules, rule set, suspension). Informational like
    # ``CONNECT_SESSION_CREATED``: the open session is the live signal.
    CONNECT_SESSION_EDIT_REQUESTED = "connect_session.edit_requested"
    # The initiator amended an open session's ask (a new revision). The
    # reviewer re-reads the combined diff before approving.
    CONNECT_SESSION_AMENDED = "connect_session.amended"

    # --- Local-MCP transport events (issue #1177) -------------------------
    # Emitted once per MCP session UUID on the first authenticated request
    # that carries both the X-Jentic-Session-Id header and a `jentic-mcp/`
    # User-Agent (the UA — not the header — marks the session as MCP: plain
    # CLI calls carry the header too). The internal event's `data` holds the
    # full clientInfo name/version, the transport, and the session UUID (the
    # dedupe key); the telemetry wire carries at most the closed McpClient tag.
    MCP_SESSION_STARTED = "mcp.session_started"
    # Emitted when an MCP config entry is written for an agent runtime
    # (`jentic setup` / `jentic skill init`). Runtime rides as the closed
    # McpConfigRuntime tag. The emit path is landed separately (see the
    # lane-D plan): this constant + the tag enum land first.
    MCP_CONFIG_REGISTERED = "mcp.config_registered"

    # --- Interactive OAuth for MCP clients --------
    # Emitted by the anonymous DCR front door (POST /oauth-clients) when a new
    # client row lands in the registry. requires_action=True when the row lands
    # `pending` (an admin must approve/deny it); auto-approved rows (D9) emit
    # with requires_action=False. Internal-only: not on the telemetry allowlist.
    OAUTH_CLIENT_REGISTERED = "oauth_client.registered"
    # Emitted by the admin `:approve` verb (D7) — including re-approval of a
    # previously denied client. Internal-only, like OAUTH_CLIENT_REGISTERED.
    OAUTH_CLIENT_APPROVED = "oauth_client.approved"
    # Emitted by the admin `:deny` verb (D7) when a client is rejected — the
    # history record of the decision, mirroring OAUTH_CLIENT_APPROVED and
    # AGENT_REGISTRATION_DENIED. Internal-only, like OAUTH_CLIENT_REGISTERED.
    OAUTH_CLIENT_DENIED = "oauth_client.denied"
    # Emitted at consent-approve for a `consent_model='agent'` client: a
    # fresh `oauth_client_grants` row binds the client to one of the
    # consenting user's agents. Grant creation is deliberately LOUD (the
    # loud-attachment posture) — it surfaces as a user-visible
    # notification, not just an audit row. requires_action=False: consent WAS
    # the decision. Internal-only: not on the telemetry allowlist.
    OAUTH_GRANT_CREATED = "oauth_grant.created"
    # Emitted by grant `:revoke` — the per-grant kill switch. The
    # sweep of `oauth_grant_id`-stamped token rows rides in the same
    # transaction. Internal-only, like OAUTH_GRANT_CREATED.
    OAUTH_GRANT_REVOKED = "oauth_grant.revoked"

    # Emitted by the broker hold path when an execute request matches a
    # require-approval rule and the job is parked with HELD status.
    # requires_action=True — a reviewer must approve or deny.
    EXECUTION_APPROVAL_REQUESTED = "execution.approval_requested"

    # Emitted by the admin decide path when a reviewer approves or denies a
    # held execution. Settles the matching approval_requested prompt.
    EXECUTION_APPROVAL_DECIDED = "execution.approval_decided"

    # Emitted by the admin withdraw path when the agent that filed a hold
    # abandons it. Settles the matching approval_requested prompt.
    EXECUTION_APPROVAL_WITHDRAWN = "execution.approval_withdrawn"

    # Emitted by the worker's expiry sweep when a hold's approval window lapses
    # undecided and its job fails. Settles the matching approval_requested prompt.
    EXECUTION_APPROVAL_EXPIRED = "execution.approval_expired"

    # Emitted by the admin explain path when the agent that filed a pending
    # hold explains why it made the call. Tagged with the agent, so its owner
    # sees it; the text itself is read from the hold, never carried here.
    EXECUTION_APPROVAL_REASON_ADDED = "execution.approval_reason_added"

    ALL: frozenset[str] = frozenset(
        {
            IMPORT_COMPLETED,
            IMPORT_FAILED,
            EXECUTION_COMPLETED,
            EXECUTION_FAILED,
            EXECUTION_REPEATED_FAILURE,
            CREDENTIAL_EXPIRING_SOON,
            CREDENTIAL_EXPIRED,
            CREDENTIAL_GRANT_IDLE_EXPIRING,
            CREDENTIAL_GRANT_EXPIRING,
            CREDENTIAL_GRANT_RENEWED,
            CREDENTIAL_GRANT_UPDATED,
            CREDENTIAL_ACCESSED,
            CREDENTIAL_UNMATCHED_API,
            UPSTREAM_CIRCUIT_OPEN,
            JOB_FAILED_PERMANENTLY,
            UNAUTHORIZED_ACCESS_ATTEMPT,
            CATALOG_UPDATE_AVAILABLE,
            CATALOG_UPDATE_CONFLICTS_OVERLAY,
            OVERLAY_DEPRECATED,
            INSTANCE_INITIALIZED,
            INSTANCE_BOOTED,
            CREDENTIAL_STORED,
            CREDENTIAL_CONNECTED,
            CREDENTIAL_CONNECTION_FAILED,
            CREDENTIAL_REFRESH_FAILED,
            CREDENTIAL_NOT_PROVISIONED,
            CREDENTIAL_UNDECRYPTABLE,
            ENCRYPTION_ACCESS_DENIED,
            CREDENTIAL_BOUND_TO_AGENT,
            CREDENTIAL_UNBOUND_FROM_AGENT,
            CREDENTIAL_PERMISSION_RULE_SET,
            AGENT_CREATED,
            AGENT_SELF_REGISTERED,
            AGENT_REGISTRATION_APPROVED,
            AGENT_REGISTRATION_DENIED,
            PBAC_DENIED,
            CREDENTIAL_BINDING_UNSERVED,
            CONNECT_SESSION_CREATED,
            CONNECT_SESSION_EDIT_REQUESTED,
            CONNECT_SESSION_AMENDED,
            MCP_SESSION_STARTED,
            MCP_CONFIG_REGISTERED,
            OAUTH_CLIENT_REGISTERED,
            OAUTH_CLIENT_APPROVED,
            OAUTH_CLIENT_DENIED,
            OAUTH_GRANT_CREATED,
            OAUTH_GRANT_REVOKED,
            EXECUTION_APPROVAL_REQUESTED,
            EXECUTION_APPROVAL_DECIDED,
            EXECUTION_APPROVAL_WITHDRAWN,
            EXECUTION_APPROVAL_EXPIRED,
            EXECUTION_APPROVAL_REASON_ADDED,
        }
    )


class ErrorSource(StrEnum):
    """Closed-enum tag splitting *where* a failure originated.

    Attached to failure events (``broker_execution_failed``,
    ``credential_refresh_failed``) — a fixed, anonymous classifier, never a
    free-form error string.
    """

    AUTH_JENTIC = "auth_jentic"
    AUTH_THIRDPARTY = "auth_thirdparty"
    # Granular third-party rejections, split by upstream status so the funnel can
    # tell a credential rejection (401) apart from a permission/business denial
    # (403) — both mean "the auth the user configured was rejected upstream", but
    # at different precision (401 is RFC-tight; 403 mixes auth + authorization).
    AUTH_THIRDPARTY_UNAUTHORIZED = "auth_thirdparty_unauthorized"
    AUTH_THIRDPARTY_FORBIDDEN = "auth_thirdparty_forbidden"
    # Reserved for distinguishing catalog versus imported upstream provenance on
    # execution failures; production failure paths do not attach them because
    # execution context does not carry spec provenance.
    UPSTREAM_CATALOG = "upstream_catalog"
    UPSTREAM_IMPORTED = "upstream_imported"


#: Upstream auth-rejection status → third-party ``auth_failure`` tag. 401 is an
#: RFC-tight authentication rejection; 403 mixes auth + authorization (kept as a
#: distinct, lower-precision tag so the funnel can separate them downstream).
_THIRDPARTY_AUTH_TAGS: dict[int, ErrorSource] = {
    401: ErrorSource.AUTH_THIRDPARTY_UNAUTHORIZED,
    403: ErrorSource.AUTH_THIRDPARTY_FORBIDDEN,
}


def thirdparty_auth_error_tag(
    http_status: int | None, api_vendor: str | None
) -> ErrorSource | None:
    """Return the third-party auth ``ErrorSource`` tag for an upstream 401/403.

    Returns ``None`` when ``api_vendor`` is unset (a vendorless call has no
    credential path to reject) or ``http_status`` is not 401/403.
    """
    if http_status is None or not api_vendor:
        return None
    return _THIRDPARTY_AUTH_TAGS.get(http_status)


class SpecSource(StrEnum):
    """Closed-enum tag for spec provenance on ``IMPORT_COMPLETED``.

    ``EVENT_TAGS`` validation accepts this vocabulary, while worker completion
    emission does not supply it because catalog-versus-local provenance is not
    threaded into the job result.
    """

    CATALOG = "catalog"
    LOCAL = "local"


class ImportFailReason(StrEnum):
    """Closed-enum tag for import failure phase on ``IMPORT_FAILED``.

    ``EVENT_TAGS`` validation accepts this vocabulary, while terminal-job
    emission does not supply it because the emit path lacks a typed
    validation-versus-fetch distinction.
    """

    VALIDATION = "validation"
    FETCH = "fetch"


class HostOs(StrEnum):
    """Closed-enum tag naming the host OS family, sent once per boot.

    Attached only to ``instance_booted`` — the lifecycle event emitted on every
    startup — so the OS rides on one request per boot under the same opaque
    instance id, and on no other event. Per-boot (rather than once-ever)
    matches how comparable products report environment facts (n8n's "Instance
    started", GitLab's Service Ping, Grafana's usage report) and lets the
    dimension self-heal: a lost request or a config moved to another machine
    is corrected on the next boot.

    Detection order matters because the recommended install runs the backend in
    Docker, where ``platform.system()`` reports the *container's* kernel
    (always Linux), not the operator's machine. The onboarding CLI runs on the
    host, so it stamps ``telemetry.host_os`` (from Go's ``runtime.GOOS``) into
    the generated config; ``resolve`` prefers that and only falls back to
    runtime detection for hand-rolled configs. Anything unrecognised collapses
    to ``OTHER``, so no free-form platform string can reach the wire.
    """

    LINUX = "linux"
    DARWIN = "darwin"
    WINDOWS = "windows"
    OTHER = "other"

    @classmethod
    def current(cls) -> "HostOs":
        """Classify the running platform into the closed set."""
        system = platform.system().lower()
        try:
            return cls(system)
        except ValueError:
            return cls.OTHER

    @classmethod
    def resolve(cls, configured: str | None) -> "HostOs":
        """Prefer the install-time config value, else detect at runtime.

        ``configured`` is the raw ``telemetry.host_os`` string; surrounding
        whitespace is forgiven (a quoted hand-edit like ``" darwin "``), but a
        value outside the closed set degrades to OTHER rather than falling back
        to runtime detection — a stamped-but-garbled value must not silently
        become the container's OS.
        """
        if configured is None or not configured.strip():
            return cls.current()
        try:
            return cls(configured.strip().lower())
        except ValueError:
            return cls.OTHER


class McpClient(StrEnum):
    """Closed-enum tag naming the MCP client runtime behind a session.

    Attached only to ``mcp_session_started``. Classified from the clientInfo
    name the MCP server relays in its User-Agent
    (``jentic-mcp/<version> (<client>/<clientversion>)``) — the raw string
    never reaches the telemetry wire: anything outside the closed set (or an
    absent clientInfo — it is a SHOULD in the MCP spec) collapses to ``OTHER``.
    The full name/version still lands in the internal event's ``data`` for the
    UI (two-plane pattern).
    """

    CLAUDE = "claude"
    CURSOR = "cursor"
    CODEX = "codex"
    OTHER = "other"

    @classmethod
    def from_client_name(cls, name: str | None) -> "McpClient":
        """Classify a raw clientInfo name into the closed set.

        Substring matching (lowercased) so vendor variants ("Claude Desktop",
        "claude-code", "Cursor IDE") map to their family without an ever-growing
        alias table; unknowns collapse to ``OTHER``.
        """
        if not name:
            return cls.OTHER
        lowered = name.strip().lower()
        for member in (cls.CLAUDE, cls.CURSOR, cls.CODEX):
            if member.value in lowered:
                return member
        return cls.OTHER


class McpConfigRuntime(StrEnum):
    """Closed-enum tag naming the agent runtime an MCP config entry targets.

    Attached only to ``mcp_config_registered`` — one event per runtime whose
    config file/entry ``jentic setup``/``jentic skill init`` writes. A closed
    set (never the raw runtime string) so the config-written → first-session →
    first-execute funnel stays property-free on the wire.
    """

    CLAUDE_DESKTOP = "claude_desktop"
    CLAUDE_CODE = "claude_code"
    CURSOR = "cursor"
    CODEX = "codex"
    OTHER = "other"


#: Union of every closed-enum tag type. A tag on the wire is always a member of
#: one of these — there is deliberately no free-form variant.
EventTag = (
    ErrorSource | SpecSource | ImportFailReason | HostOs | Origin | McpClient | McpConfigRuntime
)


#: Which closed-enum tag types each event may carry. ``emit_event`` validates
#: supplied tags against this map: a tag whose type is not in the event's tuple
#: is dropped (with a logged warning) and the event still emits. An event absent
#: from this map accepts no tags. Values are tuples so an event can carry tags
#: from more than one closed enum (e.g. ``EXECUTION_FAILED`` splits by both
#: error source and request origin); ``isinstance`` accepts the tuple directly.
EVENT_TAGS: dict[str, tuple[type[StrEnum], ...]] = {
    EventType.EXECUTION_COMPLETED: (Origin,),
    EventType.EXECUTION_FAILED: (ErrorSource, Origin),
    EventType.CREDENTIAL_REFRESH_FAILED: (ErrorSource,),
    EventType.IMPORT_COMPLETED: (SpecSource,),
    EventType.IMPORT_FAILED: (ImportFailReason,),
    EventType.INSTANCE_BOOTED: (HostOs,),
    EventType.MCP_SESSION_STARTED: (McpClient,),
    EventType.MCP_CONFIG_REGISTERED: (McpConfigRuntime,),
}


#: Which :class:`EventSeverity` values are legitimate for each event type — the
#: single source of truth for "is this classification principled?" (issue #907).
#: Audited against every ``emit_event``/``emit_event_best_effort`` call site as of
#: this map's authoring; a rough qualitative read of the four tiers:
#:
#: - ``INFO``     — routine/expected: a lifecycle step happened as intended.
#: - ``WARNING``  — needs attention soon; nothing has failed *yet* (an advisory,
#:   a denial, a token approaching expiry).
#: - ``ERROR``    — one thing failed.
#: - ``CRITICAL`` — a failure *pattern* crossed an operator-configured threshold,
#:   not a single instance. Deliberately reserved to ``EXECUTION_REPEATED_FAILURE``
#:   past ``execution_repeated_failure_critical_threshold`` (see
#:   ``SecurityConfig`` and ``shared/events/repeated_failure.py``) — CRITICAL is
#:   rare *by design*; an operator filtering on it seeing few/no rows is not a
#:   sign the classification is broken. See ``docs/operations/monitoring.md``
#:   for the operator-facing version of this table.
#:
#: Most types map to exactly one fixed severity; ``EXECUTION_REPEATED_FAILURE`` is
#: the only escalating type. A type absent from this map is a bug —
#: ``test_every_event_type_has_a_severity_entry`` in
#: ``tests/unit/shared/test_event_type_severities.py`` enforces 1:1 coverage with
#: ``EventType.ALL``, and ``test_critical_is_reserved_to_repeated_failure`` guards
#: the CRITICAL boundary specifically, so a future emitter can't silently widen it.
EVENT_TYPE_SEVERITIES: dict[str, frozenset[EventSeverity]] = {
    # --- INFO: routine / expected lifecycle notifications -----------------
    EventType.IMPORT_COMPLETED: frozenset({EventSeverity.INFO}),
    EventType.EXECUTION_COMPLETED: frozenset({EventSeverity.INFO}),
    EventType.CREDENTIAL_ACCESSED: frozenset({EventSeverity.INFO}),
    EventType.CATALOG_UPDATE_AVAILABLE: frozenset({EventSeverity.INFO}),
    EventType.CATALOG_UPDATE_CONFLICTS_OVERLAY: frozenset({EventSeverity.INFO}),
    EventType.OVERLAY_DEPRECATED: frozenset({EventSeverity.INFO}),
    EventType.INSTANCE_INITIALIZED: frozenset({EventSeverity.INFO}),
    EventType.INSTANCE_BOOTED: frozenset({EventSeverity.INFO}),
    EventType.CREDENTIAL_STORED: frozenset({EventSeverity.INFO}),
    EventType.CREDENTIAL_CONNECTED: frozenset({EventSeverity.INFO}),
    # A product-telemetry funnel event, not an operator alert — INFO tracks a
    # funnel step here, not incident severity (see connect_service.py).
    EventType.CREDENTIAL_CONNECTION_FAILED: frozenset({EventSeverity.INFO}),
    EventType.CREDENTIAL_BOUND_TO_AGENT: frozenset({EventSeverity.INFO}),
    EventType.CREDENTIAL_GRANT_RENEWED: frozenset({EventSeverity.INFO}),
    EventType.CREDENTIAL_GRANT_UPDATED: frozenset({EventSeverity.INFO}),
    EventType.CREDENTIAL_UNBOUND_FROM_AGENT: frozenset({EventSeverity.INFO}),
    EventType.CREDENTIAL_PERMISSION_RULE_SET: frozenset({EventSeverity.INFO}),
    EventType.AGENT_CREATED: frozenset({EventSeverity.INFO}),
    EventType.AGENT_SELF_REGISTERED: frozenset({EventSeverity.INFO}),
    EventType.AGENT_REGISTRATION_APPROVED: frozenset({EventSeverity.INFO}),
    EventType.AGENT_REGISTRATION_DENIED: frozenset({EventSeverity.INFO}),
    EventType.MCP_SESSION_STARTED: frozenset({EventSeverity.INFO}),
    EventType.MCP_CONFIG_REGISTERED: frozenset({EventSeverity.INFO}),
    EventType.OAUTH_CLIENT_REGISTERED: frozenset({EventSeverity.INFO}),
    EventType.OAUTH_CLIENT_APPROVED: frozenset({EventSeverity.INFO}),
    EventType.OAUTH_CLIENT_DENIED: frozenset({EventSeverity.INFO}),
    EventType.OAUTH_GRANT_CREATED: frozenset({EventSeverity.INFO}),
    EventType.OAUTH_GRANT_REVOKED: frozenset({EventSeverity.INFO}),
    EventType.EXECUTION_APPROVAL_DECIDED: frozenset({EventSeverity.INFO}),
    EventType.EXECUTION_APPROVAL_WITHDRAWN: frozenset({EventSeverity.INFO}),
    EventType.EXECUTION_APPROVAL_EXPIRED: frozenset({EventSeverity.INFO}),
    EventType.EXECUTION_APPROVAL_REASON_ADDED: frozenset({EventSeverity.INFO}),
    EventType.CONNECT_SESSION_CREATED: frozenset({EventSeverity.INFO}),
    EventType.CONNECT_SESSION_EDIT_REQUESTED: frozenset({EventSeverity.INFO}),
    EventType.CONNECT_SESSION_AMENDED: frozenset({EventSeverity.INFO}),
    # --- WARNING: needs attention soon; nothing has failed yet ------------
    EventType.EXECUTION_APPROVAL_REQUESTED: frozenset({EventSeverity.WARNING}),
    EventType.UPSTREAM_CIRCUIT_OPEN: frozenset({EventSeverity.WARNING}),
    EventType.UNAUTHORIZED_ACCESS_ATTEMPT: frozenset({EventSeverity.WARNING}),
    EventType.CREDENTIAL_BINDING_UNSERVED: frozenset({EventSeverity.WARNING}),
    EventType.PBAC_DENIED: frozenset({EventSeverity.WARNING}),
    EventType.CREDENTIAL_UNDECRYPTABLE: frozenset({EventSeverity.WARNING}),
    EventType.CREDENTIAL_NOT_PROVISIONED: frozenset({EventSeverity.WARNING}),
    EventType.CREDENTIAL_REFRESH_FAILED: frozenset({EventSeverity.WARNING}),
    EventType.CREDENTIAL_EXPIRING_SOON: frozenset({EventSeverity.WARNING}),
    # A credential was created whose API scope matched no imported API (#1020) —
    # advisory, not a failure; see the EventType docstring.
    EventType.CREDENTIAL_UNMATCHED_API: frozenset({EventSeverity.WARNING}),
    # --- ERROR: one thing failed -------------------------------------------
    EventType.EXECUTION_FAILED: frozenset({EventSeverity.ERROR}),
    EventType.IMPORT_FAILED: frozenset({EventSeverity.ERROR}),
    EventType.JOB_FAILED_PERMANENTLY: frozenset({EventSeverity.ERROR}),
    EventType.CREDENTIAL_EXPIRED: frozenset({EventSeverity.ERROR}),
    EventType.CREDENTIAL_GRANT_IDLE_EXPIRING: frozenset({EventSeverity.WARNING}),
    EventType.CREDENTIAL_GRANT_EXPIRING: frozenset({EventSeverity.WARNING}),
    EventType.ENCRYPTION_ACCESS_DENIED: frozenset({EventSeverity.ERROR}),
    # --- ERROR escalating to CRITICAL: a failure PATTERN, not one instance -
    EventType.EXECUTION_REPEATED_FAILURE: frozenset({EventSeverity.ERROR, EventSeverity.CRITICAL}),
}

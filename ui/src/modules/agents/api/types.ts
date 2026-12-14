/**
 * Agents module — UI-facing types & adapters.
 *
 * The domain vocabulary is the backend's `Actor*` enums (formalized on `main`,
 * `shared/models/actors.py`): the status/verb unions below mirror those values
 * verbatim. The web response schema still serializes attribution as
 * `registered_by`/`approved_by`/`denied_by` (NOT yet `actor_id`/`actor_type`),
 * so we adapt the served `AgentResponse` into a neutral entity envelope
 * here. When the web schema is regenerated to
 * `actor_id`/`actor_type`, only these adapters change — hooks/views are
 * unaffected.
 */
import type { AgentResponse, PermissionRuleReadSchema, PermissionTestResponse } from '@/shared/api';
import { STATUS_DOT, toActorStatus, type ActorStatus } from '@/shared/ui';

// The actor status vocabulary lives in `shared/ui` so every module renders an
// actor status identically (siblings can't import each other). The pieces the
// agents views read are re-exported through `@/modules/agents/api`.
export { STATUS_DOT, toActorStatus };
export type { ActorStatus };

/** Mirrors `ActorVerb` (approve|deny|disable|enable). Archive is a DELETE, not a verb. */
export type ActorVerb = 'approve' | 'deny' | 'disable' | 'enable';

/**
 * Allowed inline lifecycle actions per status — the single source of truth the
 * roster/detail use to decide which buttons to render. Matches the backend state
 * machine (`agent_service.py`): pending→approve/deny, active→disable,
 * disabled→enable. `archive` is allowed from any non-archived status (the
 * backend only rejects archiving an already-archived actor), so pending and
 * rejected actors can be cleaned up too. `archived` is terminal.
 */
export type AgentAction = ActorVerb | 'archive';

export const ACTIONS_FOR_STATUS: Record<ActorStatus, AgentAction[]> = {
	pending: ['approve', 'deny', 'archive'],
	active: ['disable', 'archive'],
	disabled: ['enable', 'archive'],
	rejected: ['archive'],
	archived: [],
};

/** Human label per lifecycle action — shared across roster + detail surfaces. */
export const ACTION_LABEL: Record<AgentAction, string> = {
	approve: 'Approve',
	deny: 'Deny',
	disable: 'Disable',
	enable: 'Enable',
	archive: 'Archive',
};

/**
 * Button variant per lifecycle action — one source of truth so the destructive
 * emphasis is identical on every surface that offers the action.
 */
export const ACTION_VARIANT: Record<AgentAction, 'primary' | 'secondary' | 'danger' | 'outline'> = {
	approve: 'primary',
	enable: 'primary',
	// Tonal beside Approve: the deny reason dialog carries the destructive red.
	deny: 'secondary',
	disable: 'danger',
	archive: 'secondary',
};

/** Neutral attribution shape — insulates views from the served field names. */
export interface Attribution {
	registeredBy: string | null;
	approvedBy: string | null;
	deniedBy: string | null;
}

/** UI envelope for an agent. */
export interface AgentEntity {
	id: string;
	name: string;
	description: string | null;
	status: ActorStatus;
	ownerId: string | null;
	parentAgentId: string | null;
	denialReason: string | null;
	createdAt: string;
	approvedAt: string | null;
	attribution: Attribution;
	hasApiKey: boolean;
}

export function agentToEntity(r: AgentResponse): AgentEntity {
	return {
		id: r.id,
		name: r.name,
		description: r.description ?? null,
		status: toActorStatus(r.status),
		ownerId: r.owner_id ?? null,
		parentAgentId: r.parent_agent_id ?? null,
		denialReason: r.denial_reason ?? null,
		createdAt: r.created_at,
		approvedAt: r.approved_at ?? null,
		attribution: {
			registeredBy: r.registered_by ?? null,
			approvedBy: r.approved_by ?? null,
			deniedBy: r.denied_by ?? null,
		},
		hasApiKey: r.has_api_key ?? false,
	};
}

// ---------------------------------------------------------------------------
// Direct agent↔credential bindings (theme 5 phase 5a — the direct path).
//
// These shapes mirror the phase-1 web contract (`CredentialBindingResponse`,
// `CredentialBindRequest`, the `/credentials/{cid}/agents/{aid}/permissions`
// rule surface) adapted into the module's camelCase entity envelopes.
// ---------------------------------------------------------------------------

/** One API a bound credential serves (`ServedApiRef`): name/version may be
 * null — the "covers all names/versions" wildcard (#775). */
export interface ServedApiEntity {
	vendor: string;
	name: string | null;
	version: string | null;
}

/** One direct agent↔credential binding (`GET /agents/{id}/credentials`). */
export interface CredentialBindingEntity {
	id: string;
	credentialId: string;
	/** The credential's human name (control-DB enrichment; null when the
	 * credential row is unreachable — the UI falls back to the id). */
	name: string | null;
	/** True when the binding is soft-suspended (reversible cut-off): the row
	 * and its rules survive, but the broker excludes it until resumed. */
	suspended: boolean;
	/** Why the binding is suspended: null for a manual pause, `api_deleted`
	 * when the API its credential serves was deleted. */
	suspendedReason: string | null;
	/** Shared rule set this binding points at; null = inline rules apply. While
	 * set, the set's rules are the binding's effective policy and its inline
	 * rules are dormant (the broker and `permissions:test` evaluate the set). */
	ruleSetId: string | null;
	boundAt: string;
	/** When the binding stops authorizing calls; null when it never expires
	 * (absent reads the same). Independent of `suspended`: renewing restores an
	 * expired binding, and never resumes a suspended one. */
	expiresAt?: string | null;
	/** `expiresAt` had passed when the server answered. */
	expired?: boolean;
	/** Which limit ended it (`end_date`, `idle`), per the server; null while it holds. */
	expiredReason?: string | null;
	/** Idle limit in seconds; null without one. */
	maxIdlePeriod?: number | null;
	/** When the idle limit ends it if unused; null without one. */
	idleExpiresAt?: string | null;
	/** Whether the owner is warned before it ends (its end date or idle limit). */
	idleWarning?: boolean;
	/** What a call through it gets once it has ended: `hold` or `refuse`. */
	afterExpiry?: string | null;
	/** How many calls it allows (1 is single use), and how many are left; null without a count. */
	maxQuota?: number | null;
	quotaRemaining?: number | null;
	/** When it was granted or last renewed (restarts the idle clock). */
	renewedAt?: string | null;
	/** When the agent last attempted a call through this credential (the idle
	 * clock's stamp, refused and failed attempts included); null when it never
	 * has. Absent when the server doesn't report it. Not a record of calls: that
	 * is {@link lastUsedByApi}. */
	lastAttemptedUseAt?: string | null;
	/** When a call to each API was last recorded through the credential, most recent first. */
	lastUsedByApi?: ApiLastUseEntity[];
	serves: ServedApiEntity[];
}

/** When the agent last called one API through a bound credential. */
export interface ApiLastUseEntity {
	vendor: string;
	name: string | null;
	version?: string | null;
	lastUsedAt: string;
}

/** A stored permission rule on a direct binding (includes system fields). */
export type BindingPermissionRule = PermissionRuleReadSchema;

/** A shared permission rule set (`GET /permission-rule-sets/{id}`), as read by a
 * binding that points at it. */
export interface BindingRuleSetEntity {
	id: string;
	name: string;
	description: string | null;
	/** Created by an org admin: attachable by anyone who may write a binding's
	 * rules, editable only by an org admin. */
	curated: boolean;
	/** How many agent-credential bindings point at this set. */
	bindingCount: number;
	/** The set's ordered, first-match-wins rules. */
	rules: BindingPermissionRule[];
}

/** Broker dry-run verdict from the direct-binding `:test` — NO vendor
 * pooling, so `rule_index` always points into this binding's own rule list. */
export type BindingPermissionTestResult = PermissionTestResponse;

/** Write shape for a permission rule (allow/deny + methods/path/operations) —
 * the same shared editor input type every rule-authoring surface uses. */
export type { PermissionRuleInput } from '@/shared/ui';

/** Result of generating an API key — the plaintext shown once. */
export interface ApiKeyResult {
	key: string;
}

/** API key metadata — retrievable even after revocation. */
export interface ApiKeyInfoEntity {
	id: string;
	status: 'active' | 'revoked';
	createdAt: string;
	rotatedAt: string | null;
	createdBy: string | null;
}

/** A single event in the API key audit trail. */
export interface ApiKeyHistoryEntry {
	id: string;
	action: string;
	reason: string | null;
	actorId: string | null;
	occurredAt: string;
}

/**
 * A platform permission from the catalogue (`GET /permissions`). These are the
 * vocabulary that actor `permissions` draw from — distinct from the OAuth2
 * provider scopes the credentials picker uses. `grantableByCaller` is false for
 * permissions the current operator lacks the authority to grant.
 */
export interface PermissionCatalogEntry {
	name: string;
	description: string;
	implies: string[];
	grantableByCaller: boolean;
}

// ---------------------------------------------------------------------------
// MCP transport visibility (local-MCP 2-E2, #1188).
//
// MCP is a TRANSPORT of an existing agent, not a new entity — nothing new in
// the data model. These shapes are read straight off existing surfaces: the
// `mcp.session_started` internal event's `data` (`GET /events`) and the
// MCP-origin execution records (`GET /executions?origin=mcp`).
// ---------------------------------------------------------------------------

/**
 * One MCP session recorded for an agent — a projection of the
 * `mcp.session_started` internal event. `transport` is what the emitter knew
 * (`stdio` today; `http` when the mounted `/mcp` app lands) and renders
 * verbatim so a future value degrades gracefully. `clientName`/`clientVersion`
 * come from the relayed MCP clientInfo and are null when the client didn't
 * send it (a SHOULD in the MCP spec) — "client unknown", not an error.
 */
export interface McpSessionEntity {
	eventId: string;
	sessionId: string | null;
	transport: string | null;
	clientName: string | null;
	clientVersion: string | null;
	startedAt: string;
}

/** "claude-desktop 1.5.2" (or "unknown client") — one label rule everywhere. */
export function mcpClientLabel(s: {
	clientName: string | null;
	clientVersion: string | null;
}): string {
	if (!s.clientName) return 'unknown client';
	return s.clientVersion ? `${s.clientName} ${s.clientVersion}` : s.clientName;
}

/**
 * The backend's self-described identity (`GET /instance`) — which install a
 * pasted MCP snippet will talk to. `baseUrl`/`host` are '' when the operator
 * never configured a canonical base URL; callers fall back to the browser's
 * origin (the URL the operator is looking at IS an address of this instance).
 */
export interface InstanceIdentityEntity {
	/** 'local' | 'remote' — operator-declared locality hint. */
	backend: string;
	baseUrl: string;
	host: string;
	/**
	 * Whether the instance serves the daemon-native Streamable HTTP `/mcp`
	 * endpoint (`server.mcp.enabled`) — gates the config card's HTTP
	 * variant so the UI never advertises a transport that 404s.
	 */
	mcpEnabled: boolean;
	/**
	 * The broker (data plane) base URL the backend advertises
	 * (`server.mcp.broker_url` via `GET /instance`, #1249). Null when the
	 * backend cannot honestly report one — older backends predate the field,
	 * and a remote install whose configured broker is loopback withholds it —
	 * in which case the register snippet keeps its `<broker-url>` placeholder
	 * and the "ask your operator" help text.
	 */
	brokerUrl: string | null;
}

// ---------------------------------------------------------------------------
// OAuth consent grants — the Permissions sheet's "Connected
// clients" card: which OAuth clients hold a live consent→agent grant.
// ---------------------------------------------------------------------------

/**
 * One consent→agent grant (`GET /agents/{id}/oauth-grants`). `userId` is the
 * CONSENTING user, surfaced deliberately: after an agent ownership transfer
 * the grant stays with the original consenter (gap G10), so the panel must
 * show who holds it, not assume the current owner does. `canRevoke` is the
 * server-computed revoke capability for the CALLER — the revoke predicate
 * (consenting user or write-set admin) deliberately diverges from the list
 * predicate (agent's current owner or read-set admin), so a viewer may see a
 * grant they cannot revoke; the card disables the button instead of offering
 * an action that would 403.
 */
export interface OAuthGrantEntity {
	id: string;
	oauthClientId: string;
	clientName: string | null;
	clientOrigin: string | null;
	userId: string;
	agentId: string;
	/**
	 * Lifecycle state of the bound agent (#1345): a grant on a non-active
	 * agent stays `active` but is DORMANT — no token resolves until the agent
	 * is enabled again. Null when the API omitted the annotation.
	 */
	agentStatus: string | null;
	scopes: string[];
	status: string;
	createdAt: string;
	revokedAt: string | null;
	lastUsedAt: string | null;
	canRevoke: boolean;
}

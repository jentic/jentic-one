/**
 * Agents MSW handlers + in-memory store.
 *
 * Mirrors the agent / dynamic-registration surface the module
 * consumes, with a mutable store so lifecycle transitions are observable across
 * calls (approve a pending agent → a later GET shows it active). Shapes match
 * the generated response models; the state machine + response codes mirror what
 * the real backend returns (verified on :8000):
 *
 *   :approve / :deny           → 200 + the updated row
 *   :disable / :enable / DELETE → 204 no body
 *   :deny with empty reason    → 422
 *   invalid transition         → 409
 *
 * Also serves the platform permission catalogue (`GET /permissions`) and the
 * per-actor permission grants (`GET/PUT .../permissions`, #615). The catalogue mirrors the
 * backend's `ALL_PERMISSIONS`. Saving rejects a malformed permission (422) and, like
 * the backend's agent permission ceiling, a *newly added* permission the catalogue marks
 * `grantable_by_caller: false` (403 `agent_permission_not_grantable`). See
 * {@link validatePermissions}.
 *
 * Registered additively in src/mocks/handlers.ts.
 */
import { http, HttpResponse } from 'msw';
import {
	isoDurationOrNull,
	isoDurationSeconds,
	SERVICE_ACCOUNT_SUCCESSOR_REGISTRAR,
} from '@/shared/lib';
import { CredentialType, type Credential } from '@/shared/credentials/api';
import {
	findMockCredential,
	seedMockAgentConnectSession,
	seedMockCredentials,
} from '@/shared/credentials/mocks/handlers';
import type { EditConnectionBody, EditRuleView } from '@/shared/credentials/api/vendors-types';
import { DEFAULT_AGENT_PERMISSIONS } from '@/modules/agents/lib/requestedPermissions';

type Status = 'pending' | 'active' | 'rejected' | 'disabled' | 'archived';

interface AgentRow {
	id: string;
	name: string;
	description: string | null;
	owner_id: string | null;
	registered_by: string;
	parent_agent_id: string | null;
	approved_by: string | null;
	status: Status;
	denial_reason: string | null;
	denied_by: string | null;
	created_at: string;
	approved_at: string | null;
	has_api_key: boolean;
	_apiKeyRevoked?: boolean;
	/**
	 * The current key is the digest the theme-8 service-account migration
	 * copied onto this successor — no rotate/revoke audit row exists for it.
	 */
	_migratedKey?: boolean;
	/**
	 * Mirrors `agent_credentials.rotated_at`: set when a generate or revoke
	 * touches an EXISTING credential row. A first-ever generate inserts the
	 * row, so it stays null.
	 */
	_keyRotatedAt?: string;
}

const ADMIN = 'usr_000000000000000000000admin';
const now = (offsetMin = 0) => new Date(Date.now() + offsetMin * 60_000).toISOString();

function seedAgent(over: Partial<AgentRow> & Pick<AgentRow, 'id' | 'name' | 'status'>): AgentRow {
	return {
		description: null,
		owner_id: null,
		registered_by: 'self',
		parent_agent_id: null,
		approved_by: null,
		denial_reason: null,
		denied_by: null,
		created_at: now(-60),
		approved_at: null,
		has_api_key: false,
		...over,
	};
}

/** Mutable per-session store. Reset between tests via `resetAgentsStore()`. */
let agents: AgentRow[] = [];
/** Per-agent granted permissions, keyed by agent id. */
let actorPermissions: Record<string, string[]> = {};

/** One consent→agent OAuth grant (`GET /agents/{id}/oauth-grants`, §4.8). */
interface OAuthGrantRow {
	id: string;
	oauth_client_id: string;
	client_name: string | null;
	client_origin: string | null;
	user_id: string;
	agent_id: string;
	/** Lifecycle state of the bound agent (#1345) — non-active means dormant. */
	agent_status: string;
	scopes: string[];
	status: 'active' | 'revoked';
	created_at: string;
	revoked_at: string | null;
	last_used_at: string | null;
	/** Per-item revoke capability for the CALLER (G10 list/revoke divergence). */
	can_revoke: boolean;
}

/** Consent→agent grants, mutated by the `:revoke` kill switch. */
let oauthGrants: OAuthGrantRow[] = [];

// ---------------------------------------------------------------------------
// Direct agent↔credential bindings (theme 5 phase 5a).
//
// One store backs BOTH sides of the surface: the agent-side list/bind/
// suspend/resume (`/agents/{id}/credentials…`) and the credential-side
// reads (`/credentials/{cid}/agents…` + per-binding permissions), so a
// mutation through either is observable from the other — exactly like the
// real backend's single bindings table.
// ---------------------------------------------------------------------------

/** One permission rule as stored/returned (PermissionRuleReadSchema shape). */
type BindingRule = {
	effect: 'allow' | 'deny' | 'require-approval';
	match_mode?: 'regex' | 'prefix' | 'exact';
	methods?: string[] | null;
	operations?: string[] | null;
	path?: string | null;
	_comment?: string | null;
	_system?: boolean;
};

/**
 * Mirror the backend rule schema's guards: a condition-less allow is a 422, and
 * an invalid regex path is a 422.
 */
function ruleSchemaError(rules: readonly BindingRule[]): Response | null {
	for (const rule of rules) {
		const conditionless =
			!rule.methods?.length &&
			!(typeof rule.path === 'string' && rule.path.trim()) &&
			!rule.operations?.length;
		if (rule.effect !== 'deny' && conditionless) {
			return HttpResponse.json(
				{ detail: `A condition-less ${rule.effect} rule is not permitted.` },
				{ status: 422 },
			);
		}
		if (rule.path && (rule.match_mode ?? 'regex') === 'regex') {
			try {
				new RegExp(rule.path);
			} catch {
				return HttpResponse.json(
					{ detail: `Invalid path regex: ${rule.path}` },
					{ status: 422 },
				);
			}
		}
	}
	return null;
}

/** Replace a binding's operator rules; its system rules survive untouched. */
function replaceOperatorRules(row: CredentialBindingRow, rules: readonly BindingRule[]): void {
	const systemRules = row.permissions.filter((r) => r._system);
	row.permissions = [...rules.map((r) => ({ ...r, _system: false })), ...systemRules];
}

/** One binding row (CredentialBindingResponse shape + its rule list). */
interface CredentialBindingRow {
	id: string;
	agent_id: string;
	credential_id: string;
	name: string | null;
	suspended: boolean;
	rule_set_id: string | null;
	bound_at: string;
	/** When the binding stops authorizing calls; null = never. */
	expires_at?: string | null;
	/** What `:renew` grants, in seconds; null = a renewal cannot extend the end date. */
	renewal_period?: number | null;
	/** Idle limit in seconds; null = none. */
	max_idle_period?: number | null;
	/** Whether the owner is warned before it ends (its end date or idle limit). */
	idle_warning?: boolean;
	/** What a call gets once it has ended: `hold` (the default) or `refuse`. */
	after_expiry?: 'hold' | 'refuse';
	/** Use count (1 = single use) and the uses left; null = unlimited. */
	max_quota?: number | null;
	quota_remaining?: number | null;
	/** When it was granted or last renewed (restarts the idle clock). */
	renewed_at?: string | null;
	/** When the agent last attempted a call through the credential; null = never. */
	last_attempted_use_at: string | null;
	/** Per-API last use; derived from `last_attempted_use_at` and `serves` when absent. */
	last_used_by_api?: Array<{
		api_vendor: string;
		api_name: string | null;
		api_version?: string | null;
		last_used_at: string;
	}>;
	serves: Array<{ api_vendor: string; api_name?: string | null; api_version?: string | null }>;
	permissions: BindingRule[];
	/** The credential's granted OAuth scopes; null (the default) for a non-OAuth one. */
	granted_scopes?: string[] | null;
	/** The vendor's scopes an edit can pick from; null when its client has no catalog. */
	scope_catalog?: Array<{
		name: string;
		classification: 'read' | 'write' | 'admin';
		description: string;
	}> | null;
}

let credentialBindings: CredentialBindingRow[] = [];

function seedBinding(
	over: Partial<CredentialBindingRow> & Pick<CredentialBindingRow, 'agent_id' | 'credential_id'>,
): CredentialBindingRow {
	return {
		id: `acb_${over.agent_id}_${over.credential_id}`,
		name: null,
		suspended: false,
		rule_set_id: null,
		bound_at: now(-30),
		// What a renewal grants: a seeded binding can be renewed unless a test clears this.
		renewal_period: 30 * 86_400,
		last_attempted_use_at: null,
		serves: [],
		permissions: [],
		...over,
	};
}

/** Test-only: append extra binding rows. Resets with `resetAgentsStore()`. */
export function seedCredentialBindings(
	rows: Array<
		Partial<CredentialBindingRow> & Pick<CredentialBindingRow, 'agent_id' | 'credential_id'>
	>,
): void {
	for (const over of rows) credentialBindings.push(seedBinding(over));
}

/** Set or clear a seeded binding's end date (tests: an expiring or expired binding). */
export function setCredentialBindingExpiry(
	agentId: string,
	credentialId: string,
	expiresAt: string | null,
): void {
	const row = credentialBindings.find(
		(b) => b.agent_id === agentId && b.credential_id === credentialId,
	);
	if (!row) throw new Error(`No seeded binding for ${agentId} × ${credentialId}`);
	row.expires_at = expiresAt;
}

/**
 * Re-grant an ended binding as approving a renewal hold does: the policy it
 * carries replaces the binding's (a limit left out sets none, except the end
 * date, which runs again for as long as it was granted for), the idle clock
 * restarts and the uses are restored. A binding that isn't seeded is left alone.
 */
export function regrantCredentialBinding(
	agentId: string,
	credentialId: string,
	renewal: {
		expires_at?: string | null;
		max_idle_period?: string | null;
		idle_warning?: boolean;
		max_quota?: number | null;
		after_expiry?: 'hold' | 'refuse' | null;
	},
): void {
	const row = credentialBindings.find(
		(b) => b.agent_id === agentId && b.credential_id === credentialId,
	);
	if (!row) return;
	// As the binding's renew endpoint reads it: each field sent is set, each left out kept.
	if ('expires_at' in renewal) row.expires_at = renewal.expires_at ?? null;
	if ('max_idle_period' in renewal) {
		row.max_idle_period = isoDurationSeconds(renewal.max_idle_period ?? null);
	}
	if (renewal.idle_warning != null) row.idle_warning = renewal.idle_warning;
	if ('max_quota' in renewal) row.max_quota = renewal.max_quota ?? null;
	if (renewal.after_expiry) row.after_expiry = renewal.after_expiry;
	row.quota_remaining = row.max_quota;
	row.renewed_at = now();
}

/** Test-only: replace one seeded binding's rules. */
export function setBindingPermissions(
	agentId: string,
	credentialId: string,
	rules: BindingRule[],
): void {
	const row = credentialBindings.find(
		(b) => b.agent_id === agentId && b.credential_id === credentialId,
	);
	if (row) row.permissions = rules;
}

/** One shared permission rule set (`RuleSetResponse` minus `binding_count`,
 * which is derived from the binding store on read). */
interface RuleSetRow {
	rule_set_id: string;
	name: string;
	description: string | null;
	curated: boolean;
	created_by: string | null;
	created_at: string;
	rules: BindingRule[];
}

let ruleSets: RuleSetRow[] = [];

/** Test-only: add shared rule sets a binding's `rule_set_id` can point at.
 * Resets with `resetAgentsStore()`. */
export function seedPermissionRuleSets(
	rows: Array<Partial<RuleSetRow> & Pick<RuleSetRow, 'rule_set_id' | 'name'>>,
): void {
	for (const over of rows) {
		ruleSets.push({
			description: null,
			curated: false,
			created_by: null,
			created_at: now(-60),
			rules: [],
			...over,
		});
	}
}

/**
 * The caller the binding-rule write gate judges. The default mock user is an org
 * admin; a test sets a non-admin to exercise the owner-or-admin refusal. Resets
 * with `resetAgentsStore()`.
 */
let bindingWriteCaller: { id: string; admin: boolean } = { id: '', admin: true };

/** Test-only: who `PUT`/`DELETE …/rule-set` treat as the caller. */
export function setBindingWriteCaller(caller: { id: string; admin: boolean }): void {
	bindingWriteCaller = caller;
}

/** RFC 9457 body, as the control surface's problem-details handler emits it. */
function problemJson(status: number, type: string, detail: string) {
	return HttpResponse.json(
		{ type, title: type, status, detail, instance: null },
		{ status, headers: { 'Content-Type': 'application/problem+json' } },
	);
}

/**
 * The backend's write gate for a binding's rules and rule-set pointer
 * (`_require_visible_binding(for_write=True)`): an org admin, or the
 * credential's creator. Anyone else gets the same 404 as a missing credential.
 */
function bindingWriteRefusal(credentialId: string) {
	if (bindingWriteCaller.admin) return null;
	const credential = findMockCredential(credentialId);
	if (credential?.created_by != null && credential.created_by === bindingWriteCaller.id) {
		return null;
	}
	return problemJson(404, 'credential_not_found', `Credential ${credentialId} not found.`);
}

/**
 * Wire projection of a binding row (strips the mock-internal rule list): a
 * binding as `GET /agents/{id}/credentials` returns it. The backend enriches
 * every binding from its credential: the credential's name, and exactly ONE
 * served entry — the credential's own stored scope (a wildcard axis is null).
 * The UI fans that one entry out to a tile per covered API. A row whose
 * credential isn't in the store keeps its seeded `serves`.
 */
function bindingJson(row: CredentialBindingRow) {
	const { permissions: _permissions, ...wire } = row;
	// A row seeded with nothing served is the unenriched shape a surface that
	// can't reach the control DB returns; it stays as seeded.
	const credential = row.serves.length > 0 ? findMockCredential(row.credential_id) : undefined;
	const enriched = credential
		? {
				...wire,
				name: credential.name,
				serves: [
					{
						api_vendor: credential.api.vendor,
						api_name: credential.api.name || null,
						api_version: credential.api.version || null,
					},
				],
			}
		: wire;
	// Unless the row seeds its own, one per-API entry per served API, all at the
	// binding's last use.
	const last_used_by_api =
		row.last_used_by_api ??
		(row.last_attempted_use_at
			? row.serves.map((s) => ({
					api_vendor: s.api_vendor,
					api_name: s.api_name ?? null,
					api_version: s.api_version,
					last_used_at: row.last_attempted_use_at,
				}))
			: []);
	return { ...enriched, ...bindingExpiryJson(row), last_used_by_api };
}

/** A binding's end date and whether it has passed, as every binding read reports them. */
function bindingExpiryJson(row: CredentialBindingRow): {
	expires_at: string | null;
	expired: boolean;
	expired_reason: 'end_date' | 'idle' | 'uses' | null;
	renewal_period: string | null;
	max_idle_period: string | null;
	idle_expires_at: string | null;
	renewed_at: string | null;
	idle_warning: boolean;
	after_expiry: 'hold' | 'refuse';
	max_quota: number | null;
	quota_remaining: number | null;
} {
	const expiresAt = row.expires_at ?? null;
	const limit = row.max_idle_period ?? null;
	// The idle clock: the later of the last use and the last grant or renewal.
	const start = Math.max(
		...[row.last_attempted_use_at, row.renewed_at ?? row.bound_at]
			.filter((t): t is string => Boolean(t))
			.map((t) => Date.parse(t)),
	);
	const idleEnd = limit != null && Number.isFinite(start) ? start + limit * 1000 : null;
	const now = Date.now();
	const endedByDate = expiresAt != null && Date.parse(expiresAt) <= now;
	const endedByIdle = idleEnd != null && idleEnd <= now;
	const maxQuota = row.max_quota ?? null;
	const usedUp = maxQuota != null && (row.quota_remaining ?? 0) <= 0;
	return {
		expires_at: expiresAt,
		expired: endedByDate || endedByIdle || usedUp,
		expired_reason:
			usedUp && !endedByDate && !endedByIdle
				? 'uses'
				: endedByIdle
					? endedByDate && Date.parse(expiresAt!) < idleEnd!
						? 'end_date'
						: 'idle'
					: endedByDate
						? 'end_date'
						: null,
		renewal_period: isoDurationOrNull(row.renewal_period ?? null),
		max_idle_period: isoDurationOrNull(limit),
		idle_expires_at: idleEnd != null ? new Date(idleEnd).toISOString() : null,
		renewed_at: row.renewed_at ?? null,
		idle_warning: row.idle_warning ?? false,
		after_expiry: row.after_expiry ?? 'hold',
		max_quota: maxQuota,
		quota_remaining: maxQuota != null ? (row.quota_remaining ?? 0) : null,
	};
}

/** `GET /agents/credentials:policy`: the org's grant limits (none, as in open source). */
const NO_MOCK_GRANT_LIMITS = {
	expires_in: { default: null, max: null },
	idle_period: { default: null, max: null },
	single_use_by_default: false,
};
let mockGrantLimits: typeof NO_MOCK_GRANT_LIMITS | Record<string, unknown> = NO_MOCK_GRANT_LIMITS;

/** Set the org's grant limits the mock reports; `null` restores none. */
export function setMockGrantLimits(limits: Record<string, unknown> | null): void {
	mockGrantLimits = limits ? { ...NO_MOCK_GRANT_LIMITS, ...limits } : NO_MOCK_GRANT_LIMITS;
}

const IDLE_WARNING_WINDOW_MS = 48 * 3_600_000;
const IDLE_WARNING_MIN_S = 4 * 86_400;

/**
 * `GET /agents/credentials:ending-soon`: bindings with the warning on, still
 * holding, whose end date (granted for 4 days or more) or idle deadline (an
 * idle limit of 4 days or more) falls in the next 48 hours — the nearer as
 * `ends_at` / `ending` — soonest first.
 */
function bindingsEndingSoon(): unknown[] {
	const now = Date.now();
	const inWindow = (at: number): boolean => at > now && at <= now + IDLE_WARNING_WINDOW_MS;
	return credentialBindings
		.filter((row) => row.idle_warning && !row.suspended)
		.flatMap((row) => {
			const policy = bindingExpiryJson(row);
			if (policy.expired) return [];
			const due: { at: number; ending: 'end_date' | 'idle' }[] = [];
			if ((row.max_idle_period ?? 0) >= IDLE_WARNING_MIN_S && policy.idle_expires_at) {
				const at = Date.parse(policy.idle_expires_at);
				if (inWindow(at)) due.push({ at, ending: 'idle' });
			}
			if (policy.expires_at) {
				const at = Date.parse(policy.expires_at);
				const granted = Date.parse(row.renewed_at ?? row.bound_at);
				if (inWindow(at) && at - granted >= IDLE_WARNING_MIN_S * 1000)
					due.push({ at, ending: 'end_date' });
			}
			if (due.length === 0) return [];
			const soonest = due.reduce((a, b) => (b.at < a.at ? b : a));
			return [{ row, soonest }];
		})
		.sort((a, b) => a.soonest.at - b.soonest.at)
		.map(({ row, soonest }) => ({
			...bindingJson(row),
			agent_name: agents.find((a) => a.id === row.agent_id)?.name ?? row.agent_id,
			ends_at: new Date(soonest.at).toISOString(),
			ending: soonest.ending,
		}));
}

/** The 422 a binding write gets for an end date that is not in the future. */
function pastExpiryError(expiresAt: unknown): Response | null {
	if (expiresAt == null) return null;
	const ms = typeof expiresAt === 'string' ? Date.parse(expiresAt) : NaN;
	if (!Number.isNaN(ms) && ms > Date.now()) return null;
	return HttpResponse.json(
		{ detail: [{ loc: ['body', 'expires_at'], msg: 'expires_at must be in the future' }] },
		{ status: 422 },
	);
}

/**
 * The platform permission catalogue (`GET /permissions`).
 *
 * Mirrors the backend's `ALL_PERMISSIONS` (src/jentic_one/admin/core/
 * permissions.py) verbatim — same permission strings, descriptions, and
 * `implies` edges — so dev/tests exercise the real vocabulary, not invented ones.
 *
 * `org:admin` and `agents:write` are marked `grantable_by_caller: false` to
 * reproduce the common real case (a non-admin operator: the agent permission ceiling
 * never lets a non-admin grant either, even when held) and exercise the
 * editor's disabled-row gating; the backend additionally *hides* `org:admin`
 * from non-admins, but we keep it visible-but-disabled here so the gating path
 * is observable in dev. Every other entry is grantable, matching an operator
 * who holds those permissions.
 */
const PERMISSION_CATALOGUE: ReadonlyArray<{
	name: string;
	description: string;
	implies: string[];
	grantable_by_caller: boolean;
}> = [
	{
		name: 'org:admin',
		description: 'Full organisation administrator access',
		implies: [
			'agents:read',
			'agents:write',
			'apis:read',
			'audit:read',
			'capabilities:execute',
			'capabilities:read',
			'credentials:read',
			'credentials:write',
			'events:read',
			'events:write',
			'executions:read',
			'jobs:read',
			'jobs:write',
			'users:read',
			'users:write',
		],
		grantable_by_caller: false,
	},
	{
		name: 'capabilities:execute',
		description: 'Execute capabilities via the broker',
		implies: ['apis:read', 'capabilities:read', 'executions:read'],
		grantable_by_caller: true,
	},
	{
		name: 'capabilities:read',
		description: 'Read capability metadata',
		implies: [],
		grantable_by_caller: true,
	},
	{
		name: 'users:write',
		description: 'Create, update, and disable users',
		implies: ['users:read'],
		grantable_by_caller: true,
	},
	{
		name: 'users:read',
		description: 'Read user profiles and permissions',
		implies: [],
		grantable_by_caller: true,
	},
	{
		name: 'jobs:write',
		description: 'Cancel and manage async jobs',
		implies: ['jobs:read'],
		grantable_by_caller: true,
	},
	{
		name: 'jobs:read',
		description: 'Read job status and results',
		implies: [],
		grantable_by_caller: true,
	},
	{
		name: 'events:write',
		description: 'Manage platform events',
		implies: ['events:read'],
		grantable_by_caller: true,
	},
	{
		name: 'events:read',
		description: 'Read platform events',
		implies: [],
		grantable_by_caller: true,
	},
	{
		name: 'credentials:write',
		description: 'Create, update, and delete credentials',
		implies: ['credentials:read'],
		grantable_by_caller: true,
	},
	{
		name: 'credentials:read',
		description: 'Read credential metadata',
		implies: [],
		grantable_by_caller: true,
	},
	{
		name: 'apis:read',
		description: 'Read API definitions and metadata',
		implies: [],
		grantable_by_caller: true,
	},
	{
		name: 'executions:read',
		description: 'Read execution records',
		implies: [],
		grantable_by_caller: true,
	},
	{
		name: 'audit:read',
		description: 'Read audit log entries',
		implies: [],
		grantable_by_caller: true,
	},
	{
		name: 'agents:write',
		description: 'Create, update, and delete agents',
		implies: ['agents:read'],
		grantable_by_caller: false,
	},
	{
		name: 'agents:read',
		description: 'Read agent configuration and status',
		implies: [],
		grantable_by_caller: true,
	},
	{
		name: 'owner:resources:read',
		description: "Read resources owned by the agent's creator (umbrella)",
		implies: ['owner:agents:read', 'owner:credentials:read'],
		grantable_by_caller: true,
	},
	{
		name: 'owner:credentials:read',
		description: "Read credentials owned by the agent's creator",
		implies: [],
		grantable_by_caller: true,
	},
	{
		name: 'owner:agents:read',
		description: "Read agents owned by the agent's creator",
		implies: [],
		grantable_by_caller: true,
	},
	{
		name: 'catalog:import',
		description: 'Import an API from the public catalog into the local registry',
		implies: ['apis:read'],
		grantable_by_caller: true,
	},
	{
		name: 'credentials:connect',
		description:
			'Start and poll an integration connect session (agent-driven SSO). Cannot read tokens or manage other credentials.',
		implies: [],
		grantable_by_caller: true,
	},
];

/**
 * Append extra agents to the seeded fleet (call after `resetAgentsStore`).
 * Lets specs exercise states the default seed doesn't carry — e.g. an
 * archived agent, which has no UI path to create quickly.
 */
export function seedExtraAgents(
	rows: Array<Partial<AgentRow> & Pick<AgentRow, 'id' | 'name' | 'status'>>,
): void {
	agents.push(...rows.map(seedAgent));
}

/** Mocked dev / e2e: a fresh org with no agents (the Agents page's first run). */
export function clearAgentsStore(): void {
	agents = [];
}

/**
 * Mocked dev / e2e: what a `jentic register` leaves behind — a pending,
 * self-registered agent, registered just now.
 */
export function selfRegisterAgent(
	name: string,
	over: Partial<Omit<AgentRow, 'id' | 'name' | 'status'>> = {},
): string {
	const id = genId('agnt');
	agents.push(seedAgent({ id, name, status: 'pending', created_at: now(0), ...over }));
	return id;
}

/** The other admin a spec's out-of-band decision is attributed to. */
export const OTHER_ADMIN = 'usr_00000000000000000000other';

/**
 * Specs: another admin's decision on a pending agent — the bell, a second
 * browser — made in the store, with no request from the page under test.
 * Approval grants the default permissions, as `:approve` does.
 */
export function decideAgentElsewhere(id: string, decision: 'approve' | 'deny'): void {
	const row = agents.find((a) => a.id === id);
	if (row?.status !== 'pending') return;
	if (decision === 'approve') {
		row.status = 'active';
		row.approved_by = OTHER_ADMIN;
		row.approved_at = now();
		if ((actorPermissions[row.id] ?? []).length === 0)
			actorPermissions[row.id] = [...DEFAULT_AGENT_PERMISSIONS];
	} else {
		row.status = 'rejected';
		row.denied_by = OTHER_ADMIN;
	}
}

/**
 * Mocked dev only, opt-in (the dev seed, plus `localStorage['agents.devBigFleet'] = '1'`):
 * grow the seed to a 38-agent fleet with the near-identical names a real one
 * grows (`my-agent-34` / `my-agent-34-staging`, `support-triage` /
 * `support-triage-eu`), so the strip's overflow, linkage and initials can be
 * reviewed by hand. Opt-in so the default dev fleet stays small.
 */
export function installDevBigFleet(): void {
	const NAMES = [
		'docs-indexer',
		'my-agent-1',
		'my-agent-2',
		'my-agent-3',
		'lead-enricher',
		'churn-watcher',
		'my-agent-12',
		'oncall-pager',
		'my-agent-21',
		'contract-reader',
		'my-agent-34',
		'my-agent-35',
		'vendor-onboarder',
		'my-agent-34-staging',
		'support-triage',
		'metrics-digest',
		'support-triage-eu',
		'backlog-groomer',
		'refund-handler',
		'release-notes',
		'renewal-nudger',
		'compliance-check',
		'my-agent-7',
		'status-reporter',
		'hiring-screener',
		'data-janitor',
		'my-agent-old',
		'price-monitor',
		'feedback-router',
		'security-scout',
		'deploy-guardian',
		'research-bot-v2',
	];
	NAMES.forEach((name, i) => {
		const id = `agnt_fleet_${String(i).padStart(2, '0')}`;
		if (agents.some((a) => a.id === id)) return;
		const archived = name === 'my-agent-old';
		agents.push(
			seedAgent({
				id,
				name,
				status: archived ? 'archived' : 'active',
				approved_by: ADMIN,
				approved_at: now(-300 - i * 7),
				created_at: now(-300 - i * 7),
				has_api_key: !archived,
			}),
		);
	});
}

/** Mocked e2e/dev hooks for the agents store (aggregated in `mocks/handlers`). */
export const agentsE2eHooks = {
	clearAgentsStore,
	selfRegisterAgent,
};

export function resetAgentsStore(): void {
	ruleSets = [];
	bindingWriteCaller = { id: '', admin: true };
	agents = [
		// Distinct registration times so the pending-approval banner's
		// "longest waiting" pick is observable: the backend serves
		// `created_at DESC`, so `inbox-triage-bot` (oldest) is the LAST row.
		seedAgent({
			id: 'agnt_pending_1',
			name: 'inbox-triage-bot',
			status: 'pending',
			created_at: now(-47),
		}),
		seedAgent({
			id: 'agnt_pending_2',
			name: 'release-notes-bot',
			status: 'pending',
			created_at: now(-12),
		}),
		seedAgent({
			id: 'agnt_active_1',
			name: 'support-agent',
			description: 'Handles support tickets end to end.',
			status: 'active',
			approved_by: ADMIN,
			approved_at: now(-30),
		}),
		seedAgent({
			id: 'agnt_disabled_1',
			name: 'legacy-scraper',
			status: 'disabled',
			approved_by: ADMIN,
			approved_at: now(-120),
		}),
		seedAgent({
			id: 'agnt_rejected_1',
			name: 'spammy-bot',
			status: 'rejected',
			denial_reason: 'Unverified publisher.',
			denied_by: ADMIN,
		}),
	];
	actorPermissions = {
		// Seed realistic grants so the Permissions card renders chips out of the
		// box. `agnt_active_1` carries an approximation of the backend's
		// DEFAULT_AGENT_PERMISSIONS (including `owner:resources:read`, a
		// catalogue-backed permission that renders as a normal editable chip).
		// `legacy:orphaned:read` is a deliberately synthetic permission that is NOT
		// in the catalogue, so it exercises the editor's "preserved permissions not
		// editable here" path (a granted permission absent from /permissions
		// survives a save untouched and is not counted in the picker total).
		agnt_active_1: [
			'capabilities:execute',
			'apis:read',
			'executions:read',
			'owner:resources:read',
			'legacy:orphaned:read',
		],
	};
	// OAuth consent grants (§4.8): `agnt_active_1` has one live connected
	// client plus revoked history; the consenting user_id deliberately differs
	// from ADMIN on the revoked row so the G10 "who consented" column is
	// observable. Other actors have none (exercises the empty state).
	oauthGrants = [
		{
			id: 'ocg_active_1',
			oauth_client_id: 'oc_cursor_ide',
			client_name: 'Cursor',
			client_origin: 'http://localhost:33418',
			user_id: 'usr_admin_1',
			agent_id: 'agnt_active_1',
			agent_status: 'active',
			scopes: ['apis:read', 'capabilities:execute'],
			status: 'active',
			created_at: now(-45),
			revoked_at: null,
			last_used_at: now(-5),
			can_revoke: true,
		},
		{
			id: 'ocg_revoked_1',
			oauth_client_id: 'oc_old_tool',
			client_name: 'Old Integration',
			client_origin: 'https://old.example.com',
			user_id: 'usr_departed_owner',
			agent_id: 'agnt_active_1',
			agent_status: 'active',
			scopes: ['apis:read'],
			status: 'revoked',
			created_at: now(-600),
			revoked_at: now(-300),
			last_used_at: null,
			can_revoke: false,
		},
	];
	// Direct credential bindings: agnt_active_1 carries one healthy binding (with a
	// rule) and one suspended, rule-less one, so dev shows the resume affordance and
	// the zero-rules warning out of the box. The vendors are split on purpose —
	// `github` resolves against the `/apis` fixture, `slack.com` matches nothing.
	credentialBindings = [
		seedBinding({
			agent_id: 'agnt_active_1',
			credential_id: 'cred_slack_1',
			name: 'Slack bot token',
			last_attempted_use_at: now(-12),
			// Execution records name the resolved API, never the wildcard.
			last_used_by_api: [
				{
					api_vendor: 'slack.com',
					api_name: 'web-api',
					api_version: '1.0.0',
					last_used_at: now(-12),
				},
			],
			serves: [{ api_vendor: 'slack.com', api_name: null, api_version: null }],
			permissions: [
				{ effect: 'allow', match_mode: 'prefix', methods: ['POST'], path: '/chat.' },
			],
		}),
		seedBinding({
			agent_id: 'agnt_active_1',
			credential_id: 'cred_github_1',
			name: 'GitHub PAT',
			suspended: true,
			// Idle for weeks: the kind of access the "last used" view surfaces.
			last_attempted_use_at: now(-60 * 24 * 23),
			last_used_by_api: [
				{
					api_vendor: 'github',
					api_name: 'github-api',
					api_version: '1.0.0',
					last_used_at: now(-60 * 24 * 23),
				},
			],
			serves: [{ api_vendor: 'github', api_name: null, api_version: null }],
		}),
	];
}

/**
 * Add a theme-8 service-account successor: an active agent stamped with the
 * migration's `registered_by`, still holding the migrated key digest.
 * Opt-in (not in the default seed) so fleet counts elsewhere stay put.
 */
export function seedServiceAccountSuccessor(): AgentRow {
	const row = seedAgent({
		id: 'agnt_successor_1',
		name: 'service-account:sva_active_1',
		description:
			"Successor of service account 'metrics-exporter' (sva_active_1) — theme-8 Phase 1",
		status: 'active',
		owner_id: ADMIN,
		registered_by: SERVICE_ACCOUNT_SUCCESSOR_REGISTRAR,
		has_api_key: true,
		_migratedKey: true,
	});
	agents.push(row);
	return row;
}

/**
 * MOCKED-DEV ONLY (never the test seed): a fleet agent carrying ~12 real-shaped
 * bindings, so the "Can call" list⇄cards toggle and the dense cards grid have a
 * busy agent to review by hand on `VITE_ENABLE_MSW=1 npm run dev`. Shapes match
 * the backend exactly (credentials via the credentials store, bindings via the
 * same binding rows), so nothing here is special-cased by the app — the tiles
 * are composed from the same reads as any other agent.
 *
 * It covers the states the cards grid must render: a many-rule Ready binding
 * (GitHub, 7 rules), a Blocked one (Stripe, no rules), a multi-credential API
 * (two Slack accounts), a paused binding (Zendesk), a sign-in-needed one (Zoom),
 * and several APIs that are/aren't imported into the workspace registry.
 *
 * Added as a NEW agent so the default `agnt_active_1` fixture (which existing
 * tests assert against) is untouched. Call once, before the worker starts.
 */
export function installDevFleet(): void {
	const FLEET_ID = 'agnt_fleet_ops';
	if (agents.some((a) => a.id === FLEET_ID)) return;
	agents.push(
		seedAgent({
			id: FLEET_ID,
			name: 'fleet-ops-agent',
			description: 'Runs the day-to-day integrations across the stack.',
			status: 'active',
			approved_by: ADMIN,
			approved_at: now(-200),
			created_at: now(-200),
			has_api_key: true,
		}),
	);
	actorPermissions[FLEET_ID] = [...DEFAULT_AGENT_PERMISSIONS];

	const staticCred = {
		provider: 'static',
		active: true,
		provider_account_ref: null,
		updated_at: null,
	} as const;
	// Credentials the fleet binds that aren't in the default vault seed. The
	// others (GitHub, Slack, Stripe, BigCo, NYT, Sheets, Zoom, AWS, Zendesk)
	// already exist in `devCredentialsSeed`.
	const fleetCredentials: Credential[] = [
		{
			...staticCred,
			credential_id: 'cred_slack_2',
			name: 'Slack notify token',
			type: CredentialType.BEARER_TOKEN,
			api: { vendor: 'slack.com', name: 'web-api', version: '1.0.0' },
			catalog_api_id: 'slack.com',
			details: { hint: '••••xoxb2' },
			created_at: now(-150),
		},
		{
			...staticCred,
			credential_id: 'cred_ks_1',
			name: 'Kitchen Sink key',
			type: CredentialType.API_KEY,
			api: { vendor: 'showcase', name: 'kitchen-sink', version: '1.0.0' },
			details: { location: 'header', field_name: 'X-Api-Key', hint: '••••ksnk' },
			created_at: now(-140),
		},
		{
			...staticCred,
			credential_id: 'cred_stripe_connect',
			name: 'Stripe Connect platform key',
			type: CredentialType.BEARER_TOKEN,
			api: { vendor: 'stripe', name: 'connect', version: '2024-01-01' },
			details: { hint: '••••cnct' },
			created_at: now(-130),
		},
	];
	seedMockCredentials(fleetCredentials);

	// One allow + a few extra rules — the summary counts non-system rules, and a
	// Ready tile needs at least one allow.
	const allow = (path: string): BindingRule => ({
		effect: 'allow',
		match_mode: 'prefix',
		methods: ['GET', 'POST'],
		path,
	});
	const deny = (path: string): BindingRule => ({
		effect: 'deny',
		match_mode: 'prefix',
		methods: ['DELETE'],
		path,
	});

	const bind = (
		over: Partial<CredentialBindingRow> &
			Pick<CredentialBindingRow, 'credential_id' | 'serves'>,
	) => credentialBindings.push(seedBinding({ agent_id: FLEET_ID, bound_at: now(-120), ...over }));

	// 1 — GitHub: seven rules, Ready.
	bind({
		credential_id: 'cred_github_1',
		name: 'GitHub PAT',
		serves: [{ api_vendor: 'github', api_name: null, api_version: null }],
		permissions: [
			allow('/repos'),
			allow('/issues'),
			allow('/pulls'),
			allow('/user'),
			allow('/orgs'),
			deny('/repos/{owner}/{repo}'),
			deny('/admin'),
		],
	});
	// 2 — Slack (account one): Ready.
	bind({
		credential_id: 'cred_slack_1',
		name: 'Slack bot token',
		serves: [{ api_vendor: 'slack.com', api_name: null, api_version: null }],
		permissions: [allow('/chat.'), allow('/conversations.')],
	});
	// 3 — Slack (account two): same API → a two-credential tile.
	bind({
		credential_id: 'cred_slack_2',
		name: 'Slack notify token',
		serves: [{ api_vendor: 'slack.com', api_name: null, api_version: null }],
		permissions: [allow('/chat.postMessage')],
	});
	// 4 — Stripe: no rules → Blocked.
	bind({
		credential_id: 'cred_stripe_1',
		name: 'Stripe live key',
		serves: [{ api_vendor: 'stripe', api_name: 'stripe-api', api_version: null }],
		permissions: [],
	});
	// 5 — BigCo: Ready.
	bind({
		credential_id: 'cred_bigco_1',
		name: 'BigCo reporting service account',
		serves: [{ api_vendor: 'bigco', api_name: 'big-api', api_version: null }],
		permissions: [allow('/reports'), allow('/exports')],
	});
	// 6 — Kitchen Sink showcase API: Ready.
	bind({
		credential_id: 'cred_ks_1',
		name: 'Kitchen Sink key',
		serves: [{ api_vendor: 'showcase', api_name: 'kitchen-sink', api_version: null }],
		permissions: [allow('/items')],
	});
	// 7 — NYT: not imported into the registry → a bare-tuple tile, Ready.
	bind({
		credential_id: 'cred_nyt_1',
		name: 'NYT article search key',
		serves: [{ api_vendor: 'nytimes.com', api_name: 'article_search', api_version: null }],
		permissions: [allow('/articlesearch.json')],
	});
	// 8 — AWS S3: not imported → bare-tuple tile, Ready.
	bind({
		credential_id: 'cred_aws_1',
		name: 'AWS reporting signer',
		serves: [{ api_vendor: 'amazonaws.com', api_name: 's3', api_version: null }],
		permissions: [allow('/'), allow('/{bucket}'), deny('/{bucket}?delete')],
	});
	// 9 — Zoom: stored but never signed in → Sign-in needed.
	bind({
		credential_id: 'cred_zoom_1',
		name: 'Zoom OAuth app',
		serves: [{ api_vendor: 'zoom.us', api_name: null, api_version: null }],
		permissions: [allow('/meetings')],
	});
	// 10 — Google Sheets: Ready.
	bind({
		credential_id: 'cred_sheets_1',
		name: 'Google Sheets (Pipedream)',
		serves: [{ api_vendor: 'googleapis.com', api_name: 'sheets', api_version: null }],
		permissions: [allow('/spreadsheets')],
	});
	// 11 — Zendesk: paused binding.
	bind({
		credential_id: 'cred_zendesk_legacy',
		name: 'Retired Zendesk token',
		suspended: true,
		serves: [{ api_vendor: 'zendesk.com', api_name: 'support', api_version: null }],
		permissions: [allow('/tickets')],
	});
	// 12 — Stripe Connect: a different Stripe API (bare tuple), Ready.
	bind({
		credential_id: 'cred_stripe_connect',
		name: 'Stripe Connect platform key',
		serves: [{ api_vendor: 'stripe', api_name: 'connect', api_version: null }],
		permissions: [allow('/accounts'), allow('/transfers')],
	});

	// 13–20 — the busy multi-credential shapes a real agent ends up with (as on
	// the real backend): one API reached through four credentials (two sharing a
	// name, so the id tail disambiguates, plus a no-auth one), another through
	// three, and a second GitHub account. Mixed statuses, so the grid shows
	// Ready / Blocked / Paused side by side.
	const holidays = { vendor: 'canada-holidays.ca', name: 'main', version: '1.0.0' };
	const horoscope = { vendor: 'freehoroscopeapi.com', name: 'main', version: '1.0.0' };
	const busyCredentials: Credential[] = [
		{
			...staticCred,
			credential_id: 'cred_hol_6ac5f2b1a4492',
			name: 'canada-holidays.ca',
			type: CredentialType.API_KEY,
			api: holidays,
			details: { location: 'header', field_name: 'X-Api-Key', hint: '••••4492' },
			created_at: now(-110),
		},
		{
			...staticCred,
			credential_id: 'cred_hol_6ac5f2b1a4239',
			name: 'canada-holidays.ca',
			type: CredentialType.API_KEY,
			api: holidays,
			details: { location: 'header', field_name: 'X-Api-Key', hint: '••••4239' },
			created_at: now(-109),
		},
		{
			...staticCred,
			credential_id: 'cred_hol_2',
			name: 'canada-holidays.ca 2',
			type: CredentialType.API_KEY,
			api: holidays,
			details: { location: 'header', field_name: 'X-Api-Key', hint: '••••hol2' },
			created_at: now(-108),
		},
		{
			...staticCred,
			credential_id: 'cred_hol_noauth',
			name: 'canada-holidays.ca (no auth)',
			type: CredentialType.NO_AUTH,
			api: holidays,
			details: {},
			created_at: now(-107),
		},
		{
			...staticCred,
			credential_id: 'cred_horo_1',
			name: 'freehoroscopeapi',
			type: CredentialType.API_KEY,
			api: horoscope,
			details: { location: 'query', field_name: 'key', hint: '••••horo' },
			created_at: now(-106),
		},
		{
			...staticCred,
			credential_id: 'cred_horo_2',
			name: 'freehoroscopeapi 2',
			type: CredentialType.API_KEY,
			api: horoscope,
			details: { location: 'query', field_name: 'key', hint: '••••hor2' },
			created_at: now(-105),
		},
		{
			...staticCred,
			credential_id: 'cred_horo_6ac5f9e548c8',
			name: 'freehoroscopeapi',
			type: CredentialType.API_KEY,
			api: horoscope,
			details: { location: 'query', field_name: 'key', hint: '••••48c8' },
			created_at: now(-104),
		},
		{
			...staticCred,
			credential_id: 'cred_github_2',
			name: 'GitHub',
			type: CredentialType.BEARER_TOKEN,
			api: { vendor: 'github', name: 'github-api', version: '' },
			details: { hint: '••••ghp2' },
			created_at: now(-103),
		},
	];
	seedMockCredentials(busyCredentials);
	const servesHolidays = [{ api_vendor: holidays.vendor, api_name: null, api_version: null }];
	const servesHoroscope = [{ api_vendor: horoscope.vendor, api_name: null, api_version: null }];
	bind({
		credential_id: 'cred_hol_2',
		name: 'canada-holidays.ca 2',
		serves: servesHolidays,
		permissions: [allow('/api/v1/holidays')],
	});
	bind({
		credential_id: 'cred_hol_6ac5f2b1a4492',
		name: 'canada-holidays.ca',
		serves: servesHolidays,
		permissions: [],
	});
	bind({
		credential_id: 'cred_hol_6ac5f2b1a4239',
		name: 'canada-holidays.ca',
		suspended: true,
		serves: servesHolidays,
		permissions: [allow('/api/v1/provinces')],
	});
	bind({
		credential_id: 'cred_hol_noauth',
		name: 'canada-holidays.ca (no auth)',
		suspended: true,
		serves: servesHolidays,
		permissions: [allow('/api/v1')],
	});
	bind({
		credential_id: 'cred_horo_1',
		name: 'freehoroscopeapi',
		serves: servesHoroscope,
		permissions: [],
	});
	bind({
		credential_id: 'cred_horo_2',
		name: 'freehoroscopeapi 2',
		serves: servesHoroscope,
		permissions: [],
	});
	bind({
		credential_id: 'cred_horo_6ac5f9e548c8',
		name: 'freehoroscopeapi',
		serves: servesHoroscope,
		permissions: [allow('/api/v1/get-horoscope')],
	});
	bind({
		credential_id: 'cred_github_2',
		name: 'GitHub',
		serves: [{ api_vendor: 'github', api_name: null, api_version: null }],
		permissions: [],
	});

	// 21 — one VENDOR-WIDE credential (no API name) serving two imported APIs of
	// one vendor: Archive and Article Search. Its one rule list is shared by
	// both; the rule names an Archive action, so Article Search's panel must name
	// it as Archive's, not as missing. The two APIs come from the workspace
	// module's dev seed (`installDevNytApis`).
	seedMockCredentials([
		{
			...staticCred,
			credential_id: 'cred_nyt_vendor',
			name: 'NY Times key',
			type: CredentialType.API_KEY,
			api: { vendor: 'nytimes-com', name: '', version: '' },
			details: { location: 'query', field_name: 'api-key', hint: '••••a1b2' },
			created_at: now(-60),
		},
	]);
	bind({
		credential_id: 'cred_nyt_vendor',
		name: 'NY Times key',
		serves: [{ api_vendor: 'nytimes-com', api_name: null, api_version: null }],
		permissions: [{ effect: 'require-approval', operations: ['archive'] }],
	});

	// An adhook.io key not bound yet, so Add APIs → adhook.io goes straight to
	// ② Access (its operations mostly lack summaries: see `installDevAdhookApi`).
	seedMockCredentials([
		{
			...staticCred,
			credential_id: 'cred_adhook_1',
			name: 'adhook.io key',
			type: CredentialType.BEARER_TOKEN,
			api: { vendor: 'adhook-io', name: 'main', version: '' },
			details: { hint: '••••adhk' },
			created_at: now(-50),
		},
	]);

	// An archived agent that still holds a binding: its Manage access is view only.
	const ARCHIVED_ID = 'agnt_fleet_retired';
	agents.push(
		seedAgent({
			id: ARCHIVED_ID,
			name: 'retired-ops-agent',
			description: 'Archived; its bindings stay readable.',
			status: 'archived',
			created_at: now(-400),
		}),
	);
	credentialBindings.push(
		seedBinding({
			agent_id: ARCHIVED_ID,
			credential_id: 'cred_slack_1',
			name: 'Slack bot token',
			bound_at: now(-380),
			serves: [{ api_vendor: 'slack.com', api_name: 'web-api', api_version: '1.0.0' }],
			permissions: [allow('/chat.')],
		}),
	);
}

/**
 * Test-only: append extra grant rows (e.g. to exercise the connected-clients
 * pagination or a `can_revoke=false` disabled Revoke button). Resets with
 * `resetAgentsStore()`.
 */
export function seedOauthGrants(rows: Array<Partial<OAuthGrantRow> & { id: string }>): void {
	for (const over of rows) {
		oauthGrants.push({
			oauth_client_id: 'oc_seeded',
			client_name: 'Seeded Client',
			client_origin: 'https://seeded.example.com',
			user_id: 'usr_admin_1',
			agent_id: 'agnt_active_1',
			agent_status: 'active',
			scopes: ['apis:read'],
			status: 'active',
			created_at: now(-45),
			revoked_at: null,
			last_used_at: null,
			can_revoke: true,
			...over,
		});
	}
}

resetAgentsStore();

function paginate<T extends { status: Status; created_at: string }>(rows: T[], url: URL) {
	const status = url.searchParams.get('status');
	const filtered = status ? rows.filter((r) => r.status === status) : rows;
	// Backend fidelity: `list_all` orders by `created_at DESC` (newest first),
	// so "longest waiting" is the LAST row of the page — the pending-approval
	// banner's pick depends on this.
	const ordered = [...filtered].sort((a, b) => b.created_at.localeCompare(a.created_at));
	return HttpResponse.json({ data: ordered, has_more: false, next_cursor: null });
}

const APPROVE: Record<string, Status> = { pending: 'active' };
const DENY: Record<string, Status> = { pending: 'rejected' };
const DISABLE: Record<string, Status> = { active: 'disabled' };
const ENABLE: Record<string, Status> = { disabled: 'active' };

function transition<T extends { status: Status }>(
	row: T | undefined,
	table: Record<string, Status>,
): { ok: true; row: T } | { ok: false; status: number } {
	if (!row) return { ok: false, status: 404 };
	const next = table[row.status];
	if (!next) return { ok: false, status: 409 };
	row.status = next;
	return { ok: true, row };
}

function genId(prefix: string): string {
	return `${prefix}_${Math.random().toString(16).slice(2, 14)}`;
}

/**
 * The backend's per-permission structural guard (`PermissionStr` in
 * auth/web/schemas/agents.py): each permission is 1–64 chars of
 * `[a-zA-Z0-9_:./-]`. A violation is the only thing the real actor PUT rejects
 * (422, via Pydantic) — see {@link validatePermissions}.
 */
const PERMISSION_PATTERN = /^[a-zA-Z0-9_:./-]{1,64}$/;

/** Catalogue entries a (mock, non-admin) caller may not grant to an agent. */
const NON_GRANTABLE_PERMISSIONS = new Set(
	PERMISSION_CATALOGUE.filter((p) => !p.grantable_by_caller).map((p) => p.name),
);

/**
 * Validate a requested permission set the way the real backend does.
 *
 * - A malformed permission → 422 (the `PermissionStr` regex, via Pydantic), and more
 *   than 100 entries → 422 (`Field(max_length=100)`).
 * - A newly added permission the catalogue marks `grantable_by_caller: false` →
 *   403 `agent_permission_not_grantable` (the agent permission ceiling in
 *   `AgentService.create` / `replace_permissions`). Permissions in `alreadyHeld` are
 *   not re-checked, so an operator may keep or drop what an admin granted.
 *
 * The backend additionally 422s (`unknown_agent_permission`) a permission outside its
 * catalogue; this mock's catalogue is a subset, so that check is not mirrored.
 */
function validatePermissions(
	requested: string[],
	alreadyHeld: readonly string[] = [],
): { ok: true } | { ok: false; status: number; detail: string; type?: string } {
	if (requested.length > 100) {
		return { ok: false, status: 422, detail: 'Too many permissions (max 100).' };
	}
	for (const p of requested) {
		if (!PERMISSION_PATTERN.test(p)) {
			return { ok: false, status: 422, detail: `Invalid permission: ${p}` };
		}
	}
	for (const s of requested) {
		if (NON_GRANTABLE_PERMISSIONS.has(s) && !alreadyHeld.includes(s)) {
			return {
				ok: false,
				status: 403,
				type: 'agent_permission_not_grantable',
				detail: `Permission '${s}' cannot be granted by the caller`,
			};
		}
	}
	return { ok: true };
}

/** An agent id known to this store — else fall through. */
function findActor(id: string): AgentRow | undefined {
	return agents.find((a) => a.id === id);
}

/**
 * Per-actor usage fixture for the stat strip + the Activity sheet's chart
 * (`GET /monitoring/usage?agent_id=…`). Buckets are relative (spread over the
 * trailing week at request time); actors without an entry are genuinely idle.
 * Totals roughly echo the fleet-table fixture in the monitor module so the
 * list and detail read consistently in mocked dev.
 */
const ACTOR_USAGE: Record<
	string,
	{ buckets: { total: number; success: number; failed: number }[] }
> = {
	agnt_active_1: {
		buckets: [
			{ total: 64, success: 64, failed: 0 },
			{ total: 82, success: 81, failed: 1 },
			{ total: 71, success: 70, failed: 1 },
			{ total: 96, success: 95, failed: 1 },
			{ total: 88, success: 87, failed: 1 },
			{ total: 104, success: 103, failed: 1 },
			{ total: 91, success: 90, failed: 1 },
			{ total: 118, success: 117, failed: 1 },
			{ total: 97, success: 96, failed: 1 },
			{ total: 122, success: 121, failed: 1 },
			{ total: 133, success: 131, failed: 2 },
			{ total: 138, success: 137, failed: 1 },
		],
	},
	agnt_disabled_1: {
		buckets: [
			{ total: 22, success: 15, failed: 7 },
			{ total: 18, success: 13, failed: 5 },
			{ total: 15, success: 11, failed: 4 },
			{ total: 12, success: 9, failed: 3 },
			{ total: 10, success: 8, failed: 2 },
			{ total: 8, success: 6, failed: 2 },
			{ total: 6, success: 5, failed: 1 },
			{ total: 3, success: 2, failed: 1 },
			{ total: 2, success: 2, failed: 0 },
		],
	},
};

/**
 * Per-actor, per-API split of `ACTOR_USAGE` for the "Can call" rows
 * (`GET /monitoring/usage?agent_id=…&api_id=…&group_by=credential`). Each API
 * takes a share of every bucket and the last API takes the remainder, so the
 * rows always sum to the card's totals. Keyed by the `api_id` the page sends
 * (`vendor/name`); the credential is the binding seeded in `seedDefaults`.
 */
const ACTOR_API_USAGE: Record<
	string,
	{
		apiId: string;
		credentialId: string;
		label: string;
		share: number;
		avgMs: number;
		p50Ms: number;
		p95Ms: number;
	}[]
> = {
	agnt_active_1: [
		// Paused and rule-less: nothing gets through, so no calls this week.
		{
			apiId: 'github/github-api',
			credentialId: 'cred_github_1',
			label: 'GitHub PAT',
			share: 0,
			avgMs: 0,
			p50Ms: 0,
			p95Ms: 0,
		},
		{
			apiId: 'slack.com/web-api',
			credentialId: 'cred_slack_1',
			label: 'Slack bot token',
			share: 1,
			avgMs: 118,
			p50Ms: 96,
			p95Ms: 274,
		},
	],
};

/** One API's slice of an actor's buckets (see `ACTOR_API_USAGE`). */
function apiUsageBuckets(actorId: string, apiId: string) {
	const split = ACTOR_API_USAGE[actorId] ?? [];
	const index = split.findIndex((s) => s.apiId === apiId);
	if (index < 0) return null;
	const buckets = (ACTOR_USAGE[actorId]?.buckets ?? []).map((bucket) => {
		let total = bucket.total;
		let success = bucket.success;
		// Earlier APIs take their share; the last one keeps what is left.
		for (let i = 0; i < split.length; i += 1) {
			const takeTotal =
				i === split.length - 1 ? total : Math.round(bucket.total * split[i].share);
			const takeSuccess =
				i === split.length - 1
					? success
					: Math.min(takeTotal, Math.round(bucket.success * split[i].share));
			if (i === index)
				return { total: takeTotal, success: takeSuccess, failed: takeTotal - takeSuccess };
			total -= takeTotal;
			success -= takeSuccess;
		}
		return { total: 0, success: 0, failed: 0 };
	});
	return { buckets, meta: split[index] };
}

/** The API a seeded credential's calls went to, for the execution fixtures.
 * The GitHub rows keep a legacy credential id (`github`) bound to nothing
 * now, so no row claims them and the record carries no API. */
const EXECUTION_API: Record<
	string,
	{ vendor: string; name: string; version: string; host: string }
> = {
	cred_github_1: {
		vendor: 'github',
		name: 'github-api',
		version: '1.1.4',
		host: 'api.github.com',
	},
	cred_slack_1: { vendor: 'slack.com', name: 'web-api', version: '1.0.0', host: 'slack.com' },
};

/** One execution feed row (shape mirrors the generated `ExecutionResponse`). */
function executionRow(opts: {
	id: string;
	actorId: string;
	status: 'completed' | 'failed';
	credentialId: string;
	credentialName: string;
	operationId: string;
	operationPath?: string;
	operationMethod?: string;
	durationMs: number;
	httpStatus: number;
	minutesAgo: number;
	error?: string;
	origin?: string;
}) {
	const api = EXECUTION_API[opts.credentialId] ?? null;
	return {
		_links: { self: `/executions/${opts.id}` },
		actor_id: opts.actorId,
		actor_type: 'agent',
		api,
		created_at: now(-opts.minutesAgo),
		duration_ms: opts.durationMs,
		error: opts.error ?? null,
		execution_id: opts.id,
		http_status: opts.httpStatus,
		operation_id: opts.operationId,
		operation_path: opts.operationPath ?? null,
		operation_method: opts.operationMethod ?? null,
		origin: opts.origin ?? 'api',
		pinned_revisions: null,
		started_at: now(-opts.minutesAgo),
		status: opts.status,
		credential_id: opts.credentialId,
		credential_name: opts.credentialName,
		// Legacy toolkit attribution is null on the direct-binding path (the
		// columns survive server-side until Phase 6b for historical rows).
		toolkit_id: null,
		toolkit_name: null,
		trace_id: `trace_${opts.id}`,
	};
}

/**
 * Per-actor recent-executions fixture (`GET /executions?actor_id=…`). Only
 * for ids in THIS store — other actor ids fall through to the monitor
 * module's cross-fleet fixture.
 */
const ACTOR_EXECUTIONS: Record<string, ReturnType<typeof executionRow>[]> = {
	agnt_active_1: [
		executionRow({
			id: 'exec_agnt_1',
			actorId: 'agnt_active_1',
			status: 'completed',
			credentialId: 'github',
			credentialName: 'github',
			operationId: 'create_issue',
			// Human-readable identity present → the feed renders method + path
			// template; the sibling rows stay id-only to keep the legacy
			// fallback rendered too.
			operationPath: '/repos/{owner}/{repo}/issues',
			operationMethod: 'POST',
			durationMs: 412,
			httpStatus: 200,
			minutesAgo: 2,
		}),
		// MCP-origin run — the newest one is the MCP sessions card's
		// "last active" signal (local-MCP 2-E2).
		executionRow({
			id: 'exec_agnt_mcp_1',
			actorId: 'agnt_active_1',
			status: 'completed',
			credentialId: 'github',
			credentialName: 'github',
			operationId: 'search_issues',
			durationMs: 180,
			httpStatus: 200,
			minutesAgo: 5,
			origin: 'mcp',
		}),
		executionRow({
			id: 'exec_agnt_2',
			actorId: 'agnt_active_1',
			status: 'failed',
			credentialId: 'cred_slack_1',
			credentialName: 'slack',
			operationId: 'post_message',
			operationPath: '/chat.postMessage',
			operationMethod: 'POST',
			durationMs: 38,
			httpStatus: 403,
			minutesAgo: 9,
			error: 'pbac_denied: scope violation chat:write',
		}),
		executionRow({
			id: 'exec_agnt_slack_1',
			actorId: 'agnt_active_1',
			status: 'completed',
			credentialId: 'cred_slack_1',
			credentialName: 'slack',
			operationId: 'post_message',
			operationPath: '/chat.postMessage',
			operationMethod: 'POST',
			durationMs: 104,
			httpStatus: 200,
			minutesAgo: 10,
		}),
		executionRow({
			id: 'exec_agnt_slack_2',
			actorId: 'agnt_active_1',
			status: 'completed',
			credentialId: 'cred_slack_1',
			credentialName: 'slack',
			operationId: 'post_message',
			operationPath: '/chat.postMessage',
			operationMethod: 'POST',
			durationMs: 131,
			httpStatus: 200,
			minutesAgo: 27,
		}),
		executionRow({
			id: 'exec_agnt_3',
			actorId: 'agnt_active_1',
			status: 'completed',
			credentialId: 'github',
			credentialName: 'github',
			operationId: 'list_pull_requests',
			operationPath: '/repos/{owner}/{repo}/pulls',
			operationMethod: 'GET',
			durationMs: 220,
			httpStatus: 200,
			minutesAgo: 11,
		}),
		executionRow({
			id: 'exec_agnt_4',
			actorId: 'agnt_active_1',
			status: 'completed',
			credentialId: 'github',
			credentialName: 'github',
			operationId: 'get_repo',
			operationPath: '/repos/{owner}/{repo}',
			operationMethod: 'GET',
			durationMs: 145,
			httpStatus: 200,
			minutesAgo: 34,
		}),
	],
};

/** One actor-targeted audit row (shape mirrors the generated `AuditResponse`). */
function auditRow(opts: {
	id: string;
	targetId: string;
	action: string;
	minutesAgo: number;
	reason?: string;
}) {
	return {
		action: opts.action,
		actor_id: ADMIN,
		actor_session_id: null,
		actor_type: 'user',
		after: null,
		before: null,
		diff: null,
		id: opts.id,
		ip_address: null,
		job_id: null,
		occurred_at: now(-opts.minutesAgo),
		reason: opts.reason ?? null,
		request_id: null,
		target_id: opts.targetId,
		target_parent_id: null,
		target_type: 'agent',
		trace_id: null,
		user_agent: null,
	};
}

/**
 * Per-actor audit fixture (`GET /audit?target_type=…&target_id=…`) — the
 * Activity sheet's "Recent changes" section. Only for ids in THIS store; other
 * targets fall through to the monitor module's org-wide fixture.
 */
const ACTOR_AUDIT: Record<string, ReturnType<typeof auditRow>[]> = {
	agnt_active_1: [
		auditRow({
			id: 'aud_agnt_3',
			targetId: 'agnt_active_1',
			action: 'rotate',
			minutesAgo: 240,
		}),
		auditRow({
			id: 'aud_agnt_2',
			targetId: 'agnt_active_1',
			action: 'approve',
			minutesAgo: 60 * 24 * 6,
		}),
		auditRow({
			id: 'aud_agnt_1',
			targetId: 'agnt_active_1',
			action: 'register',
			minutesAgo: 60 * 24 * 6 + 30,
		}),
	],
};

/**
 * `mcp.session_started` internal-event fixture (`GET /events?event_type=…`,
 * local-MCP 2-E2). Shapes mirror the generated `EventResponse`; `data` carries
 * what the emitter writes (session_id / transport / client_name /
 * client_version — see shared/events/mcp_session.py). Newest first, like the
 * real feed. Only agnt_active_1 has sessions; other agents render the honest
 * empty state.
 */
const MCP_SESSION_STARTED = 'mcp.session_started';

function mcpSessionEvent(opts: {
	id: string;
	actorId: string;
	sessionId: string;
	minutesAgo: number;
	clientName?: string;
	clientVersion?: string;
}) {
	return {
		_links: { self: `/events/${opts.id}` },
		actor_id: opts.actorId,
		actor_type: 'agent',
		created_at: now(-opts.minutesAgo),
		data: {
			session_id: opts.sessionId,
			transport: 'stdio',
			client_name: opts.clientName ?? null,
			client_version: opts.clientVersion ?? null,
		},
		detail: null,
		event_id: opts.id,
		requires_action: false,
		severity: 'info',
		summary: `MCP session started for ${opts.actorId}`,
		trace_id: null,
		type: MCP_SESSION_STARTED,
	};
}

const MCP_SESSION_EVENTS = [
	mcpSessionEvent({
		id: 'evt_mcp_3',
		actorId: 'agnt_active_1',
		sessionId: 'sess-uuid-3',
		minutesAgo: 30,
		clientName: 'claude-desktop',
		clientVersion: '1.5.2',
	}),
	// clientInfo is a SHOULD in the MCP spec — a client that sent only a name
	// (no version) and one that sent nothing both render, not error.
	mcpSessionEvent({
		id: 'evt_mcp_2',
		actorId: 'agnt_active_1',
		sessionId: 'sess-uuid-2',
		minutesAgo: 60 * 24,
		clientName: 'cursor',
	}),
	mcpSessionEvent({
		id: 'evt_mcp_1',
		actorId: 'agnt_active_1',
		sessionId: 'sess-uuid-1',
		minutesAgo: 60 * 24 * 3,
	}),
];

export const agentsHandlers = [
	// ---- Platform permission catalogue (#615) ----
	http.get('/permissions', () => HttpResponse.json({ data: PERMISSION_CATALOGUE })),

	// ---- Per-actor monitoring enrichment (stat strip + Activity sheet) ----
	//
	// The Agents page reads the same admin-gated monitoring endpoints Monitor
	// does, filtered to one actor. These interceptors answer ONLY for ids that
	// live in THIS module's store and return undefined otherwise, falling
	// through to the monitor module's own `/monitoring/usage` + `/executions`
	// handlers (agents registers before monitor in src/mocks/handlers.ts) —
	// so Monitor's fixtures and tests are untouched.
	http.get('/monitoring/usage', ({ request }) => {
		const params = new URL(request.url).searchParams;
		const actorId = params.get('agent_id');
		if (!actorId || !findActor(actorId)) return undefined;
		const apiId = params.get('api_id');
		if (apiId) {
			// The "Can call" row read: one API, grouped by credential.
			const nowSec = Math.floor(Date.now() / 60_000) * 60;
			const slice = apiUsageBuckets(actorId, apiId);
			const rows = slice?.buckets ?? [];
			const total = rows.reduce((sum, b) => sum + b.total, 0);
			const success = rows.reduce((sum, b) => sum + b.success, 0);
			const avgMs = total && slice ? slice.meta.avgMs : 0;
			return HttpResponse.json({
				since: nowSec - 7 * 86_400,
				until: nowSec,
				bucket_seconds: 21_600,
				group_by: params.get('group_by') ?? 'api',
				buckets: rows.map((b, i, all) => ({
					ts: nowSec - (all.length - i) * 21_600,
					...b,
					avg_ms: avgMs,
				})),
				stats: {
					total,
					success,
					failed: total - success,
					pending: 0,
					active_now: 0,
					avg_ms: avgMs,
					p50_ms: total && slice ? slice.meta.p50Ms : null,
					p95_ms: total && slice ? slice.meta.p95Ms : null,
				},
				top:
					total && slice
						? [
								{
									key: slice.meta.credentialId,
									label: slice.meta.label,
									total,
									success,
									failed: total - success,
									avg_ms: avgMs,
									trend: rows.map((b) => b.total),
								},
							]
						: [],
			});
		}
		const usage = ACTOR_USAGE[actorId];
		const nowSec = Math.floor(Date.now() / 60_000) * 60;
		const since = nowSec - 7 * 86_400;
		const buckets = (usage?.buckets ?? []).map((b, i, all) => ({
			// Spread the fixture buckets across the trailing week, newest last
			// (6h grid — what the backend derives for a 7d window).
			ts: nowSec - (all.length - i) * 21_600,
			total: b.total,
			success: b.success,
			failed: b.failed,
			avg_ms: 400,
		}));
		const total = buckets.reduce((sum, b) => sum + b.total, 0);
		const success = buckets.reduce((sum, b) => sum + b.success, 0);
		return HttpResponse.json({
			since,
			until: nowSec,
			bucket_seconds: 21_600,
			group_by: 'api',
			buckets,
			stats: {
				total,
				success,
				failed: total - success,
				pending: 0,
				active_now: 0,
				avg_ms: total ? 400 : 0,
				p50_ms: null,
				p95_ms: null,
			},
			top: [],
		});
	}),
	http.get('/executions', ({ request }) => {
		const url = new URL(request.url);
		const actorId = url.searchParams.get('actor_id');
		if (!actorId || !findActor(actorId)) return undefined;
		// Origin scoping (local-MCP 2-E2): the sessions card asks for the
		// newest MCP-origin run (`?origin=mcp&limit=1`) as its "last active".
		const origin = url.searchParams.get('origin');
		const rows = (ACTOR_EXECUTIONS[actorId] ?? []).filter(
			(r) => !origin || r.origin === origin,
		);
		return HttpResponse.json({ data: rows, has_more: false, next_cursor: null });
	}),
	// MCP session history (local-MCP 2-E2): answer ONLY the
	// `event_type=mcp.session_started` reads this module's MCP surfaces make;
	// any other /events query falls through to the rail/monitor fixtures.
	http.get('/events', ({ request }) => {
		const url = new URL(request.url);
		const eventTypes = url.searchParams.getAll('event_type');
		if (!eventTypes.includes(MCP_SESSION_STARTED)) return undefined;
		const actorId = url.searchParams.get('actor_id');
		const rows = MCP_SESSION_EVENTS.filter((e) => !actorId || e.actor_id === actorId);
		return HttpResponse.json({ data: rows, has_more: false, next_cursor: null });
	}),
	// Actor-scoped audit slice ("Recent changes"): answer only for targets in
	// THIS store, else fall through to the monitor module's org-wide fixture.
	http.get('/audit', ({ request }) => {
		const url = new URL(request.url);
		const targetType = url.searchParams.get('target_type');
		const targetId = url.searchParams.get('target_id');
		if (targetType !== 'agent' || !targetId || !findActor(targetId)) {
			return undefined;
		}
		return HttpResponse.json({
			data: ACTOR_AUDIT[targetId] ?? [],
			has_more: false,
			next_cursor: null,
		});
	}),

	// ---- Agents ----
	http.get('/agents', ({ request }) => paginate(agents, new URL(request.url))),
	// Before `/agents/:id`, which would otherwise take these custom methods as ids.
	http.get('/agents/credentials\\:policy', () => HttpResponse.json(mockGrantLimits)),
	// (`credentials:ending-soon` likewise.)
	http.get('/agents/credentials\\:ending-soon', () =>
		HttpResponse.json({ data: bindingsEndingSoon() }),
	),
	http.get('/agents/:id', ({ params }) => {
		const row = agents.find((a) => a.id === params.id);
		return row ? HttpResponse.json(row) : new HttpResponse(null, { status: 404 });
	}),
	// Colon-verb lifecycle. MSW matches the literal `:verb` suffix.
	http.post('/agents/:id\\:approve', ({ params }) => {
		const row = agents.find((a) => a.id === params.id);
		const res = transition(row, APPROVE);
		if (!res.ok) return new HttpResponse(null, { status: res.status });
		res.row.approved_by = ADMIN;
		res.row.approved_at = now();
		// `AgentService.approve` grants DEFAULT_AGENT_PERMISSIONS to an agent holding
		// no grants; a non-empty request (recognised or not) is left as-is.
		if ((actorPermissions[res.row.id] ?? []).length === 0)
			actorPermissions[res.row.id] = [...DEFAULT_AGENT_PERMISSIONS];
		return HttpResponse.json(res.row);
	}),
	http.post('/agents/:id\\:deny', async ({ params, request }) => {
		const body = (await request.json().catch(() => ({}))) as { reason?: string };
		if (!body.reason || !body.reason.trim()) {
			return HttpResponse.json(
				{ detail: [{ loc: ['body', 'reason'], msg: 'Field required', type: 'missing' }] },
				{ status: 422 },
			);
		}
		const row = agents.find((a) => a.id === params.id);
		const res = transition(row, DENY);
		if (!res.ok) return new HttpResponse(null, { status: res.status });
		res.row.denial_reason = body.reason;
		res.row.denied_by = ADMIN;
		return HttpResponse.json(res.row);
	}),
	http.post('/agents/:id\\:disable', ({ params }) => {
		const res = transition(
			agents.find((a) => a.id === params.id),
			DISABLE,
		);
		return new HttpResponse(null, { status: res.ok ? 204 : res.status });
	}),
	http.post('/agents/:id\\:enable', ({ params }) => {
		const res = transition(
			agents.find((a) => a.id === params.id),
			ENABLE,
		);
		return new HttpResponse(null, { status: res.ok ? 204 : res.status });
	}),
	http.delete('/agents/:id', ({ params }) => {
		const row = agents.find((a) => a.id === params.id);
		if (!row) return new HttpResponse(null, { status: 404 });
		row.status = 'archived';
		return new HttpResponse(null, { status: 204 });
	}),
	// Manual agent creation.
	http.post('/agents', async ({ request }) => {
		const body = (await request.json().catch(() => ({}))) as {
			name?: string;
			description?: string | null;
			permissions?: string[] | null;
		};
		// Validate BEFORE mutating the store — the real backend rejects via
		// Pydantic before anything is created (no phantom row on a 422).
		if (Array.isArray(body.permissions) && body.permissions.length > 0) {
			const check = validatePermissions(body.permissions);
			if (!check.ok) {
				return HttpResponse.json(
					{ type: check.type, detail: check.detail },
					{ status: check.status },
				);
			}
		}
		const row = seedAgent({
			id: genId('agnt'),
			name: body.name ?? 'unnamed',
			description: body.description ?? null,
			status: 'active',
			// `AgentService.create` stores the caller as owner and registrar — never "self".
			owner_id: ADMIN,
			registered_by: ADMIN,
			created_at: now(),
		});
		agents.unshift(row);
		// `AgentService.create` grants the requested permissions verbatim, or the
		// DEFAULT_AGENT_PERMISSIONS baseline when the payload carries none — a
		// fresh manual agent never has an empty Permissions card
		// (shared/auth/permission_catalog.py).
		actorPermissions[row.id] =
			Array.isArray(body.permissions) && body.permissions.length > 0
				? [...new Set(body.permissions)]
				: [...DEFAULT_AGENT_PERMISSIONS];
		return HttpResponse.json(row, { status: 201 });
	}),
	// Partial in-place edit — name / description / owner_id. Mirrors
	// `AgentService.update_agent`: archived rows reject with 409
	// (InvalidTransitionError), and set fields pass through un-trimmed.
	http.patch('/agents/:id', async ({ params, request }) => {
		const row = agents.find((a) => a.id === params.id);
		if (!row) return new HttpResponse(null, { status: 404 });
		if (row.status === 'archived') return new HttpResponse(null, { status: 409 });
		const body = (await request.json().catch(() => ({}))) as {
			name?: string | null;
			description?: string | null;
			owner_id?: string | null;
		};
		if (typeof body.name === 'string') row.name = body.name;
		if (body.description !== undefined) row.description = body.description;
		if (body.owner_id !== undefined) row.owner_id = body.owner_id;
		return HttpResponse.json(row);
	}),
	// Generate API key for an agent.
	http.post('/agents/:id\\:generate-api-key', ({ params }) => {
		const row = agents.find((a) => a.id === params.id);
		if (!row) return new HttpResponse(null, { status: 404 });
		if (row.status !== 'active') return new HttpResponse(null, { status: 409 });
		if (row.has_api_key || row._apiKeyRevoked) row._keyRotatedAt = now();
		row.has_api_key = true;
		row._apiKeyRevoked = false;
		row._migratedKey = false;
		return HttpResponse.json({ key: `jak_mock_${genId('key')}` });
	}),
	// Revoke API key for an agent.
	http.post('/agents/:id\\:revoke-api-key', ({ params }) => {
		const row = agents.find((a) => a.id === params.id);
		if (!row) return new HttpResponse(null, { status: 404 });
		if (row.status !== 'active') return new HttpResponse(null, { status: 409 });
		if (!row.has_api_key) return new HttpResponse(null, { status: 409 });
		row.has_api_key = false;
		row._apiKeyRevoked = true;
		row._migratedKey = false;
		row._keyRotatedAt = now();
		return new HttpResponse(null, { status: 204 });
	}),
	// Get API key info for an agent.
	http.get('/agents/:id/api-key', ({ params }) => {
		const row = agents.find((a) => a.id === params.id);
		if (!row) return new HttpResponse(null, { status: 404 });
		if (!row.has_api_key && !row._apiKeyRevoked) return HttpResponse.json(null);
		return HttpResponse.json({
			id: `agc_${params.id}`,
			status: row.has_api_key ? 'active' : 'revoked',
			created_at: row.created_at,
			rotated_at: row._keyRotatedAt ?? null,
			// The migration inserted the successor's credential row itself.
			created_by:
				row.registered_by === SERVICE_ACCOUNT_SUCCESSOR_REGISTRAR
					? row.registered_by
					: ADMIN,
		});
	}),
	// Get API key history for an agent.
	http.get('/agents/:id/api-key/history', ({ params }) => {
		const row = agents.find((a) => a.id === params.id);
		if (!row) return new HttpResponse(null, { status: 404 });
		const data = [];
		// A migrated digest was copied in raw SQL — no rotate audit row.
		if ((row.has_api_key || row._apiKeyRevoked) && !row._migratedKey) {
			data.push({
				id: `aud_${params.id}_1`,
				action: 'rotate',
				reason: 'api_key_rotated',
				actor_id: ADMIN,
				occurred_at: row.created_at,
			});
		}
		if (row._apiKeyRevoked) {
			data.unshift({
				id: `aud_${params.id}_2`,
				action: 'revoke',
				reason: 'api_key_revoked',
				actor_id: ADMIN,
				occurred_at: now(),
			});
		}
		return HttpResponse.json({ data });
	}),
	// ---- Agent permissions (#615) ----
	http.get('/agents/:id/permissions', ({ params }) => {
		const row = agents.find((a) => a.id === params.id);
		if (!row) return new HttpResponse(null, { status: 404 });
		return HttpResponse.json({ permissions: actorPermissions[row.id] ?? [] });
	}),
	http.put('/agents/:id/permissions', async ({ params, request }) => {
		const row = agents.find((a) => a.id === params.id);
		if (!row) return new HttpResponse(null, { status: 404 });
		const body = (await request.json().catch(() => ({}))) as { permissions?: string[] };
		const requested = Array.isArray(body.permissions) ? body.permissions : [];
		const check = validatePermissions(requested, actorPermissions[row.id] ?? []);
		if (!check.ok) {
			return HttpResponse.json(
				{ type: check.type, detail: check.detail },
				{ status: check.status },
			);
		}
		actorPermissions[row.id] = [...new Set(requested)];
		return HttpResponse.json({ permissions: actorPermissions[row.id] });
	}),
	// Dynamic client registration → creates a pending agent row.
	http.post('/register', async ({ request }) => {
		const body = (await request.json().catch(() => ({}))) as { client_name?: string };
		const id = genId('agnt');
		agents.unshift(
			seedAgent({
				id,
				name: body.client_name ?? 'unnamed-agent',
				status: 'pending',
				created_at: now(),
			}),
		);
		return HttpResponse.json(
			{
				client_id: id,
				registration_access_token: genId('rat'),
				registration_client_uri: `/register/${id}`,
				status: 'pending',
				grant_types: ['urn:ietf:params:oauth:grant-type:jwt-bearer'],
				token_endpoint_auth_method: 'private_key_jwt',
			},
			{ status: 201 },
		);
	}),

	// ---- OAuth consent grants (§4.8): the Connected-clients panel ----
	http.get('/agents/:id/oauth-grants', ({ params, request }) => {
		const agent = agents.find((a) => a.id === params.id);
		if (!agent) return new HttpResponse(null, { status: 404 });
		const url = new URL(request.url);
		const status = url.searchParams.get('status');
		const rows = oauthGrants.filter(
			(g) => g.agent_id === params.id && (!status || g.status === status),
		);
		// Index-based cursor pagination, like the sibling mock stores: the card
		// pages through `next_cursor` behind "Load more".
		const limit = Number(url.searchParams.get('limit') ?? 50);
		const start = Number(url.searchParams.get('cursor') ?? 0);
		const pageRows = rows.slice(start, start + limit);
		const hasMore = start + limit < rows.length;
		return HttpResponse.json({
			data: pageRows,
			has_more: hasMore,
			next_cursor: hasMore ? String(start + limit) : null,
		});
	}),
	http.post('/oauth-grants/:id\\:revoke', ({ params }) => {
		const grant = oauthGrants.find((g) => g.id === params.id);
		// Not one of OURS — fall through (the settings module registers the
		// same kill-switch path for its admin-cross-view grants store).
		if (!grant) return undefined;
		// Idempotent, like the backend: re-revoking is a 204 no-op.
		if (grant.status === 'active') {
			grant.status = 'revoked';
			grant.revoked_at = now();
		}
		return new HttpResponse(null, { status: 204 });
	}),

	// ---- Direct agent↔credential bindings ----
	// A credential delete CASCADES to the bindings table, so this mirrors the cascade
	// into THIS module's store and falls through (undefined) to the credentials
	// store's own DELETE handler — agents registers first in src/mocks/handlers.ts.
	http.delete('/credentials/:cid', ({ params }) => {
		credentialBindings = credentialBindings.filter((b) => b.credential_id !== params.cid);
		return undefined;
	}),
	http.get('/agents/:id/credentials', ({ params }) => {
		const agent = agents.find((a) => a.id === params.id);
		if (!agent) return new HttpResponse(null, { status: 404 });
		return HttpResponse.json({
			data: credentialBindings.filter((b) => b.agent_id === params.id).map(bindingJson),
		});
	}),
	http.post('/agents/:id/credentials', async ({ params, request }) => {
		const agent = agents.find((a) => a.id === params.id);
		if (!agent) return new HttpResponse(null, { status: 404 });
		const body = (await request.json().catch(() => ({}))) as {
			credential_id?: string;
			expires_at?: string | null;
			expires_in?: string | null;
			renewal_period?: string | null;
			max_idle_period?: string | null;
			idle_warning?: boolean;
			max_quota?: number | null;
			after_expiry?: 'hold' | 'refuse';
		};
		const pastExpiry = pastExpiryError(body.expires_at);
		if (pastExpiry) return pastExpiry;
		// `expires_in` is the lifetime: the end date is now plus it, and so is each renewal.
		const lifetime = isoDurationSeconds(body.expires_in ?? null);
		const bindEnd =
			lifetime != null ? new Date(Date.now() + lifetime * 1000).toISOString() : null;
		const bindRenewal =
			'renewal_period' in body
				? isoDurationSeconds(body.renewal_period ?? null)
				: (lifetime ??
					(body.expires_at
						? Math.max(1, Math.round((Date.parse(body.expires_at) - Date.now()) / 1000))
						: null));
		if (!body.credential_id) {
			return HttpResponse.json(
				{ detail: [{ loc: ['body', 'credential_id'], msg: 'Field required' }] },
				{ status: 422 },
			);
		}
		// Duplicate bind is a 409 — suspended rows count, they are still bound.
		if (
			credentialBindings.some(
				(b) => b.agent_id === params.id && b.credential_id === body.credential_id,
			)
		) {
			return HttpResponse.json(
				{ detail: 'Credential is already bound to this agent.' },
				{ status: 409 },
			);
		}
		// The backend enriches a live binding from its credential: its name, and the
		// API scope it serves. Only a deleted credential leaves both empty.
		const credential = findMockCredential(body.credential_id);
		const row = seedBinding({
			id: genId('acb'),
			agent_id: params.id as string,
			credential_id: body.credential_id,
			bound_at: now(),
			expires_at: bindEnd ?? body.expires_at ?? null,
			renewal_period: bindRenewal,
			max_idle_period: isoDurationSeconds(body.max_idle_period),
			idle_warning: body.idle_warning ?? false,
			after_expiry: body.after_expiry ?? 'hold',
			max_quota: body.max_quota ?? null,
			quota_remaining: body.max_quota ?? null,
			renewed_at: now(),
			name: credential?.name ?? null,
			serves: credential
				? [
						{
							api_vendor: credential.api.vendor,
							api_name: credential.api.name ?? null,
							api_version: credential.api.version || null,
						},
					]
				: [],
		});
		credentialBindings.push(row);
		// The phase-1 bind creates the binding with ZERO rules (default deny);
		// the wizard's grant arrives as a follow-up permissions PUT.
		return HttpResponse.json(bindingJson(row), { status: 201 });
	}),
	http.delete('/agents/:id/credentials/:cid', ({ params, request }) => {
		const row = credentialBindings.find(
			(b) => b.agent_id === params.id && b.credential_id === params.cid,
		);
		if (!row) return new HttpResponse(null, { status: 404 });
		const purge = new URL(request.url).searchParams.get('purge') === 'true';
		if (purge) {
			// Purge deletes the binding AND its rules outright.
			credentialBindings = credentialBindings.filter((b) => b !== row);
		} else {
			// Default DELETE is the reversible suspend — rules survive.
			row.suspended = true;
		}
		return new HttpResponse(null, { status: 204 });
	}),
	// Edit: change exactly the fields sent. Restarts nothing (that is `:renew`) and
	// never touches `suspended`.
	http.patch('/agents/:id/credentials/:cid', async ({ params, request }) => {
		const row = credentialBindings.find(
			(b) => b.agent_id === params.id && b.credential_id === params.cid,
		);
		if (!row) return new HttpResponse(null, { status: 404 });
		const body = (await request.json().catch(() => ({}))) as {
			expires_at?: string | null;
			expires_in?: string | null;
			renewal_period?: string | null;
			max_idle_period?: string | null;
			idle_warning?: boolean;
			max_quota?: number | null;
			quota_remaining?: number;
			after_expiry?: 'hold' | 'refuse' | null;
		};
		if ('expires_at' in body) {
			const pastExpiry = pastExpiryError(body.expires_at);
			if (pastExpiry) return pastExpiry;
			row.expires_at = body.expires_at ?? null;
		}
		if (body.expires_in) {
			row.expires_at = new Date(
				Date.now() + (isoDurationSeconds(body.expires_in) ?? 0) * 1000,
			).toISOString();
		}
		if ('renewal_period' in body)
			row.renewal_period = isoDurationSeconds(body.renewal_period ?? null);
		if ('max_idle_period' in body)
			row.max_idle_period = isoDurationSeconds(body.max_idle_period);
		if (body.idle_warning !== undefined) row.idle_warning = body.idle_warning;
		if (body.after_expiry) row.after_expiry = body.after_expiry;
		if ('max_quota' in body) {
			row.max_quota = body.max_quota ?? null;
			// Uses left stay within the new count; none without one.
			row.quota_remaining =
				row.max_quota === null
					? null
					: Math.min(row.quota_remaining ?? row.max_quota, row.max_quota);
		}
		if (body.quota_remaining !== undefined) row.quota_remaining = body.quota_remaining;
		return HttpResponse.json(bindingJson(row));
	}),
	// Renew: restart the grant (idle clock, uses, end date by the renewal period).
	http.post('/agents/:id/credentials/:cid\\:renew', ({ params }) => {
		const row = credentialBindings.find(
			(b) => b.agent_id === params.id && b.credential_id === params.cid,
		);
		if (!row) return new HttpResponse(null, { status: 404 });
		if (row.suspended) {
			return HttpResponse.json(
				{
					type: 'credential_binding_suspended',
					status: 409,
					detail: 'The binding is suspended.',
				},
				{ status: 409 },
			);
		}
		const period = row.renewal_period ?? null;
		const passed = row.expires_at != null && Date.parse(row.expires_at) <= Date.now();
		if (passed && period === null) {
			return HttpResponse.json(
				{
					type: 'credential_binding_no_renewal_period',
					status: 409,
					detail: 'The binding has no renewal period to move its passed end date by.',
				},
				{ status: 409 },
			);
		}
		if (row.expires_at != null && period !== null) {
			row.expires_at = new Date(
				Math.max(Date.parse(row.expires_at), Date.now() + period * 1000),
			).toISOString();
		}
		row.quota_remaining = row.max_quota ?? null;
		row.renewed_at = now();
		return HttpResponse.json(bindingJson(row));
	}),
	http.post('/agents/:id/credentials/:cid\\:resume', ({ params }) => {
		const row = credentialBindings.find(
			(b) => b.agent_id === params.id && b.credential_id === params.cid,
		);
		if (!row) return new HttpResponse(null, { status: 404 });
		if (!row.suspended) return new HttpResponse(null, { status: 409 });
		row.suspended = false;
		return HttpResponse.json(bindingJson(row));
	}),
	// Credential-side roster (`GET /credentials/{cid}/agents`) — same store,
	// projected to CredentialAgentResponse rows (agent name + lifecycle status
	// resolved from THIS module's agent roster).
	http.get('/credentials/:cid/agents', ({ params }) => {
		const rows = credentialBindings
			.filter((b) => b.credential_id === params.cid)
			.map((b) => {
				const agent = findActor(b.agent_id);
				return {
					agent_id: b.agent_id,
					agent_name: agent?.name ?? b.agent_id,
					owner_id: agent?.owner_id ?? null,
					bound_at: b.bound_at,
					rule_set_id: b.rule_set_id,
					status: agent?.status ?? 'active',
					suspended: b.suspended,
					...bindingExpiryJson(b),
					last_attempted_use_at: b.last_attempted_use_at,
				};
			});
		return HttpResponse.json({ data: rows, has_more: false, next_cursor: null });
	}),
	http.get('/credentials/:cid/agents/:aid/permissions', ({ params }) => {
		const row = credentialBindings.find(
			(b) => b.agent_id === params.aid && b.credential_id === params.cid,
		);
		if (!row) return new HttpResponse(null, { status: 404 });
		const set = row.rule_set_id
			? ruleSets.find((r) => r.rule_set_id === row.rule_set_id)
			: undefined;
		return HttpResponse.json({
			data: row.permissions,
			rule_set: set
				? { id: set.rule_set_id, name: set.name, curated: set.curated, rules: set.rules }
				: null,
			granted_scopes: row.granted_scopes ?? null,
			suspended: row.suspended,
			// An OAuth credential (one with a grant) takes more scopes.
			scopes_editable: row.granted_scopes != null,
			scope_catalog: row.scope_catalog ?? null,
		});
	}),
	// A person asking to change a binding (the Edit access flow). The edit
	// session lands in the connect-session store, so the review reads it.
	http.post('/integrations:edit-connection', async ({ request }) => {
		const body = (await request.json()) as EditConnectionBody;
		const agentId = body.agent_id ?? '';
		const row = credentialBindings.find(
			(b) => b.agent_id === agentId && b.credential_id === body.credential_id,
		);
		if (!row) return new HttpResponse(null, { status: 404 });
		const set = row.rule_set_id
			? ruleSets.find((r) => r.rule_set_id === row.rule_set_id)
			: undefined;
		const view = (r: BindingRule, i: number | null): EditRuleView => ({
			id: i === null ? null : `apr_${row.id}_${i}`,
			effect: r.effect,
			methods: r.methods ?? null,
			path: r.path ?? null,
			match_mode: r.match_mode,
			operations: r.operations ?? null,
		});
		const today = (set?.rules ?? row.permissions).filter((r) => !r._system).map(view);
		const result = body.rules ? body.rules.set.map((r) => view(r, null)) : today;
		const granted = row.granted_scopes ?? [];
		// Scopes change like rules: add/remove, or the full list in set.
		const nextScopes = (
			body.scopes?.set ??
			[...new Set([...granted, ...(body.scopes?.add ?? [])])].filter(
				(s) => !(body.scopes?.remove ?? []).includes(s),
			)
		).sort();
		const added = nextScopes.filter((s) => !granted.includes(s));
		const scopesChange = JSON.stringify(nextScopes) !== JSON.stringify([...granted].sort());
		const offered = row.scope_catalog?.map((scope) => scope.name);
		const unknown = offered ? added.filter((s) => !offered.includes(s)) : [];
		if (unknown.length > 0) {
			return HttpResponse.json(
				{
					type: 'connect_session_unknown_scopes',
					status: 400,
					detail: 'Unknown scopes for the vendor.',
					unknown_scopes: unknown,
				},
				{ status: 400, headers: { 'Content-Type': 'application/problem+json' } },
			);
		}
		const resume = row.suspended && body.resume === true;
		const content = (rules: EditRuleView[]) =>
			JSON.stringify(rules.map(({ id: _id, ...rule }) => rule));
		const rulesChange = body.rules != null && content(result) !== content(today);
		if (!rulesChange && !scopesChange && !resume) {
			return HttpResponse.json(
				{ type: 'nothing_to_change', status: 422, detail: 'The edit changes nothing.' },
				{ status: 422, headers: { 'Content-Type': 'application/problem+json' } },
			);
		}
		if (body.rules) {
			const refused = ruleSchemaError(body.rules.set as BindingRule[]);
			if (refused) return refused;
		}
		if (body.apply && !scopesChange) {
			if (body.rules) {
				if (set && !set.curated) set.rules = body.rules.set as BindingRule[];
				else {
					replaceOperatorRules(row, body.rules.set as BindingRule[]);
					if (set) row.rule_set_id = null;
				}
			}
			if (resume) row.suspended = false;
			return HttpResponse.json(
				{
					session_id: `sess_applied_${row.id}`,
					approval_url: 'https://jentic.example.test/app/agents',
					poll_token: 'ptok_applied',
					resolved_flow: 'edit',
					revision_id: 'csr_1',
					status: 'applied',
					challenge: null,
				},
				{ status: 201 },
			);
		}
		const session = seedMockAgentConnectSession({
			agent_id: agentId,
			vendor_key: row.serves[0]?.api_vendor ?? 'mock',
			resolved_flow: 'edit',
			requested_by_actor_id: 'usr_mock_owner',
			reason: body.reason ?? null,
			edit: {
				binding: {
					agent_id: agentId,
					credential_id: row.credential_id,
					credential_name: row.name,
				},
				revision: { id: 'csr_1', number: 1 },
				current: {
					rules: today,
					rule_set: set
						? {
								id: set.rule_set_id,
								name: set.name,
								curated: set.curated,
								rules: today,
							}
						: null,
					suspended: row.suspended,
					granted_scopes: row.granted_scopes ?? null,
				},
				result: {
					target: set && !set.curated ? 'rule_set' : 'binding',
					rules: result,
					scopes: nextScopes,
					suspended: row.suspended && !resume,
				},
				widens_access: true,
				other_bound_agents: [],
				needs_vendor_consent: scopesChange,
			},
		});
		// Applying added scopes goes straight to the vendor sign-in.
		const consenting = body.apply === true;
		if (consenting) session.state = 'polling';
		return HttpResponse.json(
			{
				session_id: session.session_id,
				approval_url: `https://jentic.example.test/app/agents?approve=${session.session_id}`,
				poll_token: session.poll_token,
				resolved_flow: 'edit',
				revision_id: 'csr_1',
				status: consenting ? 'consenting' : 'pending',
				challenge: consenting
					? {
							kind: 'authorization_code',
							authorize_url: `https://vendor.example.test/oauth/authorize?edit=${session.session_id}`,
						}
					: null,
			},
			{ status: 201 },
		);
	}),
	http.put('/credentials/:cid/agents/:aid/permissions', async ({ params, request }) => {
		const row = credentialBindings.find(
			(b) => b.agent_id === params.aid && b.credential_id === params.cid,
		);
		if (!row) return new HttpResponse(null, { status: 404 });
		const rules = (await request.json()) as BindingRule[];
		const refused = ruleSchemaError(rules);
		if (refused) return refused;
		replaceOperatorRules(row, rules);
		return HttpResponse.json({ data: row.permissions });
	}),
	// Shared rule sets: the detail read and the binding attach/detach pointer.
	http.get('/permission-rule-sets/:rsid', ({ params }) => {
		const set = ruleSets.find((r) => r.rule_set_id === params.rsid);
		if (!set) return problemJson(404, 'rule_set_not_found', 'Rule set not found.');
		return HttpResponse.json({
			...set,
			binding_count: credentialBindings.filter((b) => b.rule_set_id === set.rule_set_id)
				.length,
		});
	}),
	http.put('/credentials/:cid/agents/:aid/rule-set', async ({ params, request }) => {
		const row = credentialBindings.find(
			(b) => b.agent_id === params.aid && b.credential_id === params.cid,
		);
		if (!row) {
			return problemJson(404, 'agent_binding_not_found', 'Binding not found.');
		}
		const refusal = bindingWriteRefusal(row.credential_id);
		if (refusal) return refusal;
		const body = (await request.json()) as { rule_set_id: string };
		if (!ruleSets.some((r) => r.rule_set_id === body.rule_set_id)) {
			return problemJson(404, 'rule_set_not_found', 'Rule set not found.');
		}
		row.rule_set_id = body.rule_set_id;
		return new HttpResponse(null, { status: 204 });
	}),
	// Idempotent detach: the inline rules (left untouched) apply again.
	http.delete('/credentials/:cid/agents/:aid/rule-set', ({ params }) => {
		const row = credentialBindings.find(
			(b) => b.agent_id === params.aid && b.credential_id === params.cid,
		);
		if (!row) {
			return problemJson(404, 'agent_binding_not_found', 'Binding not found.');
		}
		const refusal = bindingWriteRefusal(row.credential_id);
		if (refusal) return refusal;
		row.rule_set_id = null;
		return new HttpResponse(null, { status: 204 });
	}),
	// Broker dry-run against ONE binding's rules (`POST …/permissions:test`).
	// Unlike the toolkit-era mock there is NO vendor pooling — the direct
	// binding's own ordered list is the whole policy. Same evaluation
	// semantics: first match wins, condition-less allows are skipped,
	// operation-scoped rules need an operation id, no match ⇒ default deny.
	http.post('/credentials/:cid/agents/:aid/permissions\\:test', async ({ params, request }) => {
		const row = credentialBindings.find(
			(b) => b.agent_id === params.aid && b.credential_id === params.cid,
		);
		if (!row) return new HttpResponse(null, { status: 404 });
		const body = (await request.json()) as {
			method: string;
			path: string;
			operation_id?: string | null;
		};
		const method = body.method.toUpperCase();
		// An attached rule set is the binding's effective policy; its inline rules
		// are dormant (mirrors `test_agent_permissions`).
		const policy =
			row.rule_set_id != null
				? (ruleSets.find((r) => r.rule_set_id === row.rule_set_id)?.rules ?? [])
				: row.permissions;
		for (let i = 0; i < policy.length; i++) {
			const rule = policy[i];
			if (
				!rule.methods?.length &&
				!rule.path &&
				!rule.operations?.length &&
				rule.effect === 'allow'
			)
				continue;
			if (rule.methods?.length && !rule.methods.map((m) => m.toUpperCase()).includes(method))
				continue;
			if (rule.path != null && rule.path !== '') {
				const mode = rule.match_mode ?? 'regex';
				let matches = false;
				if (mode === 'prefix') matches = body.path.startsWith(rule.path);
				else if (mode === 'exact') matches = body.path === rule.path;
				else {
					try {
						// `^(?:…)$` mirrors Python's re.fullmatch.
						matches = new RegExp(`^(?:${rule.path})$`).test(body.path);
					} catch {
						matches = false;
					}
				}
				if (!matches) continue;
			}
			if (
				rule.operations?.length &&
				(body.operation_id == null || !rule.operations.includes(body.operation_id))
			)
				continue;
			return HttpResponse.json({
				allowed: rule.effect === 'allow',
				matched: true,
				effect: rule.effect,
				rule_index: i,
				is_system: Boolean(rule._system),
				credential_id: params.cid,
			});
		}
		return HttpResponse.json({
			allowed: false,
			matched: false,
			effect: null,
			rule_index: null,
			is_system: null,
			credential_id: null,
		});
	}),
];

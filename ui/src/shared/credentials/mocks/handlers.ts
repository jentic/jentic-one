import { http, HttpResponse } from 'msw';
import {
	CredentialType,
	type Credential,
	type CredentialCreateRequest,
	type CredentialUpdateRequest,
} from '@/shared/credentials/api';
import type {
	AmendCreateBody,
	AmendEditBody,
	ConfirmSessionBody,
	ConnectRequest,
	EditRuleView,
	ExistingCredential,
	PermissionRule,
	ReviewAgent,
	ReviewEdit,
	SessionRevision,
	ReviewProvenance,
	ReviewScheme,
	SessionStatus,
	StatusResponse,
	VendorAuthCapabilities,
	VendorSummary,
} from '@/shared/credentials/api/vendors-types';
import type { ApiResponse, CatalogEntryResponse } from '@/shared/api';
import { slugifyApiField } from '@/shared/lib/apiSlug';
import { apiScopeCovers } from '@/shared/credentials/lib/apiIdentity';

/** The mock caller: the agent's owner, who reviews its requests. */
const MOCK_REVIEWER_ID = 'usr_mock_owner';

/**
 * In-memory credentials store for MSW (mocked dev — Mode A — and browser/e2e
 * tests). Faithful to the real jentic-one contract: cursor-paginated list
 * envelope, redacted reads, one-time secret on create, connect → authorize_url.
 *
 * Tests can reset and seed this store via `resetCredentialsStore`.
 */
let store: Credential[] = [];
let seq = 0;

// When false, the mocked connect flow returns an authorize_url but never
// "completes" the connection (no provider_account_ref / updated_at bump). Lets
// e2e exercise the abandoned-connect path deterministically. Defaults to true
// so existing flows (mocked dev, other specs) still auto-complete.
let connectAutoCompletes = true;
const connectFlowCompletions = new Map<string, string>();

/** Toggle whether the mocked connect flow auto-completes. For tests. */
export function setConnectAutoCompletes(value: boolean): void {
	connectAutoCompletes = value;
}

function redact(body: CredentialCreateRequest, id: string, now: string): Credential {
	const details: Record<string, unknown> = {};
	if (body.type === 'api_key') {
		details.location = (body as { location?: string }).location ?? 'header';
		details.field_name = (body as { field_name?: string }).field_name;
		details.hint = '••••';
	} else if (body.type === 'bearer_token' || body.type === 'oauth2' || body.type === 'basic') {
		details.hint = '••••';
	}
	return {
		credential_id: id,
		name: body.name,
		type: body.type as CredentialType,
		provider: (body as { provider?: string }).provider ?? 'manual',
		// Omitted axes are wildcards: the backend stores NULL and serialises it as
		// `""` (the create flow saves unpinned, so `version` is usually omitted).
		// Canonicalised as the backend's `canonical_credential_scope` does:
		// vendor and name slugged, version only trimmed.
		api: {
			vendor: slugifyApiField(body.api.vendor),
			name: body.api.name?.trim() ? slugifyApiField(body.api.name) : '',
			version: body.api.version?.trim() ?? '',
		},
		active: true,
		details,
		provider_account_ref: null,
		created_at: now,
		updated_at: null,
		// No request body can set the marker; only an extension's seam call can.
		managed_by: null,
	};
}

function secretFor(body: CredentialCreateRequest): Record<string, unknown> {
	switch (body.type) {
		case 'bearer_token':
			return { token: (body as { token?: string }).token };
		case 'api_key':
			return { key: (body as { key?: string }).key };
		case 'basic':
			return {
				username: (body as { username?: string }).username,
				password: (body as { password?: string }).password,
			};
		case 'oauth2':
			return { client_secret: (body as { client_secret?: string }).client_secret };
		default:
			return {};
	}
}

/** Reset (and optionally seed) the mock store. For tests. */
export function resetCredentialsStore(seed: Credential[] = []): void {
	store = [...seed];
	seq = seed.length;
	connectAutoCompletes = true;
	connectFlowCompletions.clear();
}

/** Append credentials to the current store, keeping what is already there. */
export function seedMockCredentials(rows: Credential[]): void {
	store.push(...rows);
}

/** Test/mock seam: look up one stored credential, so another module's mock can
 * enrich a row that references it the way the backend does. */
export function findMockCredential(credentialId: string): Credential | undefined {
	return store.find((c) => c.credential_id === credentialId);
}

/** Build a redacted credential for seeding tests. */
export function makeMockCredential(overrides: Partial<Credential> = {}): Credential {
	seq += 1;
	return {
		credential_id: `cred_${seq}`,
		name: `Credential ${seq}`,
		type: CredentialType.BEARER_TOKEN,
		provider: 'manual',
		api: { vendor: 'acme', name: 'default', version: '1.0.0' },
		active: true,
		details: { hint: '••••' },
		provider_account_ref: null,
		created_at: '2026-01-01T00:00:00Z',
		updated_at: null,
		managed_by: null,
		...overrides,
	};
}

/**
 * The vault as an operator would find it after a few weeks of use — the seed
 * mocked dev starts from. `cred_slack_1` / `cred_github_1` are the ids the agents
 * fixture binds, and the only bound rows, so the inventory's `Unbound (N)` has
 * something to subtract; all five credential types appear; `cred_zendesk_legacy`
 * is deactivated. `resetCredentialsStore()` with no seed still empties the store.
 */
function devCredentialsSeed(): Credential[] {
	const base = {
		provider: 'static',
		active: true,
		provider_account_ref: null,
		updated_at: null,
		managed_by: null,
	} as const;
	return [
		{
			...base,
			credential_id: 'cred_slack_1',
			name: 'Slack bot token',
			type: CredentialType.BEARER_TOKEN,
			api: { vendor: 'slack.com', name: 'web-api', version: '1.0.0' },
			catalog_api_id: 'slack.com',
			details: { hint: '••••xoxb' },
			created_at: '2026-03-02T09:12:00Z',
		},
		{
			...base,
			credential_id: 'cred_github_1',
			name: 'GitHub PAT',
			type: CredentialType.BEARER_TOKEN,
			api: { vendor: 'github', name: 'github-api', version: '1.1.4' },
			catalog_api_id: 'github.com',
			details: { hint: '••••ghp7' },
			created_at: '2026-02-18T14:40:00Z',
			updated_at: '2026-07-01T08:05:00Z',
		},
		{
			...base,
			credential_id: 'cred_stripe_1',
			name: 'Stripe live key',
			type: CredentialType.API_KEY,
			api: { vendor: 'stripe', name: 'stripe-api', version: '2024-01-01' },
			catalog_api_id: 'stripe.com',
			details: { location: 'header', field_name: 'X-Api-Key', hint: '••••4242' },
			created_at: '2026-01-21T11:02:00Z',
		},
		{
			...base,
			credential_id: 'cred_nyt_1',
			name: 'NYT article search key',
			type: CredentialType.API_KEY,
			api: { vendor: 'nytimes.com', name: 'article_search', version: '1.0.0' },
			catalog_api_id: 'nytimes.com/article_search',
			details: { location: 'query', field_name: 'api-key', hint: '••••9f1c' },
			created_at: '2026-05-09T16:30:00Z',
		},
		{
			...base,
			credential_id: 'cred_bigco_1',
			name: 'BigCo reporting service account',
			type: CredentialType.BASIC,
			api: { vendor: 'bigco', name: 'big-api', version: '1' },
			details: { hint: 'svc-reporting / ••••' },
			created_at: '2026-04-14T07:55:00Z',
		},
		{
			...base,
			credential_id: 'cred_sheets_1',
			name: 'Google Sheets (Pipedream)',
			type: CredentialType.OAUTH2,
			provider: 'pipedream',
			// A managed grant that has been through Connect: the card reads
			// "Managed via Pipedream" and carries the Connected badge.
			provider_account_ref: 'apn_mock_sheets',
			api: { vendor: 'googleapis.com', name: 'sheets', version: 'v4' },
			details: { connected: true, scopes: ['spreadsheets.readonly'] },
			created_at: '2026-06-01T10:15:00Z',
			updated_at: '2026-08-22T09:00:00Z',
		},
		{
			...base,
			credential_id: 'cred_zoom_1',
			name: 'Zoom OAuth app',
			type: CredentialType.OAUTH2,
			provider: 'direct_oauth2',
			// Stored but never signed in, so the sign-in-needed path is on screen
			// (and the card's Connect button is the primary action).
			api: { vendor: 'zoom.us', name: 'default', version: '2.0.0' },
			details: {
				client_id: 'zoom-client-6f2a',
				token_url: 'https://zoom.us/oauth/token',
				grant_type: 'authorization_code',
				scopes: ['meeting:read', 'user:read'],
				connected: false,
			},
			created_at: '2026-08-30T13:20:00Z',
		},
		{
			...base,
			credential_id: 'cred_aws_1',
			name: 'AWS reporting signer',
			type: CredentialType.SIGV4,
			api: { vendor: 'amazonaws.com', name: 's3', version: '2006-03-01' },
			details: { aws_region: 'eu-west-1', aws_access_key_id: 'AKIA••••7QDX' },
			created_at: '2026-02-02T08:00:00Z',
		},
		{
			...base,
			credential_id: 'cred_zendesk_legacy',
			name: 'Retired Zendesk token',
			type: CredentialType.BEARER_TOKEN,
			active: false,
			api: { vendor: 'zendesk.com', name: 'support', version: '2.0.0' },
			details: { hint: '••••zd44' },
			created_at: '2025-11-11T12:00:00Z',
			updated_at: '2026-07-19T15:45:00Z',
		},
	];
}

resetCredentialsStore(devCredentialsSeed());

// ---------------------------------------------------------------------------
// Guided picker store: workspace APIs + their served OpenAPI specs, public
// catalog entries, and the canned specs we serve when the credential form
// fetches a catalog `spec_url`. All in-memory; reset/seed for tests.
// ---------------------------------------------------------------------------

export interface MockApiRow {
	row: ApiResponse;
	spec: Record<string, unknown>;
}

let apisStore: MockApiRow[] = [];
let catalogStore: { entry: CatalogEntryResponse }[] = [];
let catalogSpecStore: Record<string, Record<string, unknown>> = {};

/** Reset (and optionally seed) the picker stores. */
export function resetApisStore(
	apis: MockApiRow[] = [],
	catalog: { entry: CatalogEntryResponse; spec?: Record<string, unknown> }[] = [],
): void {
	apisStore = [...apis];
	catalogStore = catalog.map(({ entry }) => ({ entry: { ...entry } }));
	catalogSpecStore = {};
	for (const c of catalog) {
		if (c.spec && c.entry.spec_url) {
			// We index by the URL's final slug segment so handlers can route
			// without depending on the full URL parsing.
			const slug = c.entry.spec_url.split('/').slice(-2, -1)[0] ?? c.entry.api_id;
			catalogSpecStore[slug] = c.spec;
		}
	}
}

/** Build a mock workspace API row + spec. */
export function makeMockApi(
	overrides: Partial<{
		vendor: string;
		name: string;
		version: string;
		displayName: string;
		catalogApiId: string;
		securitySchemes: string[];
		spec: Record<string, unknown>;
	}> = {},
): MockApiRow {
	const vendor = overrides.vendor ?? 'acme';
	const name = overrides.name ?? 'default';
	const version = overrides.version ?? '1.0.0';
	const securitySchemes = overrides.securitySchemes ?? ['apiKey'];
	const spec =
		overrides.spec ??
		({
			openapi: '3.0.0',
			info: { title: overrides.displayName ?? vendor, version },
			servers: [{ url: 'https://api.example.com' }],
			components: {
				securitySchemes: {
					ApiKeyAuth: { type: 'apiKey', in: 'header', name: 'X-Api-Key' },
				},
			},
		} as Record<string, unknown>);
	return {
		row: {
			_links: { current_revision: null, revisions: '', self: '' },
			api: { vendor, name, version, host: 'api.example.com' },
			catalog_api_id: overrides.catalogApiId ?? null,
			created_at: '2026-01-01T00:00:00Z',
			updated_at: '2026-01-01T00:00:00Z',
			current_revision_id: 'rev_1',
			description: null,
			display_name: overrides.displayName ?? `${vendor}/${name}`,
			icon_url: null,
			operation_count: 1,
			revision_count: 1,
			security_schemes: securitySchemes,
		},
		spec,
	};
}

/** Build a mock catalog entry + its served spec. */
export function makeMockCatalogEntry(
	overrides: Partial<{
		apiId: string;
		vendor: string;
		path: string;
		registered: boolean;
		spec: Record<string, unknown>;
	}> = {},
): { entry: CatalogEntryResponse; spec: Record<string, unknown> } {
	const apiId = overrides.apiId ?? 'mock.example';
	const spec =
		overrides.spec ??
		({
			openapi: '3.0.0',
			info: { title: apiId, version: '1.0.0' },
			components: {
				securitySchemes: {
					Bearer: { type: 'http', scheme: 'bearer' },
				},
			},
		} as Record<string, unknown>);
	return {
		entry: {
			api_id: apiId,
			vendor: overrides.vendor ?? apiId.split('.')[0] ?? apiId,
			path: overrides.path ?? `${apiId}/main/1.0.0`,
			spec_url: `https://mock-spec.test/${apiId}/openapi.json`,
			registered: overrides.registered ?? false,
			_links: {
				self: '',
				operations: '',
				import: '',
				github: null,
			},
		},
		spec,
	};
}

// ---------------------------------------------------------------------------
// Agent-driven OAuth connect flow: vendors registry, per-vendor auth
// capabilities, and the connect-session lifecycle
// (`POST /integrations:connect` → review → `:confirm` → `/status` →
// `:cancel`). Faithful to the hardened wire contract: the review GET,
// `:confirm`, `/status`, and `:cancel` are ALL poll_token-gated, and a
// missing session or a token mismatch both surface as 403 problem+json
// (no session-id enumeration oracle). Reset/seed for tests via
// `resetConnectSessionsStore` and friends.
// ---------------------------------------------------------------------------

export interface MockConnectSession {
	session_id: string;
	poll_token: string;
	state: string;
	vendor_key: string;
	credential_id: string;
	/** Target agent; the session is agent-initiated when it also requested it. */
	agent_id: string | null;
	requested_by_actor_id: string;
	created_at: string;
	/**
	 * Whether the mock caller may act on the session without its poll token —
	 * the target agent's owner or an org admin. Default true; a test sets false
	 * to stand in for a caller who is neither.
	 */
	ownerCanAct: boolean;
	requested_scopes: string[];
	requested_permission_rules: PermissionRule[];
	/** How long the request asked the access to last, in seconds; null/absent = nothing. */
	requested_expires_in?: string | null;
	/** The idle limit the request asked for, in seconds. */
	requested_max_idle_period?: string | null;
	reason: string | null;
	/** Status served by `/status` polls. Tests flip it to drive terminal states. */
	status: StatusResponse;
	/** Captured `:confirm` request bodies, newest last — for assertions. */
	confirmBodies: ConfirmSessionBody[];
	/**
	 * The session's flow: a vendor challenge kind (default: the current mock
	 * challenge), `manual_api_key` / `manual_bearer` / `manual_basic`, or
	 * `awaiting_app` alongside `state: 'awaiting_app'`.
	 */
	resolved_flow?: string;
	target_kind?: 'vendor' | 'api';
	provenance?: ReviewProvenance | null;
	/** Review's agent; defaults to the target agent, owned by the mock caller. */
	agent?: ReviewAgent | null;
	scheme?: ReviewScheme | null;
	pinned_hosts?: string[] | null;
	/** The review digest `:confirm` must echo; a mismatch is 409 `review_stale`. */
	digest?: string;
	can_confirm?: boolean;
	existing_credentials?: ExistingCredential[];
	/**
	 * A problem `:confirm` answers with instead of succeeding, e.g.
	 * `scheme_changed` (which also ends the session, as the backend does).
	 */
	confirmProblem?: { status: number; type: string; endsSession?: boolean };
	/** How the session ended once its row went (`:reject`, `:cancel`, an existing credential). */
	outcome?: MockSessionOutcome;
	/** An edit session's review block; set, the session edits an existing binding. */
	edit?: ReviewEdit | null;
	/** An edit session's revision history (defaults to its current revision alone). */
	revisions?: SessionRevision[];
	/** A create session's current revision (defaults to revision 1); `:amend` moves it. */
	revision?: { id: string; number: number };
	/** When a human last rejected this agent's ask for the same target (the review shows it). */
	last_rejected_at?: string | null;
	/** The binding moved since an edit was opened; `:rebase` clears it. */
	stale?: boolean;
}

type MockSessionOutcome = 'rejected' | 'cancelled' | 'connected' | 'applied';

/** Sessions whose row went (`:reject`, `:cancel`, an existing credential), newest last. */
let endedConnectSessions: MockConnectSession[] = [];

let connectSessionsStore: MockConnectSession[] = [];
let connectSessionSeq = 0;
let vendorsStore: VendorSummary[] = [];
let vendorCapabilitiesStore: Record<string, VendorAuthCapabilities> = {};
// Which challenge shape `:confirm` answers with. Device is the default —
// it's the flow the wizard's awaiting step renders most of.
let confirmChallengeKind: 'device_authorization' | 'authorization_code' = 'device_authorization';

/** Reset the connect-session mock state (sessions, vendors, capabilities). */
export function resetConnectSessionsStore(): void {
	connectSessionsStore = [];
	endedConnectSessions = [];
	connectSessionSeq = 0;
	vendorsStore = [];
	vendorCapabilitiesStore = {};
	confirmChallengeKind = 'device_authorization';
}

/** Seed the `/vendors` registry. */
function setMockVendors(vendors: VendorSummary[]): void {
	vendorsStore = [...vendors];
}

/** Seed a vendor's `/vendors/{key}/auth-capabilities` payload. */
function setMockVendorCapabilities(key: string, caps: VendorAuthCapabilities): void {
	vendorCapabilitiesStore[key] = caps;
}

/** Choose which challenge shape `:confirm` returns. */
function setMockConfirmChallengeKind(kind: 'device_authorization' | 'authorization_code'): void {
	confirmChallengeKind = kind;
}

/** Read the session store (e.g. to assert captured `:confirm` bodies). */
export function getMockConnectSessions(): readonly MockConnectSession[] {
	return connectSessionsStore;
}

/** Sessions whose row went, with their `outcome` — for assertions. */
export function getEndedMockConnectSessions(): readonly MockConnectSession[] {
	return endedConnectSessions;
}

/** End a session the way `_mark_terminal` does: the row and its pending credential go. */
function endMockConnectSession(session: MockConnectSession, outcome: MockSessionOutcome): void {
	connectSessionsStore = connectSessionsStore.filter((s) => s.session_id !== session.session_id);
	// An edit's credential is the live one: only a create session takes its own with it.
	if (!session.edit) store = store.filter((c) => c.credential_id !== session.credential_id);
	endedConnectSessions.push({ ...session, outcome });
}

/** Drive a session's `/status` poll result (e.g. flip it to a terminal state). */
function setMockConnectSessionStatus(
	sessionId: string,
	status: Partial<StatusResponse> & { status: SessionStatus },
): void {
	const session = connectSessionsStore.find((s) => s.session_id === sessionId);
	if (!session) return;
	session.status = { ...session.status, ...status };
}

const problem = (
	status: number,
	title: string,
	detail: string,
	type = 'about:blank',
	extensions: Record<string, unknown> = {},
) =>
	HttpResponse.json(
		{ type, title, detail, status, instance: null, ...extensions },
		{ status, headers: { 'Content-Type': 'application/problem+json' } },
	);

/** The secret-collecting `:confirm` kind of a `manual_*` flow. */
const MANUAL_CONFIRM_KINDS: Record<string, string> = {
	manual_api_key: 'api_key',
	manual_bearer: 'bearer',
	manual_basic: 'basic',
};

/** `:confirm` kinds a session accepts, mirroring the backend's `_allowed_confirm_kinds`. */
function allowedConfirmKinds(session: MockConnectSession): string[] {
	if (session.edit) return ['edit'];
	const primary =
		session.state === 'awaiting_app'
			? 'own_oauth_client'
			: (MANUAL_CONFIRM_KINDS[session.resolved_flow ?? ''] ?? 'oauth');
	return [primary, 'existing_credential'];
}

function createRevision(session: MockConnectSession): { id: string; number: number } {
	return session.revision ?? { id: `csr_${session.session_id}_1`, number: 1 };
}

function reviewDigest(session: MockConnectSession): string {
	return session.digest ?? `dig_${session.session_id}`;
}

function reviewAgent(session: MockConnectSession): ReviewAgent | null {
	if (session.agent !== undefined) return session.agent;
	if (!session.agent_id) return null;
	return { agent_id: session.agent_id, name: null, owner_id: 'usr_mock_owner', status: 'active' };
}

/**
 * Gate shared by the session-scoped routes: the poll token when one is sent,
 * otherwise the owner / org-admin path (`ownerCanAct`). Missing session, token
 * mismatch and a token-less caller who is neither are indistinguishable on the
 * wire (all 403), matching the backend's enumeration-oracle guard.
 */
function gateSession(
	sessionId: string | readonly string[] | undefined,
	requestUrl: string,
): MockConnectSession | ReturnType<typeof problem> {
	const id = String(sessionId);
	const token = new URL(requestUrl).searchParams.get('poll_token');
	const session = connectSessionsStore.find((s) => s.session_id === id);
	const allowed = session && (token ? token === session.poll_token : session.ownerCanAct);
	if (!session || !allowed) {
		return problem(403, 'Forbidden', 'Unknown session or invalid poll token.');
	}
	return session;
}

/**
 * Seed an agent-initiated connect session (the agent is both target and
 * requester), as an agent's `jentic connect` leaves one — for the "waiting for
 * you" signals and the token-less approve path. Returns the stored row.
 */
// Never reset: a seeded id is unique across tests, so a late request from a
// previous test's unmounted dialog can never land on this test's session.
let agentConnectSeedSeq = 0;

export function seedMockAgentConnectSession(
	overrides: Partial<MockConnectSession> & { agent_id: string; vendor_key: string },
): MockConnectSession {
	agentConnectSeedSeq += 1;
	const pending = makeMockCredential({
		name: `${overrides.vendor_key} (connecting…)`,
		type: CredentialType.OAUTH2,
		provider: 'direct_oauth2',
		api: { vendor: overrides.vendor_key, name: 'default', version: '1.0.0' },
		details: { grant_type: 'authorization_code', connected: false },
	});
	// An edit works on the live credential; only a create mints a pending one.
	if (!overrides.edit) store.push(pending);
	const row: MockConnectSession = {
		session_id: `sess_agent_${agentConnectSeedSeq}`,
		poll_token: `ptok_agent_${agentConnectSeedSeq}`,
		state: 'created',
		credential_id: overrides.edit?.binding.credential_id ?? pending.credential_id,
		requested_by_actor_id: overrides.agent_id,
		created_at: new Date().toISOString(),
		ownerCanAct: true,
		requested_scopes: [],
		requested_permission_rules: [],
		reason: null,
		status: {
			status: 'pending',
			connected_as: null,
			credential_id: null,
			bound_scopes: null,
			error_code: null,
		},
		confirmBodies: [],
		...overrides,
	};
	connectSessionsStore.push(row);
	return row;
}

function isMockSession(v: unknown): v is MockConnectSession {
	return typeof v === 'object' && v != null && 'poll_token' in v;
}

const connectSessionsHandlers = [
	http.get('/vendors', () => HttpResponse.json({ data: vendorsStore })),

	http.get('/vendors/:key/auth-capabilities', ({ params }) => {
		const key = String(params.key);
		const caps = vendorCapabilitiesStore[key];
		if (caps) return HttpResponse.json(caps);
		// Default: a scope-less vendor advertising the current mock flow —
		// enough for the wizard to run end to end without per-test stubs.
		return HttpResponse.json({
			vendor: key,
			display_name: key,
			flows: [{ kind: confirmChallengeKind }],
			scopes: [],
		} satisfies VendorAuthCapabilities);
	}),

	http.post('/integrations:connect', async ({ request }) => {
		const body = (await request.json()) as ConnectRequest;
		connectSessionSeq += 1;
		const sessionId = `sess_mock_${connectSessionSeq}`;
		const pollToken = `ptok_mock_${connectSessionSeq}`;
		// The backend mints the pending credential row at `:connect` time —
		// mirror it so the credentials list shows the pending shell.
		const pendingCredential = makeMockCredential({
			name: `${body.vendor} (connecting…)`,
			type: CredentialType.OAUTH2,
			provider: 'direct_oauth2',
			api: { vendor: body.vendor, name: 'default', version: '1.0.0' },
			details: { grant_type: 'device_code', connected: false },
		});
		store.push(pendingCredential);
		const credentialId = pendingCredential.credential_id;
		connectSessionsStore.push({
			session_id: sessionId,
			poll_token: pollToken,
			state: 'created',
			vendor_key: body.vendor,
			credential_id: credentialId,
			agent_id: body.agent_id ?? null,
			requested_by_actor_id: body.agent_id ?? 'usr_mock_owner',
			created_at: new Date().toISOString(),
			// A session with no target agent has no owner path: only its
			// poll token (or an org admin) opens it.
			ownerCanAct: body.agent_id != null,
			requested_scopes: body.requested_scopes ?? [],
			requested_permission_rules: [],
			reason: null,
			status: {
				status: 'pending',
				connected_as: null,
				credential_id: null,
				bound_scopes: null,
				error_code: null,
			},
			confirmBodies: [],
		});
		return HttpResponse.json(
			{
				session_id: sessionId,
				// The real backend emits an absolute URL to the SPA's
				// Agents page carrying only the session id (no poll token);
				// an absolute mock URL keeps the shape without hardcoding
				// the client's basename here.
				approval_url: `https://jentic.example.test/app/agents?approve=${sessionId}`,
				poll_token: pollToken,
				resolved_flow: confirmChallengeKind,
				revision_id: `csr_${sessionId}_1`,
			},
			{ status: 201 },
		);
	}),

	// The list never carries the poll token. Scoping is not modelled: the mock
	// caller sees every session, as an org admin would.
	http.get('/connect-sessions', ({ request }) => {
		const state = new URL(request.url).searchParams.get('state');
		const rows = connectSessionsStore.filter((s) => !state || s.state === state);
		return HttpResponse.json({
			data: rows.map((s) => ({
				session_id: s.session_id,
				state: s.state,
				vendor_key: s.vendor_key,
				vendor_display_name:
					vendorCapabilitiesStore[s.vendor_key]?.display_name ?? s.vendor_key,
				agent_id: s.agent_id,
				requested_by_actor_id: s.requested_by_actor_id,
				reason: s.reason,
				connected_as: null,
				error_code: null,
				created_at: s.created_at,
				credential_id: s.credential_id,
				intent: s.edit ? 'edit' : 'create',
			})),
			has_more: false,
			next_cursor: null,
		});
	}),

	http.get('/connect-sessions/:sessionId', ({ params, request }) => {
		const gated = gateSession(params.sessionId, request.url);
		if (!isMockSession(gated)) return gated;
		const caps = vendorCapabilitiesStore[gated.vendor_key];
		const requested = new Set(gated.requested_scopes);
		return HttpResponse.json({
			session_id: gated.session_id,
			state: gated.state,
			vendor_key: gated.vendor_key,
			vendor_display_name: caps?.display_name ?? gated.vendor_key,
			resolved_flow: gated.resolved_flow ?? confirmChallengeKind,
			target_kind: gated.target_kind ?? 'vendor',
			requested_scopes: gated.requested_scopes,
			requested_expires_in: gated.requested_expires_in ?? null,
			requested_max_idle_period: gated.requested_max_idle_period ?? null,
			provenance: gated.provenance ?? null,
			agent: reviewAgent(gated),
			scheme: gated.scheme ?? null,
			pinned_hosts: gated.pinned_hosts ?? null,
			digest: reviewDigest(gated),
			revision: gated.edit?.revision ?? createRevision(gated),
			edit: gated.edit ?? null,
			last_rejected_at: gated.last_rejected_at ?? null,
			stale: gated.stale ?? false,
			can_confirm: gated.can_confirm ?? true,
			existing_credentials: gated.existing_credentials ?? [],
			requested_by_actor_id: gated.requested_by_actor_id,
			scopes: (caps?.scopes ?? []).map((s) => ({
				name: s.name,
				classification: s.classification,
				default: s.default,
				requested: requested.has(s.name),
				description: s.description,
			})),
			reason: gated.reason,
			requested_permission_rules: gated.requested_permission_rules,
			api_reference: { vendor: gated.vendor_key, name: gated.vendor_key, version: '1.0.0' },
		});
	}),

	// An edit's reviewer changing the request: a new revision recorded as theirs.
	// Bringing a stale edit up to date: a new revision, and no longer stale.
	http.post('/connect-sessions/:sessionId\\:rebase', ({ params, request }) => {
		const gated = gateSession(params.sessionId, request.url);
		if (!isMockSession(gated)) return gated;
		const edit = gated.edit;
		if (!edit) return new HttpResponse(null, { status: 400 });
		const number = edit.revision.number + 1;
		gated.stale = false;
		gated.edit = { ...edit, revision: { id: `csr_${gated.session_id}_${number}`, number } };
		return HttpResponse.json({
			session_id: gated.session_id,
			revision_id: gated.edit.revision.id,
			revision_number: number,
		});
	}),

	http.post('/connect-sessions/:sessionId\\:amend', async ({ params, request }) => {
		const gated = gateSession(params.sessionId, request.url);
		if (!isMockSession(gated)) return gated;
		const edit = gated.edit;
		if (!edit) {
			// A new connection request: the rules sent replace the ask (and the digest).
			const body = (await request.json()) as AmendCreateBody;
			const number = createRevision(gated).number + 1;
			gated.revision = { id: `csr_${gated.session_id}_${number}`, number };
			gated.digest = `dig_${gated.session_id}_${number}`;
			if (body.requested_permission_rules) {
				gated.requested_permission_rules = body.requested_permission_rules;
			}
			return HttpResponse.json({
				session_id: gated.session_id,
				revision_id: gated.revision.id,
				revision_number: number,
			});
		}
		const body = (await request.json()) as AmendEditBody;
		const granted = edit.current.granted_scopes ?? [];
		// A rule the binding has keeps its id; one the agent asked for keeps who asked.
		const key = (r: PermissionRule) =>
			JSON.stringify([r.effect, r.methods ?? null, r.path ?? null, r.match_mode ?? 'regex']);
		const own = new Map(edit.current.rules.map((r) => [key(r), r]));
		const asked = new Map(edit.result.rules.filter((r) => r.added_by).map((r) => [key(r), r]));
		const rules: EditRuleView[] = body.rules
			? body.rules.set.map((rule) => {
					const mine = own.get(key(rule));
					if (mine) return { ...rule, id: mine.id, added_by: null };
					return {
						...rule,
						id: null,
						added_by: asked.get(key(rule))?.added_by ?? MOCK_REVIEWER_ID,
					};
				})
			: edit.result.rules;
		const scopes = body.scopes ? [...body.scopes.set].sort() : edit.result.scopes;
		const notes = { ...(edit.result.scope_notes ?? {}) };
		for (const scope of scopes.filter((s) => !granted.includes(s))) {
			notes[scope] ??= { added_by: MOCK_REVIEWER_ID, comment: null };
		}
		const number = edit.revision.number + 1;
		gated.edit = {
			...edit,
			revision: { id: `csr_${gated.session_id}_${number}`, number },
			result: { ...edit.result, rules, scopes, scope_notes: notes },
			needs_vendor_consent: JSON.stringify([...granted].sort()) !== JSON.stringify(scopes),
		};
		return HttpResponse.json({
			session_id: gated.session_id,
			revision_id: gated.edit.revision.id,
			revision_number: number,
		});
	}),

	// Paged like the route: the client asks for one page at a time and follows
	// `next_cursor`, so a mock that always answers `has_more: false` leaves
	// that loop unexercised — which is how the client came to discard it.
	http.get('/connect-sessions/:sessionId/revisions', ({ params, request }) => {
		const gated = gateSession(params.sessionId, request.url);
		if (!isMockSession(gated)) return gated;
		const current = gated.edit?.revision ?? createRevision(gated);
		const all = gated.revisions ?? [
			{
				id: current.id,
				number: current.number,
				created_by: gated.requested_by_actor_id,
				created_at: gated.created_at,
				proposal: {},
				result: gated.edit?.result ?? {
					rules: gated.requested_permission_rules,
					scopes: gated.requested_scopes,
				},
			},
		];
		const url = new URL(request.url);
		const limit = Number(url.searchParams.get('limit') ?? 50);
		const cursor = url.searchParams.get('cursor');
		const after = cursor ? all.findIndex((r) => r.id === atob(cursor)) + 1 : 0;
		const page = all.slice(after, after + limit);
		const has_more = after + page.length < all.length;
		return HttpResponse.json({
			limit,
			has_more,
			next_cursor: has_more && page.length > 0 ? btoa(page[page.length - 1].id) : null,
			data: page,
		});
	}),

	http.post('/connect-sessions/:sessionId\\:confirm', async ({ params, request }) => {
		const gated = gateSession(params.sessionId, request.url);
		if (!isMockSession(gated)) return gated;
		const body = (await request.json()) as ConfirmSessionBody;
		gated.confirmBodies.push(body);
		if (gated.confirmProblem) {
			const { status, type, endsSession } = gated.confirmProblem;
			if (endsSession) {
				connectSessionsStore = connectSessionsStore.filter(
					(s) => s.session_id !== gated.session_id,
				);
			}
			return problem(status, type, `Mock ${type}.`, type);
		}
		const kind = body.kind ?? 'oauth';
		const allowed = allowedConfirmKinds(gated);
		if (!allowed.includes(kind)) {
			return problem(400, 'Bad Request', 'Confirm kind mismatch.', 'confirm_kind_mismatch', {
				allowed_kinds: allowed,
			});
		}
		if (body.kind === 'edit') {
			const editBlock = gated.edit;
			if (!editBlock)
				return problem(400, 'Bad Request', 'Not an edit.', 'confirm_kind_mismatch');
			if (body.revision_id !== editBlock.revision.id) {
				return problem(409, 'Conflict', 'The request changed.', 'revision_changed', {
					current_revision_id: editBlock.revision.id,
				});
			}
			const granted = [...(editBlock.current.granted_scopes ?? [])].sort();
			const confirmed = body.confirmed_scopes ? [...body.confirmed_scopes].sort() : granted;
			if (JSON.stringify(confirmed) !== JSON.stringify(granted)) {
				// Scopes added or removed: the vendor sign-in for the new set runs
				// first; the change applies with the grant.
				gated.state = 'polling';
				return HttpResponse.json({
					kind: 'authorization_code',
					authorize_url: `https://vendor.example.test/oauth/authorize?edit=${gated.session_id}`,
				});
			}
			endMockConnectSession(gated, 'applied');
			return HttpResponse.json({ kind: 'connected', credential_id: gated.credential_id });
		}
		// Checked when given; required for every non-OAuth variant.
		const needsReview = kind !== 'oauth' || gated.target_kind === 'api';
		if (needsReview || ('digest' in body && body.digest != null)) {
			const expected = reviewAgent(gated)?.agent_id ?? null;
			if (
				body.digest !== reviewDigest(gated) ||
				(body.expected_agent_id ?? null) !== expected
			) {
				return problem(409, 'Conflict', 'The review is stale.', 'review_stale');
			}
		}
		if (needsReview && body.permission_rules.length === 0) {
			return problem(422, 'Unprocessable Entity', 'Rules required.', 'rules_required');
		}
		if (kind === 'existing_credential') {
			const credentialId = (body as { credential_id: string }).credential_id;
			const candidate = (gated.existing_credentials ?? []).find(
				(c) => c.credential_id === credentialId,
			);
			if (!candidate) {
				return problem(
					404,
					'Not Found',
					'No such credential.',
					'existing_credential_not_found',
				);
			}
			if (!candidate.can_bind) {
				return problem(
					409,
					'Conflict',
					'Granted scopes too narrow.',
					'insufficient_granted_scopes',
					{
						missing_scopes: candidate.missing_scopes ?? [],
					},
				);
			}
			if (candidate.needs_vendor_consent && (candidate.missing_scopes ?? []).length > 0) {
				// The vendor is asked for the missing scopes first; the session
				// binds the credential once that grant lands.
				gated.state = 'polling';
				return HttpResponse.json({
					kind: 'authorization_code',
					authorize_url: `https://vendor.example.test/oauth/authorize?consent=${credentialId}`,
				});
			}
			// The session's own pending credential is not needed; it takes the
			// session row with it.
			endMockConnectSession(gated, 'connected');
			return HttpResponse.json({ kind: 'connected', credential_id: credentialId });
		}
		if (kind === 'api_key' || kind === 'bearer' || kind === 'basic') {
			gated.state = 'connected';
			gated.status = {
				...gated.status,
				status: 'connected',
				credential_id: gated.credential_id,
			};
			return HttpResponse.json({ kind: 'connected', credential_id: gated.credential_id });
		}
		if (kind === 'own_oauth_client') {
			gated.state = 'polling';
			gated.resolved_flow = 'authorization_code';
			gated.status = { ...gated.status, status: 'polling' };
			return HttpResponse.json({
				kind: 'authorization_code',
				authorize_url: `https://vendor.example.test/oauth/authorize?session=${gated.session_id}`,
			});
		}
		gated.state = 'polling';
		gated.status = { ...gated.status, status: 'polling' };
		if (confirmChallengeKind === 'authorization_code') {
			return HttpResponse.json({
				kind: 'authorization_code',
				authorize_url: `https://vendor.example.test/oauth/authorize?session=${gated.session_id}`,
			});
		}
		return HttpResponse.json({
			kind: 'device_authorization',
			user_code: 'MOCK-1234',
			verification_uri: 'https://vendor.example.test/device',
			verification_uri_complete: null,
			poll_interval_seconds: 1,
		});
	}),

	http.get('/connect-sessions/:sessionId/status', ({ params, request }) => {
		if (!connectSessionsStore.some((s) => s.session_id === String(params.sessionId))) {
			return undefined;
		}
		const gated = gateSession(params.sessionId, request.url);
		if (!isMockSession(gated)) return gated;
		return HttpResponse.json(gated.status);
	}),

	http.get('/connect-sessions/:sessionId/status', ({ params, request }) => {
		const ended = endedConnectSessions.find((s) => s.session_id === String(params.sessionId));
		if (!ended || new URL(request.url).searchParams.get('poll_token') !== ended.poll_token) {
			return problem(
				403,
				'Forbidden',
				'Unknown session or invalid poll token.',
				'invalid_poll_token',
			);
		}
		return HttpResponse.json(
			ended.outcome === 'applied' || ended.outcome === 'connected'
				? { ...ended.status, status: ended.outcome, error_code: null }
				: { ...ended.status, status: 'failed', error_code: ended.outcome },
		);
	}),

	http.post('/connect-sessions/:sessionId\\:cancel', ({ params, request }) => {
		const gated = gateSession(params.sessionId, request.url);
		if (!isMockSession(gated)) return gated;
		// Cancel cascades the session AND its pending credential, like the
		// backend's `_mark_terminal` unhappy path.
		endMockConnectSession(gated, 'cancelled');
		return new HttpResponse(null, { status: 204 });
	}),

	// Owner / org admin only: no poll-token path, so a token on the query is
	// ignored and a caller who is neither gets the uniform 403.
	http.post('/connect-sessions/:sessionId\\:reject', ({ params }) => {
		const session = connectSessionsStore.find((s) => s.session_id === String(params.sessionId));
		if (!session || !session.ownerCanAct) {
			return problem(
				403,
				'Forbidden',
				'Unknown session or invalid poll token.',
				'invalid_poll_token',
			);
		}
		endMockConnectSession(session, 'rejected');
		return new HttpResponse(null, { status: 204 });
	}),
];

/**
 * Test-only hooks the mocked e2e specs drive via `window` (seed deterministic
 * fixtures, then clear caches). Aggregated by the shared MSW root
 * (`src/mocks/handlers.ts` → `installE2eTestHooks`) so the app root stays
 * module-agnostic — never imported by `main.tsx` directly. DEV + MSW only;
 * tree-shaken from production builds.
 */
export const credentialsE2eHooks = {
	resetCredentialsStore,
	resetApisStore,
	makeMockApi,
	makeMockCredential,
	setConnectAutoCompletes,
	resetConnectSessionsStore,
	setMockVendors,
	setMockVendorCapabilities,
	setMockConfirmChallengeKind,
	setMockConnectSessionStatus,
	seedMockAgentConnectSession,
};

export const credentialsHandlers = [
	http.get('/credentials', ({ request }) => {
		const url = new URL(request.url);
		const vendor = url.searchParams.get('vendor');
		const filtered = vendor ? store.filter((c) => c.api.vendor === vendor) : store;
		return HttpResponse.json({
			data: filtered,
			has_more: false,
			next_cursor: null,
		});
	}),

	http.post('/credentials', async ({ request }) => {
		const body = (await request.json()) as CredentialCreateRequest;
		// Mirror the backend's identity guard (`_canonical_api_scope`, #746): a `/`
		// in api.name/version reads as a spec path and is rejected, not slugged.
		for (const [axis, value] of [
			['name', body.api?.name],
			['version', body.api?.version],
		] as const) {
			if (value && value.includes('/')) {
				return HttpResponse.json(
					{
						type: 'invalid_credential_input',
						status: 400,
						title: 'Bad Request',
						detail: `api.${axis} '${value}' is not an identity — it looks like a spec path`,
						instance: '/credentials',
					},
					{ status: 400, headers: { 'Content-Type': 'application/problem+json' } },
				);
			}
		}
		seq += 1;
		const id = `cred_${seq}`;
		const now = new Date().toISOString();
		const credential = redact(body, id, now);
		store.push(credential);
		// The backend's advisory check runs on the CANONICAL scope, so a vendor
		// typed as `nytimes.com` matches APIs stored under `nytimes-com`. Only
		// judged when this store holds the workspace APIs (a test seeded them).
		const covered = apisStore.some(({ row }) => apiScopeCovers(credential.api, row.api));
		const warnings =
			apisStore.length > 0 && !covered
				? [
						`API scope '${credential.api.vendor}/${credential.api.name || '*'}/${credential.api.version || '*'}' matches no imported API — executions using this credential will fail.`,
					]
				: null;
		return HttpResponse.json(
			{ credential, secret: secretFor(body), warnings },
			{ status: 201 },
		);
	}),

	http.get('/credentials/providers', () => {
		return HttpResponse.json({
			providers: [
				{
					id: 'static',
					label: 'Static',
					managed: false,
					types: ['bearer_token', 'api_key', 'basic', 'oauth2'],
					configured: true,
					callback_url: null,
				},
				{
					id: 'direct_oauth2',
					label: 'Direct Oauth2',
					managed: true,
					types: ['oauth2'],
					configured: true,
					callback_url: 'http://localhost:8000/credentials/oauth/callback',
				},
			],
		});
	}),

	http.get('/credentials/:id/connect/:flowId/status', ({ params }) => {
		const cred = store.find((c) => c.credential_id === String(params.id));
		const completion = connectFlowCompletions.get(String(params.flowId));
		return HttpResponse.json({
			status: cred && completion && completion === cred.updated_at ? 'connected' : 'pending',
		});
	}),

	http.get('/credentials/:id', ({ params }) => {
		const cred = store.find((c) => c.credential_id === params.id);
		if (!cred) return new HttpResponse(null, { status: 404 });
		return HttpResponse.json(cred);
	}),

	http.patch('/credentials/:id', async ({ params, request }) => {
		const idx = store.findIndex((c) => c.credential_id === params.id);
		if (idx === -1) return new HttpResponse(null, { status: 404 });
		const body = (await request.json()) as CredentialUpdateRequest & {
			field_name?: string;
			location?: string;
			key?: string;
			token?: string;
			client_secret?: string;
			password?: string;
		};
		const cur = store[idx];
		// An extension-managed credential is changed only through the extension.
		if (cur.managed_by != null) {
			return HttpResponse.json({ type: 'credential_managed' }, { status: 409 });
		}
		const det = (cur.details ?? {}) as { field_name?: string; location?: string };
		// field_name/location are immutable after create (#589): a *changed*
		// value is rejected; a matching echo is tolerated as a no-op.
		if (body.field_name !== undefined && body.field_name !== det.field_name) {
			return HttpResponse.json({ type: 'immutable_field' }, { status: 409 });
		}
		if (body.location !== undefined && body.location !== det.location) {
			return HttpResponse.json({ type: 'immutable_field' }, { status: 409 });
		}
		// updated_at moves iff something was actually persisted (#739).
		const changed =
			body.name !== undefined ||
			body.active !== undefined ||
			body.server_variables !== undefined ||
			body.key !== undefined ||
			body.token !== undefined ||
			body.client_secret !== undefined ||
			body.password !== undefined;
		const next: Credential = {
			...cur,
			name: (body as { name?: string }).name ?? cur.name,
			active: (body as { active?: boolean }).active ?? cur.active,
			...(changed ? { updated_at: new Date().toISOString() } : {}),
		};
		store[idx] = next;
		return HttpResponse.json(next);
	}),

	http.delete('/credentials/:id', ({ params }) => {
		// A managed credential is deletable here by an `org:admin` only — which
		// the mocked viewer is (`src/mocks/handlers.ts`), so the delete proceeds.
		const before = store.length;
		store = store.filter((c) => c.credential_id !== params.id);
		if (store.length === before) return new HttpResponse(null, { status: 404 });
		return new HttpResponse(null, { status: 204 });
	}),

	http.post('/credentials/:id/connect', async ({ params }) => {
		const id = String(params.id);
		const flowId = `flow_${++seq}`;
		const cred = store.find((c) => c.credential_id === id);
		const managed = cred?.provider === 'pipedream';

		// Simulate the user completing the hosted sign-in: shortly after the
		// connect link is opened, the backend callback would persist the
		// connection. We mirror that here so the page's poll observes a result.
		// Skipped when `connectAutoCompletes` is off, so tests can exercise the
		// abandoned-connect (cancel/timeout) path.
		if (connectAutoCompletes) {
			setTimeout(() => {
				const target = store.find((c) => c.credential_id === id);
				if (target) {
					target.provider_account_ref = managed ? `apn_${seq}_mock` : 'connected';
					target.details = { ...(target.details ?? {}), connected: true };
					target.updated_at = new Date().toISOString();
					connectFlowCompletions.set(flowId, target.updated_at);
				}
			}, 600);
		}

		const authorizeUrl = managed
			? `https://pipedream.com/connect/mock-token?credential=${id}`
			: `https://provider.example.com/oauth/authorize?credential=${id}&state=mock-state`;
		return HttpResponse.json({
			kind: 'authorization_code',
			flow_id: flowId,
			authorize_url: authorizeUrl,
			state: 'mock-state',
		});
	}),

	// ---------------------------------------------------------------------------
	// Guided add-credential flow: workspace APIs (`/apis`), catalog
	// (`/catalog`), per-API OpenAPI doc (`/apis/.../openapi`), catalog import
	// (`/catalog/{id}:import`), and an in-memory passthrough for the catalog
	// `spec_url` so tests run offline.
	//
	// These handlers cooperate with the discover module's `/apis` + `/catalog`
	// mocks: when the credentials picker store is empty (the default), each
	// handler `return`s `undefined` so MSW falls through to the next matcher
	// (discover's). When a test seeds via `resetApisStore([...], [...])`, our
	// handlers respond and the seeded data flows into the picker.
	// ---------------------------------------------------------------------------
	http.get('/apis', () => {
		if (apisStore.length === 0) return undefined;
		return HttpResponse.json({
			data: apisStore.map(({ row }) => row),
			has_more: false,
			next_cursor: null,
		});
	}),

	http.get('/apis/:vendor/:name/:version/openapi', ({ params }) => {
		if (apisStore.length === 0) return undefined;
		const key = `${params.vendor}/${params.name}/${params.version}`;
		const entry = apisStore.find(
			(a) => `${a.row.api.vendor}/${a.row.api.name}/${a.row.api.version}` === key,
		);
		if (!entry) return new HttpResponse(null, { status: 404 });
		return HttpResponse.json(entry.spec);
	}),

	http.get('/catalog', ({ request }) => {
		if (catalogStore.length === 0) return undefined;
		const url = new URL(request.url);
		const q = (url.searchParams.get('q') ?? '').trim().toLowerCase();
		const filtered = catalogStore.filter((e) => {
			if (!q) return true;
			return [e.entry.api_id, e.entry.vendor, e.entry.path]
				.filter(Boolean)
				.some((v) => String(v).toLowerCase().includes(q));
		});
		return HttpResponse.json({
			data: filtered.map((c) => c.entry),
			catalog_total: catalogStore.length,
			registered_count: catalogStore.filter((c) => c.entry.registered).length,
			has_more: false,
			next_cursor: null,
		});
	}),

	http.get('/catalog/:apiId', ({ params }) => {
		if (catalogStore.length === 0) return undefined;
		const entry = catalogStore.find((c) => c.entry.api_id === params.apiId);
		if (!entry) return new HttpResponse(null, { status: 404 });
		return HttpResponse.json(entry.entry);
	}),

	http.post('/catalog/:apiId\\:import', ({ params }) => {
		if (catalogStore.length === 0) return undefined;
		const entry = catalogStore.find((c) => c.entry.api_id === params.apiId);
		if (!entry) return new HttpResponse(null, { status: 404 });
		entry.entry.registered = true;
		// Mirror the real `ApiImportResponse` shape ({ job_id, status, _links })
		// so this mock can't mask a future shape mismatch.
		return HttpResponse.json(
			{
				job_id: 'mock-import-job',
				status: 'queued',
				_links: { self: `/jobs/mock-import-job` },
			},
			{ status: 202 },
		);
	}),

	// Catalog spec URLs are public-internet (raw.githubusercontent.com in prod).
	// The mock store keeps a canned spec per URL so the picker hook resolves
	// schemes offline in tests.
	http.get('https://mock-spec.test/:slug/openapi.json', ({ params }) => {
		const spec = catalogSpecStore[String(params.slug)];
		if (!spec) return new HttpResponse(null, { status: 404 });
		return HttpResponse.json(spec);
	}),

	// Verified-vendor registry + agent-driven connect-session lifecycle —
	// `/vendors`, `/vendors/{key}/auth-capabilities`, `POST
	// /integrations:connect`, and the poll_token-gated `/connect-sessions/*`
	// routes. Defined above; folded in here so the root registry keeps its
	// single credentials line.
	...connectSessionsHandlers,
];

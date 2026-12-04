/**
 * Integrations repository tier — the ONLY place in the module that talks
 * HTTP. Views and hooks import this module, not `fetch` directly.
 *
 * The endpoints backing this module were added after the last OpenAPI
 * regeneration, so we hand-call them via `fetch` + `getToken` from
 * `@/shared/api`. Swap to generated services when `make openapi` runs.
 */

import { isoDuration, isoDurationOrNull } from '@/shared/lib';
import {
	AgentsService,
	CredentialsService,
	type AfterExpiry,
	IntegrationsService,
	PermissionRuleSetsService,
	getToken,
	problemDetailText,
	type AgentListResponse,
	type BindingAccessResponse,
	type ConnectSessionSummaryResponse,
	type EndingSoonBindingResponse,
	type GrantPolicyLimitsResponse,
	type PermissionRuleReadSchema,
	type PermissionRuleSchema,
	type RuleSetResponse,
} from '@/shared/api';
import type {
	AmendSessionBody,
	AmendedSession,
	ConfirmSessionBody,
	ConfirmSessionResponse,
	ConnectRequest,
	ConnectResponse,
	EditConnectionBody,
	EditConnectionResult,
	ReviewSession,
	SessionRevision,
	StatusResponse,
	VendorAuthCapabilities,
	VendorListResponse,
} from '@/shared/credentials/api/vendors-types';

export class IntegrationsApiError extends Error {
	readonly status: number | null;
	readonly cause?: unknown;
	/**
	 * The problem's ``type`` slug (e.g. ``review_stale``) — what callers branch
	 * on. Null for a network error or a body that isn't problem+json.
	 */
	readonly code: string | null;
	/**
	 * The problem body's extension members (e.g. ``missing_scopes``). Server
	 * data only: the connect-session routes never echo request input.
	 */
	readonly extensions: Readonly<Record<string, unknown>>;

	constructor(
		message: string,
		status: number | null,
		cause?: unknown,
		code: string | null = null,
		extensions: Readonly<Record<string, unknown>> = {},
	) {
		super(message);
		this.name = 'IntegrationsApiError';
		this.status = status;
		this.cause = cause;
		this.code = code;
		this.extensions = extensions;
	}
}

/** A credential write refused because the credential no longer exists (404) —
 * deleted since the caller read it. */
export function isCredentialGone(error: unknown): boolean {
	return error instanceof IntegrationsApiError && error.status === 404;
}

/** Problem+json members every problem carries; the rest are extensions. */
const PROBLEM_MEMBERS = new Set(['type', 'title', 'detail', 'status', 'instance']);

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
	const token = await getToken();
	const headers = new Headers(init.headers);
	if (token) headers.set('Authorization', `Bearer ${token}`);
	if (init.body && !headers.has('Content-Type')) {
		headers.set('Content-Type', 'application/json');
	}
	headers.set('Accept', 'application/json');
	let response: Response;
	try {
		response = await fetch(path, { ...init, headers });
	} catch (err) {
		throw new IntegrationsApiError('network error', null, err);
	}
	if (!response.ok) {
		// Errors are RFC 9457 problem+json ({type, title, detail, instance, …});
		// prefer the human-readable ``detail`` over the status text.
		let detail: string | null = null;
		let code: string | null = null;
		const extensions: Record<string, unknown> = {};
		try {
			const body: unknown = await response.json();
			detail = problemDetailText(body);
			if (body && typeof body === 'object') {
				const record = body as Record<string, unknown>;
				if (typeof record.type === 'string' && record.type) code = record.type;
				for (const [k, v] of Object.entries(record)) {
					if (!PROBLEM_MEMBERS.has(k)) extensions[k] = v;
				}
			}
		} catch {
			// ignore parse failure — fall back to statusText
		}
		throw new IntegrationsApiError(
			detail ?? (response.statusText || `HTTP ${response.status}`),
			response.status,
			undefined,
			code,
			extensions,
		);
	}
	if (response.status === 204) return undefined as T;
	return (await response.json()) as T;
}

export function startIntegrationConnect(body: ConnectRequest): Promise<ConnectResponse> {
	return request('/integrations:connect', {
		method: 'POST',
		body: JSON.stringify(body),
	});
}

/**
 * Ask to change a binding's access (`POST /integrations:edit-connection`). The
 * change waits on an approval, the same review an agent's request gets; an
 * edit already open for the binding is a 409 `edit_open` naming its session.
 */
export function startEditConnection(body: EditConnectionBody): Promise<EditConnectionResult> {
	return request('/integrations:edit-connection', {
		method: 'POST',
		body: JSON.stringify(body),
	});
}

/**
 * Bind an existing credential to an agent in "start blocked" mode (no
 * rules). Lives here rather than in ``modules/agents/api`` so the
 * post-connect "Bind to more agents" CTA — which is a credentials-
 * domain feature but touches an agent-owned endpoint — can compose it
 * without crossing the module-vs-module boundary. Uses the generated
 * ``AgentsService`` (allowed at this repository tier) so a schema
 * change lands automatically. ``expiresIn`` (seconds) is how long the binding
 * lasts, sent as ``expires_in`` so the server works the end date out from its
 * own clock and keeps the same period for each renewal. ``null`` is the
 * operator's confirmed "No expiry" and is sent as such, so it stays distinct
 * from a request that names no lifetime (``undefined``, left out), which an org
 * default fills.
 */
export async function bindCredentialToAgentBlocked(
	agentId: string,
	credentialId: string,
	policy: BindingPolicy = {},
): Promise<void> {
	const { expiresIn, maxIdlePeriod, idleWarning, maxQuota, afterExpiry } = policy;
	try {
		await AgentsService.bindAgentCredential({
			agentId,
			requestBody: {
				credential_id: credentialId,
				...lifetimeBody(expiresIn),
				...(maxIdlePeriod != null ? { max_idle_period: isoDuration(maxIdlePeriod) } : {}),
				...(idleWarning ? { idle_warning: true } : {}),
				...(maxQuota != null ? { max_quota: maxQuota } : {}),
				// Left out, the binding holds the first call after it ends.
				...(afterExpiry === 'refuse' ? { after_expiry: afterExpiry as AfterExpiry } : {}),
			},
		});
	} catch (err) {
		// The server's own words (an org limit such as "at most 30 days", say) read
		// better than a status line; a lapsed end date gets its own explanation.
		const detail =
			problemDetailText((err as { body?: unknown })?.body) ??
			(expiryRejected(err) ? LAPSED_EXPIRY_MESSAGE : null);
		throw generatedCallError(err, detail ?? 'Failed to bind the credential.', detail != null);
	}
}

/** A new binding's policy; a field left out sets no such limit. */
export interface BindingPolicy {
	/** How long it lasts, in seconds; `null` is a confirmed "No expiry". */
	expiresIn?: number | null;
	/** The idle limit in seconds. */
	maxIdlePeriod?: number | null;
	/** Warn the owner before the access ends (its end date or idle limit). */
	idleWarning?: boolean;
	/** How many calls it allows (1 is single use). */
	maxQuota?: number | null;
	/** What a call gets once the access has ended (left out: hold). */
	afterExpiry?: 'hold' | 'refuse';
}

/**
 * The request body members for a lifetime: `expires_in` for a duration, an
 * explicit `expires_at: null` for "No expiry", nothing when none was chosen.
 */
function lifetimeBody(
	expiresIn: number | null | undefined,
): { expires_in: string } | { expires_at: null } | Record<string, never> {
	if (expiresIn === undefined) return {};
	return expiresIn === null ? { expires_at: null } : { expires_in: isoDuration(expiresIn) };
}

/** What an edit changes: a field left out stays as it is; `null` clears that limit. */
export interface BindingChange {
	/** A new lifetime from now, in seconds (also the new renewal period); `null` removes the end date. */
	expiresIn?: number | null;
	/** A new end date (RFC 3339, in the future), for a reviewer's own choice; `null` removes it. */
	expiresAt?: string | null;
	/** The idle limit in seconds. */
	maxIdlePeriod?: number | null;
	/** Whether the owner is warned before the access ends (its end date or idle limit). */
	idleWarning?: boolean;
	/** The use count (1 is single use); `null` removes it. Every renewal restores the uses left. */
	maxQuota?: number | null;
	/** What a call gets once the access has ended. */
	afterExpiry?: 'hold' | 'refuse';
}

/** The PATCH body for a change: only the fields it sets. */
function changeBody(change: BindingChange) {
	return {
		// A new lifetime is also what each later renewal grants.
		...(typeof change.expiresIn === 'number'
			? {
					expires_in: isoDuration(change.expiresIn),
					renewal_period: isoDuration(change.expiresIn),
				}
			: change.expiresIn === null
				? { expires_at: null }
				: change.expiresAt !== undefined
					? { expires_at: change.expiresAt }
					: {}),
		...(change.maxIdlePeriod !== undefined
			? { max_idle_period: isoDurationOrNull(change.maxIdlePeriod) }
			: {}),
		...(change.idleWarning !== undefined ? { idle_warning: change.idleWarning } : {}),
		...(change.maxQuota !== undefined ? { max_quota: change.maxQuota } : {}),
		...(change.afterExpiry !== undefined
			? { after_expiry: change.afterExpiry as AfterExpiry }
			: {}),
	};
}

/** The 409 types that say a bare `:renew` has no end date to move and needs the limits set first. */
function renewNeedsLimitsFirst(err: unknown): boolean {
	const type = (err as { body?: { type?: unknown } })?.body?.type;
	return (
		(err as { status?: unknown })?.status === 409 &&
		typeof type === 'string' &&
		type.endsWith('credential_binding_no_renewal_period')
	);
}

/**
 * Renew and/or edit a binding. Two different actions on the server:
 *
 * - `renew` (`POST /agents/{id}/credentials/{cid}:renew`) restarts the grant:
 *   the idle clock, the uses left and the end date (now plus the binding's
 *   renewal period, never earlier than it was). It never resumes a suspended
 *   binding.
 * - the edit (`PATCH /agents/{id}/credentials/{cid}`) sets exactly the fields in
 *   `change` and restarts nothing.
 *
 * With both, the renewal goes first so an ended binding is live when the new
 * limits land; where the binding's passed end date has no renewal period to
 * renew by, the limits go first instead. Resolves to the binding's end date
 * afterwards (null: none). The caller must own the credential (or hold
 * ``org:admin``), as for ``:resume``.
 */
export async function changeCredentialBinding(
	agentId: string,
	credentialId: string,
	change: BindingChange,
	{ renew }: { renew: boolean },
): Promise<string | null> {
	const body = changeBody(change);
	const edits = Object.keys(body).length > 0;
	const renewIt = () => AgentsService.renewAgentCredentialBinding({ agentId, credentialId });
	const editIt = () =>
		AgentsService.updateAgentCredentialBinding({ agentId, credentialId, requestBody: body });
	let renewed = false;
	try {
		if (renew && !edits) return (await renewIt()).expires_at ?? null;
		if (!renew) return (await editIt()).expires_at ?? null;
		try {
			await renewIt();
			renewed = true;
		} catch (err) {
			if (!renewNeedsLimitsFirst(err)) throw err;
			await editIt();
			return (await renewIt()).expires_at ?? null;
		}
		return (await editIt()).expires_at ?? null;
	} catch (err) {
		// The server's own words (a credential the viewer may not renew, say), or
		// what an end date it refused means: either reads better than a status line.
		const detail =
			problemDetailText((err as { body?: unknown })?.body) ??
			(expiryRejected(err) ? LAPSED_EXPIRY_MESSAGE : null);
		if (renewed) {
			// Renewed already: say so, so a retry does not look like it starts from nothing.
			throw generatedCallError(
				err,
				`The access was renewed, but the new limits were not saved: ${detail ?? 'try again.'}`,
				true,
			);
		}
		throw generatedCallError(err, detail ?? 'Failed to renew the binding.', detail != null);
	}
}

/**
 * Why the server refused an `expires_at`: it is only ever refused for not being
 * in the future. The end date is worked out on this device as the operator
 * confirms, so it lapses in transit only for a very short custom duration, or
 * when this device's clock runs behind the server's.
 */
const LAPSED_EXPIRY_MESSAGE =
	'That end date had already passed when it reached the server. Choose the duration again; if this keeps happening, check this device’s clock.';

/** A 422 whose field errors include `expires_at` (FastAPI's `detail` list). */
function expiryRejected(err: unknown): boolean {
	if ((err as { status?: unknown })?.status !== 422) return false;
	const detail = (err as { body?: { detail?: unknown } })?.body?.detail;
	return (
		Array.isArray(detail) &&
		detail.some((d) => {
			const loc = (d as { loc?: unknown })?.loc;
			return Array.isArray(loc) && loc[loc.length - 1] === 'expires_at';
		})
	);
}

/** A generated-client failure as an {@link IntegrationsApiError}: the error's
 * own message, or `fallback` (always `fallback` when `preferFallback`). */
function generatedCallError(
	err: unknown,
	fallback: string,
	preferFallback = false,
): IntegrationsApiError {
	const status =
		typeof (err as { status?: number })?.status === 'number'
			? (err as { status: number }).status
			: null;
	const message = preferFallback ? fallback : ((err as Error)?.message ?? fallback);
	return new IntegrationsApiError(message, status, err);
}

/**
 * A session-scoped route, with the ``poll_token`` capability on the query
 * string when the caller holds one. Without it the backend authorises the
 * target agent's owner (holding ``credentials:write`` and ``agents:write``)
 * or ``org:admin`` instead; everyone else gets the same 403 as a wrong token.
 */
function sessionUrl(sessionId: string, suffix: string, pollToken?: string): string {
	const path = `/connect-sessions/${encodeURIComponent(sessionId)}${suffix}`;
	return pollToken ? `${path}?poll_token=${encodeURIComponent(pollToken)}` : path;
}

/**
 * Fetch the review data for a connect session. Gated by the session's
 * ``poll_token`` (the self flow holds it from its own ``:connect``) or, with
 * no token, by being the target agent's owner or ``org:admin`` — which is how
 * a human opens an agent's ``?approve=<sid>`` approval link. Missing session,
 * token mismatch and "neither" all surface as 403 — the backend deliberately
 * doesn't distinguish them (no session-id enumeration oracle), so callers
 * treat a 403 as "session gone / not yours".
 */
export function getConnectSession(sessionId: string, pollToken?: string): Promise<ReviewSession> {
	return request(sessionUrl(sessionId, '', pollToken));
}

/**
 * Confirm the session: OAuth scopes + rules (kicks off the vendor flow), a
 * typed secret, the approver's own OAuth client, or an existing credential —
 * ``body.kind`` picks the variant. Gated like the review read (403 on
 * mismatch, missing session, or a token-less caller who is not the owner /
 * admin) and shares the ``:connect`` rate bucket (429 possible). A secret in
 * the body is never echoed back, including in an error.
 */
export function confirmConnectSession(
	sessionId: string,
	pollToken: string | undefined,
	body: ConfirmSessionBody,
): Promise<ConfirmSessionResponse> {
	// The console holds the idle limit in seconds; the wire carries ISO 8601.
	const wire =
		'max_idle_period' in body
			? { ...body, max_idle_period: isoDurationOrNull(body.max_idle_period) }
			: body;
	return request(sessionUrl(sessionId, ':confirm', pollToken), {
		method: 'POST',
		body: JSON.stringify(wire),
	});
}

/**
 * Every revision of a session, oldest first; gated like the review read.
 *
 * The route serves one page at a time, so this follows ``next_cursor`` to the
 * end: the history panel and the attribution on the front page both need the
 * current revision, which is on the last page, not the first. Bounded by
 * ``maxPages`` so a chain that keeps growing cannot spin the client.
 */
export async function listConnectSessionRevisions(
	sessionId: string,
	pollToken?: string,
	maxPages = 10,
): Promise<SessionRevision[]> {
	const revisions: SessionRevision[] = [];
	let cursor: string | null = null;
	for (let page = 0; page < maxPages; page += 1) {
		const query = new URLSearchParams({ limit: '200' });
		if (cursor) query.set('cursor', cursor);
		const suffix = `/revisions?${query.toString()}`;
		const body = await request<{
			data: SessionRevision[];
			has_more?: boolean;
			next_cursor?: string | null;
		}>(
			pollToken
				? `${sessionUrl(sessionId, suffix)}&poll_token=${encodeURIComponent(pollToken)}`
				: sessionUrl(sessionId, suffix),
		);
		revisions.push(...body.data);
		if (!body.has_more || !body.next_cursor) break;
		cursor = body.next_cursor;
	}
	return revisions;
}

/** Resolve an open edit onto the binding as it is now (``POST …:rebase``). */
export function rebaseConnectSession(
	sessionId: string,
	pollToken?: string,
): Promise<AmendedSession> {
	return request(sessionUrl(sessionId, ':rebase', pollToken), { method: 'POST' });
}

/** Change an open session's ask as a new revision (``POST …:amend``). */
export function amendConnectSession(
	sessionId: string,
	body: AmendSessionBody,
): Promise<AmendedSession> {
	return request(sessionUrl(sessionId, ':amend'), {
		method: 'POST',
		body: JSON.stringify(body),
	});
}

export function pollConnectSessionStatus(
	sessionId: string,
	pollToken?: string,
): Promise<StatusResponse> {
	return request(sessionUrl(sessionId, '/status', pollToken));
}

/**
 * Cancel an in-flight connect session. Idempotent — the backend
 * ``:cancel`` route returns 204 even if the session is already gone,
 * so we can fire this from unmount cleanup without needing to check
 * whether the flow already finished.
 */
export function cancelConnectSession(sessionId: string, pollToken?: string): Promise<void> {
	return request(sessionUrl(sessionId, ':cancel', pollToken), { method: 'POST' });
}

/**
 * Fire-and-forget cancel for tab close (``beforeunload``), where a plain
 * ``fetch`` is aborted with the page. A ``keepalive`` fetch outlives the page
 * like ``navigator.sendBeacon`` does, but — unlike a beacon — carries the
 * ``Authorization`` header every route needs, so it also works without a
 * ``poll_token`` (the owner / ``org:admin`` path). Returns whether a request
 * was sent; the response is never observed.
 */
export function cancelConnectSessionOnUnload(sessionId: string, pollToken?: string): boolean {
	if (typeof fetch !== 'function') return false;
	const token = getToken();
	const headers = new Headers({ Accept: 'application/json' });
	if (token) headers.set('Authorization', `Bearer ${token}`);
	void fetch(sessionUrl(sessionId, ':cancel', pollToken), {
		method: 'POST',
		headers,
		keepalive: true,
	}).catch(() => {});
	return true;
}

/**
 * Reject an agent's request — the approve dialog's explicit Reject. The agent
 * sees ``failed`` with ``error_code: rejected``; with a rejection cooldown set
 * (off by default) it may not ask again for the same target until it lapses.
 * Owner (``credentials:write`` and
 * ``agents:write``) or ``org:admin`` only; there is no poll-token path, so the
 * route takes none. Closing the dialog without rejecting sends nothing.
 */
export function rejectConnectSession(sessionId: string): Promise<void> {
	return request(sessionUrl(sessionId, ':reject'), { method: 'POST' });
}

/**
 * Session states in which an agent is still waiting on a human —
 * ``awaiting_app`` is an OAuth API with no app to connect through yet.
 */
const OPEN_CONNECT_STATES = ['created', 'awaiting_app', 'polling'] as const;

/** Upper bound per state; open sessions expire fast, so one page holds them. */
const OPEN_CONNECT_PAGE_LIMIT = 200;

/**
 * The connect sessions an agent opened and is still waiting on a human for
 * (``created``, ``awaiting_app`` or ``polling``), oldest first. The list is scoped server-side:
 * the caller's own sessions, plus — for a human — those of the agents they own
 * (``org:admin`` sees all). Sessions a human started from their own dialog are
 * dropped: nobody is waiting on them but that same human. Rows never carry the
 * ``poll_token``.
 */
export async function listOpenConnectRequests(): Promise<ConnectSessionSummaryResponse[]> {
	const pages = await Promise.all(
		OPEN_CONNECT_STATES.map((state) =>
			IntegrationsService.listConnectSessions({ state, limit: OPEN_CONNECT_PAGE_LIMIT }),
		),
	);
	return pages
		.flatMap((page) => page.data)
		.filter((s) => s.agent_id != null && s.requested_by_actor_id === s.agent_id)
		.sort((a, b) => Date.parse(a.created_at) - Date.parse(b.created_at));
}

/**
 * Bindings of the viewer's agents (every agent's, for an `org:admin`) whose
 * owner asked to be warned and that will reach their end date, or their idle
 * limit unless used, within the warning window, soonest first (`ends_at`,
 * `ending`). The live state behind "Ending
 * soon" in "Waiting for you".
 */
export async function listBindingsEndingSoon(): Promise<EndingSoonBindingResponse[]> {
	const page = await AgentsService.listCredentialBindingsEndingSoon();
	return page.data;
}

/** The org's defaults and maximums for new grants and agents (`GET /agents/credentials:policy`). */
export function getGrantPolicyLimits(): Promise<GrantPolicyLimitsResponse> {
	return AgentsService.getGrantPolicyLimits();
}

export function listVendors(): Promise<VendorListResponse> {
	return request('/vendors');
}

/**
 * One operation as returned by ``GET /apis/{vendor}/{name}/{version}/operations``.
 * Slim projection — the rules-page preview only needs
 * ``(method, path, operation_id)`` to feed the client-side matcher, plus
 * ``name`` for the display label. The full ``OperationSummaryResponse``
 * carries links + tags + description that the preview doesn't render.
 */
export interface VendorOperation {
	operation_id: string;
	method: string;
	path: string;
	name?: string | null;
	description?: string | null;
	/** The revision the operation belongs to — the API's current one. */
	revision_id?: string;
}

export interface VendorOperationsProgress {
	data: VendorOperation[];
	complete: boolean;
}

export interface VendorOperationsPage {
	data: VendorOperation[];
	has_more: boolean;
	next_cursor: string | null;
}

/**
 * Fetch a single page of operations for a vendor's imported OpenAPI.
 * Returns ``null`` when the API isn't imported yet (404) — the rules-page
 * preview surfaces that as "operations still importing…" rather than
 * throwing. Callers that need the full list should use
 * ``listAllVendorOperations`` which follows ``next_cursor`` until
 * exhaustion; this single-page variant stays exported for tests + narrow
 * consumers that only need the first page.
 */
async function listVendorOperations(
	vendor: string,
	name: string,
	version: string,
	opts: { cursor?: string | null; limit?: number } = {},
): Promise<VendorOperationsPage | null> {
	const params = new URLSearchParams();
	if (opts.cursor) params.set('cursor', opts.cursor);
	if (opts.limit != null) params.set('limit', String(opts.limit));
	const qs = params.toString();
	const url = `/apis/${encodeURIComponent(vendor)}/${encodeURIComponent(name)}/${encodeURIComponent(version)}/operations${qs ? `?${qs}` : ''}`;
	try {
		return await request<VendorOperationsPage>(url);
	} catch (err) {
		if (err instanceof IntegrationsApiError && err.status === 404) return null;
		throw err;
	}
}

/**
 * Fetch every page of a vendor's operations by following ``next_cursor``
 * until the server returns ``has_more: false``. The rules-page preview
 * needs the complete op list — grouping / autocomplete / matcher all
 * assume they're seeing every op — and vendors like GitHub can carry
 * ~1000 ops which don't fit in a single 200-op page.
 *
 * Returns ``null`` (like the single-page variant) when the API hasn't
 * imported yet; the SPA continues polling.
 * ``onPage`` receives a fresh array after each page (``complete`` on the last).
 */
export async function listAllVendorOperations(
	vendor: string,
	name: string,
	version: string,
	onPage?: (progress: VendorOperationsProgress) => void,
): Promise<VendorOperationsPage | null> {
	// Server caps ``limit`` at 200 (see ``list_api_operations``).
	const PAGE_SIZE = 200;
	// Belt-and-braces cap on total pages to keep a runaway cursor loop
	// from hanging the SPA. 200 * 100 = 20000 ops, comfortably past any
	// real vendor.
	const MAX_PAGES = 100;
	const collected: VendorOperation[] = [];
	let cursor: string | null | undefined = null;
	for (let i = 0; i < MAX_PAGES; i++) {
		const page: VendorOperationsPage | null = await listVendorOperations(
			vendor,
			name,
			version,
			{
				cursor,
				limit: PAGE_SIZE,
			},
		);
		if (page == null) return null;
		collected.push(...page.data);
		const complete = !page.has_more || !page.next_cursor;
		onPage?.({ data: [...collected], complete });
		if (complete) {
			return { data: collected, has_more: false, next_cursor: null };
		}
		cursor = page.next_cursor;
	}
	// Fell off the safety cap — return what we have with ``has_more`` so
	// callers know it's truncated (unlikely to matter in practice).
	return { data: collected, has_more: true, next_cursor: cursor ?? null };
}

export function getVendorAuthCapabilities(
	vendorKey: string,
	registrationId?: string | null,
): Promise<VendorAuthCapabilities> {
	// Pin the read to a specific admin-registered OAuth app when the picker
	// tile carried one. Without the pin, the server uses the platform config
	// entry for the slug, else its single active registration (400 when
	// several registrations share the slug).
	const qs =
		registrationId != null
			? `?oauth_app_registration_id=${encodeURIComponent(registrationId)}`
			: '';
	return request(`/vendors/${encodeURIComponent(vendorKey)}/auth-capabilities${qs}`);
}

/** Wrap a generated-client failure as an {@link IntegrationsApiError}. */
function toIntegrationsError(err: unknown, fallback: string): IntegrationsApiError {
	const status =
		typeof (err as { status?: number })?.status === 'number'
			? (err as { status: number }).status
			: null;
	return new IntegrationsApiError((err as Error)?.message ?? fallback, status, err);
}

/**
 * Replace the full rule set on one direct agent ↔ credential binding
 * (`PUT /credentials/{cid}/agents/{aid}/permissions`) — the same endpoint the
 * agent's rules editor saves through, so a bind can grant access in one step
 * instead of leaving the binding blocked.
 */
export async function replaceBindingPermissions(
	agentId: string,
	credentialId: string,
	rules: PermissionRuleSchema[],
): Promise<PermissionRuleReadSchema[]> {
	try {
		const res = await CredentialsService.replaceAgentCredentialPermissions({
			credentialId,
			agentId,
			requestBody: rules,
		});
		return res.data;
	} catch (err) {
		throw toIntegrationsError(err, 'Failed to save the access rules.');
	}
}

/** One binding's saved rules (`GET /credentials/{cid}/agents/{aid}/permissions`). */
export async function listBindingPermissions(
	agentId: string,
	credentialId: string,
): Promise<PermissionRuleReadSchema[]> {
	try {
		const res = await CredentialsService.listAgentCredentialPermissions({
			credentialId,
			agentId,
		});
		return res.data;
	} catch (err) {
		throw toIntegrationsError(err, 'Failed to load the access rules.');
	}
}

/** Everything one binding grants: its rules, rule set, scopes and suspension. */
export async function getBindingAccess(
	agentId: string,
	credentialId: string,
): Promise<BindingAccessResponse> {
	try {
		return await CredentialsService.listAgentCredentialPermissions({ credentialId, agentId });
	} catch (err) {
		throw toIntegrationsError(err, 'Failed to load the access rules.');
	}
}

/** One shared rule set with its ordered rules (`GET /permission-rule-sets/{id}`)
 * — what the broker evaluates for a binding that points at it. */
export async function getPermissionRuleSet(ruleSetId: string): Promise<RuleSetResponse> {
	try {
		return await PermissionRuleSetsService.getPermissionRuleSet({ ruleSetId });
	} catch (err) {
		throw toIntegrationsError(err, 'Failed to load the rule set.');
	}
}

/**
 * Thin adapter around the generated AgentsService so views/hooks in this
 * module never touch `@/shared/api` directly.
 */
export async function listAgentsForPicker(): Promise<AgentListResponse> {
	return AgentsService.listAgents({ limit: 100 });
}

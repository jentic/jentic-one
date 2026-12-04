/**
 * API-tile composition — the pure data layer behind the flat Agents surface.
 *
 * The backend has no "APIs this agent can reach" read, so a tile is derived from
 * three lists the app already fetches: the agent's bindings, the org credential
 * each wraps, and the workspace APIs its `serves` entries resolve to.
 */
import { apiRefDisplayName } from '@/shared/lib';
import { CredentialType, type ApiResponse, type Credential } from '@/shared/credentials/api';
import { apiScopeCovers } from '@/shared/credentials/lib/apiIdentity';
import { credentialAwaitsConsent, idTail } from '@/shared/credentials/lib/credentialIdentity';
import { bindingIsExpired } from '@/shared/credentials/lib/bindingExpiry';
import type { BindingRulesState } from '@/modules/agents/api';
import type { CredentialBindingEntity, ServedApiEntity } from '@/modules/agents/api/types';
import { ruleSummaryOf, rulesBlock } from '@/modules/agents/lib/tileStatus';

/** One tile on the grid: the API is the card, the credential is a line on it. */
export interface ApiTileModel {
	/** Stable render key — binding id + the resolved API identity. */
	key: string;
	title: string;
	/** Domain line under the title, falling back to the vendor. */
	host: string;
	iconUrl: string | null;
	vendor: string;
	/** The API's name within the vendor; null for a vendor-wide (wildcard) binding. */
	apiName: string | null;
	/** Null when the API is not imported into the workspace. */
	version: string | null;
	authLabel: string | null;
	/** The credential's auth type, for its icon; null when the credential is unreachable. */
	authType: CredentialType | null;
	/** Null when the API is not imported into the workspace. */
	operationCount: number | null;
	/** One binding can fan out to several tiles. */
	bindingId: string;
	credentialId: string;
	credentialName: string;
	/** Null when the credential's org row is unreachable. */
	credentialCreatedAt: string | null;
	credentialUpdatedAt: string | null;
	/** Who created the credential (`null` when it records no owner). Absent when
	 * the credential's org row is unreachable — its owner is then unknown. */
	credentialCreatedBy?: string | null;
	boundAt: string;
	/** Last call to this tile's API through the binding's credential; null =
	 * never used, absent = not reported. See {@link tileLastUsedAt}. */
	lastUsedAt?: string | null;
	/** Soft-suspended — the broker excludes the binding until resumed. */
	suspended: boolean;
	/** Why it is suspended (`api_deleted` = its API was deleted). */
	suspendedReason: string | null;
	/** When the binding stops authorizing calls; null/absent = never. Shared by
	 * every tile of the binding: a vendor-wide binding ends for all its APIs. */
	expiresAt?: string | null;
	/** The binding's end date has passed — refused until renewed. */
	expired?: boolean;
	/** Which limit ended it (`end_date`, `idle`); null while it holds. */
	expiredReason?: string | null;
	/** Idle limit in seconds, and when it ends the binding if unused. */
	maxIdlePeriod?: number | null;
	idleExpiresAt?: string | null;
	/** Whether the owner is warned before it ends (its end date or idle limit). */
	idleWarning?: boolean;
	/** What a call through it gets once it has ended: `hold` or `refuse`. */
	afterExpiry?: string | null;
	/** The use count (1 is single use) and the uses left; null without one. */
	maxQuota?: number | null;
	quotaRemaining?: number | null;
	/** OAuth sign-in not completed. Drives the dashed treatment. */
	awaitingConsent: boolean;
	/** The registry has an upstream spec update this API hasn't adopted. */
	updateAvailable: boolean;
	/** The binding's served reference — the credential's own scope. Its
	 * wildcards say how far the binding's rules reach (see `apiScopeReach`). */
	scope: ServedApiEntity;
}

/** Human labels for the credential auth types shown on a tile. */
const AUTH_TILE_LABEL: Partial<Record<string, string>> = {
	[CredentialType.BEARER_TOKEN]: 'Bearer token',
	[CredentialType.API_KEY]: 'API key',
	[CredentialType.BASIC]: 'Basic auth',
	[CredentialType.OAUTH2]: 'OAuth 2.0',
	[CredentialType.SIGV4]: 'AWS SigV4',
	[CredentialType.NO_AUTH]: 'No auth',
};

/** Does a workspace API row satisfy a binding's served-API reference? The two
 * value spaces differ in casing, so a hand-rolled `===` would disagree. */
function servedMatchesApi(served: ServedApiEntity, api: ApiResponse): boolean {
	return apiScopeCovers(served, api.api);
}

/** Every (binding, resolved API) pair the grid draws a tile for, deduped on the
 * render key. A reference matching nothing in the registry still yields one. */
function* tileIdentities(
	bindings: CredentialBindingEntity[],
	apis: ApiResponse[],
): Generator<{
	binding: CredentialBindingEntity;
	served: ServedApiEntity;
	api: ApiResponse | null;
	key: string;
	/** The API alone, as {@link tileApiKey} keys it: shared by its credentials. */
	apiKey: string;
}> {
	const seen = new Set<string>();
	for (const binding of bindings) {
		for (const served of binding.serves) {
			const matches = apis.filter((api) => servedMatchesApi(served, api));
			if (matches.length === 0) {
				const key = `${binding.id}:${served.vendor}/${served.name ?? '*'}/${served.version ?? '*'}`;
				// As its tile keys it: an unimported API's tile carries no version.
				const apiKey = tileApiKey({
					vendor: served.vendor,
					apiName: served.name ?? null,
					version: null,
				});
				if (seen.has(key)) continue;
				seen.add(key);
				yield { binding, served, api: null, key, apiKey };
				continue;
			}
			for (const api of matches) {
				const apiKey = tileApiKey({
					vendor: api.api.vendor,
					apiName: api.api.name,
					version: api.api.version,
				});
				const key = `${binding.id}:${apiKey}`;
				if (seen.has(key)) continue;
				seen.add(key);
				yield { binding, served, api, key, apiKey };
			}
		}
	}
}

/**
 * What an orphan verdict may rest on. A credential missing from a list proves it
 * was deleted only when the list is AUTHORITATIVE: read by an `org:admin` (the
 * only viewer whose `GET /credentials` is the whole org — anyone else's holds just
 * their own credentials) and drained completely, without error.
 */
export interface OrphanProof {
	viewerIsAdmin: boolean;
	/** Every page of the credentials list loaded, and none failed. */
	credentialsComplete: boolean;
}

/**
 * A binding whose credential is gone: deleting a credential leaves its bindings
 * behind (#1426), and they unlock nothing. The grid hides such a binding entirely
 * (no tile, no figure, no per-binding read — those 404 on a missing credential)
 * and purges it quietly — so the verdict must be proven, never guessed:
 *
 * - Only absence from an authoritative list counts (see {@link OrphanProof}).
 *   A non-admin, or a viewer not known yet, never gets a verdict: their bindings
 *   stay live and render like any other.
 * - `name == null && serves == []` is NOT proof on its own. The bindings read
 *   returns exactly that shape for EVERY binding when its surface can't reach the
 *   control DB and skips enrichment (a split deploy), so trusting it would hide
 *   every binding there.
 * - A binding that serves an API is always live: enrichment found its
 *   credential, even when a list fetched a moment earlier doesn't have it yet.
 */
export function isOrphanBinding(
	binding: CredentialBindingEntity,
	credentialsById: ReadonlyMap<string, Credential>,
	proof: OrphanProof,
): boolean {
	if (!proof.viewerIsAdmin || !proof.credentialsComplete) return false;
	if (binding.serves.length > 0) return false;
	return !credentialsById.has(binding.credentialId);
}

/** Split an agent's bindings into the live ones and the proven orphans — the
 * ones safe to hide and purge. */
export function partitionBindings(
	bindings: CredentialBindingEntity[],
	credentials: Credential[],
	proof: OrphanProof,
): { live: CredentialBindingEntity[]; orphans: CredentialBindingEntity[] } {
	const credentialsById = new Map(credentials.map((c) => [c.credential_id, c]));
	const live: CredentialBindingEntity[] = [];
	const orphans: CredentialBindingEntity[] = [];
	for (const binding of bindings) {
		(isOrphanBinding(binding, credentialsById, proof) ? orphans : live).push(binding);
	}
	return { live, orphans };
}

/**
 * When a call to one tile's API was last recorded through the binding: null
 * when none has, undefined when the server doesn't report it (or the tile has
 * no API name, an unimported wildcard, whose calls are not attributed to it).
 * A vendor-wide binding fans out to a tile per API, so each reads its own
 * API's entry. The binding's own last attempt is a different thing (it counts
 * refused and failed attempts) and is not mixed in.
 */
export function tileLastUsedAt(
	binding: Pick<CredentialBindingEntity, 'lastUsedByApi'>,
	vendor: string,
	apiName: string | null,
	version: string | null = null,
): string | null | undefined {
	if (apiName == null || binding.lastUsedByApi === undefined) return undefined;
	const uses = binding.lastUsedByApi.filter((u) => u.vendor === vendor && u.name === apiName);
	if (version === null) return uses[0]?.lastUsedAt ?? null;
	const match = uses.find((u) => u.version === version);
	// Older servers and records may lack a version. Its activity cannot be attributed to this tile.
	return match?.lastUsedAt ?? (uses.some((u) => u.version == null) ? undefined : null);
}

function lastUsedField(
	binding: CredentialBindingEntity,
	vendor: string,
	apiName: string | null,
	version: string | null = null,
): Pick<ApiTileModel, 'lastUsedAt'> {
	const lastUsedAt = tileLastUsedAt(binding, vendor, apiName, version);
	return lastUsedAt === undefined ? {} : { lastUsedAt };
}

/** Compose the tile list for one agent. A binding that serves nothing — an
 * orphan (see {@link isOrphanBinding}), or any binding the backend could not
 * enrich — yields no tile. */
export function composeApiTiles(
	bindings: CredentialBindingEntity[],
	credentials: Credential[],
	apis: ApiResponse[],
): ApiTileModel[] {
	const credentialsById = new Map(credentials.map((c) => [c.credential_id, c]));
	const tiles: ApiTileModel[] = [];

	for (const { binding, served, api, key } of tileIdentities(bindings, apis)) {
		const credential = credentialsById.get(binding.credentialId);
		const base = {
			key,
			bindingId: binding.id,
			credentialId: binding.credentialId,
			// `||`, not `??`: an empty name would print a blank line here.
			credentialName: binding.name || credential?.name || binding.credentialId,
			credentialCreatedAt: credential?.created_at ?? null,
			credentialUpdatedAt: credential?.updated_at ?? null,
			...(credential && { credentialCreatedBy: credential.created_by ?? null }),
			boundAt: binding.boundAt,
			suspended: binding.suspended,
			suspendedReason: binding.suspendedReason,
			expiresAt: binding.expiresAt ?? null,
			expired: bindingIsExpired(binding),
			expiredReason: binding.expiredReason ?? null,
			maxIdlePeriod: binding.maxIdlePeriod ?? null,
			idleExpiresAt: binding.idleExpiresAt ?? null,
			idleWarning: binding.idleWarning ?? false,
			afterExpiry: binding.afterExpiry ?? 'hold',
			maxQuota: binding.maxQuota ?? null,
			quotaRemaining: binding.quotaRemaining ?? null,
			awaitingConsent: credentialAwaitsConsent(credential),
			authLabel: credential ? (AUTH_TILE_LABEL[credential.type] ?? null) : null,
			authType: credential?.type ?? null,
			scope: served,
		};

		if (api == null) {
			// Not imported here — render from the reference's machine tuple.
			tiles.push({
				...base,
				...lastUsedField(
					binding,
					served.vendor,
					served.name ?? null,
					served.version ?? null,
				),
				title:
					apiRefDisplayName({ vendor: served.vendor, name: served.name }) ||
					served.vendor,
				host: served.vendor,
				iconUrl: null,
				vendor: served.vendor,
				apiName: served.name ?? null,
				version: null,
				operationCount: null,
				updateAvailable: false,
			});
			continue;
		}
		// Titled by the shared helper, so one API can't read `Ably` in the picker and
		// `ably-io` here.
		tiles.push({
			...base,
			...lastUsedField(binding, api.api.vendor, api.api.name, api.api.version),
			title:
				apiRefDisplayName({
					displayName: api.display_name,
					catalogApiId: api.catalog_api_id,
					vendor: api.api.vendor,
					name: api.api.name,
				}) || api.api.name,
			host: api.api.host ?? api.api.vendor,
			iconUrl: api.icon_url ?? null,
			vendor: api.api.vendor,
			apiName: api.api.name,
			version: api.api.version,
			operationCount: api.operation_count,
			updateAvailable: api.update_available ?? false,
		});
	}

	return tiles.sort((a, b) => a.title.localeCompare(b.title));
}

/** One API the agent reaches through several bindings (one per account). */
export interface MultiAccountApi {
	title: string;
	/** Distinct bindings serving it — always 2 or more. */
	count: number;
}

/** The API identity a tile draws, without the binding — tiles sharing it are
 * accounts of one API. */
export function tileApiKey(tile: Pick<ApiTileModel, 'vendor' | 'apiName' | 'version'>): string {
	return `${tile.vendor}/${tile.apiName ?? '*'}/${tile.version ?? '*'}`;
}

/** The APIs the grid draws more than one binding for, keyed by {@link tileApiKey},
 * in grid order. With several accounts the broker needs the call to name one. */
export function multiAccountApis(tiles: ApiTileModel[]): Map<string, MultiAccountApi> {
	const bindingsByApi = new Map<string, { title: string; bindings: Set<string> }>();
	for (const tile of tiles) {
		const key = tileApiKey(tile);
		const entry = bindingsByApi.get(key) ?? { title: tile.title, bindings: new Set() };
		entry.bindings.add(tile.bindingId);
		bindingsByApi.set(key, entry);
	}
	const multi = new Map<string, MultiAccountApi>();
	for (const [key, { title, bindings }] of bindingsByApi) {
		if (bindings.size > 1) multi.set(key, { title, count: bindings.size });
	}
	return multi;
}

/** The label each multi-account tile prints so its account is told apart, keyed
 * by tile key: the credential's name, with its id tail when two accounts of one
 * API share a name. Tiles of a single-account API are absent. */
export function accountLabels(tiles: ApiTileModel[]): Map<string, string> {
	const multi = multiAccountApis(tiles);
	const labels = new Map<string, string>();
	for (const tile of tiles) {
		const apiKey = tileApiKey(tile);
		if (!multi.has(apiKey)) continue;
		const twin = tiles.some(
			(t) =>
				t.bindingId !== tile.bindingId &&
				tileApiKey(t) === apiKey &&
				t.credentialName === tile.credentialName,
		);
		labels.set(
			tile.key,
			twin ? `${tile.credentialName} · …${idTail(tile.credentialId)}` : tile.credentialName,
		);
	}
	return labels;
}

/** How many APIs an agent reaches — the count on its tab in the strip. An API
 * reached through several credentials counts once. */
export function agentApiCount(
	bindings: CredentialBindingEntity[] | undefined,
	apis: ApiResponse[],
): number {
	if (!bindings || bindings.length === 0) return 0;
	return new Set([...tileIdentities(bindings, apis)].map((t) => t.apiKey)).size;
}

/** How many APIs the grid's tiles cover — the number beside its heading. An API
 * drawn once per credential counts once. */
export function distinctApiCount(tiles: ApiTileModel[]): number {
	return new Set(tiles.map(tileApiKey)).size;
}

/** Stat-summary math for the grid's side column. Counts are per API — one
 * drawn once per credential counts once — except `needsSetup` and
 * `blockedBindings`, which are per credential. */
export interface ApiTileStats {
	/** APIs with at least one credential past its sign-in. */
	configured: number;
	/** Sign-ins owed, per credential — one clears all of its tiles. */
	needsSetup: number;
	/** Null when no tile proves a count and at least one withholds it. */
	operations: number | null;
	/** `operations` is a floor: some tiles withheld their count. Renders as `N+`. */
	operationsAtLeast: boolean;
	/** Some tile's rules are still being read, so the reachable figure may change. */
	operationsChecking: boolean;
	/** Bindings (credentials) whose rules let no call through (`Blocked`) — 0
	 * when rules are unknown. Rules live on the binding, so a binding drawn on
	 * several rows (a vendor-wide one) counts once: this sits beside the
	 * credential count, never the API count. */
	blockedBindings: number;
	/** APIs every one of whose rows is Blocked — the only per-API blocked fact.
	 * An API with one credential through (or paused, or awaiting sign-in) is
	 * not fully blocked. */
	fullyBlockedApis: number;
}

export function tileStats(
	tiles: ApiTileModel[],
	/**
	 * Where each tile's rules read stands (see `deriveTileStatus`). A Blocked
	 * tile reaches nothing, so its operations stay out of "reachable"; a tile
	 * whose rules are still loading or unreadable ("Checking access…" /
	 * "Status unavailable") may be blocked, so its count is withheld rather
	 * than claimed. Omitted → rules aren't considered.
	 */
	rulesFor?: (tile: ApiTileModel) => BindingRulesState | undefined,
): ApiTileStats {
	const configured = new Set<string>();
	// Per API: the largest count its reachable tiles prove (its credentials reach
	// the same operations), or null while none of them proves one.
	const operationsByApi = new Map<string, number | null>();
	const blockedBindings = new Set<string>();
	// Per API: its rows, and how many of them are Blocked.
	const rowsByApi = new Map<string, { rows: number; blocked: number }>();
	let checking = false;
	// Deduped: several tiles can share one sign-in.
	const awaiting = new Set<string>();
	for (const tile of tiles) {
		const apiKey = tileApiKey(tile);
		const apiRows = rowsByApi.get(apiKey) ?? { rows: 0, blocked: 0 };
		apiRows.rows += 1;
		rowsByApi.set(apiKey, apiRows);
		if (tile.awaitingConsent) {
			awaiting.add(tile.credentialId);
			continue;
		}
		configured.add(apiKey);
		// A pause or a lapsed end date is a deliberate exclusion, not a missing fact.
		if (tile.suspended || tile.expired) continue;
		const rules = rulesFor?.(tile);
		if (rulesBlock(ruleSummaryOf(rules))) {
			blockedBindings.add(tile.bindingId);
			apiRows.blocked += 1;
			continue;
		}
		const rulesUnknown = rulesFor != null && typeof rules !== 'object';
		if (rulesUnknown && rules !== 'error') checking = true;
		const count = rulesUnknown ? null : tile.operationCount;
		const known = operationsByApi.get(apiKey) ?? null;
		operationsByApi.set(apiKey, count == null ? known : Math.max(known ?? 0, count));
	}
	let operations = 0;
	let counted = false;
	let withheld = false;
	for (const count of operationsByApi.values()) {
		if (count == null) {
			withheld = true;
			continue;
		}
		operations += count;
		counted = true;
	}
	return {
		configured: configured.size,
		needsSetup: awaiting.size,
		operations: withheld && !counted ? null : operations,
		operationsAtLeast: withheld && counted,
		operationsChecking: checking,
		blockedBindings: blockedBindings.size,
		fullyBlockedApis: [...rowsByApi.values()].filter(
			(a) => a.blocked > 0 && a.blocked === a.rows,
		).length,
	};
}

/** Bound credentials not usable yet — the strip's "N to set up" hint. */
export function agentSetupGapCount(
	bindings: CredentialBindingEntity[] | undefined,
	credentials: Credential[],
): number {
	if (!bindings || bindings.length === 0) return 0;
	const credentialsById = new Map(credentials.map((c) => [c.credential_id, c]));
	const waiting = new Set<string>();
	for (const binding of bindings) {
		if (credentialAwaitsConsent(credentialsById.get(binding.credentialId))) {
			waiting.add(binding.credentialId);
		}
	}
	return waiting.size;
}

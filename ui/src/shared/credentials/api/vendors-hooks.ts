/**
 * Integrations service tier — TanStack Query hooks over the repository.
 *
 * Views (pages/components) call ONLY these hooks; direct fetch calls or
 * `@/shared/api` imports from views are forbidden by ESLint.
 */

import { isoDurationSeconds } from '@/shared/lib';
import {
	skipToken,
	useMutation,
	useQueries,
	useQuery,
	useQueryClient,
	type QueryClient,
	type UseQueryOptions,
} from '@tanstack/react-query';
import { useCallback, useMemo } from 'react';
import {
	amendConnectSession,
	rebaseConnectSession,
	bindCredentialToAgentBlocked,
	getBindingAccess,
	getPermissionRuleSet,
	listBindingPermissions,
	replaceBindingPermissions,
	cancelConnectSession,
	confirmConnectSession,
	getConnectSession,
	getVendorAuthCapabilities,
	listAgentsForPicker,
	listAllVendorOperations,
	listConnectSessionRevisions,
	getGrantPolicyLimits,
	listBindingsEndingSoon,
	listOpenConnectRequests,
	listVendors,
	pollConnectSessionStatus,
	rejectConnectSession,
	changeCredentialBinding,
	type BindingChange,
	startEditConnection,
	startIntegrationConnect,
	type VendorOperation,
	type VendorOperationsPage,
	type VendorOperationsProgress,
} from '@/shared/credentials/api/vendors-client';
import type {
	AgentListResponse,
	BindingAccessResponse,
	ConnectSessionSummaryResponse,
	EndingSoonBindingResponse,
	PermissionRuleReadSchema,
	PermissionRuleSchema,
	RuleSetResponse,
} from '@/shared/api';
import { sharedQueryKeys } from '@/shared/api/queryKeys';
import { credentialKeys } from './keys';
import { NO_GRANT_LIMITS, type GrantLimits } from '@/shared/credentials/lib/grantLimits';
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

const KEYS = {
	// A token-less (owner / admin) read keys on `''`, apart from any token holder's.
	session: (id: string, token: string) => ['integrations', 'session', id, token] as const,
	status: (id: string, token: string) => ['integrations', 'status', id, token] as const,
	vendors: ['integrations', 'vendors'] as const,
	vendor: (key: string, registrationId?: string | null) =>
		// Include the pinned registration id in the cache key so switching
		// between two admin-registered OAuth apps for the same vendor slug
		// misses the cache instead of showing the previous tile's scopes.
		['integrations', 'vendor', key, registrationId ?? null] as const,
} as const;

export function useVendors() {
	return useQuery<VendorListResponse>({
		queryKey: KEYS.vendors,
		queryFn: listVendors,
		staleTime: 60_000,
	});
}

export function useVendorAuthCapabilities(
	vendorKey: string | undefined,
	registrationId?: string | null,
) {
	return useQuery<VendorAuthCapabilities>({
		queryKey: KEYS.vendor(vendorKey ?? '', registrationId ?? null),
		queryFn: () => getVendorAuthCapabilities(vendorKey as string, registrationId ?? null),
		enabled: Boolean(vendorKey),
		staleTime: 60_000,
	});
}

export function useAgentsForPicker() {
	return useQuery<AgentListResponse>({
		queryKey: ['integrations', 'agents-picker'],
		queryFn: listAgentsForPicker,
		staleTime: 30_000,
	});
}

/**
 * Review data for a connect session. `pollToken` is optional: without it the
 * read succeeds only for the target agent's owner or `org:admin`.
 */
export function useConnectSession(
	sessionId: string | undefined,
	pollToken: string | undefined,
	options?: Partial<UseQueryOptions<ReviewSession>>,
) {
	return useQuery<ReviewSession>({
		queryKey: KEYS.session(sessionId ?? '', pollToken ?? ''),
		queryFn: () => getConnectSession(sessionId as string, pollToken),
		enabled: Boolean(sessionId),
		staleTime: 5_000,
		// A 403 means the poll_token doesn't match, the session is gone, or
		// a token-less caller isn't the owner / admin (the backend
		// deliberately conflates them — no enumeration oracle). Retrying
		// can't fix any of them, so fail fast; the caller surfaces "the
		// approval link is no longer valid".
		retry: (failureCount, error) => {
			const status = (error as { status?: number | null })?.status;
			if (typeof status === 'number' && status >= 400 && status < 500) return false;
			return failureCount < 2;
		},
		// Poll while ``api_reference.version`` is null — the catalog import
		// runs asynchronously, so the value flips from null to a version
		// string once the import job completes. Once populated, stop
		// polling so we don't hammer the endpoint for no reason. Also stop
		// on 4xx errors (403 = token mismatch / session gone — terminal).
		// Callers that override the query behaviour can still pass their
		// own ``refetchInterval`` via ``options``.
		refetchInterval: (query) => {
			const status = (query.state.error as { status?: number | null } | null)?.status;
			if (typeof status === 'number' && status >= 400 && status < 500) return false;
			const data = query.state.data;
			// An edit's review is re-read so a new revision (an amend) shows
			// up while the reviewer has it open.
			if (data?.edit) return 10_000;
			if (data?.api_reference?.version) return false;
			return 2_000;
		},
		...options,
	});
}

/**
 * ``:confirm`` for every variant. ``gcTime: 0`` drops a settled mutation (and
 * the body it was called with — possibly a typed secret) from the mutation
 * cache as soon as no component observes it; callers sending a secret also
 * ``reset()`` once it settles so the body is not kept as ``variables``.
 */
export function useConfirmConnectSession(sessionId: string, pollToken: string | undefined) {
	return useMutation<ConfirmSessionResponse, Error, ConfirmSessionBody>({
		mutationFn: (body) => confirmConnectSession(sessionId, pollToken, body),
		gcTime: 0,
	});
}

/**
 * Reject an agent's connect request (the approve dialog's Reject). Refreshes
 * the open-request signals and the credentials list (the session's pending
 * credential goes with it).
 */
export function useRejectConnectSession() {
	const client = useQueryClient();
	return useMutation<void, Error, { sessionId: string }>({
		mutationFn: ({ sessionId }) => rejectConnectSession(sessionId),
		onSuccess: () => {
			void client.invalidateQueries({ queryKey: ['credentials'] });
			void client.invalidateQueries({ queryKey: connectRequestsKey });
		},
	});
}

function vendorOperationsKey(
	api: { vendor: string; name: string | null; version: string | null } | null | undefined,
) {
	return [
		'integrations',
		'operations',
		api?.vendor ?? '',
		api?.name ?? '',
		api?.version ?? '',
		'all',
	] as const;
}

/** The first read's pages so far; `null` when nothing is in flight. */
function vendorOperationsProgressKey(
	api: { vendor: string; name: string | null; version: string | null } | null | undefined,
) {
	return [
		'integrations',
		'operations-progress',
		api?.vendor ?? '',
		api?.name ?? '',
		api?.version ?? '',
	] as const;
}

/**
 * Fetch every operation for a vendor's imported OpenAPI. Follows
 * ``next_cursor`` server-side pagination until the full list is loaded
 * (via ``listAllVendorOperations``) so the rules-page preview,
 * autocomplete, and grouper all see every operation — a single 50/200-
 * op page would leave large vendors like GitHub with most of their
 * surface hidden. Polls every 2s while ``data`` is ``null`` (import
 * still queued — the client returns null on 404). ``enabled`` gates
 * the whole thing to when the caller actually needs it (e.g. only on
 * the rules phase).
 * ``data`` is only ever the whole list; a refetch publishes no partial pages, so
 * readers never see it shrink back to one page.
 */
export function useVendorOperations(
	api: { vendor: string; name: string | null; version: string | null } | null | undefined,
	opts: { enabled?: boolean } = {},
) {
	const ready = !!api && !!api.name && !!api.version;
	const queryClient = useQueryClient();
	const key = vendorOperationsKey(api);
	return useQuery<VendorOperationsPage | null>({
		queryKey: key,
		queryFn: async () => {
			const progressKey = vendorOperationsProgressKey(api);
			const held = queryClient.getQueryData<VendorOperationsPage | null>(key) != null;
			const publish = (progress: VendorOperationsProgress | null): void => {
				if (!held) queryClient.setQueryData(progressKey, progress);
			};
			try {
				const page = await listAllVendorOperations(
					api!.vendor,
					api!.name as string,
					api!.version as string,
					publish,
				);
				if (page == null) publish(null);
				return page;
			} catch (err) {
				publish(null);
				throw err;
			}
		},
		enabled: (opts.enabled ?? true) && ready,
		// Poll while ``data`` is null (import still queued). Once ops land,
		// stop polling.
		refetchInterval: (query) => (query.state.data == null ? 2_000 : false),
		staleTime: 30_000,
	});
}

/** One API's whole operation list, as {@link useVendorOperationsMany} reports it. */
export interface VendorOperationsResult {
	status: 'loading' | 'ready' | 'unavailable';
	operations: VendorOperation[];
}

/**
 * {@link useVendorOperations} for a list of APIs at once — the same cache
 * slices, so a list another surface already read costs nothing. Results are in
 * `apis` order. An API with no list (404 or a failed read) is `unavailable`.
 */
export function useVendorOperationsMany(
	apis: ReadonlyArray<{ vendor: string; name: string | null; version: string | null }>,
	opts: { enabled?: boolean } = {},
): VendorOperationsResult[] {
	const enabled = opts.enabled ?? true;
	return useQueries({
		queries: apis.map((api) => ({
			queryKey: vendorOperationsKey(api),
			queryFn: () =>
				listAllVendorOperations(api.vendor, api.name as string, api.version as string),
			enabled: enabled && !!api.name && !!api.version,
			staleTime: 30_000,
		})),
		combine: combineOperations,
	});
}

/** Module-level, so `useQueries` sees one `combine` and keeps its result stable. */
function combineOperations(
	results: ReadonlyArray<{
		data?: VendorOperationsPage | null;
		isError: boolean;
		isFetched: boolean;
	}>,
): VendorOperationsResult[] {
	return results.map((r): VendorOperationsResult => {
		if (r.data) return { status: 'ready', operations: r.data.data };
		if (r.isError || (r.isFetched && r.data === null)) {
			return { status: 'unavailable', operations: [] };
		}
		return { status: 'loading', operations: [] };
	});
}

export interface VendorOperationsLoad {
	query: ReturnType<typeof useVendorOperations>;
	/** Every operation read so far (the whole list once `complete`). */
	operations: VendorOperation[];
	complete: boolean;
}

const NO_OPERATIONS: VendorOperation[] = [];

/**
 * {@link useVendorOperations} plus the pages read so far. Anything that counts or
 * judges against the list must wait for `complete`.
 */
export function useVendorOperationsProgress(
	api: { vendor: string; name: string | null; version: string | null } | null | undefined,
	opts: { enabled?: boolean } = {},
): VendorOperationsLoad {
	const query = useVendorOperations(api, opts);
	const progress = useQuery<VendorOperationsProgress | null>({
		queryKey: vendorOperationsProgressKey(api),
		queryFn: skipToken,
	});
	const whole = query.data?.data;
	const partial = progress.data?.data;
	return {
		query,
		operations: whole ?? partial ?? NO_OPERATIONS,
		complete: whole != null,
	};
}

export function useStartIntegrationConnect() {
	return useMutation<ConnectResponse, Error, ConnectRequest>({
		mutationFn: (body) => startIntegrationConnect(body),
	});
}

/**
 * Bring an open edit up to date with its binding. Reads report ``stale`` and
 * write nothing, so the client asks for the rebase: on opening a review the
 * caller can approve, and from the changed-request banner while it is open.
 * It is a write against the connect bucket, so never on a bystander's read.
 */
export function useRebaseConnectSession(sessionId: string, pollToken?: string) {
	const client = useQueryClient();
	return useMutation<AmendedSession, Error, void>({
		mutationFn: () => rebaseConnectSession(sessionId, pollToken),
		onSuccess: () => {
			void client.invalidateQueries({ queryKey: ['integrations', 'session', sessionId] });
			void client.invalidateQueries({
				queryKey: ['integrations', 'session-revisions', sessionId],
			});
		},
	});
}

/**
 * A reviewer's change to a request's rules (or an edit's scopes), saved as a
 * revision of the request. The review and its history are re-read so the new
 * revision shows as the one to approve.
 */
export function useAmendConnectSession(sessionId: string) {
	const client = useQueryClient();
	return useMutation<AmendedSession, Error, AmendSessionBody>({
		mutationFn: (body) => amendConnectSession(sessionId, body),
		onSuccess: () => {
			void client.invalidateQueries({ queryKey: ['integrations', 'session', sessionId] });
			void client.invalidateQueries({
				queryKey: ['integrations', 'session-revisions', sessionId],
			});
		},
	});
}

/** Open an edit of a binding's access; the open-request signals pick it up. */
export function useStartEditConnection() {
	const client = useQueryClient();
	return useMutation<EditConnectionResult, Error, EditConnectionBody>({
		mutationFn: (body) => startEditConnection(body),
		onSuccess: () => {
			void client.invalidateQueries({ queryKey: connectRequestsKey });
		},
	});
}

/**
 * One binding's full access read: its rules, the attached rule set (whose
 * rules apply instead), its granted scopes and suspension. Nested under the
 * binding-permissions slice, so a rules save anywhere refreshes it.
 */
export function useBindingAccess(
	agentId: string,
	credentialId: string,
	options?: { enabled?: boolean },
) {
	return useQuery<BindingAccessResponse>({
		queryKey: [...bindingPermissionsKey(agentId, credentialId), 'access'] as const,
		queryFn: () => getBindingAccess(agentId, credentialId),
		enabled: options?.enabled ?? true,
	});
}

/**
 * Bind a credential to a batch of agents in "start blocked" mode (no
 * rules). Powers the post-connect "Bind to more agents" CTA: after
 * the user finishes the OAuth flow, they can tick a set of other
 * agents that should also have access to the credential, and click
 * Bind. The per-binding rules the user authored at ``:confirm`` were
 * specific to the primary (agent, credential) pair — additional
 * agents get suspended rows that the user grants access from each
 * agent's page.
 *
 * Serial rather than parallel: a 409 (already-bound out-of-band) on
 * one agent shouldn't cancel the others' in-flight requests. The
 * mutation invalidates each touched agent's binding list and the
 * credential's bindings list so the surrounding UI refreshes without
 * a manual reload.
 */
/**
 * The agent-side caches a binding change touches, as literals mirroring
 * `agentsKeys` (shared code can't import the agents module): each agent's
 * binding list and its rules on this credential, plus the credential's agent
 * roster — the slice the API hub's "Who can use it" and the Library's
 * workspace agent counts read (the prefix also sweeps its all-pages variant).
 *
 * Resolves once the on-screen ones have refetched. The mutations return it
 * from `onSettled`, so they stay pending — and a caller's `onSuccess` (a
 * dialog closing onto the card) waits — until those surfaces are current. A
 * read that raced the run (the binding listed before its rules landed) would
 * otherwise show its stale "Blocked" until the refetch lands.
 */
export function invalidateBindingSurfaces(
	client: QueryClient,
	credentialId: string,
	agentIds: readonly string[],
): Promise<unknown> {
	return Promise.all([
		...agentIds.flatMap((aid) => [
			client.invalidateQueries({
				queryKey: [...sharedQueryKeys.agentsRoot, 'credential-bindings', aid],
			}),
			client.invalidateQueries({
				queryKey: bindingPermissionsKey(aid, credentialId),
			}),
		]),
		client.invalidateQueries({ queryKey: credentialKeys.agents(credentialId) }),
		client.invalidateQueries({ queryKey: bindingsEndingSoonKey }),
	]);
}

/**
 * What an applied edit changes, refreshed: the binding (its rules, its
 * suspension, the tiles over it), every agent the credential's new scopes
 * reach, and the shared rule sets (an edit may change the one attached).
 */
export function invalidateEditSurfaces(
	client: QueryClient,
	edit: {
		binding: { agent_id: string; credential_id: string };
		other_bound_agents: { agent_id: string }[];
		other_bound_agents_truncated?: boolean;
	},
): Promise<unknown> {
	// The named agents are a capped list, so past the cap naming them one by
	// one leaves the rest serving access the change has already altered. When
	// the review says there are more, drop the agent slices wholesale.
	if (edit.other_bound_agents_truncated) {
		return Promise.all([
			client.invalidateQueries({ queryKey: sharedQueryKeys.agentsRoot }),
			client.invalidateQueries({
				queryKey: credentialKeys.agents(edit.binding.credential_id),
			}),
		]);
	}
	return Promise.all([
		invalidateBindingSurfaces(client, edit.binding.credential_id, [
			edit.binding.agent_id,
			...edit.other_bound_agents.map((a) => a.agent_id),
		]),
		client.invalidateQueries({ queryKey: [...sharedQueryKeys.agentsRoot, 'rule-set'] }),
	]);
}

/** Mirrors `agentsKeys.bindingPermissions` — the agent rules editor reads the same slice. */
function bindingPermissionsKey(agentId: string, credentialId: string) {
	return [...sharedQueryKeys.agentsRoot, 'binding-permissions', agentId, credentialId] as const;
}

export interface BindResult {
	/** Agents bound whose rules couldn't be saved — bound, but blocked until they are. */
	rulesFailed: string[];
}

/**
 * Bind a credential to each agent (`POST /agents/{id}/credentials`, created
 * blocked), then — when `rules` is given — replace that binding's rules
 * (`PUT …/permissions`), agent by agent, so each one is either fully granted
 * or reported. A failed bind stops the run (agents before it stay bound); a
 * failed rules save doesn't — it lands in `rulesFailed` for a retry
 * ({@link useApplyBindingRules}). Caches are invalidated whatever the outcome,
 * so a run that fails partway still shows the binds that landed. Every binding
 * gets the same `expiresIn` (seconds), worked out by the server for each bind;
 * `null` is a confirmed "No expiry", sent as such (see
 * {@link bindCredentialToAgentBlocked}).
 */
export function useBindCredentialToAgents() {
	const client = useQueryClient();
	return useMutation<
		BindResult,
		Error,
		{
			credentialId: string;
			agentIds: readonly string[];
			rules?: readonly PermissionRuleSchema[];
			/** How long each lasts, in seconds; `null` is "No expiry". */
			expiresIn?: number | null;
			/** The idle limit in seconds, the same for every binding. */
			maxIdlePeriod?: number | null;
			/** Warn the owner before the access ends (its end date or idle limit). */
			idleWarning?: boolean;
			/** The use count (1 is single use), the same for every binding. */
			maxQuota?: number | null;
			/** What a call gets once the access has ended, the same for every binding. */
			afterExpiry?: 'hold' | 'refuse';
		}
	>({
		mutationFn: async ({ credentialId, agentIds, rules, ...policy }) => {
			const rulesFailed: string[] = [];
			for (const aid of agentIds) {
				await bindCredentialToAgentBlocked(aid, credentialId, policy);
				if (!rules) continue;
				try {
					await replaceBindingPermissions(aid, credentialId, [...rules]);
				} catch {
					rulesFailed.push(aid);
				}
			}
			return { rulesFailed };
		},
		onSettled: (_res, _err, { credentialId, agentIds }) =>
			invalidateBindingSurfaces(client, credentialId, agentIds),
	});
}

/**
 * Renew one binding (`POST …:renew`: restart its idle clock, restore its uses,
 * move its end date by its renewal period) and/or change the limits given
 * (`PATCH`, see {@link BindingChange}): `renew: false` is an edit alone, which
 * restarts nothing. Every surface showing the binding refetches before the
 * mutation settles, so its status never reads "Expired" after a renewal.
 */
export function useRenewCredentialBinding() {
	const client = useQueryClient();
	// Resolves to the binding's end date after the renewal (null: none).
	return useMutation<
		string | null,
		Error,
		{ agentId: string; credentialId: string; renew: boolean } & BindingChange
	>({
		mutationFn: ({ agentId, credentialId, renew, ...change }) =>
			changeCredentialBinding(agentId, credentialId, change, { renew }),
		onSettled: (_res, _err, { agentId, credentialId }) =>
			invalidateBindingSurfaces(client, credentialId, [agentId]),
	});
}

/** Save `rules` on existing bindings (the Retry after a bind's rules failed). */
export function useApplyBindingRules() {
	const client = useQueryClient();
	return useMutation<
		BindResult,
		Error,
		{
			credentialId: string;
			agentIds: readonly string[];
			rules: readonly PermissionRuleSchema[];
		}
	>({
		mutationFn: async ({ credentialId, agentIds, rules }) => {
			const rulesFailed: string[] = [];
			for (const aid of agentIds) {
				try {
					await replaceBindingPermissions(aid, credentialId, [...rules]);
				} catch {
					rulesFailed.push(aid);
				}
			}
			return { rulesFailed };
		},
		onSettled: (_res, _err, { credentialId, agentIds }) =>
			invalidateBindingSurfaces(client, credentialId, agentIds),
	});
}

/** Where one binding's access stands, from its saved operator rules. */
export type BindingAccessState = 'loading' | 'unknown' | 'blocked' | 'open';

/** No operator `allow` or Ask rule ⇒ the broker denies every call (default
 * deny). An Ask rule's calls run once a reviewer approves them. */
function accessFromRules(rules: readonly PermissionRuleReadSchema[]): 'blocked' | 'open' {
	return rules.some(
		(r) =>
			!r._system && (String(r.effect) === 'allow' || String(r.effect) === 'require-approval'),
	)
		? 'open'
		: 'blocked';
}

/**
 * Under `agentsKeys.ruleSet(id)`, never AT it: that slice holds the agents
 * module's mapped `BindingRuleSetEntity`, while this read caches the wire
 * `RuleSetResponse`. One key holding two shapes would hand whichever surface
 * reads second the other's object (an `undefined` binding count, a missing
 * `id`). Nesting one level down keeps the prefix, so the agents module's
 * `ruleSetRoot()` / `ruleSet(id)` invalidations still reach this read and a
 * save in the rule-set panel still shows here.
 */
function ruleSetKey(ruleSetId: string) {
	return [...sharedQueryKeys.agentsRoot, 'rule-set', ruleSetId, 'access'] as const;
}

/** One binding, as the access read needs it. */
export interface BindingAccessPair {
	agentId: string;
	credentialId: string;
	/**
	 * The shared rule set attached to the binding, or `null`/absent for one
	 * governed by its own inline rules.
	 */
	ruleSetId?: string | null;
}

/**
 * The access state of each (agent, credential) binding, keyed
 * `${agentId}\n${credentialId}`.
 *
 * Read from whatever the BROKER evaluates, which is the attached rule set when
 * there is one and the binding's inline rules otherwise — a set takes
 * precedence and leaves the inline list dormant. Judging a governed binding by
 * its dormant inline rules would read "Blocked" over a rule set that allows the
 * call (#1543). Both reads use the same cache slices as
 * the agent's rules editor and its rule-set panel, so a save there shows here.
 */
export function useBindingAccessStates(
	pairs: ReadonlyArray<BindingAccessPair>,
): ReadonlyMap<string, BindingAccessState> {
	// Deduplicated and sorted so the query list is stable across renders that
	// only reorder the bindings.
	const ruleSetIds = useMemo(() => {
		const ids = new Set<string>();
		for (const p of pairs) if (p.ruleSetId) ids.add(p.ruleSetId);
		return [...ids].sort();
	}, [pairs]);

	const combineRuleSets = useCallback(
		(results: { data?: RuleSetResponse; isError: boolean }[]) => {
			const map = new Map<string, BindingAccessState>();
			results.forEach((r, i) => {
				const id = ruleSetIds[i];
				if (id == null) return;
				map.set(
					id,
					r.data ? accessFromRules(r.data.rules) : r.isError ? 'unknown' : 'loading',
				);
			});
			return map;
		},
		[ruleSetIds],
	);
	const ruleSetStates = useQueries({
		queries: ruleSetIds.map((ruleSetId) => ({
			queryKey: ruleSetKey(ruleSetId),
			queryFn: () => getPermissionRuleSet(ruleSetId),
		})),
		combine: combineRuleSets,
	});

	// The inline list is only read for bindings that actually use it: a governed
	// binding's inline rules decide nothing, so fetching them says nothing.
	const inlinePairs = useMemo(() => pairs.filter((p) => !p.ruleSetId), [pairs]);
	const combine = useCallback(
		(results: { data?: PermissionRuleReadSchema[]; isError: boolean }[]) => {
			const map = new Map<string, BindingAccessState>();
			results.forEach((r, i) => {
				const pair = inlinePairs[i];
				if (!pair) return;
				map.set(
					`${pair.agentId}\n${pair.credentialId}`,
					r.data ? accessFromRules(r.data) : r.isError ? 'unknown' : 'loading',
				);
			});
			return map;
		},
		[inlinePairs],
	);
	const inlineStates = useQueries({
		queries: inlinePairs.map(({ agentId, credentialId }) => ({
			queryKey: bindingPermissionsKey(agentId, credentialId),
			queryFn: () => listBindingPermissions(agentId, credentialId),
		})),
		combine,
	});

	return useMemo(() => {
		const map = new Map<string, BindingAccessState>();
		for (const pair of pairs) {
			const key = `${pair.agentId}\n${pair.credentialId}`;
			map.set(
				key,
				pair.ruleSetId
					? (ruleSetStates.get(pair.ruleSetId) ?? 'loading')
					: (inlineStates.get(key) ?? 'loading'),
			);
		}
		return map;
	}, [pairs, ruleSetStates, inlineStates]);
}

/**
 * Cancel an in-flight connect session (Cancel button, dialog dismiss,
 * unmount cleanup while phase != terminal). Idempotent by construction
 * — the ``:cancel`` route no-ops on already-terminal sessions — so
 * callers can fire this without state-guarding it themselves.
 */
export function useCancelConnectSession() {
	const client = useQueryClient();
	return useMutation<void, Error, { sessionId: string; pollToken?: string }>({
		mutationFn: ({ sessionId, pollToken }) => cancelConnectSession(sessionId, pollToken),
		onSuccess: () => {
			// The credential + session are cascade-deleted on the backend;
			// invalidate so the credentials list and the open-request
			// signals drop the stale rows.
			void client.invalidateQueries({ queryKey: ['credentials'] });
			void client.invalidateQueries({ queryKey: connectRequestsKey });
		},
	});
}

/**
 * The open-request list's key. Under the attention root, so anything that
 * refreshes the inbox (an approval decided elsewhere) refreshes it too.
 */
export const connectRequestsKey = [...sharedQueryKeys.attentionRoot, 'connect-requests'] as const;

/** Same cadence as the rest of the inbox: roughly live without a push channel. */
const CONNECT_REQUESTS_REFETCH_MS = 45_000;

/**
 * Connect sessions an agent opened and is still waiting on a human for
 * (`created` / `awaiting_app` / `polling`), oldest first — the live state behind the
 * attention inbox's "waiting for you" rows and the Agents page section.
 * Pass `enabled: false` for a caller who cannot read credentials (the list
 * needs `credentials:read` or `owner:credentials:read`).
 */
export function useOpenConnectRequests(options?: { enabled?: boolean }) {
	return useQuery<ConnectSessionSummaryResponse[]>({
		queryKey: connectRequestsKey,
		queryFn: listOpenConnectRequests,
		enabled: options?.enabled ?? true,
		staleTime: 30_000,
		refetchInterval: CONNECT_REQUESTS_REFETCH_MS,
	});
}

const grantLimitsKey = ['grant-policy-limits'] as const;

/**
 * The org's defaults and maximums for new grants and agents. Deployment config,
 * so read once a session; while loading, or if the read fails, there are none
 * (the server still enforces its own).
 */
export function useGrantPolicyLimits(): GrantLimits {
	const query = useQuery({
		queryKey: grantLimitsKey,
		queryFn: getGrantPolicyLimits,
		staleTime: Infinity,
		retry: false,
	});
	const data = query.data;
	if (!data) return NO_GRANT_LIMITS;
	return {
		expires: {
			defaultSeconds: isoDurationSeconds(data.expires_in.default),
			maxSeconds: isoDurationSeconds(data.expires_in.max),
		},
		idle: {
			defaultSeconds: isoDurationSeconds(data.idle_period.default),
			maxSeconds: isoDurationSeconds(data.idle_period.max),
		},
		singleUseByDefault: data.single_use_by_default,
		loaded: true,
	};
}

/** The "Ending soon" list's key, under the attention root like the other inbox rows. */
export const bindingsEndingSoonKey = [
	...sharedQueryKeys.attentionRoot,
	'bindings-ending-soon',
] as const;

/**
 * Bindings that will soon reach their end date or idle limit, with the warning on (see
 * {@link listBindingsEndingSoon}). The window is two days, so the inbox's
 * cadence is plenty; any renewal refreshes it at once.
 */
export function useBindingsEndingSoon(options?: { enabled?: boolean }) {
	return useQuery<EndingSoonBindingResponse[]>({
		queryKey: bindingsEndingSoonKey,
		queryFn: listBindingsEndingSoon,
		enabled: options?.enabled ?? true,
		staleTime: 60_000,
		refetchInterval: CONNECT_REQUESTS_REFETCH_MS,
	});
}

/**
 * Poll the vendor status. Callers set `enabled` to control when polling runs;
 * TanStack Query's `refetchInterval` drives the cadence. On terminal states
 * (connected / failed / expired) the caller should flip `enabled=false`.
 */
/** A session's revisions, for the review's history view. */
export function useConnectSessionRevisions(
	sessionId: string,
	pollToken: string | undefined,
	options?: { enabled?: boolean },
) {
	return useQuery<SessionRevision[]>({
		queryKey: ['integrations', 'session-revisions', sessionId, pollToken ?? ''] as const,
		queryFn: () => listConnectSessionRevisions(sessionId, pollToken),
		enabled: options?.enabled ?? true,
		staleTime: 5_000,
	});
}

export function usePollConnectSessionStatus(
	sessionId: string,
	pollToken: string | undefined,
	options?: {
		enabled?: boolean;
		intervalMs?: number;
	},
) {
	return useQuery<StatusResponse>({
		queryKey: KEYS.status(sessionId, pollToken ?? ''),
		queryFn: () => pollConnectSessionStatus(sessionId, pollToken),
		enabled: options?.enabled ?? true,
		// Default matches RFC 8628 §3.5's device-flow ``interval`` fallback
		// (5s) so a caller that forgets to thread ``poll_interval_seconds``
		// from the challenge still hits the spec-correct cadence rather
		// than an out-of-spec 3s hammer. All wired-up callers should
		// override via ``intervalMs``.
		refetchInterval: options?.enabled === false ? false : (options?.intervalMs ?? 5000),
		refetchIntervalInBackground: true,
		staleTime: 0,
		gcTime: 0,
	});
}

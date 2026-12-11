/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { AgentCreateRequest } from '../models/AgentCreateRequest';
import type { AgentListResponse } from '../models/AgentListResponse';
import type { AgentPatchRequest } from '../models/AgentPatchRequest';
import type { AgentPermissionsRequest } from '../models/AgentPermissionsRequest';
import type { AgentPermissionsResponse } from '../models/AgentPermissionsResponse';
import type { AgentResponse } from '../models/AgentResponse';
import type { ApiKeyHistoryResponse } from '../models/ApiKeyHistoryResponse';
import type { ApiKeyInfoResponse } from '../models/ApiKeyInfoResponse';
import type { ApiKeyResponse } from '../models/ApiKeyResponse';
import type { ClaimRequest } from '../models/ClaimRequest';
import type { CredentialBindingListResponse } from '../models/CredentialBindingListResponse';
import type { CredentialBindingPatchRequest } from '../models/CredentialBindingPatchRequest';
import type { CredentialBindingResponse } from '../models/CredentialBindingResponse';
import type { CredentialBindRequest } from '../models/CredentialBindRequest';
import type { DenyRequest } from '../models/DenyRequest';
import type { EndingSoonBindingListResponse } from '../models/EndingSoonBindingListResponse';
import type { GrantPolicyLimitsResponse } from '../models/GrantPolicyLimitsResponse';
import type { JwksUpdateRequest } from '../models/JwksUpdateRequest';
import type { OAuthGrantListResponse } from '../models/OAuthGrantListResponse';
import type { CancelablePromise } from '../core/CancelablePromise';
import { OpenAPI } from '../core/OpenAPI';
import { request as __request } from '../core/request';
export class AgentsService {
    /**
     * List visible agents
     * List the agents the caller can see, newest first.
     *
     * Visibility is scoped to the caller: `org:admin` sees every agent; anyone
     * else sees the agents they own. An agent caller also sees itself, and with
     * `owner:agents:read` its owner's agents. Filter by lifecycle `status`
     * (`pending`, `active`, `rejected`, `disabled`, `archived`). Results are
     * cursor-paginated: pass `next_cursor` from the previous page as `cursor`
     * while `has_more` is true.
     * @returns AgentListResponse Successful Response
     * @throws ApiError
     */
    public static listAgents({
        cursor,
        limit = 50,
        status,
    }: {
        /**
         * Cursor from a previous page's `next_cursor`; omit for the first page.
         */
        cursor?: (string | null),
        /**
         * Maximum number of agents to return (1-200, default 50).
         */
        limit?: number,
        /**
         * Only return agents in this lifecycle status: `pending`, `active`, `rejected`, `disabled` or `archived`.
         */
        status?: (string | null),
    }): CancelablePromise<AgentListResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/agents',
            query: {
                'cursor': cursor,
                'limit': limit,
                'status': status,
            },
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Create an agent
     * Create an agent owned by the caller.
     *
     * The agent is `active` immediately and owned by the caller. Supply `name`
     * (required), an optional `description`, and optional `permissions`. When
     * `permissions` is omitted the agent gets the default agent permission set.
     * When supplied, every permission must be one the caller may grant (see
     * `grantable_by_caller` on `GET /permissions`); otherwise the request fails
     * with 403 (`agent_permission_not_grantable`). Returns the created agent.
     *
     * The agent has no way to authenticate yet. Follow up with
     * `POST /agents/{agent_id}:generate-api-key` (or `PUT /agents/{agent_id}/jwks`
     * for JWT-bearer), and bind credentials with `POST /agents/{agent_id}/credentials`.
     * @returns AgentResponse Successful Response
     * @throws ApiError
     */
    public static createAgent({
        requestBody,
    }: {
        /**
         * Request body for creating an agent manually.
         */
        requestBody: AgentCreateRequest,
    }): CancelablePromise<AgentResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/agents',
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * List credential bindings ending soon
     * List bindings that will reach their end date or idle limit soon.
     *
     * Only bindings whose owner turned on the warning (`idle_warning`) and which
     * have not been suspended or ended, where either the end date is within the
     * next 48 hours (for a binding granted for 4 days or more) or the idle
     * deadline (`idle_expires_at`) is (for an idle limit of 4 days or more).
     * `ends_at` and `ending` give the nearer of the two. The same bindings get a
     * `credential_grant.expiring` or `credential_grant.idle_expiring` event, once
     * per end date or idle period. Soonest first. Scoped like the agents list: `org:admin` sees
     * every agent's bindings, anyone else their own agents'.
     * @returns EndingSoonBindingListResponse Successful Response
     * @throws ApiError
     */
    public static listCredentialBindingsEndingSoon(): CancelablePromise<EndingSoonBindingListResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/agents/credentials:ending-soon',
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Get the org's grant defaults and maximums
     * The org's defaults and maximums for new credential grants.
     *
     * A default applies when a request creating a grant sets no
     * policy; a maximum refuses (422 `grant_policy_limit_exceeded`) anything
     * longer, or no limit at all, on every path that creates or renews one. The
     * console preselects the defaults and disables choices above a maximum.
     * Readable by any signed-in caller.
     * @returns GrantPolicyLimitsResponse Successful Response
     * @throws ApiError
     */
    public static getGrantPolicyLimits(): CancelablePromise<GrantPolicyLimitsResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/agents/credentials:policy',
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Archive an agent
     * Archive an agent — or, with ``purge=true``, hard-delete it.
     *
     * Archive keeps the row for history, but the action is not reversible and
     * the agent's authority is swept: permission grants, credential bindings, and
     * OAuth consent grants are revoked. For the reversible kill switch use
     * ``:disable`` / ``:enable`` instead.
     *
     * Purge removes the agent and its authority and session rows; it archives
     * first if needed, so the agent's authority is gone before any cleanup runs,
     * and a failed purge leaves the agent archived and can be retried. Archive
     * returns 409 for an already-archived agent; purge accepts any status.
     * @returns void
     * @throws ApiError
     */
    public static archiveAgent({
        agentId,
        purge = false,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
        /**
         * Default false: the agent is archived (terminal-but-kept; its row stays for history). true hard-deletes the agent from any status, together with its tokens, consent grants, permission grants and rules, bindings and connect sessions, and cancels its queued and running jobs. History (audit entries, events, execution records, finished jobs, notes) and the credentials it created are kept; once the agent is gone that history is visible to org:admin only.
         */
        purge?: boolean,
    }): CancelablePromise<void> {
        return __request(OpenAPI, {
            method: 'DELETE',
            url: '/agents/{agent_id}',
            path: {
                'agent_id': agentId,
            },
            query: {
                'purge': purge,
            },
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                409: `Archive on an already-archived agent (\`invalid_transition\`); \`purge=true\` accepts any status`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Get an agent
     * Get one agent's profile and lifecycle state.
     *
     * Returns the agent's name, description, owner, `status`, approval or
     * denial details, and whether it currently has an API key (`has_api_key`).
     * Readable by the agent itself, its owner, `org:admin`, and a caller holding
     * `agents:read` (implied by `agents:write`); an agent outside the caller's
     * visibility answers 404.
     * @returns AgentResponse Successful Response
     * @throws ApiError
     */
    public static getAgent({
        agentId,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
    }): CancelablePromise<AgentResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/agents/{agent_id}',
            path: {
                'agent_id': agentId,
            },
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                404: `No such agent, or an agent outside the caller's visibility (\`actor_not_found\`) — a 404 here can mean the agent exists but is not visible to you, so retrying will not help`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Update an agent
     * Partially update an agent's `name`, `description` or `owner_id`.
     *
     * Only the fields present in the body change; an empty body returns the
     * agent unchanged. Allowed for the agent's owner or an `org:admin` (anyone
     * else gets 404). Changing `owner_id` transfers ownership, is
     * `org:admin`-only, revokes every active OAuth client grant bound to the
     * agent (so the new owner must re-consent any connected client), suspends
     * active credential bindings to credentials outside the new owner's
     * ownership, and revokes agent permission grants above the new owner's
     * permission ceiling (grant those permissions to the new owner first to
     * keep them on the agent). The agent's API key is unaffected. An archived
     * agent cannot be updated (409). Returns the updated agent.
     * @returns AgentResponse Successful Response
     * @throws ApiError
     */
    public static updateAgent({
        agentId,
        requestBody,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
        /**
         * Request body for partially updating an agent.
         */
        requestBody: AgentPatchRequest,
    }): CancelablePromise<AgentResponse> {
        return __request(OpenAPI, {
            method: 'PATCH',
            url: '/agents/{agent_id}',
            path: {
                'agent_id': agentId,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                404: `No such agent, or a caller who is neither the agent's owner nor an \`org:admin\` — anyone else gets 404 (\`actor_not_found\`), so a 404 here can mean the agent exists but is not yours to update`,
                409: `An archived agent cannot be updated (\`invalid_transition\`)`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Get an agent's API key metadata
     * Describe an agent's API key without revealing it.
     *
     * Returns the key record's `id`, `status` (`active`, or `revoked` once
     * revoked), `created_at`, `rotated_at` and `created_by`. The plaintext key
     * is never returned — it is shown once, by `:generate-api-key`. Metadata
     * stays available after revocation; the body is `null` if the agent never
     * had a key. Allowed for the agent's owner or an `org:admin`.
     * @returns any Successful Response
     * @throws ApiError
     */
    public static getAgentApiKeyInfo({
        agentId,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
    }): CancelablePromise<(ApiKeyInfoResponse | null)> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/agents/{agent_id}/api-key',
            path: {
                'agent_id': agentId,
            },
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Get an agent's API key history
     * List recent API key rotations and revocations for an agent.
     *
     * Each entry gives the audit `action`, its `reason` (key rotated or key
     * revoked), the acting `actor_id`, and `occurred_at`. Drawn from the agent's
     * 50 most recent audit entries, newest first, so very old key events may
     * not appear; it is not paginated. Allowed for the agent's owner or an
     * `org:admin`.
     * @returns ApiKeyHistoryResponse Successful Response
     * @throws ApiError
     */
    public static getAgentApiKeyHistory({
        agentId,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
    }): CancelablePromise<ApiKeyHistoryResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/agents/{agent_id}/api-key/history',
            path: {
                'agent_id': agentId,
            },
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * List an agent's credential bindings
     * List the credentials bound directly to an agent.
     *
     * Each binding names the credential, the API it serves, when it was bound,
     * whether it is `suspended` (and why), any attached permission
     * `rule_set_id`, and `last_attempted_use_at`: when the agent last attempted a
     * call through the credential (null if never). Credential secrets are never
     * returned. Readable like `GET /agents/{agent_id}`: by the agent itself, its
     * owner, `org:admin`, and a caller holding `agents:read` (implied by
     * `agents:write`); 404 otherwise. The list is not paginated.
     * @returns CredentialBindingListResponse Successful Response
     * @throws ApiError
     */
    public static listAgentCredentials({
        agentId,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
    }): CancelablePromise<CredentialBindingListResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/agents/{agent_id}/credentials',
            path: {
                'agent_id': agentId,
            },
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                404: `No such agent, or an agent the caller may not read — readable by the agent itself, its owner, \`org:admin\`, and a caller holding \`agents:read\`; 404 otherwise (\`actor_not_found\`), so a 404 here can mean the agent exists but is not visible to you`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Bind a credential to an agent
     * Let an agent use a credential by binding it directly.
     *
     * A new binding starts with no permission rules, so the agent can make no
     * calls with it until rules are set or a rule set is attached. The caller
     * must be able to see the agent and must own the credential (or hold
     * `org:admin`). A credential that does not exist or that the caller does
     * not own returns 404; binding the same credential twice returns 409
     * (`credential_binding_conflict`), and a credential managed by an extension
     * returns 409 (`credential_managed`). An agent binding itself is refused with
     * 409 while it holds a suspended (`credential_binding_suspended`) or expired
     * (`credential_binding_expired`) binding for an API the credential also
     * serves: only the operator lifts that cut-off, and a second binding would
     * route around it (suspension is reported first). An optional `expires_in`
     * (how long it lasts) or `expires_at` (future only, otherwise 422; not both)
     * ends the binding then; omit both for a binding that never expires. The
     * binding stores `renewal_period`, how long each `:renew` grants: `expires_in`
     * by default, or the time from now to `expires_at`. An agent binding itself
     * while it holds a live, limited binding for an API the credential also
     * serves is held within it: a limit it leaves out takes the tighter of the
     * existing one and the org default, and an end date or idle limit it sets
     * looser than the existing one (or "none" beside one) is refused with 422
     * (`grant_policy_limit_exceeded`). Beside a binding with a use count it is
     * refused outright (422 on `max_quota`): a second binding's uses would add
     * to it, so the agent asks its owner with a connection request instead.
     * Returns the new binding.
     * @returns CredentialBindingResponse Successful Response
     * @throws ApiError
     */
    public static bindAgentCredential({
        agentId,
        requestBody,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
        /**
         * Request body for directly binding a credential to an agent.
         */
        requestBody: CredentialBindRequest,
    }): CancelablePromise<CredentialBindingResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/agents/{agent_id}/credentials',
            path: {
                'agent_id': agentId,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                404: `The agent is not visible to the caller (\`actor_not_found\`), or a credential that does not exist or that the caller does not own (\`credential_not_found\`)`,
                409: `The same credential is already bound to this agent (\`credential_binding_conflict\`), the credential is managed by an extension and cannot be bound (\`credential_managed\`), or an agent binding itself already holds a suspended (\`credential_binding_suspended\`) or expired (\`credential_binding_expired\`) binding for an API the credential serves`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Suspend or remove a credential binding
     * Stop an agent using a credential: suspend the binding, or purge it.
     *
     * By default the binding is **suspended**: the agent loses access at once,
     * but the binding and its permission rules are kept, and
     * `POST /agents/{agent_id}/credentials/{credential_id}:resume` restores it.
     * With `purge=true` the binding and its inline permission rules are deleted
     * outright, so a later re-bind starts from deny-all. An agent may suspend
     * its own binding but not purge it, even with `org:admin`. Both modes are audited. Returns 204; a
     * missing binding returns 404.
     * @returns void
     * @throws ApiError
     */
    public static unbindAgentCredential({
        agentId,
        credentialId,
        purge = false,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
        /**
         * ID of the credential bound to the agent.
         */
        credentialId: string,
        /**
         * Default false: the binding is suspended (reversible; its permission rules survive and :resume restores access). true deletes the binding row outright, together with its inline permission rules.
         */
        purge?: boolean,
    }): CancelablePromise<void> {
        return __request(OpenAPI, {
            method: 'DELETE',
            url: '/agents/{agent_id}/credentials/{credential_id}',
            path: {
                'agent_id': agentId,
                'credential_id': credentialId,
            },
            query: {
                'purge': purge,
            },
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                404: `The agent is not visible to the caller (\`actor_not_found\`), or a missing binding (\`credential_binding_not_found\`) — also returned when an agent tries to purge its own binding, which it may only suspend (even with \`org:admin\`)`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Edit a credential binding's limits
     * Change exactly the limits sent; restarting a grant is `:renew`.
     *
     * A field left out is never touched, capped or defaulted; `null` clears
     * `expires_at`, `renewal_period`, `max_idle_period` and `max_quota` (clearing
     * `max_quota` also clears `quota_remaining`). `expires_in` sets `expires_at` to
     * now plus a lifetime (not with `expires_at`). `quota_remaining` sets the uses
     * left (0 to `max_quota`). The org's maximums apply to the fields sent: an end
     * date or `renewal_period` beyond `max_expires_in`, or clearing a limit the org
     * requires, is 422 `grant_policy_limit_exceeded`.
     *
     * PATCH never changes `renewed_at`, the idle clock, `suspended` or
     * `quota_remaining` (except to keep it within a lowered `max_quota`). A binding
     * that is live afterwards returns 200, including when this write ends it (a
     * shorter idle limit, `quota_remaining: 0`): cutting access short is allowed.
     * A body that sets `expires_at`, `expires_in`, `max_idle_period`, `max_quota` or
     * `quota_remaining` on an ended binding that stays ended is 409
     * `credential_binding_still_expired` (`expired_reason` says which limit), and an
     * empty body on an ended binding is the same 409, since nothing in it revives
     * the binding: use `POST …:renew`. A body setting only `idle_warning`,
     * `after_expiry` and/or `renewal_period` on an ended binding returns 200 with
     * `expired: true`. Everything is checked and written in one transaction, so a
     * refused PATCH writes nothing.
     *
     * It takes the same checks as `:resume`: the caller must own the credential (or
     * hold `org:admin`) as well as see the agent. An agent cannot edit its own
     * binding (403 `credential_binding_self_renewal`). A credential managed by an
     * extension is 409 `credential_managed`, as for bind and `:resume`. Audited;
     * broker caches are invalidated, so a shortened deadline is checked on every broker. A separate
     * broker may cache a denial until its binding-cache TTL elapses. Returns the
     * binding.
     * @returns CredentialBindingResponse Successful Response
     * @throws ApiError
     */
    public static updateAgentCredentialBinding({
        agentId,
        credentialId,
        requestBody,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
        /**
         * ID of the credential bound to the agent.
         */
        credentialId: string,
        /**
         * Request body for editing a credential binding: change exactly the fields sent.
         *
         * A field left out is never touched, capped or defaulted. Where a field is
         * nullable, `null` clears it. PATCH never changes `renewed_at`, the idle clock,
         * `suspended` or `quota_remaining` (except to keep it within a new `max_quota`):
         * restarting a grant is `POST …:renew`. An empty body changes nothing, and is
         * refused (409) when the binding has ended.
         */
        requestBody: CredentialBindingPatchRequest,
    }): CancelablePromise<CredentialBindingResponse> {
        return __request(OpenAPI, {
            method: 'PATCH',
            url: '/agents/{agent_id}/credentials/{credential_id}',
            path: {
                'agent_id': agentId,
                'credential_id': credentialId,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `The caller is the agent itself (\`credential_binding_self_renewal\`, with a \`prompt_human\` directive), or lacks the permission`,
                404: `No binding exists (\`credential_binding_not_found\`), the agent is not visible to the caller (\`actor_not_found\`), or the credential is not owned by the caller (\`credential_not_found\`)`,
                409: `The binding has ended and the body would not revive it (\`credential_binding_still_expired\`; \`expired_reason\` names the limit still reached), or the credential is managed by an extension (\`credential_managed\`). Nothing is written.`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Renew a credential binding
     * Restart a binding's grant: the one action that does. Takes no body.
     *
     * In one transaction: `renewed_at` becomes now (restarting the idle clock),
     * `quota_remaining` is restored to `max_quota`, and, when `renewal_period` is
     * set, `expires_at` becomes the later of its current value and now plus
     * `renewal_period`. Renewing never shortens a grant, so a binding that a PATCH
     * extended to 90 days keeps its 90 days. Calling it again is safe: each call
     * restarts the grant from now.
     *
     * If the org has lowered `max_expires_in` below the binding's `renewal_period`,
     * the renewal is refused (422 `grant_policy_limit_exceeded`) and nothing is
     * written, rather than granting less than the period says: PATCH a shorter
     * `renewal_period`, then renew.
     *
     * It never changes `suspended`: a suspended binding is 409
     * `credential_binding_suspended` (use `:resume`), since a 200 would read as
     * "works again" while the broker still refuses every call. A binding whose end
     * date has passed and that has no `renewal_period` is 409
     * `credential_binding_no_renewal_period`: PATCH `expires_at` or
     * `renewal_period` first. It takes the same checks as `:resume`; an agent cannot
     * renew its own binding (403 `credential_binding_self_renewal`). A credential
     * managed by an extension is 409 `credential_managed`, as for bind and
     * `:resume`. Audited; broker caches are invalidated. Returns the binding.
     * @returns CredentialBindingResponse Successful Response
     * @throws ApiError
     */
    public static renewAgentCredentialBinding({
        agentId,
        credentialId,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
        /**
         * ID of the credential bound to the agent.
         */
        credentialId: string,
    }): CancelablePromise<CredentialBindingResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/agents/{agent_id}/credentials/{credential_id}:renew',
            path: {
                'agent_id': agentId,
                'credential_id': credentialId,
            },
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `The caller is the agent itself (\`credential_binding_self_renewal\`, with a \`prompt_human\` directive), or lacks the permission`,
                404: `No binding exists (\`credential_binding_not_found\`), the agent is not visible to the caller (\`actor_not_found\`), or the credential is not owned by the caller (\`credential_not_found\`)`,
                409: `The binding is suspended (\`credential_binding_suspended\`; use \`:resume\`), or its end date has passed and it has no \`renewal_period\` to move it by (\`credential_binding_no_renewal_period\`; PATCH \`expires_at\` or \`renewal_period\`), or the credential is managed by an extension (\`credential_managed\`). Nothing is written.`,
                422: `The binding's \`renewal_period\` is longer than the org's current \`max_expires_in\` (\`grant_policy_limit_exceeded\`): PATCH a shorter \`renewal_period\`, then renew. Nothing is written.`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Resume a suspended credential binding
     * Restore an agent's access to a credential whose binding was suspended.
     *
     * Reverses the default (non-purge) unbind; a purged binding is gone and must
     * be bound again instead. Because resuming re-grants the credential, the
     * caller must own the credential (or hold `org:admin`) as well as see the
     * agent, and an agent cannot resume its own binding. Returns the binding;
     * 404 when no binding exists.
     * @returns CredentialBindingResponse Successful Response
     * @throws ApiError
     */
    public static resumeAgentCredentialBinding({
        agentId,
        credentialId,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
        /**
         * ID of the credential bound to the agent.
         */
        credentialId: string,
    }): CancelablePromise<CredentialBindingResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/agents/{agent_id}/credentials/{credential_id}:resume',
            path: {
                'agent_id': agentId,
                'credential_id': credentialId,
            },
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                404: `No binding exists (\`credential_binding_not_found\`), the agent is not visible to the caller (\`actor_not_found\`), or the credential is not owned by the caller — including an agent resuming its own binding, even one holding \`org:admin\` (\`credential_not_found\`)`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Replace an agent's JWKS
     * Update an agent's JWKS (public keys for JWT-bearer authentication).
     *
     * The JWKS must contain at least one Ed25519 public key and must not contain
     * any private key material. This enables the agent to authenticate via
     * JWT-bearer assertions signed with the corresponding private key.
     * @returns AgentResponse Successful Response
     * @throws ApiError
     */
    public static updateAgentJwks({
        agentId,
        requestBody,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
        /**
         * Request body for updating an agent's JWKS (public keys).
         *
         * The JWKS must contain at least one Ed25519 public key and must not
         * contain any private key material.
         */
        requestBody: JwksUpdateRequest,
    }): CancelablePromise<AgentResponse> {
        return __request(OpenAPI, {
            method: 'PUT',
            url: '/agents/{agent_id}/jwks',
            path: {
                'agent_id': agentId,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * List an agent's connected OAuth clients
     * List the OAuth clients a user has consented to act as this agent.
     *
     * Each grant gives the client's display name and redirect-URI origin, the
     * granted scopes, the consenting user, its `status`, created and last-used
     * timestamps, and `can_revoke` for the caller. Filter by `status`
     * (`active` or `revoked`); results are cursor-paginated. Allowed for the
     * agent's owner or an admin; any other caller gets 404, the same as for an
     * agent that does not exist. Revoke a grant with
     * `POST /oauth-grants/{grant_id}:revoke`.
     * @returns OAuthGrantListResponse Successful Response
     * @throws ApiError
     */
    public static listAgentOauthGrants({
        agentId,
        status,
        limit = 50,
        cursor,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
        /**
         * Filter by grant lifecycle state.
         */
        status?: ('active' | 'revoked' | null),
        /**
         * Maximum number of grants to return (1-200, default 50).
         */
        limit?: number,
        /**
         * Cursor from a previous page's `next_cursor`; omit for the first page.
         */
        cursor?: (string | null),
    }): CancelablePromise<OAuthGrantListResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/agents/{agent_id}/oauth-grants',
            path: {
                'agent_id': agentId,
            },
            query: {
                'status': status,
                'limit': limit,
                'cursor': cursor,
            },
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                404: `Not Found`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * List an agent's permissions
     * List permissions granted to an agent.
     * @returns AgentPermissionsResponse Successful Response
     * @throws ApiError
     */
    public static getAgentPermissions({
        agentId,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
    }): CancelablePromise<AgentPermissionsResponse> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/agents/{agent_id}/permissions',
            path: {
                'agent_id': agentId,
            },
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Replace an agent's permissions
     * Replace all permissions for an agent.
     *
     * Newly added permissions must be grantable by the caller (403
     * `agent_permission_not_grantable`) and within the agent owner's permission
     * ceiling (409 `agent_permission_exceeds_owner`).
     * @returns AgentPermissionsResponse Successful Response
     * @throws ApiError
     */
    public static replaceAgentPermissions({
        agentId,
        requestBody,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
        /**
         * Request body for replacing an agent's permissions.
         */
        requestBody: AgentPermissionsRequest,
    }): CancelablePromise<AgentPermissionsResponse> {
        return __request(OpenAPI, {
            method: 'PUT',
            url: '/agents/{agent_id}/permissions',
            path: {
                'agent_id': agentId,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                404: `Agent not found.`,
                409: `Agent is archived, or a newly added permission exceeds the agent owner's permission ceiling (\`agent_permission_exceeds_owner\`).`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Approve an agent
     * Approve a pending agent.
     *
     * Allowed for the agent's owner or an ``org:admin``. An agent with no owner
     * (an unclaimed self-registration) can be approved only by an ``org:admin``,
     * who becomes its owner. Any other caller gets a 404, whatever the agent's
     * status, so the response does not reveal agents outside the caller's
     * ownership. Self-requested permissions above the owner's permission ceiling
     * are dropped on approval; an explicit grant above the owner's ceiling
     * fails with 409 (``agent_permission_exceeds_owner``).
     * @returns AgentResponse Successful Response
     * @throws ApiError
     */
    public static approveAgent({
        agentId,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
    }): CancelablePromise<AgentResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/agents/{agent_id}:approve',
            path: {
                'agent_id': agentId,
            },
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                404: `No such agent, or a caller who is neither the agent's owner nor an \`org:admin\` (and only an \`org:admin\` for an unowned agent). Returned whatever the agent's status (\`actor_not_found\`), so a 404 here can mean the agent exists but is outside the caller's ownership`,
                409: `Agent is not pending (\`invalid_transition\`), or an explicit permission grant on the agent exceeds the agent owner's permission ceiling (\`agent_permission_exceeds_owner\`)`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Claim an agent
     * Claim ownership of a self-registered agent using its claim token.
     *
     * Authenticated by the platform bearer token but requires **no** agent
     * permission — the single-use claim token minted at ``/register`` is the proof,
     * so the registering human (even a plain member) can take ownership. Sets
     * ``owner_id`` to the caller; the existing scoping + approve paths then apply.
     *
     * Restricted to ``USER`` actors: ``Agent.owner_id`` is a FK to ``users.id``, so
     * only a human can own an agent. The ``require_actor_type`` gate rejects a
     * non-user actor (an agent) at the boundary with a 403;
     * ``AgentService.claim`` re-checks the same invariant as defense-in-depth.
     *
     * ``allow_expired_password=True`` is intentional (matching ``GET /agents/{id}``):
     * claiming is an onboarding step a brand-new user may hit before they have
     * rotated a temporary password, so a must-change-password state must not block
     * it. The claim only sets ownership — it grants no permissions and cannot act as the
     * agent — so allowing it under an expired password is low-risk.
     * @returns AgentResponse Successful Response
     * @throws ApiError
     */
    public static claimAgent({
        agentId,
        requestBody,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
        /**
         * Request body for claiming ownership of a self-registered agent.
         */
        requestBody: ClaimRequest,
    }): CancelablePromise<AgentResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/agents/{agent_id}:claim',
            path: {
                'agent_id': agentId,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Deny an agent
     * Deny a pending agent.
     *
     * Same authorization as approve: the agent's owner or an ``org:admin``, and
     * only an ``org:admin`` for an agent with no owner. Any other caller gets a
     * 404.
     * @returns AgentResponse Successful Response
     * @throws ApiError
     */
    public static denyAgent({
        agentId,
        requestBody,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
        /**
         * Request body for denying an agent.
         */
        requestBody: DenyRequest,
    }): CancelablePromise<AgentResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/agents/{agent_id}:deny',
            path: {
                'agent_id': agentId,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                404: `No such agent, or a caller who is neither the agent's owner nor an \`org:admin\` (and only an \`org:admin\` for an unowned agent). Returned whatever the agent's status (\`actor_not_found\`), so a 404 here can mean the agent exists but is outside the caller's ownership`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Disable an agent
     * Disable an active agent.
     * @returns void
     * @throws ApiError
     */
    public static disableAgent({
        agentId,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
    }): CancelablePromise<void> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/agents/{agent_id}:disable',
            path: {
                'agent_id': agentId,
            },
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Enable an agent
     * Enable a disabled agent.
     * @returns void
     * @throws ApiError
     */
    public static enableAgent({
        agentId,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
    }): CancelablePromise<void> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/agents/{agent_id}:enable',
            path: {
                'agent_id': agentId,
            },
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Generate an agent's API key
     * Generate a new API key for an active agent. Rotates any existing key.
     * @returns ApiKeyResponse Successful Response
     * @throws ApiError
     */
    public static generateAgentApiKey({
        agentId,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
    }): CancelablePromise<ApiKeyResponse> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/agents/{agent_id}:generate-api-key',
            path: {
                'agent_id': agentId,
            },
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
    /**
     * Revoke an agent's API key
     * Revoke an agent's API key without generating a new one.
     * @returns void
     * @throws ApiError
     */
    public static revokeAgentApiKey({
        agentId,
    }: {
        /**
         * ID of the agent.
         */
        agentId: string,
    }): CancelablePromise<void> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/agents/{agent_id}:revoke-api-key',
            path: {
                'agent_id': agentId,
            },
            errors: {
                400: `Bad Request`,
                401: `Unauthorized`,
                403: `Forbidden`,
                422: `Unprocessable Entity`,
                500: `Internal Server Error`,
                503: `Service Unavailable`,
            },
        });
    }
}

/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { AfterExpiry } from './AfterExpiry';
import type { PermissionRuleSchema } from './PermissionRuleSchema';
/**
 * Resolve an ``awaiting_app`` session with the approver's own OAuth client.
 *
 * The client is stored on the session's credential (the same shape as a
 * ``direct_oauth2`` credential) and the session continues as an
 * authorization-code connect. Both endpoints are required: the API's
 * declared OAuth endpoints are never used for the approver's client, since
 * the spec may be agent-submitted and the token endpoint receives the
 * client secret.
 */
export type OwnOAuthClientConfirmSessionRequest = {
    /**
     * What a call through the binding gets once it has ended. `hold` (the default): the first such call is held as a `grant_renewal` for the agent's owner to renew the binding and run it; later calls get `403 credential_binding_expired` while that review is pending. `refuse`: every call gets `403 credential_binding_expired`, whose directive tells the agent to ask its owner to renew. Applies to the new binding.
     */
    after_expiry?: AfterExpiry;
    /**
     * Agent to bind when the session has none; ignored if the session already has one.
     */
    agent_id?: (string | null);
    /**
     * Authorization endpoint URL of the OAuth app.
     */
    authorize_url: string;
    /**
     * Client ID of the approver's OAuth app.
     */
    client_id: string;
    /**
     * Client secret of the approver's OAuth app; write-only.
     */
    client_secret: string;
    /**
     * Upstream scopes to request (at most 100).
     */
    confirmed_scopes?: Array<string>;
    /**
     * Review digest echoed from the review data; a mismatch is 409 review_stale.
     */
    digest: string;
    /**
     * Agent ID from the review the approver saw; a mismatch is 409 review_stale.
     */
    expected_agent_id?: (string | null);
    /**
     * When the new binding stops authorizing calls (RFC 3339, in the future), as the approver chose it; worked out when the approver confirms. Null binds with no expiry (refused under an org maximum). A body that sets none of `expires_at`, `expires_in`, `max_idle_period` and `max_quota` gets the org's default policy. Prefer `expires_in`: with only `expires_at`, the binding's `renewal_period` is the time from the server's now to it. Not allowed with `expires_in`. Ignored when the agent is already bound to the credential: that binding keeps its own end date.
     */
    expires_at?: (string | null);
    /**
     * How long the new binding lasts from now, as an ISO 8601 duration (PT1S to P999D, e.g. P30D). Preferred over `expires_at`: the server sets `expires_at` to now plus this and the binding's `renewal_period` to this. Not nullable. Not allowed with `expires_at`. Ignored when the agent is already bound to the credential.
     */
    expires_in?: (string | null);
    /**
     * Warn the agent's owner before the binding ends: once a day a job raises a `credential_grant.expiring` event when its end date is within 48 hours (for a binding granted for 4 days or more), and a `credential_grant.idle_expiring` event when it will go idle within 48 hours (for idle limits of 4 days or more); each once per end date or idle period. Off unless set. Applies to the new binding.
     */
    idle_warning?: boolean;
    /**
     * Confirm variant; always `own_oauth_client`.
     */
    kind: string;
    /**
     * The new binding's idle limit, as an ISO 8601 duration (P1D to P999D, e.g. P14D), as the approver chose it: the binding ends once it goes this long without a call. Null or absent sets none. Ignored when the agent is already bound to the credential.
     */
    max_idle_period?: (string | null);
    /**
     * How many calls the new binding allows before it ends (1 is single use). Null or absent sets no count. Ignored when the agent is already bound to the credential.
     */
    max_quota?: (number | null);
    /**
     * Permission rules to bind for the agent (at most 100).
     */
    permission_rules: Array<PermissionRuleSchema>;
    /**
     * How long each `:renew` of the new binding grants, as an ISO 8601 duration (PT1S to P999D). Defaults to `expires_in`, or the time from now to `expires_at`; send it to let a one-hour first grant renew for thirty days. Ignored when the agent is already bound to the credential.
     */
    renewal_period?: (string | null);
    /**
     * The revision the approver reviewed (`revision.id`); required. Missing is 422 revision_required, a newer one 409 revision_changed.
     */
    revision_id?: (string | null);
    /**
     * Token endpoint URL of the OAuth app.
     */
    token_url: string;
};


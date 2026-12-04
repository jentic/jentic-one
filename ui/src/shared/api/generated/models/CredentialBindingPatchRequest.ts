/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { AfterExpiry } from './AfterExpiry';
/**
 * Request body for editing a credential binding: change exactly the fields sent.
 *
 * A field left out is never touched, capped or defaulted. Where a field is
 * nullable, `null` clears it. PATCH never changes `renewed_at`, the idle clock,
 * `suspended` or `quota_remaining` (except to keep it within a new `max_quota`):
 * restarting a grant is `POST …:renew`. An empty body changes nothing, and is
 * refused (409) when the binding has ended.
 */
export type CredentialBindingPatchRequest = {
    /**
     * What a call through the binding gets once it has ended. `hold` (the default): the first such call is held as a `grant_renewal` for the agent's owner to renew the binding and run it; later calls get `403 credential_binding_expired` while that review is pending. `refuse`: every call gets `403 credential_binding_expired`, whose directive tells the agent to ask its owner to renew. Leave it out to keep it as it is.
     */
    after_expiry?: (AfterExpiry | null);
    /**
     * When the binding stops authorizing calls (RFC 3339, in the future). After this moment the broker refuses the agent's calls through it with 403 `credential_binding_expired`, whatever its token. The binding keeps its permission rules; an owner renews it with `:renew`, or PATCHes a later time or null. Send null to clear the end date; leave it out to keep it. Not allowed with `expires_in`.
     */
    expires_at?: (string | null);
    /**
     * How long the binding lasts from now, as an ISO 8601 duration of weeks, days, hours, minutes or seconds (PT1S to P999D, e.g. P30D; no years or months). Sets `expires_at` to now plus this. Not nullable; leave it out to keep the end date. Not allowed with `expires_at`.
     */
    expires_in?: (string | null);
    /**
     * Warn the agent's owner before the binding ends: once a day a job raises a `credential_grant.expiring` event when its end date is within 48 hours (for a binding granted for 4 days or more), and a `credential_grant.idle_expiring` event when it will go idle within 48 hours (for idle limits of 4 days or more); each once per end date or idle period. Off unless set. Leave it out to keep it as it is.
     */
    idle_warning?: (boolean | null);
    /**
     * Idle limit, as an ISO 8601 duration of weeks, days, hours, minutes or seconds (P1D to P999D, e.g. P14D; no years or months): the binding ends once it has gone this long without a call, and the broker then refuses calls through it with 403 `credential_binding_expired`. Each attempted call restarts the clock (counted at most about hourly), and so does `:renew`; a binding that is never used ends one idle period after it was granted. Send null to remove the idle limit; leave it out to keep it.
     */
    max_idle_period?: (string | null);
    /**
     * How many calls the binding allows before it ends (1 is single use); each authorized call that goes out to the upstream takes one, whatever it answers (a call the permission rules refuse takes none), and `:renew` restores the count. Send null to remove the count (this also clears `quota_remaining`); leave it out to keep it. If `quota_remaining` is above the new count it is lowered to match; a binding that had no count starts with every use left.
     */
    max_quota?: (number | null);
    /**
     * Set how many calls the binding still allows (0 to `max_quota`; 422 when the binding has no `max_quota`). Not nullable; leave it out to keep it. Setting 0 ends the binding.
     */
    quota_remaining?: (number | null);
    /**
     * How long each renewal grants, as an ISO 8601 duration (PT1S to P999D): `:renew` moves `expires_at` to now plus this (never earlier than it already is, and capped at the org's maximum). Null: `:renew` cannot extend the end date. Send null to clear it; leave it out to keep it.
     */
    renewal_period?: (string | null);
};


/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { AfterExpiry } from './AfterExpiry';
/**
 * Re-grant access for an ended binding, as the binding's renew endpoint does.
 *
 * Each limit sent is set, and null clears it; a limit left out stays as it
 * is, a kept end date or idle limit capped at the org's maximum. An empty
 * renewal re-certifies: it restarts the idle clock and restores the uses. A
 * binding whose end date has passed must be given a new one (422
 * ``grant_end_date_passed`` otherwise).
 */
export type GrantRenewalRequest = {
    /**
     * What a call through the binding gets once it has ended. `hold` (the default): the first such call is held as a `grant_renewal` for the agent's owner to renew the binding and run it; later calls get `403 credential_binding_expired` while that review is pending. `refuse`: every call gets `403 credential_binding_expired`, whose directive tells the agent to ask its owner to renew. Left out, the binding keeps its own.
     */
    after_expiry?: (AfterExpiry | null);
    /**
     * New end date (RFC 3339, in the future); null for no end date. Left out, the binding keeps its end date, capped at the org's maximum from now (one with none takes the maximum, or keeps none without one); refused when that date has passed.
     */
    expires_at?: (string | null);
    /**
     * Warn the agent's owner before the binding ends (its end date or idle limit). Left out, it stays as it is.
     */
    idle_warning?: (boolean | null);
    /**
     * New idle limit, as an ISO 8601 duration (P1D to P999D, e.g. P14D); null for none. Left out, the binding keeps its own, capped at the org's maximum.
     */
    max_idle_period?: (string | null);
    /**
     * New use count (1 is single use); null for unlimited calls. Left out, the binding keeps its count (every renewal restores the uses left).
     */
    max_quota?: (number | null);
};


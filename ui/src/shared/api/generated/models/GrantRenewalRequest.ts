/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { AfterExpiry } from './AfterExpiry';
/**
 * Re-grant access for an ended binding: `:renew` it, then apply these overrides.
 *
 * Approving first renews the binding as its `:renew` endpoint does (restarting
 * the idle clock, restoring the uses, and moving the end date forward by its
 * `renewal_period`), then applies each limit sent as a PATCH would: it is set,
 * and null clears it where the field is nullable; a limit left out stays as the
 * renewal left it. An empty renewal is a plain `:renew`. If the binding would
 * still be ended (for example its end date has passed and it has no
 * `renewal_period`, so the reviewer must send `expires_at`), the decision is
 * 409 `held_execution_renewal_conflict`, nothing is written and the hold stays
 * pending.
 */
export type GrantRenewalRequest = {
    /**
     * What a call through the binding gets once it has ended. `hold` (the default): the first such call is held as a `grant_renewal` for the agent's owner to renew the binding and run it; later calls get `403 credential_binding_expired` while that review is pending. `refuse`: every call gets `403 credential_binding_expired`, whose directive tells the agent to ask its owner to renew. Left out, the binding keeps its own.
     */
    after_expiry?: (AfterExpiry | null);
    /**
     * New end date (RFC 3339, in the future); null for no end date. Left out, the end date is what the renewal gave it (its `renewal_period` from now, never earlier than it was).
     */
    expires_at?: (string | null);
    /**
     * Warn the agent's owner before the binding ends (its end date or idle limit). Left out, it stays as it is.
     */
    idle_warning?: (boolean | null);
    /**
     * New idle limit, as an ISO 8601 duration (P1D to P999D, e.g. P14D); null for none. Left out, the binding keeps its own.
     */
    max_idle_period?: (string | null);
    /**
     * New use count (1 is single use); null for unlimited calls. Left out, the binding keeps its count (the renewal restored the uses left).
     */
    max_quota?: (number | null);
};


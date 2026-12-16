/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { AfterExpiry } from './AfterExpiry';
import type { GrantEndReason } from './GrantEndReason';
/**
 * The binding a `grant_renewal` hold would renew, as it stands now.
 */
export type HeldRenewalContextResponse = {
    /**
     * What a call through it gets once it has ended: `hold` or `refuse`.
     */
    after_expiry?: AfterExpiry;
    /**
     * Whether the caller may re-grant access (else it can only deny): a person who owns the agent and the credential, or an `org:admin`.
     */
    can_renew?: boolean;
    /**
     * Which limit ended it: `end_date`, `idle` or `uses`; null if it holds again (renewed since).
     */
    expired_reason?: (GrantEndReason | null);
    /**
     * Its current end date.
     */
    expires_at?: (string | null);
    /**
     * Whether its owner is warned before it ends (end date or idle limit).
     */
    idle_warning?: boolean;
    /**
     * When the agent last attempted a call through this binding, including calls refused by its permission rules or failed by token refresh or decryption (RFC 3339). Updated at most hourly, except on bindings with a use count, where every counted call updates it. Null if it never has.
     */
    last_attempted_use_at?: (string | null);
    /**
     * Its current idle limit, as an ISO 8601 duration.
     */
    max_idle_period?: (string | null);
    /**
     * Its use count (1 is single use).
     */
    max_quota?: (number | null);
    /**
     * Uses left under its count.
     */
    quota_remaining?: (number | null);
    /**
     * Whether approving with `renewal` renews the binding here. False where this deployment's admin surface cannot renew (it runs apart from the control database), and `can_renew` is then unknown: renew the binding through `POST /agents/{agent_id}/credentials/{credential_id}:renew`, then approve without `renewal`.
     */
    renew_on_decide?: boolean;
    /**
     * How long a plain renewal grants (an ISO 8601 duration): approving moves the end date to now plus this, never earlier than it is. Null: a renewal cannot extend an end date that has passed, so the reviewer must set `expires_at`.
     */
    renewal_period?: (string | null);
};


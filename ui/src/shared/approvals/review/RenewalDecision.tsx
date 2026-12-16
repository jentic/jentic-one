/**
 * RenewalDecision — the decision on a held call whose agent's access ended
 * (`kind: grant_renewal`). A reviewer who may renew the binding directly
 * re-grants it the way the access panel renews one: the form starts from the
 * binding's own limits (no end date chosen; its idle limit, use count, warning
 * and what happens after it) and sends only what changes, so re-granting with
 * nothing changed re-certifies the binding (its uses restored, its idle clock
 * restarted) and keeps its end date. One whose end date has passed needs a new
 * one. Then it re-grants access and runs the call, re-grants it without running
 * a stale call, or denies. The binding's rules stay.
 *
 * A binding renewed since (from the access panel, say) is live again: the call
 * is approved as it is, and its new limits are left alone.
 *
 * Anyone else who may review sees only Deny, with who can re-grant access.
 * Where the deployment can't tell who may renew from here (`renewElsewhere`),
 * everyone sees the choices, and the renewal itself says if they may not.
 *
 * Denying, or leaving it undecided until it expires, is final for the agent:
 * it can't ask for this access again until someone renews it from the
 * agent's access panel. `RenewalFinalNote` says so beside the buttons.
 *
 * `AccessEndedSection` says why the access ended and when the agent last attempted a call,
 * above the request in the review pop-up.
 */
import { useId, useRef, useState } from 'react';
import { Hourglass } from 'lucide-react';
import {
	AccessEndFields,
	BindingDurationField,
	IdleLimitField,
	NoExpiryConfirmDialog,
	SingleUseField,
	useNoExpiryConfirm,
} from '@/shared/credentials/components';
import { useGrantPolicyLimits } from '@/shared/credentials/api';
import { isRenewalCall } from '@/shared/approvals/heldCall';
import {
	bindingDurationError,
	expiresAtFromDuration,
	expiresAtIso,
	type BindingDuration,
} from '@/shared/credentials/lib/bindingDuration';
import {
	choosesNoExpiry,
	durationChosen,
	keptEnd,
	PASSED_END_HINT,
} from '@/shared/credentials/lib/bindingExpiry';
import {
	idleLimitError,
	idleLimitFromSeconds,
	idleSeconds,
	type IdleLimit,
} from '@/shared/credentials/lib/idleLimit';
import {
	afterExpiryFrom,
	expiryWarnable,
	expiryWarning,
	type AfterExpiry,
} from '@/shared/credentials/lib/accessEnd';
import { idleLabel } from '@/shared/credentials/lib/idleLimit';
import { isoDurationSeconds } from '@/shared/lib';
import { formatTimestamp } from '@/shared/lib/utils';
import { Button, Label, Textarea, Tooltip, UserText } from '@/shared/ui';
import type { HeldCallDetail } from '@/shared/approvals/heldCall';
import { waitingSince } from '@/shared/approvals/heldCallCopy';

/**
 * What a renewal changes, as `:decide` takes it: each field sent is set (null
 * clears it), each left out stays as the binding has it.
 */
export interface RenewalPolicyBody {
	expires_at?: string | null;
	max_idle_period?: number | null;
	idle_warning?: boolean;
	max_quota?: number | null;
	after_expiry?: AfterExpiry;
}

type RenewalContext = NonNullable<HeldCallDetail['renewal']>;

export interface RenewalDecisionProps {
	agentName: string;
	/** The ended binding as the hold reports it (`renewal`): why it ended, and its limits. */
	binding: RenewalContext | null;
	/** Whether the viewer may re-grant access (the server's `renewal.can_renew`). */
	canRenew: boolean;
	/**
	 * The renewal goes through the binding's own renew endpoint before the
	 * approval (`renewal.renew_on_decide` is false), so who may renew is only
	 * known once it is tried.
	 */
	renewElsewhere?: boolean;
	/** When the hold lapses undecided (`expires_at`), which counts as a denial. */
	expiresAt?: string | null;
	pending: boolean;
	onDeny: (reason: string) => void;
	onRenew: (policy: RenewalPolicyBody, run: boolean, reason: string) => void;
	/** Approve a call whose binding is live again, leaving its limits alone. */
	onApprove: (reason: string) => void;
}

export function RenewalDecision({
	agentName,
	binding,
	canRenew: viewerMayRenew,
	renewElsewhere = false,
	expiresAt = null,
	pending,
	onDeny,
	onRenew,
	onApprove,
}: RenewalDecisionProps) {
	const accessSummaryId = useId();
	// Renewed since the call was held: it holds again, nothing to re-grant.
	const live = binding !== null && binding.expired_reason == null;
	// From the date itself: the server reports the first limit reached, so a
	// binding that ran out of uses can have passed its end date since.
	const endPassed =
		binding?.expired_reason === 'end_date' ||
		(!!binding?.expires_at && Date.parse(binding.expires_at) <= Date.now());
	const canRenew = !live && (viewerMayRenew || renewElsewhere);
	const idleBefore = isoDurationSeconds(binding?.max_idle_period);
	const afterBefore = afterExpiryFrom(binding?.after_expiry);
	const [reason, setReason] = useState('');
	const [duration, setDuration] = useState<BindingDuration | null>(null);
	const [idle, setIdle] = useState<IdleLimit | null>(() => idleLimitFromSeconds(idleBefore));
	const [uses, setUses] = useState<number | null>(binding?.max_quota ?? null);
	const [warn, setWarn] = useState(binding?.idle_warning ?? false);
	const [after, setAfter] = useState<AfterExpiry>(afterBefore);
	// The org's maximums bound the re-grant (the server refuses more).
	const limits = useGrantPolicyLimits();
	const durationRef = useRef<HTMLSelectElement>(null);
	const noExpiry = useNoExpiryConfirm();

	const chosen = durationChosen(duration);
	// The end date the access would have if re-granted now. With none chosen,
	// it keeps its own (capped at the org's maximum), unless that has passed.
	const end: Date | 'never' | null = chosen
		? expiresAtFromDuration(duration)
		: endPassed
			? null
			: keptEnd(binding?.expires_at, limits.expires.maxSeconds);
	const idleNow = idleSeconds(idle);
	const warnable = expiryWarnable(end, idleNow);
	const warnNow = expiryWarning(warn, end, idleNow);

	const incomplete =
		(endPassed && !chosen) ||
		idleLimitError(idle, limits.idle.maxSeconds) !== null ||
		(duration !== null && bindingDurationError(duration, limits.expires.maxSeconds) !== null);
	const renew = (run: boolean): void =>
		noExpiry.request(
			// An idle limit or a use count still ends the access; only none warns.
			choosesNoExpiry(duration) && idleNow === null && uses === null,
			() => {
				// Worked out now, as the reviewer decides: the duration runs from here.
				const at = chosen ? expiresAtIso(duration) : undefined;
				onRenew(
					{
						...(at !== undefined ? { expires_at: at } : {}),
						...(idleNow !== idleBefore ? { max_idle_period: idleNow } : {}),
						...(warnable && warnNow !== (binding?.idle_warning ?? false)
							? { idle_warning: warnNow }
							: {}),
						...(uses !== (binding?.max_quota ?? null) ? { max_quota: uses } : {}),
						...(after !== afterBefore ? { after_expiry: after } : {}),
					},
					run,
					reason,
				);
			},
		);

	return (
		<div className="flex flex-col gap-4" data-testid="renewal-decision">
			{live ? (
				<p className="text-muted-foreground text-sm" data-testid="renewal-renewed-since">
					This access has been renewed since the call was held. Approving runs the call
					under its current limits.
				</p>
			) : canRenew ? (
				<div className="space-y-3">
					{renewElsewhere && (
						<p
							className="text-muted-foreground text-sm"
							data-testid="renewal-elsewhere"
						>
							Re-granting access renews the agent&apos;s access first. Only someone
							who owns both the agent and the credential, or an org admin, can.
						</p>
					)}
					<BindingDurationField
						maxSeconds={limits.expires.maxSeconds}
						value={duration}
						onChange={setDuration}
						disabled={pending}
						label={endPassed ? 'Re-grant access for' : 'Change end date to'}
						selectRef={durationRef}
						testIdPrefix="renewal"
						describedBy={accessSummaryId}
					/>
					<IdleLimitField
						maxSeconds={limits.idle.maxSeconds}
						value={idle}
						onChange={setIdle}
						disabled={pending}
						testIdPrefix="renewal"
						describedBy={accessSummaryId}
					/>
					<SingleUseField
						value={uses}
						onChange={setUses}
						end={end}
						idleSeconds={idleNow}
						disabled={pending}
						testIdPrefix="renewal"
						summaryId={accessSummaryId}
						emptyHint={PASSED_END_HINT}
					/>
					<AccessEndFields
						warn={warn}
						onWarnChange={setWarn}
						warnable={warnable}
						afterExpiry={after}
						onAfterExpiryChange={setAfter}
						disabled={pending}
						testIdPrefix="renewal"
					/>
				</div>
			) : (
				<p className="text-muted-foreground text-sm" data-testid="renewal-cannot-renew">
					Only someone who owns both the agent and the credential, or an org admin, can
					re-grant access. You can deny the call.
				</p>
			)}
			<div>
				<Label htmlFor="renewal-reason">Reason (optional)</Label>
				<Textarea
					id="renewal-reason"
					placeholder="Recorded with your decision…"
					value={reason}
					onChange={(e) => setReason(e.target.value)}
					rows={2}
					maxLength={500}
					className="mt-1"
				/>
			</div>
			{!live && <RenewalFinalNote agentName={agentName} expiresAt={expiresAt} />}
			<div className="flex flex-wrap gap-3">
				<Button
					type="button"
					variant="danger"
					onClick={() => onDeny(reason)}
					disabled={pending}
					data-testid="renewal-deny"
				>
					Deny
				</Button>
				{live && (
					<Button
						type="button"
						variant="primary"
						onClick={() => onApprove(reason)}
						disabled={pending}
						data-testid="renewal-approve"
					>
						Approve and run
					</Button>
				)}
				{canRenew && (
					<>
						<Button
							type="button"
							variant="secondary"
							onClick={() => renew(false)}
							disabled={pending || incomplete}
							data-testid="renewal-grant"
						>
							Re-grant access
						</Button>
						<Button
							type="button"
							variant="primary"
							onClick={() => renew(true)}
							disabled={pending || incomplete}
							data-testid="renewal-grant-and-run"
						>
							Re-grant access and run this call
						</Button>
					</>
				)}
			</div>
			<NoExpiryConfirmDialog
				{...noExpiry.dialogProps}
				kind="renew"
				subject={<UserText>{agentName}</UserText>}
				fieldRef={durationRef}
			/>
		</div>
	);
}

export { isRenewalCall };

/**
 * Denying a renewal, or letting it expire, is final for the agent: it is told
 * it cannot ask again, so the reviewer is told too, before deciding.
 */
export function RenewalFinalNote({
	agentName,
	expiresAt,
}: {
	agentName: string;
	expiresAt?: string | null;
}) {
	const lapses = expiresAt && !Number.isNaN(Date.parse(expiresAt)) ? expiresAt : null;
	return (
		<p className="text-foreground-sub text-[13px]" data-testid="renewal-final-note">
			Denying is final: <UserText>{agentName}</UserText> can&apos;t ask for this access again.
			Only renewing it from the agent&apos;s access panel restores it.{' '}
			{lapses ? (
				<>If nobody decides by {formatTimestamp(lapses)}, it counts as denied.</>
			) : (
				'If nobody decides before it expires, it counts as denied.'
			)}
		</p>
	);
}

/** Why an ended binding ended: "End date passed 3d ago", "Unused for 14 days", "Already used once". */
export function endedText(renewal: RenewalContext): string {
	const idle = isoDurationSeconds(renewal.max_idle_period);
	switch (renewal.expired_reason) {
		case 'end_date':
			return renewal.expires_at
				? `End date passed ${waitingSince(renewal.expires_at)}`
				: 'End date passed';
		case 'idle':
			return idle ? `Unused for ${idleLabel(idle)}` : 'Unused too long';
		case 'uses':
			return renewal.max_quota === 1
				? 'Already used once'
				: `All ${renewal.max_quota ?? ''} uses taken`.replace('  ', ' ');
		default:
			return 'It has been renewed since, and holds again';
	}
}

/** "Why access ended" and "Last attempted", for a call held because the agent's access ended. */
export function AccessEndedSection({ call }: { call: HeldCallDetail }) {
	const renewal = call.renewal;
	if (!isRenewalCall(call) || !renewal) return null;
	return (
		<section
			aria-label="Why access ended"
			className="border-hairline-field space-y-1 rounded-lg border px-3.5 py-3 text-[13px]"
			data-testid="renewal-context"
		>
			<p className="text-foreground-name flex items-center gap-1.5 font-semibold">
				<Hourglass className="text-caution h-3.5 w-3.5" aria-hidden="true" />
				<span>
					Why access ended: <span data-testid="renewal-ended">{endedText(renewal)}</span>
				</span>
			</p>
			<p className="text-foreground-sub" data-testid="renewal-last-used">
				Last attempted:{' '}
				{renewal.last_attempted_use_at ? (
					<Tooltip content={formatTimestamp(renewal.last_attempted_use_at)}>
						<span>{waitingSince(renewal.last_attempted_use_at)}</span>
					</Tooltip>
				) : (
					'Never'
				)}
			</p>
		</section>
	);
}

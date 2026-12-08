import { beforeEach, describe, expect, it } from 'vitest';
import { http, HttpResponse } from 'msw';
import { worker } from '@/mocks/browser';
import { setToken } from '@/shared/api';
import { changeCredentialBinding } from '@/shared/credentials/api/vendors-client';

/**
 * Renewing restarts a grant (`POST …:renew`); editing changes exactly the
 * fields sent (`PATCH`) and restarts nothing. The helper does one, the other,
 * or both in the order that works for an ended binding.
 */
describe('changeCredentialBinding', () => {
	beforeEach(() => setToken('test-token'));

	const binding = (expiresAt: string | null) => ({
		id: 'acb_1',
		agent_id: 'agnt_1',
		credential_id: 'cred_1',
		bound_at: '2026-05-02T09:00:00Z',
		suspended: false,
		expires_at: expiresAt,
		expired: false,
	});

	/** Records each call, in order, as `renew` or the edit's body. */
	function watch(
		options: { renewFails?: 'no_renewal_period'; editFails?: boolean } = {},
	): unknown[] {
		const calls: unknown[] = [];
		let renews = 0;
		worker.use(
			http.post('/agents/:aid/credentials/:cid\\:renew', () => {
				calls.push('renew');
				renews += 1;
				// Only the first try: once the end date is set, there is a period to renew by.
				if (options.renewFails && renews === 1) {
					return HttpResponse.json(
						{
							type: 'credential_binding_no_renewal_period',
							status: 409,
							detail: 'No renewal period to move the passed end date by.',
						},
						{ status: 409 },
					);
				}
				return HttpResponse.json(binding('2030-01-01T00:00:00Z'));
			}),
			http.patch('/agents/:aid/credentials/:cid', async ({ request }) => {
				calls.push(await request.json());
				if (options.editFails) {
					return HttpResponse.json(
						{
							type: 'grant_policy_limit_exceeded',
							status: 422,
							detail: 'At most 30 days.',
						},
						{ status: 422 },
					);
				}
				return HttpResponse.json(binding('2030-02-01T00:00:00Z'));
			}),
		);
		return calls;
	}

	it('renews with no body when nothing is changed', async () => {
		const calls = watch();
		await expect(
			changeCredentialBinding('agnt_1', 'cred_1', {}, { renew: true }),
		).resolves.toBe('2030-01-01T00:00:00Z');
		expect(calls).toEqual(['renew']);
	});

	it('edits only the fields sent, and restarts nothing, when it does not renew', async () => {
		const calls = watch();
		await changeCredentialBinding(
			'agnt_1',
			'cred_1',
			{ maxIdlePeriod: 14 * 86_400, idleWarning: true },
			{ renew: false },
		);
		expect(calls).toEqual([{ max_idle_period: 'P14D', idle_warning: true }]);
	});

	it('a new lifetime is the end date and what each later renewal grants', async () => {
		const calls = watch();
		await changeCredentialBinding(
			'agnt_1',
			'cred_1',
			{ expiresIn: 7 * 86_400 },
			{ renew: false },
		);
		expect(calls).toEqual([{ expires_in: 'P7D', renewal_period: 'P7D' }]);
	});

	it('renews first, then applies the limits, so an ended binding is live when they land', async () => {
		const calls = watch();
		const end = await changeCredentialBinding(
			'agnt_1',
			'cred_1',
			{ expiresIn: 86_400, maxQuota: 2 },
			{ renew: true },
		);
		expect(calls).toEqual([
			'renew',
			{ expires_in: 'P1D', renewal_period: 'P1D', max_quota: 2 },
		]);
		expect(end).toBe('2030-02-01T00:00:00Z');
	});

	it('sets the limits first where the passed end date has no renewal period to renew by', async () => {
		const calls = watch({ renewFails: 'no_renewal_period' });
		await changeCredentialBinding('agnt_1', 'cred_1', { expiresIn: 86_400 }, { renew: true });
		expect(calls).toEqual(['renew', { expires_in: 'P1D', renewal_period: 'P1D' }, 'renew']);
	});

	it('says the access was renewed when the limits that followed were refused', async () => {
		watch({ editFails: true });
		await expect(
			changeCredentialBinding(
				'agnt_1',
				'cred_1',
				{ expiresIn: 90 * 86_400 },
				{ renew: true },
			),
		).rejects.toThrow(/renewed, but the new limits were not saved: At most 30 days/);
	});
});

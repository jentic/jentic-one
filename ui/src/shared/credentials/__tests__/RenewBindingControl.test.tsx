import { beforeEach, describe, expect, it } from 'vitest';
import { http, HttpResponse } from 'msw';
import { worker } from '@/mocks/browser';
import { renderWithProviders, screen, userEvent, waitFor } from '@/__tests__/test-utils';
import { setToken } from '@/shared/api';
import {
	RenewBindingControl,
	type RenewBindingControlProps,
} from '@/shared/credentials/components/RenewBindingControl';

const DAY = 86_400;

function props(over: Partial<RenewBindingControlProps> = {}): RenewBindingControlProps {
	return {
		agentId: 'agnt_1',
		agentName: 'billing-ops',
		credentialId: 'cred_1',
		expiresAt: '2030-01-01T00:00:00Z',
		expired: false,
		maxIdlePeriod: 14 * DAY,
		...over,
	};
}

describe('RenewBindingControl — what a renewal would do', () => {
	beforeEach(() => setToken('test-token'));

	it('keeps the end date when none is chosen: a passed one offers no warning', async () => {
		renderWithProviders(
			<RenewBindingControl
				{...props({
					expiresAt: '2026-01-01T00:00:00Z',
					expired: true,
					maxIdlePeriod: null,
				})}
			/>,
		);

		// A limit changed but no end date chosen: the binding keeps its end date,
		// long past, so there is nothing to warn about until one is chosen.
		await userEvent.click(screen.getByText('End after one use'));
		expect(screen.queryByTestId('renew-binding-idle-warning')).not.toBeInTheDocument();

		await userEvent.selectOptions(screen.getByTestId('renew-binding-duration-preset'), '30d');
		expect(await screen.findByTestId('renew-binding-idle-warning')).toBeVisible();
	});

	it('keeps a future end date when none is chosen, and sends none', async () => {
		const patches: Record<string, unknown>[] = [];
		worker.use(
			http.patch('/agents/:aid/credentials/:cid', async ({ request }) => {
				patches.push((await request.json()) as Record<string, unknown>);
				return HttpResponse.json({ expires_at: null });
			}),
		);
		const end = new Date(Date.now() + 10 * DAY * 1000).toISOString();
		renderWithProviders(
			<RenewBindingControl
				{...props({ expiresAt: end, expired: false, maxIdlePeriod: null })}
			/>,
		);

		// Ten days left: the kept end date is worth warning about.
		await userEvent.click(screen.getByText('End after one use'));
		expect(await screen.findByTestId('renew-binding-idle-warning')).toBeVisible();
		await userEvent.click(screen.getByTestId('renew-binding-save'));
		await waitFor(() => expect(patches).toHaveLength(1));
		expect(patches[0]).not.toHaveProperty('expires_at');
	});

	it('starts over from the binding when it changes elsewhere, rather than writing old values back', async () => {
		const patches: Record<string, unknown>[] = [];
		const renews: string[] = [];
		worker.use(
			http.patch('/agents/:aid/credentials/:cid', async ({ request }) => {
				patches.push((await request.json()) as Record<string, unknown>);
				return HttpResponse.json({});
			}),
			http.post('/agents/:aid/credentials/:cid\\:renew', ({ params }) => {
				renews.push(String(params.cid));
				return HttpResponse.json({});
			}),
		);
		const { rerender } = renderWithProviders(<RenewBindingControl {...props()} />);
		expect(screen.getByTestId('renew-binding-idle-preset')).toHaveValue('14d');

		// Another tab renews it with a 30-day idle limit.
		rerender(<RenewBindingControl {...props({ maxIdlePeriod: 30 * DAY })} />);

		await waitFor(() =>
			expect(screen.getByTestId('renew-binding-idle-preset')).toHaveValue('30d'),
		);
		// Nothing differs from the binding now: saving only re-certifies it (`:renew`,
		// no edit), and the stale 14 days is not written back over the 30 just set.
		expect(screen.getByTestId('renew-binding-save')).toHaveTextContent('Re-certify');
		await userEvent.click(screen.getByTestId('renew-binding-save'));
		await waitFor(() => expect(renews).toHaveLength(1));
		expect(patches).toEqual([]);
	});

	it('re-certifies a binding that ran out of uses with nothing changed', async () => {
		const patches: Record<string, unknown>[] = [];
		const renews: string[] = [];
		worker.use(
			http.patch('/agents/:aid/credentials/:cid', async ({ request }) => {
				patches.push((await request.json()) as Record<string, unknown>);
				return HttpResponse.json({});
			}),
			http.post('/agents/:aid/credentials/:cid\\:renew', ({ params }) => {
				renews.push(String(params.cid));
				return HttpResponse.json({});
			}),
		);
		renderWithProviders(
			<RenewBindingControl {...props({ expiresAt: null, expired: true, maxQuota: 1 })} />,
		);

		const save = screen.getByTestId('renew-binding-save');
		expect(save).toHaveTextContent('Renew');
		await userEvent.click(save);
		await waitFor(() => expect(renews).toHaveLength(1));
		expect(patches).toEqual([]);
	});

	it('needs a new end date once the old one has passed', async () => {
		renderWithProviders(
			<RenewBindingControl
				{...props({
					expiresAt: new Date(Date.now() - 60_000).toISOString(),
					expired: true,
				})}
			/>,
		);

		expect(screen.getByTestId('renew-binding-save')).toBeDisabled();
		await userEvent.selectOptions(screen.getByTestId('renew-binding-duration-preset'), '7d');
		expect(screen.getByTestId('renew-binding-save')).toBeEnabled();
	});
});

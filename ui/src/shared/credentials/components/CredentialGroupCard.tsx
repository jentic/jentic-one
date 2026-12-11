import { Layers } from 'lucide-react';
import { Card, StatusText, TruncateWithTooltip, VendorIcon } from '@/shared/ui';
import { apiRefDisplayName, formatApiVersion } from '@/shared/lib';
import { formatApiReference, type Credential } from '@/shared/credentials/api';
import { CredentialTypeBadge } from './CredentialTypeBadge';
import { ManagedByBadge, isManagedCredential } from './managedBy';
import {
	CredentialActions,
	CredentialMetaLine,
	SharedWithYouBadge,
	credentialApiLine,
	credentialAuthPlacement,
	credentialIsConnected,
	credentialIsPendingSignIn,
} from './CredentialCard';

type Usage = {
	usedByAgentCount?: number | null;
	usedByYoursOnly?: boolean;
	callsLast7d?: number | null;
};

interface CredentialGroupCardProps {
	/** Two or more credentials for one API, in list order. */
	credentials: Credential[];
	onEdit: (cred: Credential) => void;
	onDelete: (cred: Credential) => void;
	/** Omitted ⇒ the cards offer no Connect (the viewer may not write
	 * credentials, so the sign-in call would be refused). */
	onConnect?: (cred: Credential) => void;
	usageFor: (cred: Credential) => Usage;
	/** Which rows are shared with the viewer rather than theirs to change. */
	readOnlyFor?: (cred: Credential) => boolean;
	/**
	 * The API's title as the workspace names it (its display name, e.g.
	 * "GitHub"), when it's imported — the header then matches the API's hub.
	 */
	workspaceTitle?: string | null;
}

/**
 * Every credential one API holds, as one card: the API is said once in the header
 * and each credential is a row under it, so three keys for `airlabs.co` read as
 * "one API, three credentials" instead of three identical cards.
 *
 *   [vendor icon] [API name] [vendor/name] .................. [N credentials]
 *                  [where the secret goes, when every row agrees]
 *   ─ row: [name] [connected] [type] ............ connect · edit · delete
 *          [pinned version, or "any version"]
 *          [usage · added · …id tail when the name repeats]
 *
 * The header carries only what every row shares; the version is per row, since
 * rows of one API may pin different revisions. Rows that don't share an API get
 * a neutral vendor + "N APIs" header and each names its own API.
 *
 * A row whose name another row shares carries its id tail — then it is the only
 * thing telling the two apart; a unique name needs nothing more. Each row is a
 * click target for edit, the way a single card is — unless it is read-only.
 */
export function CredentialGroupCard({
	credentials,
	onEdit,
	onDelete,
	onConnect,
	usageFor,
	readOnlyFor,
	workspaceTitle,
}: CredentialGroupCardProps) {
	const [first] = credentials;
	const vendor = first.api.vendor ?? first.name;
	// The header names only what every row shares. The version never goes up
	// there — each row states its own pin — and if the rows don't agree on the
	// API itself, the header falls back to the vendor and a count of APIs rather
	// than borrowing the first row's identity.
	const distinctApis = new Set(credentials.map(apiIdentityKey)).size;
	const sameApi = distinctApis === 1;
	const apiTitle = sameApi
		? workspaceTitle ||
			apiRefDisplayName({
				catalogApiId: first.catalog_api_id,
				vendor: first.api.vendor,
				name: first.api.name,
			}) ||
			formatApiReference(unversioned(first.api))
		: vendor;
	const apiLine = sameApi
		? credentialApiLine({ ...first, api: unversioned(first.api) }, apiTitle)
		: `${distinctApis} APIs`;
	const headingId = `credential-group-${first.credential_id}`;

	// One placement line in the header when the rows agree; per row otherwise.
	const placements = new Set(credentials.map(credentialAuthPlacement));
	const sharedPlacement = placements.size === 1 ? [...placements][0] : null;
	const repeatedNames = repeatedCredentialNames(credentials);
	const bindingNote = groupBindingNote(credentials);

	return (
		<Card
			as="section"
			data-testid="credential-group"
			aria-labelledby={headingId}
			className="min-w-0"
		>
			<header className="flex items-start gap-3 p-4 pb-3">
				<VendorIcon name={vendor} vendor={vendor} size="md" />
				<div className="min-w-0 flex-1">
					<div className="flex items-start gap-2">
						<h3
							id={headingId}
							className="font-heading text-foreground-name min-w-0 flex-1 text-sm leading-snug font-semibold break-words"
						>
							{apiTitle}
						</h3>
						<span
							className="text-muted-foreground inline-flex shrink-0 items-center gap-1 pt-0.5 text-xs"
							data-testid="credential-group-count"
						>
							<Layers className="h-3.5 w-3.5" aria-hidden="true" />
							{credentials.length} credentials
						</span>
					</div>
					{apiLine && (
						// The full machine reference (`vendor/name`) on hover or focus,
						// when the line is cut off.
						<TruncateWithTooltip
							className="text-foreground-sub mt-0.5 text-xs"
							tooltip={sameApi ? formatApiReference(unversioned(first.api)) : vendor}
						>
							{apiLine}
						</TruncateWithTooltip>
					)}
					<p className="text-muted-foreground mt-1.5 text-xs leading-snug">
						{sharedPlacement ? `${sharedPlacement}. ` : ''}
						{bindingNote}
						{repeatedNames.size > 0 &&
							' Some share a name; rename one to tell them apart.'}
					</p>
				</div>
			</header>

			{/* The rows sit inside the card's edge: the list is inset, so its
			    dividers stop short of the outline and a row's hover tint never
			    runs into it; the row's own padding lines its text up with the
			    header's. */}
			<ul className="divide-hairline-row border-hairline-row mx-2 mb-2 divide-y border-t">
				{credentials.map((cred) => (
					<CredentialRow
						key={cred.credential_id}
						cred={cred}
						placement={sharedPlacement ? null : credentialAuthPlacement(cred)}
						apiLabel={sameApi ? null : formatApiReference(unversioned(cred.api))}
						showIdTail={repeatedNames.has(normalizedName(cred))}
						onEdit={onEdit}
						onDelete={onDelete}
						onConnect={onConnect}
						usage={usageFor(cred)}
						readOnly={readOnlyFor?.(cred) ?? false}
					/>
				))}
			</ul>
		</Card>
	);
}

/**
 * Which rows an agent can be bound to. A credential an extension manages can't
 * be bound (the API refuses it with 409 `credential_managed`), so the note
 * never promises that every row can be when some are managed.
 */
function groupBindingNote(credentials: readonly Credential[]): string {
	const managed = credentials.filter(isManagedCredential).length;
	if (managed === 0) {
		return 'Any of these can be bound to an agent — you choose which when you add the API.';
	}
	if (managed === credentials.length) {
		return 'These are managed by an extension and can’t be bound to an agent.';
	}
	return 'Any of these except the managed ones can be bound to an agent — you choose which when you add the API.';
}

function normalizedName(cred: Credential): string {
	return cred.name.trim().toLowerCase();
}

/** The API reference with its version blanked — the formatters read an empty
 * version as "none", so the header never prints one row's pin. */
function unversioned(api: Credential['api']): Credential['api'] {
	return { ...api, version: '' };
}

/** The API a row serves, version aside — rows agreeing on this share a header. */
function apiIdentityKey(cred: Credential): string {
	return [
		cred.api.vendor.trim().toLowerCase(),
		(cred.api.name ?? '').trim().toLowerCase(),
		cred.catalog_api_id?.trim().toLowerCase() ?? '',
	].join('|');
}

/** Names two or more rows share, case-insensitively — the rows only an id tells apart. */
function repeatedCredentialNames(credentials: readonly Credential[]): Set<string> {
	const seen = new Set<string>();
	const repeated = new Set<string>();
	for (const cred of credentials) {
		const name = normalizedName(cred);
		if (seen.has(name)) repeated.add(name);
		seen.add(name);
	}
	return repeated;
}

function CredentialRow({
	cred,
	placement,
	apiLabel,
	showIdTail,
	onEdit,
	onDelete,
	onConnect,
	usage,
	readOnly,
}: {
	cred: Credential;
	placement: string | null;
	/** The row's own API, set only when the group's rows don't share one. */
	apiLabel: string | null;
	showIdTail: boolean;
	onEdit: (cred: Credential) => void;
	onDelete: (cred: Credential) => void;
	/** Omitted ⇒ the cards offer no Connect (the viewer may not write
	 * credentials, so the sign-in call would be refused). */
	onConnect?: (cred: Credential) => void;
	usage: Usage;
	readOnly: boolean;
}) {
	return (
		<li
			data-testid="credential-card"
			// The row stays square so its divider runs straight; the rounded
			// hover/focus tint is a layer inset inside it, clear of the dividers
			// and the card's outline.
			className="hover:before:bg-tint-2 focus-within:before:bg-tint-2 relative flex items-center gap-3 px-2 py-2.5 before:pointer-events-none before:absolute before:inset-x-0 before:inset-y-1 before:rounded-md before:transition-colors before:duration-150 motion-reduce:before:transition-none"
		>
			{/* Full-row click target → edit, hidden from the a11y tree so keyboard and
			    screen-reader users get the one labelled "Edit" button instead. */}
			{!readOnly && (
				<button
					type="button"
					tabIndex={-1}
					aria-hidden="true"
					data-testid="credential-card-overlay"
					onClick={(): void => onEdit(cred)}
					className="absolute inset-0 z-0 focus:outline-none"
				/>
			)}
			<div className="pointer-events-none relative min-w-0 flex-1">
				<div className="flex flex-wrap items-center gap-x-2 gap-y-1">
					<h4 className="text-foreground-name min-w-0 text-sm font-semibold break-words">
						{cred.name || formatApiReference(cred.api)}
					</h4>
					{credentialIsConnected(cred) && (
						<StatusText tone="success" size="xs">
							Connected
						</StatusText>
					)}
					{credentialIsPendingSignIn(cred) && (
						<StatusText tone="warning" size="xs">
							Pending sign-in
						</StatusText>
					)}
					<CredentialTypeBadge credential={cred} />
					<ManagedByBadge managedBy={cred.managed_by} />
					{readOnly && <SharedWithYouBadge />}
				</div>
				<p
					className="text-muted-foreground mt-0.5 truncate font-mono text-xs"
					data-testid="credential-row-api"
				>
					{[apiLabel, formatApiVersion(cred.api.version) ?? 'any version']
						.filter(Boolean)
						.join(' · ')}
				</p>
				{placement && (
					<p className="text-muted-foreground mt-0.5 truncate text-xs">{placement}</p>
				)}
				<CredentialMetaLine
					cred={cred}
					usedByAgentCount={usage.usedByAgentCount}
					yoursOnly={usage.usedByYoursOnly}
					callsLast7d={usage.callsLast7d}
					showIdTail={showIdTail}
					className="mt-0.5"
				/>
			</div>
			<CredentialActions
				cred={cred}
				onEdit={onEdit}
				onDelete={onDelete}
				onConnect={onConnect}
				readOnly={readOnly}
			/>
		</li>
	);
}

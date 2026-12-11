/**
 * Who may bind which credential, as the UI mirrors it. The server enforces the
 * rule (a non-admin binding a credential they did not create gets a 404); the UI
 * only avoids offering a bind that cannot succeed, and avoids reading "missing
 * from my credential list" as "deleted" when the list is owner-scoped.
 *
 * Shared because two modules offer a bind — the agents surfaces and the API
 * hub's "Bind to an agent" — and must agree on who may do it.
 */
import { AGENTS_WRITE, CREDENTIALS_WRITE, ORG_ADMIN, useOptionalCurrentUser } from '@/shared/auth';
import type { Credential } from '@/shared/credentials/api';
import { credentialEditableBy } from '@/shared/credentials/lib/credentialAuthority';

/** The slice of the signed-in user these rules read. `null` = not known yet
 * (still loading, or rendered outside an `AuthProvider`). */
export interface BindViewer {
	id: string;
	permissions?: readonly string[] | null;
}

/** An `org:admin` binds any credential and sees the whole org's list. An unknown
 * viewer is not an admin. */
export function viewerIsOrgAdmin(viewer: BindViewer | null | undefined): boolean {
	return viewer?.permissions?.includes(ORG_ADMIN) ?? false;
}

/**
 * Whether the viewer may change an existing binding of an agent owned by
 * `agentOwnerId` — renew, suspend or resume it. The server takes the agent's
 * owner or an `org:admin` for that, on top of the credential check
 * ({@link credentialEditableBy}): a credential's creator sees every agent bound
 * to it, but cannot change another user's agent's binding (a 404). An unknown
 * viewer may, as for the other UX-only gates here; an owner that is null (an
 * unclaimed agent) or wasn't reported is not the viewer.
 */
export function agentBindingChangeableBy(
	agentOwnerId: string | null | undefined,
	viewer: BindViewer | null | undefined,
): boolean {
	if (!viewer || viewerIsOrgAdmin(viewer)) return true;
	return agentOwnerId != null && agentOwnerId === viewer.id;
}

/**
 * The credentials this viewer may bind: every unmanaged one for an `org:admin`,
 * otherwise only the unmanaged ones they created (an extension-managed
 * credential is never bindable). An unknown viewer gets the list unfiltered — the
 * server still enforces, and hiding everything while `/users/me` loads would
 * misclassify every pick as "needs a new credential". The same owner-or-admin
 * rule decides who may edit a credential ({@link credentialEditableBy}).
 */
export function credentialsBindableBy(
	credentials: Credential[],
	viewer: BindViewer | null | undefined,
): Credential[] {
	// A credential an extension manages is never bindable, whoever asks (the
	// server answers 409 `credential_managed`).
	const unmanaged = credentials.filter((c) => c.managed_by == null);
	if (!viewer || viewerIsOrgAdmin(viewer)) return unmanaged;
	return unmanaged.filter((c) => credentialEditableBy(c, viewer));
}

/**
 * Whether to offer a bind at all: the viewer holds `agents:write` (or is an
 * `org:admin`). An unknown viewer (still loading / no `AuthProvider`) is
 * offered it — a UX-only gate, the server stays the source of truth.
 */
export function useCanBindAgents(): boolean {
	return useViewerMayWrite(AGENTS_WRITE);
}

/**
 * Whether to offer creating a credential: the viewer holds `credentials:write`
 * (or is an `org:admin`, which the server accepts in its place). Same UX-only
 * posture as {@link useCanBindAgents}: an unknown viewer is offered it.
 */
export function useCanCreateCredentials(): boolean {
	return useViewerMayWrite(CREDENTIALS_WRITE);
}

/** `permission` or `org:admin` (accepted in its place); an unknown viewer may. */
function useViewerMayWrite(permission: string): boolean {
	const viewer = useOptionalCurrentUser();
	if (!viewer) return true;
	const perms = viewer.permissions ?? [];
	return perms.includes(permission) || perms.includes(ORG_ADMIN);
}

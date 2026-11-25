"""Renewing a credential grant from another surface (a ``grant_renewal`` hold).

A held call of kind ``grant_renewal`` is decided on the admin surface, but the
grant (the agent's binding) and the rule for who may renew it live with the
agents service on the auth surface, which admin may not import. The decision
goes through this protocol instead; the composition root (``jentic_one.wiring``)
installs the agents service's implementation on the app as
``app.state.grant_renewer``. Approving a renewal and renewing from the console
are then one service method, so the authorization rule lives in one place.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from jentic_one.shared.auth.grant_policy import UNSET, AfterExpiry, Unset
from jentic_one.shared.auth.identity import Identity


@dataclass(frozen=True, slots=True)
class GrantRenewalPolicy:
    """What a renewal changes, exactly as the binding's renew endpoint takes it.

    Each field set is set (``None`` clears it); each left ``UNSET`` stays as
    it is, an end date or idle limit capped at the org's maximum. An empty
    policy re-certifies: it restarts the idle clock and restores the uses. A
    grant whose end date has passed must be given a new one.
    """

    expires_at: datetime | Unset | None = UNSET
    max_idle_period: int | Unset | None = UNSET
    idle_warning: bool | Unset = UNSET
    max_quota: int | Unset | None = UNSET
    after_expiry: AfterExpiry | Unset = UNSET


class GrantRenewalRefusedError(Exception):
    """The reviewer may not renew this grant, or it no longer exists."""


class GrantRenewerProtocol(Protocol):
    """Renew an agent's binding to a credential, as its renew endpoint does."""

    async def may_renew(self, *, identity: Identity, agent_id: str, credential_id: str) -> bool:
        """Whether ``identity`` may renew the binding directly (the renew endpoint's checks)."""
        ...

    async def renew(
        self,
        *,
        identity: Identity,
        agent_id: str,
        credential_id: str,
        policy: GrantRenewalPolicy,
        session: Any | None = None,
    ) -> None:
        """Reset the binding's policy in place; raise :class:`GrantRenewalRefusedError` if not.

        With ``session`` (an admin-database session), the renewal is written in
        the caller's transaction, so it commits or rolls back with the caller's
        decision; invalidating broker caches after the commit is then the
        caller's job.
        """
        ...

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

from dataclasses import dataclass, fields
from datetime import datetime
from typing import Any, Protocol

from jentic_one.shared.auth.grant_policy import UNSET, AfterExpiry, Unset
from jentic_one.shared.auth.identity import Identity


@dataclass(frozen=True, slots=True)
class GrantRenewalPolicy:
    """The fields a change sets on a binding, as its PATCH endpoint takes them.

    Each field set is set (``None`` clears it where the field is nullable); each
    left ``UNSET`` stays exactly as it is. For a ``grant_renewal`` decision this
    is the overrides applied after ``:renew``.
    """

    expires_at: datetime | Unset | None = UNSET
    expires_in: int | Unset = UNSET
    renewal_period: int | Unset | None = UNSET
    max_idle_period: int | Unset | None = UNSET
    idle_warning: bool | Unset = UNSET
    max_quota: int | Unset | None = UNSET
    quota_remaining: int | Unset = UNSET
    after_expiry: AfterExpiry | Unset = UNSET

    @property
    def is_empty(self) -> bool:
        """Whether it sets nothing."""
        return all(isinstance(getattr(self, f.name), Unset) for f in fields(self))

    @property
    def sets_limit(self) -> bool:
        """Whether it sets a field that can end or revive a grant (not just its settings)."""
        return any(
            not isinstance(v, Unset)
            for v in (
                self.expires_at,
                self.expires_in,
                self.max_idle_period,
                self.max_quota,
                self.quota_remaining,
            )
        )


class GrantRenewalRefusedError(Exception):
    """The reviewer may not renew this grant, or it no longer exists."""


class GrantRenewalConflictError(Exception):
    """The grant's state does not allow the renewal (nothing was written).

    The binding would stay ended, is suspended, or has a passed end date and no
    ``renewal_period`` to move it by. ``extensions`` are problem-details
    members to pass on (for example ``expired_reason``).
    """

    def __init__(self, message: str, *, extensions: dict[str, object] | None = None) -> None:
        super().__init__(message)
        self.extensions = extensions or {}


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
        """``:renew`` the binding, then apply ``policy``'s overrides with PATCH rules.

        Raises :class:`GrantRenewalRefusedError` if the reviewer may not renew it,
        and :class:`GrantRenewalConflictError` if the binding would still be ended
        (or is suspended).

        With ``session`` (an admin-database session), the renewal is written in
        the caller's transaction, so it commits or rolls back with the caller's
        decision; invalidating broker caches after the commit is then the
        caller's job.
        """
        ...

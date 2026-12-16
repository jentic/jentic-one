"""Plan a change to a credential binding: a PATCH edit, or a ``:renew`` with overrides.

Pure: given the binding as it is, the fields a request sets and the clock, it
returns exactly the columns to write, or raises the refusal. The service
applies the plan in one transaction, so a refused change writes nothing.

PATCH changes exactly the fields it is sent. It never changes ``renewed_at``,
the idle clock or ``quota_remaining``, except where lowering or clearing
``max_quota`` has to keep ``quota_remaining <= max_quota`` true. ``:renew`` is
the one action that restarts a grant: it restarts the idle clock, restores the
uses and moves the end date forward by ``renewal_period``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from jentic_one.auth.services.errors import (
    CredentialBindingNoRenewalPeriodError,
    CredentialBindingStillExpiredError,
)
from jentic_one.shared.auth.expiry import as_utc
from jentic_one.shared.auth.grant_limits import (
    CLOCK_GRACE,
    GrantPolicyLimitError,
    InvalidBindingChangeError,
    check_grant_limits,
    duration_label,
    renewed_expiry,
)
from jentic_one.shared.auth.grant_policy import (
    UNSET,
    GrantEndReason,
    GrantPolicy,
    Unset,
    grant_end_reason,
)
from jentic_one.shared.auth.grant_renewal import GrantRenewalPolicy
from jentic_one.shared.config.grant_expiry import GrantExpiryConfig

#: The columns a change may write, besides the warning markers.
_COLUMNS = (
    "expires_at",
    "renewal_period",
    "max_idle_period",
    "max_quota",
    "quota_remaining",
    "idle_warning",
    "after_expiry",
    "renewed_at",
)


@dataclass(frozen=True, slots=True)
class BindingPlan:
    """The columns to write (empty: nothing changes) and the binding's state afterwards."""

    values: dict[str, Any]
    ended_before: GrantEndReason | None
    ended_after: GrantEndReason | None


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, datetime) and isinstance(b, datetime):
        return as_utc(a) == as_utc(b)
    return bool(a == b)


def _policy(before: Any, state: dict[str, Any]) -> GrantPolicy:
    return GrantPolicy(
        expires_at=state["expires_at"],
        max_idle_period=state["max_idle_period"],
        last_attempted_use_at=before.last_attempted_use_at,
        renewed_at=state["renewed_at"],
        bound_at=before.bound_at,
        max_quota=state["max_quota"],
        quota_remaining=state["quota_remaining"],
    )


def _apply_change(state: dict[str, Any], change: GrantRenewalPolicy, *, now: datetime) -> None:
    """Set the fields ``change`` sends on ``state`` (PATCH semantics)."""
    if not isinstance(change.expires_in, Unset):
        state["expires_at"] = now + timedelta(seconds=change.expires_in)
    elif not isinstance(change.expires_at, Unset):
        state["expires_at"] = change.expires_at
    if not isinstance(change.renewal_period, Unset):
        state["renewal_period"] = change.renewal_period
    if not isinstance(change.max_idle_period, Unset):
        state["max_idle_period"] = change.max_idle_period
    if not isinstance(change.max_quota, Unset):
        if change.max_quota is None:
            # No count means no uses left to track.
            state["max_quota"] = None
            state["quota_remaining"] = None
        else:
            state["max_quota"] = change.max_quota
            remaining = state["quota_remaining"]
            if remaining is None or remaining > change.max_quota:
                # Keep quota_remaining <= max_quota; a binding that had no count
                # starts with every use left.
                state["quota_remaining"] = change.max_quota
    if not isinstance(change.quota_remaining, Unset):
        maximum = state["max_quota"]
        if maximum is None:
            raise InvalidBindingChangeError(
                "quota_remaining needs a use count: the binding has no max_quota",
                field="quota_remaining",
            )
        if not 0 <= change.quota_remaining <= maximum:
            raise InvalidBindingChangeError(
                f"quota_remaining must be between 0 and max_quota ({maximum})",
                field="quota_remaining",
            )
        state["quota_remaining"] = change.quota_remaining
    if not isinstance(change.idle_warning, Unset):
        state["idle_warning"] = change.idle_warning
    if not isinstance(change.after_expiry, Unset):
        state["after_expiry"] = change.after_expiry.value


def _require_period_within_maximum(
    period: int | None, config: GrantExpiryConfig, agent_id: str, credential_id: str
) -> None:
    """Refuse a renewal whose period is longer than the org's current maximum.

    The org may have lowered ``max_expires_in`` since the binding was granted.
    Renewing would then quietly grant less than the binding's ``renewal_period``
    says, so it is refused (nothing is written) until an operator sets a shorter
    period with PATCH.

    The same :data:`CLOCK_GRACE` as at creation applies: a period derived from an
    ``expires_at`` the client worked out from a clock running slightly ahead may
    sit a few seconds past the maximum, and was accepted when the binding was
    made, so it must stay renewable. :func:`renewed_expiry` still caps the new
    end date at the maximum from now.
    """
    maximum = config.max_expires_in
    if period is None or maximum is None:
        return
    if period <= maximum + int(CLOCK_GRACE.total_seconds()):
        return
    raise GrantPolicyLimitError(
        f"This binding's renewal_period ({duration_label(period)}) is longer than the "
        f"{duration_label(maximum)} this org now allows a grant to last: set a shorter "
        f"renewal_period with PATCH /agents/{agent_id}/credentials/{credential_id}, "
        "then renew",
        field="renewal_period",
    )


def plan_binding_update(
    before: Any,
    change: GrantRenewalPolicy,
    *,
    now: datetime,
    config: GrantExpiryConfig,
    renew: bool = False,
) -> BindingPlan:
    """Work out what a PATCH (or a ``:renew`` with ``change`` as overrides) writes.

    ``before`` is the binding row. Raises :class:`GrantPolicyLimitError` for a
    value beyond the org's maximums (a PATCH is checked on the fields it sets;
    a renewal on the binding's whole resulting end date, idle limit and
    ``renewal_period``, so a binding the org's current maximums no longer allow
    is refused until an operator brings it within them with PATCH),
    :class:`InvalidBindingChangeError` for values that contradict each other,
    :class:`CredentialBindingStillExpiredError` when the binding would stay
    ended, and :class:`CredentialBindingNoRenewalPeriodError` when a bare
    ``:renew`` meets a passed end date it has no period to move.
    """
    agent_id, credential_id = before.agent_id, before.credential_id
    if not isinstance(change.expires_at, Unset) and not isinstance(change.expires_in, Unset):
        raise InvalidBindingChangeError(
            "send either expires_at or expires_in, not both", field="expires_in"
        )
    ended_before = grant_end_reason(GrantPolicy.from_row(before), now=now)
    if not renew and change.is_empty:
        # Nothing in the body revives an ended binding: that is what :renew is for.
        if ended_before is not None:
            raise CredentialBindingStillExpiredError(agent_id, credential_id, ended_before.value)
        return BindingPlan({}, ended_before, ended_before)

    state: dict[str, Any] = {name: getattr(before, name) for name in _COLUMNS}
    if renew:
        # A renewal's own override of renewal_period is what it renews by.
        period = (
            state["renewal_period"]
            if isinstance(change.renewal_period, Unset)
            else change.renewal_period
        )
        _require_period_within_maximum(period, config, agent_id, credential_id)
        state["renewed_at"] = now
        state["quota_remaining"] = state["max_quota"]
        state["expires_at"] = renewed_expiry(
            config, now=now, expires_at=state["expires_at"], renewal_period=period
        )
    _apply_change(state, change, now=now)

    if renew:
        # A renewal re-grants the binding, so the org's current maximums apply to
        # everything it ends up with, not only to what the request sets: the org
        # may have set or lowered them since the binding was granted.
        check_grant_limits(
            config,
            now=now,
            expires_at=state["expires_at"],
            max_idle_period=state["max_idle_period"],
            renewal_period=state["renewal_period"],
        )
    else:
        # A PATCH is checked on what it sets, never on the rest.
        sent_end: datetime | Unset | None = UNSET
        if not isinstance(change.expires_in, Unset) or not isinstance(change.expires_at, Unset):
            sent_end = state["expires_at"]
        check_grant_limits(
            config,
            now=now,
            expires_at=sent_end,
            max_idle_period=change.max_idle_period,
            renewal_period=change.renewal_period,
        )

    ended_after = grant_end_reason(_policy(before, state), now=now)
    if ended_after is not None:
        if renew:
            bare = change.is_empty and state["renewal_period"] is None
            if bare and ended_after is GrantEndReason.END_DATE:
                raise CredentialBindingNoRenewalPeriodError(agent_id, credential_id)
            # A renewal that leaves the binding ended has renewed nothing.
            raise CredentialBindingStillExpiredError(agent_id, credential_id, ended_after.value)
        if ended_before is not None and change.sets_limit:
            raise CredentialBindingStillExpiredError(agent_id, credential_id, ended_after.value)

    values = {
        name: value for name, value in state.items() if not _same(value, getattr(before, name))
    }
    if renew:
        # A renewal restarts the idle period and the end-date clock: both may warn again.
        values.update(idle_warned_at=None, expiry_warned_at=None)
    else:
        if "expires_at" in values:
            values["expiry_warned_at"] = None
        if "max_idle_period" in values:
            values["idle_warned_at"] = None
    return BindingPlan(values, ended_before, ended_after)

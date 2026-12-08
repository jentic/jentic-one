"""The org's defaults and maximums for credential grants (D7, step 8).

Every path that creates or changes a grant (binding a credential, editing it
with PATCH, confirming a connect request, deciding a ``grant_renewal`` hold)
runs the request through here, so the rule lives in one place:

- **Defaults** apply only when a creation sets no policy at all (no end date,
  no idle limit and no use count): a request that sets any of them is taken
  as it is. The console always sets one, so it gets exactly what it chose.
- **Maximums** apply to the values a request sets, never to fields it leaves
  out. A maximum also means every grant must have that limit, so "none" is
  refused too.
- **A renewal** (``:renew``) moves the end date to ``now + renewal_period``
  (:func:`renewed_expiry`), never earlier than the end date the grant already
  has. A renewal re-checks the binding's whole resulting end date, idle limit
  and ``renewal_period`` against the current maximums (the org may have set or
  lowered them after the grant was made), and refuses, writing nothing, rather
  than quietly shortening: an operator brings the binding within them with
  PATCH first.

Limits are checked against the server's clock with a few minutes' grace: a
browser works the end date out from its own clock as the reviewer confirms,
so choosing exactly the maximum must not be refused for a few seconds' skew.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from jentic.problem_details import ProblemDetailException

from jentic_one.shared.auth.expiry import as_utc
from jentic_one.shared.auth.grant_policy import (
    UNSET,
    GrantPolicy,
    Unset,
    counts_uses,
    derived_renewal_period,
)
from jentic_one.shared.config.grant_expiry import GrantExpiryConfig

#: How far past a maximum an end date may land, for clock skew.
CLOCK_GRACE = timedelta(minutes=10)


class GrantPolicyLimitError(ProblemDetailException):
    """A grant policy is outside the org's limits.

    A problem-details exception, so every surface answers it alike (422
    ``grant_policy_limit_exceeded``) through the app factory's central handler.
    """

    def __init__(
        self, detail: str, *, field: str, title: str = "Outside the org's access limits"
    ) -> None:
        super().__init__(422, detail, type="grant_policy_limit_exceeded", title=title)
        #: The problem's ``detail`` text (``detail`` itself is the whole problem body).
        self.message = detail
        self.field = field


class InvalidBindingChangeError(ProblemDetailException):
    """A change to a binding's limits that cannot be applied as sent (422)."""

    def __init__(self, detail: str, *, field: str) -> None:
        super().__init__(
            422,
            detail,
            type="invalid_binding_change",
            title="The change to the binding is invalid",
        )
        self.field = field


_UNITS = (("day", 86_400), ("hour", 3_600), ("minute", 60), ("second", 1))


def _plural(n: int, unit: str) -> str:
    return f"{n} {unit}{'' if n == 1 else 's'}"


def duration_label(seconds: int) -> str:
    """ "30 days", "12 hours", "45 minutes", "90 seconds", "30 days 5 seconds".

    A whole number of one unit reads as that unit. A longer, uneven duration
    (an hour or more) is spelled out unit by unit rather than as a raw count of
    seconds, so a period a few seconds past "30 days" still reads as one.
    """
    for unit, size in _UNITS[:-1]:
        if seconds % size == 0:
            return _plural(seconds // size, unit)
    if seconds < 3_600:
        return _plural(seconds, "second")
    parts: list[str] = []
    rest = seconds
    for unit, size in _UNITS:
        n, rest = divmod(rest, size)
        if n:
            parts.append(_plural(n, unit))
    return " ".join(parts)


@dataclass(frozen=True, slots=True)
class NewGrantPolicy:
    """A new grant's policy after the org's defaults."""

    expires_at: datetime | None
    max_idle_period: int | None
    max_quota: int | None
    renewal_period: int | None = None


def _check_end(
    expires_at: datetime | None, maximum: int | None, *, now: datetime, field: str, what: str
) -> None:
    if maximum is None:
        return
    label = duration_label(maximum)
    if expires_at is None:
        raise GrantPolicyLimitError(
            f"This org requires every {what} to end within {label}: set an end date",
            field=field,
        )
    if as_utc(expires_at) > now + timedelta(seconds=maximum) + CLOCK_GRACE:
        raise GrantPolicyLimitError(
            f"This org allows a {what} to last at most {label}: choose an earlier end date",
            field=field,
        )


def check_grant_limits(
    config: GrantExpiryConfig,
    *,
    now: datetime,
    expires_at: datetime | Unset | None = UNSET,
    max_idle_period: int | Unset | None = UNSET,
    renewal_period: int | Unset | None = UNSET,
) -> None:
    """Refuse a grant policy a request sets beyond the org's maximums.

    Only the fields a request sets are checked (``UNSET`` is left alone).
    """
    if not isinstance(expires_at, Unset):
        _check_end(expires_at, config.max_expires_in, now=now, field="expires_at", what="grant")
    if (
        isinstance(renewal_period, int)
        and config.max_expires_in is not None
        and renewal_period > config.max_expires_in + int(CLOCK_GRACE.total_seconds())
    ):
        raise GrantPolicyLimitError(
            "This org allows a grant to last at most "
            f"{duration_label(config.max_expires_in)}: choose a shorter renewal_period",
            field="renewal_period",
        )
    if not isinstance(max_idle_period, Unset) and config.max_idle_period is not None:
        label = duration_label(config.max_idle_period)
        if max_idle_period is None:
            raise GrantPolicyLimitError(
                f"This org requires every grant to have an idle limit of at most {label}",
                field="max_idle_period",
            )
        if max_idle_period > config.max_idle_period:
            raise GrantPolicyLimitError(
                f"This org allows an idle limit of at most {label}", field="max_idle_period"
            )


def default_grant_policy(
    config: GrantExpiryConfig,
    *,
    now: datetime,
    expires_at: datetime | Unset | None = UNSET,
    expires_in: int | Unset = UNSET,
    renewal_period: int | Unset | None = UNSET,
    max_idle_period: int | Unset | None = UNSET,
    max_quota: int | Unset | None = UNSET,
) -> NewGrantPolicy:
    """A new grant's policy with the org's default when the request sets none, unchecked.

    For a caller that enforces the maximums itself, where it binds
    (:func:`check_grant_limits`); :func:`new_grant_policy` does both.
    The default end date is the configured default lifetime, or the maximum
    when only a maximum is set (every grant must then end).

    ``expires_in`` (a lifetime) is the preferred way to set the end date: the
    end date is ``now + expires_in`` and the renewal period is ``expires_in``,
    both from this one ``now``. With ``expires_at`` instead, the renewal period
    is the time from ``now`` to it. An explicit ``renewal_period`` wins in
    either case, so a one-hour first grant can renew for thirty days.
    """
    explicit = None if isinstance(renewal_period, Unset) else renewal_period
    if all(isinstance(v, Unset) for v in (expires_at, expires_in, max_idle_period, max_quota)):
        lifetime = config.default_expires_in or config.max_expires_in
        return NewGrantPolicy(
            expires_at=now + timedelta(seconds=lifetime) if lifetime else None,
            max_idle_period=config.default_idle_period or config.max_idle_period,
            max_quota=1 if config.single_use_by_default else None,
            renewal_period=explicit if explicit is not None else lifetime,
        )
    end: datetime | None
    period: int | None
    if not isinstance(expires_in, Unset):
        end = now + timedelta(seconds=expires_in)
        period = explicit if explicit is not None else expires_in
    else:
        end = None if isinstance(expires_at, Unset) else expires_at
        period = derived_renewal_period(end, explicit, now=now)
    return NewGrantPolicy(
        expires_at=end,
        max_idle_period=None if isinstance(max_idle_period, Unset) else max_idle_period,
        max_quota=None if isinstance(max_quota, Unset) else max_quota,
        renewal_period=period,
    )


def new_grant_policy(
    config: GrantExpiryConfig,
    *,
    now: datetime,
    expires_at: datetime | Unset | None = UNSET,
    expires_in: int | Unset = UNSET,
    renewal_period: int | Unset | None = UNSET,
    max_idle_period: int | Unset | None = UNSET,
    max_quota: int | Unset | None = UNSET,
) -> NewGrantPolicy:
    """A new grant's policy: the org's default when the request sets none, then its maximums."""
    policy = default_grant_policy(
        config,
        now=now,
        expires_at=expires_at,
        expires_in=expires_in,
        renewal_period=renewal_period,
        max_idle_period=max_idle_period,
        max_quota=max_quota,
    )
    check_grant_limits(
        config,
        now=now,
        expires_at=policy.expires_at,
        max_idle_period=policy.max_idle_period,
        renewal_period=policy.renewal_period,
    )
    return policy


def renewed_expiry(
    config: GrantExpiryConfig,
    *,
    now: datetime,
    expires_at: datetime | str | None,
    renewal_period: int | None,
) -> datetime | None:
    """The end date after a renewal: ``max(current end date, now + renewal_period)``.

    ``now + renewal_period`` is capped at the org's maximum from now as a
    backstop (the caller has already refused a longer period). A renewal
    never shortens a grant, so an end date already beyond that stays. With no
    ``renewal_period`` (or no end date to move) the end date is unchanged.
    """
    current = as_utc(expires_at) if expires_at is not None else None
    if renewal_period is None or current is None:
        return current
    candidate = now + timedelta(seconds=renewal_period)
    if config.max_expires_in is not None:
        candidate = min(candidate, now + timedelta(seconds=config.max_expires_in))
    return max(current, candidate)


_SELF_BIND_TITLE = "Outside the limits on the agent's existing access"


def _self_bind_refusal(detail: str, *, field: str) -> GrantPolicyLimitError:
    return GrantPolicyLimitError(detail, field=field, title=_SELF_BIND_TITLE)


def cap_self_bind(
    policy: NewGrantPolicy,
    existing: list[GrantPolicy],
    *,
    now: datetime,
    end_requested: bool,
    idle_requested: bool,
) -> NewGrantPolicy:
    """Hold an agent's binding of itself within its existing access to the same API.

    ``existing`` is the policies of the agent's live, limited bindings whose
    API overlaps the new credential's (from ``guard_binding_write``). An agent
    binding itself a second credential must not outlast what its owner (or an
    earlier approval) gave it, so each limit is held to the tightest one
    among them, field by field: the end date to the earliest end date and the
    idle limit to the shortest idle limit. With no such binding there is
    nothing to hold it to, and ``policy`` is returned as it is.

    Beside a binding with a use count the self-bind is refused outright (422
    on ``max_quota``): a count is its owner saying "this many calls", and a
    second binding's count would add to it rather than share it, so no cap on
    the new binding alone can honour it. The agent asks its owner through a
    connection request instead.

    A limit the request left out (``*_requested`` false, including the org's
    defaults when it set none) takes the tighter of its value and the
    existing one. A limit the request set is refused (422
    ``grant_policy_limit_exceeded``) when it is looser, or when it is "none"
    beside an existing limit, rather than quietly shortened. An end date
    within :data:`CLOCK_GRACE` of the existing one is accepted and held to it.
    The renewal period is held to the time left until the existing end date.
    """
    if not existing:
        return policy
    if any(counts_uses(p) for p in existing):
        raise _self_bind_refusal(
            "This agent's existing access to this API is limited to a number of uses, and "
            "a second binding would add to them: an agent cannot bind itself another "
            "credential for this API. Ask your owner to approve one (request_connection)",
            field="max_quota",
        )
    end = min((as_utc(p.expires_at) for p in existing if p.expires_at is not None), default=None)
    idle = min((p.max_idle_period for p in existing if p.max_idle_period is not None), default=None)
    expires_at = policy.expires_at
    if end is not None:
        if expires_at is None:
            if end_requested:
                raise _self_bind_refusal(
                    "This agent's existing access to this API ends at "
                    f"{end.isoformat()}: set an end date no later",
                    field="expires_at",
                )
            expires_at = end
        elif as_utc(expires_at) > end + CLOCK_GRACE:
            if end_requested:
                raise _self_bind_refusal(
                    "This agent's existing access to this API ends at "
                    f"{end.isoformat()}: choose an earlier end date",
                    field="expires_at",
                )
            expires_at = end
        else:
            expires_at = min(as_utc(expires_at), end)

    max_idle_period = policy.max_idle_period
    if idle is not None:
        label = duration_label(idle)
        if max_idle_period is None or max_idle_period > idle:
            if idle_requested:
                raise _self_bind_refusal(
                    f"This agent's existing access to this API has an idle limit of {label}: "
                    "set one no longer",
                    field="max_idle_period",
                )
            max_idle_period = idle

    renewal_period = policy.renewal_period
    if end is not None:
        left = max(int((end - now).total_seconds()), 1)
        renewal_period = left if renewal_period is None else min(renewal_period, left)

    return NewGrantPolicy(
        expires_at=expires_at,
        max_idle_period=max_idle_period,
        max_quota=policy.max_quota,
        renewal_period=renewal_period,
    )

"""An agent binding itself is held within its existing access to the same API."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from jentic_one.shared.auth.grant_limits import (
    CLOCK_GRACE,
    GrantPolicyLimitError,
    NewGrantPolicy,
    cap_self_bind,
)
from jentic_one.shared.auth.grant_policy import GrantPolicy

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
DAY = 86_400
OWNER_END = NOW + timedelta(days=1)

#: Nothing requested and no org defaults: a binding that would never end.
UNLIMITED = NewGrantPolicy(expires_at=None, max_idle_period=None, max_quota=None)


def _cap(
    policy: NewGrantPolicy,
    existing: list[GrantPolicy],
    *,
    end: bool = False,
    idle: bool = False,
    quota: bool = False,
) -> NewGrantPolicy:
    return cap_self_bind(
        policy,
        existing,
        now=NOW,
        end_requested=end,
        idle_requested=idle,
        quota_requested=quota,
    )


def test_with_no_existing_limited_binding_the_policy_is_unchanged() -> None:
    policy = NewGrantPolicy(expires_at=NOW + timedelta(days=90), max_idle_period=None, max_quota=5)
    assert _cap(policy, [], end=True, quota=True) is policy


def test_a_request_that_sets_nothing_inherits_every_existing_limit() -> None:
    existing = [
        GrantPolicy(expires_at=OWNER_END, max_idle_period=3_600, max_quota=10, quota_remaining=4)
    ]

    capped = _cap(UNLIMITED, existing)

    assert capped.expires_at == OWNER_END
    assert capped.max_idle_period == 3_600
    assert capped.max_quota == 4
    assert capped.renewal_period == DAY


def test_an_org_default_looser_than_the_existing_binding_is_shortened() -> None:
    default = NewGrantPolicy(
        expires_at=NOW + timedelta(days=30),
        max_idle_period=None,
        max_quota=None,
        renewal_period=30 * DAY,
    )

    capped = _cap(default, [GrantPolicy(expires_at=OWNER_END)])

    assert capped.expires_at == OWNER_END
    assert capped.renewal_period == DAY


def test_the_tightest_of_several_existing_bindings_wins() -> None:
    existing = [
        GrantPolicy(expires_at=NOW + timedelta(days=7), max_idle_period=600),
        GrantPolicy(expires_at=OWNER_END, max_idle_period=7_200),
    ]

    capped = _cap(UNLIMITED, existing)

    assert (capped.expires_at, capped.max_idle_period) == (OWNER_END, 600)


def test_a_later_end_date_the_request_set_is_refused() -> None:
    policy = NewGrantPolicy(
        expires_at=NOW + timedelta(days=30), max_idle_period=None, max_quota=None
    )

    with pytest.raises(GrantPolicyLimitError) as exc:
        _cap(policy, [GrantPolicy(expires_at=OWNER_END)], end=True)

    assert exc.value.field == "expires_at"


def test_no_end_date_the_request_set_is_refused_beside_an_existing_one() -> None:
    with pytest.raises(GrantPolicyLimitError) as exc:
        _cap(UNLIMITED, [GrantPolicy(expires_at=OWNER_END)], end=True)

    assert exc.value.field == "expires_at"


def test_an_end_date_within_the_clock_grace_is_accepted_and_held_to_the_existing_one() -> None:
    policy = NewGrantPolicy(
        expires_at=OWNER_END + CLOCK_GRACE - timedelta(seconds=1),
        max_idle_period=None,
        max_quota=None,
    )

    capped = _cap(policy, [GrantPolicy(expires_at=OWNER_END)], end=True)

    assert capped.expires_at == OWNER_END


def test_an_earlier_end_date_the_request_set_is_kept() -> None:
    earlier = NOW + timedelta(hours=2)
    policy = NewGrantPolicy(
        expires_at=earlier, max_idle_period=None, max_quota=None, renewal_period=2 * 3_600
    )

    capped = _cap(policy, [GrantPolicy(expires_at=OWNER_END)], end=True)

    assert capped.expires_at == earlier
    assert capped.renewal_period == 2 * 3_600


def test_a_longer_idle_limit_the_request_set_is_refused() -> None:
    policy = NewGrantPolicy(expires_at=None, max_idle_period=DAY, max_quota=None)

    with pytest.raises(GrantPolicyLimitError) as exc:
        _cap(policy, [GrantPolicy(max_idle_period=3_600)], idle=True)

    assert exc.value.field == "max_idle_period"


def test_a_use_count_is_held_to_the_existing_bindings_uses_left() -> None:
    existing = [GrantPolicy(max_quota=10, quota_remaining=3)]

    with pytest.raises(GrantPolicyLimitError) as exc:
        _cap(
            NewGrantPolicy(expires_at=None, max_idle_period=None, max_quota=5), existing, quota=True
        )
    assert exc.value.field == "max_quota"

    kept = _cap(
        NewGrantPolicy(expires_at=None, max_idle_period=None, max_quota=2), existing, quota=True
    )
    assert kept.max_quota == 2


def test_a_limit_the_request_set_does_not_excuse_one_it_left_out() -> None:
    """Setting a short end date still inherits the existing idle limit."""
    policy = NewGrantPolicy(
        expires_at=NOW + timedelta(hours=1), max_idle_period=None, max_quota=None
    )

    capped = _cap(policy, [GrantPolicy(expires_at=OWNER_END, max_idle_period=600)], end=True)

    assert capped.max_idle_period == 600

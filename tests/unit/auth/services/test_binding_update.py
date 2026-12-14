"""``plan_binding_update``: what a PATCH edit and a ``:renew`` write, and what they refuse."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from jentic_one.auth.services.binding_update import plan_binding_update
from jentic_one.auth.services.errors import (
    CredentialBindingNoRenewalPeriodError,
    CredentialBindingStillExpiredError,
)
from jentic_one.shared.auth.grant_limits import GrantPolicyLimitError, InvalidBindingChangeError
from jentic_one.shared.auth.grant_policy import GrantEndReason
from jentic_one.shared.auth.grant_renewal import GrantRenewalPolicy
from jentic_one.shared.config.grant_expiry import GrantExpiryConfig

_NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
_DAY = 86_400


@dataclass
class _Row:
    agent_id: str = "agnt_1"
    credential_id: str = "cred_1"
    expires_at: datetime | None = None
    renewal_period: int | None = None
    max_idle_period: int | None = None
    last_attempted_use_at: datetime | None = None
    renewed_at: datetime | None = _NOW - timedelta(days=1)
    bound_at: datetime = _NOW - timedelta(days=2)
    max_quota: int | None = None
    quota_remaining: int | None = None
    idle_warning: bool = False
    after_expiry: str = "hold"


def _plan(row: _Row, change: GrantRenewalPolicy | None = None, **kw: Any) -> Any:
    config = kw.pop("config", GrantExpiryConfig())
    return plan_binding_update(row, change or GrantRenewalPolicy(), now=_NOW, config=config, **kw)


def test_an_empty_patch_writes_nothing() -> None:
    plan = _plan(_Row(expires_at=_NOW + timedelta(days=1)))
    assert plan.values == {}


def test_an_empty_patch_of_an_ended_binding_is_refused() -> None:
    with pytest.raises(CredentialBindingStillExpiredError) as refused:
        _plan(_Row(expires_at=_NOW - timedelta(minutes=1)))
    assert refused.value.problem_extensions == {"expired_reason": "end_date"}


def test_patch_changes_only_the_fields_it_sends() -> None:
    row = _Row(
        expires_at=_NOW + timedelta(days=1),
        max_idle_period=_DAY,
        max_quota=3,
        quota_remaining=1,
    )
    plan = _plan(row, GrantRenewalPolicy(idle_warning=True))
    assert plan.values == {"idle_warning": True}


def test_patch_never_restarts_the_grant() -> None:
    row = _Row(expires_at=_NOW + timedelta(days=1), max_quota=3, quota_remaining=1)
    plan = _plan(row, GrantRenewalPolicy(expires_in=7 * _DAY))
    assert plan.values["expires_at"] == _NOW + timedelta(days=7)
    assert "renewed_at" not in plan.values
    assert "quota_remaining" not in plan.values


def test_lowering_the_use_count_keeps_the_uses_left_within_it() -> None:
    row = _Row(max_quota=5, quota_remaining=4)
    assert _plan(row, GrantRenewalPolicy(max_quota=2)).values == {
        "max_quota": 2,
        "quota_remaining": 2,
    }
    assert _plan(row, GrantRenewalPolicy(max_quota=9)).values == {"max_quota": 9}


def test_clearing_the_use_count_clears_the_uses_left() -> None:
    row = _Row(max_quota=5, quota_remaining=4)
    assert _plan(row, GrantRenewalPolicy(max_quota=None)).values == {
        "max_quota": None,
        "quota_remaining": None,
    }


def test_a_count_on_a_binding_without_one_starts_with_every_use_left() -> None:
    assert _plan(_Row(), GrantRenewalPolicy(max_quota=3)).values == {
        "max_quota": 3,
        "quota_remaining": 3,
    }


def test_quota_remaining_needs_a_count_and_stays_within_it() -> None:
    with pytest.raises(InvalidBindingChangeError):
        _plan(_Row(), GrantRenewalPolicy(quota_remaining=1))
    with pytest.raises(InvalidBindingChangeError):
        _plan(_Row(max_quota=2, quota_remaining=2), GrantRenewalPolicy(quota_remaining=3))
    ok = _plan(_Row(max_quota=2, quota_remaining=0), GrantRenewalPolicy(quota_remaining=2))
    assert ok.values == {"quota_remaining": 2}


def test_expires_at_and_expires_in_cannot_both_be_sent() -> None:
    with pytest.raises(InvalidBindingChangeError):
        _plan(_Row(), GrantRenewalPolicy(expires_at=_NOW + timedelta(days=1), expires_in=_DAY))


def test_a_change_that_leaves_an_ended_binding_ended_is_refused() -> None:
    row = _Row(expires_at=_NOW - timedelta(minutes=1))
    with pytest.raises(CredentialBindingStillExpiredError):
        _plan(row, GrantRenewalPolicy(max_idle_period=_DAY))
    # A setting that is not a limit does not revive it, and is allowed.
    assert _plan(row, GrantRenewalPolicy(idle_warning=True)).ended_after is GrantEndReason.END_DATE


def test_a_change_that_ends_a_live_binding_is_allowed() -> None:
    row = _Row(expires_at=_NOW + timedelta(days=1))
    plan = _plan(row, GrantRenewalPolicy(expires_at=_NOW - timedelta(seconds=1)))
    assert plan.ended_before is None
    assert plan.ended_after is GrantEndReason.END_DATE


def test_the_org_maximum_applies_to_the_fields_sent_only() -> None:
    config = GrantExpiryConfig.model_validate({"max_expires_in": "P30D", "max_idle_period": "P14D"})
    row = _Row(expires_at=_NOW + timedelta(days=90), max_idle_period=90 * _DAY)
    assert _plan(row, GrantRenewalPolicy(idle_warning=True), config=config).values == {
        "idle_warning": True
    }
    with pytest.raises(GrantPolicyLimitError):
        _plan(row, GrantRenewalPolicy(expires_in=31 * _DAY), config=config)
    with pytest.raises(GrantPolicyLimitError):
        _plan(row, GrantRenewalPolicy(expires_at=None), config=config)
    with pytest.raises(GrantPolicyLimitError):
        _plan(row, GrantRenewalPolicy(max_idle_period=15 * _DAY), config=config)


def test_a_renewal_period_beyond_the_maximum_is_refused() -> None:
    config = GrantExpiryConfig.model_validate({"max_expires_in": "P30D"})
    with pytest.raises(GrantPolicyLimitError):
        _plan(_Row(), GrantRenewalPolicy(renewal_period=60 * _DAY), config=config)


def test_renew_restarts_the_grant() -> None:
    row = _Row(
        expires_at=_NOW + timedelta(hours=1),
        renewal_period=7 * _DAY,
        max_quota=3,
        quota_remaining=0,
    )
    values = _plan(row, renew=True).values
    assert values["renewed_at"] == _NOW
    assert values["expires_at"] == _NOW + timedelta(days=7)
    assert values["quota_remaining"] == 3
    assert values["idle_warned_at"] is None
    assert values["expiry_warned_at"] is None


def test_renew_never_shortens_a_grant() -> None:
    far = _NOW + timedelta(days=90)
    kept = _plan(_Row(expires_at=far, renewal_period=_DAY), renew=True).values
    assert "expires_at" not in kept


def test_renew_is_refused_when_a_maximum_set_after_binding_rules_out_the_resulting_limits() -> None:
    """The org set (or lowered) its maximums after the binding was made: renewing re-checks all."""
    config = GrantExpiryConfig.model_validate({"max_expires_in": "P1D", "max_idle_period": "P1D"})
    # No end date: the org now wants every grant to end.
    with pytest.raises(GrantPolicyLimitError) as no_end:
        _plan(_Row(max_idle_period=_DAY), renew=True, config=config)
    assert no_end.value.field == "expires_at"
    # An end date beyond the maximum from now stays beyond it (a renewal never shortens).
    with pytest.raises(GrantPolicyLimitError) as far_end:
        _plan(
            _Row(expires_at=_NOW + timedelta(days=30), max_idle_period=_DAY),
            renew=True,
            config=config,
        )
    assert far_end.value.field == "expires_at"
    # No idle limit, or one longer than the maximum.
    with pytest.raises(GrantPolicyLimitError) as no_idle:
        _plan(
            _Row(expires_at=_NOW - timedelta(hours=1), renewal_period=_DAY),
            renew=True,
            config=config,
        )
    assert no_idle.value.field == "max_idle_period"
    with pytest.raises(GrantPolicyLimitError) as long_idle:
        _plan(
            _Row(
                expires_at=_NOW - timedelta(hours=1),
                renewal_period=_DAY,
                max_idle_period=30 * _DAY,
            ),
            renew=True,
            config=config,
        )
    assert long_idle.value.field == "max_idle_period"


def test_renew_with_overrides_that_bring_the_limits_within_the_maximums_is_allowed() -> None:
    config = GrantExpiryConfig.model_validate({"max_expires_in": "P1D", "max_idle_period": "P1D"})
    row = _Row(expires_at=_NOW - timedelta(hours=1), renewal_period=_DAY)
    change = GrantRenewalPolicy(max_idle_period=_DAY, expires_in=_DAY // 2)
    values = _plan(row, change, renew=True, config=config).values
    assert values["max_idle_period"] == _DAY
    assert values["expires_at"] == _NOW + timedelta(hours=12)


def test_renew_within_every_maximum_is_allowed() -> None:
    config = GrantExpiryConfig.model_validate({"max_expires_in": "P30D", "max_idle_period": "P7D"})
    row = _Row(expires_at=_NOW - timedelta(hours=1), renewal_period=_DAY, max_idle_period=_DAY)
    assert _plan(row, renew=True, config=config).values["expires_at"] == _NOW + timedelta(days=1)


def test_renew_is_refused_when_the_period_exceeds_a_lowered_maximum() -> None:
    config = GrantExpiryConfig.model_validate({"max_expires_in": "P30D"})
    row = _Row(expires_at=_NOW + timedelta(days=1), renewal_period=90 * _DAY)
    with pytest.raises(GrantPolicyLimitError) as exc:
        _plan(row, renew=True, config=config)
    assert exc.value.field == "renewal_period"
    assert "renewal_period with PATCH" in exc.value.message
    assert "then renew" in exc.value.message
    # A period exactly at the maximum is fine.
    at_max = _Row(expires_at=_NOW + timedelta(days=1), renewal_period=30 * _DAY)
    values = _plan(at_max, renew=True, config=config).values
    assert values["expires_at"] == _NOW + timedelta(days=30)


def test_renew_allows_a_period_within_the_clock_grace_of_the_maximum() -> None:
    # A binding made with an expires_at at the maximum, from a client clock a few
    # seconds ahead, stores a period just past it; creation accepted it, so renewing
    # must too, and the new end date is still capped at the maximum.
    config = GrantExpiryConfig.model_validate({"max_expires_in": "P30D"})
    row = _Row(expires_at=_NOW - timedelta(hours=1), renewal_period=30 * _DAY + 5)
    values = _plan(row, renew=True, config=config).values
    assert values["expires_at"] == _NOW + timedelta(days=30)
    # Past the grace it is still refused.
    beyond = _Row(expires_at=_NOW - timedelta(hours=1), renewal_period=30 * _DAY + 601)
    with pytest.raises(GrantPolicyLimitError):
        _plan(beyond, renew=True, config=config)


def test_renew_is_refused_even_when_the_end_date_would_not_move() -> None:
    config = GrantExpiryConfig.model_validate({"max_expires_in": "P30D"})
    row = _Row(expires_at=_NOW + timedelta(days=90), renewal_period=60 * _DAY)
    with pytest.raises(GrantPolicyLimitError):
        _plan(row, renew=True, config=config)


def test_renew_with_a_shorter_period_override_is_not_refused() -> None:
    config = GrantExpiryConfig.model_validate({"max_expires_in": "P30D"})
    row = _Row(expires_at=_NOW - timedelta(days=1), renewal_period=90 * _DAY)
    values = _plan(row, GrantRenewalPolicy(renewal_period=7 * _DAY), renew=True, config=config)
    assert values.values["expires_at"] == _NOW + timedelta(days=7)
    assert values.values["renewal_period"] == 7 * _DAY


def test_a_patch_is_not_refused_for_a_stored_period_beyond_the_maximum() -> None:
    config = GrantExpiryConfig.model_validate({"max_expires_in": "P30D"})
    row = _Row(renewal_period=90 * _DAY)
    values = _plan(row, GrantRenewalPolicy(renewal_period=7 * _DAY), config=config).values
    assert values == {"renewal_period": 7 * _DAY}


def test_renew_of_a_binding_with_no_end_date_adds_none() -> None:
    values = _plan(_Row(renewal_period=_DAY), renew=True).values
    assert "expires_at" not in values


def test_a_bare_renew_cannot_move_a_passed_end_date_without_a_period() -> None:
    row = _Row(expires_at=_NOW - timedelta(days=1))
    with pytest.raises(CredentialBindingNoRenewalPeriodError):
        _plan(row, renew=True)


def test_renew_with_overrides_applies_them_after_the_renewal() -> None:
    row = _Row(expires_at=_NOW - timedelta(days=1))
    values = _plan(row, GrantRenewalPolicy(expires_in=3 * _DAY), renew=True).values
    assert values["expires_at"] == _NOW + timedelta(days=3)
    assert values["renewed_at"] == _NOW


def test_a_renewal_that_leaves_the_binding_ended_writes_nothing() -> None:
    row = _Row(expires_at=_NOW + timedelta(days=1), max_quota=1, quota_remaining=0)
    with pytest.raises(CredentialBindingStillExpiredError):
        _plan(row, GrantRenewalPolicy(quota_remaining=0), renew=True)

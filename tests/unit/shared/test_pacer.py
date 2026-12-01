"""The local pacer holds calls to a rate, evenly spaced."""

from __future__ import annotations

import asyncio

import pytest

from jentic_one.shared.resilience.pacer import Pacer


class _FakeTime:
    def __init__(self) -> None:
        self.now = 100.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


async def test_calls_are_spaced_at_the_rate() -> None:
    time = _FakeTime()
    pacer = Pacer(10, clock=time.clock, sleep=time.sleep)
    for _ in range(100):
        await pacer.acquire()
    assert pacer.acquired == 100
    assert time.now - 100.0 == pytest.approx(9.9)  # 100 calls at 10/s: 99 gaps of 0.1 s
    assert all(s == pytest.approx(0.1) for s in time.slept)


async def test_idle_time_is_not_banked_as_a_burst() -> None:
    time = _FakeTime()
    pacer = Pacer(2, clock=time.clock, sleep=time.sleep)
    await pacer.acquire()
    time.now += 60  # a long pause
    await pacer.acquire()
    await pacer.acquire()
    assert time.slept == [pytest.approx(0.5)]  # still one call per 0.5 s after the pause


async def test_concurrent_callers_share_the_rate() -> None:
    pacer = Pacer(200)
    started = asyncio.get_running_loop().time()
    await asyncio.gather(*(pacer.acquire() for _ in range(21)))
    assert asyncio.get_running_loop().time() - started >= 0.09  # 20 gaps of 5 ms


def test_the_rate_must_be_positive() -> None:
    with pytest.raises(ValueError, match="positive"):
        Pacer(0)

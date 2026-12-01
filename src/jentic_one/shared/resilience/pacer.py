"""A local pacer: spaces calls evenly so a run stays under a rate.

Unlike :class:`~jentic_one.shared.resilience.rate_limit.RateLimiter`, which
allows or refuses each caller's request against a shared store with
whole-second retry hints, a :class:`Pacer` makes the caller *wait* for its
turn, with sub-second spacing, in one process. It suits a long-running
operator job (key rotation) that must not exceed a provider quota.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable


class Pacer:
    """Lets at most *rate_per_s* calls through per second, evenly spaced.

    Args:
        rate_per_s: Calls per second. Must be positive.
        clock: Monotonic clock, injectable for tests.
        sleep: Sleep function, injectable for tests.

    Attributes:
        acquired: How many calls have gone through.
    """

    def __init__(
        self,
        rate_per_s: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if rate_per_s <= 0:
            raise ValueError("rate_per_s must be positive")
        self.rate_per_s = rate_per_s
        self._interval = 1.0 / rate_per_s
        self._clock = clock
        self._sleep = sleep
        self._next: float | None = None
        self._lock = asyncio.Lock()
        self.acquired = 0

    async def acquire(self) -> None:
        """Wait until the next call may go."""
        async with self._lock:
            now = self._clock()
            if self._next is None or now >= self._next:
                self._next = now + self._interval
            else:
                wait = self._next - now
                self._next += self._interval
                await self._sleep(wait)
            self.acquired += 1

"""Deduplicated reporting of encryption access denials.

A denied KMS grant fails every request that needs it. Each request already
gets a 503, but an operator needs one signal per broken grant, not one per
request: :class:`AccessDeniedReporter` passes on the first denial for each
``(backend, key label, purpose, surface, operation)`` and drops repeats within
a window. ``Context`` wires it to a ``requires_action`` event.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from jentic_one.shared.crypto.errors import EncryptionAccessDeniedError

#: Window within which repeats of one denial are not reported again (A4).
DEFAULT_DENIAL_WINDOW_S: Final = 300.0


@dataclass(frozen=True, slots=True)
class AccessDenial:
    """One kind of denial: which grant is missing, where. Never key material."""

    backend: str
    key_label: str | None
    purpose: str | None
    surface: str
    operation: str | None

    def summary(self) -> str:
        what = self.operation or "an operation"
        purpose = f" for {self.purpose}" if self.purpose else ""
        key = f" on key {self.key_label}" if self.key_label else ""
        return (
            f"Encryption backend '{self.backend}' denied {what}{purpose}{key} "
            f"({self.surface}): an operator must restore access"
        )

    def as_data(self) -> dict[str, str | None]:
        return {
            "backend": self.backend,
            "key_label": self.key_label,
            "purpose": self.purpose,
            "surface": self.surface,
            "operation": self.operation,
        }


class AccessDeniedReporter:
    """Calls *report* with the first denial of each kind per window.

    Args:
        report: Receives each denial to surface. Must not block; ``Context``
            schedules the event write in the background.
        surface: The surfaces this process serves, as one label.
        window_s: Repeats within this many seconds are dropped.
        clock: Monotonic clock, injectable for tests.
    """

    def __init__(
        self,
        report: Callable[[AccessDenial], None],
        *,
        surface: str,
        window_s: float = DEFAULT_DENIAL_WINDOW_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._report = report
        self._surface = surface
        self._window_s = window_s
        self._clock = clock
        self._last: dict[AccessDenial, float] = {}

    def __call__(self, exc: EncryptionAccessDeniedError) -> None:
        denial = AccessDenial(
            backend=exc.backend,
            key_label=exc.key_id,
            purpose=exc.purpose,
            surface=self._surface,
            operation=exc.operation,
        )
        now = self._clock()
        last = self._last.get(denial)
        if last is not None and now - last < self._window_s:
            return
        self._last[denial] = now
        self._report(denial)

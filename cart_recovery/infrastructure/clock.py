"""Injectable clock — the seam that makes time deterministic.

SystemClock in production; FakeClock (time moves only when advanced) in tests/demo so we
can assert exactly which triggers fire and when.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Protocol, runtime_checkable


@runtime_checkable
class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    """Real wall-clock time (UTC)."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class FakeClock:
    """Deterministic clock. Time only moves when advanced explicitly."""

    def __init__(self, start: datetime) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> datetime:
        self._now = self._now + delta
        return self._now

    def advance_to(self, when: datetime) -> datetime:
        if when < self._now:
            raise ValueError("FakeClock cannot move backwards")
        self._now = when
        return self._now

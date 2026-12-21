"""IST time helpers. The clock is injectable so the whole bot can be simulated without waiting."""
from __future__ import annotations

import time as _time
from datetime import datetime, timedelta, timezone, time as dtime

IST = timezone(timedelta(hours=5, minutes=30))


class Clock:
    def now(self) -> datetime:
        return datetime.now(IST)

    def sleep(self, seconds: float) -> None:
        _time.sleep(max(0.0, seconds))


class FakeClock(Clock):
    """Deterministic clock for tests/simulation: sleep() just moves time forward."""

    def __init__(self, start: datetime):
        self._now = start

    def now(self) -> datetime:
        return self._now

    def sleep(self, seconds: float) -> None:
        self._now = self._now + timedelta(seconds=max(0.0, seconds))

    def set(self, dt: datetime) -> None:
        self._now = dt


def at(day: datetime, t: dtime) -> datetime:
    """Combine the IST calendar date of `day` with time-of-day `t`."""
    return datetime(day.year, day.month, day.day, t.hour, t.minute, t.second, tzinfo=IST)


def parse_hhmm(text: str) -> dtime:
    h, m = text.strip().split(":")[:2]
    return dtime(int(h), int(m))

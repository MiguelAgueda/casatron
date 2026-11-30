"""Wake plan: the AC's own on timer and off timer, armed together on one frame.

The AC chimes on every IR frame it receives, so a schedule that sends ON in
the early morning wakes whoever is asleep. Its own timers do not: one frame at bedtime (with
the unit off) carries "on in N minutes, off in M minutes" plus the settings to
start in, and the unit starts and stops itself with nothing transmitted all
night. Both durations count from the moment the frame is sent.

Pure timing math only; web.py arms the plan and must not import the scheduler.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

from casatron.config import OFF_TIMER_MAX_MIN, OFF_TIMER_MIN_MIN, round_timer_min

DEFAULT_ON_TIME = "05:00"
DEFAULT_OFF_TIME = "09:00"


@dataclass(frozen=True)
class WakePlan:
    on_at: datetime   # aware; when the AC starts itself
    off_at: datetime  # aware; when it shuts itself down

    def started(self, now: datetime) -> bool:
        return now >= self.on_at

    @property
    def has_off_time(self) -> bool:
        """False for an on timer by itself: it is recorded with off_at == on_at."""
        return self.off_at > self.on_at


def _next_after(t: dtime, after: datetime, tz: ZoneInfo) -> datetime:
    """Next wall-clock occurrence of `t` in `tz`, strictly after `after`."""
    local = after.astimezone(tz)
    candidate = datetime.combine(local.date(), t, tzinfo=tz)
    while candidate <= after:
        local_day = candidate.date() + timedelta(days=1)
        candidate = datetime.combine(local_day, t, tzinfo=tz)
    return candidate


def _steps(delta: timedelta) -> int:
    """Minutes rounded to the AC's 10-minute step, half up.

    The AC floors whatever it is sent, so a value is always a whole step;
    rounding to the nearest keeps the effective time as close as possible to
    the one asked for (05:00 asked at 23:37 becomes 04:57, not 04:47)."""
    return round_timer_min(delta.total_seconds() / 60)


def plan_minutes(on_t: dtime, off_t: dtime, now: datetime, tz: ZoneInfo) -> tuple[int, int]:
    """(on_timer_min, off_timer_min) for "on at on_t, then off at off_t".

    The on time is its next occurrence after now; the off time is its next
    occurrence after that. Raises ValueError when the AC could not hold it.
    """
    if on_t == off_t:
        raise ValueError("the on and off times must differ")
    on_dt = _next_after(on_t, now, tz)
    off_dt = _next_after(off_t, on_dt, tz)
    # Subtract in UTC: two datetimes sharing a tzinfo subtract as wall-clock
    # time, which is an hour wrong across a DST change.
    now_utc = now.astimezone(timezone.utc)
    on_min = _steps(on_dt.astimezone(timezone.utc) - now_utc)
    off_min = _steps(off_dt.astimezone(timezone.utc) - now_utc)
    if on_min < OFF_TIMER_MIN_MIN:
        raise ValueError("the on time must be at least 10 minutes away")
    if off_min > OFF_TIMER_MAX_MIN:
        raise ValueError("the off time must be within 24 hours of now")
    return on_min, off_min

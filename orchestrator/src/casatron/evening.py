"""Sunset-anchored evening window and the schedule's target at any instant."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from astral import LocationInfo
from astral.sun import sun

from .config import LightScheduleConfig, Location

LATE_TURN_ON_WINDOW = timedelta(minutes=10)


@dataclass(frozen=True)
class Evening:
    day: date
    sunrise: datetime
    sunset: datetime
    on_at: datetime
    end_at: datetime
    next_sunrise: datetime


@dataclass(frozen=True)
class Target:
    on: bool
    position: float | None


def _sun(location: Location, day: date, tz: ZoneInfo) -> dict:
    obs = LocationInfo("home", "", tz.key, location.lat, location.lon).observer
    return sun(obs, date=day, tzinfo=tz)


def evening_for(now: datetime, location: Location, sched: LightScheduleConfig,
                tz: ZoneInfo) -> Evening:
    now = now.astimezone(tz)
    day = now.date()
    if now < _sun(location, day, tz)["sunrise"]:
        day -= timedelta(days=1)
    today = _sun(location, day, tz)
    sunset = today["sunset"]
    # Offset in UTC so DST never shifts the wall-clock arithmetic.
    on_at = (sunset.astimezone(timezone.utc)
             - timedelta(minutes=sched.on_offset_min)).astimezone(tz)
    end_at = datetime.combine(day, sched.end_time, tzinfo=tz)
    if sched.min_glide_min:
        # Summer sunsets crowd a fixed end time (July: a 12 min glide).
        shortest = (on_at.astimezone(timezone.utc)
                    + timedelta(minutes=sched.min_glide_min)).astimezone(tz)
        end_at = max(end_at, shortest)
    return Evening(
        day=day,
        sunrise=today["sunrise"],
        sunset=sunset,
        on_at=on_at,
        end_at=end_at,
        next_sunrise=_sun(location, day + timedelta(days=1), tz)["sunrise"],
    )


def target_at(ev: Evening, now: datetime,
              shape: Callable[[float], float] | None = None) -> Target:
    """`shape` (ladder.glide_shape) bends the glide; the ends stay 1 and 0."""
    if now < ev.on_at or now >= ev.next_sunrise:
        return Target(False, None)
    if ev.on_at >= ev.end_at or now >= ev.end_at:
        return Target(True, 0.0)
    span = ev.end_at.astimezone(timezone.utc) - ev.on_at.astimezone(timezone.utc)
    done = now.astimezone(timezone.utc) - ev.on_at.astimezone(timezone.utc)
    p = 1 - done / span
    return Target(True, shape(p) if shape else p)


def turn_on_due(ev: Evening, now: datetime, last_turn_on_day: date | None) -> bool:
    if last_turn_on_day == ev.day or now < ev.on_at:
        return False
    if ev.on_at >= ev.end_at:
        return now < ev.on_at + LATE_TURN_ON_WINDOW
    return now < ev.end_at

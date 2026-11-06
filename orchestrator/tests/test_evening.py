from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from casatron.config import LightScheduleConfig, Location
from casatron.evening import Target, evening_for, target_at, turn_on_due

LA = ZoneInfo("America/Los_Angeles")
LOC = Location(34.05, -118.24)
SCHED = LightScheduleConfig(True, 20, time(22, 0))


def local(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=LA)


# DST days (spec section 8): 11-01 is the first PST evening, 03-08 the first PDT.
@pytest.mark.parametrize("day,sunset_hhmm", [((2026, 11, 5), (16, 57)),
                                              ((2026, 12, 21), (16, 48)),
                                              ((2026, 6, 21), (20, 8)),
                                              ((2026, 11, 1), (16, 59)),
                                              ((2026, 3, 8), (18, 55))])
def test_sunset_known_values(day, sunset_hhmm):
    ev = evening_for(local(*day, 12, 0), LOC, SCHED, LA)
    assert abs(ev.sunset - local(*day, *sunset_hhmm)) <= timedelta(minutes=3)
    assert ev.on_at == ev.sunset - timedelta(minutes=20)
    assert ev.end_at == local(*day, 22, 0)


def test_targets_through_the_day():
    ev = evening_for(local(2026, 11, 5, 12, 0), LOC, SCHED, LA)
    assert target_at(ev, local(2026, 11, 5, 15, 30)) == Target(False, None)
    assert target_at(ev, ev.on_at) == Target(True, 1.0)
    mid = ev.on_at + (ev.end_at - ev.on_at) / 2
    assert target_at(ev, mid).position == pytest.approx(0.5)
    assert target_at(ev, ev.end_at) == Target(True, 0.0)


def test_after_midnight_belongs_to_previous_evening():
    ev = evening_for(local(2026, 11, 6, 1, 0), LOC, SCHED, LA)
    assert ev.day == date(2026, 11, 5)
    assert target_at(ev, local(2026, 11, 6, 1, 0)) == Target(True, 0.0)


def test_after_sunrise_is_new_day_and_off():
    ev = evening_for(local(2026, 11, 6, 9, 0), LOC, SCHED, LA)
    assert ev.day == date(2026, 11, 6) and target_at(ev, local(2026, 11, 6, 9, 0)) == Target(False, None)


def test_off_from_next_sunrise():
    ev = evening_for(local(2026, 11, 5, 12, 0), LOC, SCHED, LA)
    assert target_at(ev, ev.next_sunrise) == Target(False, None)


def test_turn_on_after_end_time_is_on_at_soft():
    late = LightScheduleConfig(True, 20, time(19, 0))       # June sunset > 19:00
    ev = evening_for(local(2026, 6, 21, 12, 0), LOC, late, LA)
    assert target_at(ev, ev.on_at) == Target(True, 0.0)


def test_turn_on_due():
    ev = evening_for(local(2026, 11, 5, 12, 0), LOC, SCHED, LA)
    assert not turn_on_due(ev, ev.on_at - timedelta(seconds=1), None)
    assert turn_on_due(ev, ev.on_at, None)
    assert turn_on_due(ev, ev.on_at + timedelta(hours=2), date(2026, 11, 4))
    assert not turn_on_due(ev, ev.on_at, date(2026, 11, 5))
    assert not turn_on_due(ev, ev.end_at, None)


def test_turn_on_due_when_on_at_after_end_has_10min_window():
    late = LightScheduleConfig(True, 20, time(19, 0))
    ev = evening_for(local(2026, 6, 21, 12, 0), LOC, late, LA)
    assert turn_on_due(ev, ev.on_at, None)
    assert turn_on_due(ev, ev.on_at + timedelta(minutes=9), None)
    assert not turn_on_due(ev, ev.on_at + timedelta(minutes=10), None)


def test_dst_days_glide_monotonic():
    for d in [(2026, 11, 1), (2026, 3, 8)]:
        ev = evening_for(local(*d, 12, 0), LOC, SCHED, LA)
        ps = [target_at(ev, ev.on_at + timedelta(minutes=m)).position for m in range(0, 400, 5)]
        assert all(a >= b for a, b in zip(ps, ps[1:]))
        assert ev.end_at.utcoffset() == local(*d, 22, 0).utcoffset()


@pytest.mark.parametrize("night", [(2026, 10, 31), (2026, 3, 7)])
def test_dst_night_sweep_window_and_monotonic(night):
    """Every UTC minute from noon before a DST change to noon after it: the
    evening returned always contains t, and within one evening the glide
    position never rises (it may only fall or hold)."""
    t = local(*night, 12, 0).astimezone(timezone.utc)
    end = t + timedelta(hours=24)
    last: dict[date, float] = {}
    days = set()
    while t < end:
        ev = evening_for(t, LOC, SCHED, LA)
        days.add(ev.day)
        assert ev.sunrise <= t < ev.next_sunrise, t
        target = target_at(ev, t)
        if target.on:
            assert target.position <= last.get(ev.day, 1.0) + 1e-9, t
            last[ev.day] = target.position
        t += timedelta(minutes=1)
    assert len(days) == 2  # the night's evening, then the DST day's own


@pytest.mark.parametrize("fold", [0, 1])
def test_no_turn_on_due_in_repeated_hour(fold):
    """01:30 happens twice on 2026-11-01; both belong to the 10-31 evening,
    long after end_time: hold at soft, never a (missed) turn-on."""
    t = datetime(2026, 11, 1, 1, 30, tzinfo=LA, fold=fold).astimezone(timezone.utc)
    ev = evening_for(t, LOC, SCHED, LA)
    assert ev.day == date(2026, 10, 31)
    assert target_at(ev, t) == Target(True, 0.0)
    assert not turn_on_due(ev, t, None)

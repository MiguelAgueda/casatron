from __future__ import annotations

from datetime import datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

from casatron.config import ScheduleConfig, TempGateConfig
from casatron.registry import TempReading
from casatron.scheduler import (
    OFF_TIMER_FOLLOWUP_DELAY_S,
    Scheduler,
    evaluate_off,
    evaluate_on,
    in_off_period,
    next_occurrence,
    off_timer_minutes,
)


class RecorderVerifier:
    """Local stub verifier: .send(unit, payload) and .tick(now), duck-typed."""

    def __init__(self):
        self.sent: list[tuple[str, dict]] = []
        self.ticks: list[datetime] = []

    def send(self, unit, payload):
        self.sent.append((unit.id, dict(payload)))

    def tick(self, now):
        self.ticks.append(now)


def unit(registry):
    return registry.get("casita-1")


# --------------------------------------------------------------------------
# evaluate_on
# --------------------------------------------------------------------------


def test_on_fires_when_cool_gate_passes(registry, clock):
    u = unit(registry)
    now = clock.now()
    u.temp = TempReading(25.1, now)
    d = evaluate_on(u, now)
    assert d.action == "fired"
    assert d.payload == {"mode": "cool", "target_c": 22.0, "fan": "auto"}
    assert "25.1" in d.reason
    assert "24.5" in d.reason
    assert "cool" in d.reason


def test_on_skipped_when_cool_gate_fails(registry, clock):
    u = unit(registry)
    now = clock.now()
    u.temp = TempReading(23.9, now)
    d = evaluate_on(u, now)
    assert d.action == "skipped"
    assert "23.9" in d.reason
    assert "24.5" in d.reason


def test_on_heat_direction_inverts(registry, clock):
    u = unit(registry)
    u.update_schedule({"schedule.mode": "heat"})
    now = clock.now()

    u.temp = TempReading(23.9, now)
    d_fire = evaluate_on(u, now)
    assert d_fire.action == "fired"
    assert d_fire.payload == {"mode": "heat", "target_c": 22.0, "fan": "auto"}

    u.temp = TempReading(25.0, now)
    d_skip = evaluate_on(u, now)
    assert d_skip.action == "skipped"
    assert "25.0" in d_skip.reason
    assert "24.5" in d_skip.reason


def test_on_gate_disabled_fires_without_temp(registry, clock):
    u = unit(registry)
    u.update_schedule({"schedule.temp_gate.enabled": False})
    u.temp = None
    now = clock.now()
    d = evaluate_on(u, now)
    assert d.action == "fired"
    assert d.payload == {"mode": "cool", "target_c": 22.0, "fan": "auto"}
    assert "disabled" in d.reason


def test_on_temp_stale_fails(registry, clock):
    u = unit(registry)
    now = clock.now()
    u.temp = TempReading(25.0, now - timedelta(minutes=14))
    d = evaluate_on(u, now)
    assert d.action == "failed"
    assert "stale" in d.reason


def test_on_temp_missing_fails(registry, clock):
    u = unit(registry)
    u.temp = None
    d = evaluate_on(u, clock.now())
    assert d.action == "failed"
    assert "temperature" in d.reason


def test_on_temp_just_within_max_age_is_not_stale(registry, clock):
    u = unit(registry)
    now = clock.now()
    u.temp = TempReading(25.1, now - timedelta(minutes=9))
    d = evaluate_on(u, now)
    assert d.action == "fired"


def test_suspension_skips_on_and_off_and_auto_resumes(registry, clock):
    u = unit(registry)
    now = clock.now()
    until = now + timedelta(hours=1)
    u.suspend_until(until)

    d_on = evaluate_on(u, now)
    assert d_on.action == "skipped"
    assert "suspended" in d_on.reason

    d_off = evaluate_off(u, now)
    assert d_off.action == "skipped"
    assert "suspended" in d_off.reason

    later = until + timedelta(seconds=1)
    u.temp = TempReading(25.1, later)
    d_after = evaluate_on(u, later)
    assert d_after.action == "fired"  # no explicit "resume" action needed


def test_off_is_unconditional(registry, clock):
    u = unit(registry)
    u.temp = None
    d = evaluate_off(u, clock.now())
    assert d.action == "fired"
    assert d.payload is None  # log-only: nothing is transmitted at off_time
    assert "timer" in d.reason


def test_off_skipped_when_disabled(registry, clock):
    u = unit(registry)
    u.update_schedule({"schedule.enabled": False})
    d = evaluate_off(u, clock.now())
    assert d.action == "skipped"
    assert "disabled" in d.reason


# --------------------------------------------------------------------------
# next_occurrence
# --------------------------------------------------------------------------


def test_next_occurrence_same_day(cfg):
    tz = cfg.timezone
    now = datetime(2026, 8, 25, 19, 0, tzinfo=timezone.utc)  # 12:00 PDT
    result = next_occurrence(dtime(22, 30), now, tz)
    assert result == datetime(2026, 8, 25, 22, 30, tzinfo=tz)


def test_next_occurrence_next_day(cfg):
    tz = cfg.timezone
    now = datetime(2026, 8, 26, 5, 0, tzinfo=timezone.utc)  # 22:00 PDT (past 22:30)
    result = next_occurrence(dtime(22, 30), now, tz)
    assert result == datetime(2026, 8, 26, 22, 30, tzinfo=tz)


def test_next_occurrence_dst_spring_forward():
    tz = ZoneInfo("America/Los_Angeles")
    now_local = datetime(2026, 3, 7, 22, 0, tzinfo=tz)  # PST, evening before DST starts
    now = now_local.astimezone(timezone.utc)
    result = next_occurrence(dtime(22, 30), now, tz)
    assert result.astimezone(tz) == datetime(2026, 3, 8, 22, 30, tzinfo=tz)
    assert result.utcoffset() == timedelta(hours=-7)


# --------------------------------------------------------------------------
# in_off_period
# --------------------------------------------------------------------------


def _sched(on_time, off_time, mode="cool"):
    return ScheduleConfig(
        enabled=True,
        on_time=on_time,
        off_time=off_time,
        mode=mode,
        setpoint_c=22.0,
        fan="auto",
        temp_gate=TempGateConfig(enabled=False, above_c=0.0),
    )


def test_in_off_period_no_wrap():
    tz = ZoneInfo("America/Los_Angeles")
    sched = _sched(on_time=dtime(22, 30), off_time=dtime(7, 0))
    assert in_off_period(sched, datetime(2026, 8, 26, 10, 0, tzinfo=tz), tz) is True
    assert in_off_period(sched, datetime(2026, 8, 25, 23, 0, tzinfo=tz), tz) is False
    assert in_off_period(sched, datetime(2026, 8, 26, 6, 0, tzinfo=tz), tz) is True
    assert in_off_period(sched, datetime(2026, 8, 25, 22, 30, tzinfo=tz), tz) is False


def test_in_off_period_wraps_midnight():
    tz = ZoneInfo("America/Los_Angeles")
    sched = _sched(on_time=dtime(7, 0), off_time=dtime(23, 0))
    assert in_off_period(sched, datetime(2026, 8, 26, 23, 30, tzinfo=tz), tz) is True
    assert in_off_period(sched, datetime(2026, 8, 26, 2, 0, tzinfo=tz), tz) is True
    assert in_off_period(sched, datetime(2026, 8, 26, 12, 0, tzinfo=tz), tz) is False


# --------------------------------------------------------------------------
# Scheduler.tick
# --------------------------------------------------------------------------


def test_scheduler_tick_fires_on_exactly_once(registry, store, clock, cfg):
    u = unit(registry)
    verifier = RecorderVerifier()
    sch = Scheduler(registry, verifier, store, clock, cfg.timezone)
    sch.startup()

    occurrence = sch._next[("casita-1", "on")]
    u.temp = TempReading(25.1, occurrence)

    sch.tick(occurrence)
    assert verifier.sent == [("casita-1", {"mode": "cool", "target_c": 22.0, "fan": "auto"})]

    sch.tick(occurrence)  # second tick, same "now" -> must not re-fire
    assert verifier.sent == [("casita-1", {"mode": "cool", "target_c": 22.0, "fan": "auto"})]

    # verifier.tick is driven every scheduler tick, outside the lock
    assert verifier.ticks == [occurrence, occurrence]


def test_scheduler_on_sends_off_timer_followup(registry, store, clock, cfg):
    """The ON frame cannot carry the AC's off timer (the AC rejects a timer
    while it is off), so the timer rides on a second frame a few seconds
    later: same mode, plus minutes until off_time (22:30 -> 07:00 = 510)."""
    u = unit(registry)
    verifier = RecorderVerifier()
    sch = Scheduler(registry, verifier, store, clock, cfg.timezone)
    sch.startup()

    occurrence = sch._next[("casita-1", "on")]
    u.temp = TempReading(25.1, occurrence)

    sch.tick(occurrence)
    assert verifier.sent == [("casita-1", {"mode": "cool", "target_c": 22.0, "fan": "auto"})]

    sch.tick(occurrence + timedelta(seconds=OFF_TIMER_FOLLOWUP_DELAY_S - 1))
    assert len(verifier.sent) == 1  # not due yet

    sch.tick(occurrence + timedelta(seconds=OFF_TIMER_FOLLOWUP_DELAY_S + 1))
    assert verifier.sent[1] == ("casita-1", {"mode": "cool", "off_timer_min": 510})
    assert len(verifier.sent) == 2


def test_scheduler_on_skipped_sends_no_timer_followup(registry, store, clock, cfg):
    u = unit(registry)
    verifier = RecorderVerifier()
    sch = Scheduler(registry, verifier, store, clock, cfg.timezone)
    sch.startup()

    occurrence = sch._next[("casita-1", "on")]
    u.temp = TempReading(20.0, occurrence)  # gate fails

    sch.tick(occurrence)
    sch.tick(occurrence + timedelta(seconds=OFF_TIMER_FOLLOWUP_DELAY_S + 1))
    assert verifier.sent == []


def test_scheduler_off_time_transmits_nothing(registry, store, clock, cfg):
    """The AC shuts itself down on the timer armed at on-time. Sending OFF
    here would only make an already-off unit beep (the 2026-09-02 wake-up)."""
    verifier = RecorderVerifier()
    sch = Scheduler(registry, verifier, store, clock, cfg.timezone)
    sch.startup()

    occurrence = sch._next[("casita-1", "off")]
    sch.tick(occurrence)
    sch.tick(occurrence + timedelta(seconds=31))
    assert verifier.sent == []
    # ...and the occurrence is consumed so it is re-armed for tomorrow.
    assert sch._next[("casita-1", "off")] > occurrence


def test_off_timer_minutes_rounds_to_nearest_ten():
    tz = ZoneInfo("America/Los_Angeles")
    sched = _sched(on_time=dtime(22, 30), off_time=dtime(7, 0))
    # Exactly on time: 8h30 = 510.
    assert off_timer_minutes(sched, datetime(2026, 8, 25, 22, 30, 0, tzinfo=tz), tz) == 510
    # Fired a second late (1s tick granularity): still 510, not 509, because
    # the AC itself floors to 10-minute steps and 509 would become 500.
    assert off_timer_minutes(sched, datetime(2026, 8, 25, 22, 30, 1, tzinfo=tz), tz) == 510
    # A five-second-late followup likewise.
    assert off_timer_minutes(sched, datetime(2026, 8, 25, 22, 30, 6, tzinfo=tz), tz) == 510
    # Same-day off (on 07:00, off 09:15): 2h15 -> nearest ten = 140.
    sched2 = _sched(on_time=dtime(7, 0), off_time=dtime(9, 15))
    assert off_timer_minutes(sched2, datetime(2026, 8, 25, 7, 0, 0, tzinfo=tz), tz) == 140
    # An exact half step rounds up like every other timer (round() gave 140).
    sched3 = _sched(on_time=dtime(7, 0), off_time=dtime(9, 25))
    assert off_timer_minutes(sched3, datetime(2026, 8, 25, 7, 0, 0, tzinfo=tz), tz) == 150


def test_reset_unit_recomputes_next(registry, store, clock, cfg):
    u = unit(registry)
    verifier = RecorderVerifier()
    sch = Scheduler(registry, verifier, store, clock, cfg.timezone)
    sch.startup()
    old_on = sch._next[("casita-1", "on")]

    u.update_schedule({"schedule.on_time": "20:00"})
    sch.reset_unit("casita-1")

    new_on = sch._next[("casita-1", "on")]
    assert new_on != old_on
    assert new_on.astimezone(cfg.timezone).time() == dtime(20, 0)


# --------------------------------------------------------------------------
# Scheduler.startup: missed-off rule
# --------------------------------------------------------------------------


def _in_off_period_now() -> datetime:
    # 2026-08-26 15:00 UTC == 08:00 PDT, inside the fixture schedule's
    # off period [07:00, 22:30).
    return datetime(2026, 8, 26, 15, 0, tzinfo=timezone.utc)


def _in_on_period_now() -> datetime:
    # 2026-08-26 06:00 UTC == 2026-08-25 23:00 PDT, inside the on period.
    return datetime(2026, 8, 26, 6, 0, tzinfo=timezone.utc)


def test_startup_fires_missed_off(registry, store, clock, cfg):
    store.set_last_mode("casita-1", "cool")
    clock.set(_in_off_period_now())
    verifier = RecorderVerifier()
    sch = Scheduler(registry, verifier, store, clock, cfg.timezone)

    sch.startup()

    assert verifier.sent == [("casita-1", {"mode": "off"})]

    # No 30s resend anywhere any more: a second OFF to an off unit only beeps.
    sch.tick(clock.now() + timedelta(seconds=31))
    assert len(verifier.sent) == 1


def test_startup_no_missed_off_when_last_mode_off(registry, store, clock, cfg):
    store.set_last_mode("casita-1", "off")
    clock.set(_in_off_period_now())
    verifier = RecorderVerifier()
    Scheduler(registry, verifier, store, clock, cfg.timezone).startup()
    assert verifier.sent == []


def test_startup_no_missed_off_when_last_mode_none(registry, store, clock, cfg):
    clock.set(_in_off_period_now())
    verifier = RecorderVerifier()
    Scheduler(registry, verifier, store, clock, cfg.timezone).startup()
    assert verifier.sent == []


def test_startup_no_missed_off_when_not_in_off_period(registry, store, clock, cfg):
    store.set_last_mode("casita-1", "cool")
    clock.set(_in_on_period_now())
    verifier = RecorderVerifier()
    Scheduler(registry, verifier, store, clock, cfg.timezone).startup()
    assert verifier.sent == []


def test_startup_no_missed_off_when_suspended(registry, store, clock, cfg):
    u = unit(registry)
    store.set_last_mode("casita-1", "cool")
    clock.set(_in_off_period_now())
    u.suspend_until(clock.now() + timedelta(hours=1))
    verifier = RecorderVerifier()
    Scheduler(registry, verifier, store, clock, cfg.timezone).startup()
    assert verifier.sent == []


def test_startup_never_backfires_on(registry, store, clock, cfg):
    u = unit(registry)
    # Just after 22:30 PDT on 2026-08-25 -> 04:35 UTC on 2026-08-26, inside
    # the on-period, so no missed off is fired either.
    now = datetime(2026, 8, 26, 4, 35, tzinfo=timezone.utc)
    clock.set(now)
    store.set_last_mode("casita-1", "cool")
    verifier = RecorderVerifier()
    sch = Scheduler(registry, verifier, store, clock, cfg.timezone)

    sch.startup()

    assert verifier.sent == []  # no on ever back-fired, no off fired
    next_on = sch._next[("casita-1", "on")]
    assert next_on > now
    assert next_on == next_occurrence(u.effective_schedule().on_time, now, cfg.timezone)
    assert next_on == datetime(2026, 8, 26, 22, 30, tzinfo=cfg.timezone)


# --------------------------------------------------------------------------
# Manual "off in N minutes" (queued by the web UI after turning a unit on)
# --------------------------------------------------------------------------


def test_arm_off_timer_queues_manual_followup(registry, store, clock, cfg):
    """The AC only accepts a timer while it is already running, so a manual
    timer on an off unit rides on a second frame a few seconds after ON."""
    verifier = RecorderVerifier()
    sch = Scheduler(registry, verifier, store, clock, cfg.timezone)
    sch.startup()
    now = clock.now()

    sch.arm_off_timer("casita-1", 120, delay_s=OFF_TIMER_FOLLOWUP_DELAY_S)

    sch.tick(now + timedelta(seconds=OFF_TIMER_FOLLOWUP_DELAY_S - 1))
    assert verifier.sent == []  # not due yet

    sch.tick(now + timedelta(seconds=OFF_TIMER_FOLLOWUP_DELAY_S + 1))
    assert verifier.sent == [("casita-1", {"mode": "cool", "off_timer_min": 120})]

    sch.tick(now + timedelta(seconds=60))  # consumed: never fires twice
    assert len(verifier.sent) == 1


def test_scheduled_on_overwrites_a_live_manual_timer(registry, store, clock, cfg):
    """Last frame wins: there is deliberately no min() rule. The AC holds one
    timer, so preserving a nap timer would cancel the night instead."""
    u = unit(registry)
    verifier = RecorderVerifier()
    sch = Scheduler(registry, verifier, store, clock, cfg.timezone)
    sch.startup()

    occurrence = sch._next[("casita-1", "on")]
    u.temp = TempReading(25.1, occurrence)
    u.set_off_timer(occurrence + timedelta(minutes=30))

    sch.tick(occurrence)
    sch.tick(occurrence + timedelta(seconds=OFF_TIMER_FOLLOWUP_DELAY_S + 1))

    assert verifier.sent[1] == ("casita-1", {"mode": "cool", "off_timer_min": 510})


def test_startup_missed_off_skipped_when_off_timer_live(registry, store, clock, cfg):
    """A restart in the middle of a manual nap timer must not end the nap:
    the AC is already counting down, and an OFF frame would beep."""
    u = unit(registry)
    store.set_last_mode("casita-1", "cool")
    clock.set(_in_off_period_now())
    u.set_off_timer(clock.now() + timedelta(hours=2))
    verifier = RecorderVerifier()

    Scheduler(registry, verifier, store, clock, cfg.timezone).startup()

    assert verifier.sent == []


def test_startup_missed_off_still_fires_when_off_timer_elapsed(registry, store, clock, cfg):
    u = unit(registry)
    store.set_last_mode("casita-1", "cool")
    clock.set(_in_off_period_now())
    u.set_off_timer(clock.now() - timedelta(minutes=1))
    verifier = RecorderVerifier()

    Scheduler(registry, verifier, store, clock, cfg.timezone).startup()

    assert verifier.sent == [("casita-1", {"mode": "off"})]

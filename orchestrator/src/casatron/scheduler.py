"""Timezone-aware, one-shot scheduler for AC on/off jobs.

Per the spec, the scheduler is NOT a thermostat: conditions (temp gate) are
evaluated once, at trigger time, when an on-check or off-check comes due.
There is no continuous control loop or hysteresis.

Two kinds of one-shot jobs per unit: "on" (fires at schedule.on_time, subject
to the temp gate) and "off" (comes due at schedule.off_time).

Off is silent by design. The AC shuts itself down on its own off timer, which
the scheduler arms a few seconds after the ON command (the AC rejects a timer
while it is off, so the timer cannot ride on the ON frame itself). Nothing is
transmitted at off_time: an OFF frame to an already-off Samsung unit still
beeps, which can wake whoever is asleep in the room. There is no
30s resend any more for the same reason.

While a wake plan is armed (see casatron.wake) the scheduler sends nothing to
that unit: no on-job, no follow-up timer, no startup missed-off. The AC is
running its own timers precisely so that nothing is transmitted overnight.

On startup, a missed "off" is back-fired (one OFF frame) if the service was
down when it should have fired and the unit's last known mode was not off; a
missed "on" is never back-fired (spec: don't blast the AC on just because the
service happened to restart during what would have been an on-window).
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from casatron.config import (
    OFF_TIMER_FOLLOWUP_DELAY_S,
    OFF_TIMER_STEP_MIN,
    ScheduleConfig,
)
from casatron.registry import TEMP_MAX_AGE, Registry, Unit  # noqa: F401 (re-export)
from casatron.store import Store

logger = logging.getLogger(__name__)


class Verifier(Protocol):
    """Duck-typed dependency; casatron.verify is written in parallel."""

    def send(self, unit: Unit, payload: dict) -> None: ...
    def tick(self, now: datetime) -> None: ...


class ClockLike(Protocol):
    def now(self) -> datetime: ...
    def sleep(self, seconds: float) -> None: ...


@dataclass(frozen=True)
class Decision:
    action: str  # "fired" | "skipped" | "failed"
    reason: str  # human-readable inputs for the log line
    payload: dict | None = None


def _gate_repr(gate) -> str:
    return f"{gate.above_c}" if gate.enabled else "disabled"


def _temp_repr(unit: Unit) -> str:
    reading = unit.source_temp()
    value = f"{reading.value_c}" if reading is not None else "none"
    return f"{value} ({unit.temp_source()})"


def evaluate_on(unit: Unit, now: datetime) -> Decision:
    """Evaluate whether the on-schedule should fire for `unit` at `now`."""
    susp = unit.suspension(now)
    if susp is not None:
        return Decision("skipped", f"suspended until {susp.isoformat()}")

    sched = unit.effective_schedule()
    if not sched.enabled:
        return Decision("skipped", "schedule disabled")

    plan = unit.wake_plan(now)
    if plan is not None:
        # The AC is running its own on/off timers so that nothing is sent
        # overnight; an ON frame now would chime and replace them.
        return Decision("skipped", f"wake plan armed until {plan.off_at.isoformat()}")

    gate = sched.temp_gate
    if gate.enabled:
        source = unit.temp_source()
        reading = unit.source_temp()
        if reading is None:
            if unit.source_reading() is not None:
                # A Zigbee reading only replayed from the broker, or from a
                # sensor Z2M reports offline: its real age is unknown.
                return Decision("failed", f"temp stale: not live ({source})")
            return Decision("failed", f"no temperature reading ({source})")
        age = now - reading.at
        if age > unit.temp_max_age():
            minutes = int(age.total_seconds() // 60)
            return Decision("failed", f"temp stale {minutes}m ({source})")
        temp = reading.value_c
        if sched.mode == "cool" and temp <= gate.above_c:
            return Decision("skipped", f"temp {temp} ({source}) <= gate {gate.above_c}")
        if sched.mode == "heat" and temp >= gate.above_c:
            return Decision("skipped", f"temp {temp} ({source}) >= gate {gate.above_c}")

    reason = f"temp {_temp_repr(unit)} gate {_gate_repr(gate)} mode {sched.mode}"
    payload = {"mode": sched.mode, "target_c": sched.setpoint_c, "fan": sched.fan}
    return Decision("fired", reason, payload)


def evaluate_off(unit: Unit, now: datetime) -> Decision:
    """Evaluate the off-schedule for `unit` at `now` -- for the log only.

    Nothing is transmitted at off_time (see module docstring): a "fired" here
    means the unit is expected to be shutting itself down on the timer armed
    at on-time. It carries no payload.
    """
    susp = unit.suspension(now)
    if susp is not None:
        return Decision("skipped", f"suspended until {susp.isoformat()}")

    sched = unit.effective_schedule()
    if not sched.enabled:
        return Decision("skipped", "schedule disabled")

    return Decision("fired", "unit shuts itself down on its off timer; nothing sent")


def next_occurrence(t: dtime, now: datetime, tz: ZoneInfo) -> datetime:
    """Next wall-clock occurrence of time `t` in `tz`, strictly after `now`.

    DST note: a nonexistent spring-forward wall time (e.g. 02:30 on the
    "spring forward" day) resolves via zoneinfo's default fold=0 behavior.
    That is an acceptable edge case for a schedule time like 22:30/07:00
    that will essentially never land inside a spring-forward gap.
    """
    local = now.astimezone(tz)
    candidate = datetime.combine(local.date(), t, tzinfo=tz)
    if candidate <= now:
        candidate = datetime.combine(local.date() + timedelta(days=1), t, tzinfo=tz)
    return candidate


def off_timer_minutes(sched: ScheduleConfig, now: datetime, tz: ZoneInfo) -> int:
    """Minutes from `now` until the next off_time, rounded to the nearest
    10 minutes.

    The AC floors its timer to 10-minute steps, so a value like 509 (an ON
    that fired one tick late) would shut the unit down ten minutes early.
    Rounding to nearest keeps a late-by-seconds fire on the intended time.
    """
    seconds = (next_occurrence(sched.off_time, now, tz) - now).total_seconds()
    step = OFF_TIMER_STEP_MIN * 60
    return int(round(seconds / step)) * OFF_TIMER_STEP_MIN


def in_off_period(sched: ScheduleConfig, now: datetime, tz: ZoneInfo) -> bool:
    """True if `now`'s local time falls in [off_time, on_time), handling wrap.

    off_time < on_time (e.g. off 07:00 / on 22:30): off period is the same-day
    span [07:00, 22:30) -- the AC runs overnight, off during the day.
    off_time > on_time (e.g. off 23:00 / on 07:00): off period wraps midnight.
    """
    local_t = now.astimezone(tz).time()
    off_t, on_t = sched.off_time, sched.on_time
    if off_t < on_t:
        return off_t <= local_t < on_t
    if off_t > on_t:
        return local_t >= off_t or local_t < on_t
    return False


_Kind = str  # "on" | "off"


class Scheduler(threading.Thread):
    def __init__(
        self,
        registry: Registry,
        verifier: Verifier,
        store: Store,
        clock: ClockLike,
        tz: ZoneInfo,
    ) -> None:
        super().__init__(daemon=True, name="scheduler")
        self.registry = registry
        self.verifier = verifier
        self.store = store
        self.clock = clock
        self.tz = tz
        self._next: dict[tuple[str, _Kind], datetime] = {}
        # (when, unit_id, minutes); minutes None == compute from the schedule.
        self._followups: list[tuple[datetime, str, int | None]] = []
        self._lock = threading.Lock()
        self._stop_event = threading.Event()

    # -- lifecycle -----------------------------------------------------

    def startup(self) -> None:
        """Apply the missed-off rule for every unit, then arm next occurrences."""
        now = self.clock.now()
        with self._lock:
            for unit in self.registry.units:
                self._startup_unit_locked(unit, now)
            for unit in self.registry.units:
                self._recompute_next_locked(unit, now)

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        self.startup()
        while not self._stop_event.is_set():
            self.tick(self.clock.now())
            self.clock.sleep(1.0)

    # -- public API ------------------------------------------------------

    def reset_unit(self, unit_id: str) -> None:
        """Recompute one unit's next occurrences (e.g. after a schedule edit)."""
        with self._lock:
            unit = self.registry.get(unit_id)
            self._recompute_next_locked(unit, self.clock.now())

    def arm_off_timer(self, unit_id: str, minutes: int, delay_s: float) -> None:
        """Queue a manual "off in `minutes`" frame `delay_s` from now.

        Used by the web UI when it turns an off unit on: the AC only accepts a
        timer while it is already running, so the timer cannot ride on the ON
        frame itself.
        """
        with self._lock:
            self._followups.append(
                (self.clock.now() + timedelta(seconds=delay_s), unit_id, minutes)
            )

    def tick(self, now: datetime) -> None:
        with self._lock:
            due = [key for key, when in self._next.items() if now >= when]
            for unit_id, kind in due:
                unit = self.registry.get(unit_id)
                if kind == "on":
                    decision = evaluate_on(unit, now)
                    self._log_decision("on-check", unit_id, decision)
                    if decision.action == "fired":
                        self.verifier.send(unit, decision.payload)
                        self._followups.append(
                            (now + timedelta(seconds=OFF_TIMER_FOLLOWUP_DELAY_S), unit_id, None)
                        )
                else:
                    # Silent: the AC is on its own timer. Log only.
                    decision = evaluate_off(unit, now)
                    self._log_decision("off-check", unit_id, decision)
                # Recompute so this occurrence never fires twice, and the
                # unit is armed for its next occurrence (tomorrow).
                self._recompute_next_locked(unit, now)

            remaining: list[tuple[datetime, str, int | None]] = []
            for when, unit_id, minutes in self._followups:
                if now >= when:
                    self._arm_off_timer_locked(self.registry.get(unit_id), now, minutes)
                else:
                    remaining.append((when, unit_id, minutes))
            self._followups = remaining

        # Outside the lock: the scheduler tick is what drives command
        # verification timeouts service-wide.
        self.verifier.tick(now)

    # -- internals (assume self._lock held) -------------------------------

    def _startup_unit_locked(self, unit: Unit, now: datetime) -> None:
        sched = unit.effective_schedule()
        susp = unit.suspension(now)
        last_mode = self.store.get_last_mode(unit.id)

        if not sched.enabled:
            logger.info("startup unit=%s -> SKIPPED (schedule disabled)", unit.id)
            return
        if susp is not None:
            logger.info(
                "startup unit=%s -> SKIPPED (suspended until %s)", unit.id, susp.isoformat()
            )
            return
        if not in_off_period(sched, now, self.tz):
            logger.info("startup unit=%s -> SKIPPED (not in off period)", unit.id)
            return
        if last_mode in (None, "off"):
            logger.info(
                "startup unit=%s -> SKIPPED (last mode was %s)", unit.id, last_mode
            )
            return
        plan = unit.wake_plan(now)
        if plan is not None:
            # Running (or about to run) on its own wake-plan timers; an OFF
            # here would chime, most likely while the owner is asleep.
            logger.info(
                "startup unit=%s -> SKIPPED (wake plan armed until %s)",
                unit.id, plan.off_at.isoformat(),
            )
            return
        armed = unit.off_timer(now)
        if armed is not None:
            # The AC is already counting down on a manual timer; an OFF frame
            # here would beep and end the nap early (design ruling A1).
            logger.info(
                "startup unit=%s -> SKIPPED (manual off timer armed until %s)",
                unit.id, armed.isoformat(),
            )
            return

        logger.info(
            "startup unit=%s -> FIRED missed off (last mode was %s)", unit.id, last_mode
        )
        self._fire_off_locked(unit, now)

    def _fire_off_locked(self, unit: Unit, now: datetime) -> None:
        """Send one OFF frame now (startup missed-off only)."""
        self.verifier.send(unit, {"mode": "off"})

    def _arm_off_timer_locked(
        self, unit: Unit, now: datetime, minutes: int | None = None
    ) -> None:
        """Second frame after ON: same mode plus the AC's off timer, so the
        unit shuts itself down with no further transmission.

        `minutes` is the explicit duration of a manual "off in N minutes";
        None means compute the gap to the schedule's own off_time.
        """
        sched = unit.effective_schedule()
        if minutes is None:
            plan = unit.wake_plan(now)
            if plan is not None:
                logger.info(
                    "off-timer unit=%s -> SKIPPED (wake plan armed until %s)",
                    unit.id, plan.off_at.isoformat(),
                )
                return
            minutes = off_timer_minutes(sched, now, self.tz)
        logger.info(
            "off-timer unit=%s -> ARMED %d min (unit will shut itself down at %s)",
            unit.id, minutes, (now + timedelta(minutes=minutes)).isoformat(),
        )
        self.verifier.send(unit, {"mode": sched.mode, "off_timer_min": minutes})

    def _recompute_next_locked(self, unit: Unit, now: datetime) -> None:
        sched = unit.effective_schedule()
        self._next[(unit.id, "on")] = next_occurrence(sched.on_time, now, self.tz)
        self._next[(unit.id, "off")] = next_occurrence(sched.off_time, now, self.tz)

    @staticmethod
    def _log_decision(label: str, unit_id: str, decision: Decision) -> None:
        level = logging.WARNING if decision.action == "failed" else logging.INFO
        logger.log(
            level, "%s unit=%s -> %s (%s)", label, unit_id, decision.action.upper(), decision.reason
        )

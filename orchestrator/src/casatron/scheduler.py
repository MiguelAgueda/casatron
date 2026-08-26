"""Timezone-aware, one-shot scheduler for AC on/off jobs.

Per the spec, the scheduler is NOT a thermostat: conditions (temp gate) are
evaluated once, at trigger time, when an on-check or off-check comes due.
There is no continuous control loop or hysteresis.

Two kinds of one-shot jobs per unit: "on" (fires at schedule.on_time, subject
to the temp gate) and "off" (fires at schedule.off_time, unconditional, sent
twice 30s apart as cheap insurance against a missed IR shot). On startup, a
missed "off" is back-fired if the service was down when it should have fired;
a missed "on" is never back-fired (spec: don't blast the AC on just because
the service happened to restart during what would have been an on-window).
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from casatron.config import ScheduleConfig
from casatron.registry import Registry, Unit
from casatron.store import Store

logger = logging.getLogger(__name__)

TEMP_MAX_AGE = timedelta(minutes=10)
OFF_RESEND_DELAY_S = 30.0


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
    return f"{unit.temp.value_c}" if unit.temp is not None else "none"


def evaluate_on(unit: Unit, now: datetime) -> Decision:
    """Evaluate whether the on-schedule should fire for `unit` at `now`."""
    susp = unit.suspension(now)
    if susp is not None:
        return Decision("skipped", f"suspended until {susp.isoformat()}")

    sched = unit.effective_schedule()
    if not sched.enabled:
        return Decision("skipped", "schedule disabled")

    gate = sched.temp_gate
    if gate.enabled:
        if unit.temp is None:
            return Decision("failed", "no temperature reading")
        age = now - unit.temp.at
        if age > TEMP_MAX_AGE:
            minutes = int(age.total_seconds() // 60)
            return Decision("failed", f"temp stale {minutes}m")
        temp = unit.temp.value_c
        if sched.mode == "cool" and temp <= gate.above_c:
            return Decision("skipped", f"temp {temp} <= gate {gate.above_c}")
        if sched.mode == "heat" and temp >= gate.above_c:
            return Decision("skipped", f"temp {temp} >= gate {gate.above_c}")

    reason = f"temp {_temp_repr(unit)} gate {_gate_repr(gate)} mode {sched.mode}"
    payload = {"mode": sched.mode, "target_c": sched.setpoint_c, "fan": sched.fan}
    return Decision("fired", reason, payload)


def evaluate_off(unit: Unit, now: datetime) -> Decision:
    """Evaluate whether the off-schedule should fire for `unit` at `now`.

    Off is unconditional (no temp gate): AC commands are absolute state, so
    sending OFF is always safe, even to an already-off unit.
    """
    susp = unit.suspension(now)
    if susp is not None:
        return Decision("skipped", f"suspended until {susp.isoformat()}")

    sched = unit.effective_schedule()
    if not sched.enabled:
        return Decision("skipped", "schedule disabled")

    return Decision("fired", "unconditional off", {"mode": "off"})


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
        self._followups: list[tuple[datetime, str]] = []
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
                else:
                    decision = evaluate_off(unit, now)
                    self._log_decision("off-check", unit_id, decision)
                    if decision.action == "fired":
                        self._fire_off_locked(unit, now)
                # Recompute so this occurrence never fires twice, and the
                # unit is armed for its next occurrence (tomorrow).
                self._recompute_next_locked(unit, now)

            remaining: list[tuple[datetime, str]] = []
            for when, unit_id in self._followups:
                if now >= when:
                    unit = self.registry.get(unit_id)
                    self.verifier.send(unit, {"mode": "off"})
                else:
                    remaining.append((when, unit_id))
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

        logger.info(
            "startup unit=%s -> FIRED missed off (last mode was %s)", unit.id, last_mode
        )
        self._fire_off_locked(unit, now)

    def _fire_off_locked(self, unit: Unit, now: datetime) -> None:
        """Send OFF now and queue the 30s-later resend (cheap insurance)."""
        self.verifier.send(unit, {"mode": "off"})
        self._followups.append((now + timedelta(seconds=OFF_RESEND_DELAY_S), unit.id))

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

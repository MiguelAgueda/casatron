"""Command verification: publish an atomic AC set, then confirm every field lands
on its state topic within a timeout; retry the publish once; give up and flag the
unit unconfirmed (spec section 4, "Command verification").

``Verifier.send`` is the single entry point for every AC command in the system —
both the scheduler and the web UI call it. Nothing else is allowed to publish an
atomic set directly, because this is where the confirm/retry bookkeeping (and the
"already in commanded state" pruning that makes a redundant off-resend a no-op)
lives.
"""
from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable

from casatron.clock import Clock
from casatron.registry import Registry, Unit

logger = logging.getLogger(__name__)

CONFIRM_TIMEOUT = timedelta(seconds=10)
TARGET_C_TOLERANCE = 0.25

# Payload fields the node acts on but never reports on a state topic. They
# are published as-is and never awaited: awaiting one would time out and the
# retry would re-transmit (another IR blast, another beep) for nothing.
UNVERIFIABLE_FIELDS = {"off_timer_min", "on_timer_min", "wake_mode"}

# The climate state every published command carries in full, in this order.
# Casatron owns it (persisted per unit); the node never fills in a field from
# its own memory, so a frame can only ever contain what Casatron decided.
DESIRED_FIELDS = ("mode", "target_c", "fan", "swing")

# Performs the actual atomic-set MQTT publish for `unit` with the given payload.
PublishFn = Callable[[Unit, dict], None]


def whole_c(value) -> float:
    """Snap a setpoint to the AC's whole-°C resolution, half away from zero.

    Mirrors the firmware's std::lround (samsung_aqv.cpp), so what Casatron
    records and awaits is exactly what goes out on IR. Python's round() is
    half-to-even (26.5 -> 26) and would disagree with the firmware (-> 27).
    """
    return float(math.floor(float(value) + 0.5))


def _matches(field_name: str, expected: str, actual: str) -> bool:
    """Compare a state-topic value against the expected command value.

    target_c compares numerically within TARGET_C_TOLERANCE (state arrives as a
    string like "22.0"); an unparseable value is simply "no match", never a crash.
    Everything else compares as plain strings.
    """
    if field_name == "target_c":
        try:
            return abs(float(expected) - float(actual)) <= TARGET_C_TOLERANCE
        except ValueError:
            return False
    return expected == actual


@dataclass
class _Pending:
    unit_id: str
    payload: dict
    awaiting: dict[str, str]
    deadline: datetime | None
    attempt: int = 1


class Verifier:
    def __init__(self, registry: Registry, publish_fn: PublishFn, clock: Clock) -> None:
        self._registry = registry
        self._publish_fn = publish_fn
        self._clock = clock
        self._lock = threading.Lock()
        self._pending: dict[str, _Pending] = {}

    def send(self, unit: Unit, payload: dict) -> None:
        """Publish an atomic set and start (or replace) confirmation tracking.

        `payload` may be partial (e.g. {"fan": "high"}); it is merged over the
        unit's persisted desired state so the published command always
        carries every DESIRED_FIELDS entry, plus any unverifiable extras.
        """
        # Read before anything below touches the unit: whether this frame
        # changes the AC's power decides what happens to an armed wake plan.
        was_off = unit.state.get("mode") in (None, "off")
        payload = self._full_state(unit, payload)
        if payload.get("target_c") is not None:
            payload["target_c"] = whole_c(payload["target_c"])
        unit.set_desired_state({k: payload[k] for k in DESIRED_FIELDS})
        unit.last_commanded = dict(payload)
        if "mode" in payload:
            unit.persist_last_mode(payload["mode"])
        self._record_timers(unit, payload, was_off)

        awaiting: dict[str, str] = {}
        for name, expected in payload.items():
            if name in UNVERIFIABLE_FIELDS:
                continue
            expected_str = str(expected)
            current = unit.state.get(name)
            if current is None or not _matches(name, expected_str, str(current)):
                awaiting[name] = expected_str

        if not awaiting:
            # Already in the commanded state per our confirmed mirror. Still
            # publish (an absolute-state IR resend is deliberate — spec
            # invariant 4) but there is nothing left to wait for.
            with self._lock:
                self._pending.pop(unit.id, None)
            unit.unconfirmed = False
            logger.info(
                "unit=%s already in commanded state %s; resending as a no-op confirm",
                unit.id, payload,
            )
        else:
            pending = _Pending(
                unit_id=unit.id,
                payload=payload,
                awaiting=awaiting,
                deadline=self._clock.now() + CONFIRM_TIMEOUT,
            )
            # Register before publishing so we can't race a fast echo.
            with self._lock:
                self._pending[unit.id] = pending
            logger.info(
                "unit=%s sent %s, awaiting confirmation of %s",
                unit.id, payload, sorted(awaiting),
            )

        self._publish_fn(unit, payload)

    def _full_state(self, unit: Unit, payload: dict) -> dict:
        """Merge a possibly partial command over Casatron's desired state.

        Seeding order when a field has never been recorded: the node's
        confirmed mirror (the last thing it transmitted, the best available
        guess on a fresh store), then the unit's configured schedule settings
        with swing off. After the first send, Casatron's record wins forever.
        """
        desired = unit.desired_state()
        sched = unit.cfg.schedule
        defaults = {
            "mode": sched.mode, "target_c": sched.setpoint_c, "fan": sched.fan, "swing": "off",
        }
        full: dict = {}
        for field in DESIRED_FIELDS:
            if field in payload:
                full[field] = payload[field]
            elif field in desired:
                full[field] = desired[field]
            elif unit.state.get(field) is not None:
                full[field] = unit.state[field]
            else:
                full[field] = defaults[field]
        for name, value in payload.items():
            if name not in DESIRED_FIELDS:
                full[name] = value
        return full

    def _record_timers(self, unit: Unit, payload: dict, was_off: bool) -> None:
        """Mirror the AC's timers into persistent state, like last_mode.

        The AC never reports its timers back, so the record is whatever we
        last commanded. Every arming path (the nightly schedule, a manual "off
        in N minutes", a wake plan) funnels through send(), so each produces a
        row. A short frame (fan, target) carries no timer field and leaves the
        records alone: the AC keeps counting down.

        A wake plan (on_timer_min on an OFF frame) is its own record; the
        off_timers row stays for "running, off at ...". Any other frame that
        carries timer fields, or changes power, replaces the AC's timers, so
        it ends the plan: an OFF goes out as the extended frame with zero
        timers (the AC's cancel shape), and an ON before the start time means
        the owner took over.
        """
        now = self._clock.now()
        on_min = payload.get("on_timer_min")
        if on_min:
            off_min = payload.get("off_timer_min") or on_min
            unit.set_wake_plan(now + timedelta(minutes=on_min), now + timedelta(minutes=off_min))
            unit.clear_off_timer()
            return

        mode = payload.get("mode")
        if mode == "off" or "off_timer_min" in payload or (mode is not None and was_off):
            unit.clear_wake_plan()
        minutes = payload.get("off_timer_min")
        if minutes:
            unit.set_off_timer(now + timedelta(minutes=minutes))
        elif minutes == 0 or mode == "off":
            unit.clear_off_timer()

    def is_awaiting(self, unit_id: str) -> bool:
        """True while a command is inside the confirm/retry window.

        This is the only correct definition of "sending" for the UI. Comparing
        last_commanded against the state mirror is not: the AC turning itself
        off on its own timer (or the node's dead-man's switch) changes the
        mirror without any command, and that comparison would then read as a
        command in flight forever. Once the verifier has given up
        (deadline=None) the unit is flagged unconfirmed instead.
        """
        with self._lock:
            pending = self._pending.get(unit_id)
            return pending is not None and pending.deadline is not None

    def on_state(self, unit_id: str, field: str, value: str) -> None:
        """Handle an incoming state-topic value for one field of one unit."""
        with self._lock:
            pending = self._pending.get(unit_id)
            if pending is None or field not in pending.awaiting:
                return
            if not _matches(field, pending.awaiting[field], value):
                return
            del pending.awaiting[field]
            if pending.awaiting:
                return
            del self._pending[unit_id]
            attempt = pending.attempt
            payload = pending.payload

        unit = self._registry.get(unit_id)
        unit.unconfirmed = False
        logger.info(
            "unit=%s confirmed on attempt %d: %s", unit_id, attempt, payload,
        )

    def tick(self, now: datetime) -> None:
        """Retry or give up on any pending command past its deadline."""
        with self._lock:
            due = [
                p for p in self._pending.values()
                if p.deadline is not None and now >= p.deadline
            ]
        for pending in due:
            self._handle_expired(pending, now)

    def _handle_expired(self, pending: _Pending, now: datetime) -> None:
        unit = self._registry.get(pending.unit_id)
        with self._lock:
            current = self._pending.get(pending.unit_id)
            # Guard against a concurrent on_state()/send() having already
            # resolved or replaced this pending entry.
            if current is not pending or pending.deadline is None or now < pending.deadline:
                return
            missing = sorted(pending.awaiting)
            retry = pending.attempt == 1
            if retry:
                pending.attempt = 2
                pending.deadline = now + CONFIRM_TIMEOUT
            else:
                # Keep the pending (with awaiting intact) so a late matching
                # state can still clear unconfirmed via on_state(), but never
                # schedule another retry: deadline=None is terminal.
                pending.deadline = None

        if retry:
            logger.info(
                "unit=%s not confirmed within %ss, retrying missing fields %s (attempt %d)",
                pending.unit_id, CONFIRM_TIMEOUT.total_seconds(), missing, pending.attempt,
            )
            self._publish_fn(unit, pending.payload)
        else:
            logger.warning(
                "unit=%s UNCONFIRMED after retry, missing fields %s", pending.unit_id, missing,
            )
            unit.unconfirmed = True

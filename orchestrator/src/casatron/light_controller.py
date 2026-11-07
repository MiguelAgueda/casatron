"""The light-group brain: evening turn-on, the glide, manual overrides, resume.

Two modes per group, persisted on the LightGroup:

- schedule: Casatron turns the group on at the evening's on_at and glides it
  along the ladder (white -> orange) until end_time, then holds at soft.
- manual: Casatron leaves the lights alone. Entered by any remote button but
  the Hue button, any UI light command, or an on/off change Casatron did not
  command ("external").

Hard rules (spec section 4):
- The schedule never turns the lights off on its own. OFF is only published
  for a UI Off or a "back to schedule" between sunrise and turn-on.
- The schedule never fights a manual override: the glide only runs in
  schedule mode, and every manual action switches the mode first.
- A missed turn-on is never fired after end_time (evening.turn_on_due).
- Every payload comes from ladder.on_payload() or ladder.OFF_PAYLOAD.

Unlike the AC scheduler this is a small continuous loop (deliberate exception
to README invariant 3): while in control with the lights on, it publishes the
ladder state every GLIDE_INTERVAL_S with an equal Zigbee transition.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

from casatron.config import LadderConfig, LightScheduleConfig, Location
from casatron.evening import Evening, evening_for, target_at, turn_on_due
from casatron.ladder import (
    OFF_PAYLOAD,
    LadderPoint,
    on_payload,
    point_at,
    step_down,
    step_position,
    step_up,
)
from casatron.lights import LightGroup, LightRegistry

logger = logging.getLogger(__name__)

GLIDE_INTERVAL_S = 120
STEP_TRANSITION_S = 0.4
RESUME_TRANSITION_S = 2.0
STARTUP_SETTLE_S = 5.0

# Semantic remote actions on_remote accepts; mqtt.REMOTE_ACTIONS maps Z2M names onto these.
SEMANTIC_ACTIONS = {"power", "up", "down", "resume"}


class ClockLike(Protocol):
    def now(self) -> datetime: ...
    def sleep(self, seconds: float) -> None: ...


Publish = Callable[[LightGroup, dict], None]


class LightController(threading.Thread):
    def __init__(
        self,
        registry: LightRegistry,
        publish: Publish,
        clock: ClockLike,
        tz: ZoneInfo,
        location: Location,
    ) -> None:
        super().__init__(daemon=True, name="light-controller")
        self.registry = registry
        self._publish_fn = publish
        self.clock = clock
        self.tz = tz
        self.location = location
        # In memory only: a restart re-publishes once, which heals anything.
        self._last_glide: dict[str, datetime] = {}
        self._last_point: dict[str, LadderPoint | None] = {}
        self._evenings: dict[str, tuple[LightScheduleConfig, Evening]] = {}
        # Groups whose real on/off state we know since start: reported by Z2M
        # or commanded by us. Persisted last_on alone is not trusted for the
        # glide: the owner may have switched off via the direct-bound remote
        # while we were down, and retained state may never arrive.
        self._state_seen: set[str] = set()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()

    # -- lifecycle -----------------------------------------------------

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        # Let retained Z2M group state arrive (on_group_state) before the
        # first tick, so a restart sees lights the owner turned off.
        self.clock.sleep(STARTUP_SETTLE_S)
        while not self._stop_event.is_set():
            try:
                self.tick(self.clock.now())
            except Exception:
                logger.exception("light controller tick failed")
            self.clock.sleep(1.0)

    # -- public API ------------------------------------------------------

    def tick(self, now: datetime) -> None:
        now = now.astimezone(timezone.utc)
        with self._lock:
            for g in self.registry.groups:
                self._tick_group_locked(g, now)

    def on_remote(self, group_id: str, action: str, now: datetime) -> None:
        now = now.astimezone(timezone.utc)
        with self._lock:
            g = self.registry.get(group_id)
            if action not in SEMANTIC_ACTIONS:
                logger.warning("%s: ignoring unknown remote action %r", g.id, action)
                return
            if action == "power":
                # The Zigbee binding already toggled the lights.
                self._enter_manual_locked(g, "remote", now)
            elif action == "up":
                self._step_locked(g, +1, "remote", now)
            elif action == "down":
                self._step_locked(g, -1, "remote", now)
            else:
                self._resume_locked(g, now, "remote")

    def on_group_state(self, group_id: str, on: bool, now: datetime) -> None:
        now = now.astimezone(timezone.utc)
        with self._lock:
            g = self.registry.get(group_id)
            self._state_seen.add(g.id)
            if g.mode == "schedule" and on != g.last_on:
                self._enter_manual_locked(g, "external", now)
            g.set_runtime(last_on=on)

    def on_light_state(self, group_id: str, light: str, on: bool, now: datetime) -> None:
        """Per-light state report; Task 5 fills this in."""

    def command(self, group_id: str, now: datetime, *, step: int | None = None,
                delta: int | None = None, state: str | None = None) -> None:
        """UI light command (source "ui"). Exactly one of step/delta/state."""
        if sum(x is not None for x in (step, delta, state)) != 1:
            raise ValueError("exactly one of step, delta, state is required")
        now = now.astimezone(timezone.utc)
        with self._lock:
            g = self.registry.get(group_id)
            ladder = g.effective_ladder()
            if step is not None:
                if not 1 <= step <= ladder.steps:
                    raise ValueError(f"step must be 1..{ladder.steps}, got {step}")
                self._enter_manual_locked(g, "ui", now)
                self._publish_on_locked(g, step_position(step, ladder.steps),
                                        STEP_TRANSITION_S)
            elif delta is not None:
                if delta not in (1, -1):
                    raise ValueError(f"delta must be 1 or -1, got {delta}")
                self._step_locked(g, delta, "ui", now)
            elif state == "off":
                self._enter_manual_locked(g, "ui", now)
                self._publish_off_locked(g)
            elif state == "on":
                self._enter_manual_locked(g, "ui", now)
                self._publish_on_locked(g, g.last_position, STEP_TRANSITION_S)
            else:
                raise ValueError(f"state must be 'on' or 'off', got {state!r}")

    def resume(self, group_id: str, now: datetime) -> None:
        """Back to schedule: apply what the schedule says for right now."""
        now = now.astimezone(timezone.utc)
        with self._lock:
            self._resume_locked(self.registry.get(group_id), now, "ui")

    def reapply(self, group_id: str, now: datetime) -> None:
        """After a ladder/schedule edit, show the new target immediately."""
        now = now.astimezone(timezone.utc)
        with self._lock:
            g = self.registry.get(group_id)
            if g.mode != "schedule" or not g.last_on or not self._in_control(g, now):
                return
            target = target_at(self._evening(g, now), now)
            if not target.on:
                return  # never off on our own
            logger.info("%s: reapply at position %.3f", g.id, target.position)
            self._publish_on_locked(g, target.position, RESUME_TRANSITION_S)
            self._last_glide[g.id] = now

    # -- internals (caller holds the lock) --------------------------------

    def _evening(self, g: LightGroup, now: datetime) -> Evening:
        """evening_for, cached per group until next sunrise or a schedule edit."""
        sched = g.effective_schedule()
        cached = self._evenings.get(g.id)
        if cached is not None:
            c_sched, ev = cached
            if c_sched == sched and ev.sunrise <= now < ev.next_sunrise:
                return ev
        ev = evening_for(now, self.location, sched, self.tz)
        self._evenings[g.id] = (sched, ev)
        return ev

    def _in_control(self, g: LightGroup, now: datetime) -> bool:
        return g.effective_schedule().enabled and g.suspension(now) is None

    def _tick_group_locked(self, g: LightGroup, now: datetime) -> None:
        ev = self._evening(g, now)
        if not self._in_control(g, now):
            return
        if turn_on_due(ev, now, g.last_turn_on_day):
            since = g.manual_since
            if g.mode == "manual" and since is not None and since >= ev.on_at:
                # A late turn-on (we were down or paused at on_at) must not
                # override what the owner already did this evening.
                logger.info("%s: skipping late turn-on; manual (%s) since %s",
                            g.id, g.manual_source, since.isoformat())
                g.set_runtime(last_turn_on_day=ev.day)
                return
            target = target_at(ev, now)
            if not target.on:
                return
            position = target.position
            if g.mode != "schedule":
                logger.info("%s: mode manual -> schedule (turn-on)", g.id)
            g.set_runtime(mode="schedule", manual_since=None, manual_source=None)
            logger.info("%s: evening turn-on at position %.3f", g.id, position)
            self._publish_on_locked(g, position, RESUME_TRANSITION_S)
            g.set_runtime(last_turn_on_day=ev.day)
            self._last_glide[g.id] = now
            return
        if g.mode != "schedule" or not g.last_on or g.id not in self._state_seen:
            return
        if not target_at(ev, now).on:
            return
        last = self._last_glide.get(g.id)
        if last is not None and now - last < timedelta(seconds=GLIDE_INTERVAL_S):
            return
        self._last_glide[g.id] = now
        ahead = target_at(ev, now + timedelta(seconds=GLIDE_INTERVAL_S))
        # Just before sunrise the look-ahead is "off"; hold where we are.
        position = ahead.position if ahead.on else target_at(ev, now).position
        ladder = g.effective_ladder()
        if point_at(ladder, position) == self._last_point.get(g.id):
            return  # steady hold after end_time
        logger.debug("%s: glide to position %.3f", g.id, position)
        self._publish_on_locked(g, position, GLIDE_INTERVAL_S, ladder)

    def _step_locked(self, g: LightGroup, direction: int, source: str,
                     now: datetime) -> None:
        self._enter_manual_locked(g, source, now)
        ladder = g.effective_ladder()
        p = g.last_position
        if g.last_on:
            p = step_up(p, ladder.steps) if direction > 0 else step_down(p, ladder.steps)
        # When off: come back as they were, without taking a step.
        self._publish_on_locked(g, p, STEP_TRANSITION_S, ladder)

    def _resume_locked(self, g: LightGroup, now: datetime, source: str) -> None:
        logger.info("%s: back to schedule (%s, was %s)", g.id, source, g.mode)
        g.set_runtime(mode="schedule", manual_since=None, manual_source=None)
        if not self._in_control(g, now):
            logger.info("%s: schedule disabled or paused; lights unchanged", g.id)
            return
        ev = self._evening(g, now)
        target = target_at(ev, now)
        if not target.on:
            self._publish_off_locked(g)
            return
        self._publish_on_locked(g, target.position, RESUME_TRANSITION_S)
        self._last_glide[g.id] = now
        if now >= ev.on_at:
            g.set_runtime(last_turn_on_day=ev.day)

    def _enter_manual_locked(self, g: LightGroup, source: str, now: datetime) -> None:
        if g.mode != "manual" or g.manual_source != source:
            logger.info("%s: mode %s -> manual (%s)", g.id, g.mode, source)
        g.set_runtime(mode="manual", manual_since=now, manual_source=source)

    def _publish_on_locked(self, g: LightGroup, position: float, transition_s: float,
                           ladder: LadderConfig | None = None) -> None:
        ladder = ladder or g.effective_ladder()
        self._publish_fn(g, on_payload(ladder, position, transition_s))
        self._last_point[g.id] = point_at(ladder, position)
        self._state_seen.add(g.id)
        g.set_runtime(last_on=True, last_position=position)

    def _publish_off_locked(self, g: LightGroup) -> None:
        self._publish_fn(g, dict(OFF_PAYLOAD))
        self._last_point[g.id] = None
        self._state_seen.add(g.id)
        g.set_runtime(last_on=False)

"""The light-group brain: evening turn-on, the glide, manual overrides, resume,
per-light colors and the pattern runner.

Two modes per group, persisted on the LightGroup:

- schedule: Casatron turns the group on at the evening's on_at and glides it
  along the ladder (white -> orange) until end_time, then holds at soft.
- manual: Casatron leaves the lights alone. Entered by any remote button but
  the Hue button, any UI light command, any per-light command or color pick,
  starting a pattern (source "pattern"), or an on/off change Casatron did not
  command ("external").

The remote's power button (spec 5.3) depends on the group's remote_power:
with "binding" the remote's Zigbee binding toggles the lights and the press
only means "go manual"; with "pi" Casatron toggles them itself (any light on:
stop the pattern and turn all off; else {"state": "ON"} to all), debounced by
POWER_DEBOUNCE_S. Either way the mode goes manual (source "remote").

A pattern (living room colors spec 5.2) is a kind of manual: while
`LightGroup.pattern` is set, each tick publishes a frame every
pattern.interval seconds to the lights that are on, one unicast each.
Gradient lights get the frame's gradient, the others its color. An effect
pattern (Hue effects spec 3.3) sends each light that is on its Hue effect
once (or the fallback color, if config says the light cannot run it), and
{"effect": "stop_hue_effect"} when it stops. The group's pattern dimmer
(set_pattern_brightness, 1..100, kept across patterns) scales every frame's
brightness and sets the brightness an effect runs at; changing it never
stops the pattern. Back to
schedule, the Hue button, the evening turn-on, ladder presses, UI on/off and
turning every light off all stop it. It runs while the schedule is paused or
disabled. After a restart it resumes only if some light is known to be on.

Hard rules (spec section 4):
- The schedule never turns the lights off on its own. OFF is only published
  for a UI Off or a "back to schedule" between sunrise and turn-on.
- The schedule never fights a manual override: the glide only runs in
  schedule mode, and every manual action switches the mode first.
- A missed turn-on is never fired after end_time (evening.turn_on_due).
- Every schedule payload (turn-on, glide, resume, reapply) and every ladder
  step comes from ladder.on_payload() or z2m_light.off(), sent to all
  lights. Colors and pattern frames come from z2m_light and are only ever
  sent in manual mode. Every light payload is built in z2m_light, never here.
- A pattern frame goes only to a light that is on (most recent of reported
  and commanded state, and not reported offline by Z2M availability), so a
  pattern never turns a light on (spec 5.4).

Unlike the AC scheduler this is a small continuous loop (deliberate exception
to invariant 3 in docs/architecture.md): while in control with the lights on, it publishes the
ladder state every GLIDE_INTERVAL_S with an equal Zigbee transition.
"""
from __future__ import annotations

import logging
import math
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

from casatron import patterns, z2m_light
from casatron.color import Color
from casatron.config import LadderConfig, LightScheduleConfig, Location
from casatron.evening import Evening, evening_for, target_at, turn_on_due
from casatron.ladder import (
    LadderPoint,
    on_payload,
    point_at,
    step_down,
    PRESS_STEPS,
    step_up,
)
from casatron.lights import LightGroup, LightRegistry

logger = logging.getLogger(__name__)

GLIDE_INTERVAL_S = 120
STEP_TRANSITION_S = 0.4
RESUME_TRANSITION_S = 2.0
STARTUP_SETTLE_S = 5.0
# remote_power: pi ignores a power press this soon after the last accepted one
# (the RWL022 can resend, and a double toggle looks broken).
POWER_DEBOUNCE_S = 0.5

# Semantic remote actions on_remote accepts; mqtt.REMOTE_ACTIONS maps Z2M names onto these.
SEMANTIC_ACTIONS = {"power", "up", "down", "resume"}

# Keys of set_lights(settings=...).
SETTING_KEYS = ("power_on_behavior", "power_on_brightness_pct", "power_on_kelvin",
                "identify", "identify_effect", "effect_speed", "effect_color",
                "gradient_style", "gradient_scale", "gradient_offset")


def effect_pattern(name: str) -> patterns.Pattern | None:
    """The built-in pattern that runs the Hue effect `name` (its fallback colour
    is what lamps that cannot run the effect show)."""
    return next((p for p in patterns.all_patterns() if p.effect == name), None)


class ClockLike(Protocol):
    def now(self) -> datetime: ...
    def sleep(self, seconds: float) -> None: ...


# (group, payload, lights): lights None means every light in the group.
Publish = Callable[[LightGroup, dict, tuple[str, ...] | None], None]


def _checked_frame(f: object) -> tuple[Color, float, tuple[Color, ...]]:
    """(color, brightness clamped to 1..100, gradient) of a frame; raises if bad."""
    if not isinstance(f, patterns.Frame) or not isinstance(f.color, Color):
        raise TypeError(f"pattern frame must be a Frame with a Color, got {f!r}")
    pct = float(f.brightness_pct)
    if not math.isfinite(pct):
        raise ValueError(f"pattern brightness must be finite, got {pct!r}")
    grad = tuple(f.gradient)
    if grad and not (2 <= len(grad) <= patterns.GRADIENT_MAX
                     and all(isinstance(c, Color) for c in grad)):
        raise ValueError(f"pattern gradient must be 2..{patterns.GRADIENT_MAX} Colors, "
                         f"got {f.gradient!r}")
    return f.color, min(100.0, max(1.0, pct)), grad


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
        # Per light: (on, at) from the most recent of a Z2M report or our own
        # command. Unknown lights count as off, and so do lights whose
        # LightGroup.device_online is False (read at use, so no callback).
        self._light_on: dict[str, dict[str, tuple[bool, datetime]]] = {}
        # Pattern runner: when the last frame went out, and which groups have
        # had their restart check (spec 5.4) since this controller started.
        self._last_frame: dict[str, datetime] = {}
        self._pattern_checked: set[str] = set()
        # Effect patterns: lights already sent the effect (or its fallback)
        # since it started; a light that comes on later gets it next tick.
        self._effect_sent: dict[str, set[str]] = {}
        # Delayed steps (an effect's brightness), keyed (group id, light).
        self._follow = z2m_light.FollowUps()
        # Per lamp, set through set_lights: the effect running and the gradient
        # last shown, and the power-on brightness / kelvin last sent.
        self._lamp_effect: dict[tuple[str, str], str] = {}
        self._lamp_gradient: dict[tuple[str, str], tuple[str, ...]] = {}
        self._power_on: dict[tuple[str, str], dict] = {}
        # remote_power: pi debounce: when each group's last power press was accepted.
        self._last_power: dict[str, datetime] = {}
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
            self._send_follow_ups_locked(now)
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
                self._power_locked(g, now)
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
        """Per-light state report from Z2M; feeds lights_on()."""
        now = now.astimezone(timezone.utc)
        with self._lock:
            g = self.registry.get(group_id)
            if light not in g.cfg.lights:
                logger.warning("%s: state for unknown light %r", g.id, light)
                return
            self._light_on.setdefault(g.id, {})[light] = (on, now)

    def lights_on(self, group_id: str) -> dict[str, bool]:
        """Effective on/off per light; unknown or offline lights are off."""
        with self._lock:
            return self._lights_on_locked(self.registry.get(group_id))

    def set_lights(self, group_id: str, now: datetime, *,
                   lights: tuple[str, ...] | None = None, state: str | None = None,
                   color: Color | None = None, brightness_pct: int | None = None,
                   color_name: str | None = None, effect: str | None = None,
                   gradient: tuple[Color, ...] | None = None,
                   transition_s: float | None = None, settings: dict | None = None,
                   source: str = "ui") -> None:
        """Per-light command. lights None means all. `source` is "ui" or "matter".

        A color, brightness, effect or gradient enters manual with `source` and
        stops any pattern. A plain state on/off keeps a running pattern (the
        light rejoins; off stops it only when no light is left on). A call with
        only `settings` leaves mode and pattern alone and publishes raw.

        A plain color, white, gradient or off on a lamp whose recorded effect is
        not "none" stops that effect first. A brightness alone keeps it (a
        brightness-only message does not end a Hue effect). `effect` is a Hue
        effect name or "none"; lamps that cannot run it get the effect's
        fallback color. `gradient` is only for gradient lights.
        """
        now = now.astimezone(timezone.utc)
        with self._lock:
            g = self.registry.get(group_id)
            if lights is not None:
                lights = tuple(dict.fromkeys(lights))
                if not lights:
                    raise ValueError("lights must name at least one light")
                unknown = [n for n in lights if n not in g.cfg.lights]
                if unknown:
                    raise ValueError(f"unknown lights {unknown}")
            settings = dict(settings) if settings else {}
            visual = (color is not None or brightness_pct is not None
                      or effect is not None or gradient is not None)
            if state is None and not visual and not settings:
                raise ValueError("one of state, color, brightness_pct, effect, gradient "
                                 "or a setting is required")
            if state not in (None, "on", "off"):
                raise ValueError(f"state must be 'on' or 'off', got {state!r}")
            if color is not None and not isinstance(color, Color):
                raise ValueError(f"color must be a Color, got {color!r}")
            if brightness_pct is not None and (
                isinstance(brightness_pct, bool)
                or not isinstance(brightness_pct, (int, float))
                or not 1 <= brightness_pct <= 100
            ):
                raise ValueError(f"brightness_pct must be 1..100, got {brightness_pct!r}")
            if state == "off" and visual:
                raise ValueError("state 'off' cannot carry a color, brightness, effect "
                                 "or gradient")
            if transition_s is not None and (
                    isinstance(transition_s, bool)
                    or not isinstance(transition_s, (int, float))
                    or not 0 <= transition_s <= 300):
                raise ValueError(f"transition_s must be 0..300, got {transition_s!r}")
            if effect is not None:
                if color is not None or gradient is not None:
                    raise ValueError("effect cannot be combined with color or gradient")
                if effect == "none":
                    if brightness_pct is not None:
                        raise ValueError("effect 'none' cannot carry a brightness")
                elif effect_pattern(effect) is None:
                    raise ValueError(f"unknown effect {effect!r}")
            if gradient is not None:
                if color is not None:
                    raise ValueError("gradient cannot be combined with color")
                gradient = tuple(gradient)
                if not (2 <= len(gradient) <= patterns.GRADIENT_MAX
                        and all(isinstance(c, Color) for c in gradient)):
                    raise ValueError(f"gradient must be 2..{patterns.GRADIENT_MAX} colors")
            targets = lights if lights is not None else g.cfg.lights
            if gradient is not None:
                bad = [n for n in targets if n not in g.cfg.gradient_lights]
                if bad:
                    raise ValueError(f"not gradient lights: {bad}")
            setting_msgs = self._setting_messages(g, settings, targets)  # validates
            t = STEP_TRANSITION_S if transition_s is None else transition_s

            if visual:
                self._enter_manual_locked(g, source, now)
                if effect is not None:
                    self._set_effect_locked(g, effect, targets, brightness_pct, t, now)
                else:
                    self._set_look_locked(g, lights, targets, color, brightness_pct,
                                          gradient, t, now)
                    if color is not None:
                        for n in targets:
                            g.color_names[n] = color_name
            elif state is not None:
                # Spec 5.2: the source stays "pattern" while one still plays.
                src = "pattern" if g.pattern is not None else source
                self._enter_manual_locked(g, src, now, keep_pattern=True)
                if state == "off":
                    self._publish_with_effect_stop_locked(
                        g, z2m_light.off(transition_s), lights, targets, now)
                    self._clear_records(g, targets, effect=True, gradient=True)
                    if not any(self._lights_on_locked(g).values()):
                        self._clear_pattern_locked(g, "every light off", source)
                else:
                    self._publish_lights_locked(g, z2m_light.on(transition_s), lights, now)
            # Lamp settings go out raw: no on/off bookkeeping, and they must not
            # cancel an effect's pending brightness step.
            for msg_lights, payload in setting_msgs:
                self._publish_fn(g, payload, msg_lights)

    def lamp_effect(self, group_id: str, light: str) -> str:
        """The Hue effect last started on this lamp through set_lights ("none" if none)."""
        with self._lock:
            return self._lamp_effect.get((group_id, light), "none")

    def lamp_gradient(self, group_id: str, light: str) -> tuple[str, ...] | None:
        """The gradient (hex colours) last sent to this lamp, or None."""
        with self._lock:
            return self._lamp_gradient.get((group_id, light))

    def power_on_record(self, group_id: str, light: str) -> dict:
        """The power-on brightness and kelvin last sent to this lamp (None if never)."""
        with self._lock:
            rec = self._power_on.get((group_id, light), {})
            return {"brightness_pct": rec.get("brightness_pct"),
                    "kelvin": rec.get("kelvin")}

    def start_pattern(self, group_id: str, pattern_id: str, now: datetime) -> None:
        """Start (or replace) a pattern. KeyError for an unknown id; ValueError
        for a group with no lights: list (frames are per-light unicasts)."""
        now = now.astimezone(timezone.utc)
        with self._lock:
            g = self.registry.get(group_id)
            pattern = patterns.get(pattern_id)
            if not g.cfg.lights:
                raise ValueError(f"group {g.id} lists no lights; patterns need lights:")
            if pattern.effect is not None and not any(
                    g.cfg.runs_effect(n, pattern.effect) for n in g.cfg.lights):
                raise ValueError(f"no light in {g.id} runs the Hue effect {pattern.effect!r}")
            self._enter_manual_locked(g, "pattern", now, keep_pattern=True)
            self._end_lamp_effects_locked(g)
            logger.info("%s: pattern %s started (was %s)", g.id, pattern.id, g.pattern)
            if pattern.effect is None:
                # Leaving an effect for frames: stop it explicitly first.
                self._stop_effect_locked(g)
            self._effect_sent[g.id] = set()
            g.set_runtime(pattern=pattern.id, pattern_started_at=now)
            self._pattern_checked.add(g.id)
            if not any(self._lights_on_locked(g).values()):
                # Spec 5.2: starting while every light is off turns them all on.
                self._publish_lights_locked(g, z2m_light.on(), None, now)
            self._pattern_frame_locked(g, pattern, now)

    def stop_pattern(self, group_id: str, now: datetime) -> None:
        """Stop in the app: the lights hold the last frame; mode stays manual."""
        with self._lock:
            self._clear_pattern_locked(self.registry.get(group_id), "stopped from the app",
                                       "ui")

    def set_pattern_brightness(self, group_id: str, pct: int, now: datetime) -> None:
        """Set the pattern dimmer (1..100). It scales every frame's brightness
        and sets the brightness a Hue effect runs at; it is kept for later
        patterns. It never stops a pattern or changes the mode; with no
        pattern playing it is only stored."""
        if isinstance(pct, bool) or not isinstance(pct, int) or not 1 <= pct <= 100:
            raise ValueError(f"pattern brightness must be an integer 1..100, got {pct!r}")
        now = now.astimezone(timezone.utc)
        with self._lock:
            g = self.registry.get(group_id)
            g.set_runtime(pattern_brightness_pct=pct)
            logger.info("%s: pattern dimmer %d%%", g.id, pct)
            if g.pattern is None or g.mode != "manual":
                return
            try:
                pattern = patterns.get(g.pattern)
            except KeyError:
                return
            if pattern.effect is None:
                # Show it now, not at the next frame (up to 8 s away).
                self._pattern_frame_locked(g, pattern, now, transition_s=STEP_TRANSITION_S)
            else:
                self._dim_effect_locked(g, pattern, now)

    def command(self, group_id: str, now: datetime, *, position: float | None = None,
                delta: int | None = None, state: str | None = None) -> None:
        """UI light command (source "ui"). Exactly one of position/delta/state.

        position is anywhere on the ladder, 0.0 (soft) to 1.0 (bright): the
        app's slider is continuous and independent of the schedule.
        """
        if sum(x is not None for x in (position, delta, state)) != 1:
            raise ValueError("exactly one of position, delta, state is required")
        now = now.astimezone(timezone.utc)
        with self._lock:
            g = self.registry.get(group_id)
            if position is not None:
                if (isinstance(position, bool) or not isinstance(position, (int, float))
                        or not 0.0 <= position <= 1.0):
                    raise ValueError(f"position must be 0..1, got {position!r}")
                self._enter_manual_locked(g, "ui", now)
                self._publish_on_locked(g, float(position), STEP_TRANSITION_S, now=now)
            elif delta is not None:
                if delta not in (1, -1):
                    raise ValueError(f"delta must be 1 or -1, got {delta}")
                self._step_locked(g, delta, "ui", now)
            elif state == "off":
                self._enter_manual_locked(g, "ui", now)
                self._publish_off_locked(g, now)
            elif state == "on":
                self._enter_manual_locked(g, "ui", now)
                self._publish_on_locked(g, g.last_position, STEP_TRANSITION_S, now=now)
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
            target = target_at(self._evening(g, now), now, g.glide_shape())
            if not target.on:
                return  # never off on our own
            logger.info("%s: reapply at position %.3f", g.id, target.position)
            self._publish_on_locked(g, target.position, RESUME_TRANSITION_S, now=now)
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
        # Order: (1) the turn-on, exactly as before patterns, which replaces
        # any pattern; (2) the pattern runner, which also runs while paused or
        # disabled; (3) the glide, only in control and in schedule mode.
        ev = self._evening(g, now)
        in_control = self._in_control(g, now)
        if in_control and turn_on_due(ev, now, g.last_turn_on_day):
            since = g.manual_since
            if g.mode == "manual" and since is not None and since >= ev.on_at:
                # A late turn-on (we were down or paused at on_at) must not
                # override what the owner already did this evening.
                logger.info("%s: skipping late turn-on; manual (%s) since %s",
                            g.id, g.manual_source, since.isoformat())
                g.set_runtime(last_turn_on_day=ev.day)
                return
            target = target_at(ev, now, g.glide_shape())
            if not target.on:
                return
            position = target.position
            if g.mode != "schedule":
                logger.info("%s: mode manual -> schedule (turn-on)", g.id)
            g.set_runtime(mode="schedule", manual_since=None, manual_source=None,
                          **self._stop_pattern_fields(g, "turn-on"))
            logger.info("%s: evening turn-on at position %.3f", g.id, position)
            self._publish_on_locked(g, position, RESUME_TRANSITION_S, now=now)
            g.set_runtime(last_turn_on_day=ev.day)
            self._last_glide[g.id] = now
            return
        if g.pattern is not None:
            self._pattern_tick_locked(g, now)
        if not in_control:
            return
        if g.mode != "schedule" or not g.last_on or g.id not in self._state_seen:
            return
        shape = g.glide_shape()
        if not target_at(ev, now, shape).on:
            return
        last = self._last_glide.get(g.id)
        if last is not None and now - last < timedelta(seconds=GLIDE_INTERVAL_S):
            return
        self._last_glide[g.id] = now
        ahead = target_at(ev, now + timedelta(seconds=GLIDE_INTERVAL_S), shape)
        # Just before sunrise the look-ahead is "off"; hold where we are.
        position = ahead.position if ahead.on else target_at(ev, now, shape).position
        ladder = g.effective_ladder()
        if point_at(ladder, position) == self._last_point.get(g.id):
            return  # steady hold after end_time
        logger.debug("%s: glide to position %.3f", g.id, position)
        self._publish_on_locked(g, position, GLIDE_INTERVAL_S, ladder, now=now)

    def _pattern_tick_locked(self, g: LightGroup, now: datetime) -> None:
        if g.mode != "manual":
            # A pattern is a kind of manual; never run one beside the glide.
            self._clear_pattern_locked(g, f"mode is {g.mode}")
            return
        if g.id not in self._pattern_checked:
            # Spec 5.4: after a restart, resume only if some light is on.
            self._pattern_checked.add(g.id)
            if not any(self._lights_on_locked(g).values()):
                self._clear_pattern_locked(g, "restart with every light off", "external")
                return
        try:
            pattern = patterns.get(g.pattern)
        except KeyError:
            self._clear_pattern_locked(g, "unknown pattern", "ui")
            return
        last = self._last_frame.get(g.id)
        if last is not None and 0 <= (now - last).total_seconds() < pattern.interval:
            return
        self._pattern_frame_locked(g, pattern, now)

    def _pattern_frame_locked(self, g: LightGroup, pattern: patterns.Pattern,
                              now: datetime, transition_s: float | None = None) -> None:
        """One frame to each light that is on, re-indexed in config order."""
        on = [n for n, is_on in self._lights_on_locked(g).items() if is_on]
        if not on:
            # Our own commands clear the pattern themselves (set_lights), so
            # every light being off here was done outside Casatron.
            self._clear_pattern_locked(g, "every light off", "external")
            return
        self._last_frame[g.id] = now
        if pattern.effect is not None:
            self._effect_frame_locked(g, pattern, on, now)
            return
        started = g.pattern_started_at or now
        t = (now - started).total_seconds()
        interval = pattern.interval if transition_s is None else transition_s
        gradient_lights = set(g.cfg.gradient_lights)
        dim = g.pattern_brightness_pct

        def payload_for(light: str, i: int) -> dict:
            color, pct, grad = _checked_frame(pattern.frame(t, i, len(on)))
            pct = patterns.dimmed(pct, dim)
            if grad and light in gradient_lights:
                return z2m_light.gradient(grad, pct, interval)
            return z2m_light.color(color, pct, interval)

        # Patterns are owner-written code: build every payload before sending
        # any, and never let an error escape tick() (it would stop every
        # group's schedule).
        try:
            payloads = [payload_for(light, i) for i, light in enumerate(on)]
        except Exception:
            logger.exception("%s: pattern %s frame failed", g.id, pattern.id)
            self._clear_pattern_locked(g, "frame error", "ui")
            return
        for light, payload in zip(on, payloads):
            self._publish_lights_locked(g, payload, (light,), now)
            g.color_names[light] = None

    def _effect_frame_locked(self, g: LightGroup, pattern: patterns.Pattern,
                             on: list[str], now: datetime) -> None:
        """Start the effect on lights that are on and have not had it yet."""
        sent = self._effect_sent.setdefault(g.id, set())
        sent &= set(on)  # a light that went off gets it again when back on
        dim = g.pattern_brightness_pct
        for light in on:
            if light in sent:
                continue
            if g.cfg.runs_effect(light, pattern.effect):
                # Full dimmer: the effect's own brightness, nothing after it.
                steps = z2m_light.effect(pattern.effect, dim if dim < 100 else None,
                                         STEP_TRANSITION_S)
            else:
                steps = [z2m_light.Step(z2m_light.color(
                    pattern.fallback, patterns.dimmed(patterns.FALLBACK_BRIGHTNESS_PCT, dim),
                    RESUME_TRANSITION_S))]
            z2m_light.send(steps, (g.id, light), now,
                           lambda p, light=light: self._publish_lights_locked(
                               g, p, (light,), now),
                           self._follow)
            g.color_names[light] = None
            sent.add(light)

    def _dim_effect_locked(self, g: LightGroup, pattern: patterns.Pattern,
                           now: datetime) -> None:
        """New dimmer under an effect: brightness alone to lights running it
        (sent raw, no on/off, so the effect keeps going), the dimmed fallback
        color to the others. Lights that are off get it when they come back."""
        dim = g.pattern_brightness_pct
        on = self._lights_on_locked(g)
        sent = self._effect_sent.get(g.id, set())
        for light in g.cfg.lights:
            if not on.get(light) or light not in sent:
                continue
            if g.cfg.runs_effect(light, pattern.effect):
                self._raw_publish_locked(
                    g, z2m_light.effect_brightness(dim, STEP_TRANSITION_S), (light,))
            else:
                self._publish_lights_locked(
                    g, z2m_light.color(pattern.fallback,
                                     patterns.dimmed(patterns.FALLBACK_BRIGHTNESS_PCT, dim),
                                     STEP_TRANSITION_S), (light,), now)

    def _end_lamp_effects_locked(self, g: LightGroup) -> None:
        """A ladder white, off or scripted frames are about to replace what the
        lamps show: stop the Hue effect on lamps set_lights started one on, and
        forget those effects and gradients."""
        running = tuple(n for n in g.cfg.lights
                        if self._lamp_effect.get((g.id, n), "none") != "none")
        if running:
            logger.info("%s: stopping Hue effect on %s", g.id, ", ".join(running))
            self._raw_publish_locked(g, z2m_light.stop_effect(), running)
        self._clear_records(g, g.cfg.lights, effect=True, gradient=True)

    def _clear_records(self, g: LightGroup, targets, *, effect: bool, gradient: bool) -> None:
        for n in targets:
            if effect:
                self._lamp_effect.pop((g.id, n), None)
            if gradient:
                self._lamp_gradient.pop((g.id, n), None)

    def _publish_steps_locked(self, g: LightGroup, steps: list[z2m_light.Step],
                              light: str, now: datetime) -> None:
        """Send one lamp's steps. A step carrying a state is a look (on/off
        bookkeeping); one without (stop_effect) goes out raw."""
        def publish(p: dict) -> None:
            if "state" in p:
                self._publish_lights_locked(g, p, (light,), now)
            else:
                self._raw_publish_locked(g, p, (light,))
        z2m_light.send(steps, (g.id, light), now, publish, self._follow)

    def _publish_with_effect_stop_locked(self, g: LightGroup, payload: dict,
                                         lights: tuple[str, ...] | None,
                                         targets: tuple[str, ...], now: datetime) -> None:
        """`payload` to the targets; lamps with a recorded effect get a
        stop_hue_effect first. One publish when none has an effect."""
        running = tuple(n for n in targets if self._lamp_effect.get((g.id, n), "none") != "none")
        if not running:
            self._publish_lights_locked(g, payload, lights, now)
            return
        for n in targets:
            steps = (z2m_light.plain_after_effect(payload) if n in running
                     else [z2m_light.Step(payload)])
            self._publish_steps_locked(g, steps, n, now)

    def _set_look_locked(self, g: LightGroup, lights, targets, color, brightness_pct,
                         gradient, t: float, now: datetime) -> None:
        """A colour, white, level or gradient. Lamps are grouped by mired range
        so a plain command is still one publish when the ranges agree."""
        def payload(n: str) -> dict:
            mr = g.cfg.mired_range(n)
            if gradient is not None:
                return z2m_light.gradient(gradient, brightness_pct, t, mr)
            return z2m_light.color(color, brightness_pct, t, mr)

        # A level alone keeps a running effect; anything else ends it.
        stops = color is not None or gradient is not None
        buckets: dict[tuple, list[str]] = {}
        for n in targets:
            running = stops and self._lamp_effect.get((g.id, n), "none") != "none"
            buckets.setdefault((g.cfg.mired_range(n), running), []).append(n)
        for (mr, running), names in buckets.items():
            dest = lights if len(buckets) == 1 else tuple(names)
            if running:
                self._raw_publish_locked(g, z2m_light.stop_effect(), tuple(names))
            self._publish_lights_locked(g, payload(names[0]), dest, now)
        if stops:
            self._clear_records(g, targets, effect=True, gradient=gradient is None)
        if gradient is not None:
            for n in targets:
                self._lamp_gradient[(g.id, n)] = tuple(c.hex for c in gradient)
                g.color_names[n] = None

    def _set_effect_locked(self, g: LightGroup, name: str, targets, brightness_pct,
                           t: float, now: datetime) -> None:
        if name == "none":
            self._raw_publish_locked(g, z2m_light.stop_effect(), tuple(targets))
            self._clear_records(g, targets, effect=True, gradient=False)
            return
        pattern = effect_pattern(name)
        for n in targets:
            if g.cfg.runs_effect(n, name):
                steps = z2m_light.effect(name, brightness_pct, t)
                self._lamp_effect[(g.id, n)] = name
            else:
                pct = (patterns.FALLBACK_BRIGHTNESS_PCT if brightness_pct is None
                       else brightness_pct)
                look = z2m_light.color(pattern.fallback, pct, t, g.cfg.mired_range(n))
                steps = (z2m_light.plain_after_effect(look)
                         if self._lamp_effect.get((g.id, n), "none") != "none"
                         else [z2m_light.Step(look)])
                self._lamp_effect.pop((g.id, n), None)
            self._publish_steps_locked(g, steps, n, now)
            self._lamp_gradient.pop((g.id, n), None)
            g.color_names[n] = None

    def _setting_messages(self, g: LightGroup, settings: dict, targets) -> list:
        """Validate `settings`, record the power-on values and build the messages
        as (lights, payload). Nothing is sent here."""
        if not settings:
            return []
        unknown = set(settings) - set(SETTING_KEYS)
        if unknown:
            raise ValueError(f"unknown settings {sorted(unknown)}")
        out: list[tuple[tuple[str, ...], dict]] = []
        behavior = settings.get("power_on_behavior")
        pbri = settings.get("power_on_brightness_pct")
        pk = settings.get("power_on_kelvin")
        by_range: dict[tuple[int, int], list[str]] = {}
        for n in targets:
            by_range.setdefault(g.cfg.mired_range(n), []).append(n)
        for mr, names in by_range.items():
            names_t = tuple(names)
            merged: dict = {}
            if behavior is not None or pbri is not None or pk is not None:
                merged.update(z2m_light.power_on(behavior, pbri, pk, mr))
            if "effect_speed" in settings:
                merged.update(z2m_light.effect_speed(settings["effect_speed"]))
            if "effect_color" in settings:
                ec = settings["effect_color"]
                merged.update(z2m_light.effect_color(
                    ec if isinstance(ec, Color) else Color.from_hex(ec)))
            merged.update(z2m_light.gradient_settings(
                style=settings.get("gradient_style"), scale=settings.get("gradient_scale"),
                offset=settings.get("gradient_offset")))
            if merged:
                out.append((names_t, merged))
            if settings.get("identify") is not None:
                if settings["identify"] is not True:
                    raise ValueError("identify must be true")
                out.append((names_t, z2m_light.identify()))
            if settings.get("identify_effect") is not None:
                out.append((names_t, z2m_light.identify_effect(settings["identify_effect"])))
        if pbri is not None and (isinstance(pbri, bool) or not isinstance(pbri, int)
                                 or not 1 <= pbri <= 100):
            raise ValueError(f"power_on_brightness_pct must be 1..100, got {pbri!r}")
        if pk is not None and (isinstance(pk, bool) or not isinstance(pk, int)
                               or not 1000 <= pk <= 10000):
            raise ValueError(f"power_on_kelvin must be 1000..10000, got {pk!r}")
        if pbri is not None or pk is not None:
            for n in targets:
                rec = self._power_on.setdefault((g.id, n), {})
                if pbri is not None:
                    rec["brightness_pct"] = pbri
                if pk is not None:
                    lo, hi = z2m_light.kelvin_bounds(g.cfg.mired_range(n))
                    rec["kelvin"] = min(hi, max(lo, pk))
        return out

    def _stop_effect_locked(self, g: LightGroup) -> None:
        """If an effect pattern plays, tell the lights running it to stop.

        Sent raw (not via _publish_locked): it carries no on/off, so it must
        not touch the per-light on/off bookkeeping. Lights that are off are
        skipped; whatever is published next lands after it."""
        sent = self._effect_sent.pop(g.id, set())
        if g.pattern is None:
            return
        try:
            effect = patterns.get(g.pattern).effect
        except KeyError:
            return
        if effect is None:
            return
        on = self._lights_on_locked(g)
        targets = tuple(n for n in g.cfg.lights
                        if n in sent and on.get(n) and g.cfg.runs_effect(n, effect))
        if targets:
            logger.info("%s: stopping Hue effect %s on %s", g.id, effect, ", ".join(targets))
            self._raw_publish_locked(g, z2m_light.stop_effect(), targets)

    def _power_locked(self, g: LightGroup, now: datetime) -> None:
        """The remote's power button (spec 5.3)."""
        if g.cfg.remote_power != "pi":
            # The Zigbee binding already toggled the lights.
            self._enter_manual_locked(g, "remote", now)
            return
        last = self._last_power.get(g.id)
        if last is not None and 0 <= (now - last).total_seconds() < POWER_DEBOUNCE_S:
            logger.info("%s: remote power: ignoring press at %s (debounce, last %s)",
                        g.id, now.isoformat(), last.isoformat())
            return
        self._last_power[g.id] = now
        if self._power_any_on_locked(g):
            self._clear_pattern_locked(g, "remote power off")
            self._enter_manual_locked(g, "remote", now)
            self._publish_off_locked(g, now)
        else:
            # No color keys: each Hue bulb comes back exactly as it was.
            self._enter_manual_locked(g, "remote", now)
            self._publish_lights_locked(g, z2m_light.on(), None, now)
        logger.info("remote power: press at %s, published at %s",
                    now.isoformat(), self.clock.now().astimezone(timezone.utc).isoformat())

    def _power_any_on_locked(self, g: LightGroup) -> bool:
        """Is any light on? Per-light state, else the group's reported state.

        Neither known (just after a restart) counts as off (Review Focus 3),
        and so does a light Z2M reports offline (see _lights_on_locked).
        """
        group_on = g.last_on if g.id in self._state_seen else False
        if not g.cfg.lights:
            return group_on
        seen = self._light_on.get(g.id, {})
        return any((seen[n][0] if n in seen else group_on)
                   and g.device_online.get(n) is not False
                   for n in g.cfg.lights)

    def _step_locked(self, g: LightGroup, direction: int, source: str,
                     now: datetime) -> None:
        self._enter_manual_locked(g, source, now)
        ladder = g.effective_ladder()
        p = g.last_position
        if g.last_on:
            p = step_up(p, PRESS_STEPS) if direction > 0 else step_down(p, PRESS_STEPS)
        # When off: come back as they were, without taking a step.
        self._publish_on_locked(g, p, STEP_TRANSITION_S, ladder, now=now)

    def _resume_locked(self, g: LightGroup, now: datetime, source: str) -> None:
        logger.info("%s: back to schedule (%s, was %s)", g.id, source, g.mode)
        g.set_runtime(mode="schedule", manual_since=None, manual_source=None,
                      **self._stop_pattern_fields(g, f"back to schedule ({source})"))
        if not self._in_control(g, now):
            logger.info("%s: schedule disabled or paused; lights unchanged", g.id)
            return
        ev = self._evening(g, now)
        target = target_at(ev, now, g.glide_shape())
        if not target.on:
            self._publish_off_locked(g, now)
            return
        self._publish_on_locked(g, target.position, RESUME_TRANSITION_S, now=now)
        self._last_glide[g.id] = now
        if now >= ev.on_at:
            g.set_runtime(last_turn_on_day=ev.day)

    def _enter_manual_locked(self, g: LightGroup, source: str, now: datetime,
                             keep_pattern: bool = False) -> None:
        if g.mode != "manual" or g.manual_source != source:
            logger.info("%s: mode %s -> manual (%s)", g.id, g.mode, source)
        extra = {} if keep_pattern else self._stop_pattern_fields(g, f"manual ({source})")
        g.set_runtime(mode="manual", manual_since=now, manual_source=source, **extra)

    def _stop_pattern_fields(self, g: LightGroup, why: str) -> dict:
        """Runtime fields that stop a playing pattern; empty if none plays."""
        if g.pattern is None:
            return {}
        logger.info("%s: pattern %s stopped (%s)", g.id, g.pattern, why)
        self._stop_effect_locked(g)
        return {"pattern": None, "pattern_started_at": None}

    def _clear_pattern_locked(self, g: LightGroup, why: str,
                              source: str | None = None) -> None:
        """Stop a playing pattern; in manual, `source` replaces "pattern"."""
        fields = self._stop_pattern_fields(g, why)
        if not fields:
            return
        if source is not None and g.mode == "manual":
            fields["manual_source"] = source
        g.set_runtime(**fields)

    def _lights_on_locked(self, g: LightGroup) -> dict[str, bool]:
        # A light Z2M reports offline (availability) is off, whatever its
        # retained state says: a lamp cut at the wall keeps a retained "ON".
        # Unknown availability (None) trusts the state, as before.
        seen = self._light_on.get(g.id, {})
        return {n: (seen[n][0] if n in seen else False)
                and g.device_online.get(n) is not False
                for n in g.cfg.lights}

    def _raw_publish_locked(self, g: LightGroup, payload: dict,
                            lights: tuple[str, ...] | None) -> None:
        """Every publish goes through here: anything sent to a light cancels
        the follow-up it had pending, so a stale step never lands on it."""
        for n in (lights if lights is not None else g.cfg.lights):
            self._follow.cancel((g.id, n))
        self._publish_fn(g, payload, lights)

    def _send_follow_ups_locked(self, now: datetime) -> None:
        """Delayed steps that are due, to lights that are still on."""
        for (gid, light), payload in self._follow.due(now):
            g = self.registry.get(gid)
            if self._lights_on_locked(g).get(light):
                self._publish_fn(g, payload, (light,))

    def _publish_locked(self, g: LightGroup, payload: dict,
                        lights: tuple[str, ...] | None, now: datetime) -> None:
        self._raw_publish_locked(g, payload, lights)
        on = payload.get("state") == "ON"
        seen = self._light_on.setdefault(g.id, {})
        for n in (lights if lights is not None else g.cfg.lights):
            seen[n] = (on, now)

    def _publish_lights_locked(self, g: LightGroup, payload: dict,
                               lights: tuple[str, ...] | None, now: datetime) -> None:
        """A color, per-light on/off or pattern frame; never a schedule payload."""
        self._publish_locked(g, payload, lights, now)
        # The lights no longer show a ladder point; let the glide re-send.
        self._last_point[g.id] = None
        if all(n in self._light_on[g.id] for n in g.cfg.lights):
            self._state_seen.add(g.id)
        if g.cfg.lights:
            any_on = any(self._lights_on_locked(g).values())
        else:  # a group listing no lights: the send went to the group topic
            any_on = payload.get("state") == "ON"
        if g.last_on != any_on:
            g.set_runtime(last_on=any_on)

    def _publish_on_locked(self, g: LightGroup, position: float, transition_s: float,
                           ladder: LadderConfig | None = None, *,
                           now: datetime) -> None:
        ladder = ladder or g.effective_ladder()
        self._end_lamp_effects_locked(g)
        self._publish_locked(g, on_payload(ladder, position, transition_s), None, now)
        self._last_point[g.id] = point_at(ladder, position)
        self._state_seen.add(g.id)
        g.set_runtime(last_on=True, last_position=position)
        # Every light now shows a ladder white, not a swatch.
        for n in g.color_names:
            g.color_names[n] = None

    def _publish_off_locked(self, g: LightGroup, now: datetime) -> None:
        self._end_lamp_effects_locked(g)
        self._publish_locked(g, z2m_light.off(), None, now)
        self._last_point[g.id] = None
        self._state_seen.add(g.id)
        g.set_runtime(last_on=False)

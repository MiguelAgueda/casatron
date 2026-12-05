"""Motion lights: on while any sensor sees motion, off a while after all clear.

A light strip and one or more motion sensors. Casatron is the
brain here as everywhere: no Zigbee binding from sensor to light, no Z2M
automation. Each motion light has a mode:

- **auto** follows its sensors' `occupancy`: a live `occupancy: true` from
  any sensor cancels a pending off and, if the lights are not already on,
  turns them on at the motion look; once every sensor reports
  `occupancy: false`, the lights go off `off_after_s` later (the sensor adds
  its own few-second cooldown first). With `dark_only`, motion turns the
  lights on only if the *triggering* sensor's latest illuminance is below
  `dark_below_lux` (no reading yet counts as dark). The check is made only
  at turn-on: once lit, the strip's own glow does not turn it off.
- **on** holds the lights on at the lock-on look, whatever the sensors say.
- **off** holds them off.

Z2M repeats `occupancy` in every state message (battery, illuminance...), so
only changes act. Retained messages are replays and never turn lights on; at
startup the lights are sent off unless a sensor's last word was motion, in
which case the off countdown starts (that "true" may be stale). A lock is
re-asserted at startup.

Settings edited from the page (mode, looks, off delay, dark-only and its
threshold) are flat overrides in the store, keyed by the motion light's id,
and win over config.yaml.
"""
from __future__ import annotations

import json
import logging
import math
import threading
from collections.abc import Callable
from datetime import datetime, timedelta

from casatron import z2m_light
from casatron.color import Color
from casatron.config import ConfigError, Look, MotionLightConfig, validate_motion_setting

logger = logging.getLogger(__name__)

ON_TRANSITION_S = 0.4    # quick, but not a hard snap
OFF_TRANSITION_S = 2.0   # a short fade so going dark is not abrupt
STARTUP_SETTLE_S = 5.0   # let retained sensor state arrive first
TICK_S = 1.0

SETTING_KEYS = ("mode", "off_after_s", "dark_only", "dark_below_lux", "motion_look",
                "lock_look")

# Lamp settings that pass straight to the strip (never stored): update_settings
# takes them as {"strip": {...}}. Same names and ranges as the living-room
# lights' settings (light_controller.SETTING_KEYS).
STRIP_KEYS = ("power_on_behavior", "power_on_brightness_pct", "power_on_kelvin",
              "identify", "identify_effect", "effect_speed", "effect_color",
              "gradient_style", "gradient_scale", "gradient_offset")
# What state_json reports of the strip's own state (the first strip light's).
STRIP_STATE_KEYS = ("effect_speed", "effect_color", "gradient_style", "gradient_scale",
                    "gradient_offset", "power_on_behavior")

PublishFn = Callable[[MotionLightConfig, dict], None]


# After the strip rejoins (plugged back in), wait this long before re-sending
# its state, so the command does not land while it is still booting.
REJOIN_DELAY_S = 2.0


def look_steps(look: Look, effect_may_be_running: bool,
               mired_range: tuple[int, int] = (z2m_light.HUE_MIRED_MIN,
                                                z2m_light.HUE_MIRED_MAX)
               ) -> list[z2m_light.Step]:
    """The publishes that turn the lights on at `look`. Colour and
    brightness always travel together: a brightness-only change moved the
    strip's colour temperature on its own (seen 2026-11-28)."""
    if look.kind == "effect":
        return z2m_light.effect(look.effect, look.brightness_pct, ON_TRANSITION_S)
    if look.kind == "gradient":
        payload = z2m_light.gradient(tuple(Color.from_hex(h) for h in look.colors),
                                     look.brightness_pct, ON_TRANSITION_S, mired_range)
    else:
        c = Color(kelvin=look.kelvin) if look.kind == "white" else Color.from_hex(look.color)
        payload = z2m_light.color(c, look.brightness_pct, ON_TRANSITION_S, mired_range)
    if effect_may_be_running:
        return z2m_light.plain_after_effect(payload)
    return [z2m_light.Step(payload)]


def off_steps() -> list[z2m_light.Step]:
    return [z2m_light.Step(z2m_light.off(OFF_TRANSITION_S))]


def _settings_json(settings: dict) -> dict:
    return {k: v.to_json() if isinstance(v, Look) else v for k, v in settings.items()}


class _Light:
    def __init__(self, cfg: MotionLightConfig, settings: dict):
        self.cfg = cfg
        self.settings = settings            # SETTING_KEYS -> effective value
        self.occupied: dict[str, bool] = {s: False for s in cfg.sensors}
        self.lux: dict[str, float | None] = {s: None for s in cfg.sensors}
        self.lit = False
        self.shown: Look | None = None      # the look last sent, while lit
        self.off_at: datetime | None = None
        self.live_seen = False
        # Sensors whose `occupied` value came from a live message (not a
        # retained replay); only those are trusted to turn the strip on.
        self.live_occ: set[str] = set()
        self.trigger: str | None = None     # the sensor whose motion lit (or keeps) it on
        # Sensors whose motion dark-only refused (still occupied), with their lux.
        self.refused: dict[str, float] = {}
        self.strip_online: dict[str, bool | None] = {n: None for n in cfg.lights}
        self.strip_state: dict[str, dict] = {n: {} for n in cfg.lights}   # raw Z2M state
        self.reassert_at: datetime | None = None   # re-send the state (strip rejoined)


class MotionController(threading.Thread):
    def __init__(self, configs: list[MotionLightConfig], publish: PublishFn, clock,
                 store=None, sensor_names: dict[str, str] | None = None):
        super().__init__(daemon=True, name="motion")
        self._store = store
        self._sensor_names = dict(sensor_names or {})
        self._lights = {c.id: _Light(c, self._load_settings(c)) for c in configs}
        self._publish = publish
        self._follow = z2m_light.FollowUps()   # delayed steps, keyed by motion id
        self.clock = clock
        self._lock = threading.Lock()
        self._stop_event = threading.Event()

    @property
    def ids(self) -> list[str]:
        return list(self._lights)

    def _load_settings(self, cfg: MotionLightConfig) -> dict:
        settings = {"mode": cfg.mode, "off_after_s": cfg.off_after_s,
                    "dark_only": cfg.dark_only, "dark_below_lux": cfg.dark_below_lux,
                    "motion_look": cfg.motion_look, "lock_look": cfg.lock_look}
        if self._store is None:
            return settings
        for key, raw in self._store.get_overrides(cfg.id).items():
            if key not in settings:
                continue
            try:
                settings[key] = validate_motion_setting(
                    key, raw, cfg.effects, f"motion {cfg.id} stored", cfg.gradient,
                    z2m_light.kelvin_bounds(cfg.mired_range()))
            except (ConfigError, ValueError) as exc:
                logger.warning("motion %s: ignoring stored %s=%r (%s); using config",
                               cfg.id, key, raw, exc)
        return settings

    # -- lifecycle -----------------------------------------------------

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        self.clock.sleep(STARTUP_SETTLE_S)
        self.startup(self.clock.now())
        while not self._stop_event.is_set():
            try:
                self.tick(self.clock.now())
            except Exception:
                logger.exception("motion tick failed")
            self.clock.sleep(TICK_S)

    # -- events --------------------------------------------------------

    def startup(self, now: datetime) -> None:
        with self._lock:
            for m in self._lights.values():
                mode = m.settings["mode"]
                if mode == "on":
                    logger.info("motion %s: startup, locked on", m.cfg.id)
                    self._show(m, m.settings["lock_look"], now)
                elif mode == "off":
                    logger.info("motion %s: startup, locked off", m.cfg.id)
                    self._off(m, now)
                elif m.live_seen:
                    # A live report arrived during the settle window. If it lit
                    # the strip, leave it; otherwise make sure it is off (it
                    # may still be lit from before the restart).
                    if not m.lit:
                        logger.info("motion %s: startup, no live motion; off", m.cfg.id)
                        self._off(m, now)
                elif any(m.occupied.values()):
                    m.lit = True
                    m.off_at = now + timedelta(seconds=m.settings["off_after_s"])
                    logger.info("motion %s: startup, last report was motion; off at %s",
                                m.cfg.id, m.off_at.isoformat(timespec="seconds"))
                else:
                    logger.info("motion %s: startup, no motion; off", m.cfg.id)
                    self._off(m, now)

    def on_sensor(self, mid: str, sensor: str, occupied: bool | None, lux: float | None,
                  now: datetime, retained: bool) -> None:
        """A sensor's state message: its `occupancy` and/or `illuminance`
        (None when the message did not carry it)."""
        with self._lock:
            m = self._lights.get(mid)
            if m is None or sensor not in m.occupied:
                return
            if lux is not None:
                m.lux[sensor] = lux
            if occupied is None:
                return
            m.occupied[sensor] = occupied
            if not occupied:
                m.refused.pop(sensor, None)
            if retained:
                # A replay (startup or broker reconnect) never turns the strip
                # on, but an all-clear we missed while disconnected must still
                # start the off countdown, or the strip stays lit.
                m.live_occ.discard(sensor)
                if not occupied and m.settings["mode"] == "auto":
                    self._all_clear(m, now)
                return
            m.live_seen = True
            m.live_occ.add(sensor)
            if m.settings["mode"] != "auto":
                return
            if occupied:
                m.off_at = None
                if m.lit:
                    m.trigger = sensor
                else:
                    self._motion_on(m, [sensor], now)
            else:
                self._all_clear(m, now)

    def _all_clear(self, m: _Light, now: datetime) -> None:
        """Start the off countdown once every sensor reports no motion."""
        if not m.lit or m.off_at is not None or any(m.occupied.values()):
            return
        delay = m.settings["off_after_s"]
        if delay == 0:
            logger.info("motion %s: all clear; off", m.cfg.id)
            self._off(m, now)
        else:
            m.off_at = now + timedelta(seconds=delay)
            logger.info("motion %s: all clear; off in %ss", m.cfg.id, delay)

    def on_strip_availability(self, mid: str, online: bool, light: str | None = None,
                              now: datetime | None = None) -> None:
        """Z2M availability of one of the motion light's lights (all, if None).
        Offline -> online means it lost power and came back: re-send its state."""
        with self._lock:
            m = self._lights.get(mid)
            if m is None:
                return
            for name in m.strip_online if light is None else [light]:
                if name in m.strip_online:
                    if online and m.strip_online[name] is False and now is not None:
                        logger.info("motion %s: %s back online; re-sending its state",
                                    mid, name)
                        m.reassert_at = now + timedelta(seconds=REJOIN_DELAY_S)
                    m.strip_online[name] = online

    def on_light_rejoined(self, mid: str, light: str, now: datetime) -> None:
        """Z2M saw one of the lights announce itself on the network, which a
        light does when it powers up (plugged back in): re-send its state,
        since it came up in its own power-on state, not Casatron's."""
        with self._lock:
            m = self._lights.get(mid)
            if m is None or light not in m.cfg.lights:
                return
            logger.info("motion %s: %s rejoined; re-sending its state", mid, light)
            m.reassert_at = now + timedelta(seconds=REJOIN_DELAY_S)

    def on_strip_state(self, mid: str, light: str, data: dict) -> None:
        """A Z2M state message of one of the motion light's lights (the strip's
        own settings: effect speed, gradient style...). Kept raw, merged."""
        with self._lock:
            m = self._lights.get(mid)
            if m is not None and light in m.strip_state:
                m.strip_state[light].update(data)

    def tick(self, now: datetime) -> None:
        with self._lock:
            for mid, payload in self._follow.due(now):
                if self._lights[mid].lit:
                    self._publish(self._lights[mid].cfg, payload)
            for m in self._lights.values():
                if m.reassert_at is not None and now >= m.reassert_at:
                    m.reassert_at = None
                    self._reassert(m, now)
                if m.off_at is not None and now >= m.off_at:
                    logger.info("motion %s: no motion for %ss; off", m.cfg.id,
                                m.settings["off_after_s"])
                    self._off(m, now)

    # -- settings ------------------------------------------------------

    def update_settings(self, mid: str, changes: dict, now: datetime,
                        source: str = "ui") -> None:
        """Validate and apply a page edit (any subset of SETTING_KEYS), persist
        it, and act on it: a mode change publishes at once, an edit to the
        look that is showing is sent now. `{"strip": {...STRIP_KEYS}}` is the
        lamp's own settings: published at once, never stored. `source` (who
        asked: "ui" or "matter") is only logged. Raises KeyError for an unknown
        id and ValueError / ConfigError on bad input, with nothing stored or
        sent."""
        m = self._lights[mid]
        if not isinstance(changes, dict) or not changes:
            raise ValueError("settings must be a non-empty object")
        unknown = set(changes) - set(SETTING_KEYS) - {"strip"}
        if unknown:
            raise ValueError(f"unknown settings {sorted(unknown)}; "
                             f"expected any of {[*SETTING_KEYS, 'strip']}")
        strip_msgs = (self._strip_messages(m, changes["strip"])
                      if "strip" in changes else [])
        kelvin_range = z2m_light.kelvin_bounds(m.cfg.mired_range())
        new = {k: validate_motion_setting(k, v, m.cfg.effects, f"motion {mid}",
                                          m.cfg.gradient, kelvin_range)
               for k, v in changes.items() if k != "strip"}
        with self._lock:
            if "strip" in changes:
                logger.info("motion %s: strip settings %s (source %s)", mid,
                            json.dumps(changes["strip"], sort_keys=True), source)
                for payload in strip_msgs:
                    self._publish(m.cfg, payload)
            if not new:
                return
            if self._store is not None:
                self._store.set_overrides(mid, _settings_json(new))
            old_mode = m.settings["mode"]
            m.settings.update(new)
            logger.info("motion %s: settings %s (source %s)", mid,
                        json.dumps(_settings_json(new), sort_keys=True), source)
            if "dark_only" in new or "dark_below_lux" in new:
                m.refused.clear()
            if m.settings["mode"] != old_mode:
                logger.info("motion %s: mode -> %s", mid, m.settings["mode"])
                self._enter_mode(m, now)
                return
            showing = self._showing_key(m)
            if showing in new and new[showing] != m.shown:
                look = new[showing]
                if (look.kind == "effect" and m.shown is not None
                        and m.shown.kind == "effect" and m.shown.effect == look.effect):
                    logger.info("motion %s: effect brightness -> %s%%", mid,
                                look.brightness_pct)
                    self._send(m, [z2m_light.Step(z2m_light.effect_brightness(
                        look.brightness_pct, ON_TRANSITION_S))], now)
                    m.shown = look
                    return
                logger.info("motion %s: showing the new %s", mid, showing)
                self._show(m, look, now)

    @staticmethod
    def _strip_messages(m: _Light, raw: object) -> list[dict]:
        """Validate a `strip` block and build its Z2M messages (the lamp
        settings first, then identify, then the identify effect). Nothing is
        sent here. Raises ValueError."""
        if not isinstance(raw, dict) or not raw:
            raise ValueError("strip settings must be a non-empty object")
        unknown = set(raw) - set(STRIP_KEYS)
        if unknown:
            raise ValueError(f"unknown strip settings {sorted(unknown)}; "
                             f"expected any of {list(STRIP_KEYS)}")

        def number(key: str) -> float | None:
            v = raw.get(key)
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float))
                                  or not math.isfinite(v)):
                raise ValueError(f"{key} must be a number, got {v!r}")
            return v

        def whole(key: str, lo: int, hi: int) -> int | None:
            v = raw.get(key)
            if v is None:
                return None
            if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
                raise ValueError(f"{key} must be {lo}..{hi}, got {v!r}")
            return v

        merged: dict = {}
        behavior = raw.get("power_on_behavior")
        pbri = whole("power_on_brightness_pct", 1, 100)
        pk = whole("power_on_kelvin", 1000, 10000)
        if behavior is not None or pbri is not None or pk is not None:
            merged.update(z2m_light.power_on(behavior, pbri, pk, m.cfg.mired_range()))
        speed = number("effect_speed")
        if speed is not None:
            merged.update(z2m_light.effect_speed(speed))
        if raw.get("effect_color") is not None:
            merged.update(z2m_light.effect_color(Color.from_hex(raw["effect_color"])))
        merged.update(z2m_light.gradient_settings(
            style=raw.get("gradient_style"), scale=number("gradient_scale"),
            offset=number("gradient_offset")))
        out = [merged] if merged else []
        if raw.get("identify") is not None:
            if raw["identify"] is not True:
                raise ValueError("identify must be true")
            out.append(z2m_light.identify())
        if raw.get("identify_effect") is not None:
            out.append(z2m_light.identify_effect(raw["identify_effect"]))
        return out

    # -- state ---------------------------------------------------------

    def state_json(self, mid: str, now: datetime) -> dict:
        with self._lock:
            m = self._lights[mid]
            online = list(m.strip_online.values())
            if any(v is False for v in online):
                strip_online = False
            elif online and all(v is True for v in online):
                strip_online = True
            else:
                strip_online = None
            strip = m.strip_state[m.cfg.lights[0]]
            out = {
                "id": m.cfg.id,
                "name": m.cfg.name,
                "mode": m.settings["mode"],
                "lit": m.lit,
                "why": self._why(m, now),
                "motion_look": m.settings["motion_look"].to_json(),
                "lock_look": m.settings["lock_look"].to_json(),
                "off_after_s": m.settings["off_after_s"],
                "off_at": m.off_at.isoformat() if m.off_at else None,
                "dark_only": m.settings["dark_only"],
                "dark_below_lux": m.settings["dark_below_lux"],
                "sensors": list(m.cfg.sensors),
                "effects": list(m.cfg.effects),
                "strip_online": strip_online,
                "shown": m.shown.to_json() if m.shown is not None else None,
                "strip": {k: strip.get(k) for k in STRIP_STATE_KEYS},
            }
            # Not a dict literal key: the payload guard test reserves `gradient`.
            out["gradient"] = m.cfg.gradient
            return out

    def _sensor_name(self, sensor: str) -> str:
        return self._sensor_names.get(sensor, sensor)

    def _why(self, m: _Light, now: datetime) -> str:
        mode = m.settings["mode"]
        if mode == "on":
            return "on · locked"
        if mode == "off":
            return "off · locked"
        if m.lit:
            if m.off_at is not None:
                left = max(0, math.ceil((m.off_at - now).total_seconds()))
                return f"on · off in {left}s"
            if m.trigger is not None:
                return f"on · motion at {self._sensor_name(m.trigger)}"
            return "on · motion"
        if m.refused:
            sensor, lux = list(m.refused.items())[-1]
            return f"off · dark-only: {lux:g} lux at {self._sensor_name(sensor)}"
        return "off · no motion"

    # -- internals (lock held) -------------------------------------------

    def _showing_key(self, m: _Light) -> str | None:
        """Which look is on the strip now: the lock-on look, the motion look
        (lit in auto), or none."""
        mode = m.settings["mode"]
        if mode == "on":
            return "lock_look"
        if mode == "auto" and m.lit:
            return "motion_look"
        return None

    def _enter_mode(self, m: _Light, now: datetime) -> None:
        m.off_at = None
        m.trigger = None
        m.refused.clear()
        mode = m.settings["mode"]
        if mode == "on":
            self._show(m, m.settings["lock_look"], now)
        elif mode == "off":
            self._off(m, now)
        else:
            # Back to auto: off, unless a sensor sees motion now (and, with
            # dark-only, it is dark there); then the normal off rule applies.
            # Only live motion: a retained `true` may be stale (its `false`
            # missed), and nothing would ever turn the strip off again.
            moving = [s for s in m.cfg.sensors if m.occupied[s] and s in m.live_occ]
            if not (moving and self._motion_on(m, moving, now)):
                self._off(m, now)

    def _dark_at(self, m: _Light, sensor: str) -> bool:
        if not m.settings["dark_only"]:
            return True
        lux = m.lux[sensor]
        # No reading yet counts as dark: never leave the stairs dark at night.
        return lux is None or lux < m.settings["dark_below_lux"]

    def _motion_on(self, m: _Light, sensors: list[str], now: datetime) -> bool:
        """Turn on at the motion look for the first of `sensors` where it is
        dark enough; record the others as refused. True if turned on."""
        for sensor in sensors:
            if self._dark_at(m, sensor):
                logger.info("motion %s: motion at %s; on", m.cfg.id, sensor)
                m.refused.clear()
                m.trigger = sensor
                self._show(m, m.settings["motion_look"], now)
                return True
            lux = m.lux[sensor]
            if sensor not in m.refused:
                logger.info("motion %s: motion at %s, %g lux (dark below %s); stays off",
                            m.cfg.id, sensor, lux, m.settings["dark_below_lux"])
            m.refused[sensor] = lux
        return False

    def _send(self, m: _Light, steps: list[z2m_light.Step], now: datetime) -> None:
        z2m_light.send(steps, m.cfg.id, now, lambda p: self._publish(m.cfg, p), self._follow)

    def _show(self, m: _Light, look: Look, now: datetime) -> None:
        running = m.shown is not None and m.shown.kind == "effect"
        self._send(m, look_steps(look, running, m.cfg.mired_range()), now)
        m.lit = True
        m.shown = look

    def _reassert(self, m: _Light, now: datetime) -> None:
        """Send what the strip should be showing now, without changing any
        state (a running off countdown keeps its time). A plain look is
        preceded by stop_hue_effect: whatever the strip powered up into, it
        may be running an effect."""
        key = self._showing_key(m)
        if key is None:
            self._send(m, off_steps(), now)
            return
        look = m.settings[key]
        self._send(m, look_steps(look, True, m.cfg.mired_range()), now)
        m.lit = True
        m.shown = look

    def _off(self, m: _Light, now: datetime) -> None:
        self._send(m, off_steps(), now)
        m.lit = False
        m.shown = None
        m.off_at = None
        m.trigger = None

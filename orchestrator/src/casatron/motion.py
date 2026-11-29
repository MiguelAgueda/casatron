"""Motion lights: on while any sensor sees motion, off a while after all clear.

Lights that follow Zigbee motion sensors. Casatron is the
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

from casatron.config import ConfigError, Look, MotionLightConfig, validate_motion_setting
from casatron.light_controller import STOP_EFFECT_PAYLOAD

logger = logging.getLogger(__name__)

ON_TRANSITION_S = 0.4    # quick, but not a hard snap
OFF_TRANSITION_S = 2.0   # a short fade so going dark is not abrupt
STARTUP_SETTLE_S = 5.0   # let retained sensor state arrive first
TICK_S = 1.0

SETTING_KEYS = ("mode", "off_after_s", "dark_only", "dark_below_lux", "motion_look",
                "lock_look")

PublishFn = Callable[[MotionLightConfig, dict], None]


# After the strip rejoins (plugged back in), wait this long before re-sending
# its state, so the command does not land while it is still booting.
REJOIN_DELAY_S = 2.0


def _brightness(pct: int) -> int:
    return max(1, int(pct * 254 / 100 + 0.5))


def look_payloads(look: Look, effect_running: bool) -> list[dict]:
    """The publishes that turn the lights on at `look`, in order. Brightness
    and colour always travel together: a brightness-only change moved the
    strip's colour temperature on its own (seen 2026-11-28). Leaving a Hue
    effect for a plain look stops the effect first, as the living room does."""
    out: list[dict] = []
    if look.kind == "effect":
        # Starting a Hue effect resets the light's brightness (colorloop
        # ignored a brightness sent with it, 2026-11-28), so the brightness
        # follows in its own publish.
        return [{"state": "ON", "effect": look.effect}, effect_brightness_payload(look)]
    if effect_running:
        out.append(dict(STOP_EFFECT_PAYLOAD))
    # Colour before brightness: Z2M applies keys in order, and a colour sent
    # after the brightness put the strip back to full (2026-11-28). The
    # living room's colour_payload uses the same order.
    p: dict = {"state": "ON"}
    if look.kind == "white":
        p["color_temp"] = int(1e6 / look.kelvin + 0.5)
    else:
        p["color"] = {"hex": look.color}
    p["brightness"] = _brightness(look.brightness_pct)
    p["transition"] = ON_TRANSITION_S
    out.append(p)
    return out


def effect_brightness_payload(look: Look) -> dict:
    """Brightness alone, for a light already running `look`'s effect: no
    state or effect key, so the effect keeps going (as the living room's
    pattern dimmer does)."""
    return {"brightness": _brightness(look.brightness_pct), "transition": ON_TRANSITION_S}


def off_payload() -> dict:
    return {"state": "OFF", "transition": OFF_TRANSITION_S}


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
        self.reassert_at: datetime | None = None   # re-send the state (strip rejoined)


class MotionController(threading.Thread):
    def __init__(self, configs: list[MotionLightConfig], publish: PublishFn, clock,
                 store=None, sensor_names: dict[str, str] | None = None):
        super().__init__(daemon=True, name="motion")
        self._store = store
        self._sensor_names = dict(sensor_names or {})
        self._lights = {c.id: _Light(c, self._load_settings(c)) for c in configs}
        self._publish = publish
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
                settings[key] = validate_motion_setting(key, raw, cfg.effects,
                                                        f"motion {cfg.id} stored")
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
                    self._show(m, m.settings["lock_look"])
                elif mode == "off":
                    logger.info("motion %s: startup, locked off", m.cfg.id)
                    self._off(m)
                elif m.live_seen:
                    # A live report arrived during the settle window. If it lit
                    # the strip, leave it; otherwise make sure it is off (it
                    # may still be lit from before the restart).
                    if not m.lit:
                        logger.info("motion %s: startup, no live motion; off", m.cfg.id)
                        self._off(m)
                elif any(m.occupied.values()):
                    m.lit = True
                    m.off_at = now + timedelta(seconds=m.settings["off_after_s"])
                    logger.info("motion %s: startup, last report was motion; off at %s",
                                m.cfg.id, m.off_at.isoformat(timespec="seconds"))
                else:
                    logger.info("motion %s: startup, no motion; off", m.cfg.id)
                    self._off(m)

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
                    self._motion_on(m, [sensor])
            else:
                self._all_clear(m, now)

    def _all_clear(self, m: _Light, now: datetime) -> None:
        """Start the off countdown once every sensor reports no motion."""
        if not m.lit or m.off_at is not None or any(m.occupied.values()):
            return
        delay = m.settings["off_after_s"]
        if delay == 0:
            logger.info("motion %s: all clear; off", m.cfg.id)
            self._off(m)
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

    def tick(self, now: datetime) -> None:
        with self._lock:
            for m in self._lights.values():
                if m.reassert_at is not None and now >= m.reassert_at:
                    m.reassert_at = None
                    self._reassert(m)
                if m.off_at is not None and now >= m.off_at:
                    logger.info("motion %s: no motion for %ss; off", m.cfg.id,
                                m.settings["off_after_s"])
                    self._off(m)

    # -- settings ------------------------------------------------------

    def update_settings(self, mid: str, changes: dict, now: datetime) -> None:
        """Validate and apply a page edit (any subset of SETTING_KEYS), persist
        it, and act on it: a mode change publishes at once, an edit to the
        look that is showing is sent now. Raises KeyError for an unknown id and
        ValueError / ConfigError on bad input, with nothing stored or sent."""
        m = self._lights[mid]
        if not isinstance(changes, dict) or not changes:
            raise ValueError("settings must be a non-empty object")
        unknown = set(changes) - set(SETTING_KEYS)
        if unknown:
            raise ValueError(f"unknown settings {sorted(unknown)}; "
                             f"expected any of {list(SETTING_KEYS)}")
        new = {k: validate_motion_setting(k, v, m.cfg.effects, f"motion {mid}")
               for k, v in changes.items()}
        with self._lock:
            if self._store is not None:
                self._store.set_overrides(mid, _settings_json(new))
            old_mode = m.settings["mode"]
            m.settings.update(new)
            logger.info("motion %s: settings %s", mid,
                        json.dumps(_settings_json(new), sort_keys=True))
            if "dark_only" in new or "dark_below_lux" in new:
                m.refused.clear()
            if m.settings["mode"] != old_mode:
                logger.info("motion %s: mode -> %s", mid, m.settings["mode"])
                self._enter_mode(m)
                return
            showing = self._showing_key(m)
            if showing in new and new[showing] != m.shown:
                look = new[showing]
                if (look.kind == "effect" and m.shown is not None
                        and m.shown.kind == "effect" and m.shown.effect == look.effect):
                    logger.info("motion %s: effect brightness -> %s%%", mid,
                                look.brightness_pct)
                    self._publish(m.cfg, effect_brightness_payload(look))
                    m.shown = look
                    return
                logger.info("motion %s: showing the new %s", mid, showing)
                self._show(m, look)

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
            return {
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
            }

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

    def _enter_mode(self, m: _Light) -> None:
        m.off_at = None
        m.trigger = None
        m.refused.clear()
        mode = m.settings["mode"]
        if mode == "on":
            self._show(m, m.settings["lock_look"])
        elif mode == "off":
            self._off(m)
        else:
            # Back to auto: off, unless a sensor sees motion now (and, with
            # dark-only, it is dark there); then the normal off rule applies.
            # Only live motion: a retained `true` may be stale (its `false`
            # missed), and nothing would ever turn the strip off again.
            moving = [s for s in m.cfg.sensors if m.occupied[s] and s in m.live_occ]
            if not (moving and self._motion_on(m, moving)):
                self._off(m)

    def _dark_at(self, m: _Light, sensor: str) -> bool:
        if not m.settings["dark_only"]:
            return True
        lux = m.lux[sensor]
        # No reading yet counts as dark: never leave the stairs dark at night.
        return lux is None or lux < m.settings["dark_below_lux"]

    def _motion_on(self, m: _Light, sensors: list[str]) -> bool:
        """Turn on at the motion look for the first of `sensors` where it is
        dark enough; record the others as refused. True if turned on."""
        for sensor in sensors:
            if self._dark_at(m, sensor):
                logger.info("motion %s: motion at %s; on", m.cfg.id, sensor)
                m.refused.clear()
                m.trigger = sensor
                self._show(m, m.settings["motion_look"])
                return True
            lux = m.lux[sensor]
            if sensor not in m.refused:
                logger.info("motion %s: motion at %s, %g lux (dark below %s); stays off",
                            m.cfg.id, sensor, lux, m.settings["dark_below_lux"])
            m.refused[sensor] = lux
        return False

    def _show(self, m: _Light, look: Look) -> None:
        running = m.shown is not None and m.shown.kind == "effect"
        for payload in look_payloads(look, effect_running=running):
            self._publish(m.cfg, payload)
        m.lit = True
        m.shown = look

    def _reassert(self, m: _Light) -> None:
        """Send what the strip should be showing now, without changing any
        state (a running off countdown keeps its time). A plain look is
        preceded by stop_hue_effect: whatever the strip powered up into, it
        may be running an effect."""
        key = self._showing_key(m)
        if key is None:
            self._publish(m.cfg, off_payload())
            return
        look = m.settings[key]
        for payload in look_payloads(look, effect_running=True):
            self._publish(m.cfg, payload)
        m.lit = True
        m.shown = look

    def _off(self, m: _Light) -> None:
        self._publish(m.cfg, off_payload())
        m.lit = False
        m.shown = None
        m.off_at = None
        m.trigger = None

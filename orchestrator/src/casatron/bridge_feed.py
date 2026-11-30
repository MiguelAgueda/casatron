"""The Matter bridge's feed: every exposed device's inventory and state, plus
the raw remote events, behind one version counter (spec 8.1).

`GET /api/bridge/devices?after=&wait=` serves `BridgeFeed.wait`. The feed is
rebuilt by `poke()`: MqttClient calls it after every dispatch, web.py after
every mutating request, and a ticker every TICK_S (temperatures going stale,
timers elapsing). The version moves only when the serialised device list
differs, or when a remote event is added. No controller module knows the feed
exists; bind_light_groups hands it the raw remote actions.

Both the version and the event `seq` start from the wall clock in ms, so
neither appears to go backwards across a Casatron restart (the bridge
long-polls with the last version it saw and drops events with a seq it has
already passed).

The device builders are module functions, pure over the state they are
given. The dicts here are feed state for the bridge, not Z2M payloads
(tests/test_z2m_light.py lists this module in NOT_PAYLOADS).
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from datetime import datetime
from typing import Any

from casatron.color import display_of
from casatron.config import (
    DEFAULT_MIRED_RANGE,
    DESIRED_FIELDS,
    Config,
    MatterConfig,
    MotionLightConfig,
    command_mode,
    pretty_name,
)
from casatron.lights import LightGroup, LightRegistry
from casatron.registry import Registry, Unit
from casatron.sensors import MOTION_SENSITIVITIES, SensorRegistry, SensorState

logger = logging.getLogger(__name__)

EVENTS_MAX = 50      # remote events kept for the bridge
WAIT_MAX_S = 30      # longest long-poll
TICK_S = 1.0         # ticker poke period

# The Hue dimmer's buttons in physical order (Z2M action prefixes).
REMOTE_BUTTONS = ("on", "up", "down", "off")


def _wall_ms() -> int:
    return int(time.time() * 1000)


def _on(state: dict) -> bool | None:
    return {"ON": True, "OFF": False}.get(state.get("state"))


def _pct(raw: object) -> int | None:
    """Z2M brightness (1..254) as a whole percent, never 0 for a lit level."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return max(1, int(raw * 100 / 254 + 0.5)) if raw > 0 else 0


def _num(raw: object) -> float | int | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return raw


def _str(raw: object) -> str | None:
    return raw if isinstance(raw, str) else None


def _iso(at: datetime | None) -> str | None:
    return at.isoformat() if at is not None else None


def _common(values: list) -> Any:
    """The value every item shares, else None (also for no items)."""
    if not values:
        return None
    first = values[0]
    return first if all(v == first for v in values[1:]) else None


def _any_of(values: list[bool | None]) -> bool | None:
    """True if any value is, False only if every value is (reachable / on
    when any lamp is), else unknown."""
    if any(v is True for v in values):
        return True
    if values and all(v is False for v in values):
        return False
    return None


# -- device builders ---------------------------------------------------------

def light_device(group: LightGroup, light: str, lights: Any, matter: MatterConfig) -> dict:
    """One lamp of a light group. `lights` is the LightController (None: no
    per-lamp records). Z2M's own state gives on/level/colour and the lamp's
    settings; Casatron's records give the effect, gradient and power-on
    level/white it sent."""
    st = group.light_state.get(light) or {}
    hex_, kelvin = display_of(st)
    capable = light in group.cfg.gradient_lights
    lo, hi = group.cfg.mired_range(light)
    if lights is not None:
        effect = lights.lamp_effect(group.id, light)
        gradient = lights.lamp_gradient(group.id, light)
        power = lights.power_on_record(group.id, light)
    else:
        effect, gradient, power = "none", None, {"brightness_pct": None, "kelvin": None}
    return {
        "id": f"{group.id}/{light}",
        "kind": "light",
        "group": group.id,
        "name": group.cfg.display_name(light),
        "online": group.device_online.get(light),
        "on": _on(st),
        "brightness_pct": _pct(st.get("brightness")),
        "hex": hex_,
        "kelvin": kelvin,
        "effect": effect,
        "effects": list(group.cfg.effects.get(light, ())),
        "gradient": list(gradient) if gradient else None,
        "gradient_stops": matter.gradient_stops if capable else None,
        "gradient_capable": capable,
        "power_on_behavior": _str(st.get("power_on_behavior")),
        "power_on_brightness_pct": power["brightness_pct"],
        "power_on_kelvin": power["kelvin"],
        "effect_speed": _num(st.get("effect_speed")),
        "effect_color": _str(st.get("effect_color")),
        "gradient_style": _str(st.get("gradient_style")) if capable else None,
        "gradient_scale": _num(st.get("gradient_scale")) if capable else None,
        "gradient_offset": _num(st.get("gradient_offset")) if capable else None,
        "mired_min": lo,
        "mired_max": hi,
    }


def group_device(group: LightGroup, lights: Any, matter: MatterConfig) -> dict:
    """The whole group. On/level/colour come from Z2M's group state (ON when
    any lamp is); a lamp setting shows only while every lamp agrees. The
    effect is the one effect any lamp runs (lamps that cannot run it show its
    fallback colour); the effect list is the union of the lamps'. The mired
    range spans every lamp's (each lamp clamps to its own)."""
    names = group.cfg.lights
    lamps = [light_device(group, n, lights, matter) for n in names]
    st = group.group_state
    hex_, kelvin = display_of(st)
    on = _on(st)
    if on is None:
        on = _any_of([d["on"] for d in lamps])
    capable = bool(names) and all(n in group.cfg.gradient_lights for n in names)
    running = list(dict.fromkeys(d["effect"] for d in lamps if d["effect"] != "none"))
    ranges = [group.cfg.mired_range(n) for n in names] or [DEFAULT_MIRED_RANGE]

    def common(key: str) -> Any:
        return _common([d[key] for d in lamps])

    return {
        "id": group.id,
        "kind": "light_group",
        "name": group.name,
        "online": _any_of([d["online"] for d in lamps]),
        "on": on,
        "brightness_pct": _pct(st.get("brightness")),
        "hex": hex_,
        "kelvin": kelvin,
        "effect": running[0] if len(running) == 1 else "none",
        "effects": list(dict.fromkeys(e for d in lamps for e in d["effects"])),
        "gradient": common("gradient") if capable else None,
        "gradient_stops": matter.gradient_stops if capable else None,
        "gradient_capable": capable,
        "power_on_behavior": common("power_on_behavior"),
        "power_on_brightness_pct": common("power_on_brightness_pct"),
        "power_on_kelvin": common("power_on_kelvin"),
        "effect_speed": common("effect_speed"),
        "effect_color": common("effect_color"),
        "gradient_style": common("gradient_style") if capable else None,
        "gradient_scale": common("gradient_scale") if capable else None,
        "gradient_offset": common("gradient_offset") if capable else None,
        "mired_min": min(r[0] for r in ranges),
        "mired_max": max(r[1] for r in ranges),
    }


def motion_device(state: dict, mcfg: MotionLightConfig, matter: MatterConfig) -> dict:
    """A motion light from MotionController.state_json (its countdown text and
    off time are left out: they change every second)."""
    capable = bool(state["gradient"])
    lo, hi = mcfg.mired_range()
    return {
        "id": state["id"],
        "kind": "motion_light",
        "name": state["name"],
        "online": state["strip_online"],
        "mode": state["mode"],
        "lit": state["lit"],
        "effects": list(state["effects"]),
        "lock_look": state["lock_look"],
        "motion_look": state["motion_look"],
        "shown": state["shown"],
        "gradient_capable": capable,
        "gradient_stops": matter.gradient_stops if capable else None,
        "mired_min": lo,
        "mired_max": hi,
        "strip": dict(state["strip"]),
    }


def sensor_device(s: SensorState, now: datetime) -> dict:
    t = s.temperature
    return {
        "id": s.id,
        "kind": "sensor",
        "name": s.name,
        "online": s.online,
        "occupancy": s.occupancy,
        "lux": s.illuminance,
        "temp_c": None if t is None or s.temperature_stale(now) else t.value_c,
        "battery": s.battery,
        "occupancy_timeout": s.occupancy_timeout,
        "motion_sensitivity": s.motion_sensitivity,
        "led_indication": s.led_indication,
        "motion_sensitivities": list(MOTION_SENSITIVITIES),
    }


def ac_device(unit: Unit, now: datetime, awaiting: bool, matter: MatterConfig) -> dict:
    """An AC unit. `state` is the node-confirmed mirror (None for a field it
    never reported), `desired` Casatron's record as the next command would
    build on it; ESPHome's "heat_cool" reads as "auto" in both. Timer minutes
    are read only next to a visible timer, as the page does."""
    reading = unit.source_reading()
    state = {f: unit.state.get(f) for f in DESIRED_FIELDS}
    state["mode"] = command_mode(state["mode"])
    full = unit.full_state({})
    desired = {f: full[f] for f in DESIRED_FIELDS}
    desired["mode"] = command_mode(desired["mode"])
    off_at = unit.off_timer(now)
    plan = unit.wake_plan(now)
    if plan is not None and plan.started(now) and off_at is None:
        # The AC started itself on the plan: it is running on an off timer.
        off_at = plan.off_at
    return {
        "id": unit.id,
        "kind": "ac",
        "name": unit.name,
        "online": unit.available,
        "features": list(unit.cfg.features),
        "state": state,
        "desired": desired,
        "awaiting": awaiting,
        "last_active_mode": command_mode(unit.last_active_mode()),
        "temp_c": None if reading is None or unit.temp_stale(now) else reading.value_c,
        "off_timer": ({"at": off_at.isoformat(), "minutes": unit.timer_minutes("off")}
                      if off_at is not None else None),
        "on_timer": ({"at": plan.on_at.isoformat(), "minutes": unit.timer_minutes("on"),
                      "off_at": plan.off_at.isoformat() if plan.has_off_time else None}
                     if plan is not None and not plan.started(now) else None),
        "off_timer_presets_min": list(matter.ac_off_timer_presets_min),
        "extras_seen": unit.extras_seen,
    }


def remote_device(group: LightGroup) -> dict:
    remote = group.cfg.remote
    return {
        "id": remote,
        "kind": "remote",
        "name": pretty_name(remote),
        "online": group.remote_online,
        "battery": group.remote_battery,
        "buttons": list(REMOTE_BUTTONS),
    }


# -- the feed ------------------------------------------------------------------

def _serialise(devices: list[dict]) -> str:
    return json.dumps(devices, sort_keys=True, separators=(",", ":"))


class BridgeFeed:
    def __init__(self, cfg: Config, registry: Registry, verifier: Any, clock: Any, *,
                 light_registry: LightRegistry | None = None, lights: Any = None,
                 sensors: SensorRegistry | None = None, motion: Any = None,
                 version_seed: int | None = None) -> None:
        """`verifier` needs `is_awaiting(unit_id)`; `lights` is the
        LightController (lamp_effect / lamp_gradient / power_on_record);
        `motion` the MotionController (ids / state_json)."""
        self._cfg = cfg
        self._matter = cfg.matter
        self._registry = registry
        self._verifier = verifier
        self._clock = clock
        self._light_registry = light_registry
        self._lights = lights
        self._sensors = sensors if sensors is not None else registry.sensors
        self._motion = motion
        self._motion_cfgs = {m.id: m for m in cfg.motion_lights}
        seed = _wall_ms() if version_seed is None else int(version_seed)
        # _build_lock serialises rebuilds (so an older build never replaces
        # a newer one); _cond guards what wait() and snapshot() read. A
        # rebuild calls into the controllers, which take their own locks;
        # none of them ever calls back into the feed.
        self._build_lock = threading.Lock()
        self._cond = threading.Condition()
        self._failing: set[str] = set()
        self._version = seed
        self._seq = seed
        self._events: deque[dict] = deque(maxlen=EVENTS_MAX)
        self._devices = self._build()
        self._serial = _serialise(self._devices)
        self._stop_event = threading.Event()
        self._stopped = False   # under _cond: wait() returns at once
        self._thread: threading.Thread | None = None

    # -- state ---------------------------------------------------------

    def poke(self) -> None:
        """Rebuild the device list; bump the version only if it changed."""
        with self._build_lock:
            devices = self._build()
            serial = _serialise(devices)
            if serial == self._serial:
                return
            self._serial = serial
            with self._cond:
                self._devices = devices
                self._version += 1
                self._cond.notify_all()

    def add_remote_event(self, device: str, action: str, at: datetime) -> None:
        """A live (not retained) remote action, raw as Z2M named it."""
        if device in self._matter.exclude:
            return
        with self._cond:
            self._seq += 1
            self._events.append({"seq": self._seq, "device": device, "action": action,
                                 "at": at.isoformat()})
            self._version += 1
            self._cond.notify_all()

    def snapshot(self) -> dict:
        with self._cond:
            return self._snapshot_locked()

    def wait(self, after: int, timeout_s: float) -> dict:
        """The feed once its version differs from `after`, or after
        `timeout_s` as it stands. A version ahead of this run's counter (a
        client that remembers a run whose clock was ahead) differs too, so it
        is answered at once. Once stop() ran (shutdown), it answers at once
        with the feed as it stands."""
        with self._cond:
            if timeout_s > 0:
                self._cond.wait_for(lambda: self._stopped or self._version != after,
                                    timeout=timeout_s)
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict:
        return {"version": self._version, "layout": self._matter.layout,
                "devices": self._devices, "events": list(self._events)}

    # -- ticker --------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="bridge-feed")
        self._thread.start()

    def stop(self) -> None:
        """Stop the ticker and wake every waiting long-poll. Called at SIGTERM
        (FeedWakingServer), before uvicorn's graceful shutdown, which waits
        for in-flight requests: a parked poll would hold it up to WAIT_MAX_S."""
        self._stop_event.set()
        with self._cond:
            self._stopped = True
            self._cond.notify_all()

    def _run(self) -> None:
        while not self._stop_event.is_set():
            self._clock.sleep(TICK_S)
            if self._stop_event.is_set():
                break
            try:
                self.poke()
            except Exception:
                logger.exception("bridge feed tick failed")

    # -- building ------------------------------------------------------

    def _build(self) -> list[dict]:
        now = self._clock.now()
        m = self._matter
        out: list[dict] = []

        def add(dev_id: str, build) -> None:
            if dev_id in m.exclude:
                return
            try:
                out.append(build())
            except Exception:
                # Left out, like a broken group on the page; logged once per
                # failure run, not every tick.
                if dev_id not in self._failing:
                    logger.exception("bridge feed: cannot build %s; omitted", dev_id)
                self._failing.add(dev_id)
                return
            self._failing.discard(dev_id)

        groups = self._light_registry.groups if self._light_registry is not None else []
        for g in groups:
            for n in g.cfg.lights:
                add(f"{g.id}/{n}", lambda g=g, n=n: light_device(g, n, self._lights, m))
            add(g.id, lambda g=g: group_device(g, self._lights, m))
        for mid in self._motion.ids if self._motion is not None else []:
            add(mid, lambda mid=mid: motion_device(self._motion.state_json(mid, now),
                                                   self._motion_cfgs[mid], m))
        for sid in self._sensors.ids:
            add(sid, lambda sid=sid: sensor_device(self._sensors.get(sid), now))
        for u in self._registry.units:
            add(u.id, lambda u=u: ac_device(u, now, self._verifier.is_awaiting(u.id), m))
        remotes: set[str] = set()
        for g in groups:
            if g.cfg.remote is not None and g.cfg.remote not in remotes:
                remotes.add(g.cfg.remote)
                add(g.cfg.remote, lambda g=g: remote_device(g))
        return out

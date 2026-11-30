"""Load and validate the YAML config file into typed, immutable objects.

The config file defines defaults; runtime edits from the UI persist to SQLite
(see store.py) as flat override keys and win over the file on restart.
"""
from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field
from datetime import time as dtime
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from casatron.house import House

VALID_SCHEDULE_MODES = {"cool", "heat"}
VALID_COMMAND_MODES = {"off", "cool", "heat", "fan_only", "dry", "auto"}
VALID_FAN_MODES = {"auto", "low", "medium", "high"}
# A fan command also accepts turbo; the schedule and wake plan keep VALID_FAN_MODES.
VALID_COMMAND_FAN_MODES = VALID_FAN_MODES | {"turbo"}
VALID_SWING_MODES = {"off", "vertical", "horizontal", "both"}


def command_mode(mode: str | None) -> str | None:
    """A mode as the node reports it, in command terms: ESPHome's MQTT
    climate reports the "auto" command back as "heat_cool"."""
    return "auto" if mode == "heat_cool" else mode

# The climate state every published command carries in full, in this order.
# Casatron owns it (persisted per unit); the node never fills in a field from
# its own memory, so a frame can only ever contain what Casatron decided.
# The last seven are on/off IR flags that seed False.
EXTRA_FIELDS = ("quiet", "sleep", "powerful", "econo", "breeze", "display", "ion")
DESIRED_FIELDS = ("mode", "target_c", "fan", "swing") + EXTRA_FIELDS
# The three IR flags that share one "fan special" field on the wire.
FAN_SPECIAL_FIELDS = ("powerful", "breeze", "econo")
# Per-unit capabilities the Matter bridge may expose (units[].features).
AC_FEATURES = ("turbo", "quiet", "sleep", "powerful", "econo", "breeze", "display",
               "ion", "clean", "on_timer", "off_timer")
DEFAULT_AC_FEATURES = ("turbo", "quiet", "sleep", "on_timer", "off_timer")
SETPOINT_MIN_C = 16.0
SETPOINT_MAX_C = 30.0

# The AC's own off timer: 10-minute resolution (it floors), never accepted
# below 10 minutes, never longer than 24 hours. Lives here rather than in
# scheduler.py because web.py serves the manual "off in N minutes" control
# and must not import the scheduler.
OFF_TIMER_STEP_MIN = 10
OFF_TIMER_MIN_MIN = 10
OFF_TIMER_MAX_MIN = 1440
# The off timer is sent on a second frame after ON: the AC must already be
# running to accept it. Long enough for the ON frame to land and be acted on.
OFF_TIMER_FOLLOWUP_DELAY_S = 5.0


def round_timer_min(minutes: float) -> int:
    """Minutes rounded to the AC's 10-minute timer step, half up.

    The AC floors whatever it is sent, so a value is always a whole step;
    rounding to the nearest keeps the effective time as close as possible to
    the one asked for. round() would make 45 into 40 (half to even).
    """
    return int((minutes + OFF_TIMER_STEP_MIN / 2) // OFF_TIMER_STEP_MIN) * OFF_TIMER_STEP_MIN


def whole_c(value) -> float:
    """Snap a setpoint to the AC's whole-°C resolution, half away from zero.

    Mirrors the firmware's std::lround (samsung_aqv.cpp), so what Casatron
    records and awaits is exactly what goes out on IR. Python's round() is
    half-to-even (26.5 -> 26) and would disagree with the firmware (-> 27).
    """
    return float(math.floor(float(value) + 0.5))


# Ambient light limits (see the ambient-lights plan, Global Constraints).
KELVIN_MIN = 2000
KELVIN_MAX = 6500
ON_OFFSET_MIN_MIN = 0
ON_OFFSET_MAX_MIN = 90
END_TIME_EARLIEST = dtime(12, 0)
GLIDE_CURVES = ("linear", "even")
MIN_GLIDE_MAX_MIN = 240
OFF_AFTER_MAX_S = 3600

# Unit temperature sources besides the tracked Zigbee sensors' names.
TEMP_SOURCE_NODE = "node"
TEMP_SOURCE_NONE = "none"


class ConfigError(Exception):
    """Raised when config.yaml is missing, malformed, or invalid."""


@dataclass(frozen=True)
class MqttConfig:
    host: str
    port: int
    username: str
    password: str


@dataclass(frozen=True)
class WebConfig:
    bind: str
    port: int


@dataclass(frozen=True)
class TempGateConfig:
    enabled: bool
    above_c: float


@dataclass(frozen=True)
class ScheduleConfig:
    enabled: bool
    on_time: dtime
    off_time: dtime
    mode: str
    setpoint_c: float
    fan: str
    temp_gate: TempGateConfig


@dataclass(frozen=True)
class UnitConfig:
    id: str
    name: str
    climate_object_id: str
    # None == a "remote-only" unit: Casatron commands the AC but no sensor
    # reports its room temperature. Set explicitly with `temp_sensor_object_id:
    # null`; omitting the key keeps the default, so existing configs are
    # unaffected.
    temp_sensor_object_id: str | None
    schedule: ScheduleConfig
    # "node" | "none" | a tracked sensor id; None = "node" if the unit has a
    # node sensor, else "none" (see Unit.temp_source).
    temp_source: str | None = None
    features: tuple[str, ...] = DEFAULT_AC_FEATURES


@dataclass(frozen=True)
class Location:
    lat: float
    lon: float


@dataclass(frozen=True)
class LadderEnd:
    brightness_pct: int
    kelvin: int


@dataclass(frozen=True)
class LadderConfig:
    bright: LadderEnd
    soft: LadderEnd


@dataclass(frozen=True)
class LightScheduleConfig:
    enabled: bool
    on_offset_min: int
    end_time: dtime
    curve: str = "linear"        # GLIDE_CURVES; see ladder.glide_shape
    min_glide_min: int = 0       # 0 = off; else the glide lasts at least this long


@dataclass(frozen=True)
class LightGroupConfig:
    id: str
    name: str
    z2m_group: str
    lights: tuple[str, ...]
    remote: str | None
    ladder: LadderConfig
    schedule: LightScheduleConfig
    remote_power: str = "binding"
    light_names: dict[str, str] = field(default_factory=dict, hash=False)
    # Lights that show several colors at once (Hue gradient), and the Hue
    # built-in effects each light really runs (Z2M lists every effect for
    # every Hue light, so this is measured, not discovered).
    gradient_lights: tuple[str, ...] = ()
    effects: dict[str, tuple[str, ...]] = field(default_factory=dict, hash=False)
    # Per-light colour temperature range in mireds (default 153..500).
    color_temp_ranges: dict[str, tuple[int, int]] = field(default_factory=dict, hash=False)

    def mired_range(self, light: str) -> tuple[int, int]:
        return self.color_temp_ranges.get(light, DEFAULT_MIRED_RANGE)

    def runs_effect(self, light: str, effect: str) -> bool:
        return effect in self.effects.get(light, ())

    def display_name(self, light: str) -> str:
        if light in self.light_names:
            return self.light_names[light]
        return pretty_name(light)


DEFAULT_MIRED_RANGE = (153, 500)
MIRED_ABS_MIN = 50
MIRED_ABS_MAX = 1000


def _mired_range(raw: object, ctx: str) -> tuple[int, int]:
    """A `color_temp_range: [min, max]` in mireds."""
    if (not isinstance(raw, (list, tuple)) or len(raw) != 2
            or not all(isinstance(x, int) and not isinstance(x, bool) for x in raw)):
        raise ConfigError(f"{ctx}: expected [min, max] mireds, got {raw!r}")
    lo, hi = raw
    if not MIRED_ABS_MIN <= lo < hi <= MIRED_ABS_MAX:
        raise ConfigError(f"{ctx}: need {MIRED_ABS_MIN} <= min < max <= {MIRED_ABS_MAX}, "
                          f"got {raw!r}")
    return (lo, hi)


def pretty_name(friendly: str) -> str:
    """A Z2M friendly name as a display name: "stairs_motion_top" -> "Stairs motion top"."""
    text = friendly.replace("_", " ")
    return text[:1].upper() + text[1:]


LOOK_KINDS = ("white", "color", "effect", "gradient")
GRADIENT_COLORS_MIN = 2
GRADIENT_COLORS_MAX = 9
MOTION_MODES = ("auto", "on", "off")
DARK_BELOW_LUX_MAX = 1000
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


@dataclass(frozen=True)
class Look:
    """What a motion light shows when on: a white (`kelvin`), a colour
    (`color`, "#rrggbb"), a Hue built-in effect (`effect`) or a gradient
    (`colors`, 2..9 "#rrggbb" along the strip), at a brightness.
    Only the field of its kind is set."""
    kind: str
    brightness_pct: int
    kelvin: int | None = None
    color: str | None = None
    effect: str | None = None
    colors: tuple[str, ...] | None = None

    def to_json(self) -> dict:
        field_name = {"white": "kelvin", "color": "color", "effect": "effect",
                      "gradient": "colors"}[self.kind]
        value = getattr(self, field_name)
        return {"kind": self.kind, "brightness_pct": self.brightness_pct,
                field_name: list(value) if self.kind == "gradient" else value}


def _all_hue_effects() -> tuple[str, ...]:
    from casatron.patterns import HUE_EFFECTS  # late: patterns -> color -> ladder -> config
    return HUE_EFFECTS


@dataclass(frozen=True)
class MotionLightConfig:
    """Lights that are on while any of their sensors sees motion, and off
    `off_after_s` after every sensor has reported no motion (mode "auto"), or
    locked on at `lock_look` / locked off (modes "on" / "off")."""
    id: str
    name: str
    lights: tuple[str, ...]
    sensors: tuple[str, ...]
    off_after_s: int = 30
    motion_look: Look = Look("white", 10, kelvin=2200)
    mode: str = "auto"
    lock_look: Look = Look("white", 100, kelvin=2700)
    dark_only: bool = False
    dark_below_lux: int = 10
    # The Hue effects the strip really runs (offered for both looks).
    effects: tuple[str, ...] = field(default_factory=_all_hue_effects)
    color_temp_range: tuple[int, int] | None = None
    gradient: bool = False   # the strip is a Hue gradient light: gradient looks allowed

    def mired_range(self) -> tuple[int, int]:
        return self.color_temp_range or DEFAULT_MIRED_RANGE


MATTER_LAYOUTS = ("plain", "composed", "flat")  # plain: one SmartThings tile per device
MATTER_GRADIENT_STOPS_MIN = 2
MATTER_GRADIENT_STOPS_MAX = 9


@dataclass(frozen=True)
class MatterConfig:
    """The optional `matter:` block: what the SmartThings Matter bridge sees.
    Disabled by default; the /api/bridge/* routes are 404 until enabled."""
    enabled: bool = False
    exclude: tuple[str, ...] = ()           # Casatron ids kept out of the bridge
    layout: str = "plain"                   # MATTER_LAYOUTS
    gradient_stops: int = 5                 # per gradient lamp
    ac_off_timer_presets_min: tuple[int, ...] = ()  # extra one-tap "off in N" switches


@dataclass(frozen=True)
class Config:
    mqtt: MqttConfig
    timezone: ZoneInfo
    web: WebConfig
    units: list[UnitConfig]
    db_path: str
    log_file: str | None
    location: Location | None = None
    light_groups: list[LightGroupConfig] = field(default_factory=list)
    house: House | None = None
    motion_lights: list[MotionLightConfig] = field(default_factory=list)
    # Z2M friendly name -> display name, from the optional `sensors:` map.
    sensor_names: dict[str, str] = field(default_factory=dict)
    matter: MatterConfig = MatterConfig()


def tracked_sensor_ids(sensor_names: dict[str, str],
                       motion_lights: list[MotionLightConfig]) -> list[str]:
    """Every Zigbee sensor Casatron records: the `sensors:` map in its order,
    then each motion light's sensors not already listed."""
    ids = list(sensor_names)
    for m in motion_lights:
        ids.extend(s for s in m.sensors if s not in ids)
    return ids


def parse_hhmm(raw: object, ctx: str) -> dtime:
    if not isinstance(raw, str):
        raise ConfigError(f"{ctx}: expected 'HH:MM' string, got {raw!r}")
    parts = raw.split(":")
    try:
        if len(parts) != 2:
            raise ValueError
        return dtime(int(parts[0]), int(parts[1]))
    except ValueError:
        raise ConfigError(f"{ctx}: invalid time {raw!r}, expected HH:MM") from None


def validate_setpoint(value: object, ctx: str) -> float:
    try:
        v = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ConfigError(f"{ctx}: setpoint must be a number, got {value!r}") from None
    if not SETPOINT_MIN_C <= v <= SETPOINT_MAX_C:
        raise ConfigError(f"{ctx}: setpoint {v} outside {SETPOINT_MIN_C}-{SETPOINT_MAX_C}")
    return v


def _schedule(raw: dict, ctx: str) -> ScheduleConfig:
    gate_raw = raw.get("temp_gate") or {}
    mode = raw.get("mode", "cool")
    if mode not in VALID_SCHEDULE_MODES:
        raise ConfigError(f"{ctx}: schedule mode {mode!r} not in {sorted(VALID_SCHEDULE_MODES)}")
    fan = raw.get("fan", "auto")
    if fan not in VALID_FAN_MODES:
        raise ConfigError(f"{ctx}: fan {fan!r} not in {sorted(VALID_FAN_MODES)}")
    return ScheduleConfig(
        enabled=bool(raw.get("enabled", False)),
        on_time=parse_hhmm(raw.get("on_time", "22:30"), f"{ctx}.on_time"),
        off_time=parse_hhmm(raw.get("off_time", "07:00"), f"{ctx}.off_time"),
        mode=mode,
        setpoint_c=validate_setpoint(raw.get("setpoint_c", 22), ctx),
        fan=fan,
        temp_gate=TempGateConfig(
            enabled=bool(gate_raw.get("enabled", False)),
            above_c=float(gate_raw.get("above_c", 24.0)),
        ),
    )


def _int_in(raw: object, lo: int, hi: int, ctx: str) -> int:
    # bool is an int subclass; reject it so `steps: true` is not silently 1.
    if (isinstance(raw, bool) or not isinstance(raw, (int, float))
            or not math.isfinite(raw) or raw != int(raw)):
        raise ConfigError(f"{ctx}: expected an integer, got {raw!r}")
    v = int(raw)
    if not lo <= v <= hi:
        raise ConfigError(f"{ctx}: {v} outside {lo}-{hi}")
    return v


def _ladder_end(raw: object, default: LadderEnd, ctx: str) -> LadderEnd:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{ctx}: expected a mapping, got {raw!r}")
    return LadderEnd(
        brightness_pct=_int_in(raw.get("brightness_pct", default.brightness_pct),
                               1, 100, f"{ctx}.brightness_pct"),
        kelvin=_int_in(raw.get("kelvin", default.kelvin),
                       KELVIN_MIN, KELVIN_MAX, f"{ctx}.kelvin"),
    )


def validate_ladder(raw: dict, ctx: str) -> LadderConfig:
    """Apply defaults for missing keys and validate; raises ConfigError."""
    raw = raw or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{ctx}: expected a mapping, got {raw!r}")
    bright = _ladder_end(raw.get("bright"), LadderEnd(100, 4000), f"{ctx}.bright")
    soft = _ladder_end(raw.get("soft"), LadderEnd(25, 2200), f"{ctx}.soft")
    if bright.kelvin <= soft.kelvin:
        raise ConfigError(f"{ctx}: bright kelvin {bright.kelvin} must be whiter "
                          f"(greater) than soft kelvin {soft.kelvin}")
    if bright.brightness_pct < soft.brightness_pct:
        raise ConfigError(f"{ctx}: bright brightness {bright.brightness_pct}% must be "
                          f"at least soft brightness {soft.brightness_pct}%")
    if "steps" in raw:
        # Retired 2026-11-07: the app's slider is continuous and a remote or
        # +/- press moves a fixed 10% (ladder.PRESS_STEPS). Old configs load.
        logger.warning("%s.steps is no longer used; remove it from the config", ctx)
    return LadderConfig(
        bright=bright,
        soft=soft,
    )


def validate_light_schedule(raw: dict, ctx: str) -> LightScheduleConfig:
    """Apply defaults for missing keys and validate; raises ConfigError."""
    raw = raw or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{ctx}: expected a mapping, got {raw!r}")
    end = parse_hhmm(raw.get("end_time", "22:00"), f"{ctx}.end_time")
    if end < END_TIME_EARLIEST:
        raise ConfigError(f"{ctx}.end_time: {end:%H:%M} is earlier than "
                          f"{END_TIME_EARLIEST:%H:%M}")
    return LightScheduleConfig(
        enabled=bool(raw.get("enabled", True)),
        on_offset_min=_int_in(raw.get("on_offset_min", 20),
                              ON_OFFSET_MIN_MIN, ON_OFFSET_MAX_MIN, f"{ctx}.on_offset_min"),
        end_time=end,
        curve=_curve(raw.get("curve", "linear"), f"{ctx}.curve"),
        min_glide_min=_int_in(raw.get("min_glide_min", 0), 0, MIN_GLIDE_MAX_MIN,
                              f"{ctx}.min_glide_min"),
    )


def _curve(raw: object, ctx: str) -> str:
    if raw not in GLIDE_CURVES:
        raise ConfigError(f"{ctx}: {raw!r} not in {list(GLIDE_CURVES)}")
    return raw


def _location(raw: object) -> Location:
    if not isinstance(raw, dict):
        raise ConfigError("light_groups require a location: {lat, lon}")
    try:
        lat, lon = float(raw["lat"]), float(raw["lon"])
    except (KeyError, TypeError, ValueError):
        raise ConfigError(f"location: needs numeric lat and lon, got {raw!r}") from None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ConfigError(f"location: lat/lon out of range: {lat}, {lon}")
    return Location(lat, lon)


def _light_groups(raw_groups: list, unit_ids: set[str]) -> list[LightGroupConfig]:
    groups: list[LightGroupConfig] = []
    seen: set[str] = set()
    for i, g in enumerate(raw_groups):
        ctx = f"light_groups[{i}]"
        gid = g.get("id")
        if not gid:
            raise ConfigError(f"{ctx}: missing id")
        if gid in seen:
            raise ConfigError(f"{ctx}: duplicate light group id {gid!r}")
        if gid in unit_ids:
            raise ConfigError(f"{ctx}: light group id {gid!r} collides with a unit id "
                              "(suspensions and overrides share tables keyed by id)")
        seen.add(gid)
        z2m = g.get("z2m_group")
        if not z2m:
            raise ConfigError(f"{ctx}: missing z2m_group")
        remote_power = g.get("remote_power", "binding")
        if remote_power not in ("binding", "pi"):
            raise ConfigError(f"{ctx}: remote_power must be 'binding' or 'pi', "
                              f"got {remote_power!r}")
        lights = tuple(g.get("lights") or ())
        light_names = g.get("light_names") or {}
        if not isinstance(light_names, dict):
            raise ConfigError(f"{ctx}: light_names must be a map of light -> name")
        for key in light_names:
            if key not in lights:
                raise ConfigError(f"{ctx}: light_names has unknown light {key!r}")
        gradient_lights = g.get("gradient_lights") or []
        if not isinstance(gradient_lights, list):
            raise ConfigError(f"{ctx}: gradient_lights must be a list of lights")
        for key in gradient_lights:
            if key not in lights:
                raise ConfigError(f"{ctx}: gradient_lights has unknown light {key!r}")
        effects = g.get("effects") or {}
        if not isinstance(effects, dict):
            raise ConfigError(f"{ctx}: effects must be a map of light -> [effect, ...]")
        from casatron.patterns import HUE_EFFECTS  # late: patterns imports color, not config
        for key, names in effects.items():
            if key not in lights:
                raise ConfigError(f"{ctx}: effects has unknown light {key!r}")
            if not isinstance(names, list):
                raise ConfigError(f"{ctx}: effects.{key} must be a list")
            for e in names:
                if e not in HUE_EFFECTS:
                    raise ConfigError(f"{ctx}: effects.{key}: unknown effect {e!r} "
                                      f"(known: {', '.join(HUE_EFFECTS)})")
        ranges_raw = g.get("color_temp_range") or {}
        if not isinstance(ranges_raw, dict):
            raise ConfigError(f"{ctx}: color_temp_range must be a map of light -> [min, max]")
        ranges = {}
        for key, rng in ranges_raw.items():
            if key not in lights:
                raise ConfigError(f"{ctx}: color_temp_range has unknown light {key!r}")
            ranges[str(key)] = _mired_range(rng, f"{ctx}.color_temp_range.{key}")
        groups.append(LightGroupConfig(
            id=gid,
            name=g.get("name", gid),
            z2m_group=z2m,
            lights=lights,
            remote=g.get("remote"),
            ladder=validate_ladder(g.get("ladder") or {}, f"{ctx}.ladder"),
            schedule=validate_light_schedule(g.get("schedule") or {}, f"{ctx}.schedule"),
            remote_power=remote_power,
            light_names={str(k): str(v) for k, v in light_names.items()},
            gradient_lights=tuple(gradient_lights),
            effects={str(k): tuple(v) for k, v in effects.items()},
            color_temp_ranges=ranges,
        ))
    return groups


def _names(raw: object, ctx: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw or not all(isinstance(x, str) and x for x in raw):
        raise ConfigError(f"{ctx}: expected a non-empty list of Z2M friendly names")
    return tuple(raw)


def validate_look(raw: object, effects: tuple[str, ...], ctx: str,
                  gradient_ok: bool = False,
                  kelvin_range: tuple[int, int] = (KELVIN_MIN, KELVIN_MAX)) -> Look:
    """A look as the page posts it ({"kind", "brightness_pct", and "kelvin" /
    "color" / "effect" / "colors" for its kind}); a field of another kind is
    ignored. A gradient look needs `gradient_ok` (a gradient strip); a white's
    kelvin is checked against `kelvin_range` (the light's own span)."""
    if not isinstance(raw, dict):
        raise ConfigError(f"{ctx}: expected a mapping, got {raw!r}")
    extra = set(raw) - {"kind", "brightness_pct", "kelvin", "color", "effect", "colors"}
    if extra:
        raise ConfigError(f"{ctx}: unknown fields {sorted(extra)}")
    kind = raw.get("kind")
    if kind not in LOOK_KINDS:
        raise ConfigError(f"{ctx}.kind: {kind!r} not in {list(LOOK_KINDS)}")
    pct = _int_in(raw.get("brightness_pct"), 1, 100, f"{ctx}.brightness_pct")
    if kind == "white":
        return Look(kind, pct, kelvin=_int_in(raw.get("kelvin"), *kelvin_range,
                                              f"{ctx}.kelvin"))
    if kind == "color":
        color = raw.get("color")
        if not isinstance(color, str) or not _HEX_COLOR_RE.match(color):
            raise ConfigError(f"{ctx}.color: expected '#rrggbb', got {color!r}")
        return Look(kind, pct, color=color.lower())
    if kind == "gradient":
        if not gradient_ok:
            raise ConfigError(f"{ctx}.kind: this light is not a gradient strip")
        colors = raw.get("colors")
        if (not isinstance(colors, list)
                or not GRADIENT_COLORS_MIN <= len(colors) <= GRADIENT_COLORS_MAX
                or not all(isinstance(c, str) and _HEX_COLOR_RE.match(c) for c in colors)):
            raise ConfigError(f"{ctx}.colors: expected {GRADIENT_COLORS_MIN}-"
                              f"{GRADIENT_COLORS_MAX} colours as '#rrggbb', got {colors!r}")
        return Look(kind, pct, colors=tuple(c.lower() for c in colors))
    effect = raw.get("effect")
    if effect not in effects:
        raise ConfigError(f"{ctx}.effect: {effect!r} is not one of this light's effects "
                          f"({', '.join(effects)})")
    return Look(kind, pct, effect=effect)


def validate_motion_setting(key: str, raw: object, effects: tuple[str, ...], ctx: str,
                            gradient_ok: bool = False,
                            kelvin_range: tuple[int, int] = (KELVIN_MIN, KELVIN_MAX)):
    """One page-editable motion light setting (the store's flat override keys),
    normalised. Raises ConfigError; an unknown key is a ValueError."""
    if key == "mode":
        if not isinstance(raw, str) or raw not in MOTION_MODES:
            raise ConfigError(f"{ctx}: mode {raw!r} not in {list(MOTION_MODES)}")
        return raw
    if key == "off_after_s":
        return _int_in(raw, 0, OFF_AFTER_MAX_S, f"{ctx}.off_after_s")
    if key == "dark_only":
        if not isinstance(raw, bool):
            raise ConfigError(f"{ctx}.dark_only: expected true or false, got {raw!r}")
        return raw
    if key == "dark_below_lux":
        return _int_in(raw, 0, DARK_BELOW_LUX_MAX, f"{ctx}.dark_below_lux")
    if key in ("motion_look", "lock_look"):
        return validate_look(raw, effects, f"{ctx}.{key}", gradient_ok, kelvin_range)
    raise ValueError(f"unknown motion light setting {key!r}")


def _motion_effects(raw: object, ctx: str) -> tuple[str, ...]:
    if raw is None:
        return _all_hue_effects()
    if not isinstance(raw, list):
        raise ConfigError(f"{ctx}.effects: must be a list of Hue effects")
    known = _all_hue_effects()
    for e in raw:
        if e not in known:
            raise ConfigError(f"{ctx}.effects: unknown effect {e!r} (known: {', '.join(known)})")
    return tuple(raw)


def _gradient_flag(raw: object, ctx: str) -> bool:
    if not isinstance(raw, bool):
        raise ConfigError(f"{ctx}.gradient: expected true or false, got {raw!r}")
    return raw


def _motion_lights(raw_list: object, taken: set[str]) -> list[MotionLightConfig]:
    if not isinstance(raw_list, list):
        raise ConfigError("motion_lights: expected a list")
    out: list[MotionLightConfig] = []
    seen: set[str] = set()
    for i, m in enumerate(raw_list):
        ctx = f"motion_lights[{i}]"
        if not isinstance(m, dict):
            raise ConfigError(f"{ctx}: expected a mapping")
        mid = m.get("id")
        if not mid:
            raise ConfigError(f"{ctx}: missing id")
        if mid in seen:
            raise ConfigError(f"{ctx}: duplicate motion light id {mid!r}")
        if mid in taken:
            raise ConfigError(f"{ctx}: id {mid!r} collides with a unit or light group id")
        seen.add(mid)
        mode = m.get("mode", "auto")
        if isinstance(mode, bool):
            # YAML 1.1 reads a bare `mode: on` / `mode: off` as true / false.
            mode = "on" if mode else "off"
        # Flat keys, not `on:` / `lock:` blocks: YAML 1.1 reads the key `on`
        # as True. Config looks are whites; a colour or effect is page-only.
        motion = _ladder_end({k: m[k] for k in ("brightness_pct", "kelvin") if k in m},
                             LadderEnd(10, 2200), ctx)
        lock = LadderEnd(
            _int_in(m.get("lock_brightness_pct", 100), 1, 100, f"{ctx}.lock_brightness_pct"),
            _int_in(m.get("lock_kelvin", 2700), KELVIN_MIN, KELVIN_MAX, f"{ctx}.lock_kelvin"))
        out.append(MotionLightConfig(
            id=mid,
            name=m.get("name", mid),
            lights=_names(m.get("lights"), f"{ctx}.lights"),
            sensors=_names(m.get("sensors"), f"{ctx}.sensors"),
            off_after_s=validate_motion_setting("off_after_s", m.get("off_after_s", 30), (), ctx),
            motion_look=Look("white", motion.brightness_pct, kelvin=motion.kelvin),
            mode=validate_motion_setting("mode", mode, (), ctx),
            lock_look=Look("white", lock.brightness_pct, kelvin=lock.kelvin),
            dark_only=validate_motion_setting("dark_only", m.get("dark_only", False), (), ctx),
            dark_below_lux=validate_motion_setting("dark_below_lux",
                                                   m.get("dark_below_lux", 10), (), ctx),
            effects=_motion_effects(m.get("effects"), ctx),
            color_temp_range=(_mired_range(m["color_temp_range"], f"{ctx}.color_temp_range")
                              if m.get("color_temp_range") is not None else None),
            gradient=_gradient_flag(m.get("gradient", False), ctx),
        ))
    return out


def _sensor_names(raw: object) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError("sensors: expected a map of Z2M friendly name -> display name")
    for key, name in raw.items():
        if not isinstance(key, str) or not key:
            raise ConfigError(f"sensors: invalid sensor name {key!r}")
        if not isinstance(name, str) or not name:
            raise ConfigError(f"sensors.{key}: display name must be a non-empty string, "
                              f"got {name!r}")
    return dict(raw)


_MATTER_KEYS = {"enabled", "exclude", "layout", "gradient_stops", "ac_off_timer_presets_min"}


def _matter(raw: object) -> MatterConfig:
    if raw is None:
        return MatterConfig()
    if not isinstance(raw, dict):
        raise ConfigError(f"matter: expected a mapping, got {raw!r}")
    unknown = set(raw) - _MATTER_KEYS
    if unknown:
        raise ConfigError(f"matter: unknown keys {sorted(map(str, unknown))} "
                          f"(known: {', '.join(sorted(_MATTER_KEYS))})")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError(f"matter.enabled: expected true or false, got {enabled!r}")
    exclude = raw.get("exclude", [])
    if not isinstance(exclude, list) or not all(isinstance(x, str) and x for x in exclude):
        raise ConfigError(f"matter.exclude: expected a list of Casatron ids, got {exclude!r}")
    layout = raw.get("layout", "plain")
    if layout not in MATTER_LAYOUTS:
        raise ConfigError(f"matter.layout: {layout!r} not in {list(MATTER_LAYOUTS)}")
    stops = _int_in(raw.get("gradient_stops", 5), MATTER_GRADIENT_STOPS_MIN,
                    MATTER_GRADIENT_STOPS_MAX, "matter.gradient_stops")
    presets = raw.get("ac_off_timer_presets_min", [])
    if not isinstance(presets, list):
        raise ConfigError(f"matter.ac_off_timer_presets_min: expected a list, got {presets!r}")
    for i, minutes in enumerate(presets):
        ctx = f"matter.ac_off_timer_presets_min[{i}]"
        v = _int_in(minutes, OFF_TIMER_MIN_MIN, OFF_TIMER_MAX_MIN, ctx)
        if v % OFF_TIMER_STEP_MIN:
            raise ConfigError(f"{ctx}: {v} is not a multiple of {OFF_TIMER_STEP_MIN}")
    return MatterConfig(
        enabled=enabled,
        exclude=tuple(exclude),
        layout=layout,
        gradient_stops=stops,
        ac_off_timer_presets_min=tuple(int(m) for m in presets),
    )


def _check_temp_source(u: UnitConfig, ctx: str, tracked: list[str]) -> None:
    src = u.temp_source
    if src is not None:
        if src == TEMP_SOURCE_NODE and u.temp_sensor_object_id is None:
            raise ConfigError(f"{ctx}.temp_source: 'node' needs a temp_sensor_object_id, "
                              f"but unit {u.id!r} has none")
        if src not in (TEMP_SOURCE_NODE, TEMP_SOURCE_NONE) and src not in tracked:
            raise ConfigError(f"{ctx}.temp_source: {src!r} is not 'node', 'none' or a "
                              f"tracked sensor ({', '.join(tracked) or 'none configured'})")
    effective = src or (TEMP_SOURCE_NODE if u.temp_sensor_object_id is not None
                        else TEMP_SOURCE_NONE)
    if effective == TEMP_SOURCE_NONE and u.schedule.temp_gate.enabled:
        raise ConfigError(
            f"{ctx}: unit {u.id!r} has no temperature source but enables "
            "schedule.temp_gate -- a gate with nothing to read can never pass, so the "
            "on-time job would never fire. Disable the gate or give the unit a "
            "temp_sensor_object_id or temp_source."
        )


def load_config(path: str | Path) -> Config:
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"config file not found: {p}")
    raw = yaml.safe_load(p.read_text()) or {}
    try:
        tz = ZoneInfo(raw.get("timezone") or "")
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f"invalid or missing timezone: {raw.get('timezone')!r}") from None
    mq = raw.get("mqtt") or {}
    web = raw.get("web") or {}
    units_raw = raw.get("units") or []
    groups_raw = raw.get("light_groups") or []
    motion_raw = raw.get("motion_lights") or []
    if not units_raw and not groups_raw and not motion_raw:
        raise ConfigError("nothing configured: no units, light_groups or motion_lights")
    units: list[UnitConfig] = []
    seen: set[str] = set()
    for i, u in enumerate(units_raw):
        ctx = f"units[{i}]"
        uid = u.get("id")
        if not uid:
            raise ConfigError(f"{ctx}: missing id")
        if uid in seen:
            raise ConfigError(f"{ctx}: duplicate unit id {uid!r}")
        seen.add(uid)
        sensor_obj = u.get("temp_sensor_object_id", "room_temperature")
        schedule = _schedule(u.get("schedule") or {}, f"{ctx}.schedule")
        temp_source = u.get("temp_source")
        if temp_source is not None and not isinstance(temp_source, str):
            raise ConfigError(f"{ctx}.temp_source: expected a string, got {temp_source!r}")
        features = u.get("features")
        if features is None:
            features = DEFAULT_AC_FEATURES
        elif (not isinstance(features, list)
                or any(f not in AC_FEATURES for f in features)):
            raise ConfigError(
                f"{ctx}.features: expected a list drawn from {list(AC_FEATURES)}, "
                f"got {features!r}")
        units.append(UnitConfig(
            id=uid,
            name=u.get("name", uid),
            climate_object_id=u.get("climate_object_id", "ac"),
            temp_sensor_object_id=sensor_obj,
            schedule=schedule,
            temp_source=temp_source,
            features=tuple(features),
        ))
    # Required once light groups exist; otherwise optional but validated if given.
    location = _location(raw.get("location")) if groups_raw or raw.get("location") else None
    light_groups = _light_groups(groups_raw, seen)
    motion_lights = _motion_lights(motion_raw, seen | {g.id for g in light_groups})
    # One controller per light: two would both command it.
    grouped = {n: g.id for g in light_groups for n in g.lights}
    for m in motion_lights:
        for n in m.lights:
            if n in grouped:
                raise ConfigError(f"motion light {m.id!r}: light {n!r} is also in light "
                                  f"group {grouped[n]!r}; a light belongs to one of them")
    sensor_names = _sensor_names(raw.get("sensors"))
    tracked = tracked_sensor_ids(sensor_names, motion_lights)
    for name in (TEMP_SOURCE_NODE, TEMP_SOURCE_NONE):
        if name in tracked:
            raise ConfigError(f"sensors: {name!r} is reserved as a temp_source value; "
                              "rename the sensor in Z2M")
    for i, unit in enumerate(units):
        # After motion_lights: a unit may read any tracked sensor.
        _check_temp_source(unit, f"units[{i}]", tracked)
    house = None
    if raw.get("house") is not None:
        from casatron.house import parse_house  # house.py imports ConfigError from here
        house = parse_house(raw["house"], set(seen), {g.id: g.lights for g in light_groups},
                            {m.id for m in motion_lights})
    return Config(
        mqtt=MqttConfig(
            host=mq.get("host", "127.0.0.1"),
            port=int(mq.get("port", 1883)),
            username=mq.get("username", ""),
            password=mq.get("password", ""),
        ),
        timezone=tz,
        web=WebConfig(bind=web.get("bind", "127.0.0.1"), port=int(web.get("port", 8080))),
        units=units,
        db_path=raw.get("db_path", "casatron.db"),
        log_file=raw.get("log_file"),
        location=location,
        light_groups=light_groups,
        house=house,
        motion_lights=motion_lights,
        sensor_names=sensor_names,
        matter=_matter(raw.get("matter")),
    )

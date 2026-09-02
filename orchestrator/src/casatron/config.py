"""Load and validate the YAML config file into typed, immutable objects.

The config file defines defaults; runtime edits from the UI persist to SQLite
(see store.py) as flat override keys and win over the file on restart.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

VALID_SCHEDULE_MODES = {"cool", "heat"}
VALID_COMMAND_MODES = {"off", "cool", "heat", "fan_only", "dry", "auto"}
VALID_FAN_MODES = {"auto", "low", "medium", "high"}
VALID_SWING_MODES = {"off", "vertical", "horizontal", "both"}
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


@dataclass(frozen=True)
class Config:
    mqtt: MqttConfig
    timezone: ZoneInfo
    web: WebConfig
    units: list[UnitConfig]
    db_path: str
    log_file: str | None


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
    if not units_raw:
        raise ConfigError("no units configured")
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
        if sensor_obj is None and schedule.temp_gate.enabled:
            raise ConfigError(
                f"{ctx}: unit {uid!r} has temp_sensor_object_id: null but enables "
                "schedule.temp_gate -- a gate with no sensor can never pass, so the "
                "on-time job would never fire. Disable the gate or give the unit a sensor."
            )
        units.append(UnitConfig(
            id=uid,
            name=u.get("name", uid),
            climate_object_id=u.get("climate_object_id", "ac"),
            temp_sensor_object_id=sensor_obj,
            schedule=schedule,
        ))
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
    )

"""Units: config+store merge, runtime MQTT-derived state, schedule edits.

Merge rule (documented in docs/architecture.md): the store holds flat override keys
("schedule.on_time", "schedule.temp_gate.above_c", ...). The
effective value of any field is the override if present, else the config
file default. Overrides therefore win over the file on restart.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from casatron import suspend
from casatron.config import (
    DESIRED_FIELDS,
    EXTRA_FIELDS,
    TEMP_SOURCE_NODE,
    TEMP_SOURCE_NONE,
    Config,
    ScheduleConfig,
    TempGateConfig,
    UnitConfig,
    VALID_FAN_MODES,
    VALID_SCHEDULE_MODES,
    parse_hhmm,
    validate_setpoint,
)
# TempReading lives in sensors.py (it imports nothing from here); mqtt.py and
# the tests still import it from this module.
from casatron.sensors import ZIGBEE_TEMP_MAX_AGE, SensorRegistry, TempReading
from casatron.store import Store
from casatron.wake import DEFAULT_OFF_TIME, DEFAULT_ON_TIME, WakePlan

logger = logging.getLogger(__name__)

# How old a node sensor's reading may be for the gate (a Zigbee sensor's
# limit is sensors.ZIGBEE_TEMP_MAX_AGE).
TEMP_MAX_AGE = timedelta(minutes=10)
# How old a node sensor's reading may be before the page and the Matter feed
# show it as stale.
TEMP_STALE_AFTER = timedelta(minutes=5)

_TIME_KEYS = {"schedule.on_time", "schedule.off_time"}
SCHEDULE_KEYS = {
    "schedule.enabled", "schedule.on_time", "schedule.off_time", "schedule.mode",
    "schedule.setpoint_c", "schedule.fan",
    "schedule.temp_gate.enabled", "schedule.temp_gate.above_c",
    "schedule.temp_source",
}
_GATE_KEY = "schedule.temp_gate.enabled"
_SOURCE_KEY = "schedule.temp_source"
_NODE_SOURCE_NAME = "This unit's sensor"


class Unit:
    def __init__(self, cfg: UnitConfig, store: Store, sensors: SensorRegistry):
        self.cfg = cfg
        self._store = store
        self._sensors = sensors
        # Runtime state, populated from MQTT; not persisted.
        self.temp: TempReading | None = None
        self.available: bool = False
        self.last_seen: datetime | None = None
        self.last_commanded: dict | None = None
        self.state: dict = {}  # confirmed mirror: mode/target_c/fan/swing
        self.unconfirmed: bool = False
        # True once the node has published its extras topic: only then does the
        # verifier await the extra IR fields (older firmware never reports them).
        self.extras_seen: bool = False

    @property
    def id(self) -> str:
        return self.cfg.id

    @property
    def has_temp_sensor(self) -> bool:
        """False for a "remote-only" unit: commanded, but reports no room temp."""
        return self.cfg.temp_sensor_object_id is not None

    def temp_sources(self) -> list[dict]:
        """The sources the page offers, in order: node (if the unit has
        one), each tracked Zigbee sensor, none."""
        out = []
        if self.has_temp_sensor:
            out.append({"id": TEMP_SOURCE_NODE, "name": _NODE_SOURCE_NAME})
        out.extend({"id": sid, "name": self._sensors.get(sid).name}
                   for sid in self._sensors.ids)
        out.append({"id": TEMP_SOURCE_NONE, "name": "None"})
        return out

    def temp_source(self) -> str:
        """The effective source: page override, else config, else node for a
        unit with a sensor and none for a remote-only one. A stored choice no
        longer offered (sensor removed from config) is ignored."""
        offered = {s["id"] for s in self.temp_sources()}
        for src in (self._store.get_overrides(self.id).get(_SOURCE_KEY), self.cfg.temp_source):
            if src in offered:
                return src
        return TEMP_SOURCE_NODE if self.has_temp_sensor else TEMP_SOURCE_NONE

    def temp_source_name(self) -> str:
        src = self.temp_source()
        return next(s["name"] for s in self.temp_sources() if s["id"] == src)

    @property
    def has_temp_source(self) -> bool:
        return self.temp_source() != TEMP_SOURCE_NONE

    def source_reading(self) -> TempReading | None:
        """The selected source's latest reading, live or not (for display)."""
        src = self.temp_source()
        if src == TEMP_SOURCE_NODE:
            return self.temp
        if src == TEMP_SOURCE_NONE:
            return None
        return self._sensors.get(src).temperature

    def source_temp(self) -> TempReading | None:
        """The reading the gate may use: as source_reading, but None for a
        Zigbee reading that is only a retained replay or from an offline
        sensor."""
        src = self.temp_source()
        if src in (TEMP_SOURCE_NODE, TEMP_SOURCE_NONE):
            return self.source_reading()
        return self._sensors.get(src).live_temperature()

    def temp_stale(self, now: datetime) -> bool:
        """Whether source_reading() is too old (or, for a Zigbee sensor, not
        live) to show as the room's temperature now."""
        reading = self.source_reading()
        if reading is None:
            return True
        src = self.temp_source()
        if src == TEMP_SOURCE_NODE:
            return now - reading.at > TEMP_STALE_AFTER
        return self._sensors.get(src).temperature_stale(now)

    def temp_max_age(self) -> timedelta:
        return TEMP_MAX_AGE if self.temp_source() == TEMP_SOURCE_NODE else ZIGBEE_TEMP_MAX_AGE

    @property
    def name(self) -> str:
        # Names come only from config.yaml; a stored "name" override from an
        # older UI is left in the store, unread.
        return self.cfg.name

    def effective_schedule(self) -> ScheduleConfig:
        o = self._store.get_overrides(self.id)
        s = self.cfg.schedule

        def ov(key: str, default):
            return o.get(key, default)

        return ScheduleConfig(
            enabled=bool(ov("schedule.enabled", s.enabled)),
            on_time=parse_hhmm(ov("schedule.on_time", s.on_time.strftime("%H:%M")), "override"),
            off_time=parse_hhmm(ov("schedule.off_time", s.off_time.strftime("%H:%M")), "override"),
            mode=ov("schedule.mode", s.mode),
            setpoint_c=float(ov("schedule.setpoint_c", s.setpoint_c)),
            fan=ov("schedule.fan", s.fan),
            temp_gate=TempGateConfig(
                enabled=bool(ov("schedule.temp_gate.enabled", s.temp_gate.enabled)),
                above_c=float(ov("schedule.temp_gate.above_c", s.temp_gate.above_c)),
            ),
        )

    def update_schedule(self, changes: dict) -> None:
        """Validate then persist flat override keys (see SCHEDULE_KEYS).

        The gate needs a source: enabling it while the source (after this
        update) is none is rejected, and an update that leaves the source
        none turns the gate off with it, so the store never holds "gate on,
        nothing to read"."""
        changes = dict(changes)
        offered = [s["id"] for s in self.temp_sources()]
        source = changes.get(_SOURCE_KEY, self.temp_source())
        for key, value in changes.items():
            if key not in SCHEDULE_KEYS:
                raise ValueError(f"unknown schedule field {key!r}")
            if key in _TIME_KEYS:
                parse_hhmm(value, key)
            elif key == "schedule.mode" and value not in VALID_SCHEDULE_MODES:
                raise ValueError(f"schedule mode must be one of {sorted(VALID_SCHEDULE_MODES)}")
            elif key == "schedule.fan" and value not in VALID_FAN_MODES:
                raise ValueError(f"fan must be one of {sorted(VALID_FAN_MODES)}")
            elif key == "schedule.setpoint_c":
                validate_setpoint(value, key)
            elif key == _SOURCE_KEY and value not in offered:
                raise ValueError(f"temp_source must be one of {offered}")
            elif key == _GATE_KEY and value and source == TEMP_SOURCE_NONE:
                raise ValueError(
                    "cannot enable the temperature gate with no temperature source "
                    "-- it could never pass, so the schedule would never fire"
                )
        if (source == TEMP_SOURCE_NONE and _GATE_KEY not in changes
                and self.effective_schedule().temp_gate.enabled):
            logger.info("unit %s: temperature source none, gate turned off", self.id)
            changes[_GATE_KEY] = False
        self._store.set_overrides(self.id, changes)

    def suspension(self, now: datetime) -> datetime | None:
        return suspend.active_suspension(self._store, self.id, now)

    def suspend_until(self, until: datetime) -> None:
        suspend.set_suspension(self._store, self.id, until)

    def cancel_suspension(self) -> None:
        suspend.clear_suspension(self._store, self.id)

    def off_timer(self, now: datetime) -> datetime | None:
        """When the AC will shut itself down on its own off timer, if armed.

        A row whose instant has passed is hidden rather than deleted: the next
        arm replaces it and the node's own `mode=off` echo clears it.
        """
        off_at = self._store.get_off_timer(self.id)
        return off_at if off_at is not None and off_at > now else None

    def set_off_timer(self, off_at: datetime) -> None:
        self._store.set_off_timer(self.id, off_at)

    def clear_off_timer(self) -> None:
        """Drop the off_timers row and its minutes, unless a wake plan with an
        off time holds the "off" minutes (an on+off plan has no off_timers
        row). The node's OFF echo of the frame that armed the plan lands
        here; a plan that has started is cleared right after by
        clear_wake_plan, which then drops the minutes."""
        self._store.clear_off_timer(self.id)
        if not self._plan_has_off_time():
            self._store.clear_timer_minutes(self.id, "off")

    def _plan_has_off_time(self) -> bool:
        row = self._store.get_wake_plan(self.id)
        return row is not None and WakePlan(on_at=row[0], off_at=row[1]).has_off_time

    def wake_plan(self, now: datetime) -> WakePlan | None:
        """The armed on+off timer pair, until its off time passes."""
        row = self._store.get_wake_plan(self.id)
        if row is None or row[1] <= now:
            return None
        return WakePlan(on_at=row[0], off_at=row[1])

    def set_wake_plan(self, on_at: datetime, off_at: datetime) -> None:
        self._store.set_wake_plan(self.id, on_at, off_at)

    def clear_wake_plan(self) -> None:
        """Drop the plan, its on-timer minutes, and its off-timer minutes when
        the plan held the off time (no off_timers row: that row's minutes are
        its own)."""
        if self._store.get_off_timer(self.id) is None:
            self._store.clear_timer_minutes(self.id, "off")
        self._store.clear_wake_plan(self.id)
        self._store.clear_timer_minutes(self.id, "on")

    def timer_minutes(self, kind: str) -> int | None:
        """The duration the "off" or "on" timer was last armed with; cleared
        with its record (clear_off_timer / clear_wake_plan)."""
        return self._store.get_timer_minutes(self.id, kind)

    def set_timer_minutes(self, kind: str, minutes: int) -> None:
        self._store.set_timer_minutes(self.id, kind, minutes)

    def wake_plan_settings(self) -> dict:
        """What the wake plan row last armed, to prefill it: the on/off wall
        times ("HH:MM") and the mode, setpoint and fan the AC starts in. The
        start settings fall back to the schedule's until a plan is armed."""
        o = self._store.get_overrides(self.id)
        s = self.effective_schedule()
        return {
            "on_time": o.get("wake_plan.on_time", DEFAULT_ON_TIME),
            "off_time": o.get("wake_plan.off_time", DEFAULT_OFF_TIME),
            "mode": o.get("wake_plan.mode", s.mode),
            "setpoint_c": float(o.get("wake_plan.setpoint_c", s.setpoint_c)),
            "fan": o.get("wake_plan.fan", s.fan),
        }

    def set_wake_plan_settings(self, settings: dict) -> None:
        """Remember an armed plan's settings (keys as wake_plan_settings)."""
        self._store.set_overrides(
            self.id, {f"wake_plan.{k}": v for k, v in settings.items()}
        )

    def persist_last_mode(self, mode: str) -> None:
        self._store.set_last_mode(self.id, mode)

    def last_active_mode(self) -> str:
        """The last non-off mode the AC ran in, else the schedule's mode."""
        return self._store.get_last_active_mode(self.id) or self.effective_schedule().mode

    def persist_last_active_mode(self, mode: str) -> None:
        if mode != "off":
            self._store.set_last_active_mode(self.id, mode)

    def has_feature(self, name: str) -> bool:
        return name in self.cfg.features

    def full_state(self, payload: dict) -> dict:
        """Merge a possibly partial command over Casatron's desired state.

        Seeding order when a field has never been recorded: the node's
        confirmed mirror (the last thing it transmitted, the best available
        guess on a fresh store), then the unit's configured schedule settings
        with swing off and every extra flag off. After the first send,
        Casatron's record wins forever. Fields outside DESIRED_FIELDS (timers,
        wake_mode, clean_toggle) pass through untouched.
        """
        desired = self.desired_state()
        sched = self.cfg.schedule
        defaults = {
            "mode": sched.mode, "target_c": sched.setpoint_c, "fan": sched.fan,
            "swing": "off", **{f: False for f in EXTRA_FIELDS},
        }
        full: dict = {}
        for field in DESIRED_FIELDS:
            if field in payload:
                full[field] = payload[field]
            elif field in desired:
                full[field] = desired[field]
            elif self.state.get(field) is not None:
                full[field] = self.state[field]
            else:
                full[field] = defaults[field]
        for name, value in payload.items():
            if name not in DESIRED_FIELDS:
                full[name] = value
        return full

    def desired_state(self) -> dict:
        """Casatron's own record of the full climate state it last sent."""
        return self._store.get_desired(self.id)

    def set_desired_state(self, fields: dict) -> None:
        self._store.set_desired(self.id, fields)


class Registry:
    def __init__(self, cfg: Config, store: Store, sensors: SensorRegistry | None = None):
        # Without one (tests), the sources still match the config; readings
        # then never arrive and a Zigbee-sourced gate fails "no reading".
        self.sensors = sensors if sensors is not None else SensorRegistry(cfg)
        self.units: list[Unit] = [Unit(u, store, self.sensors) for u in cfg.units]
        self._by_id = {u.id: u for u in self.units}

    def get(self, unit_id: str) -> Unit:
        return self._by_id[unit_id]

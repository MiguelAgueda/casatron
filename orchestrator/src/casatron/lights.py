"""Light groups: config+store merge, persisted runtime, live Z2M-reported state.

Same merge rule as registry.Unit: the store holds flat override keys
("ladder.bright.kelvin", "schedule.end_time", ...); the effective
value is the override if present, else the config file default.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime

from casatron import ladder as ladder_mod
from casatron import suspend
from casatron.config import (
    Config,
    ConfigError,
    LadderConfig,
    LightGroupConfig,
    LightScheduleConfig,
    parse_hhmm,
    validate_ladder,
    validate_light_schedule,
)
from casatron.store import Store

LADDER_KEYS = {
    "ladder.bright.brightness_pct", "ladder.bright.kelvin",
    "ladder.soft.brightness_pct", "ladder.soft.kelvin",
}
SCHEDULE_KEYS = {"schedule.enabled", "schedule.on_offset_min", "schedule.end_time",
                 "schedule.curve", "schedule.min_glide_min"}

_RUNTIME_FIELDS = {"mode", "manual_since", "manual_source", "last_turn_on_day",
                   "last_on", "last_position", "pattern", "pattern_started_at",
                   "pattern_brightness_pct"}


def _flatten(d: dict, prefix: str) -> dict:
    out: dict = {}
    for k, v in d.items():
        key = f"{prefix}.{k}"
        if isinstance(v, dict):
            out.update(_flatten(v, key))
        else:
            out[key] = v
    return out


class LightGroup:
    def __init__(self, cfg: LightGroupConfig, store: Store):
        self.cfg = cfg
        self._store = store
        # Live state, populated from MQTT; not persisted.
        self.reported_on: bool | None = None
        self.reported_brightness: int | None = None
        self.reported_color_temp: int | None = None
        self.device_online: dict[str, bool | None] = {n: None for n in cfg.lights}
        self.light_state: dict[str, dict] = {n: {} for n in cfg.lights}
        # The group's raw Z2M state message (the bridge reads more than the
        # three fields above).
        self.group_state: dict = {}
        self.color_names: dict[str, str | None] = {n: None for n in cfg.lights}
        self.remote_online: bool | None = None
        self.remote_battery: int | None = None

    @property
    def id(self) -> str:
        return self.cfg.id

    @property
    def name(self) -> str:
        # Names come only from config.yaml; a stored "name" override from an
        # older UI is left in the store, unread.
        return self.cfg.name

    # -- effective config -------------------------------------------------

    def _ladder_dict(self) -> dict:
        o = self._store.get_overrides(self.id)
        l = self.cfg.ladder

        def ov(key, default):
            return o.get(key, default)

        return {
            "bright": {
                "brightness_pct": ov("ladder.bright.brightness_pct", l.bright.brightness_pct),
                "kelvin": ov("ladder.bright.kelvin", l.bright.kelvin),
            },
            "soft": {
                "brightness_pct": ov("ladder.soft.brightness_pct", l.soft.brightness_pct),
                "kelvin": ov("ladder.soft.kelvin", l.soft.kelvin),
            },
        }

    def _schedule_dict(self) -> dict:
        o = self._store.get_overrides(self.id)
        s = self.cfg.schedule
        return {
            "enabled": o.get("schedule.enabled", s.enabled),
            "on_offset_min": o.get("schedule.on_offset_min", s.on_offset_min),
            "end_time": o.get("schedule.end_time", s.end_time.strftime("%H:%M")),
            "curve": o.get("schedule.curve", s.curve),
            "min_glide_min": o.get("schedule.min_glide_min", s.min_glide_min),
        }

    def effective_ladder(self) -> LadderConfig:
        return validate_ladder(self._ladder_dict(), f"{self.id}.ladder")

    def effective_schedule(self) -> LightScheduleConfig:
        return validate_light_schedule(self._schedule_dict(), f"{self.id}.schedule")

    def glide_shape(self) -> Callable[[float], float]:
        """The evening glide's curve, for evening.target_at."""
        return ladder_mod.glide_shape(self.effective_ladder(), self.effective_schedule().curve)

    def _update(self, changes: dict, section: str, allowed: set[str], current: dict,
                validate) -> None:
        if not isinstance(changes, dict):
            raise ConfigError(f"{section}: expected a mapping, got {changes!r}")
        flat = _flatten(changes, section)
        for key in flat:
            if key not in allowed:
                raise ConfigError(f"unknown {section} field {key!r}")
        merged = current
        for key, value in flat.items():
            node = merged
            *parents, leaf = key.split(".")[1:]
            for p in parents:
                node = node[p]
            node[leaf] = value
        validate(merged, f"{self.id}.{section}")  # raises before anything is stored
        if "schedule.end_time" in flat:
            flat["schedule.end_time"] = parse_hhmm(
                flat["schedule.end_time"], "end_time").strftime("%H:%M")
        if "schedule.enabled" in flat:
            flat["schedule.enabled"] = bool(flat["schedule.enabled"])
        # One transaction: a validated edit never lands half-written.
        self._store.set_overrides(self.id, flat)

    def update_ladder(self, changes: dict) -> None:
        """Merge over the effective ladder, validate the whole, then persist."""
        self._update(changes, "ladder", LADDER_KEYS, self._ladder_dict(), validate_ladder)

    def update_schedule(self, changes: dict) -> None:
        self._update(changes, "schedule", SCHEDULE_KEYS, self._schedule_dict(),
                     validate_light_schedule)

    # -- suspension -------------------------------------------------------

    def suspension(self, now: datetime) -> datetime | None:
        return suspend.active_suspension(self._store, self.id, now)

    def suspend_until(self, until: datetime) -> None:
        suspend.set_suspension(self._store, self.id, until)

    def cancel_suspension(self) -> None:
        suspend.clear_suspension(self._store, self.id)

    # -- persisted runtime -----------------------------------------------

    def _rt(self) -> dict:
        return self._store.get_light_runtime(self.id)

    @property
    def mode(self) -> str:
        return self._rt().get("mode", "schedule")

    @property
    def manual_since(self) -> datetime | None:
        v = self._rt().get("manual_since")
        return datetime.fromisoformat(v) if v else None

    @property
    def manual_source(self) -> str | None:
        return self._rt().get("manual_source")

    @property
    def last_turn_on_day(self) -> date | None:
        v = self._rt().get("last_turn_on_day")
        return date.fromisoformat(v) if v else None

    @property
    def last_on(self) -> bool:
        return bool(self._rt().get("last_on", False))

    @property
    def last_position(self) -> float:
        return float(self._rt().get("last_position", 1.0))

    @property
    def pattern(self) -> str | None:
        return self._rt().get("pattern")

    @property
    def pattern_started_at(self) -> datetime | None:
        v = self._rt().get("pattern_started_at")
        return datetime.fromisoformat(v) if v else None

    @property
    def pattern_brightness_pct(self) -> int:
        """The pattern dimmer: scales every pattern's brightness (100 = as written)."""
        return int(self._rt().get("pattern_brightness_pct", 100))

    def set_runtime(self, **fields) -> None:
        unknown = set(fields) - _RUNTIME_FIELDS
        if unknown:
            raise ValueError(f"unknown runtime fields {sorted(unknown)}")
        self._store.set_light_runtime(
            self.id,
            {k: v.isoformat() if isinstance(v, (datetime, date)) else v
             for k, v in fields.items()},
        )


class LightRegistry:
    def __init__(self, cfg: Config, store: Store):
        self.groups: list[LightGroup] = [LightGroup(g, store) for g in cfg.light_groups]
        self._by_id = {g.id: g for g in self.groups}

    def get(self, group_id: str) -> LightGroup:
        return self._by_id[group_id]

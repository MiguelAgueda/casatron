"""Zigbee sensor readings: temperature, illuminance, occupancy, battery.

Every tracked sensor (the `sensors:` map plus each motion light's sensors) is
recorded from its Z2M state messages, with the time of the last message that
carried each of temperature and illuminance. Z2M repeats cached values in
every message, so "last message carrying temperature" can be newer than the
sensor's last real report; that is accepted because the sensors are set to
report any 0.1 °C change within a minute (docs/zigbee-setup.md), so a repeated
value is still the current one.

A retained message is a replay of unknown age. It seeds a reading for the page
but never makes a temperature "live": the schedule's gate reads only a live
temperature, so an old report can never let it pass. A replay repeating the
live value already held changes nothing.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from casatron.config import Config, pretty_name, tracked_sensor_ids

logger = logging.getLogger(__name__)

# The sensors' hourly reporting heartbeat plus margin. Past this a Zigbee
# temperature is stale for the gate and the page.
ZIGBEE_TEMP_MAX_AGE = timedelta(minutes=70)
# The same value for this long means the sensor probably fell back to its
# default 1 °C reporting (e.g. after a re-pair).
UNCHANGED_WARN_AFTER = timedelta(hours=6)


@dataclass(frozen=True)
class TempReading:
    value_c: float
    at: datetime  # aware UTC


@dataclass
class SensorState:
    id: str
    name: str
    temperature: TempReading | None = None
    temperature_live: bool = False
    illuminance: float | None = None
    illuminance_at: datetime | None = None
    occupancy: bool | None = None
    last_motion_at: datetime | None = None
    battery: int | None = None
    online: bool | None = None

    def live_temperature(self) -> TempReading | None:
        """The temperature if it came from a live message and the sensor is
        not offline; else None."""
        if self.temperature_live and self.online is not False:
            return self.temperature
        return None


def _num(v: object) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v
    return None


class SensorRegistry:
    def __init__(self, cfg: Config):
        names = cfg.sensor_names
        self._by_id = {
            sid: SensorState(sid, names.get(sid) or pretty_name(sid))
            for sid in tracked_sensor_ids(names, cfg.motion_lights)
        }
        # Per sensor: (value, first live message with it, warned this episode).
        self._unchanged: dict[str, tuple[float, datetime, bool]] = {}

    @property
    def ids(self) -> list[str]:
        return list(self._by_id)

    def get(self, sensor_id: str) -> SensorState:
        return self._by_id[sensor_id]

    def on_state(self, sensor_id: str, data: dict, now: datetime, retained: bool) -> None:
        s = self._by_id[sensor_id]
        temp = _num(data.get("temperature"))
        if temp is not None:
            temp = float(temp)
            if not retained:
                s.temperature = TempReading(temp, now)
                s.temperature_live = True
                self._check_unchanged(s, temp, now)
            elif s.temperature is None or s.temperature.value_c != temp:
                # Clear live first: the gate reads both fields without a lock.
                s.temperature_live = False
                s.temperature = TempReading(temp, now)
        lux = _num(data.get("illuminance"))
        if lux is not None and not (retained and s.illuminance == lux):
            s.illuminance = lux
            s.illuminance_at = now
        occupancy = data.get("occupancy")
        if isinstance(occupancy, bool):
            s.occupancy = occupancy
            if occupancy and not retained:
                s.last_motion_at = now
        battery = _num(data.get("battery"))
        if battery is not None:
            s.battery = int(battery)

    def on_availability(self, sensor_id: str, online: bool) -> None:
        s = self._by_id[sensor_id]
        if s.online != online:
            logger.info("sensor %s: %s", sensor_id, "online" if online else "offline")
        s.online = online

    def _check_unchanged(self, s: SensorState, value: float, now: datetime) -> None:
        prev = self._unchanged.get(s.id)
        if prev is None or prev[0] != value:
            self._unchanged[s.id] = (value, now, False)
            return
        _, since, warned = prev
        if not warned and now - since >= UNCHANGED_WARN_AFTER:
            logger.warning("sensor %s: temperature unchanged for %d min",
                           s.id, (now - since).total_seconds() // 60)
            self._unchanged[s.id] = (value, since, True)

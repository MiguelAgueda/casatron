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

# What the Hue motion sensors (SML003) expose through Z2M.
MOTION_SENSITIVITIES = ("low", "medium", "high", "very_high", "max")
OCCUPANCY_TIMEOUT_MAX = 65535


def validate_sensor_settings(changes: dict) -> dict:
    """Check a sensor settings body; return the validated copy. ValueError on
    an empty body, an unknown key or a value the sensor does not accept."""
    if not isinstance(changes, dict) or not changes:
        raise ValueError("sensor settings must be a non-empty object")
    out: dict = {}
    for key, v in changes.items():
        if key == "occupancy_timeout":
            if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= OCCUPANCY_TIMEOUT_MAX:
                raise ValueError(f"occupancy_timeout must be a whole number 0..{OCCUPANCY_TIMEOUT_MAX}")
        elif key == "motion_sensitivity":
            if v not in MOTION_SENSITIVITIES:
                raise ValueError("motion_sensitivity must be one of " + ", ".join(MOTION_SENSITIVITIES))
        elif key == "led_indication":
            if not isinstance(v, bool):
                raise ValueError("led_indication must be true or false")
        elif key == "identify":
            if v is not True:
                raise ValueError("identify must be true")
        else:
            raise ValueError(f"unknown sensor setting {key!r}")
        out[key] = v
    return out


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
    # Settings as the sensor last reported them (retained replays count:
    # they are settings, not events).
    occupancy_timeout: int | None = None
    motion_sensitivity: str | None = None
    led_indication: bool | None = None

    def live_temperature(self) -> TempReading | None:
        """The temperature if it came from a live message and the sensor is
        not offline; else None."""
        if self.temperature_live and self.online is not False:
            return self.temperature
        return None

    def temperature_stale(self, now: datetime) -> bool:
        """True unless the temperature is live and younger than
        ZIGBEE_TEMP_MAX_AGE: what the page greys out and the feed nulls."""
        t = self.live_temperature()
        return t is None or now - t.at > ZIGBEE_TEMP_MAX_AGE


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
        timeout = data.get("occupancy_timeout")
        if isinstance(timeout, int) and not isinstance(timeout, bool):
            s.occupancy_timeout = timeout
        sensitivity = data.get("motion_sensitivity")
        if sensitivity in MOTION_SENSITIVITIES:
            s.motion_sensitivity = sensitivity
        led = data.get("led_indication")
        if isinstance(led, bool):
            s.led_indication = led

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

"""Motion lights: on while any sensor sees motion, off a while after all clear.

Lights that follow Zigbee motion sensors. Casatron is the
brain here as everywhere: no Zigbee binding from sensor to light, no Z2M
automation. Each motion light is tracked from its sensors' `occupancy`:

- a live `occupancy: true` from any sensor cancels a pending off and, if the
  lights are not already on, sends the configured on state;
- once every sensor reports `occupancy: false`, the lights go off
  `off_after_s` later (the sensor adds its own few-second cooldown first).

Z2M repeats `occupancy` in every state message (battery, illuminance...), so
only changes act. Retained messages are replays and never turn lights on; at
startup the lights are sent off unless a sensor's last word was motion, in
which case the off countdown starts (that "true" may be stale).
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import datetime, timedelta

from casatron.config import MotionLightConfig

logger = logging.getLogger(__name__)

ON_TRANSITION_S = 0.4    # quick, but not a hard snap
OFF_TRANSITION_S = 2.0   # a short fade so going dark is not abrupt
STARTUP_SETTLE_S = 5.0   # let retained sensor state arrive first
TICK_S = 1.0

PublishFn = Callable[[MotionLightConfig, dict], None]


def on_payload(cfg: MotionLightConfig) -> dict:
    """Brightness and colour always travel together: a brightness-only change
    moved the strip's colour temperature on its own (seen 2026-11-28)."""
    return {
        "state": "ON",
        "brightness": max(1, int(cfg.on.brightness_pct * 254 / 100 + 0.5)),
        "color_temp": int(1e6 / cfg.on.kelvin + 0.5),
        "transition": ON_TRANSITION_S,
    }


def off_payload() -> dict:
    return {"state": "OFF", "transition": OFF_TRANSITION_S}


class _Light:
    def __init__(self, cfg: MotionLightConfig):
        self.cfg = cfg
        self.occupied: dict[str, bool] = {s: False for s in cfg.sensors}
        self.lit = False
        self.off_at: datetime | None = None
        self.live_seen = False


class MotionController(threading.Thread):
    def __init__(self, configs: list[MotionLightConfig], publish: PublishFn, clock):
        super().__init__(daemon=True, name="motion")
        self._lights = {c.id: _Light(c) for c in configs}
        self._publish = publish
        self.clock = clock
        self._lock = threading.Lock()
        self._stop_event = threading.Event()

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
                if m.live_seen:
                    continue
                if any(m.occupied.values()):
                    m.lit = True
                    m.off_at = now + timedelta(seconds=m.cfg.off_after_s)
                    logger.info("motion %s: startup, last report was motion; off at %s",
                                m.cfg.id, m.off_at.isoformat(timespec="seconds"))
                else:
                    logger.info("motion %s: startup, no motion; off", m.cfg.id)
                    self._off(m)

    def on_occupancy(self, mid: str, sensor: str, occupied: bool, now: datetime,
                     retained: bool) -> None:
        with self._lock:
            m = self._lights.get(mid)
            if m is None or sensor not in m.occupied:
                return
            m.occupied[sensor] = occupied
            if retained:
                return
            m.live_seen = True
            if occupied:
                m.off_at = None
                if not m.lit:
                    logger.info("motion %s: motion at %s; on", mid, sensor)
                    self._publish(m.cfg, on_payload(m.cfg))
                    m.lit = True
            elif m.lit and m.off_at is None and not any(m.occupied.values()):
                if m.cfg.off_after_s == 0:
                    logger.info("motion %s: all clear; off", mid)
                    self._off(m)
                else:
                    m.off_at = now + timedelta(seconds=m.cfg.off_after_s)
                    logger.info("motion %s: all clear; off in %ss", mid, m.cfg.off_after_s)

    def tick(self, now: datetime) -> None:
        with self._lock:
            for m in self._lights.values():
                if m.off_at is not None and now >= m.off_at:
                    logger.info("motion %s: no motion for %ss; off", m.cfg.id, m.cfg.off_after_s)
                    self._off(m)

    def _off(self, m: _Light) -> None:
        self._publish(m.cfg, off_payload())
        m.lit = False
        m.off_at = None

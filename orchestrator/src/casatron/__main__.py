"""Entrypoint: python -m casatron --config path/to/config.yaml

Wiring order matters: MQTT subscriptions are registered before connect (so the
initial connect subscribes everything), the scheduler starts after state
handlers are live, and the heartbeat starts LAST — a half-alive orchestrator
must never feed the casita watchdog.
"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import sys
from pathlib import Path
from types import FrameType
from typing import Callable

import uvicorn

from casatron.bridge_feed import BridgeFeed
from casatron.clock import SystemClock
from casatron.config import load_config
from casatron.heartbeat import Heartbeat
from casatron.ir_log import IrSelfCheck
from casatron.light_controller import LightController
from casatron.lights import LightGroup, LightRegistry
from casatron.motion import MotionController
from casatron.mqtt import (
    MqttClient,
    bind_light_groups,
    bind_motion_lights,
    bind_sensors,
    bind_units,
    climate_set_topic,
    publish_light_command,
    publish_sensor_settings,
    request_light_group_states,
    z2m_set_topic,
)
from casatron.registry import Registry, Unit
from casatron.scheduler import Scheduler
from casatron.sensors import SensorRegistry
from casatron.store import Store
from casatron.verify import Verifier
from casatron.web import create_app

STARTUP_FAILURE = 3   # uvicorn.run's exit code when the server never started


class FeedWakingServer(uvicorn.Server):
    """uvicorn's Server, calling `on_exit` when a signal asks it to stop.

    uvicorn's graceful shutdown waits for in-flight requests, and the Matter
    bridge's long-poll (GET /api/bridge/devices) parks for up to WAIT_MAX_S.
    `on_exit` (BridgeFeed.stop) wakes it, so a restart is not held up."""

    def __init__(self, config: uvicorn.Config, on_exit: Callable[[], None]) -> None:
        super().__init__(config)
        self._on_exit = on_exit

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        try:
            self._on_exit()
        except Exception:
            log.exception("waking the bridge feed at exit failed")
        super().handle_exit(sig, frame)


def serve(app, host: str, port: int, on_exit: Callable[[], None]) -> None:
    """uvicorn.run(app, host=, port=, log_config=None) with FeedWakingServer."""
    server = FeedWakingServer(uvicorn.Config(app, host=host, port=port, log_config=None), on_exit)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if not server.started:
        sys.exit(STARTUP_FAILURE)


log = logging.getLogger("casatron")


def setup_logging(log_file: str | None) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    root.addHandler(stream)
    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        fileh = logging.handlers.RotatingFileHandler(
            log_file, maxBytes=5_000_000, backupCount=5
        )
        fileh.setFormatter(fmt)
        root.addHandler(fileh)


def main() -> None:
    parser = argparse.ArgumentParser(prog="casatron")
    parser.add_argument("--config", required=True, help="path to config.yaml")
    args = parser.parse_args()

    cfg = load_config(args.config)
    setup_logging(cfg.log_file)
    log.info("starting casatron units=%s tz=%s", [u.id for u in cfg.units], cfg.timezone)

    clock = SystemClock()
    store = Store(cfg.db_path)
    sensors = SensorRegistry(cfg)
    registry = Registry(cfg, store, sensors)
    client = MqttClient(cfg.mqtt)
    bind_sensors(client, sensors, clock)

    def publish_set(unit: Unit, payload: dict) -> None:
        client.publish_json(climate_set_topic(unit.cfg.id, unit.cfg.climate_object_id), payload)

    verifier = Verifier(registry, publish_set, clock)
    ir_check = IrSelfCheck(clock)
    bind_units(client, registry, verifier, clock, ir_check=ir_check)

    light_controller = None
    light_registry = None
    if cfg.light_groups:
        light_registry = LightRegistry(cfg, store)

        def publish_light(group: LightGroup, payload: dict, lights=None) -> None:
            publish_light_command(client, group.cfg, payload, lights)

        light_controller = LightController(
            light_registry, publish_light, clock, cfg.timezone, cfg.location
        )

    motion = None
    if cfg.motion_lights:

        def publish_motion(mcfg, payload: dict) -> None:
            for name in mcfg.lights:
                client.publish_json(z2m_set_topic(name), payload)

        motion = MotionController(cfg.motion_lights, publish_motion, clock, store=store,
                                  sensor_names={sid: sensors.get(sid).name for sid in sensors.ids})

    # The Matter bridge's feed reads the controllers; MQTT dispatch, mutating
    # requests and its own ticker poke it.
    feed = None
    if cfg.matter.enabled:
        feed = BridgeFeed(cfg, registry, verifier, clock, light_registry=light_registry,
                          lights=light_controller, sensors=sensors, motion=motion)
        client.add_listener(feed.poke)

    if light_controller is not None:
        bind_light_groups(client, light_registry, light_controller, clock, feed=feed)
    if motion is not None:
        bind_motion_lights(client, cfg.motion_lights, motion, clock)

    client.connect()
    if light_registry is not None:
        # Before the controller's first tick (it waits STARTUP_SETTLE_S).
        request_light_group_states(client, light_registry)
    ir_check.start()

    scheduler = Scheduler(registry, verifier, store, clock, cfg.timezone)
    scheduler.start()
    if light_controller is not None:
        light_controller.start()
    if motion is not None:
        motion.start()

    if feed is not None:
        feed.start()

    heartbeat = Heartbeat(client.publish, clock)
    heartbeat.start()

    app = create_app(
        cfg, registry, verifier, scheduler, clock,
        light_registry=light_registry, lights=light_controller, sensors=sensors,
        motion=motion,
        sensor_publish=lambda sid, ch: publish_sensor_settings(client, sid, ch),
        feed=feed,
    )
    serve(app, cfg.web.bind, cfg.web.port, feed.stop if feed is not None else lambda: None)

    log.info("shutting down")
    heartbeat.stop()
    if feed is not None:
        feed.stop()
    scheduler.stop()
    if light_controller is not None:
        light_controller.stop()
    if motion is not None:
        motion.stop()
    ir_check.stop()
    client.stop()
    store.close()


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""fake_casita.py — standalone MQTT simulator of a single casita node (spec §7).

Runs as a plain script (no casatron package import) so it can be pointed at
any broker independently of the orchestrator under test. It emulates the
ESPHome MQTT surface for one node:

- LWT: publishes "offline" (qos 1, retain) as its will, "online" on connect.
- Subscribes to the atomic "<device>/climate/<obj>/set" JSON command topic
  and, after a configurable delay, echoes the resulting full state onto the
  individual ESPHome state topics in a single batch — mirroring the fact
  that a real casita does one IR blast per ClimateCall, not one per field.
- Publishes a slowly drifting room temperature on a timer.
- --drop-first-command silently swallows the very first command it ever
  receives, to exercise the orchestrator's verify/retry path.

Usage:
    python orchestrator/tests/fake_casita.py --username casatron --password ...
"""
from __future__ import annotations

import argparse
import json
import math
import signal
import sys
import threading
import time as time_module
from typing import Any

import paho.mqtt.client as mqtt

PREFIX = "[fake_casita]"

# Mirrors casatron.mqtt.FIELD_STATE_TOPIC — kept local since this script must
# run standalone, without importing the orchestrator package.
FIELD_STATE_SUFFIX = {
    "mode": "mode",
    "target_c": "target_temperature",
    "fan": "fan_mode",
    "swing": "swing_mode",
}


def log(msg: str) -> None:
    print(f"{PREFIX} {msg}", flush=True)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Simulate one casita ESPHome node over MQTT, for laptop-side testing."
    )
    parser.add_argument("--broker", default="127.0.0.1", help="MQTT broker host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=1883, help="MQTT broker port (default: 1883)")
    parser.add_argument("--username", default="", help="MQTT username (default: none)")
    parser.add_argument("--password", default="", help="MQTT password (default: none)")
    parser.add_argument("--device", default="casita-1", help="ESPHome device name / topic prefix")
    parser.add_argument("--climate-object-id", default="ac", help="climate entity object-id")
    parser.add_argument("--sensor", default="room_temperature", help="temperature sensor object-id")
    parser.add_argument(
        "--delay",
        type=float,
        default=1.0,
        help="seconds to wait before echoing state after a set command (default: 1.0)",
    )
    parser.add_argument(
        "--temp-interval",
        type=float,
        default=5.0,
        help="seconds between simulated temperature readings (default: 5.0)",
    )
    parser.add_argument("--base-temp", type=float, default=25.0, help="base room temperature in C (default: 25.0)")
    parser.add_argument(
        "--drop-first-command",
        action="store_true",
        help="silently drop the very first /set command received, to exercise retry",
    )
    return parser.parse_args(argv)


class FakeCasita:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.state: dict[str, Any] = {"mode": "off", "target_c": 24.0, "fan": "auto", "swing": "off"}
        self.command_count = 0
        self.lock = threading.Lock()
        self.start_monotonic = time_module.monotonic()
        self.stop_event = threading.Event()

        self.status_topic = f"{args.device}/status"
        self.sensor_topic = f"{args.device}/sensor/{args.sensor}/state"
        self.set_topic = f"{args.device}/climate/{args.climate_object_id}/set"

        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"fake-{args.device}")
        if args.username:
            self.client.username_pw_set(args.username, args.password)
        self.client.will_set(self.status_topic, payload="offline", qos=1, retain=True)
        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message
        self.client.on_disconnect = self.on_disconnect

    def state_topic(self, field: str) -> str:
        suffix = FIELD_STATE_SUFFIX[field]
        return f"{self.args.device}/climate/{self.args.climate_object_id}/{suffix}/state"

    # --- MQTT callbacks (paho-mqtt 2.x, CallbackAPIVersion.VERSION2) -----

    def on_connect(self, client: mqtt.Client, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
        log(f"connected to {self.args.broker}:{self.args.port} as device={self.args.device}")
        client.publish(self.status_topic, payload="online", qos=1, retain=True)
        client.subscribe(self.set_topic, qos=1)
        log(f"subscribed to {self.set_topic}")
        self.publish_full_state()

    def on_disconnect(self, client: mqtt.Client, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
        log(f"disconnected (reason_code={reason_code})")

    def on_message(self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage) -> None:
        if msg.topic != self.set_topic:
            return
        with self.lock:
            self.command_count += 1
            is_first_command_ever = self.command_count == 1
        if self.args.drop_first_command and is_first_command_ever:
            log(f"dropping first command ever (payload={msg.payload!r}) to exercise orchestrator retry")
            return
        try:
            fields = json.loads(msg.payload.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            log(f"ignoring malformed set payload {msg.payload!r}: {exc}")
            return
        log(f"received set command: {fields}")
        with self.lock:
            self.state.update(fields)
            snapshot = dict(self.state)
        timer = threading.Timer(self.args.delay, self.echo_state, args=(snapshot,))
        timer.daemon = True
        timer.start()

    # --- state publishing -------------------------------------------------

    def echo_state(self, snapshot: dict[str, Any]) -> None:
        for field in ("mode", "target_c", "fan", "swing"):
            value = snapshot[field]
            payload = f"{float(value):.1f}" if field == "target_c" else str(value)
            self.client.publish(self.state_topic(field), payload=payload, qos=1, retain=True)
        log(f"echoed state (single IR blast): {snapshot}")

    def publish_full_state(self) -> None:
        with self.lock:
            snapshot = dict(self.state)
        self.echo_state(snapshot)

    def publish_temperature(self) -> None:
        elapsed = time_module.monotonic() - self.start_monotonic
        temp = self.args.base_temp + 1.5 * math.sin(elapsed / 120)
        payload = f"{temp:.1f}"
        self.client.publish(self.sensor_topic, payload=payload, qos=1, retain=True)
        log(f"published temperature {payload}")

    # --- lifecycle ----------------------------------------------------

    def run(self) -> None:
        self.client.connect(self.args.broker, self.args.port, keepalive=30)
        self.client.loop_start()
        try:
            while not self.stop_event.is_set():
                self.publish_temperature()
                self.stop_event.wait(self.args.temp_interval)
        finally:
            log("shutting down, publishing offline")
            self.client.publish(self.status_topic, payload="offline", qos=1, retain=True)
            time_module.sleep(0.2)  # give the publish a moment to leave the socket
            self.client.loop_stop()
            self.client.disconnect()

    def stop(self) -> None:
        self.stop_event.set()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    node = FakeCasita(args)

    def handle_sigint(signum: int, frame: Any) -> None:
        log("Ctrl-C received, stopping")
        node.stop()

    signal.signal(signal.SIGINT, handle_sigint)
    node.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())

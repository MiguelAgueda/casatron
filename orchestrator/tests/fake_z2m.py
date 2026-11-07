#!/usr/bin/env python3
"""fake_z2m.py — standalone MQTT simulator of Zigbee2MQTT for one light group.

Runs as a plain script (no casatron package import), like fake_casita.py.

- Subscribes to zigbee2mqtt/<group>/set and to each light's /set (Casatron
  commands the lights one by one). After 0.2 s it publishes the merged state
  (retained) to zigbee2mqtt/<group> and to each light; the three lights are
  simulated as always matching.
- Rejects and logs loudly any set payload with keys outside
  {state, brightness, color_temp, transition} (Casatron must never send colour keys).
- Publishes retained "online" availability for each light and the remote.
- Reads stdin lines: power, up, down, hue. Each publishes the matching Hue
  Dimmer gen 2 (RWL022) "action" message, retained like the real config
  (device_options.retain); power also flips the group state, simulating the
  remote's direct genOnOff binding to the group.
- Answers {"state": ""} on zigbee2mqtt/<group>/get with the current group state.

Usage:
    python orchestrator/tests/fake_z2m.py --username casatron --password ...
"""
from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from typing import Any

import paho.mqtt.client as mqtt

PREFIX = "[fake_z2m]"
BASE = "zigbee2mqtt"
ALLOWED_KEYS = {"state", "brightness", "color_temp", "transition"}
# stdin word -> Z2M Hue Dimmer action (mirrors casatron.mqtt.REMOTE_ACTIONS inputs).
STDIN_ACTIONS = {
    "power": "on_press",
    "up": "up_press",
    "down": "down_press",
    "hue": "off_press",     # RWL022 reports its Hue button as off_press
}


def log(msg: str) -> None:
    print(f"{PREFIX} {msg}", flush=True)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Simulate Zigbee2MQTT for one light group.")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=1883)
    p.add_argument("--username", default="")
    p.add_argument("--password", default="")
    p.add_argument("--group", default="living_room")
    p.add_argument("--lights", default="play_left,play_right,floor_lamp", help="comma-separated")
    p.add_argument("--remote", default="living_room_dimmer")
    return p.parse_args(argv)


class FakeZ2M:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.lights = [x for x in args.lights.split(",") if x]
        self.state: dict[str, Any] = {"state": "OFF", "brightness": 254, "color_temp": 370}
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.set_topics = [f"{BASE}/{name}/set" for name in [args.group, *self.lights]]
        self.get_topic = f"{BASE}/{args.group}/get"
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="fake-z2m")
        if args.username:
            self.client.username_pw_set(args.username, args.password)
        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message

    def on_connect(self, client: mqtt.Client, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
        log(f"connected to {self.args.host}:{self.args.port}")
        for topic in self.set_topics:
            client.subscribe(topic, qos=1)
        client.subscribe(self.get_topic, qos=1)
        for name in [*self.lights, self.args.remote]:
            client.publish(f"{BASE}/{name}/availability", json.dumps({"state": "online"}), qos=1, retain=True)
        self.publish_state()

    def on_message(self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage) -> None:
        if msg.topic == self.get_topic:
            log(f"received get: {msg.payload!r}")
            self.publish_state_later()
            return
        try:
            fields = json.loads(msg.payload.decode("utf-8"))
            if not isinstance(fields, dict):
                raise ValueError("not a JSON object")
        except (ValueError, UnicodeDecodeError) as exc:
            log(f"!!! REJECTED malformed set payload {msg.payload!r}: {exc}")
            return
        bad = set(fields) - ALLOWED_KEYS
        if bad:
            log(f"!!! REJECTED set payload with disallowed keys {sorted(bad)}: {fields}")
            return
        log(f"received set on {msg.topic}: {fields}")
        with self.lock:
            self.state.update({k: v for k, v in fields.items() if k != "transition"})
        self.publish_state_later()

    def publish_state_later(self) -> None:
        t = threading.Timer(0.2, self.publish_state)
        t.daemon = True
        t.start()

    def publish_state(self) -> None:
        with self.lock:
            payload = json.dumps(self.state)
        for name in [self.args.group, *self.lights]:
            self.client.publish(f"{BASE}/{name}", payload, qos=1, retain=True)
        log(f"published state: {payload}")

    def handle_line(self, line: str) -> None:
        word = line.strip().lower()
        if not word:
            return
        action = STDIN_ACTIONS.get(word)
        if action is None:
            log(f"unknown command {word!r}; use one of {sorted(STDIN_ACTIONS)}")
            return
        if word == "power":
            with self.lock:
                on = self.state["state"] != "ON"
                self.state["state"] = "ON" if on else "OFF"
            self.publish_state_later()
        # Retained, like the real Z2M with device_options.retain: true. Casatron
        # must ignore the replayed press when it (re)connects.
        self.client.publish(f"{BASE}/{self.args.remote}", json.dumps({"action": action, "battery": 90}), qos=1, retain=True)
        log(f"remote action: {action}")

    def run(self) -> None:
        self.client.connect(self.args.host, self.args.port, keepalive=30)
        self.client.loop_start()
        log("type: power, up, down, hue (Ctrl-C quits)")
        threading.Thread(target=self.read_stdin, daemon=True).start()
        try:
            self.stop_event.wait()
        finally:
            self.client.loop_stop()
            self.client.disconnect()

    def read_stdin(self) -> None:
        for line in sys.stdin:
            self.handle_line(line)

    def stop(self) -> None:
        self.stop_event.set()


def main(argv: list[str] | None = None) -> int:
    node = FakeZ2M(parse_args(argv))
    signal.signal(signal.SIGINT, lambda s, f: node.stop())
    signal.signal(signal.SIGTERM, lambda s, f: node.stop())
    node.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())

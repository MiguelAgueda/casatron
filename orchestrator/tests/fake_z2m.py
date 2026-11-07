#!/usr/bin/env python3
"""fake_z2m.py — standalone MQTT simulator of Zigbee2MQTT for one light group.

Runs as a plain script (no casatron package import), like fake_casita.py.

- Keeps a state per light. Subscribes to zigbee2mqtt/<group>/set, which
  applies to every light, and to each light's /set, which applies to that
  light only (Casatron sends colors and pattern frames one light at a time).
  Every key but "transition" is stored, color keys included: a "color" sets
  color_mode "xy" (a {"hex": ...} also gets the x/y real Z2M would report)
  and a "color_temp" sets color_mode "color_temp".
- After 0.2 s it publishes (retained) each light's state to
  zigbee2mqtt/<light>, and to zigbee2mqtt/<group> the group's state: ON if
  any light is on, with the first light's other keys.
- Publishes retained "online" availability for each light and the remote.
- Reads stdin lines: power, up, down, hue. Each publishes the matching Hue
  Dimmer gen 2 (RWL022) "action" message, retained like the real config
  (device_options.retain).
- --remote-power mirrors Casatron's remote_power setting (spec 5.3):
  - binding (default): power also flips the lights (any on -> all off, else
    all on), simulating the remote's direct genOnOff binding to the group.
  - pi: power only publishes the action; Casatron does the toggle.
- Answers {"state": ""} on zigbee2mqtt/<group>/get with the current state.

Usage:
    python orchestrator/tests/fake_z2m.py --username casatron --password ...
    python orchestrator/tests/fake_z2m.py --remote-power pi ...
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
# stdin word -> Z2M Hue Dimmer action (mirrors casatron.mqtt.REMOTE_ACTIONS inputs).
STDIN_ACTIONS = {
    "power": "on_press",
    "up": "up_press",
    "down": "down_press",
    "hue": "off_press",     # RWL022 reports its Hue button as off_press
}


def log(msg: str) -> None:
    print(f"{PREFIX} {msg}", flush=True)


def hex_to_xy(hex_str: str) -> dict[str, float] | None:
    """CIE xy of an sRGB "#rrggbb", as Z2M reports a color; None if invalid."""
    h = hex_str.lstrip("#")
    if len(h) != 6:
        return None
    try:
        rgb = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    except ValueError:
        return None
    r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb)
    X = 0.4124 * r + 0.3576 * g + 0.1805 * b
    Y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    Z = 0.0193 * r + 0.1192 * g + 0.9505 * b
    total = X + Y + Z
    if total <= 0:
        return None
    return {"x": round(X / total, 4), "y": round(Y / total, 4)}


def apply_set(state: dict[str, Any], fields: dict[str, Any]) -> None:
    """Merge a /set payload into one light's state, as Z2M would report it."""
    state.update({k: v for k, v in fields.items() if k != "transition"})
    color = fields.get("color")
    if isinstance(color, dict):
        state["color_mode"] = "xy"
        if isinstance(color.get("hex"), str):
            xy = hex_to_xy(color["hex"])
            if xy is not None:
                state["color"] = {**color, **xy}
    elif "color_temp" in fields:
        state["color_mode"] = "color_temp"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Simulate Zigbee2MQTT for one light group.")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=1883)
    p.add_argument("--username", default="")
    p.add_argument("--password", default="")
    p.add_argument("--group", default="living_room")
    p.add_argument("--lights", default="play_left,play_right,floor_lamp", help="comma-separated")
    p.add_argument("--remote", default="living_room_dimmer")
    p.add_argument("--remote-power", choices=("binding", "pi"), default="binding",
                   help="binding: power flips the lights itself; pi: power only "
                        "publishes the action (match the group's remote_power)")
    return p.parse_args(argv)


class FakeZ2M:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.lights = [x for x in args.lights.split(",") if x]
        initial = {"state": "OFF", "brightness": 254, "color_temp": 370,
                   "color_mode": "color_temp"}
        self.light_state: dict[str, dict[str, Any]] = {n: dict(initial) for n in self.lights}
        # A group listing no lights is simulated as one state of its own.
        self.group_only: dict[str, Any] = dict(initial)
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
        log(f"received set on {msg.topic}: {fields}")
        name = msg.topic[len(BASE) + 1:-len("/set")]
        with self.lock:
            targets = [name] if name in self.light_state else list(self.light_state)
            for n in targets:
                apply_set(self.light_state[n], fields)
            if not self.lights:
                apply_set(self.group_only, fields)
        self.publish_state_later()

    def publish_state_later(self) -> None:
        t = threading.Timer(0.2, self.publish_state)
        t.daemon = True
        t.start()

    def group_state(self) -> dict[str, Any]:
        """ON if any light is on; the other keys from the first light. Lock held."""
        if not self.lights:
            return dict(self.group_only)
        any_on = any(s["state"] == "ON" for s in self.light_state.values())
        return {**self.light_state[self.lights[0]], "state": "ON" if any_on else "OFF"}

    def publish_state(self) -> None:
        with self.lock:
            payloads = {n: json.dumps(s) for n, s in self.light_state.items()}
            payloads[self.args.group] = json.dumps(self.group_state())
        for name, payload in payloads.items():
            self.client.publish(f"{BASE}/{name}", payload, qos=1, retain=True)
            log(f"published {name}: {payload}")

    def flip(self) -> None:
        """The remote's direct binding: any light on -> all off, else all on."""
        with self.lock:
            on = self.group_state()["state"] != "ON"
            for s in [*self.light_state.values(), self.group_only]:
                s["state"] = "ON" if on else "OFF"

    def handle_line(self, line: str) -> None:
        word = line.strip().lower()
        if not word:
            return
        action = STDIN_ACTIONS.get(word)
        if action is None:
            log(f"unknown command {word!r}; use one of {sorted(STDIN_ACTIONS)}")
            return
        if word == "power" and self.args.remote_power == "binding":
            self.flip()
            self.publish_state_later()
        # Retained, like the real Z2M with device_options.retain: true. Casatron
        # must ignore the replayed press when it (re)connects.
        self.client.publish(f"{BASE}/{self.args.remote}", json.dumps({"action": action, "battery": 90}), qos=1, retain=True)
        log(f"remote action: {action}")

    def run(self) -> None:
        self.client.connect(self.args.host, self.args.port, keepalive=30)
        self.client.loop_start()
        log(f"remote power: {self.args.remote_power}")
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

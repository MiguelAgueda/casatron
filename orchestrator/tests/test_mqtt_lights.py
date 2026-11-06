"""Tests for the Zigbee2MQTT binding in casatron.mqtt. No broker: MqttClient
is never connected; tests drive client.dispatch(topic, payload)."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from casatron.config import load_config
from casatron.lights import LightRegistry
from casatron.mqtt import (
    REMOTE_ACTIONS,
    MqttClient,
    bind_light_groups,
    z2m_availability_topic,
    z2m_set_topic,
    z2m_state_topic,
)
from casatron.store import Store

LIGHTS_YAML = """
mqtt: {host: 127.0.0.1, port: 1883, username: u, password: p}
timezone: America/Los_Angeles
web: {bind: 127.0.0.1, port: 8080}
db_path: ":memory:"
location: {lat: 34.05, lon: -118.24}
light_groups:
  - id: living-room
    name: "Living Room"
    z2m_group: living_room
    lights: [play_left, play_right, floor_lamp]
    remote: living_room_dimmer
"""

NOW = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)
GROUP_TOPIC = "zigbee2mqtt/living_room"
REMOTE_TOPIC = "zigbee2mqtt/living_room_dimmer"


class StubClock:
    def now(self):
        return NOW


class StubController:
    def __init__(self):
        self.calls: list[tuple] = []

    def on_remote(self, group_id, action, now):
        self.calls.append(("remote", group_id, action, now))

    def on_group_state(self, group_id, on, now):
        self.calls.append(("state", group_id, on, now))


@pytest.fixture
def rig(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(LIGHTS_YAML)
    cfg = load_config(p)
    store = Store(":memory:")
    registry = LightRegistry(cfg, store)
    client = MqttClient(cfg.mqtt)
    ctrl = StubController()
    bind_light_groups(client, registry, ctrl, StubClock())
    return client, registry.get("living-room"), ctrl


def test_topics():
    assert z2m_state_topic("living_room") == "zigbee2mqtt/living_room"
    assert z2m_set_topic("living_room") == "zigbee2mqtt/living_room/set"
    assert z2m_availability_topic("play_left") == "zigbee2mqtt/play_left/availability"


def test_group_state_routes_on_and_reported_values(rig):
    client, g, ctrl = rig
    client.dispatch(GROUP_TOPIC, json.dumps(
        {"state": "ON", "brightness": 200, "color_temp": 300, "linkquality": 9}))
    assert (g.reported_on, g.reported_brightness, g.reported_color_temp) == (True, 200, 300)
    assert ctrl.calls == [("state", "living-room", True, NOW)]
    client.dispatch(GROUP_TOPIC, json.dumps({"state": "OFF"}))
    assert g.reported_on is False
    assert ctrl.calls[-1] == ("state", "living-room", False, NOW)


def test_remote_action_mapped(rig):
    client, g, ctrl = rig
    client.dispatch(REMOTE_TOPIC, json.dumps({"action": "up_hold", "battery": 90}))
    assert ctrl.calls == [("remote", "living-room", "up", NOW)]
    for action, sem in REMOTE_ACTIONS.items():
        ctrl.calls.clear()
        client.dispatch(REMOTE_TOPIC, json.dumps({"action": action}))
        assert ctrl.calls == [("remote", "living-room", sem, NOW)]


def test_remote_release_and_unknown_ignored(rig):
    client, g, ctrl = rig
    for action in ("up_release", "down_hold_release", "bogus", "", None):
        client.dispatch(REMOTE_TOPIC, json.dumps({"action": action}))
    assert ctrl.calls == []


def test_availability_json_and_plain_string(rig):
    client, g, ctrl = rig
    client.dispatch(z2m_availability_topic("play_left"), '{"state": "online"}')
    client.dispatch(z2m_availability_topic("play_right"), "offline")
    assert g.device_online["play_left"] is True
    assert g.device_online["play_right"] is False
    assert g.device_online["floor_lamp"] is None
    client.dispatch(z2m_availability_topic("living_room_dimmer"), "online")
    assert g.remote_online is True
    client.dispatch(z2m_availability_topic("living_room_dimmer"), '{"state": "offline"}')
    assert g.remote_online is False
    assert ctrl.calls == []


def test_battery_recorded_without_action(rig):
    client, g, ctrl = rig
    client.dispatch(REMOTE_TOPIC, json.dumps({"action": "", "battery": 87}))
    assert g.remote_battery == 87
    client.dispatch(REMOTE_TOPIC, json.dumps({"battery": 85}))
    assert g.remote_battery == 85
    assert ctrl.calls == []


def test_malformed_z2m_payloads_ignored(rig):
    client, g, ctrl = rig
    for payload in ("not json", "{}", '{"state": null}', '[1]'):
        client.dispatch(GROUP_TOPIC, payload)
    client.dispatch(GROUP_TOPIC, '{"brightness": null, "state": "ON"}')
    for payload in ("not json", "{}", '{"action": 7}', '{"battery": null, "action": null}'):
        client.dispatch(REMOTE_TOPIC, payload)
    for payload in ("garbage", "{}", '{"state": null}'):
        client.dispatch(z2m_availability_topic("play_left"), payload)
        client.dispatch(z2m_availability_topic("living_room_dimmer"), payload)
    assert ctrl.calls == [("state", "living-room", True, NOW)]
    assert g.reported_brightness is None
    assert g.device_online["play_left"] is None
    assert g.remote_online is None
    assert g.remote_battery is None

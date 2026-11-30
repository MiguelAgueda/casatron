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
    publish_light_command,
    request_light_group_states,
    z2m_availability_topic,
    z2m_get_topic,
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

    def on_light_state(self, group_id, light, on, now):
        self.calls.append(("light", group_id, light, on))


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
    assert z2m_get_topic("living_room") == "zigbee2mqtt/living_room/get"


def test_group_state_keeps_the_raw_message(rig):
    client, g, ctrl = rig
    assert g.group_state == {}
    msg = {"state": "ON", "brightness": 200, "effect": "candle", "linkquality": 9}
    client.dispatch(GROUP_TOPIC, json.dumps(msg))
    assert g.group_state == msg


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


NIGHT = datetime(2026, 11, 6, 11, 0, tzinfo=timezone.utc)  # 03:00 PST


class NightClock:
    def now(self):
        return NIGHT


@pytest.fixture
def night_rig(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(LIGHTS_YAML)
    cfg = load_config(p)
    registry = LightRegistry(cfg, Store(":memory:"))
    client = MqttClient(cfg.mqtt)
    ctrl = StubController()
    bind_light_groups(client, registry, ctrl, NightClock())
    return client, registry.get("living-room"), ctrl


@pytest.mark.parametrize("action", ["off_press", "up_press", "on_press"])
def test_retained_remote_press_is_never_acted_on(night_rig, action):
    """Z2M retains device state (device_options.retain), so the broker replays
    the remote's last press on every (re)connect. At 03:00 that must not turn
    anything on; only the battery reading is taken from it."""
    client, g, ctrl = night_rig
    client.dispatch(REMOTE_TOPIC, json.dumps({"action": action, "battery": 64}), retain=True)
    assert ctrl.calls == []
    assert g.remote_battery == 64


def test_live_remote_press_still_routes_at_night(night_rig):
    client, g, ctrl = night_rig
    client.dispatch(REMOTE_TOPIC, json.dumps({"action": "off_press", "battery": 64}), retain=False)
    assert ctrl.calls == [("remote", "living-room", "resume", NIGHT)]


def test_retained_group_state_is_still_live_state(night_rig):
    """Only the remote's action ignores retained delivery; group state (retained
    or a /get reply) is how a restart learns the real on/off."""
    client, g, ctrl = night_rig
    client.dispatch(GROUP_TOPIC, json.dumps({"state": "OFF"}), retain=True)
    assert ctrl.calls == [("state", "living-room", False, NIGHT)]
    assert g.reported_on is False


def test_retain_flag_reaches_only_handlers_that_ask(night_rig):
    client, g, ctrl = night_rig
    seen = []
    client.subscribe("plain/topic", lambda t, p: seen.append(("plain", t, p)))
    client.subscribe("aware/topic", lambda t, p, retain: seen.append(("aware", retain)),
                     with_retain=True)
    client.dispatch("plain/topic", "x", retain=True)
    client.dispatch("aware/topic", "x", retain=True)
    client.dispatch("aware/topic", "x")
    assert seen == [("plain", "plain/topic", "x"), ("aware", True), ("aware", False)]


TWO_GROUPS_YAML = LIGHTS_YAML + """
  - id: bedroom
    name: "Bedroom"
    z2m_group: bedroom_lights
    lights: [bed_lamp]
"""


class _RecordingPaho:
    def __init__(self):
        self.published = []

    def publish(self, topic, payload=None, qos=0, retain=False):
        self.published.append((topic, payload, qos, retain))


def test_startup_requests_each_group_state(tmp_path, monkeypatch):
    """A /get makes Z2M report each group's current state even if the group
    topic is not retained, so a restart can resume the glide (or see that the
    owner switched off while Casatron was down)."""
    p = tmp_path / "c.yaml"
    p.write_text(TWO_GROUPS_YAML)
    cfg = load_config(p)
    registry = LightRegistry(cfg, Store(":memory:"))
    client = MqttClient(cfg.mqtt)
    recorder = _RecordingPaho()
    monkeypatch.setattr(client, "_client", recorder)
    request_light_group_states(client, registry)
    assert recorder.published == [
        ("zigbee2mqtt/living_room/get", json.dumps({"state": ""}), 1, False),
        ("zigbee2mqtt/bedroom_lights/get", json.dumps({"state": ""}), 1, False),
    ]


def test_every_mapped_remote_action_is_one_the_controller_knows():
    from casatron import light_controller
    assert set(REMOTE_ACTIONS.values()) <= light_controller.SEMANTIC_ACTIONS


def test_remote_actions_match_the_real_rwl022():
    """Names read off the paired Hue Dimmer gen 2 on 2026-11-06: the Hue button
    arrives as off_press and must resume the schedule, never act as power."""
    assert REMOTE_ACTIONS == {
        "on_press": "power",
        "up_press": "up",
        "up_hold": "up",
        "down_press": "down",
        "down_hold": "down",
        "off_press": "resume",
    }


def test_light_commands_go_to_each_light_not_the_group(tmp_path, monkeypatch):
    """A Z2M group command is a Zigbee broadcast, and the coordinator only lets
    about 15 through per ~9 s. Fast remote presses then failed with BUSY on
    the real lights (2026-11-06) and could even land brightness from one step
    with warmth from another. Per-light (unicast) sends are acked and are not
    rate-limited that way, so every light gets the same payload directly."""
    p = tmp_path / "c.yaml"
    p.write_text(TWO_GROUPS_YAML)
    cfg = load_config(p)
    client = MqttClient(cfg.mqtt)
    recorder = _RecordingPaho()
    monkeypatch.setattr(client, "_client", recorder)
    payload = {"state": "ON", "brightness": 64, "color_temp": 455, "transition": 0.4}
    publish_light_command(client, cfg.light_groups[0], payload)
    body = json.dumps(payload)
    assert recorder.published == [
        ("zigbee2mqtt/play_left/set", body, 1, False),
        ("zigbee2mqtt/play_right/set", body, 1, False),
        ("zigbee2mqtt/floor_lamp/set", body, 1, False),
    ]


def test_group_without_listed_lights_is_commanded_as_a_group(tmp_path, monkeypatch):
    p = tmp_path / "c.yaml"
    p.write_text(LIGHTS_YAML.replace("    lights: [play_left, play_right, floor_lamp]\n", ""))
    cfg = load_config(p)
    assert cfg.light_groups[0].lights == ()
    client = MqttClient(cfg.mqtt)
    recorder = _RecordingPaho()
    monkeypatch.setattr(client, "_client", recorder)
    publish_light_command(client, cfg.light_groups[0], {"state": "OFF"})
    assert recorder.published == [
        ("zigbee2mqtt/living_room/set", json.dumps({"state": "OFF"}), 1, False),
    ]


def test_light_state_routed(rig):
    client, group, ctrl = rig
    client.dispatch("zigbee2mqtt/play_left", json.dumps({"state": "OFF", "brightness": 10}))
    assert group.light_state["play_left"]["state"] == "OFF"
    assert ("light", "living-room", "play_left", False) in ctrl.calls


def test_light_state_malformed_ignored(rig):
    client, group, ctrl = rig
    client.dispatch("zigbee2mqtt/play_left", "not json")
    assert group.light_state["play_left"] == {}
    assert not [c for c in ctrl.calls if c[0] == "light"]


def test_publish_subset_of_lights(tmp_path, monkeypatch):
    p = tmp_path / "c.yaml"
    p.write_text(LIGHTS_YAML)
    cfg = load_config(p)
    client = MqttClient(cfg.mqtt)
    recorder = _RecordingPaho()
    monkeypatch.setattr(client, "_client", recorder)
    publish_light_command(client, cfg.light_groups[0], {"state": "OFF"}, ("play_right",))
    assert recorder.published == [
        ("zigbee2mqtt/play_right/set", json.dumps({"state": "OFF"}), 1, False),
    ]

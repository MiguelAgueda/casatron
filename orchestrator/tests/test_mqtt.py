"""Tests for casatron.mqtt: topic helpers, dispatch routing, bind_units.

No broker, no network: MqttClient is constructed but connect() is never
called; tests drive client.dispatch(topic, payload) directly.
"""
from __future__ import annotations

import json

import pytest

from casatron.mqtt import (
    FIELD_STATE_TOPIC,
    HEARTBEAT_TOPIC,
    MqttClient,
    bind_units,
    climate_set_topic,
    climate_state_topic,
    sensor_state_topic,
    status_topic,
)
from casatron.registry import TempReading

DEVICE = "casita-1"
CLIMATE_OBJ = "ac"
SENSOR_OBJ = "room_temperature"


# --- topic helpers -----------------------------------------------------


def test_status_topic():
    assert status_topic(DEVICE) == "casita-1/status"


def test_sensor_state_topic():
    assert sensor_state_topic(DEVICE, SENSOR_OBJ) == "casita-1/sensor/room_temperature/state"


def test_climate_set_topic():
    assert climate_set_topic(DEVICE, CLIMATE_OBJ) == "casita-1/climate/ac/set"


def test_climate_state_topic_all_fields():
    assert climate_state_topic(DEVICE, CLIMATE_OBJ, "mode") == "casita-1/climate/ac/mode/state"
    assert (
        climate_state_topic(DEVICE, CLIMATE_OBJ, "target_c")
        == "casita-1/climate/ac/target_temperature/state"
    )
    assert climate_state_topic(DEVICE, CLIMATE_OBJ, "fan") == "casita-1/climate/ac/fan_mode/state"
    assert climate_state_topic(DEVICE, CLIMATE_OBJ, "swing") == "casita-1/climate/ac/swing_mode/state"


def test_heartbeat_topic_constant():
    assert HEARTBEAT_TOPIC == "casatron/heartbeat"


def test_field_state_topic_mapping():
    assert FIELD_STATE_TOPIC == {
        "mode": "mode",
        "target_c": "target_temperature",
        "fan": "fan_mode",
        "swing": "swing_mode",
    }


# --- dispatch routing ----------------------------------------------------


def test_dispatch_routes_to_matching_filter_only(cfg):
    calls = []
    client = MqttClient(cfg.mqtt)
    client.subscribe("casita-1/status", lambda t, p: calls.append(("status", t, p)))
    client.subscribe("casita-1/sensor/+/state", lambda t, p: calls.append(("sensor", t, p)))

    client.dispatch("casita-1/status", "online")

    assert calls == [("status", "casita-1/status", "online")]


def test_dispatch_wildcard_filter(cfg):
    calls = []
    client = MqttClient(cfg.mqtt)
    client.subscribe("casita-1/#", lambda t, p: calls.append((t, p)))

    client.dispatch("casita-1/climate/ac/mode/state", "cool")

    assert calls == [("casita-1/climate/ac/mode/state", "cool")]


def test_dispatch_handler_exception_does_not_block_others(cfg):
    calls = []

    def boom(topic: str, payload: str) -> None:
        raise RuntimeError("boom")

    client = MqttClient(cfg.mqtt)
    client.subscribe("casita-1/status", boom)
    client.subscribe("casita-1/status", lambda t, p: calls.append((t, p)))

    client.dispatch("casita-1/status", "online")

    assert calls == [("casita-1/status", "online")]


# --- bind_units ------------------------------------------------------------


class RecordingVerifier:
    def __init__(self):
        self.calls = []

    def on_state(self, unit_id, field, value):
        self.calls.append((unit_id, field, value))


@pytest.fixture
def verifier():
    return RecordingVerifier()


@pytest.fixture
def bound_client(cfg, registry, verifier, clock):
    client = MqttClient(cfg.mqtt)
    bind_units(client, registry, verifier, clock)
    return client


def test_bind_units_status_online_offline(bound_client, registry, clock):
    unit = registry.get("casita-1")

    bound_client.dispatch("casita-1/status", "online")
    assert unit.available is True
    assert unit.last_seen == clock.now()

    clock.advance(5)
    bound_client.dispatch("casita-1/status", "offline")
    assert unit.available is False
    assert unit.last_seen == clock.now()


def test_bind_units_temp_state_valid(bound_client, registry, clock):
    unit = registry.get("casita-1")

    bound_client.dispatch("casita-1/sensor/room_temperature/state", "24.7")

    assert unit.temp == TempReading(24.7, clock.now())
    assert unit.last_seen == clock.now()


def test_bind_units_temp_state_garbage_ignored(bound_client, registry, clock):
    unit = registry.get("casita-1")
    bound_client.dispatch("casita-1/sensor/room_temperature/state", "24.7")
    before = unit.temp

    bound_client.dispatch("casita-1/sensor/room_temperature/state", "garbage")

    assert unit.temp == before


def test_bind_units_mode_state(bound_client, registry, store, verifier, clock):
    unit = registry.get("casita-1")

    bound_client.dispatch("casita-1/climate/ac/mode/state", "cool")

    assert unit.state["mode"] == "cool"
    assert unit.last_seen == clock.now()
    assert store.get_last_mode("casita-1") == "cool"
    assert ("casita-1", "mode", "cool") in verifier.calls


def test_bind_units_target_temperature_state(bound_client, registry, verifier):
    unit = registry.get("casita-1")

    bound_client.dispatch("casita-1/climate/ac/target_temperature/state", "22.0")

    assert unit.state["target_c"] == 22.0
    assert isinstance(unit.state["target_c"], float)
    assert ("casita-1", "target_c", "22.0") in verifier.calls


def test_bind_units_target_temperature_garbage(bound_client, registry, verifier):
    unit = registry.get("casita-1")

    bound_client.dispatch("casita-1/climate/ac/target_temperature/state", "not-a-float")

    assert "target_c" not in unit.state
    # verifier still gets the raw string per contract
    assert ("casita-1", "target_c", "not-a-float") in verifier.calls


def test_bind_units_fan_and_swing_state(bound_client, registry, verifier):
    unit = registry.get("casita-1")

    bound_client.dispatch("casita-1/climate/ac/fan_mode/state", "high")
    bound_client.dispatch("casita-1/climate/ac/swing_mode/state", "vertical")

    assert unit.state["fan"] == "high"
    assert unit.state["swing"] == "vertical"
    assert ("casita-1", "fan", "high") in verifier.calls
    assert ("casita-1", "swing", "vertical") in verifier.calls


def test_bind_units_climate_state_always_calls_verifier_even_on_parse_failure(
    bound_client, verifier
):
    bound_client.dispatch("casita-1/climate/ac/mode/state", "cool")
    assert len(verifier.calls) == 1
    bound_client.dispatch("casita-1/climate/ac/target_temperature/state", "garbage")
    assert len(verifier.calls) == 2


# --- publish_json -----------------------------------------------------------


class _RecordingPahoClient:
    def __init__(self):
        self.published = []

    def publish(self, topic, payload=None, qos=0, retain=False):
        self.published.append((topic, payload, qos, retain))


def test_publish_json_serializes_and_uses_qos1(cfg, monkeypatch):
    client = MqttClient(cfg.mqtt)
    recorder = _RecordingPahoClient()
    monkeypatch.setattr(client, "_client", recorder)

    client.publish_json("casita-1/climate/ac/set", {"mode": "cool", "target_c": 22.0})

    assert len(recorder.published) == 1
    topic, payload, qos, retain = recorder.published[0]
    assert topic == "casita-1/climate/ac/set"
    assert json.loads(payload) == {"mode": "cool", "target_c": 22.0}
    assert qos == 1
    assert retain is False


def test_publish_uses_qos1_and_retain_flag(cfg, monkeypatch):
    client = MqttClient(cfg.mqtt)
    recorder = _RecordingPahoClient()
    monkeypatch.setattr(client, "_client", recorder)

    client.publish("casatron/heartbeat", "12345")

    topic, payload, qos, retain = recorder.published[0]
    assert topic == "casatron/heartbeat"
    assert payload == "12345"
    assert qos == 1
    assert retain is False

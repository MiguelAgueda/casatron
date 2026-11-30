"""Tests for casatron.mqtt: topic helpers, dispatch routing, bind_units.

No broker, no network: MqttClient is constructed but connect() is never
called; tests drive client.dispatch(topic, payload) directly.
"""
from __future__ import annotations

import json
from datetime import timedelta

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


# --- remote-only units: no sensor subscription --------------------------

SENSORLESS_YAML = """
mqtt: {host: 127.0.0.1, port: 1883, username: u, password: p}
timezone: America/Los_Angeles
web: {bind: 127.0.0.1, port: 8080}
db_path: ":memory:"
units:
  - id: casita-1
    name: "Bedroom"
    climate_object_id: ac
    temp_sensor_object_id: null
    schedule:
      enabled: true
      on_time: "22:30"
      off_time: "07:00"
      mode: cool
      setpoint_c: 22
      fan: auto
      temp_gate: {enabled: false, above_c: 24.5}
"""


def _sensorless_registry(tmp_path):
    from casatron.config import load_config
    from casatron.registry import Registry
    from casatron.store import Store
    p = tmp_path / "sensorless.yaml"
    p.write_text(SENSORLESS_YAML)
    return Registry(load_config(p), Store(":memory:"))


def test_remote_only_unit_subscribes_to_no_sensor_topic(tmp_path, clock):
    """Without this, bind_units subscribes to the garbage topic
    '<device>/sensor/None/state' -- harmless-looking, but a real
    subscription that can still land a reading on a unit that has no sensor.
    """
    from casatron.config import MqttConfig

    reg = _sensorless_registry(tmp_path)
    client = MqttClient(MqttConfig("127.0.0.1", 1883, "u", "p"))

    class _V:
        def on_state(self, unit_id, field, value):
            pass

    bind_units(client, reg, _V(), clock)

    sensor_filters = [f for f, _ in client._handlers if "/sensor/" in f]
    assert sensor_filters == []


def test_remote_only_unit_ignores_a_publish_on_its_sensor_topic(tmp_path, clock):
    from casatron.config import MqttConfig

    reg = _sensorless_registry(tmp_path)
    client = MqttClient(MqttConfig("127.0.0.1", 1883, "u", "p"))

    class _V:
        def on_state(self, unit_id, field, value):
            pass

    bind_units(client, reg, _V(), clock)
    client.dispatch(f"{DEVICE}/sensor/None/state", "27.2")

    assert reg.get(DEVICE).temp is None


def test_normal_unit_still_receives_temperature(registry, clock):
    from casatron.config import MqttConfig

    client = MqttClient(MqttConfig("127.0.0.1", 1883, "u", "p"))

    class _V:
        def on_state(self, unit_id, field, value):
            pass

    bind_units(client, registry, _V(), clock)
    client.dispatch(sensor_state_topic(DEVICE, SENSOR_OBJ), "27.2")

    assert registry.get(DEVICE).temp is not None
    assert registry.get(DEVICE).temp.value_c == 27.2


def test_incoming_mode_off_clears_off_timer(bound_client, registry, clock):
    """The node flips its climate entity to off when the AC's timer elapses:
    the only positive evidence the unit actually stopped."""
    unit = registry.get("casita-1")
    unit.set_off_timer(clock.now() + timedelta(minutes=120))

    bound_client.dispatch("casita-1/climate/ac/mode/state", "cool")
    assert unit.off_timer(clock.now()) is not None

    bound_client.dispatch("casita-1/climate/ac/mode/state", "off")
    assert unit.off_timer(clock.now()) is None


# --- IR self-check topics ------------------------------------------------


def test_ir_topics():
    from casatron.mqtt import ir_rx_topic, ir_tx_topic

    assert ir_tx_topic(DEVICE) == "casita-1/ir/tx"
    assert ir_rx_topic(DEVICE) == "casita-1/ir/rx"


def test_bind_units_routes_ir_tx_and_rx_to_the_self_check(cfg, registry, verifier, clock):
    from casatron.mqtt import ir_rx_topic, ir_tx_topic

    class _Check:
        def __init__(self):
            self.tx: list[tuple[str, str]] = []
            self.rx: list[tuple[str, str]] = []

        def on_tx(self, unit_id, payload):
            self.tx.append((unit_id, payload))

        def on_rx(self, unit_id, payload):
            self.rx.append((unit_id, payload))

    check = _Check()
    client = MqttClient(cfg.mqtt)
    bind_units(client, registry, verifier, clock, ir_check=check)
    client.dispatch(ir_tx_topic(DEVICE), '{"bytes":"02","len":1}')
    client.dispatch(ir_rx_topic(DEVICE), '{"bytes":"02","len":1,"ok":true,"edges":231}')
    assert check.tx == [("casita-1", '{"bytes":"02","len":1}')]
    assert check.rx == [("casita-1", '{"bytes":"02","len":1,"ok":true,"edges":231}')]


def test_bind_units_without_self_check_ignores_ir_topics(bound_client):
    from casatron.mqtt import ir_tx_topic

    bound_client.dispatch(ir_tx_topic(DEVICE), '{"bytes":"02","len":1}')  # must not raise


def test_incoming_mode_off_ends_a_started_wake_plan(bound_client, registry, clock):
    """Before the start, "off" is the echo of the arming frame and the plan
    stays; after it, "off" means the AC's own off timer elapsed."""
    unit = registry.get("casita-1")
    unit.set_wake_plan(clock.now() + timedelta(hours=5), clock.now() + timedelta(hours=9))

    bound_client.dispatch("casita-1/climate/ac/mode/state", "off")
    assert unit.wake_plan(clock.now()) is not None

    clock.advance(5 * 3600)
    bound_client.dispatch("casita-1/climate/ac/mode/state", "cool")
    assert unit.wake_plan(clock.now()) is not None
    bound_client.dispatch("casita-1/climate/ac/mode/state", "off")
    assert unit.wake_plan(clock.now()) is None


# --- extras topic and last active mode ---------------------------------------


EXTRAS_TOPIC = "casita-1/climate/ac/extras/state"


def test_climate_extras_state_topic():
    from casatron.mqtt import climate_extras_state_topic

    assert climate_extras_state_topic("casita-1", "ac") == EXTRAS_TOPIC


def test_extras_payload_updates_state_and_verifier(bound_client, registry, verifier):
    unit = registry.get("casita-1")
    payload = {"quiet": True, "sleep": False, "powerful": False, "econo": False,
               "breeze": False, "display": False, "ion": False}

    bound_client.dispatch(EXTRAS_TOPIC, json.dumps(payload))

    assert unit.extras_seen is True
    assert unit.state["quiet"] is True and unit.state["sleep"] is False
    assert ("casita-1", "quiet", "true") in verifier.calls
    assert ("casita-1", "sleep", "false") in verifier.calls


def test_extras_payload_malformed_ignored(bound_client, registry, verifier):
    unit = registry.get("casita-1")

    bound_client.dispatch(EXTRAS_TOPIC, "nope")
    bound_client.dispatch(EXTRAS_TOPIC, "[1]")

    assert unit.extras_seen is False
    assert verifier.calls == []


def test_mode_state_records_last_active_mode(bound_client, registry):
    unit = registry.get("casita-1")

    bound_client.dispatch("casita-1/climate/ac/mode/state", "dry")
    bound_client.dispatch("casita-1/climate/ac/mode/state", "off")

    assert unit.last_active_mode() == "dry"

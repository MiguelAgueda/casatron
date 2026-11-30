"""Zigbee sensor readings (casatron.sensors) and the per-unit temperature
source feeding the schedule's temperature gate. No broker: tests call
SensorRegistry methods directly or drive client.dispatch()."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from casatron.config import ConfigError, load_config
from casatron.mqtt import MqttClient, bind_sensors, z2m_availability_topic, z2m_state_topic
from casatron.registry import Registry, TempReading
from casatron.scheduler import TEMP_MAX_AGE, evaluate_on
from casatron.sensors import (
    UNCHANGED_WARN_AFTER,
    ZIGBEE_TEMP_MAX_AGE,
    SensorRegistry,
)
from casatron.store import Store
from casatron.web import create_app, unit_json

UNIT_ID = "casita-1"
TOP = "stairs_motion_top"
BOTTOM = "stairs_motion_bottom"
T0 = datetime(2026, 11, 28, 21, 0, tzinfo=timezone.utc)

BASE = """
mqtt: {host: 127.0.0.1, port: 1883, username: u, password: p}
timezone: America/Los_Angeles
web: {bind: 127.0.0.1, port: 8080}
db_path: ":memory:"
"""

MOTION = """
motion_lights:
  - id: stairs
    name: Stairs
    lights: [stairs_strip]
    sensors: [stairs_motion_bottom, stairs_motion_top]
"""

UNIT = """
units:
  - id: casita-1
    name: "Bedroom"
    temp_sensor_object_id: %(sensor)s
%(source)s    schedule:
      enabled: true
      on_time: "22:30"
      off_time: "07:00"
      mode: cool
      setpoint_c: 22
      fan: auto
      temp_gate: {enabled: %(gate)s, above_c: 20}
"""

SENSORS = """
sensors:
  stairs_motion_top: "Stairs top"
"""


def unit_yaml(sensor="room_temperature", source=None, gate="true") -> str:
    line = f"    temp_source: {source}\n" if source is not None else ""
    return UNIT % {"sensor": sensor, "source": line, "gate": gate}


def load(tmp_path, text):
    p = tmp_path / "config.yaml"
    p.write_text(BASE + text)
    return load_config(p)


class Setup:
    def __init__(self, cfg):
        self.cfg = cfg
        self.sensors = SensorRegistry(cfg)
        self.store = Store(":memory:")
        self.registry = Registry(cfg, self.store, self.sensors)
        self.unit = self.registry.get(UNIT_ID)


@pytest.fixture
def zig(tmp_path):
    """A unit with its own node sensor, set to read the top stairs sensor."""
    s = Setup(load(tmp_path, SENSORS + MOTION + unit_yaml(source=TOP)))
    yield s
    s.store.close()


class StubVerifier:
    def __init__(self):
        self.sent: list = []

    def send(self, unit, payload):
        self.sent.append((unit.id, dict(payload)))

    def is_awaiting(self, unit_id):
        return False


class StubScheduler:
    def __init__(self):
        self.reset_calls: list[str] = []

    def reset_unit(self, unit_id):
        self.reset_calls.append(unit_id)


class StubClock:
    def __init__(self, now):
        self._now = now

    def now(self):
        return self._now


# -- config ------------------------------------------------------------------

def test_sensors_config_names_and_tracking(tmp_path):
    cfg = load(tmp_path, SENSORS + MOTION)
    assert cfg.sensor_names == {TOP: "Stairs top"}
    reg = SensorRegistry(cfg)
    assert reg.ids == [TOP, BOTTOM]
    assert reg.get(TOP).name == "Stairs top"
    assert reg.get(BOTTOM).name == "Stairs motion bottom"


def test_sensor_names_default_empty(cfg):
    assert cfg.sensor_names == {}
    assert SensorRegistry(cfg).ids == []


def test_sensors_config_rejects_bad_shapes(tmp_path):
    with pytest.raises(ConfigError, match="sensors"):
        load(tmp_path, "sensors: [stairs_motion_top]\n" + MOTION)
    with pytest.raises(ConfigError, match="sensors"):
        load(tmp_path, "sensors: {stairs_motion_top: 3}\n" + MOTION)
    with pytest.raises(ConfigError, match="reserved"):
        load(tmp_path, "sensors: {none: None}\n" + MOTION)


def test_temp_source_config_validation(tmp_path):
    with pytest.raises(ConfigError, match="temp_source"):
        load(tmp_path, SENSORS + MOTION + unit_yaml(source="bogus"))
    with pytest.raises(ConfigError, match="temp_source"):
        load(tmp_path, SENSORS + MOTION + unit_yaml(sensor="null", source="node", gate="false"))
    # A gate with no source can never pass, whichever way the source is none.
    with pytest.raises(ConfigError, match=UNIT_ID):
        load(tmp_path, SENSORS + MOTION + unit_yaml(source="none"))
    # A remote-only unit may gate on a Zigbee sensor.
    cfg = load(tmp_path, SENSORS + MOTION + unit_yaml(sensor="null", source=TOP))
    assert cfg.units[0].temp_source == TOP
    assert load(tmp_path, SENSORS + MOTION + unit_yaml()).units[0].temp_source is None


# -- readings ----------------------------------------------------------------

def test_on_state_records_fields(zig):
    zig.sensors.on_state(TOP, {"temperature": 14.23, "illuminance": 2, "occupancy": True,
                               "battery": 100}, T0, retained=False)
    s = zig.sensors.get(TOP)
    assert s.temperature == TempReading(14.23, T0)
    assert s.temperature_live is True
    assert s.illuminance == 2
    assert s.illuminance_at == T0
    assert s.occupancy is True
    assert s.last_motion_at == T0
    assert s.battery == 100

    later = T0 + timedelta(minutes=1)
    zig.sensors.on_state(TOP, {"temperature": "x", "illuminance": None, "occupancy": False,
                               "battery": True}, later, retained=False)
    s = zig.sensors.get(TOP)
    assert s.temperature == TempReading(14.23, T0)
    assert s.illuminance_at == T0
    assert s.occupancy is False
    assert s.last_motion_at == T0
    assert s.battery == 100


def test_retained_occupancy_is_not_motion(zig):
    zig.sensors.on_state(TOP, {"occupancy": True, "illuminance": 5}, T0, retained=True)
    s = zig.sensors.get(TOP)
    assert s.occupancy is True
    assert s.last_motion_at is None
    assert s.illuminance == 5


def test_retained_temperature_never_passes_gate(zig):
    on_time = T0
    zig.sensors.on_state(TOP, {"temperature": 25}, on_time - timedelta(minutes=1), retained=True)
    assert zig.sensors.get(TOP).temperature_live is False
    assert zig.unit.source_temp() is None
    d = evaluate_on(zig.unit, on_time)
    assert d.action == "failed"
    assert "stale" in d.reason

    zig.sensors.on_state(TOP, {"temperature": 25}, on_time - timedelta(seconds=30),
                         retained=False)
    d = evaluate_on(zig.unit, on_time)
    assert d.action == "fired"
    assert "temp 25.0 (stairs_motion_top)" in d.reason


def test_retained_same_value_keeps_live_reading(zig):
    zig.sensors.on_state(TOP, {"temperature": 25}, T0, retained=False)
    zig.sensors.on_state(TOP, {"temperature": 25}, T0 + timedelta(minutes=5), retained=True)
    s = zig.sensors.get(TOP)
    assert s.temperature == TempReading(25, T0)
    assert s.temperature_live is True
    # A different value from a replay is of unknown age: never live.
    zig.sensors.on_state(TOP, {"temperature": 26}, T0 + timedelta(minutes=6), retained=True)
    assert zig.sensors.get(TOP).temperature_live is False
    assert evaluate_on(zig.unit, T0 + timedelta(minutes=7)).action == "failed"


def test_zigbee_temp_age_limit_70_min(zig):
    assert zig.unit.temp_max_age() == ZIGBEE_TEMP_MAX_AGE == timedelta(minutes=70)
    zig.sensors.on_state(TOP, {"temperature": 25}, T0, retained=False)
    assert evaluate_on(zig.unit, T0 + timedelta(minutes=69)).action == "fired"
    d = evaluate_on(zig.unit, T0 + timedelta(minutes=71))
    assert d.action == "failed"
    assert "temp stale 71m" in d.reason


def test_zigbee_gate_compares_against_source_not_node(zig):
    zig.unit.temp = TempReading(30.0, T0)      # the node says hot
    zig.sensors.on_state(TOP, {"temperature": 18.5}, T0, retained=False)
    d = evaluate_on(zig.unit, T0)
    assert d.action == "skipped"
    assert "18.5" in d.reason


def test_zigbee_source_with_no_reading_fails(zig):
    d = evaluate_on(zig.unit, T0)
    assert d.action == "failed"
    assert "no temperature reading" in d.reason


def test_node_source_unchanged(registry, clock):
    u = registry.get(UNIT_ID)
    assert u.temp_source() == "node"
    assert u.has_temp_source is True
    assert u.temp_max_age() == TEMP_MAX_AGE == timedelta(minutes=10)
    assert u.temp_sources() == [{"id": "node", "name": "This unit's sensor"},
                                {"id": "none", "name": "None"}]
    u.temp = TempReading(25.1, clock.now())
    assert u.source_temp() == u.temp
    d = evaluate_on(u, clock.now())
    assert d.action == "fired"
    assert "temp 25.1 (node)" in d.reason


def test_remote_only_unit_defaults_to_none(tmp_path):
    s = Setup(load(tmp_path, SENSORS + MOTION + unit_yaml(sensor="null", gate="false")))
    assert s.unit.temp_source() == "none"
    assert s.unit.has_temp_source is False
    assert [x["id"] for x in s.unit.temp_sources()] == [TOP, BOTTOM, "none"]
    s.store.close()


# -- schedule edits ------------------------------------------------------------

def test_source_none_turns_gate_off(zig):
    u = zig.unit
    assert u.effective_schedule().temp_gate.enabled is True
    u.update_schedule({"schedule.temp_source": "none"})
    assert u.temp_source() == "none"
    assert u.effective_schedule().temp_gate.enabled is False

    with pytest.raises(ValueError):
        u.update_schedule({"schedule.temp_gate.enabled": True})
    assert u.effective_schedule().temp_gate.enabled is False

    u.update_schedule({"schedule.temp_gate.enabled": True, "schedule.temp_source": TOP})
    assert u.temp_source() == TOP
    assert u.effective_schedule().temp_gate.enabled is True


def test_temp_source_edit_validation(zig):
    u = zig.unit
    with pytest.raises(ValueError, match="temp_source"):
        u.update_schedule({"schedule.temp_source": "bogus"})
    # A rejected update persists nothing, not even its valid keys.
    with pytest.raises(ValueError):
        u.update_schedule({"schedule.setpoint_c": 25, "schedule.temp_source": "bogus"})
    assert u.effective_schedule().setpoint_c == 22
    u.update_schedule({"schedule.temp_source": BOTTOM})
    assert u.temp_source() == BOTTOM
    u.update_schedule({"schedule.temp_source": "node"})
    assert u.temp_source() == "node"


def test_remote_only_unit_cannot_pick_node(tmp_path):
    s = Setup(load(tmp_path, SENSORS + MOTION + unit_yaml(sensor="null", gate="false")))
    with pytest.raises(ValueError):
        s.unit.update_schedule({"schedule.temp_source": "node"})
    s.unit.update_schedule({"schedule.temp_source": TOP, "schedule.temp_gate.enabled": True})
    assert s.unit.effective_schedule().temp_gate.enabled is True
    s.store.close()


def test_stored_source_no_longer_offered_falls_back(tmp_path):
    s = Setup(load(tmp_path, SENSORS + MOTION + unit_yaml(source=TOP)))
    s.store.set_override(UNIT_ID, "schedule.temp_source", "hallway_sensor")
    assert s.unit.temp_source() == TOP
    s.store.close()


# -- web -----------------------------------------------------------------------

def test_unit_json_temp_source_fields(zig):
    data = unit_json(zig.unit, T0)
    assert data["temp_source"] == TOP
    assert data["temp_sources"] == [
        {"id": "node", "name": "This unit's sensor"},
        {"id": TOP, "name": "Stairs top"},
        {"id": BOTTOM, "name": "Stairs motion bottom"},
        {"id": "none", "name": "None"},
    ]
    assert data["has_temp_source"] is True
    assert data["has_temp_sensor"] is True
    assert data["temp"] is None

    zig.unit.temp = TempReading(30.0, T0)  # node reading is not the selected one
    zig.sensors.on_state(TOP, {"temperature": 14.2}, T0, retained=False)
    data = unit_json(zig.unit, T0 + timedelta(minutes=69))
    assert data["temp"] == {"value_c": 14.2, "at": T0.isoformat(), "stale": False,
                            "source": TOP, "source_name": "Stairs top"}
    assert unit_json(zig.unit, T0 + timedelta(minutes=71))["temp"]["stale"] is True

    zig.sensors.on_availability(TOP, False)
    assert unit_json(zig.unit, T0 + timedelta(minutes=1))["temp"]["stale"] is True

    zig.unit.update_schedule({"schedule.temp_source": "node"})
    data = unit_json(zig.unit, T0 + timedelta(minutes=1))
    assert data["temp"] == {"value_c": 30.0, "at": T0.isoformat(), "stale": False,
                            "source": "node", "source_name": "This unit's sensor"}
    assert unit_json(zig.unit, T0 + timedelta(minutes=6))["temp"]["stale"] is True

    zig.unit.update_schedule({"schedule.temp_source": "none"})
    data = unit_json(zig.unit, T0)
    assert data["temp"] is None
    assert data["has_temp_source"] is False


def test_state_lists_sensors(zig):
    zig.sensors.on_state(TOP, {"temperature": 14.2, "illuminance": 2, "occupancy": True,
                               "battery": 100}, T0, retained=False)
    zig.sensors.on_availability(TOP, True)
    app = create_app(zig.cfg, zig.registry, StubVerifier(), StubScheduler(),
                     StubClock(T0 + timedelta(minutes=2)), sensors=zig.sensors)
    body = TestClient(app).get("/api/state").json()
    assert body["sensors"] == [
        {"id": TOP, "name": "Stairs top", "online": True,
         "temperature": {"value_c": 14.2, "at": T0.isoformat(), "stale": False},
         "illuminance": {"lux": 2, "at": T0.isoformat()},
         "occupancy": True, "last_motion_at": T0.isoformat(), "battery": 100},
        {"id": BOTTOM, "name": "Stairs motion bottom", "online": None,
         "temperature": None, "illuminance": None,
         "occupancy": None, "last_motion_at": None, "battery": None},
    ]
    u = body["units"][0]
    assert u["temp_source"] == TOP
    assert u["temp"]["source_name"] == "Stairs top"


def test_api_temp_source_change_sends_nothing(zig):
    verifier, scheduler = StubVerifier(), StubScheduler()
    app = create_app(zig.cfg, zig.registry, verifier, scheduler, StubClock(T0),
                     sensors=zig.sensors)
    client = TestClient(app)
    resp = client.post(f"/api/units/{UNIT_ID}/schedule", json={"schedule.temp_source": BOTTOM})
    assert resp.status_code == 200
    assert zig.unit.temp_source() == BOTTOM
    assert scheduler.reset_calls == [UNIT_ID]
    assert verifier.sent == []

    resp = client.post(f"/api/units/{UNIT_ID}/schedule", json={"schedule.temp_source": "bogus"})
    assert resp.status_code == 422
    resp = client.post(f"/api/units/{UNIT_ID}/schedule", json={"schedule.temp_source": "none"})
    assert resp.status_code == 200
    resp = client.post(f"/api/units/{UNIT_ID}/schedule",
                       json={"schedule.temp_gate.enabled": True})
    assert resp.status_code == 422
    assert verifier.sent == []


# -- MQTT binding ------------------------------------------------------------------

def test_bind_sensors_routes_state_and_availability(zig):
    client = MqttClient(zig.cfg.mqtt)
    clock = StubClock(T0)
    bind_sensors(client, zig.sensors, clock)

    client.dispatch(z2m_state_topic(TOP), json.dumps({"temperature": 21, "illuminance": 3}),
                    retain=True)
    assert zig.sensors.get(TOP).temperature == TempReading(21, T0)
    assert zig.sensors.get(TOP).temperature_live is False

    client.dispatch(z2m_state_topic(TOP), json.dumps({"temperature": 22, "occupancy": True}))
    s = zig.sensors.get(TOP)
    assert s.temperature == TempReading(22, T0)
    assert s.temperature_live is True
    assert s.last_motion_at == T0
    assert evaluate_on(zig.unit, T0).action == "fired"

    client.dispatch(z2m_state_topic(BOTTOM), "not json")
    client.dispatch(z2m_availability_topic(BOTTOM), "online")
    assert zig.sensors.get(BOTTOM).online is True

    client.dispatch(z2m_availability_topic(TOP), json.dumps({"state": "offline"}))
    assert zig.sensors.get(TOP).online is False
    assert zig.unit.source_temp() is None
    d = evaluate_on(zig.unit, T0)
    assert d.action == "failed"
    assert "stale" in d.reason

    client.dispatch(z2m_availability_topic(TOP), json.dumps({"state": "online"}))
    assert zig.unit.source_temp() == TempReading(22, T0)


def test_unchanged_temperature_warns_once(zig, caplog):
    caplog.set_level(logging.WARNING, logger="casatron.sensors")
    assert UNCHANGED_WARN_AFTER == timedelta(hours=6)
    for minutes in range(0, 7 * 60 + 1, 60):
        zig.sensors.on_state(TOP, {"temperature": 20.5}, T0 + timedelta(minutes=minutes),
                             retained=False)
    warnings = [r.getMessage() for r in caplog.records if "unchanged" in r.getMessage()]
    assert warnings == ["sensor stairs_motion_top: temperature unchanged for 360 min"]

    # A new value ends the episode; another 6 h of it warns again.
    start = T0 + timedelta(hours=8)
    for minutes in range(0, 6 * 60 + 1, 60):
        zig.sensors.on_state(TOP, {"temperature": 20.6}, start + timedelta(minutes=minutes),
                             retained=False)
    warnings = [r.getMessage() for r in caplog.records if "unchanged" in r.getMessage()]
    assert len(warnings) == 2


# -- sensor settings ----------------------------------------------------------

class _PublishRecorder:
    def __init__(self):
        self.sent: list = []

    def publish_json(self, topic, payload):
        self.sent.append((topic, payload))


def _settings_app(zig, publisher):
    app = create_app(zig.cfg, zig.registry, StubVerifier(), StubScheduler(),
                     StubClock(T0), sensors=zig.sensors, sensor_publish=publisher)
    return TestClient(app)


def test_sensor_settings_recorded_from_state(zig):
    s = zig.sensors.get(TOP)
    assert (s.occupancy_timeout, s.motion_sensitivity, s.led_indication) == (None, None, None)
    data = {"occupancy_timeout": 90, "motion_sensitivity": "high", "led_indication": True}
    zig.sensors.on_state(TOP, data, T0, retained=True)
    assert (s.occupancy_timeout, s.motion_sensitivity, s.led_indication) == (90, "high", True)
    zig.sensors.on_state(TOP, {"occupancy_timeout": 30, "motion_sensitivity": "max",
                               "led_indication": False}, T0, retained=False)
    assert (s.occupancy_timeout, s.motion_sensitivity, s.led_indication) == (30, "max", False)
    # Junk values and a bool for an int are ignored.
    zig.sensors.on_state(TOP, {"occupancy_timeout": True, "motion_sensitivity": 3,
                               "led_indication": "yes"}, T0, retained=False)
    assert (s.occupancy_timeout, s.motion_sensitivity, s.led_indication) == (30, "max", False)


def test_sensor_settings_route_publishes_one_message(zig):
    sent = []
    client = _settings_app(zig, lambda sid, ch: sent.append((sid, ch)))
    resp = client.post(f"/api/sensors/{TOP}/settings",
                       json={"motion_sensitivity": "max", "led_indication": True})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert sent == [(TOP, {"motion_sensitivity": "max", "led_indication": True})]


def test_sensor_identify_payload():
    from casatron.mqtt import (publish_sensor_settings, sensor_settings_payload,
                               z2m_set_topic)
    assert sensor_settings_payload({"identify": True}) == {"identify": "identify"}
    assert sensor_settings_payload({"occupancy_timeout": 0, "led_indication": False}) == {
        "occupancy_timeout": 0, "led_indication": False}
    rec = _PublishRecorder()
    publish_sensor_settings(rec, TOP, {"identify": True, "motion_sensitivity": "low"})
    assert rec.sent == [(z2m_set_topic(TOP),
                         {"identify": "identify", "motion_sensitivity": "low"})]


def test_sensor_settings_validation(zig):
    from casatron.sensors import MOTION_SENSITIVITIES, validate_sensor_settings
    assert MOTION_SENSITIVITIES == ("low", "medium", "high", "very_high", "max")
    assert validate_sensor_settings({"occupancy_timeout": 65535, "identify": True}) == {
        "occupancy_timeout": 65535, "identify": True}
    for bad in ({}, {"bogus": 1}, {"occupancy_timeout": -1}, {"occupancy_timeout": 65536},
                {"occupancy_timeout": 1.5}, {"occupancy_timeout": True},
                {"motion_sensitivity": "extreme"}, {"led_indication": 1},
                {"identify": False}, {"identify": "identify"}, "x", None):
        with pytest.raises(ValueError):
            validate_sensor_settings(bad)
    sent = []
    client = _settings_app(zig, lambda sid, ch: sent.append((sid, ch)))
    for bad in ({}, {"bogus": 1}, {"motion_sensitivity": "extreme"}, [1]):
        assert client.post(f"/api/sensors/{TOP}/settings", json=bad).status_code == 422
    assert sent == []


def test_sensor_settings_unknown_404(zig):
    sent = []
    client = _settings_app(zig, lambda sid, ch: sent.append((sid, ch)))
    resp = client.post("/api/sensors/nope/settings", json={"identify": True})
    assert resp.status_code == 404
    assert sent == []
    no_pub = _settings_app(zig, None)
    assert no_pub.post(f"/api/sensors/{TOP}/settings",
                       json={"identify": True}).status_code == 404

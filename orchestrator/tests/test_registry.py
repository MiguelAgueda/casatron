from datetime import timedelta

import pytest

from casatron.config import ConfigError
from casatron.registry import Registry


def unit(registry):
    return registry.get("casita-1")


def test_name_default_and_override(cfg, store):
    r = Registry(cfg, store)
    u = unit(r)
    assert u.name == "Bedroom"
    u.set_name("Cave")
    assert u.name == "Cave"
    # A fresh Registry over the same store sees the override (restart survival).
    assert Registry(cfg, store).get("casita-1").name == "Cave"


def test_set_name_rejects_empty(registry):
    with pytest.raises(ValueError):
        unit(registry).set_name("   ")


def test_effective_schedule_merges_overrides(registry):
    u = unit(registry)
    assert u.effective_schedule().mode == "cool"
    u.update_schedule({"schedule.mode": "heat", "schedule.on_time": "20:00",
                       "schedule.temp_gate.enabled": False})
    s = u.effective_schedule()
    assert s.mode == "heat"
    assert s.on_time.hour == 20
    assert s.temp_gate.enabled is False
    assert s.off_time.hour == 6          # untouched fields keep config values
    assert s.setpoint_c == 22.0


def test_update_schedule_validates(registry):
    u = unit(registry)
    with pytest.raises(ValueError):
        u.update_schedule({"bogus.key": 1})
    with pytest.raises(ConfigError):
        u.update_schedule({"schedule.on_time": "99:99"})
    with pytest.raises(ValueError):
        u.update_schedule({"schedule.mode": "banana"})
    with pytest.raises(ConfigError):
        u.update_schedule({"schedule.setpoint_c": 40})
    with pytest.raises(ValueError):
        u.update_schedule({"schedule.fan": "turbo"})


def test_invalid_update_persists_nothing(registry):
    u = unit(registry)
    with pytest.raises(ValueError):
        u.update_schedule({"schedule.on_time": "20:00", "schedule.mode": "banana"})
    assert u.effective_schedule().on_time.hour == 21  # nothing applied


def test_suspension_lifecycle(registry, clock):
    u = unit(registry)
    assert u.suspension(clock.now()) is None
    until = clock.now() + timedelta(days=2)
    u.suspend_until(until)
    assert u.suspension(clock.now()) == until
    # Auto-expiry: no resume action exists, it just stops being active.
    assert u.suspension(until + timedelta(seconds=1)) is None
    u.suspend_until(until)
    u.cancel_suspension()
    assert u.suspension(clock.now()) is None


def test_persist_last_mode(registry, store):
    unit(registry).persist_last_mode("cool")
    assert store.get_last_mode("casita-1") == "cool"


def test_unknown_unit_raises(registry):
    with pytest.raises(KeyError):
        registry.get("nope")


# --- remote-only units --------------------------------------------------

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


@pytest.fixture
def sensorless_registry(tmp_path, store):
    from casatron.config import load_config
    p = tmp_path / "sensorless.yaml"
    p.write_text(SENSORLESS_YAML)
    return Registry(load_config(p), store)


def test_has_temp_sensor_true_for_normal_unit(registry):
    assert unit(registry).has_temp_sensor is True


def test_has_temp_sensor_false_for_remote_only_unit(sensorless_registry):
    assert unit(sensorless_registry).has_temp_sensor is False


def test_update_schedule_rejects_enabling_gate_without_sensor(sensorless_registry):
    with pytest.raises(ValueError):
        unit(sensorless_registry).update_schedule({"schedule.temp_gate.enabled": True})


def test_update_schedule_allows_disabling_gate_without_sensor(sensorless_registry):
    u = unit(sensorless_registry)
    u.update_schedule({"schedule.temp_gate.enabled": False})
    assert u.effective_schedule().temp_gate.enabled is False


def test_update_schedule_still_allows_gate_with_sensor(registry):
    u = unit(registry)
    u.update_schedule({"schedule.temp_gate.enabled": True})
    assert u.effective_schedule().temp_gate.enabled is True

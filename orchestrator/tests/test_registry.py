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

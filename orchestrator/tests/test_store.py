from datetime import datetime, timezone

import pytest

from casatron.store import Store


def test_overrides_roundtrip(store):
    assert store.get_overrides("u1") == {}
    store.set_override("u1", "name", "Bedroom")
    store.set_override("u1", "schedule.enabled", False)
    store.set_override("u1", "name", "Bedroom 2")
    assert store.get_overrides("u1") == {"name": "Bedroom 2", "schedule.enabled": False}
    assert store.get_overrides("u2") == {}


def test_set_overrides_writes_all_keys_or_none(store):
    store.set_override("g1", "ladder.steps", 10)
    store.set_overrides("g1", {"ladder.steps": 8, "ladder.soft.kelvin": 2400})
    assert store.get_overrides("g1") == {"ladder.steps": 8, "ladder.soft.kelvin": 2400}
    with pytest.raises(TypeError):
        store.set_overrides("g1", {"ladder.steps": 6, "ladder.soft.kelvin": object()})
    assert store.get_overrides("g1") == {"ladder.steps": 8, "ladder.soft.kelvin": 2400}


def test_suspension_roundtrip(store):
    until = datetime(2026, 8, 30, 22, 0, tzinfo=timezone.utc)
    assert store.get_suspension("u1") is None
    store.set_suspension("u1", until)
    assert store.get_suspension("u1") == until
    store.clear_suspension("u1")
    assert store.get_suspension("u1") is None


def test_suspension_requires_aware_datetime(store):
    with pytest.raises(ValueError):
        store.set_suspension("u1", datetime(2026, 8, 30, 22, 0))


def test_last_mode(store):
    assert store.get_last_mode("u1") is None
    store.set_last_mode("u1", "cool")
    store.set_last_mode("u1", "off")
    assert store.get_last_mode("u1") == "off"


def test_persists_across_reopen(tmp_path):
    path = tmp_path / "casatron.db"
    s1 = Store(path)
    s1.set_override("u1", "name", "Bedroom")
    s1.set_suspension("u1", datetime(2026, 8, 30, 22, 0, tzinfo=timezone.utc))
    s1.set_last_mode("u1", "cool")
    s1.close()
    s2 = Store(path)
    assert s2.get_overrides("u1") == {"name": "Bedroom"}
    assert s2.get_suspension("u1") == datetime(2026, 8, 30, 22, 0, tzinfo=timezone.utc)
    assert s2.get_last_mode("u1") == "cool"
    s2.close()


def test_off_timer_survives_reopen(tmp_path):
    path = tmp_path / "casatron.db"
    off_at = datetime(2026, 9, 2, 6, 30, tzinfo=timezone.utc)
    s1 = Store(path)
    assert s1.get_off_timer("u1") is None
    s1.set_off_timer("u1", off_at)
    s1.close()
    s2 = Store(path)
    assert s2.get_off_timer("u1") == off_at
    s2.close()


def test_clear_off_timer(store):
    store.set_off_timer("u1", datetime(2026, 9, 2, 6, 30, tzinfo=timezone.utc))
    store.clear_off_timer("u1")
    assert store.get_off_timer("u1") is None
    store.clear_off_timer("u1")  # clearing nothing is not an error


def test_desired_state_roundtrip(store):
    assert store.get_desired("u1") == {}
    store.set_desired("u1", {"mode": "cool", "target_c": 23.0, "fan": "medium", "swing": "off"})
    store.set_desired("u1", {"fan": "high"})  # partial update merges
    assert store.get_desired("u1") == {"mode": "cool", "target_c": 23.0, "fan": "high", "swing": "off"}
    assert store.get_desired("u2") == {}


def test_last_active_mode_roundtrip(store):
    assert store.get_last_active_mode("u1") is None
    store.set_last_active_mode("u1", "heat")
    store.set_last_active_mode("u1", "dry")
    assert store.get_last_active_mode("u1") == "dry"
    assert store.get_last_active_mode("u2") is None


def test_timer_minutes_roundtrip(store):
    assert store.get_timer_minutes("u1", "off") is None
    store.set_timer_minutes("u1", "off", 120)
    store.set_timer_minutes("u1", "on", 60)
    store.set_timer_minutes("u1", "off", 90)
    assert (store.get_timer_minutes("u1", "off"), store.get_timer_minutes("u1", "on")) == (90, 60)
    store.clear_timer_minutes("u1", "off")
    assert store.get_timer_minutes("u1", "off") is None
    assert store.get_timer_minutes("u1", "on") == 60
    assert store.get_timer_minutes("u2", "on") is None
    with pytest.raises(ValueError):
        store.set_timer_minutes("u1", "later", 10)

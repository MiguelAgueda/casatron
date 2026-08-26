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

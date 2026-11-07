from datetime import date, datetime, time, timezone

import pytest

from casatron.config import ConfigError, LadderEnd, load_config
from casatron.lights import LightGroup, LightRegistry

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


@pytest.fixture
def lcfg(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text(LIGHTS_YAML)
    return load_config(p)


@pytest.fixture
def group(lcfg, store):
    return LightRegistry(lcfg, store).get("living-room")


def fresh(lcfg, store):
    return LightGroup(lcfg.light_groups[0], store)


def test_runtime_defaults(group):
    assert group.mode == "schedule"
    assert group.manual_since is None
    assert group.manual_source is None
    assert group.last_turn_on_day is None
    assert group.last_on is False
    assert group.last_position == 1.0
    assert group.reported_on is None
    assert group.device_online == {"play_left": None, "play_right": None, "floor_lamp": None}
    assert group.cfg.z2m_group == "living_room"


def test_runtime_roundtrip_survives_new_instance(lcfg, store, group):
    since = datetime(2026, 11, 5, 3, 0, tzinfo=timezone.utc)
    group.set_runtime(mode="manual", manual_since=since, manual_source="remote",
                      last_turn_on_day=date(2026, 11, 5), last_on=True, last_position=0.4)
    g2 = fresh(lcfg, store)
    assert g2.mode == "manual"
    assert g2.manual_since == since
    assert g2.manual_source == "remote"
    assert g2.last_turn_on_day == date(2026, 11, 5)
    assert g2.last_on is True
    assert g2.last_position == 0.4


def test_update_ladder_override_wins_and_survives_restart(lcfg, store, group):
    group.update_ladder({"bright": {"kelvin": 3500}})
    assert fresh(lcfg, store).effective_ladder().bright == LadderEnd(100, 3500)
    assert fresh(lcfg, store).effective_ladder().soft == LadderEnd(25, 2200)


def test_update_ladder_invalid_persists_nothing(store, group):
    with pytest.raises(ConfigError):
        group.update_ladder({"bright": {"kelvin": 2100}})
    assert store.get_overrides("living-room") == {}
    with pytest.raises(ConfigError):
        group.update_ladder({"steps": 5})      # retired field
    with pytest.raises(ConfigError):
        group.update_ladder({"bogus": 1})
    assert store.get_overrides("living-room") == {}


def test_update_ladder_validates_against_existing_overrides(store, group):
    group.update_ladder({"soft": {"kelvin": 3000}})
    with pytest.raises(ConfigError):
        group.update_ladder({"bright": {"kelvin": 2900}})
    assert store.get_overrides("living-room") == {"ladder.soft.kelvin": 3000}


def test_update_schedule_end_time(lcfg, store, group):
    group.update_schedule({"end_time": "22:15", "on_offset_min": 30, "enabled": False})
    s = fresh(lcfg, store).effective_schedule()
    assert s.end_time == time(22, 15)
    assert s.on_offset_min == 30
    assert s.enabled is False
    with pytest.raises(ConfigError):
        group.update_schedule({"end_time": "11:00"})
    assert fresh(lcfg, store).effective_schedule().end_time == time(22, 15)


def test_update_schedule_glide_options(lcfg, store, group):
    group.update_schedule({"curve": "even", "min_glide_min": 90})
    s = fresh(lcfg, store).effective_schedule()
    assert s.curve == "even" and s.min_glide_min == 90
    with pytest.raises(ConfigError):
        group.update_schedule({"curve": "wiggly"})
    assert fresh(lcfg, store).effective_schedule().curve == "even"


def test_name_comes_from_config_even_with_stored_override(lcfg, store, group):
    store.set_override(group.id, "name", "Lounge")
    assert fresh(lcfg, store).name == "Living Room"


def test_suspension_roundtrip(group):
    now = datetime(2026, 11, 5, 3, 0, tzinfo=timezone.utc)
    until = datetime(2026, 11, 5, 9, 0, tzinfo=timezone.utc)
    assert group.suspension(now) is None
    group.suspend_until(until)
    assert group.suspension(now) == until
    group.cancel_suspension()
    assert group.suspension(now) is None


def test_registry_get_unknown_raises_keyerror(lcfg, store):
    reg = LightRegistry(lcfg, store)
    assert [g.id for g in reg.groups] == ["living-room"]
    with pytest.raises(KeyError):
        reg.get("nope")


def test_ladder_edit_is_one_store_write(group, store, monkeypatch):
    """Both ends of a ladder edit land in one transaction: a crash between
    keys must not leave a bright end warmer than the soft end on disk."""
    calls = []
    monkeypatch.setattr(store, "set_override",
                        lambda *a: pytest.fail("per-key write in a ladder edit"))
    real = store.set_overrides
    monkeypatch.setattr(store, "set_overrides", lambda gid, d: (calls.append(dict(d)), real(gid, d)))
    group.update_ladder({"bright": {"kelvin": 5000}, "soft": {"kelvin": 2400}})
    assert calls == [{"ladder.bright.kelvin": 5000, "ladder.soft.kelvin": 2400}]
    assert group.effective_ladder().soft.kelvin == 2400


def test_runtime_pattern_fields_roundtrip(lcfg, store, group):
    dt = datetime(2026, 11, 6, 20, 0, tzinfo=timezone.utc)
    assert group.pattern is None and group.pattern_started_at is None
    group.set_runtime(pattern="aurora", pattern_started_at=dt)
    assert group.pattern == "aurora"
    assert group.pattern_started_at == dt
    assert group.light_state == {"play_left": {}, "play_right": {}, "floor_lamp": {}}
    assert group.color_names == {
        "play_left": None, "play_right": None, "floor_lamp": None}


def test_stale_steps_override_is_ignored(store, group):
    """The Pi's store holds ladder.steps=20 from before the field was retired."""
    store.set_override("living-room", "ladder.steps", 20)
    L = group.effective_ladder()
    assert not hasattr(L, "steps")
    group.update_ladder({"soft": {"kelvin": 2300}})     # edits still work around it
    assert group.effective_ladder().soft.kelvin == 2300

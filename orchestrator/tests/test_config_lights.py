from __future__ import annotations

from datetime import time

import pytest

from casatron.config import (
    ConfigError,
    LadderConfig,
    LadderEnd,
    LightScheduleConfig,
    Location,
    load_config,
    validate_ladder,
    validate_light_schedule,
)
from casatron.registry import Registry
from casatron.scheduler import Scheduler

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


BASE = """
mqtt: {host: 127.0.0.1, port: 1883, username: u, password: p}
timezone: America/Los_Angeles
web: {bind: 127.0.0.1, port: 8080}
db_path: ":memory:"
"""


def load(tmp_path, text):
    p = tmp_path / "config.yaml"
    p.write_text(text)
    return load_config(p)


def test_light_group_defaults(tmp_path):
    cfg = load(tmp_path, LIGHTS_YAML)
    g = cfg.light_groups[0]
    assert cfg.units == []
    assert cfg.location == Location(34.05, -118.24)
    assert g.id == "living-room" and g.name == "Living Room"
    assert g.z2m_group == "living_room" and g.remote == "living_room_dimmer"
    assert g.lights == ("play_left", "play_right", "floor_lamp")
    assert g.ladder == LadderConfig(LadderEnd(100, 4000), LadderEnd(25, 2200))
    assert g.schedule == LightScheduleConfig(True, 20, time(22, 0))


def test_remote_and_lights_optional(tmp_path):
    cfg = load(tmp_path, BASE + "location: {lat: 1, lon: 2}\nlight_groups:\n"
               "  - {id: g, z2m_group: gg}\n")
    g = cfg.light_groups[0]
    assert g.remote is None and g.lights == () and g.name == "g"


def test_partial_ladder_end_merges_over_default():
    lad = validate_ladder({"bright": {"kelvin": 5000}}, "x")
    assert lad.bright == LadderEnd(100, 5000)
    assert lad.soft == LadderEnd(25, 2200)


def test_existing_ac_only_config_still_loads(cfg):
    assert cfg.light_groups == [] and cfg.location is None


def test_no_units_and_no_groups_is_error(tmp_path):
    with pytest.raises(ConfigError, match="nothing configured"):
        load(tmp_path, BASE)


def test_light_groups_require_location(tmp_path):
    text = LIGHTS_YAML.replace("location: {lat: 34.05, lon: -118.24}\n", "")
    with pytest.raises(ConfigError, match="location"):
        load(tmp_path, text)


def test_group_id_colliding_with_unit_id_is_error(tmp_path):
    text = LIGHTS_YAML + "units:\n  - id: living-room\n"
    with pytest.raises(ConfigError, match="living-room"):
        load(tmp_path, text)


def test_duplicate_group_id_is_error(tmp_path):
    text = LIGHTS_YAML + "  - {id: living-room, z2m_group: other}\n"
    with pytest.raises(ConfigError, match="duplicate"):
        load(tmp_path, text)


def test_group_requires_z2m_group(tmp_path):
    text = BASE + "location: {lat: 1, lon: 2}\nlight_groups:\n  - {id: g}\n"
    with pytest.raises(ConfigError, match="z2m_group"):
        load(tmp_path, text)


def test_invalid_location_rejected(tmp_path):
    text = LIGHTS_YAML.replace("lat: 34.05", "lat: 95")
    with pytest.raises(ConfigError, match="location"):
        load(tmp_path, text)


@pytest.mark.parametrize("ladder", [
    {"bright": {"kelvin": 7000}}, {"soft": {"kelvin": 1800}},
    {"bright": {"brightness_pct": 0}}, {"soft": {"brightness_pct": 101}},
    {"bright": {"kelvin": 2200}, "soft": {"kelvin": 4000}},
    {"bright": {"brightness_pct": 20}, "soft": {"brightness_pct": 25}},
])
def test_invalid_ladder_rejected(ladder):
    with pytest.raises(ConfigError):
        validate_ladder(ladder, "x")


def test_valid_ladder_accepted():
    lad = validate_ladder({"bright": {"kelvin": 6500, "brightness_pct": 100},
                           "soft": {"kelvin": 2000, "brightness_pct": 1}}, "x")
    assert lad.bright.kelvin == 6500 and lad.soft.brightness_pct == 1


def test_old_steps_key_is_accepted_and_ignored(caplog):
    """`steps` was retired 2026-11-07 (the slider is continuous, a press is 10%).
    A config that still carries it must keep loading."""
    lad = validate_ladder({"steps": 10}, "x")
    assert not hasattr(lad, "steps")
    assert any("steps" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("sched", [
    {"on_offset_min": -1}, {"on_offset_min": 91},
    {"end_time": "11:59"}, {"end_time": "25:00"},
])
def test_invalid_light_schedule_rejected(sched):
    with pytest.raises(ConfigError):
        validate_light_schedule(sched, "x")


@pytest.mark.parametrize("sched", [
    {"curve": "tanh"}, {"curve": 1}, {"min_glide_min": -1}, {"min_glide_min": 241},
    {"min_glide_min": True}, {"min_glide_min": 1.5},
])
def test_invalid_glide_options_rejected(sched):
    with pytest.raises(ConfigError):
        validate_light_schedule(sched, "x")


def test_glide_options_default_and_accepted():
    s = validate_light_schedule({}, "x")
    assert s.curve == "linear" and s.min_glide_min == 0
    s = validate_light_schedule({"curve": "even", "min_glide_min": 90}, "x")
    assert s.curve == "even" and s.min_glide_min == 90


def test_valid_light_schedule_accepted():
    s = validate_light_schedule({"enabled": False, "on_offset_min": 0, "end_time": "12:00"}, "x")
    assert s == LightScheduleConfig(False, 0, time(12, 0))


class _NullVerifier:
    def send(self, unit, payload):
        raise AssertionError("no units, nothing to send")

    def tick(self, now):
        pass


def test_scheduler_with_no_units_ticks(tmp_path, store, clock):
    cfg = load(tmp_path, LIGHTS_YAML)
    sched = Scheduler(Registry(cfg, store), _NullVerifier(), store, clock, cfg.timezone)
    sched.startup()
    sched.tick(clock.now())


def test_remote_power_defaults_to_binding(tmp_path):
    assert load(tmp_path, LIGHTS_YAML).light_groups[0].remote_power == "binding"


def test_remote_power_pi_accepted(tmp_path):
    text = LIGHTS_YAML + "    remote_power: pi\n"
    assert load(tmp_path, text).light_groups[0].remote_power == "pi"


def test_remote_power_rejects_other(tmp_path):
    with pytest.raises(ConfigError, match="remote_power"):
        load(tmp_path, LIGHTS_YAML + "    remote_power: hub\n")


def test_light_names_and_display_name(tmp_path):
    text = LIGHTS_YAML + "    light_names: {play_left: Play left}\n"
    g = load(tmp_path, text).light_groups[0]
    assert g.display_name("play_left") == "Play left"
    assert g.display_name("floor_lamp") == "Floor lamp"
    hash(g)


def test_light_names_unknown_light_rejected(tmp_path):
    with pytest.raises(ConfigError, match="desk"):
        load(tmp_path, LIGHTS_YAML + "    light_names: {desk: Desk}\n")


def test_config_color_temp_range(tmp_path):
    g = load(tmp_path, LIGHTS_YAML + "    color_temp_range: {play_left: [50, 1000]}\n"
             ).light_groups[0]
    assert g.mired_range("play_left") == (50, 1000)
    assert g.mired_range("floor_lamp") == (153, 500)
    hash(g)
    with pytest.raises(ConfigError, match="desk"):
        load(tmp_path, LIGHTS_YAML + "    color_temp_range: {desk: [50, 1000]}\n")
    for bad in ("[500, 153]", "[300, 300]", "[10, 500]", "[153, 2000]", "[153]", "[1.5, 500]"):
        with pytest.raises(ConfigError):
            load(tmp_path, LIGHTS_YAML + f"    color_temp_range: {{play_left: {bad}}}\n")


def test_motion_light_color_temp_range(tmp_path):
    text = LIGHTS_YAML.replace("lights: [play_left, play_right, floor_lamp]",
                               "lights: [play_left, play_right, floor_lamp]") + """\
motion_lights:
  - {id: stairs, lights: [strip], sensors: [s], color_temp_range: [50, 1000]}
  - {id: hall, lights: [bulb], sensors: [s]}
"""
    m = load(tmp_path, text).motion_lights
    assert m[0].color_temp_range == (50, 1000) and m[0].mired_range() == (50, 1000)
    assert m[1].color_temp_range is None and m[1].mired_range() == (153, 500)
    with pytest.raises(ConfigError):
        load(tmp_path, text.replace("[50, 1000]", "[1000, 50]"))

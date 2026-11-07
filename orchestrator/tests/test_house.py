"""Tests for the `house:` layout section (casatron.house + load_config)."""
from __future__ import annotations

import pytest

from casatron.config import ConfigError, load_config

from conftest import CONFIG_YAML

LIGHTS = """
location: {lat: 34.05, lon: -118.24}
light_groups:
  - id: living-room
    name: "Living Room"
    z2m_group: living_room
    lights: [play_left, play_right, floor_lamp]
    remote: living_room_dimmer
"""

HOUSE_YAML = """
house:
  floors:
    - id: ground
      size: [12, 8]
      rooms:
        - { id: kitchen, name: Kitchen, rect: [0, 0, 5, 4] }
        - { id: dining, name: Dining, rect: [0, 4, 5, 4] }
        - { id: hall, name: Hall, rect: [5, 0, 2.5, 8] }
        - { id: living, name: Living Room, rect: [7.5, 0, 4.5, 8], label_at: [9.75, 5.5] }
      decor:
        - { kind: tv, room: living, wall: right, from: 2, to: 4.5 }
    - id: upper
      size: [12, 8]
      offset: [0.5, -0.5]
      lift: 12
      rooms:
        - { id: bedroom, name: Bedroom, rect: [0, 0, 5, 8] }
        - { id: landing, name: Landing, rect: [5, 0, 2.5, 3] }
        - { id: study, name: Study, rect: [7.5, 0, 4.5, 6] }
      stairs:
        - { rect: [5, 3, 2.5, 5], rises: -y, visible_from: 0.15 }
      openings:
        - { along: x, at: 3, from: 5, to: 7.5 }
  devices:
    - { unit: casita-1, room: bedroom, wall: left, at: 3.5 }
    - { lights: living-room, room: living,
        fixtures: { play_left: [8.2, 0.4], play_right: [11.3, 0.4], floor_lamp: [11.5, 7.5] } }
  planned:
    - { kind: ac, room: living, wall: right, at: 6.5 }
    - { kind: ac, room: study, wall: right, at: 2 }
    - { kind: lights, room: kitchen }
"""


def load(tmp_path, house=HOUSE_YAML):
    p = tmp_path / "config.yaml"
    p.write_text(CONFIG_YAML + LIGHTS + house)
    return load_config(p)


def bad(tmp_path, old, new, match):
    assert HOUSE_YAML.count(old) == 1, old
    with pytest.raises(ConfigError, match=match):
        load(tmp_path, HOUSE_YAML.replace(old, new))


def test_parses_full_house(tmp_path):
    h = load(tmp_path).house
    assert len(h.floors) == 2
    assert h.floors[1].lift == 12
    assert h.floors[1].offset == (0.5, -0.5)
    assert h.floors[0].offset == (0, 0) and h.floors[0].lift == 0
    assert len(h.devices) == 2
    assert len(h.planned) == 3
    lights = next(d for d in h.devices if d.kind == "lights")
    assert lights.ref == "living-room"
    assert ("floor_lamp", 11.5, 7.5) in lights.fixtures
    ac = next(d for d in h.devices if d.kind == "ac")
    assert (ac.ref, ac.room, ac.wall, ac.at) == ("casita-1", "bedroom", "left", 3.5)
    assert h.floors[1].stairs[0].rises == "-y"
    assert h.floors[1].openings[0].start == 5
    assert h.floors[0].rooms[3].label_at == (9.75, 5.5)
    assert all(p.ref is None for p in h.planned)


def test_stair_climb(tmp_path):
    h = load(tmp_path).house
    assert h.floors[1].stairs[0].climb == 0          # flat unless it says otherwise
    old = "rises: -y, visible_from: 0.15 }"
    h = load(tmp_path, HOUSE_YAML.replace(old, "rises: -y, visible_from: 0.15, climb: 1.9 }")).house
    assert h.floors[1].stairs[0].climb == 1.9
    assert h.to_json()["floors"][1]["stairs"][0]["climb"] == 1.9
    bad(tmp_path, old, "rises: -y, climb: -1 }", "climb must be >= 0")


def test_house_is_optional(tmp_path):
    assert load(tmp_path, "").house is None


def test_rejects_unknown_room_reference(tmp_path):
    bad(tmp_path, "{ kind: ac, room: study,", "{ kind: ac, room: garage,", "unknown room")


def test_rejects_unknown_unit(tmp_path):
    bad(tmp_path, "unit: casita-1,", "unit: casita-2,", "unknown unit")


def test_rejects_unknown_light_group(tmp_path):
    bad(tmp_path, "lights: living-room,", "lights: den,", "unknown light group")


def test_rejects_fixture_not_in_group(tmp_path):
    bad(tmp_path, "play_left: [8.2", "desk_lamp: [8.2", "not a light in")


def test_rejects_room_outside_floor(tmp_path):
    bad(tmp_path, "rect: [7.5, 0, 4.5, 8]", "rect: [7.5, 0, 4.5, 9]", "outside floor")


def test_rejects_duplicate_room_id(tmp_path):
    bad(tmp_path, "{ id: study,", "{ id: kitchen,", "duplicate room")


def test_rejects_device_placed_twice(tmp_path):
    bad(tmp_path, "    - { unit: casita-1, room: bedroom, wall: left, at: 3.5 }\n",
        "    - { unit: casita-1, room: bedroom, wall: left, at: 3.5 }\n"
        "    - { unit: casita-1, room: bedroom, wall: left, at: 1 }\n", "placed twice")


def test_rejects_wall_position_outside_room(tmp_path):
    bad(tmp_path, "wall: left, at: 3.5", "wall: left, at: 9", "outside the wall")


def test_rejects_bad_wall_name(tmp_path):
    bad(tmp_path, "wall: left, at: 3.5", "wall: west, at: 3.5", "wall must be")


def test_rejects_fixture_outside_room(tmp_path):
    bad(tmp_path, "floor_lamp: [11.5, 7.5]", "floor_lamp: [6.0, 7.5]", "outside room")


def test_rejects_device_with_both_unit_and_lights(tmp_path):
    bad(tmp_path, "{ unit: casita-1, room: bedroom,",
        "{ unit: casita-1, lights: living-room, room: bedroom,", "exactly one of")


MOTION = """
motion_lights:
  - { id: stairs, lights: [stairs_strip], sensors: [stairs_motion_bottom, stairs_motion_top] }
"""

MOTION_DEVICE = ("    - { unit: casita-1, room: bedroom, wall: left, at: 3.5 }\n",
                 "    - { unit: casita-1, room: bedroom, wall: left, at: 3.5 }\n"
                 "    - { motion: stairs, room: hall }\n")


def test_motion_placement(tmp_path):
    h = load(tmp_path, MOTION + HOUSE_YAML.replace(*MOTION_DEVICE)).house
    m = next(d for d in h.devices if d.kind == "motion")
    assert (m.ref, m.room, m.wall, m.at, m.fixtures) == ("stairs", "hall", None, None, ())
    assert {"kind": "motion", "ref": "stairs", "room": "hall"} in h.to_json()["devices"]


def test_rejects_unknown_motion_light(tmp_path):
    with pytest.raises(ConfigError, match="unknown motion light"):
        load(tmp_path, HOUSE_YAML.replace(*MOTION_DEVICE))


def test_rejects_device_with_both_unit_and_motion(tmp_path):
    with pytest.raises(ConfigError, match="exactly one of"):
        load(tmp_path, MOTION + HOUSE_YAML.replace(
            "{ unit: casita-1, room: bedroom,",
            "{ unit: casita-1, motion: stairs, room: bedroom,"))


def test_stair_may_name_a_room_on_another_floor(tmp_path):
    """The upper half of the stairs opens the ground-floor Hall."""
    house = HOUSE_YAML.replace("rises: -y, visible_from: 0.15 }",
                               "rises: -y, visible_from: 0.15, room: hall }")
    cfg = load(tmp_path, house)
    up = cfg.house.to_json()["floors"][1]
    assert up["stairs"][0]["room"] == "hall"
    down = cfg.house.to_json()["floors"][0]
    assert all("room" not in s or s["room"] is None for s in down["stairs"])


def test_stair_room_without_key_is_none(tmp_path):
    cfg = load(tmp_path)
    assert cfg.house.to_json()["floors"][1]["stairs"][0]["room"] is None


def test_stair_unknown_room_rejected(tmp_path):
    house = HOUSE_YAML.replace("rises: -y, visible_from: 0.15 }",
                               "rises: -y, visible_from: 0.15, room: attic }")
    with pytest.raises(ConfigError, match="attic"):
        load(tmp_path, house)

"""Motion lights: config, the on/off logic, and the Z2M sensor binding.
No broker: tests drive MotionController methods and client.dispatch()."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from casatron.config import ConfigError, LadderEnd, MotionLightConfig, load_config
from casatron.motion import (
    OFF_TRANSITION_S,
    ON_TRANSITION_S,
    MotionController,
    off_payload,
    on_payload,
)
from casatron.mqtt import MqttClient, bind_motion_lights, z2m_state_topic

BASE = """
mqtt: {host: 127.0.0.1, port: 1883, username: u, password: p}
timezone: America/Los_Angeles
web: {bind: 127.0.0.1, port: 8080}
db_path: ":memory:"
"""

STAIRS = BASE + """
motion_lights:
  - id: stairs
    name: Stairs
    lights: [stairs_strip]
    sensors: [stairs_motion_bottom, stairs_motion_top]
    off_after_s: 30
    brightness_pct: 10
    kelvin: 2200
"""

T0 = datetime(2026, 11, 28, 21, 0, tzinfo=timezone.utc)


def load(tmp_path, text):
    p = tmp_path / "config.yaml"
    p.write_text(text)
    return load_config(p)


# -- config ---------------------------------------------------------------

def test_motion_only_config_loads_without_location(tmp_path):
    cfg = load(tmp_path, STAIRS)
    assert cfg.motion_lights == [MotionLightConfig(
        id="stairs", name="Stairs", lights=("stairs_strip",),
        sensors=("stairs_motion_bottom", "stairs_motion_top"),
        off_after_s=30, on=LadderEnd(10, 2200),
    )]
    assert cfg.location is None


def test_motion_defaults(tmp_path):
    cfg = load(tmp_path, BASE + """
motion_lights:
  - id: stairs
    lights: [stairs_strip]
    sensors: [stairs_motion_bottom]
""")
    m = cfg.motion_lights[0]
    assert m.name == "stairs"
    assert m.off_after_s == 30
    assert m.on == LadderEnd(10, 2200)


@pytest.mark.parametrize("block, msg", [
    ("  - {lights: [a], sensors: [s]}", "missing id"),
    ("  - {id: x, sensors: [s]}", "lights"),
    ("  - {id: x, lights: [a]}", "sensors"),
    ("  - {id: x, lights: [a], sensors: [s], off_after_s: -1}", "off_after_s"),
    ("  - {id: x, lights: [a], sensors: [s], off_after_s: 4000}", "off_after_s"),
    ("  - {id: x, lights: [a], sensors: [s], kelvin: 9000}", "kelvin"),
    ("  - {id: x, lights: [a], sensors: [s]}\n  - {id: x, lights: [b], sensors: [t]}",
     "duplicate"),
])
def test_motion_config_errors(tmp_path, block, msg):
    with pytest.raises(ConfigError, match=msg):
        load(tmp_path, BASE + "motion_lights:\n" + block + "\n")


def test_motion_id_may_not_collide_with_unit(tmp_path):
    with pytest.raises(ConfigError, match="collides"):
        load(tmp_path, BASE + """
units:
  - id: stairs
    climate_object_id: ac
motion_lights:
  - {id: stairs, lights: [a], sensors: [s]}
""")


# -- payloads -------------------------------------------------------------

def test_payloads_carry_brightness_and_color_together():
    cfg = MotionLightConfig(id="s", name="s", lights=("l",), sensors=("m",),
                            off_after_s=30, on=LadderEnd(10, 2200))
    assert on_payload(cfg) == {"state": "ON", "brightness": 25, "color_temp": 455,
                               "transition": ON_TRANSITION_S}
    assert off_payload() == {"state": "OFF", "transition": OFF_TRANSITION_S}


# -- controller -----------------------------------------------------------

class Recorder:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []   # (motion id, "ON"/"OFF")

    def __call__(self, cfg, payload):
        self.sent.append((cfg.id, payload["state"]))


def make(off_after_s=30, sensors=("bottom", "top")):
    cfg = MotionLightConfig(id="stairs", name="Stairs", lights=("strip",),
                            sensors=tuple(sensors), off_after_s=off_after_s,
                            on=LadderEnd(10, 2200))
    rec = Recorder()
    return MotionController([cfg], rec, clock=None), rec


def test_motion_turns_on_then_off_after_delay():
    c, rec = make()
    c.on_occupancy("stairs", "bottom", True, T0, retained=False)
    assert rec.sent == [("stairs", "ON")]
    c.on_occupancy("stairs", "bottom", False, T0 + timedelta(seconds=10), retained=False)
    c.tick(T0 + timedelta(seconds=39))
    assert rec.sent == [("stairs", "ON")]
    c.tick(T0 + timedelta(seconds=40))
    assert rec.sent == [("stairs", "ON"), ("stairs", "OFF")]
    c.tick(T0 + timedelta(seconds=60))
    assert rec.sent == [("stairs", "ON"), ("stairs", "OFF")]


def test_stays_on_while_any_sensor_sees_motion():
    c, rec = make()
    c.on_occupancy("stairs", "bottom", True, T0, retained=False)
    c.on_occupancy("stairs", "top", True, T0 + timedelta(seconds=5), retained=False)
    c.on_occupancy("stairs", "bottom", False, T0 + timedelta(seconds=10), retained=False)
    c.tick(T0 + timedelta(seconds=120))
    assert rec.sent == [("stairs", "ON")]          # top still sees motion
    c.on_occupancy("stairs", "top", False, T0 + timedelta(seconds=130), retained=False)
    c.tick(T0 + timedelta(seconds=160))
    assert rec.sent == [("stairs", "ON"), ("stairs", "OFF")]


def test_new_motion_during_countdown_cancels_off_without_resending_on():
    c, rec = make()
    c.on_occupancy("stairs", "bottom", True, T0, retained=False)
    c.on_occupancy("stairs", "bottom", False, T0 + timedelta(seconds=10), retained=False)
    c.on_occupancy("stairs", "top", True, T0 + timedelta(seconds=20), retained=False)
    c.tick(T0 + timedelta(seconds=100))
    assert rec.sent == [("stairs", "ON")]


def test_repeated_reports_do_not_republish():
    """Z2M repeats occupancy in every state message (battery, illuminance...)."""
    c, rec = make()
    c.on_occupancy("stairs", "bottom", True, T0, retained=False)
    c.on_occupancy("stairs", "bottom", True, T0 + timedelta(seconds=1), retained=False)
    c.on_occupancy("stairs", "bottom", False, T0 + timedelta(seconds=10), retained=False)
    c.on_occupancy("stairs", "bottom", False, T0 + timedelta(seconds=35), retained=False)
    c.tick(T0 + timedelta(seconds=40))              # timer from t=10, not restarted at 35
    assert rec.sent == [("stairs", "ON"), ("stairs", "OFF")]
    c.on_occupancy("stairs", "bottom", False, T0 + timedelta(seconds=50), retained=False)
    c.tick(T0 + timedelta(seconds=200))
    assert rec.sent == [("stairs", "ON"), ("stairs", "OFF")]


def test_zero_delay_turns_off_immediately():
    c, rec = make(off_after_s=0)
    c.on_occupancy("stairs", "bottom", True, T0, retained=False)
    c.on_occupancy("stairs", "bottom", False, T0 + timedelta(seconds=10), retained=False)
    assert rec.sent == [("stairs", "ON"), ("stairs", "OFF")]


def test_retained_motion_is_never_acted_on():
    c, rec = make()
    c.on_occupancy("stairs", "bottom", True, T0, retained=True)
    assert rec.sent == []


def test_startup_turns_strip_off_when_nothing_moves():
    c, rec = make()
    c.on_occupancy("stairs", "bottom", False, T0, retained=True)
    c.startup(T0)
    assert rec.sent == [("stairs", "OFF")]


def test_startup_with_stale_retained_motion_turns_off_after_delay():
    """A retained occupancy:true may be stale (its 'false' was missed)."""
    c, rec = make()
    c.on_occupancy("stairs", "bottom", True, T0, retained=True)
    c.startup(T0)
    assert rec.sent == []
    c.tick(T0 + timedelta(seconds=30))
    assert rec.sent == [("stairs", "OFF")]


def test_startup_leaves_live_motion_alone():
    c, rec = make()
    c.on_occupancy("stairs", "bottom", True, T0, retained=False)
    c.startup(T0 + timedelta(seconds=5))
    c.tick(T0 + timedelta(seconds=120))
    assert rec.sent == [("stairs", "ON")]


def test_unknown_ids_are_ignored():
    c, rec = make()
    c.on_occupancy("nope", "bottom", True, T0, retained=False)
    c.on_occupancy("stairs", "nope", True, T0, retained=False)
    assert rec.sent == []


# -- MQTT binding ---------------------------------------------------------

class StubClock:
    def now(self):
        return T0


class StubMotion:
    def __init__(self):
        self.calls = []

    def on_occupancy(self, mid, sensor, occupied, now, retained):
        self.calls.append((mid, sensor, occupied, retained))


def test_binding_routes_occupancy(tmp_path):
    cfg = load(tmp_path, STAIRS)
    client = MqttClient(cfg.mqtt)
    stub = StubMotion()
    bind_motion_lights(client, cfg.motion_lights, stub, StubClock())
    top = z2m_state_topic("stairs_motion_top")
    client.dispatch(top, json.dumps({"occupancy": True, "battery": 100}))
    client.dispatch(top, json.dumps({"occupancy": False}), retain=True)
    client.dispatch(top, json.dumps({"battery": 99}))        # no occupancy: ignored
    client.dispatch(top, "not json")
    client.dispatch(top, json.dumps({"occupancy": "yes"}))   # not a bool: ignored
    assert stub.calls == [
        ("stairs", "stairs_motion_top", True, False),
        ("stairs", "stairs_motion_top", False, True),
    ]

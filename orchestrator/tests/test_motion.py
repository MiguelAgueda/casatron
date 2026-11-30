"""Motion lights: config, the on/off logic, modes and looks, dark-only, the
settings API, and the Z2M sensor binding.
No broker: tests drive MotionController methods and client.dispatch()."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from casatron import z2m_light
from casatron.config import ConfigError, Look, MotionLightConfig, load_config, validate_look
from casatron.motion import (
    OFF_TRANSITION_S,
    ON_TRANSITION_S,
    MotionController,
    look_steps,
    off_steps,
)
from casatron.mqtt import (
    MqttClient,
    bind_motion_lights,
    z2m_availability_topic,
    z2m_state_topic,
)
from casatron.patterns import HUE_EFFECTS
from casatron.registry import Registry
from casatron.store import Store
from casatron.web import create_app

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
        off_after_s=30, motion_look=Look("white", 10, kelvin=2200),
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
    assert m.motion_look == Look("white", 10, kelvin=2200)
    assert m.mode == "auto"
    assert m.lock_look == Look("white", 100, kelvin=2700)
    assert m.dark_only is False and m.dark_below_lux == 10
    assert m.effects == HUE_EFFECTS


@pytest.mark.parametrize("block, msg", [
    ("  - {lights: [a], sensors: [s]}", "missing id"),
    ("  - {id: x, sensors: [s]}", "lights"),
    ("  - {id: x, lights: [a]}", "sensors"),
    ("  - {id: x, lights: [a], sensors: [s], off_after_s: -1}", "off_after_s"),
    ("  - {id: x, lights: [a], sensors: [s], off_after_s: 4000}", "off_after_s"),
    ("  - {id: x, lights: [a], sensors: [s], kelvin: 9000}", "kelvin"),
    ("  - {id: x, lights: [a], sensors: [s], lock_kelvin: 9000}", "lock_kelvin"),
    ("  - {id: x, lights: [a], sensors: [s], lock_brightness_pct: 0}", "lock_brightness_pct"),
    ("  - {id: x, lights: [a], sensors: [s], mode: sometimes}", "mode"),
    ("  - {id: x, lights: [a], sensors: [s], dark_only: maybe}", "dark_only"),
    ("  - {id: x, lights: [a], sensors: [s], dark_below_lux: 1001}", "dark_below_lux"),
    ("  - {id: x, lights: [a], sensors: [s], dark_below_lux: -1}", "dark_below_lux"),
    ("  - {id: x, lights: [a], sensors: [s], effects: candle}", "effects"),
    ("  - {lights: [a], sensors: [s]}\n  - {id: x, lights: [b], sensors: [t]}",
     "missing id"),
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


def test_config_lock_and_dark_fields(tmp_path):
    cfg = load(tmp_path, BASE + """
motion_lights:
  - id: stairs
    lights: [stairs_strip]
    sensors: [stairs_motion_bottom]
    mode: on
    lock_brightness_pct: 80
    lock_kelvin: 3000
    dark_only: true
    dark_below_lux: 25
    effects: [candle, sparkle]
""")
    m = cfg.motion_lights[0]
    assert m.mode == "on"            # bare YAML `on` is True: read as the mode "on"
    assert m.lock_look == Look("white", 80, kelvin=3000)
    assert m.dark_only is True and m.dark_below_lux == 25
    assert m.effects == ("candle", "sparkle")
    cfg = load(tmp_path, BASE + """
motion_lights:
  - {id: stairs, lights: [l], sensors: [s], mode: off}
""")
    assert cfg.motion_lights[0].mode == "off"


def test_config_rejects_unknown_effect(tmp_path):
    with pytest.raises(ConfigError, match="unknown effect 'disco'"):
        load(tmp_path, BASE + """
motion_lights:
  - {id: stairs, lights: [l], sensors: [s], effects: [candle, disco]}
""")


def test_validate_look():
    fx = ("candle", "sparkle")
    assert validate_look({"kind": "white", "brightness_pct": 40, "kelvin": 2200}, fx, "x") \
        == Look("white", 40, kelvin=2200)
    assert validate_look({"kind": "color", "brightness_pct": 5, "color": "#FF8800"}, fx, "x") \
        == Look("color", 5, color="#ff8800")
    assert validate_look({"kind": "effect", "brightness_pct": 60, "effect": "candle"}, fx, "x") \
        == Look("effect", 60, effect="candle")
    for bad in ({"kind": "white", "brightness_pct": 40},
                {"kind": "white", "brightness_pct": 0, "kelvin": 2200},
                {"kind": "white", "brightness_pct": True, "kelvin": 2200},
                {"kind": "white", "brightness_pct": 40, "kelvin": 1999},
                {"kind": "color", "brightness_pct": 40, "color": "red"},
                {"kind": "effect", "brightness_pct": 40, "effect": "opal"},
                {"kind": "disco", "brightness_pct": 40},
                {"kind": "white", "brightness_pct": 40, "kelvin": 2200, "hue": 3},
                "white"):
        with pytest.raises(ConfigError):
            validate_look(bad, fx, "x")


def test_validate_look_kelvin_follows_the_strip_range():
    wide = z2m_light.kelvin_bounds((50, 1000))      # (1000, 20000)
    for k in (1000, 1500, 15000, 20000):
        assert validate_look({"kind": "white", "brightness_pct": 40, "kelvin": k}, (), "x",
                             kelvin_range=wide) == Look("white", 40, kelvin=k)
    for k in (999, 20001):
        with pytest.raises(ConfigError):
            validate_look({"kind": "white", "brightness_pct": 40, "kelvin": k}, (), "x",
                          kelvin_range=wide)
    with pytest.raises(ConfigError):                 # default range stays 2000..6536
        validate_look({"kind": "white", "brightness_pct": 40, "kelvin": 1500}, (), "x")


def test_strip_range_widens_stairs_looks():
    wide = MotionController([mcfg(color_temp_range=(50, 1000))], Recorder(), clock=None)
    wide.update_settings("stairs", {"lock_look": {"kind": "white", "brightness_pct": 50,
                                                  "kelvin": 15000}}, T0)
    narrow, _ = make()
    with pytest.raises(ConfigError):
        narrow.update_settings("stairs", {"lock_look": {"kind": "white", "brightness_pct": 50,
                                                        "kelvin": 15000}}, T0)


# -- payloads -------------------------------------------------------------

def look_payloads(look, effect_running):
    return [st.payload for st in look_steps(look, effect_may_be_running=effect_running)]


def off_payload():
    (st,) = off_steps()
    return st.payload


def test_payloads_carry_brightness_and_color_together():
    assert look_payloads(Look("white", 10, kelvin=2200), effect_running=False) == [
        {"state": "ON", "brightness": 25, "color_temp": 455, "transition": ON_TRANSITION_S}]
    assert look_payloads(Look("color", 50, color="#ff8800"), effect_running=False) == [
        {"state": "ON", "brightness": 127, "color": {"hex": "#ff8800"},
         "transition": ON_TRANSITION_S}]
    assert off_payload() == {"state": "OFF", "transition": OFF_TRANSITION_S}


def test_effect_payload_effect_then_brightness_alone():
    """Starting a Hue effect resets the light's brightness, so the brightness
    goes in its own publish, a second after the effect (2026-11-28: sent
    straight after, it was lost)."""
    steps = look_steps(Look("effect", 60, effect="candle"), effect_may_be_running=False)
    assert [st.payload for st in steps] == [
        {"state": "ON", "effect": "candle"},
        {"brightness": 152, "transition": ON_TRANSITION_S}]
    assert [st.after_s for st in steps] == [0, z2m_light.EFFECT_BRIGHTNESS_AFTER_S]


def test_leaving_an_effect_stops_it_first():
    assert look_payloads(Look("white", 10, kelvin=2200), effect_running=True) == [
        {"effect": "stop_hue_effect"},
        {"state": "ON", "brightness": 25, "color_temp": 455, "transition": ON_TRANSITION_S}]
    # Effect to effect: the new effect replaces the old one, no stop.
    assert look_payloads(Look("effect", 60, effect="sparkle"), effect_running=True) == [
        {"state": "ON", "effect": "sparkle"}, {"brightness": 152, "transition": ON_TRANSITION_S}]


# -- controller -----------------------------------------------------------

class Recorder:
    def __init__(self):
        self.sent: list[tuple[str, str | None]] = []   # (motion id, "ON"/"OFF"/None)
        self.payloads: list[dict] = []

    def __call__(self, cfg, payload):
        self.sent.append((cfg.id, payload.get("state")))
        self.payloads.append(payload)


def mcfg(off_after_s=30, sensors=("bottom", "top"), **kw):
    return MotionLightConfig(id="stairs", name="Stairs", lights=("strip",),
                             sensors=tuple(sensors), off_after_s=off_after_s,
                             motion_look=Look("white", 10, kelvin=2200), **kw)


def make(off_after_s=30, sensors=("bottom", "top"), store=None, sensor_names=None, **kw):
    rec = Recorder()
    c = MotionController([mcfg(off_after_s, sensors, **kw)], rec, clock=None, store=store,
                         sensor_names=sensor_names)
    return c, rec


CANDLE_10 = [{"state": "ON", "effect": "candle"}, {"brightness": 25, "transition": ON_TRANSITION_S}]
WHITE_10 = {"state": "ON", "brightness": 25, "color_temp": 455, "transition": ON_TRANSITION_S}
LOCK_WHITE = {"state": "ON", "brightness": 254, "color_temp": 370, "transition": ON_TRANSITION_S}
OFF = {"state": "OFF", "transition": OFF_TRANSITION_S}


def s(n):
    return T0 + timedelta(seconds=n)


def test_motion_turns_on_then_off_after_delay():
    c, rec = make()
    c.on_sensor("stairs", "bottom", True, None, T0, retained=False)
    assert rec.sent == [("stairs", "ON")]
    assert rec.payloads == [WHITE_10]
    c.on_sensor("stairs", "bottom", False, None, T0 + timedelta(seconds=10), retained=False)
    c.tick(T0 + timedelta(seconds=39))
    assert rec.sent == [("stairs", "ON")]
    c.tick(T0 + timedelta(seconds=40))
    assert rec.sent == [("stairs", "ON"), ("stairs", "OFF")]
    c.tick(T0 + timedelta(seconds=60))
    assert rec.sent == [("stairs", "ON"), ("stairs", "OFF")]


def test_stays_on_while_any_sensor_sees_motion():
    c, rec = make()
    c.on_sensor("stairs", "bottom", True, None, T0, retained=False)
    c.on_sensor("stairs", "top", True, None, T0 + timedelta(seconds=5), retained=False)
    c.on_sensor("stairs", "bottom", False, None, T0 + timedelta(seconds=10), retained=False)
    c.tick(T0 + timedelta(seconds=120))
    assert rec.sent == [("stairs", "ON")]          # top still sees motion
    c.on_sensor("stairs", "top", False, None, T0 + timedelta(seconds=130), retained=False)
    c.tick(T0 + timedelta(seconds=160))
    assert rec.sent == [("stairs", "ON"), ("stairs", "OFF")]


def test_new_motion_during_countdown_cancels_off_without_resending_on():
    c, rec = make()
    c.on_sensor("stairs", "bottom", True, None, T0, retained=False)
    c.on_sensor("stairs", "bottom", False, None, T0 + timedelta(seconds=10), retained=False)
    c.on_sensor("stairs", "top", True, None, T0 + timedelta(seconds=20), retained=False)
    c.tick(T0 + timedelta(seconds=100))
    assert rec.sent == [("stairs", "ON")]


def test_repeated_reports_do_not_republish():
    """Z2M repeats occupancy in every state message (battery, illuminance...)."""
    c, rec = make()
    c.on_sensor("stairs", "bottom", True, None, T0, retained=False)
    c.on_sensor("stairs", "bottom", True, None, T0 + timedelta(seconds=1), retained=False)
    c.on_sensor("stairs", "bottom", False, None, T0 + timedelta(seconds=10), retained=False)
    c.on_sensor("stairs", "bottom", False, None, T0 + timedelta(seconds=35), retained=False)
    c.tick(T0 + timedelta(seconds=40))              # timer from t=10, not restarted at 35
    assert rec.sent == [("stairs", "ON"), ("stairs", "OFF")]
    c.on_sensor("stairs", "bottom", False, None, T0 + timedelta(seconds=50), retained=False)
    c.tick(T0 + timedelta(seconds=200))
    assert rec.sent == [("stairs", "ON"), ("stairs", "OFF")]


def test_zero_delay_turns_off_immediately():
    c, rec = make(off_after_s=0)
    c.on_sensor("stairs", "bottom", True, None, T0, retained=False)
    c.on_sensor("stairs", "bottom", False, None, T0 + timedelta(seconds=10), retained=False)
    assert rec.sent == [("stairs", "ON"), ("stairs", "OFF")]


def test_retained_motion_is_never_acted_on():
    c, rec = make()
    c.on_sensor("stairs", "bottom", True, None, T0, retained=True)
    assert rec.sent == []


def test_startup_turns_strip_off_when_nothing_moves():
    c, rec = make()
    c.on_sensor("stairs", "bottom", False, None, T0, retained=True)
    c.startup(T0)
    assert rec.sent == [("stairs", "OFF")]


def test_startup_with_stale_retained_motion_turns_off_after_delay():
    """A retained occupancy:true may be stale (its 'false' was missed)."""
    c, rec = make()
    c.on_sensor("stairs", "bottom", True, None, T0, retained=True)
    c.startup(T0)
    assert rec.sent == []
    c.tick(T0 + timedelta(seconds=30))
    assert rec.sent == [("stairs", "OFF")]


def test_startup_leaves_live_motion_alone():
    c, rec = make()
    c.on_sensor("stairs", "bottom", True, None, T0, retained=False)
    c.startup(T0 + timedelta(seconds=5))
    c.tick(T0 + timedelta(seconds=120))
    assert rec.sent == [("stairs", "ON")]


def test_unknown_ids_are_ignored():
    c, rec = make()
    c.on_sensor("nope", "bottom", True, None, T0, retained=False)
    c.on_sensor("stairs", "nope", True, None, T0, retained=False)
    assert rec.sent == []


# -- modes ----------------------------------------------------------------

def test_lock_on_ignores_motion_and_publishes_lock_look():
    c, rec = make()
    c.update_settings("stairs", {"mode": "on"}, T0)
    assert rec.payloads == [LOCK_WHITE]
    c.on_sensor("stairs", "bottom", True, None, s(5), retained=False)
    c.on_sensor("stairs", "bottom", False, None, s(10), retained=False)
    c.tick(s(100))
    assert rec.payloads == [LOCK_WHITE]
    assert c.state_json("stairs", s(100))["why"] == "on · locked"


def test_lock_off_turns_off_and_ignores_motion():
    c, rec = make()
    c.on_sensor("stairs", "bottom", True, None, T0, retained=False)
    c.update_settings("stairs", {"mode": "off"}, s(1))
    assert rec.payloads == [WHITE_10, OFF]
    c.on_sensor("stairs", "bottom", False, None, s(5), retained=False)
    c.on_sensor("stairs", "top", True, None, s(10), retained=False)
    c.tick(s(100))
    assert rec.payloads == [WHITE_10, OFF]
    assert c.state_json("stairs", s(100))["why"] == "off · locked"


def test_back_to_auto_off_unless_motion():
    c, rec = make()
    c.update_settings("stairs", {"mode": "on"}, T0)
    c.update_settings("stairs", {"mode": "auto"}, s(1))
    assert rec.payloads == [LOCK_WHITE, OFF]

    c, rec = make()
    c.update_settings("stairs", {"mode": "on"}, T0)
    c.on_sensor("stairs", "bottom", True, 0, s(1), retained=False)   # locked: no publish
    assert rec.payloads == [LOCK_WHITE]
    c.update_settings("stairs", {"mode": "auto"}, s(2))
    assert rec.payloads == [LOCK_WHITE, WHITE_10]                   # motion look, not off
    c.on_sensor("stairs", "bottom", False, 0, s(10), retained=False)
    c.tick(s(39))
    assert rec.payloads == [LOCK_WHITE, WHITE_10]
    c.tick(s(40))
    assert rec.payloads == [LOCK_WHITE, WHITE_10, OFF]


def test_back_to_auto_with_bright_motion_under_dark_only_turns_off():
    c, rec = make(dark_only=True)
    c.update_settings("stairs", {"mode": "on"}, T0)
    c.on_sensor("stairs", "top", True, 207, s(1), retained=False)
    c.update_settings("stairs", {"mode": "auto"}, s(2))
    assert rec.payloads == [LOCK_WHITE, OFF]


def test_same_mode_again_does_nothing():
    """Re-posting Auto during a countdown must not cut the countdown short."""
    c, rec = make()
    c.on_sensor("stairs", "bottom", True, None, T0, retained=False)
    c.on_sensor("stairs", "bottom", False, None, s(5), retained=False)
    c.update_settings("stairs", {"mode": "auto"}, s(6))
    assert rec.payloads == [WHITE_10]
    c.tick(s(35))
    assert rec.payloads == [WHITE_10, OFF]


def test_modes_and_looks_persist_and_reassert_at_startup():
    store = Store(":memory:")
    c, rec = make(store=store)
    look = {"kind": "color", "brightness_pct": 50, "color": "#ff8800"}
    c.update_settings("stairs", {"mode": "on", "lock_look": look, "off_after_s": 90}, T0)
    assert store.get_overrides("stairs") == {"mode": "on", "lock_look": look,
                                             "off_after_s": 90}
    color_on = {"state": "ON", "brightness": 127, "color": {"hex": "#ff8800"},
                "transition": ON_TRANSITION_S}
    assert rec.payloads == [color_on]

    c2, rec2 = make(store=store)
    st = c2.state_json("stairs", T0)
    assert st["mode"] == "on" and st["lock_look"] == look and st["off_after_s"] == 90
    c2.on_sensor("stairs", "bottom", False, None, T0, retained=True)
    c2.startup(T0)
    assert rec2.payloads == [color_on]

    c2.update_settings("stairs", {"mode": "off"}, s(1))
    c3, rec3 = make(store=store)
    c3.on_sensor("stairs", "bottom", True, None, T0, retained=True)
    c3.startup(T0)
    assert rec3.payloads == [OFF]
    c3.tick(s(100))
    assert rec3.payloads == [OFF]


def test_lock_on_reasserted_at_startup_even_after_live_motion():
    store = Store(":memory:")
    store.set_overrides("stairs", {"mode": "on"})
    c, rec = make(store=store)
    c.on_sensor("stairs", "bottom", True, None, T0, retained=False)
    assert rec.payloads == []
    c.startup(s(5))
    assert rec.payloads == [LOCK_WHITE]


def test_auto_after_restart_keeps_startup_rule():
    store = Store(":memory:")
    store.set_overrides("stairs", {"mode": "auto", "motion_look":
                                   {"kind": "white", "brightness_pct": 40, "kelvin": 2200}})
    c, rec = make(store=store)
    c.on_sensor("stairs", "bottom", True, None, T0, retained=True)
    c.startup(T0)
    assert rec.payloads == []
    c.tick(s(30))
    assert rec.payloads == [OFF]


def test_bad_stored_override_falls_back_to_config():
    store = Store(":memory:")
    store.set_overrides("stairs", {"mode": "sometimes", "off_after_s": 60,
                                   "motion_look": {"kind": "effect", "brightness_pct": 50,
                                                   "effect": "candle"}})
    c, rec = make(store=store, effects=("sparkle",))
    st = c.state_json("stairs", T0)
    assert st["mode"] == "auto"
    assert st["off_after_s"] == 60
    assert st["motion_look"] == {"kind": "white", "brightness_pct": 10, "kelvin": 2200}


# -- dark-only ------------------------------------------------------------

def test_dark_only_uses_triggering_sensor_lux():
    c, rec = make(sensor_names={"top": "Stairs top"})
    c.update_settings("stairs", {"dark_only": True}, T0)
    c.on_sensor("stairs", "bottom", None, 0, s(1), retained=False)
    c.on_sensor("stairs", "top", None, 207, s(1), retained=False)
    c.on_sensor("stairs", "top", True, None, s(2), retained=False)
    assert rec.payloads == []
    assert c.state_json("stairs", s(2))["why"] == "off · dark-only: 207 lux at Stairs top"
    assert c.state_json("stairs", s(2))["lit"] is False
    c.on_sensor("stairs", "bottom", True, None, s(3), retained=False)
    assert rec.payloads == [WHITE_10]


def test_dark_only_lux_in_the_same_message_counts():
    c, rec = make(dark_only=True)
    c.on_sensor("stairs", "top", None, 0, s(1), retained=False)
    c.on_sensor("stairs", "top", True, 207, s(2), retained=False)
    assert rec.payloads == []
    c.on_sensor("stairs", "top", False, 207, s(10), retained=False)
    assert c.state_json("stairs", s(10))["why"] == "off · no motion"
    c.on_sensor("stairs", "top", True, 9, s(20), retained=False)
    assert rec.payloads == [WHITE_10]


def test_dark_only_missing_lux_counts_as_dark():
    c, rec = make(dark_only=True)
    c.on_sensor("stairs", "bottom", None, 500, s(1), retained=False)
    c.on_sensor("stairs", "top", True, None, s(2), retained=False)
    assert rec.payloads == [WHITE_10]


def test_dark_only_threshold_is_strict():
    c, rec = make(dark_only=True, dark_below_lux=10)
    c.on_sensor("stairs", "top", True, 10, s(1), retained=False)
    assert rec.payloads == []
    c.update_settings("stairs", {"dark_below_lux": 11}, s(2))
    c.on_sensor("stairs", "bottom", True, 10, s(3), retained=False)
    assert rec.payloads == [WHITE_10]


def test_lit_strip_stays_on_when_its_glow_raises_lux():
    c, rec = make(dark_only=True)
    c.on_sensor("stairs", "bottom", True, 0, T0, retained=False)
    assert rec.payloads == [WHITE_10]
    c.on_sensor("stairs", "bottom", True, 300, s(2), retained=False)
    c.on_sensor("stairs", "top", True, 300, s(4), retained=False)
    c.on_sensor("stairs", "bottom", False, 300, s(10), retained=False)
    c.tick(s(60))
    assert rec.payloads == [WHITE_10]
    c.on_sensor("stairs", "top", False, 300, s(70), retained=False)
    c.tick(s(100))
    assert rec.payloads == [WHITE_10, OFF]


# -- looks ----------------------------------------------------------------

def test_look_edit_applies_now_when_showing():
    c, rec = make()
    c.update_settings("stairs", {"motion_look":
                                 {"kind": "white", "brightness_pct": 20, "kelvin": 2200}}, T0)
    assert rec.payloads == []                      # not lit: nothing to update
    c.on_sensor("stairs", "bottom", True, None, s(1), retained=False)
    assert rec.payloads[-1]["brightness"] == 51
    rec.payloads.clear()
    c.update_settings("stairs", {"motion_look":
                                 {"kind": "white", "brightness_pct": 40, "kelvin": 2200}}, s(2))
    assert rec.payloads == [{"state": "ON", "brightness": 102, "color_temp": 455,
                             "transition": ON_TRANSITION_S}]
    c.update_settings("stairs", {"lock_look":
                                 {"kind": "white", "brightness_pct": 70, "kelvin": 3000}}, s(3))
    assert len(rec.payloads) == 1                  # the lock look is not showing in auto


def test_lock_look_edit_applies_now_in_lock_on():
    c, rec = make()
    c.update_settings("stairs", {"mode": "on"}, T0)
    c.update_settings("stairs", {"lock_look":
                                 {"kind": "color", "brightness_pct": 50, "color": "#00ff00"}}, s(1))
    assert rec.payloads == [LOCK_WHITE, {"state": "ON", "brightness": 127,
                                         "color": {"hex": "#00ff00"},
                                         "transition": ON_TRANSITION_S}]
    c.update_settings("stairs", {"motion_look":
                                 {"kind": "white", "brightness_pct": 40, "kelvin": 2200}}, s(2))
    assert len(rec.payloads) == 2


def test_effect_to_white_stops_effect_first():
    c, rec = make()
    c.update_settings("stairs", {"motion_look":
                                 {"kind": "effect", "brightness_pct": 10, "effect": "candle"}}, T0)
    c.on_sensor("stairs", "bottom", True, None, s(1), retained=False)
    c.tick(s(2))
    assert rec.payloads == CANDLE_10
    rec.payloads.clear()
    c.update_settings("stairs", {"motion_look":
                                 {"kind": "white", "brightness_pct": 10, "kelvin": 2200}}, s(3))
    assert rec.payloads == [{"effect": "stop_hue_effect"}, WHITE_10]


def test_effect_lock_to_auto_motion_white_stops_effect_first():
    c, rec = make()
    c.update_settings("stairs", {"mode": "on", "lock_look":
                                 {"kind": "effect", "brightness_pct": 60, "effect": "candle"}}, T0)
    c.tick(s(1))
    assert rec.payloads == [{"state": "ON", "effect": "candle"},
                            {"brightness": 152, "transition": ON_TRANSITION_S}]
    c.on_sensor("stairs", "bottom", True, None, s(2), retained=False)
    c.update_settings("stairs", {"mode": "auto"}, s(3))
    assert rec.payloads[2:] == [{"effect": "stop_hue_effect"}, WHITE_10]


def test_effect_resent_when_turning_on_again():
    c, rec = make(off_after_s=0)
    c.update_settings("stairs", {"motion_look":
                                 {"kind": "effect", "brightness_pct": 10, "effect": "candle"}}, T0)
    c.on_sensor("stairs", "bottom", True, None, s(1), retained=False)
    c.tick(s(2))
    c.on_sensor("stairs", "bottom", False, None, s(3), retained=False)
    c.on_sensor("stairs", "bottom", True, None, s(4), retained=False)
    c.tick(s(5))
    assert rec.payloads == CANDLE_10 + [OFF] + CANDLE_10


def test_brightness_change_under_running_effect_sends_brightness_alone():
    """Re-sending the effect restarts it and resets its brightness; the slider
    only moves the brightness, as the living room's pattern dimmer does."""
    c, rec = make()
    c.update_settings("stairs", {"mode": "on", "lock_look":
                                 {"kind": "effect", "brightness_pct": 10, "effect": "colorloop"}}, T0)
    c.tick(s(1))
    rec.payloads.clear()
    c.update_settings("stairs", {"lock_look":
                                 {"kind": "effect", "brightness_pct": 60, "effect": "colorloop"}}, s(2))
    assert rec.payloads == [{"brightness": 152, "transition": ON_TRANSITION_S}]
    rec.payloads.clear()
    c.update_settings("stairs", {"lock_look":
                                 {"kind": "effect", "brightness_pct": 60, "effect": "candle"}}, s(3))
    assert rec.payloads == [{"state": "ON", "effect": "candle"}]
    c.tick(s(4))
    assert rec.payloads == [{"state": "ON", "effect": "candle"},
                            {"brightness": 152, "transition": ON_TRANSITION_S}]


def test_effect_brightness_waits_a_second_and_a_newer_command_cancels_it():
    c, rec = make(off_after_s=0)
    c.update_settings("stairs", {"motion_look":
                                 {"kind": "effect", "brightness_pct": 10, "effect": "candle"}}, T0)
    c.on_sensor("stairs", "bottom", True, None, s(1), retained=False)
    c.tick(s(1.5))
    assert rec.payloads == CANDLE_10[:1]              # not yet
    c.on_sensor("stairs", "bottom", False, None, s(1.8), retained=False)   # off at once
    c.tick(s(5))
    assert rec.payloads == CANDLE_10[:1] + [OFF]      # no stale brightness after the off


# -- off delay ------------------------------------------------------------

def test_off_delay_edit_keeps_running_countdown():
    c, rec = make()
    c.on_sensor("stairs", "bottom", True, None, T0, retained=False)
    c.on_sensor("stairs", "bottom", False, None, s(10), retained=False)
    c.update_settings("stairs", {"off_after_s": 120}, s(20))
    assert c.state_json("stairs", s(20))["off_at"] == s(40).isoformat()
    c.tick(s(40))
    assert rec.payloads == [WHITE_10, OFF]
    c.on_sensor("stairs", "bottom", True, None, s(50), retained=False)
    c.on_sensor("stairs", "bottom", False, None, s(60), retained=False)
    c.tick(s(179))
    assert rec.payloads == [WHITE_10, OFF, WHITE_10]
    c.tick(s(180))
    assert rec.payloads == [WHITE_10, OFF, WHITE_10, OFF]


# -- settings validation ---------------------------------------------------

@pytest.mark.parametrize("changes", [
    {},
    {"mode": "sometimes"},
    {"mode": True},
    {"off_after_s": 4000},
    {"off_after_s": -1},
    {"off_after_s": "30"},
    {"dark_only": "yes"},
    {"dark_below_lux": -1},
    {"dark_below_lux": 1001},
    {"motion_look": {"kind": "effect", "brightness_pct": 50, "effect": "disco"}},
    {"lock_look": {"kind": "color", "brightness_pct": 50, "color": "red"}},
    {"lock_look": "white"},
    {"brightness_pct": 50},
    {"mode": "on", "off_after_s": 4000},
])
def test_settings_validation(changes):
    store = Store(":memory:")
    c, rec = make(store=store)
    with pytest.raises((ValueError, ConfigError)):
        c.update_settings("stairs", changes, T0)
    assert store.get_overrides("stairs") == {}
    assert rec.payloads == []
    assert c.state_json("stairs", T0)["mode"] == "auto"


def test_update_settings_unknown_id():
    c, rec = make()
    with pytest.raises(KeyError):
        c.update_settings("nope", {"mode": "on"}, T0)


def test_settings_changes_are_logged(caplog):
    c, rec = make()
    with caplog.at_level("INFO", logger="casatron.motion"):
        c.update_settings("stairs", {"mode": "on", "off_after_s": 45}, T0)
    text = caplog.text
    assert "motion stairs: settings" in text and "off_after_s" in text
    assert "motion stairs: mode -> on" in text


# -- state ----------------------------------------------------------------

def test_why_strings():
    c, rec = make(sensor_names={"bottom": "Stairs bottom"})
    assert c.state_json("stairs", T0)["why"] == "off · no motion"
    c.on_sensor("stairs", "bottom", True, None, T0, retained=False)
    assert c.state_json("stairs", T0)["why"] == "on · motion at Stairs bottom"
    c.on_sensor("stairs", "top", True, None, s(1), retained=False)
    assert c.state_json("stairs", s(1))["why"] == "on · motion at top"   # no display name
    c.on_sensor("stairs", "bottom", False, None, s(2), retained=False)
    c.on_sensor("stairs", "top", False, None, s(5), retained=False)
    assert c.state_json("stairs", s(5))["why"] == "on · off in 30s"
    assert c.state_json("stairs", s(20.5))["why"] == "on · off in 15s"
    c.tick(s(35))
    assert c.state_json("stairs", s(35))["why"] == "off · no motion"


EMPTY_STRIP = {"effect_speed": None, "effect_color": None, "gradient_style": None,
               "gradient_scale": None, "gradient_offset": None, "power_on_behavior": None}


def test_state_json_shape_and_strip_online():
    c, rec = make()
    st = c.state_json("stairs", T0)
    assert st == {
        "id": "stairs", "name": "Stairs", "mode": "auto", "lit": False,
        "why": "off · no motion",
        "motion_look": {"kind": "white", "brightness_pct": 10, "kelvin": 2200},
        "lock_look": {"kind": "white", "brightness_pct": 100, "kelvin": 2700},
        "off_after_s": 30, "off_at": None,
        "dark_only": False, "dark_below_lux": 10,
        "sensors": ["bottom", "top"],
        "effects": list(HUE_EFFECTS),
        "strip_online": None,
        "shown": None, "gradient": False, "strip": EMPTY_STRIP,
    }
    c.on_strip_availability("stairs", False, "strip")
    assert c.state_json("stairs", T0)["strip_online"] is False
    c.on_strip_availability("stairs", True, "strip")
    assert c.state_json("stairs", T0)["strip_online"] is True
    assert c.ids == ["stairs"]


# -- web API --------------------------------------------------------------

class StubVerifier:
    def is_awaiting(self, unit_id):
        return False


class FixedClock:
    def __init__(self, now):
        self._now = now

    def now(self):
        return self._now


def test_api_motion_settings_and_state(tmp_path):
    cfg = load(tmp_path, STAIRS)
    store = Store(":memory:")
    rec = Recorder()
    clock = FixedClock(T0)
    motion = MotionController(cfg.motion_lights, rec, clock, store=store,
                              sensor_names={"stairs_motion_top": "Stairs top"})
    app = create_app(cfg, Registry(cfg, store), StubVerifier(), None, clock, motion=motion)
    client = TestClient(app)

    look = {"kind": "effect", "brightness_pct": 60, "effect": "candle"}
    r = client.post("/api/motion/stairs/settings",
                    json={"mode": "on", "lock_look": look, "dark_only": True,
                          "dark_below_lux": 25, "off_after_s": 45})
    assert r.status_code == 200 and r.json() == {"ok": True}
    motion.tick(T0 + timedelta(seconds=1))
    assert rec.payloads == [{"state": "ON", "effect": "candle"},
                            {"brightness": 152, "transition": ON_TRANSITION_S}]
    (st,) = client.get("/api/state").json()["motion_lights"]
    assert st == {
        "id": "stairs", "name": "Stairs", "mode": "on", "lit": True, "why": "on · locked",
        "motion_look": {"kind": "white", "brightness_pct": 10, "kelvin": 2200},
        "lock_look": look,
        "off_after_s": 45, "off_at": None,
        "dark_only": True, "dark_below_lux": 25,
        "sensors": ["stairs_motion_bottom", "stairs_motion_top"],
        "effects": list(HUE_EFFECTS),
        "strip_online": None,
        "shown": look, "gradient": False, "strip": EMPTY_STRIP,
    }

    for bad in ({"mode": "sometimes"}, {"off_after_s": 4000}, [], {},
                {"motion_look": {"kind": "color", "brightness_pct": 5, "color": "red"}}):
        r = client.post("/api/motion/stairs/settings", json=bad)
        assert r.status_code == 422, bad
        assert isinstance(r.json()["detail"], str)
    assert client.post("/api/motion/nope/settings", json={"mode": "on"}).status_code == 404


def test_api_motion_absent(cfg, registry, clock):
    """No motion lights: state lists none and the endpoint is 404."""
    client = TestClient(create_app(cfg, registry, StubVerifier(), None, clock))
    assert client.get("/api/state").json()["motion_lights"] == []
    assert client.post("/api/motion/stairs/settings", json={"mode": "on"}).status_code == 404


# -- MQTT binding ---------------------------------------------------------

class StubClock:
    def now(self):
        return T0


class StubMotion:
    def __init__(self):
        self.calls = []
        self.avail = []
        self.strip = []

    def on_strip_state(self, mid, light, data):
        self.strip.append((mid, light, data))

    def on_sensor(self, mid, sensor, occupied, lux, now, retained):
        self.calls.append((mid, sensor, occupied, lux, retained))

    def on_strip_availability(self, mid, online, light=None, now=None):
        self.avail.append((mid, online, light))

    def on_light_rejoined(self, mid, light, now):
        self.calls.append(("rejoined", mid, light))


def test_binding_routes_occupancy_and_lux(tmp_path):
    cfg = load(tmp_path, STAIRS)
    client = MqttClient(cfg.mqtt)
    stub = StubMotion()
    bind_motion_lights(client, cfg.motion_lights, stub, StubClock())
    top = z2m_state_topic("stairs_motion_top")
    client.dispatch(top, json.dumps({"occupancy": True, "battery": 100, "illuminance": 207}))
    client.dispatch(top, json.dumps({"occupancy": False}), retain=True)
    client.dispatch(top, json.dumps({"illuminance": 3}))     # lux only
    client.dispatch(top, json.dumps({"battery": 99}))        # neither: ignored
    client.dispatch(top, "not json")
    client.dispatch(top, json.dumps({"occupancy": "yes", "illuminance": True}))  # ignored
    client.dispatch(top, json.dumps({"occupancy": "yes", "illuminance": 5.5}))   # lux kept
    assert stub.calls == [
        ("stairs", "stairs_motion_top", True, 207, False),
        ("stairs", "stairs_motion_top", False, None, True),
        ("stairs", "stairs_motion_top", None, 3, False),
        ("stairs", "stairs_motion_top", None, 5.5, False),
    ]


def test_binding_routes_strip_availability(tmp_path):
    cfg = load(tmp_path, STAIRS)
    client = MqttClient(cfg.mqtt)
    stub = StubMotion()
    bind_motion_lights(client, cfg.motion_lights, stub, StubClock())
    client.dispatch(z2m_availability_topic("stairs_strip"), json.dumps({"state": "offline"}))
    client.dispatch(z2m_availability_topic("stairs_strip"), "online")
    client.dispatch(z2m_availability_topic("stairs_strip"), "garbage")
    assert stub.avail == [("stairs", False, "stairs_strip"), ("stairs", True, "stairs_strip")]


# -- strip plugged back in ------------------------------------------------

STOP = {"effect": "stop_hue_effect"}


def test_rejoin_reasserts_lock_look_after_a_short_wait():
    c, rec = make()
    c.update_settings("stairs", {"mode": "on"}, s(0))
    rec.payloads.clear()
    c.on_light_rejoined("stairs", "strip", s(10))
    c.tick(s(11))
    assert rec.payloads == []
    c.tick(s(12))
    assert rec.payloads == [STOP, LOCK_WHITE]
    c.tick(s(20))
    assert rec.payloads == [STOP, LOCK_WHITE]          # once


def test_rejoin_in_auto_while_dark_sends_off():
    c, rec = make()
    c.startup(s(0))
    rec.payloads.clear()
    c.on_light_rejoined("stairs", "strip", s(10))
    c.tick(s(12))
    assert rec.payloads == [OFF]


def test_rejoin_in_auto_while_lit_sends_motion_look_and_keeps_countdown():
    c, rec = make()
    c.on_sensor("stairs", "bottom", True, None, s(0), retained=False)
    c.on_sensor("stairs", "bottom", False, None, s(5), retained=False)   # off at 35
    rec.payloads.clear()
    c.on_light_rejoined("stairs", "strip", s(10))
    c.tick(s(12))
    assert rec.payloads == [STOP, WHITE_10]
    c.tick(s(35))
    assert rec.payloads == [STOP, WHITE_10, OFF]


def test_rejoin_locked_off_sends_off():
    c, rec = make()
    c.update_settings("stairs", {"mode": "off"}, s(0))
    rec.payloads.clear()
    c.on_light_rejoined("stairs", "strip", s(10))
    c.tick(s(12))
    assert rec.payloads == [OFF]


def test_rejoin_of_unknown_light_is_ignored():
    c, rec = make()
    c.startup(s(0))
    rec.payloads.clear()
    c.on_light_rejoined("stairs", "other", s(10))
    c.on_light_rejoined("nope", "strip", s(10))
    c.tick(s(20))
    assert rec.payloads == []


def test_back_online_after_offline_reasserts():
    c, rec = make()
    c.update_settings("stairs", {"mode": "on"}, s(0))
    c.on_strip_availability("stairs", True, "strip", s(0))     # first report: nothing
    c.on_strip_availability("stairs", False, "strip", s(5))
    rec.payloads.clear()
    c.on_strip_availability("stairs", True, "strip", s(600))
    c.tick(s(602))
    assert rec.payloads == [STOP, LOCK_WHITE]
    c.on_strip_availability("stairs", True, "strip", s(700))   # still online: nothing
    c.tick(s(710))
    assert rec.payloads == [STOP, LOCK_WHITE]


def test_binding_routes_device_announce(tmp_path):
    cfg = load(tmp_path, STAIRS)
    client = MqttClient(cfg.mqtt)
    stub = StubMotion()
    bind_motion_lights(client, cfg.motion_lights, stub, StubClock())
    ev = "zigbee2mqtt/bridge/event"
    client.dispatch(ev, json.dumps({"type": "device_announce",
                                    "data": {"friendly_name": "stairs_strip",
                                             "ieee_address": "0x0017880100000001"}}))
    client.dispatch(ev, json.dumps({"type": "device_announce",
                                    "data": {"friendly_name": "play_left"}}))
    client.dispatch(ev, json.dumps({"type": "device_joined",
                                    "data": {"friendly_name": "stairs_strip"}}))
    client.dispatch(ev, json.dumps({"type": "device_announce",
                                    "data": {"friendly_name": "stairs_strip"}}), retain=True)
    client.dispatch(ev, "garbage")
    assert [c for c in stub.calls if c[0] == "rejoined"] == [("rejoined", "stairs", "stairs_strip")]


# -- review fixes ---------------------------------------------------------

def test_retained_all_clear_after_reconnect_starts_countdown():
    """The live 'false' was missed while disconnected; the reconnect replays it
    retained. The strip must still go off, never stay lit all night."""
    c, rec = make()
    c.on_sensor("stairs", "bottom", True, None, s(0), retained=False)
    c.on_sensor("stairs", "bottom", False, None, s(60), retained=True)
    c.tick(s(89))
    assert rec.sent == [("stairs", "ON")]
    c.tick(s(90))
    assert rec.sent == [("stairs", "ON"), ("stairs", "OFF")]


def test_retained_true_still_never_turns_on():
    c, rec = make()
    c.startup(s(0))
    rec.sent.clear()
    c.on_sensor("stairs", "bottom", True, None, s(5), retained=True)
    c.tick(s(100))
    assert rec.sent == []


def test_startup_after_live_all_clear_report_sends_off():
    """A battery/lux report inside the settle window carries occupancy:false
    live; the strip may still be lit from before the restart."""
    c, rec = make()
    c.on_sensor("stairs", "bottom", False, 3.0, s(0), retained=False)
    c.startup(s(5))
    assert rec.sent == [("stairs", "OFF")]


def test_lock_to_auto_ignores_stale_retained_motion():
    c, rec = make()
    c.update_settings("stairs", {"mode": "on"}, s(0))
    c.on_sensor("stairs", "top", True, None, s(1), retained=True)   # stale replay
    rec.sent.clear()
    c.update_settings("stairs", {"mode": "auto"}, s(10))
    assert rec.sent == [("stairs", "OFF")]


def test_lock_to_auto_trusts_live_motion():
    c, rec = make()
    c.update_settings("stairs", {"mode": "on"}, s(0))
    c.on_sensor("stairs", "top", True, None, s(1), retained=False)
    rec.sent.clear()
    rec.payloads.clear()
    c.update_settings("stairs", {"mode": "auto"}, s(10))
    assert rec.sent == [("stairs", "ON")]


@pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan")])
def test_settings_reject_non_finite_numbers(bad):
    c, rec = make()
    with pytest.raises((ValueError, ConfigError)):
        c.update_settings("stairs", {"off_after_s": bad}, s(0))


# -- gradient looks, strip settings, strip state (Matter bridge) -----------

GRAD = ["#ff0000", "#0000ff"]
GRAD_LOOK = {"kind": "gradient", "brightness_pct": 50, "colors": GRAD}
GRAD_PAYLOAD = {"state": "ON", "gradient": GRAD, "brightness": 127,
                "transition": ON_TRANSITION_S}


def test_gradient_look_validation_and_payload():
    fx = ()
    assert validate_look(GRAD_LOOK, fx, "x", gradient_ok=True) \
        == Look("gradient", 50, colors=("#ff0000", "#0000ff"))
    assert Look("gradient", 50, colors=("#ff0000", "#0000ff")).to_json() == GRAD_LOOK
    upper = dict(GRAD_LOOK, colors=["#FF0000", "#0000FF"])
    assert validate_look(upper, fx, "x", gradient_ok=True).colors == ("#ff0000", "#0000ff")
    for bad in (dict(GRAD_LOOK, colors=["#ff0000"]),
                dict(GRAD_LOOK, colors=["#ff0000"] * 10),
                dict(GRAD_LOOK, colors=["red", "#0000ff"]),
                dict(GRAD_LOOK, colors="#ff0000"),
                {"kind": "gradient", "brightness_pct": 50}):
        with pytest.raises(ConfigError):
            validate_look(bad, fx, "x", gradient_ok=True)
    assert len(validate_look(dict(GRAD_LOOK, colors=["#ff0000"] * 9), fx, "x",
                             gradient_ok=True).colors) == 9

    c, rec = make(gradient=True)
    c.update_settings("stairs", {"mode": "on", "lock_look": GRAD_LOOK}, T0)
    assert rec.payloads == [GRAD_PAYLOAD]
    assert c.state_json("stairs", T0)["shown"] == GRAD_LOOK
    assert c.state_json("stairs", T0)["gradient"] is True


def test_gradient_look_refused_without_gradient_strip():
    store = Store(":memory:")
    c, rec = make(store=store)
    with pytest.raises(ConfigError):
        c.update_settings("stairs", {"mode": "on", "lock_look": GRAD_LOOK}, T0)
    with pytest.raises(ConfigError):
        validate_look(GRAD_LOOK, (), "x")
    assert rec.payloads == [] and store.get_overrides("stairs") == {}


def test_gradient_look_config_key(tmp_path):
    cfg = load(tmp_path, STAIRS.replace("kelvin: 2200", "kelvin: 2200\n    gradient: true"))
    assert cfg.motion_lights[0].gradient is True
    assert load(tmp_path, STAIRS).motion_lights[0].gradient is False
    with pytest.raises(ConfigError, match="gradient"):
        load(tmp_path, STAIRS.replace("kelvin: 2200", "kelvin: 2200\n    gradient: maybe"))


def test_gradient_look_after_effect_stops_effect_first():
    c, rec = make(gradient=True)
    c.update_settings("stairs", {"mode": "on", "lock_look":
                                {"kind": "effect", "brightness_pct": 50, "effect": "candle"}}, T0)
    del rec.payloads[:]
    c.update_settings("stairs", {"lock_look": GRAD_LOOK}, s(10))
    assert rec.payloads == [{"effect": "stop_hue_effect"}, GRAD_PAYLOAD]


def test_gradient_look_persists_and_reasserts(tmp_path):
    store = Store(":memory:")
    c, rec = make(store=store, gradient=True)
    c.update_settings("stairs", {"mode": "on", "lock_look": GRAD_LOOK}, T0)
    c2, rec2 = make(store=store, gradient=True)
    c2.startup(s(5))
    assert rec2.payloads == [GRAD_PAYLOAD]


def test_strip_passthrough_publishes_without_persisting():
    store = Store(":memory:")
    c, rec = make(store=store)
    before = store.get_overrides("stairs")
    c.update_settings("stairs", {"strip": {"effect_speed": 0.5}}, T0)
    assert rec.payloads == [{"effect_speed": 0.5}]
    assert store.get_overrides("stairs") == before
    assert c.state_json("stairs", T0)["mode"] == "auto"


def test_strip_passthrough_builds_every_key():
    c, rec = make(color_temp_range=(50, 1000))
    c.update_settings("stairs", {"strip": {
        "power_on_behavior": "previous", "effect_color": "#00ff00",
        "gradient_style": "mirrored", "gradient_scale": 2.5, "gradient_offset": 0.125,
        "identify": True, "identify_effect": "breathe"}}, T0)
    assert rec.payloads == [
        {"power_on_behavior": "previous", "effect_color": "#00ff00",
         "gradient_style": "mirrored", "gradient_scale": 2.5, "gradient_offset": 0.125},
        {"identify": "identify"},
        {"effect": "breathe"},
    ]
    del rec.payloads[:]
    c.update_settings("stairs", {"strip": {"power_on_brightness_pct": 100,
                                           "power_on_kelvin": 10000}}, T0)
    assert rec.payloads == [{"hue_power_on_behavior": "on", "hue_power_on_brightness": 254,
                             "hue_power_on_color_temperature": 100}]


@pytest.mark.parametrize("strip", [
    {"gradient_style": "wavy"}, {"effect_speed": 2}, {"effect_speed": -0.1},
    {"effect_speed": True}, {"effect_color": "green"}, {"gradient_scale": 0.1},
    {"gradient_offset": 32}, {"power_on_behavior": "sometimes"},
    {"power_on_brightness_pct": 0}, {"power_on_kelvin": 999}, {"identify": False},
    {"identify_effect": "dance"}, {"nope": 1}, {}, "x",
    {"effect_speed": 0.5, "gradient_style": "wavy"},
])
def test_strip_passthrough_validation(strip):
    store = Store(":memory:")
    c, rec = make(store=store)
    with pytest.raises((ValueError, ConfigError)):
        c.update_settings("stairs", {"strip": strip}, T0)
    assert rec.payloads == [] and store.get_overrides("stairs") == {}


def test_strip_with_other_settings_validates_both_first():
    store = Store(":memory:")
    c, rec = make(store=store)
    with pytest.raises(ConfigError):
        c.update_settings("stairs", {"strip": {"effect_speed": 0.5}, "mode": "sometimes"}, T0)
    assert rec.payloads == []
    c.update_settings("stairs", {"strip": {"effect_speed": 0.5}, "off_after_s": 45}, T0)
    assert rec.payloads == [{"effect_speed": 0.5}]
    assert store.get_overrides("stairs") == {"off_after_s": 45}


def test_state_json_shown_and_strip_state():
    c, rec = make()
    assert c.state_json("stairs", T0)["shown"] is None
    c.on_sensor("stairs", "bottom", True, None, T0, retained=False)
    assert c.state_json("stairs", T0)["shown"] == {"kind": "white", "brightness_pct": 10,
                                                   "kelvin": 2200}
    c.on_strip_state("stairs", "strip", {"effect_speed": 0.3, "battery": 5,
                                         "power_on_behavior": "previous",
                                         "gradient_style": "linear"})
    assert c.state_json("stairs", T0)["strip"] == {
        "effect_speed": 0.3, "effect_color": None, "gradient_style": "linear",
        "gradient_scale": None, "gradient_offset": None, "power_on_behavior": "previous"}
    c.on_strip_state("stairs", "strip", {"effect_color": "#ff0000"})
    st = c.state_json("stairs", T0)["strip"]
    assert st["effect_color"] == "#ff0000" and st["effect_speed"] == 0.3
    c.on_strip_state("nope", "strip", {"effect_speed": 1})      # unknown ids ignored
    c.on_strip_state("stairs", "other", {"effect_speed": 1})
    assert c.state_json("stairs", T0)["strip"]["effect_speed"] == 0.3


def test_bind_motion_lights_routes_strip_state(tmp_path):
    cfg = load(tmp_path, STAIRS)
    client = MqttClient(cfg.mqtt)
    stub = StubMotion()
    bind_motion_lights(client, cfg.motion_lights, stub, StubClock())
    topic = z2m_state_topic("stairs_strip")
    client.dispatch(topic, json.dumps({"state": "ON", "effect_speed": 0.3}), retain=True)
    client.dispatch(topic, "not json")
    client.dispatch(topic, json.dumps([1]))
    assert stub.strip == [("stairs", "stairs_strip", {"state": "ON", "effect_speed": 0.3})]


def test_motion_settings_source_logged(tmp_path, caplog):
    cfg = load(tmp_path, STAIRS)
    store = Store(":memory:")
    clock = FixedClock(T0)
    motion = MotionController(cfg.motion_lights, Recorder(), clock, store=store)
    client = TestClient(create_app(cfg, Registry(cfg, store), StubVerifier(), None, clock,
                                   motion=motion))
    with caplog.at_level("INFO", logger="casatron.motion"):
        r = client.post("/api/motion/stairs/settings", json={"off_after_s": 40},
                        headers={"X-Casatron-Source": "matter"})
        assert r.status_code == 200
        r = client.post("/api/motion/stairs/settings", json={"off_after_s": 41})
        assert r.status_code == 200
        r = client.post("/api/motion/stairs/settings", json={"strip": {"effect_speed": 0.2}},
                        headers={"X-Casatron-Source": "matter"})
        assert r.status_code == 200
    lines = [l for l in caplog.text.splitlines() if "settings" in l]
    assert lines[0].endswith("(source matter)") and "off_after_s" in lines[0]
    assert lines[1].endswith("(source ui)")
    assert lines[2].endswith("(source matter)") and "effect_speed" in lines[2]

"""Hue built-in effects and gradient frames (Hue effects spec 3.3, 3.4)."""
from datetime import timedelta

import pytest

from casatron.color import color_payload, gradient_payload
from casatron.config import ConfigError, load_config
from casatron.light_controller import RESUME_TRANSITION_S
from casatron.patterns import FALLBACK_BRIGHTNESS_PCT, get
from test_light_controller import GID, LIGHTS, LIGHTS_YAML, Rig

CAPS_YAML = LIGHTS_YAML + """\
    gradient_lights: [floor_lamp]
    effects:
      play_left:  [candle, fireplace, colorloop]
      play_right: [candle, fireplace, colorloop]
      floor_lamp: [candle, fireplace, colorloop, sparkle, opal, glisten,
                   underwater, cosmos, sunbeam, enchant]
"""
STOP = {"effect": "stop_hue_effect"}


@pytest.fixture
def caps_cfg(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text(CAPS_YAML)
    return load_config(p)


@pytest.fixture
def rig(caps_cfg, store, clock):
    return Rig(caps_cfg, store, clock)


def _start(rig, pattern_id):
    rig.turn_on()
    rig.sent.clear()
    t = rig.ev.on_at + timedelta(minutes=10)
    rig.clock.set(t)
    rig.ctl.start_pattern(GID, pattern_id, t)
    return t


def _effect(name):
    return {"state": "ON", "effect": name}


def _fallback(pattern_id):
    return color_payload(get(pattern_id).fallback, FALLBACK_BRIGHTNESS_PCT, RESUME_TRANSITION_S)


# -- config ------------------------------------------------------------------

def test_config_reads_capabilities(caps_cfg):
    g = caps_cfg.light_groups[0]
    assert g.gradient_lights == ("floor_lamp",)
    assert g.runs_effect("play_left", "fireplace") and not g.runs_effect("play_left", "sparkle")
    assert g.runs_effect("floor_lamp", "sparkle")


def test_config_defaults_to_no_capabilities(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(LIGHTS_YAML)
    g = load_config(p).light_groups[0]
    assert g.gradient_lights == () and g.effects == {}


@pytest.mark.parametrize("extra, msg", [
    ("    gradient_lights: [lamp]\n", "gradient_lights has unknown light 'lamp'"),
    ("    effects: {lamp: [candle]}\n", "effects has unknown light 'lamp'"),
    ("    effects: {play_left: [sunrise]}\n", "unknown effect 'sunrise'"),
    ("    effects: {play_left: candle}\n", "must be a list"),
])
def test_config_rejects_bad_capabilities(tmp_path, extra, msg):
    p = tmp_path / "c.yaml"
    p.write_text(LIGHTS_YAML + extra)
    with pytest.raises(ConfigError, match=msg):
        load_config(p)


# -- gradients ---------------------------------------------------------------

def test_scripted_frame_gradient_to_lamp_same_color_to_bars(rig):
    _start(rig, "party")
    f = get("party").frame(0.0, 0, 3)
    assert rig.sent == [
        (GID, ("play_left",), color_payload(f.color, f.brightness_pct, 2.0)),
        (GID, ("play_right",), color_payload(f.color, f.brightness_pct, 2.0)),
        (GID, ("floor_lamp",), gradient_payload(f.gradient, f.brightness_pct, 2.0)),
    ]
    assert rig.sent[2][2]["gradient"][0] != rig.sent[2][2]["gradient"][-1]


def test_no_gradient_lights_means_colors_only(store, clock, tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(LIGHTS_YAML)
    r = Rig(load_config(p), store, clock)
    _start(r, "party")
    assert all("gradient" not in payload for _, _, payload in r.sent)


# -- effects -----------------------------------------------------------------

def test_effect_start_sends_each_light_its_effect_once(rig):
    t = _start(rig, "fire")
    assert rig.sent == [(GID, (n,), _effect("fireplace")) for n in LIGHTS]
    assert rig.g.pattern == "fire" and rig.g.manual_source == "pattern"
    rig.sent.clear()
    rig.tick_range(t + timedelta(seconds=1), t + timedelta(seconds=30))
    assert rig.sent == []


def test_effect_some_lights_cannot_run_hold_fallback(rig):
    _start(rig, "sparkle")
    assert rig.sent == [
        (GID, ("play_left",), _fallback("sparkle")),
        (GID, ("play_right",), _fallback("sparkle")),
        (GID, ("floor_lamp",), _effect("sparkle")),
    ]


def test_effect_no_light_runs_it_raises(store, clock, tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(LIGHTS_YAML)
    r = Rig(load_config(p), store, clock)
    r.turn_on()
    r.sent.clear()
    with pytest.raises(ValueError, match="fireplace"):
        r.ctl.start_pattern(GID, "fire", r.ev.on_at + timedelta(minutes=10))
    assert r.sent == [] and r.g.pattern is None


def test_effect_light_switched_back_on_gets_it_again(rig):
    t = _start(rig, "fire")
    rig.ctl.on_light_state(GID, "play_right", False, t + timedelta(seconds=1))
    rig.tick_at(t + timedelta(seconds=2))
    rig.ctl.on_light_state(GID, "play_right", True, t + timedelta(seconds=3))
    rig.sent.clear()
    rig.tick_at(t + timedelta(seconds=4))
    assert rig.sent == [(GID, ("play_right",), _effect("fireplace"))]


def test_effect_stop_from_app_stops_only_lights_running_it(rig):
    t = _start(rig, "sparkle")
    rig.sent.clear()
    rig.ctl.stop_pattern(GID, t + timedelta(seconds=5))
    assert rig.sent == [(GID, ("floor_lamp",), STOP)]
    assert rig.g.pattern is None
    # The stop carries no on/off: the lights still count as on.
    assert all(rig.ctl.lights_on(GID).values())


def test_effect_back_to_schedule_stops_effect_before_ladder(rig):
    t = _start(rig, "fire")
    rig.sent.clear()
    rig.ctl.resume(GID, t + timedelta(seconds=5))
    assert rig.sent[0] == (GID, LIGHTS, STOP)
    assert rig.sent[1][1] is None and rig.sent[1][2]["state"] == "ON"
    assert "color_temp" in rig.sent[1][2]


def test_effect_color_pick_stops_effect_first(rig):
    t = _start(rig, "fire")
    rig.sent.clear()
    rig.ctl.set_lights(GID, t + timedelta(seconds=5), brightness_pct=40)
    assert rig.sent == [(GID, LIGHTS, STOP), (GID, None, color_payload(None, 40, 0.4))]


def test_effect_skips_stop_for_lights_already_off(rig):
    t = _start(rig, "fire")
    rig.ctl.on_light_state(GID, "play_left", False, t + timedelta(seconds=1))
    rig.sent.clear()
    rig.ctl.stop_pattern(GID, t + timedelta(seconds=2))
    assert rig.sent == [(GID, ("play_right", "floor_lamp"), STOP)]


def test_effect_all_lights_off_sends_no_stop(rig):
    t = _start(rig, "fire")
    rig.sent.clear()
    rig.ctl.set_lights(GID, t + timedelta(seconds=1), state="off")
    assert rig.g.pattern is None
    assert all(p != STOP for _, _, p in rig.sent)


def test_effect_to_scripted_stops_effect_then_frames(rig):
    t = _start(rig, "fire")
    rig.sent.clear()
    rig.ctl.start_pattern(GID, "aurora", t + timedelta(seconds=5))
    assert rig.sent[0] == (GID, LIGHTS, STOP)
    assert [lights for _, lights, _ in rig.sent[1:]] == [(n,) for n in LIGHTS]


def test_effect_to_effect_just_sends_the_new_one(rig):
    t = _start(rig, "fire")
    rig.sent.clear()
    rig.ctl.start_pattern(GID, "candle", t + timedelta(seconds=5))
    assert rig.sent == [(GID, (n,), _effect("candle")) for n in LIGHTS]


def test_effect_resumes_after_restart_when_lights_on(rig):
    t = _start(rig, "fire")
    ctl = rig.new_controller()
    rig.ctl = ctl
    for n in LIGHTS:
        ctl.on_light_state(GID, n, True, t + timedelta(seconds=1))
    rig.sent.clear()
    rig.tick_at(t + timedelta(seconds=2))
    assert rig.sent == [(GID, (n,), _effect("fireplace")) for n in LIGHTS]
    assert rig.g.pattern == "fire"


def test_evening_turn_on_stops_effect(rig):
    # Start an effect in the afternoon, then let the evening turn-on fire.
    t = rig.ev.on_at - timedelta(hours=2)
    rig.clock.set(t)
    rig.ctl.start_pattern(GID, "fire", t)
    rig.sent.clear()
    rig.tick_at(rig.ev.on_at)
    assert rig.sent[0] == (GID, LIGHTS, STOP)
    assert rig.sent[1][1] is None and rig.sent[1][2]["state"] == "ON"
    assert rig.g.pattern is None and rig.g.mode == "schedule"

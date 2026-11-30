"""Hue built-in effects and gradient frames (Hue effects spec 3.3, 3.4)."""
from datetime import timedelta

import pytest

from casatron import z2m_light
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
    return z2m_light.color(get(pattern_id).fallback, FALLBACK_BRIGHTNESS_PCT, RESUME_TRANSITION_S)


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
        (GID, ("play_left",), z2m_light.color(f.color, f.brightness_pct, 2.0)),
        (GID, ("play_right",), z2m_light.color(f.color, f.brightness_pct, 2.0)),
        (GID, ("floor_lamp",), z2m_light.gradient(f.gradient, f.brightness_pct, 2.0)),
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
    assert rig.sent == [(GID, LIGHTS, STOP), (GID, None, z2m_light.color(None, 40, 0.4))]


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


# -- per-lamp set_lights: effect, gradient, transition, settings, source -----

from datetime import timezone  # noqa: E402

from casatron.color import Color  # noqa: E402
from test_z2m_light import FakeHueLight  # noqa: E402

RED = Color.from_hex("#ff0000")
BLUE = Color.from_hex("#0000ff")


def _t(rig, seconds=0):
    t = rig.ev.on_at + timedelta(minutes=5, seconds=seconds)
    rig.clock.set(t)
    return t


def _to(rig, light):
    return [p for _g, lights, p in rig.sent if lights == (light,)]


def test_set_effect_runs_where_configured_and_fallback_elsewhere(rig):
    rig.turn_on()
    rig.sent.clear()
    t = _t(rig)
    rig.ctl.set_lights(GID, t, lights=("play_left", "floor_lamp"), effect="sparkle",
                       brightness_pct=40)
    assert _to(rig, "floor_lamp") == [_effect("sparkle")]
    assert _to(rig, "play_left") == [z2m_light.color(
        get("sparkle").fallback, 40, 0.4)]
    assert rig.ctl.lamp_effect(GID, "floor_lamp") == "sparkle"
    assert rig.ctl.lamp_effect(GID, "play_left") == "none"
    # the brightness follows a second later, for the lamp that runs the effect
    rig.ctl.tick(t + timedelta(seconds=1))
    assert _to(rig, "floor_lamp")[-1] == z2m_light.effect_brightness(40, 0.4)
    assert rig.g.mode == "manual" and rig.g.manual_source == "ui"


def test_set_effect_without_brightness_uses_fallback_level(rig):
    rig.turn_on()
    rig.sent.clear()
    rig.ctl.set_lights(GID, _t(rig), lights=("play_left",), effect="sparkle")
    assert _to(rig, "play_left") == [_fallback_at("sparkle", 0.4)]


def _fallback_at(pattern_id, t):
    return z2m_light.color(get(pattern_id).fallback, FALLBACK_BRIGHTNESS_PCT, t)


def test_effect_none_stops_and_clears(rig):
    rig.turn_on()
    t = _t(rig)
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), effect="sparkle")
    rig.sent.clear()
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), effect="none")
    assert rig.sent == [(GID, ("floor_lamp",), STOP)]
    assert rig.ctl.lamp_effect(GID, "floor_lamp") == "none"


def test_effect_unknown_name_raises(rig):
    with pytest.raises(ValueError):
        rig.ctl.set_lights(GID, _t(rig), effect="sunrise")
    with pytest.raises(ValueError):
        rig.ctl.set_lights(GID, _t(rig), effect="candle", color=RED)


def test_plain_colour_after_effect_stops_effect_first(rig):
    rig.turn_on()
    lamp = FakeHueLight()
    rig.ctl._publish_fn = lambda g, p, lights=None: lamp.apply(p, rig.clock.now())
    t = _t(rig)
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), effect="candle")
    assert lamp.effect == "candle"
    t2 = _t(rig, 10)
    rig.ctl.set_lights(GID, t2, lights=("floor_lamp",), color=RED)
    assert lamp.effect is None and lamp.color == "#ff0000"
    assert rig.ctl.lamp_effect(GID, "floor_lamp") == "none"


def test_off_after_effect_stops_effect_first_and_brightness_alone_keeps_it(rig):
    rig.turn_on()
    t = _t(rig)
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), effect="candle")
    rig.sent.clear()
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), brightness_pct=30)
    assert [p.get("effect") for p in _to(rig, "floor_lamp")] == [None]
    assert rig.ctl.lamp_effect(GID, "floor_lamp") == "candle"
    rig.sent.clear()
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), state="off")
    assert _to(rig, "floor_lamp") == [STOP, {"state": "OFF"}]
    assert rig.ctl.lamp_effect(GID, "floor_lamp") == "none"


def test_gradient_only_on_gradient_lights(rig):
    rig.turn_on()
    rig.sent.clear()
    with pytest.raises(ValueError):
        rig.ctl.set_lights(GID, _t(rig), lights=("play_left", "floor_lamp"),
                           gradient=(RED, BLUE))
    with pytest.raises(ValueError):
        rig.ctl.set_lights(GID, _t(rig), lights=("floor_lamp",), gradient=(RED,))
    assert rig.sent == []
    rig.ctl.set_lights(GID, _t(rig), lights=("floor_lamp",), gradient=(RED, BLUE),
                       brightness_pct=50)
    assert rig.sent == [(GID, ("floor_lamp",),
                         z2m_light.gradient((RED, BLUE), 50, 0.4))]


def test_gradient_recorded_and_cleared_by_colour(rig):
    rig.turn_on()
    t = _t(rig)
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), effect="candle")
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), gradient=(RED, BLUE))
    assert rig.ctl.lamp_gradient(GID, "floor_lamp") == ("#ff0000", "#0000ff")
    assert rig.ctl.lamp_effect(GID, "floor_lamp") == "none"   # gradient clears effect
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), effect="candle")
    assert rig.ctl.lamp_gradient(GID, "floor_lamp") is None   # effect clears gradient
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), gradient=(RED, BLUE))
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), color=RED)
    assert rig.ctl.lamp_gradient(GID, "floor_lamp") is None
    assert rig.ctl.lamp_gradient(GID, "play_left") is None


def test_transition_s_is_used(rig):
    rig.turn_on()
    rig.sent.clear()
    rig.ctl.set_lights(GID, _t(rig), color=RED, transition_s=2.5)
    assert rig.sent[-1][2]["transition"] == 2.5
    rig.ctl.set_lights(GID, _t(rig), state="off", transition_s=2.5)
    assert rig.sent[-1][2] == {"state": "OFF", "transition": 2.5}
    for bad in (-1, 301, True, "1"):
        with pytest.raises(ValueError):
            rig.ctl.set_lights(GID, _t(rig), color=RED, transition_s=bad)


def test_matter_source_becomes_manual_source(rig):
    t = _start(rig, "aurora")
    assert rig.g.pattern == "aurora"
    rig.ctl.set_lights(GID, t, brightness_pct=30, source="matter")
    assert rig.g.mode == "manual" and rig.g.manual_source == "matter"
    assert rig.g.pattern is None


def test_plain_state_keeps_a_running_pattern_even_from_matter(rig):
    t = _start(rig, "aurora")
    rig.ctl.set_lights(GID, t, lights=("play_left",), state="on", source="matter")
    assert rig.g.pattern == "aurora" and rig.g.manual_source == "pattern"


def test_settings_only_keep_mode_and_pattern(rig):
    t = _start(rig, "aurora")
    rig.sent.clear()
    rig.ctl.set_lights(GID, t, settings={"effect_speed": 0.3}, source="matter")
    assert rig.sent == [(GID, ("play_left", "play_right", "floor_lamp"),
                         {"effect_speed": 0.3})]
    assert rig.g.pattern == "aurora" and rig.g.manual_source == "pattern"


def test_settings_do_not_cancel_effect_brightness_follow_up(rig):
    rig.turn_on()
    t = _t(rig)
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), effect="candle", brightness_pct=40)
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), settings={"effect_speed": 0.5})
    rig.sent.clear()
    rig.ctl.tick(t + timedelta(seconds=1))
    assert _to(rig, "floor_lamp") == [z2m_light.effect_brightness(40, 0.4)]


def test_power_on_settings_payload_and_record(rig):
    rig.ctl.set_lights(GID, _t(rig), lights=("floor_lamp",), settings={
        "power_on_behavior": "on", "power_on_brightness_pct": 50, "power_on_kelvin": 2700})
    assert rig.sent[-1] == (GID, ("floor_lamp",), z2m_light.power_on("on", 50, 2700))
    assert rig.ctl.power_on_record(GID, "floor_lamp") == {"brightness_pct": 50, "kelvin": 2700}
    assert rig.ctl.power_on_record(GID, "play_left") == {"brightness_pct": None, "kelvin": None}
    rig.ctl.set_lights(GID, _t(rig), lights=("floor_lamp",),
                       settings={"power_on_behavior": "previous"})
    assert rig.sent[-1][2] == {"power_on_behavior": "previous"}
    assert rig.ctl.power_on_record(GID, "floor_lamp")["brightness_pct"] == 50


def test_settings_validated_before_anything_is_sent(rig):
    rig.turn_on()
    rig.sent.clear()
    for bad in ({"nope": 1}, {"effect_speed": 2}, {"gradient_scale": 0.3},
                {"power_on_kelvin": 50}, {"identify": False}, {"identify_effect": "x"}):
        with pytest.raises(ValueError):
            rig.ctl.set_lights(GID, _t(rig), color=RED, settings=bad)
    assert rig.sent == []
    assert rig.ctl.power_on_record(GID, "floor_lamp")["kelvin"] is None


def test_identify_and_effect_colour_and_gradient_settings(rig):
    rig.ctl.set_lights(GID, _t(rig), lights=("floor_lamp",), settings={
        "identify": True, "identify_effect": "okay", "effect_color": "#00ff00",
        "gradient_style": "mirrored", "gradient_scale": 1.5})
    assert [p for _g, _l, p in rig.sent] == [
        {"effect_color": "#00ff00", "gradient_style": "mirrored", "gradient_scale": 1.5},
        {"identify": "identify"}, {"effect": "okay"}]


# -- an effect started by set_lights ends when another path changes the look --

def _lamp_effect_then(rig):
    rig.turn_on()
    t = _t(rig)
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), effect="candle")
    rig.sent.clear()
    return t


def test_resume_after_lamp_effect_stops_it_then_ladder_white(rig):
    t = _lamp_effect_then(rig)
    rig.ctl.on_remote(GID, "resume", t)
    assert _to(rig, "floor_lamp")[0] == STOP
    assert len(rig.sent) == 2 and rig.sent[0][1] == ("floor_lamp",)
    assert rig.sent[1][1] is None and rig.sent[1][2]["state"] == "ON"
    assert rig.ctl.lamp_effect(GID, "floor_lamp") == "none"


def test_evening_turn_on_stops_a_lamp_effect(rig):
    rig.tick_at(rig.ev.on_at - timedelta(minutes=30))
    rig.ctl.set_lights(GID, rig.clock.now(), lights=("floor_lamp",), effect="candle")
    rig.sent.clear()
    rig.tick_at(rig.ev.on_at)
    assert rig.sent[0] == (GID, ("floor_lamp",), STOP)
    assert rig.ctl.lamp_effect(GID, "floor_lamp") == "none"


def test_remote_up_and_off_stop_a_lamp_effect_and_clear_gradient(rig):
    t = _lamp_effect_then(rig)
    rig.ctl.on_remote(GID, "up", t)
    assert rig.sent[0] == (GID, ("floor_lamp",), STOP)
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), gradient=(RED, BLUE))
    rig.sent.clear()
    rig.ctl.command(GID, t, state="off")
    assert rig.ctl.lamp_gradient(GID, "floor_lamp") is None
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), effect="candle")
    rig.sent.clear()
    rig.ctl.command(GID, t, state="off")
    assert rig.sent[0] == (GID, ("floor_lamp",), STOP)
    assert rig.ctl.lamp_effect(GID, "floor_lamp") == "none"


def test_start_pattern_stops_a_lamp_effect_and_clears_gradient(rig):
    t = _lamp_effect_then(rig)
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), gradient=(RED, BLUE))
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), effect="candle")
    rig.sent.clear()
    rig.ctl.start_pattern(GID, "aurora", t)
    assert rig.sent[0] == (GID, ("floor_lamp",), STOP)
    assert rig.ctl.lamp_effect(GID, "floor_lamp") == "none"
    assert rig.ctl.lamp_gradient(GID, "floor_lamp") is None


def test_ladder_white_clears_gradient_record(rig):
    rig.turn_on()
    t = _t(rig)
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), gradient=(RED, BLUE))
    rig.ctl.command(GID, t, position=0.5)
    assert rig.ctl.lamp_gradient(GID, "floor_lamp") is None


def test_state_on_carries_transition(rig):
    rig.ctl.set_lights(GID, _t(rig), lights=("floor_lamp",), state="on", transition_s=2)
    assert rig.sent[-1][2] == {"state": "ON", "transition": 2}
    rig.ctl.set_lights(GID, _t(rig), lights=("floor_lamp",), state="on")
    assert rig.sent[-1][2] == {"state": "ON"}


def test_settings_on_a_group_without_lights_list(tmp_path, store, clock):
    p = tmp_path / "c.yaml"
    p.write_text(LIGHTS_YAML.replace("    lights: [play_left, play_right, floor_lamp]\n", ""))
    r = Rig(load_config(p), store, clock)
    r.ctl.set_lights(GID, r.ev.on_at, settings={"power_on_behavior": "on"})

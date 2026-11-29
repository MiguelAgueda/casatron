"""The pattern dimmer: one brightness for whatever pattern plays."""
from datetime import timedelta

import pytest

from casatron import z2m_light
from casatron.config import load_config
from casatron.light_controller import RESUME_TRANSITION_S, STEP_TRANSITION_S
from casatron.patterns import FALLBACK_BRIGHTNESS_PCT, dimmed, get
from test_light_controller import GID, LIGHTS, Rig
from test_light_effects import CAPS_YAML, STOP


@pytest.fixture
def rig(tmp_path, store, clock):
    p = tmp_path / "config.yaml"
    p.write_text(CAPS_YAML)
    return Rig(load_config(p), store, clock)


def _start(rig, pattern_id):
    rig.turn_on()
    rig.sent.clear()
    t = rig.ev.on_at + timedelta(minutes=10)
    rig.clock.set(t)
    rig.ctl.start_pattern(GID, pattern_id, t)
    return t


def _frames(pattern_id, t, dim, transition_s):
    f = get(pattern_id).frame(t, 0, 3)
    pct = dimmed(f.brightness_pct, dim)
    return [
        (GID, ("play_left",), z2m_light.color(f.color, pct, transition_s)),
        (GID, ("play_right",), z2m_light.color(f.color, pct, transition_s)),
        (GID, ("floor_lamp",), z2m_light.gradient(f.gradient, pct, transition_s)),
    ]


def test_dimmed_scales_and_floors_at_one():
    assert dimmed(80, 100) == 80
    assert dimmed(80, 50) == 40
    assert dimmed(35, 1) == 1


def test_defaults_to_full(rig):
    assert rig.g.pattern_brightness_pct == 100


def test_dimming_a_scripted_pattern_resends_the_frame_quickly(rig):
    t = _start(rig, "party")
    rig.sent.clear()
    rig.ctl.set_pattern_brightness(GID, 40, t + timedelta(seconds=1))
    assert rig.sent == _frames("party", 1.0, 40, STEP_TRANSITION_S)
    assert rig.g.pattern == "party" and rig.g.manual_source == "pattern"
    assert rig.g.pattern_brightness_pct == 40


def test_later_frames_stay_dimmed(rig):
    t = _start(rig, "party")
    rig.ctl.set_pattern_brightness(GID, 40, t)
    rig.sent.clear()
    rig.tick_at(t + timedelta(seconds=2))
    assert rig.sent == _frames("party", 2.0, 40, get("party").interval)


def test_dimmer_carries_to_the_next_pattern(rig):
    t = _start(rig, "party")
    rig.ctl.set_pattern_brightness(GID, 30, t)
    rig.sent.clear()
    rig.ctl.start_pattern(GID, "ocean", t + timedelta(seconds=1))
    assert rig.sent == _frames("ocean", 0.0, 30, get("ocean").interval)


def test_set_with_no_pattern_only_stores_it(rig):
    rig.turn_on()
    rig.sent.clear()
    t = rig.ev.on_at + timedelta(minutes=5)
    rig.ctl.set_pattern_brightness(GID, 25, t)
    assert rig.sent == [] and rig.g.mode == "schedule"
    assert rig.g.pattern_brightness_pct == 25


def test_dimming_an_effect_sends_brightness_only(rig):
    t = _start(rig, "sparkle")
    rig.sent.clear()
    rig.ctl.set_pattern_brightness(GID, 50, t + timedelta(seconds=1))
    fb = get("sparkle").fallback
    assert rig.sent == [
        (GID, ("play_left",), z2m_light.color(fb, FALLBACK_BRIGHTNESS_PCT * 0.5, STEP_TRANSITION_S)),
        (GID, ("play_right",), z2m_light.color(fb, FALLBACK_BRIGHTNESS_PCT * 0.5, STEP_TRANSITION_S)),
        (GID, ("floor_lamp",), {"brightness": 127, "transition": STEP_TRANSITION_S}),
    ]
    assert rig.g.pattern == "sparkle"
    # A brightness-only message carries no on/off; the lights still count as on.
    assert all(rig.ctl.lights_on(GID).values())


def test_effect_started_dimmed_sends_brightness_after_the_effect(rig):
    # Starting an effect resets brightness, so the dimmer's brightness goes
    # out on its own, EFFECT_BRIGHTNESS_AFTER_S later (measured 2026-11-28).
    rig.ctl.set_pattern_brightness(GID, 50, rig.ev.on_at - timedelta(hours=1))
    t = _start(rig, "sparkle")
    fb = get("sparkle").fallback
    assert rig.sent[2] == (GID, ("floor_lamp",), {"state": "ON", "effect": "sparkle"})
    assert rig.sent[0] == (GID, ("play_left",),
                           z2m_light.color(fb, FALLBACK_BRIGHTNESS_PCT * 0.5, RESUME_TRANSITION_S))
    rig.sent.clear()
    rig.tick_at(t + timedelta(seconds=0.5))
    assert rig.sent == []
    rig.tick_at(t + timedelta(seconds=z2m_light.EFFECT_BRIGHTNESS_AFTER_S))
    assert rig.sent == [(GID, ("floor_lamp",),
                         {"brightness": 127, "transition": STEP_TRANSITION_S})]
    rig.sent.clear()
    rig.tick_at(t + timedelta(seconds=5))
    assert rig.sent == []


def test_dimmer_moved_before_the_follow_up_wins(rig):
    rig.ctl.set_pattern_brightness(GID, 50, rig.ev.on_at - timedelta(hours=1))
    t = _start(rig, "sparkle")
    rig.ctl.set_pattern_brightness(GID, 20, t + timedelta(seconds=0.3))
    rig.sent.clear()
    rig.tick_at(t + timedelta(seconds=3))
    lamp = [pl for _, lights, pl in rig.sent if lights == ("floor_lamp",)]
    assert {"brightness": 127, "transition": STEP_TRANSITION_S} not in lamp


def test_follow_up_skips_a_light_turned_off(rig):
    rig.ctl.set_pattern_brightness(GID, 50, rig.ev.on_at - timedelta(hours=1))
    t = _start(rig, "sparkle")
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), state="off")
    rig.sent.clear()
    rig.tick_at(t + timedelta(seconds=3))
    assert not [pl for _, lights, pl in rig.sent
                if lights == ("floor_lamp",) and "brightness" in pl]


def test_effect_at_full_dimmer_is_unchanged(rig):
    _start(rig, "fire")
    assert rig.sent == [(GID, (n,), {"state": "ON", "effect": "fireplace"}) for n in LIGHTS]


def test_dimming_skips_lights_that_are_off(rig):
    t = _start(rig, "fire")
    rig.ctl.on_light_state(GID, "play_left", False, t + timedelta(seconds=1))
    rig.tick_at(t + timedelta(seconds=2))
    rig.sent.clear()
    rig.ctl.set_pattern_brightness(GID, 50, t + timedelta(seconds=3))
    assert [lights for _, lights, _ in rig.sent] == [("play_right",), ("floor_lamp",)]
    assert STOP not in [p for _, _, p in rig.sent]


@pytest.mark.parametrize("bad", [0, 101, True, 50.5, "50", None])
def test_rejects_bad_values(rig, bad):
    with pytest.raises(ValueError):
        rig.ctl.set_pattern_brightness(GID, bad, rig.ev.on_at)

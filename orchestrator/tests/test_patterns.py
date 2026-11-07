import re

import pytest

from casatron.color import Color
from casatron.patterns import (HUE_EFFECTS, Frame, Pattern, all_patterns, effect_pattern,
                               get)

SCRIPTED = [p for p in all_patterns() if p.kind == "scripted"]
EFFECTS = [p for p in all_patterns() if p.kind == "effect"]


def test_starting_set_registered_in_order():
    assert [p.id for p in all_patterns()] == [
        "candle", "fire", "colorloop", "sparkle", "opal", "glisten", "underwater",
        "cosmos", "sunbeam", "enchant",
        "aurora", "sunset", "ocean", "holiday", "party"]


def test_candle_and_fire_are_hue_effects_keeping_their_ids():
    assert get("candle").effect == "candle" and get("fire").effect == "fireplace"


def test_every_hue_effect_has_a_pattern():
    assert sorted(p.effect for p in EFFECTS) == sorted(HUE_EFFECTS)


def test_interval_floor():
    assert all(p.interval >= 2.0 for p in all_patterns())
    fast = Pattern("x", "X", "", "", ("#ffffff",) * 3, 0.1, lambda t, i, n: Frame(Color(kelvin=2700), 50))
    assert fast.interval == 2.0


@pytest.mark.parametrize("p", all_patterns(), ids=lambda p: p.id)
def test_palettes_valid(p):
    assert 3 <= len(p.palette) <= 5 and all(re.fullmatch(r"#[0-9a-f]{6}", c) for c in p.palette)


@pytest.mark.parametrize("p", SCRIPTED, ids=lambda p: p.id)
def test_frames_valid_everywhere(p):
    for n in (1, 2, 3):
        for i in range(n):
            for t in [x * 0.7 for x in range(0, 600)]:
                f = p.frame(t, i, n)
                assert isinstance(f.color, Color) and 1 <= f.brightness_pct <= 100
                assert 2 <= len(f.gradient) <= 9 and all(isinstance(c, Color) for c in f.gradient)


@pytest.mark.parametrize("p", SCRIPTED, ids=lambda p: p.id)
def test_frames_deterministic(p):
    assert p.frame(12.3, 1, 3) == p.frame(12.3, 1, 3)


@pytest.mark.parametrize("p", SCRIPTED, ids=lambda p: p.id)
def test_builtin_patterns_keep_every_light_in_sync(p):
    for t in (0.0, 4.0, 37.5, 99.9):
        assert len({p.frame(t, i, 3) for i in range(3)}) == 1


def test_party_rainbow_along_the_lamp():
    f = get("party").frame(4.0, 0, 3)
    assert len(set(f.gradient)) == len(f.gradient)


def test_holiday_lamp_stripes_are_opposite():
    f = get("holiday").frame(2.5, 0, 3)  # v = 1: all green, stripes alternate
    assert f.gradient[0] != f.gradient[1] and f.gradient[0] == f.gradient[2]


def test_effect_patterns_have_no_frame_and_a_fallback():
    for p in EFFECTS:
        assert p.frame is None and p.effect in HUE_EFFECTS and isinstance(p.fallback, Color)
        assert p.interval == 2.0


def test_pattern_needs_exactly_one_of_frame_or_effect():
    with pytest.raises(ValueError, match="exactly one"):
        Pattern("x", "X", "", "", ("#ffffff",), 2.0, None)
    with pytest.raises(ValueError, match="exactly one"):
        Pattern("x", "X", "", "", ("#ffffff",), 2.0, lambda t, i, n: None, effect="candle",
                fallback=Color(kelvin=2000))


def test_unknown_effect_rejected():
    with pytest.raises(ValueError, match="unknown Hue effect"):
        effect_pattern("x", "X", "", "sunrise", ("#ffffff",), "#ffffff")


def test_get_unknown_raises():
    with pytest.raises(KeyError):
        get("nope")


def test_register_duplicate_id_raises():
    from casatron.patterns import _REGISTRY, register
    before = dict(_REGISTRY)
    dup = Pattern("aurora", "Other", "", "", ("#ffffff",) * 3, 2.0,
                  lambda t, i, n: Frame(Color(kelvin=2700), 50))
    with pytest.raises(ValueError, match="aurora"):
        register(dup)
    assert _REGISTRY == before and get("aurora").name == "Aurora"

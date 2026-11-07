import re

import pytest

from casatron.color import Color
from casatron.patterns import Frame, Pattern, all_patterns, get


def test_starting_set_registered_in_order():
    assert [p.id for p in all_patterns()] == ["aurora", "sunset", "ocean", "candle", "fire", "holiday", "party"]


def test_interval_floor():
    assert all(p.interval >= 2.0 for p in all_patterns())
    fast = Pattern("x", "X", "", "", ("#ffffff",) * 3, 0.1, lambda t, i, n: Frame(Color(kelvin=2700), 50))
    assert fast.interval == 2.0


@pytest.mark.parametrize("p", all_patterns(), ids=lambda p: p.id)
def test_frames_valid_everywhere(p):
    assert 3 <= len(p.palette) <= 5 and all(re.fullmatch(r"#[0-9a-f]{6}", c) for c in p.palette)
    for n in (1, 2, 3):
        for i in range(n):
            for t in [x * 0.7 for x in range(0, 600)]:
                f = p.frame(t, i, n)
                assert isinstance(f.color, Color) and 1 <= f.brightness_pct <= 100


@pytest.mark.parametrize("p", all_patterns(), ids=lambda p: p.id)
def test_frames_deterministic(p):
    assert p.frame(12.3, 1, 3) == p.frame(12.3, 1, 3)


def test_party_lights_120_apart():
    p = get("party")
    assert len({p.frame(4.0, i, 3).color for i in range(3)}) == 3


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

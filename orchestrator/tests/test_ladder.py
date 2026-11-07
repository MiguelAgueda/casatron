import pytest

from casatron.config import LadderConfig, LadderEnd
from casatron.ladder import (PRESS_STEPS, LadderPoint, brightness_pct_of, glide_shape, kelvin_of,
                             on_payload, point_at, step_down, step_position, step_up)

L = LadderConfig(LadderEnd(100, 4000), LadderEnd(25, 2200))


def test_endpoints():
    assert point_at(L, 1.0) == LadderPoint(254, 250)
    assert point_at(L, 0.0) == LadderPoint(64, 455)


def test_midpoint_interpolates_in_mireds():
    assert point_at(L, 0.5) == LadderPoint(159, 352)   # (250+454.545)/2, 62.5% of 254


def test_clamps():
    assert point_at(L, 1.7) == point_at(L, 1.0) and point_at(L, -3) == point_at(L, 0.0)


def test_steps():
    assert step_position(1, 10) == 0.0 and step_position(10, 10) == 1.0
    assert step_up(0.5, 10) == pytest.approx(5/9) and step_down(0.5, 10) == pytest.approx(4/9)
    assert step_up(1.0, 10) == 1.0 and step_down(0.0, 10) == 0.0
    assert step_up(4/9, 10) == pytest.approx(5/9)      # on a step: moves a full step


def test_a_press_moves_a_tenth_of_the_range():
    assert step_up(0.0, PRESS_STEPS) == pytest.approx(0.1)
    assert step_up(0.55, PRESS_STEPS) == pytest.approx(0.6)   # off-grid: next grid point
    assert step_down(0.55, PRESS_STEPS) == pytest.approx(0.5)
    assert step_up(1.0, PRESS_STEPS) == 1.0 and step_down(0.0, PRESS_STEPS) == 0.0


def test_on_payload_shape():
    p = on_payload(L, 0.3, 120)
    assert set(p) == {"state", "brightness", "color_temp", "transition"}
    assert p["state"] == "ON" and p["transition"] == 120


def test_brightness_never_zero():
    assert point_at(LadderConfig(LadderEnd(0, 4000), LadderEnd(0, 2200)), 0).brightness == 1


def test_unit_conversions():
    assert kelvin_of(250) == 4000 and kelvin_of(455) == 2198
    assert brightness_pct_of(254) == 100


def test_linear_glide_shape_is_identity():
    f = glide_shape(L, "linear")
    assert [f(p) for p in (0.0, 0.3, 1.0)] == [0.0, 0.3, 1.0]


def _pct(ladder, p):
    b, s = ladder.bright.brightness_pct, ladder.soft.brightness_pct
    return s + (b - s) * p


def test_even_glide_shape_is_even_in_perceived_brightness():
    """Perceived brightness ~ cube root of light: halfway through the glide the
    cube root of the brightness is halfway between the ends' cube roots."""
    lad = LadderConfig(LadderEnd(100, 4000), LadderEnd(10, 2200))
    f = glide_shape(lad, "even")
    assert f(1.0) == pytest.approx(1.0) and f(0.0) == pytest.approx(0.0)
    mid = (100 ** (1 / 3) + 10 ** (1 / 3)) / 2
    assert _pct(lad, f(0.5)) ** (1 / 3) == pytest.approx(mid)
    assert f(0.5) == pytest.approx(0.3249, abs=1e-4)   # 39% brightness, vs 55% linear


def test_even_glide_shape_is_monotonic_and_below_linear():
    f = glide_shape(L, "even")
    vals = [f(i / 100) for i in range(101)]
    assert vals == sorted(vals)
    assert all(f(p) <= p + 1e-12 for p in (0.1, 0.5, 0.9))


def test_even_glide_shape_with_equal_brightness_ends_is_linear():
    f = glide_shape(LadderConfig(LadderEnd(50, 4000), LadderEnd(50, 2200)), "even")
    assert f(0.25) == pytest.approx(0.25)


def test_glide_shape_clamps():
    f = glide_shape(L, "even")
    assert f(1.5) == pytest.approx(1.0) and f(-0.5) == pytest.approx(0.0)

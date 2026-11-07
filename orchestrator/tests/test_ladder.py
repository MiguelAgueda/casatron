import pytest

from casatron.config import LadderConfig, LadderEnd
from casatron.ladder import (PRESS_STEPS, LadderPoint, brightness_pct_of, kelvin_of,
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

"""Pure ladder math: white-to-orange positions and the only Z2M light payloads."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .config import LadderConfig

OFF_PAYLOAD: dict = {"state": "OFF"}


@dataclass(frozen=True)
class LadderPoint:
    brightness: int   # Z2M units, 1-254
    color_temp: int   # mireds


def _round(x: float) -> int:
    return int(x + 0.5)


def kelvin_of(color_temp: int) -> int:
    return _round(1e6 / color_temp)


def brightness_pct_of(brightness: int) -> float:
    return brightness * 100 / 254


def point_at(ladder: LadderConfig, p: float) -> LadderPoint:
    p = min(1.0, max(0.0, p))
    b, s = ladder.bright, ladder.soft
    pct = s.brightness_pct + (b.brightness_pct - s.brightness_pct) * p
    mired = 1e6 / s.kelvin + (1e6 / b.kelvin - 1e6 / s.kelvin) * p
    return LadderPoint(max(1, _round(pct * 254 / 100)), _round(mired))



def glide_shape(ladder: LadderConfig, curve: str) -> Callable[[float], float]:
    """The schedule's glide curve: maps the linear position (1 at turn-on, 0 at
    the end) to the ladder position sent. Only the evening glide is shaped; the
    slider and +/- presses stay linear on the ladder.

    "even": perceived brightness goes roughly as the cube root of light, so the
    brightness's cube root falls in a straight line. Colour rides the same
    position, so it warms on the same curve."""
    b, s = float(ladder.bright.brightness_pct), float(ladder.soft.brightness_pct)
    if curve != "even" or b <= s:
        return lambda p: min(1.0, max(0.0, p))
    cb, cs = b ** (1 / 3), s ** (1 / 3)

    def even(p: float) -> float:
        p = min(1.0, max(0.0, p))
        return ((cs + (cb - cs) * p) ** 3 - s) / (b - s)
    return even


# Remote and app +/- presses move between the grid points 0, 0.1 ... 1.0:
# each press is a tenth of the way between the soft and bright ends.
PRESS_STEPS = 11


def step_position(step: int, steps: int) -> float:
    return (step - 1) / (steps - 1)


def step_up(p: float, steps: int) -> float:
    for s in range(1, steps + 1):
        pos = step_position(s, steps)
        if pos > p + 1e-6:
            return pos
    return 1.0


def step_down(p: float, steps: int) -> float:
    for s in range(steps, 0, -1):
        pos = step_position(s, steps)
        if pos < p - 1e-6:
            return pos
    return 0.0


def on_payload(ladder: LadderConfig, p: float, transition_s: float) -> dict:
    pt = point_at(ladder, p)
    return {
        "state": "ON",
        "brightness": pt.brightness,
        "color_temp": pt.color_temp,
        "transition": transition_s,
    }

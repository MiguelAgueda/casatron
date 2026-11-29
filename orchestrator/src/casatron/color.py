"""Light colors: the Color value type and display colors for reported state.

Light commands are built from these in z2m_light.py, never here.
"""
from __future__ import annotations

import colorsys
import math
import re
from dataclasses import dataclass

from .ladder import kelvin_of

_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def _round(x: float) -> int:
    return int(x + 0.5)


@dataclass(frozen=True)
class Color:
    rgb: tuple[int, int, int] | None = None
    kelvin: int | None = None

    def __post_init__(self) -> None:
        if (self.rgb is None) == (self.kelvin is None):
            raise ValueError("Color needs exactly one of rgb or kelvin")
        if self.rgb is not None and (
            len(self.rgb) != 3 or any(not 0 <= c <= 255 for c in self.rgb)
        ):
            raise ValueError(f"bad rgb: {self.rgb!r}")
        if self.kelvin is not None and (
            isinstance(self.kelvin, bool) or not isinstance(self.kelvin, (int, float))
            or self.kelvin <= 0
        ):
            raise ValueError(f"kelvin must be positive, got {self.kelvin!r}")

    @classmethod
    def from_hex(cls, s: str) -> "Color":
        if not isinstance(s, str) or not _HEX_RE.match(s):
            raise ValueError(f"expected #rrggbb, got {s!r}")
        return cls(rgb=(int(s[1:3], 16), int(s[3:5], 16), int(s[5:7], 16)))

    @property
    def hex(self) -> str:
        if self.rgb is not None:
            return "#%02x%02x%02x" % self.rgb
        return _kelvin_to_hex(self.kelvin)


def _kelvin_to_hex(kelvin: int) -> str:
    """Approximate display color of a white (Tanner Helland's fit)."""
    t = min(max(kelvin, 1000), 40000) / 100
    if t <= 66:
        r = 255.0
        g = 99.4708025861 * math.log(t) - 161.1195681661
    else:
        r = 329.698727446 * (t - 60) ** -0.1332047592
        g = 288.1221695283 * (t - 60) ** -0.0755148492
    if t >= 66:
        b = 255.0
    elif t <= 19:
        b = 0.0
    else:
        b = 138.5177312231 * math.log(t - 10) - 305.0447927307
    c = [min(255, max(0, _round(v))) for v in (r, g, b)]
    return "#%02x%02x%02x" % tuple(c)


def _xy_to_hex(x: float, y: float) -> str | None:
    if y <= 0:
        return None
    X, Y, Z = x / y, 1.0, (1 - x - y) / y
    r = 3.2406 * X - 1.5372 * Y - 0.4986 * Z
    g = -0.9689 * X + 1.8758 * Y + 0.0415 * Z
    b = 0.0557 * X - 0.2040 * Y + 1.0570 * Z
    lin = [max(0.0, c) for c in (r, g, b)]
    m = max(lin)
    if m <= 0:
        return None
    lin = [c / m for c in lin]
    out = []
    for c in lin:
        v = 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055
        out.append(min(255, max(0, _round(v * 255))))
    return "#%02x%02x%02x" % tuple(out)


def _hs_to_hex(c: dict) -> str:
    r, g, b = colorsys.hsv_to_rgb(c["hue"] % 360 / 360, c["saturation"] / 100, 1.0)
    return "#%02x%02x%02x" % (_round(r * 255), _round(g * 255), _round(b * 255))


def display_of(state: dict) -> tuple[str | None, int | None]:
    """(hex, kelvin) for a Z2M per-light state; at most one is non-None.

    Chosen by color_mode: "color_temp" gives kelvin only (a color left over
    from before is stale); "hs" and "xy" use that form, else the other one.
    No color_mode: hue/saturation, else xy.
    """
    mode = state.get("color_mode")
    if mode == "color_temp":
        ct = state.get("color_temp")
        return (None, kelvin_of(ct)) if ct else (None, None)
    c = state.get("color")
    if not isinstance(c, dict):
        return None, None
    has_hs = "hue" in c and "saturation" in c
    has_xy = "x" in c and "y" in c
    if has_xy and (mode == "xy" or not has_hs):
        return _xy_to_hex(c["x"], c["y"]), None
    if has_hs:
        return _hs_to_hex(c), None
    return None, None

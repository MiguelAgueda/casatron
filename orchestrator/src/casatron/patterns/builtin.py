"""The starting set: Hue built-in effects, then the scripted patterns.

Scripted patterns here keep every light in sync: the frame depends only on
t, never on the light's index. A gradient light (the floor lamp) shows the
pattern spread along its length (`_spread`); the other lights show the
middle of that spread.

Each light fades to the next frame over the pattern's interval (Zigbee
transition == interval), so fast flicker reads as gentle breathing; the
rates and swings here are tuned for that.
"""
from __future__ import annotations

import colorsys
import math
from typing import Callable

from ..color import Color
from . import Frame, Pattern, effect_pattern, register

GRADIENT_POINTS = 5


def _noise(x: float) -> float:
    """Smooth pseudo-random in 0..1, deterministic in x."""
    return (math.sin(x) + math.sin(x * 2.3 + 1.7) + math.sin(x * 4.1 + 0.3)) / 6 + 0.5


def _hsl(h: float, s: float, l: float) -> Color:
    r, g, b = colorsys.hls_to_rgb((h % 360) / 360, l / 100, s / 100)
    return Color(rgb=(round(r * 255), round(g * 255), round(b * 255)))


def _mix(a: tuple[int, int, int], b: tuple[int, int, int], v: float) -> Color:
    return Color(rgb=tuple(round(x + (y - x) * v) for x, y in zip(a, b)))


def _pct(x: float) -> float:
    return min(100.0, max(1.0, x))


def _spread(color_at: Callable[[float], Color], brightness_pct: float) -> Frame:
    """color_at(x) for x in 0..1 along the lamp; the middle for single-color lights."""
    xs = [k / (GRADIENT_POINTS - 1) for k in range(GRADIENT_POINTS)]
    return Frame(color_at(0.5), _pct(brightness_pct), tuple(color_at(x) for x in xs))


def _aurora(t: float, i: int, n: int) -> Frame:
    return _spread(lambda x: _hsl(165 + 85 * math.sin(t * 0.2 + x * 2.4), 85, 52),
                   100 * (0.55 + 0.35 * _noise(t * 0.3)))


def _sunset(t: float, i: int, n: int) -> Frame:
    # 3 minute loop; the lamp shows a band of the dusk range around "now"
    p = (math.sin(2 * math.pi * t / 180) + 1) / 2
    return _spread(lambda x: _hsl(35 - 110 * min(1.0, max(0.0, p + (x - 0.5) * 0.5)), 95, 55),
                   75)


def _ocean(t: float, i: int, n: int) -> Frame:
    # 20 s loop; the wave travels along the lamp, the bars rise and fall together
    def v(x: float) -> float:
        return (math.sin(2 * math.pi * t / 20 - x * 5.0) + 1) / 2
    return _spread(lambda x: _hsl(195 + 30 * v(x), 90, 30 + 28 * v(x)),
                   100 * (0.35 + 0.65 * v(0.5)))


_RED, _GREEN = (255, 40, 40), (30, 210, 80)


def _holiday(t: float, i: int, n: int) -> Frame:
    # 10 s loop; every light crosses red <-> green together, the lamp in stripes
    v = (math.sin(2 * math.pi * t / 10) + 1) / 2
    stripes = tuple(_mix(_RED, _GREEN, v if k % 2 == 0 else 1 - v)
                    for k in range(GRADIENT_POINTS))
    return Frame(_mix(_RED, _GREEN, v), 80, stripes)


def _party(t: float, i: int, n: int) -> Frame:
    # 8 s hue loop; the lamp shows a moving rainbow, the bars share one hue
    return _spread(lambda x: _hsl(t * 45 + (x - 0.5) * 240, 100, 55), 100)


# Hue built-in effects. The fallback is what a light that cannot run the
# effect holds (config `effects:` says which lights can).
for _p in (
    effect_pattern("candle", "Candlelight", "Warm, gentle flicker", "candle",
                   ("#ff933c", "#e07a2c", "#ffb064"), "#ff933c"),
    effect_pattern("fire", "Fireplace", "Flickering flames", "fireplace",
                   ("#f50a00", "#ff3a00", "#ff6a00", "#ff9a10"), "#ff4a00"),
    effect_pattern("colorloop", "Color loop", "Slowly through every color", "colorloop",
                   ("#ff3b3b", "#ffd23b", "#3bff6a", "#3b8bff", "#c03bff"), "#c03bff"),
    effect_pattern("sparkle", "Sparkle", "Twinkling points of light", "sparkle",
                   ("#fff4d6", "#ffd88a", "#ffffff"), "#ffe2a8"),
    effect_pattern("opal", "Opal", "Soft, milky colors drifting", "opal",
                   ("#f3d6ff", "#c9e7ff", "#ffe1ec"), "#e8dcff"),
    effect_pattern("glisten", "Glisten", "Shimmer, like light on water", "glisten",
                   ("#ffe9a8", "#ffd36b", "#fff3d1"), "#ffdf8a"),
    effect_pattern("underwater", "Underwater", "Rippling blues and aquas", "underwater",
                   ("#0a4a80", "#18a6d8", "#3fd0e8"), "#1e88c8"),
    effect_pattern("cosmos", "Cosmos", "Deep blues and purples", "cosmos",
                   ("#1b1464", "#4b2a9a", "#8a40d0"), "#4b2a9a"),
    effect_pattern("sunbeam", "Sunbeam", "Warm, bright, slowly shifting", "sunbeam",
                   ("#ffd27a", "#ffb347", "#fff0c2"), "#ffc864"),
    effect_pattern("enchant", "Enchant", "Soft, dreamy color shifts", "enchant",
                   ("#ff8ad8", "#b48cff", "#7fd6ff"), "#c49cff"),
):
    register(_p)

register(Pattern("aurora", "Aurora", "Greens and violets drifting", "slow drift",
                 ("#1ee0a0", "#2fd06a", "#6a5cf0", "#a040d8"), 6.0, _aurora))
register(Pattern("sunset", "Sunset", "Amber to pink to violet", "3 min loop",
                 ("#ffa826", "#ff6a5a", "#ee3f9a", "#8a40d0"), 8.0, _sunset))
register(Pattern("ocean", "Ocean", "Blue waves rolling along", "20 s loop",
                 ("#0a4a80", "#0e7ab8", "#18a6d8", "#3fd0e8"), 3.0, _ocean))
register(Pattern("holiday", "Holiday", "Red and green trading places", "10 s loop",
                 ("#ff2828", "#a8742e", "#1ed250"), 2.5, _holiday))
register(Pattern("party", "Party", "Color chase", "8 s loop",
                 ("#ff3b3b", "#ffd23b", "#3bff6a", "#3b8bff", "#c03bff"), 2.0, _party))

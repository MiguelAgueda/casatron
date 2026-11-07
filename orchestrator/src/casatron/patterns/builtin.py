"""The seven starting patterns.

Each light fades to the next frame over the pattern's interval (Zigbee
transition == interval), so fast flicker reads as gentle breathing; the
rates and swings here are tuned for that.
"""
from __future__ import annotations

import colorsys
import math

from ..color import Color
from . import Frame, Pattern, register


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


def _aurora(t: float, i: int, n: int) -> Frame:
    return Frame(_hsl(165 + 85 * math.sin(t * 0.2 + i * 2.1), 85, 52),
                 _pct(100 * (0.55 + 0.35 * _noise(t * 0.3 + i * 3))))


def _sunset(t: float, i: int, n: int) -> Frame:
    # 3 minute loop, lights offset a little so they are not identical
    p = (math.sin(2 * math.pi * t / 180 + i * 0.9) + 1) / 2
    return Frame(_hsl(35 - 110 * p, 95, 55), 75)


def _ocean(t: float, i: int, n: int) -> Frame:
    # 20 s loop, wave travels across the lights
    v = (math.sin(2 * math.pi * t / 20 - i * 1.3) + 1) / 2
    return Frame(_hsl(195 + 30 * v, 90, 30 + 28 * v), _pct(100 * (0.35 + 0.65 * v)))


def _candle(t: float, i: int, n: int) -> Frame:
    k = _noise(t * 0.8 + i * 11)
    return Frame(Color(rgb=(255, 147, 60)), _pct(100 * (0.5 + 0.3 * k)))


def _fire(t: float, i: int, n: int) -> Frame:
    k = _noise(t * 0.7 + i * 7)
    return Frame(_hsl(4 + 30 * k, 100, 48), _pct(100 * (0.5 + 0.45 * k)))


def _holiday(t: float, i: int, n: int) -> Frame:
    # 10 s loop, red and green trade places between neighbours
    v = (math.sin(2 * math.pi * t / 10 + i * math.pi) + 1) / 2
    return Frame(_mix((255, 40, 40), (30, 210, 80), v), 80)


def _party(t: float, i: int, n: int) -> Frame:
    # 8 s hue loop, lights 120 degrees apart
    return Frame(_hsl(t * 45 + i * 120, 100, 55), 100)


register(Pattern("aurora", "Aurora", "Greens and violets drifting", "slow drift",
                 ("#1ee0a0", "#2fd06a", "#6a5cf0", "#a040d8"), 6.0, _aurora))
register(Pattern("sunset", "Sunset", "Amber to pink to violet", "3 min loop",
                 ("#ffa826", "#ff6a5a", "#ee3f9a", "#8a40d0"), 8.0, _sunset))
register(Pattern("ocean", "Ocean", "Blue waves, left to right", "20 s loop",
                 ("#0a4a80", "#0e7ab8", "#18a6d8", "#3fd0e8"), 3.0, _ocean))
register(Pattern("candle", "Candlelight", "Warm, gentle flicker", "random",
                 ("#ff933c", "#e07a2c", "#ffb064"), 2.0, _candle))
register(Pattern("fire", "Fireplace", "Reds and oranges, crackling", "random",
                 ("#f50a00", "#ff3a00", "#ff6a00", "#ff9a10"), 2.0, _fire))
register(Pattern("holiday", "Holiday", "Red and green trading places", "10 s loop",
                 ("#ff2828", "#a8742e", "#1ed250"), 2.5, _holiday))
register(Pattern("party", "Party", "Color chase", "8 s loop",
                 ("#ff3b3b", "#ffd23b", "#3bff6a", "#3b8bff", "#c03bff"), 2.0, _party))

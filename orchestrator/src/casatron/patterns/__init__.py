"""Named light patterns: scripted frame functions or Hue built-in effects.

A scripted pattern's frame function takes (t, i, n): seconds since the
pattern started, the light's index among lights that are on, and their
count. An effect pattern names a Hue built-in effect instead; the lights
animate it themselves and the Pi only starts and stops it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from ..color import Color

MIN_INTERVAL_S = 2.0
# How often an effect pattern looks for lights that came on (no frames).
EFFECT_INTERVAL_S = 2.0
GRADIENT_MAX = 9  # Z2M's gradient list length_max

# Hue built-in effects that loop until stopped (Z2M `effect` values). Hue's
# sunrise and sunset run once and end on their own, so they are not here.
HUE_EFFECTS = ("candle", "fireplace", "colorloop", "sparkle", "opal", "glisten",
               "underwater", "cosmos", "sunbeam", "enchant")


@dataclass(frozen=True)
class Frame:
    color: Color
    brightness_pct: float
    # Colors along a gradient light, start to end (2..9); empty means the
    # whole light shows `color`. Lights that are not gradient lights always
    # get `color`.
    gradient: tuple[Color, ...] = ()


@dataclass(frozen=True)
class Pattern:
    id: str
    name: str
    description: str
    loop_text: str
    palette: tuple[str, ...]  # static UI preview only
    interval_s: float
    frame: Callable[[float, int, int], Frame] | None
    # A Hue built-in effect (one of HUE_EFFECTS) instead of frames, and the
    # color a light that cannot run it holds meanwhile.
    effect: str | None = None
    fallback: Color | None = None

    def __post_init__(self) -> None:
        if (self.frame is None) == (self.effect is None):
            raise ValueError(f"pattern {self.id!r} needs exactly one of frame or effect")
        if self.effect is not None:
            if self.effect not in HUE_EFFECTS:
                raise ValueError(f"pattern {self.id!r}: unknown Hue effect {self.effect!r}")
            if self.fallback is None:
                raise ValueError(f"effect pattern {self.id!r} needs a fallback color")

    @property
    def kind(self) -> str:
        return "effect" if self.effect is not None else "scripted"

    @property
    def interval(self) -> float:
        if self.effect is not None:
            return EFFECT_INTERVAL_S
        return max(MIN_INTERVAL_S, self.interval_s)


FALLBACK_BRIGHTNESS_PCT = 60


def dimmed(brightness_pct: float, dimmer_pct: int) -> float:
    """A pattern brightness under the group's pattern dimmer (1..100); never below 1."""
    return max(1.0, brightness_pct * dimmer_pct / 100)


def effect_pattern(id: str, name: str, description: str, effect: str,
                   palette: tuple[str, ...], fallback: str) -> Pattern:
    return Pattern(id, name, description, "Hue effect", palette, EFFECT_INTERVAL_S, None,
                   effect=effect, fallback=Color.from_hex(fallback))


_REGISTRY: dict[str, Pattern] = {}


def register(p: Pattern) -> Pattern:
    """Add a pattern; ValueError if its id is already taken."""
    if p.id in _REGISTRY:
        raise ValueError(f"pattern id {p.id!r} is already registered")
    _REGISTRY[p.id] = p
    return p


def get(pattern_id: str) -> Pattern:
    return _REGISTRY[pattern_id]


def all_patterns() -> list[Pattern]:
    return list(_REGISTRY.values())


from . import builtin  # noqa: E402,F401  (registers the starting set)

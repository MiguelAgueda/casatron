"""Named scripted light patterns: pure frame functions plus a registry.

A frame function takes (t, i, n): seconds since the pattern started, the
light's index among lights that are on, and their count.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from ..color import Color

MIN_INTERVAL_S = 2.0


@dataclass(frozen=True)
class Frame:
    color: Color
    brightness_pct: float


@dataclass(frozen=True)
class Pattern:
    id: str
    name: str
    description: str
    loop_text: str
    palette: tuple[str, ...]  # static UI preview only
    interval_s: float
    frame: Callable[[float, int, int], Frame]

    @property
    def interval(self) -> float:
        return max(MIN_INTERVAL_S, self.interval_s)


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

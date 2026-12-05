"""The only place that writes a Zigbee2MQTT light command.

Every controller (living-room groups, motion lights, anything later) builds
its light payloads here, so a fact learned about the lights is learned once.
tests/test_z2m_light.py has a guard that fails if another module writes
these keys itself.

What is known about Z2M 2.14.3 and the Hue lights, with its evidence:

- **Key order inside one message is Z2M's, not ours.** publish.ts:145-155
  re-sorts every /set message: for anything but OFF, `state` and
  `brightness` are handled first. Writing keys in a particular order changes
  nothing.
- **Starting a Hue effect resets the light's brightness** to the effect's
  own level, so a brightness in the same message is always lost, and so is
  one published straight after it. Measured on a Hue Flux strip:
  brightness sent 0 s after the effect was lost (1 of 1); sent 0.5-2.5 s
  after, it held (8 of 8). A Hue gradient floor lamp behaves the same. So the brightness is a separate step, EFFECT_BRIGHTNESS_AFTER_S
  later.
- **A brightness-only message keeps a running effect** (measured on a
  floor lamp and a light strip).
- **`stop_hue_effect` ends an effect**; a plain look after an effect is
  preceded by it.
- RGB colours go as {"color": {"hex": ...}}: zigbee-herdsman-converters
  (src/lib/color.ts, Color.fromConverterArg) handles a "hex" key.
"""
from __future__ import annotations

from collections.abc import Hashable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # no runtime import: color -> ladder -> z2m_light
    from .color import Color

HUE_MIRED_MIN = 153
HUE_MIRED_MAX = 500

# Delay between starting an effect and sending its brightness (see above).
EFFECT_BRIGHTNESS_AFTER_S = 1.0


@dataclass(frozen=True)
class Step:
    """One publish. `after_s` is how long after the first step it goes out."""
    payload: dict
    after_s: float = 0.0


def _round(x: float) -> int:
    return int(x + 0.5)


def to_brightness(pct: float) -> int:
    """Percent (0-100) to Z2M brightness (1-254); never 0, which is off."""
    return max(1, _round(pct * 254 / 100))


def to_mired(kelvin: float,
             mired_range: tuple[int, int] = (HUE_MIRED_MIN, HUE_MIRED_MAX)) -> int:
    """Kelvin to mireds, clamped to the light's own range."""
    lo, hi = mired_range
    return min(hi, max(lo, _round(1e6 / kelvin)))


def kelvin_bounds(mired_range: tuple[int, int] = (HUE_MIRED_MIN, HUE_MIRED_MAX)
                  ) -> tuple[int, int]:
    """The kelvin span a mired range covers, as (min_kelvin, max_kelvin);
    min kelvin comes from max mired."""
    lo, hi = mired_range
    return _round(1e6 / hi), _round(1e6 / lo)


# -- single messages ---------------------------------------------------------

def on(transition_s: float | None = None) -> dict:
    """On at whatever the light last showed."""
    p: dict = {"state": "ON"}
    if transition_s is not None:
        p["transition"] = transition_s
    return p


def off(transition_s: float | None = None) -> dict:
    p: dict = {"state": "OFF"}
    if transition_s is not None:
        p["transition"] = transition_s
    return p


def white(brightness: int, mired: int, transition_s: float) -> dict:
    """A white in raw Z2M units (the ladder's own grid)."""
    return {"state": "ON", "brightness": brightness, "color_temp": mired,
            "transition": transition_s}


def color(c: Color | None, brightness_pct: float | None, transition_s: float,
          mired_range: tuple[int, int] = (HUE_MIRED_MIN, HUE_MIRED_MAX)) -> dict:
    """On at a colour (rgb or kelvin) and/or brightness; None leaves it alone."""
    p: dict = {"state": "ON"}
    if c is not None:
        if c.rgb is not None:
            p["color"] = {"hex": c.hex}
        else:
            p["color_temp"] = to_mired(c.kelvin, mired_range)
    if brightness_pct is not None:
        p["brightness"] = to_brightness(brightness_pct)
    p["transition"] = transition_s
    return p


def gradient(colors: tuple[Color, ...], brightness_pct: float | None,
             transition_s: float,
             mired_range: tuple[int, int] = (HUE_MIRED_MIN, HUE_MIRED_MAX)) -> dict:
    """Several colours along a Hue gradient light, start to end. Z2M
    (philips.ts `gradient`) takes a list of hex strings and maps `transition`
    to the Philips fadeSpeed."""
    p: dict = {"state": "ON", "gradient": [c.hex for c in colors]}
    if brightness_pct is not None:
        p["brightness"] = to_brightness(brightness_pct)
    p["transition"] = transition_s
    return p


def effect_brightness(pct: float, transition_s: float) -> dict:
    """Brightness alone: no state or effect key, so a running effect keeps going."""
    return {"brightness": to_brightness(pct), "transition": transition_s}


def stop_effect() -> dict:
    return {"effect": "stop_hue_effect"}


POWER_ON_BEHAVIORS = ("off", "on", "toggle", "previous")
IDENTIFY_EFFECTS = ("blink", "breathe", "okay", "channel_change", "finish_effect",
                    "stop_effect")
GRADIENT_STYLES = ("linear", "scattered", "mirrored")


def power_on(behavior: str | None, brightness_pct: float | None = None,
             kelvin: int | None = None,
             mired_range: tuple[int, int] = (HUE_MIRED_MIN, HUE_MIRED_MAX)) -> dict:
    """What the light does when mains returns. A brightness or colour
    temperature uses the Hue-specific keys (always "on"), so a `behavior`
    given with them (e.g. "off") is dropped; otherwise the standard
    `power_on_behavior`. The colour temperature is clamped to the light's own
    `mired_range`: Z2M (zigbee-herdsman-converters dist/lib/philips.js,
    hue_power_on_error, ~line 975) writes it raw as a uint16 to attribute
    0x4010 with no clamp of its own, so the light's range is the only limit."""
    if brightness_pct is not None or kelvin is not None:
        p: dict = {"hue_power_on_behavior": "on"}
        if brightness_pct is not None:
            p["hue_power_on_brightness"] = to_brightness(brightness_pct)
        if kelvin is not None:
            p["hue_power_on_color_temperature"] = to_mired(kelvin, mired_range)
        return p
    if behavior not in POWER_ON_BEHAVIORS:
        raise ValueError(f"power_on behavior {behavior!r} not in {POWER_ON_BEHAVIORS}")
    return {"power_on_behavior": behavior}


def identify() -> dict:
    return {"identify": "identify"}


def identify_effect(name: str) -> dict:
    if name not in IDENTIFY_EFFECTS:
        raise ValueError(f"identify effect {name!r} not in {IDENTIFY_EFFECTS}")
    return {"effect": name}


def effect_speed(speed: float) -> dict:
    """Speed of the running Hue effect, 0..1. No `state` or `effect` key, so
    a running effect keeps going."""
    if not 0 <= speed <= 1:
        raise ValueError(f"effect speed {speed!r} outside 0..1")
    return {"effect_speed": round(speed, 2)}


def effect_color(c: Color) -> dict:
    return {"effect_color": c.hex}


def _eighths(name: str, v: float) -> float:
    if not 0 <= v <= 31 or (v * 8) != int(v * 8):
        raise ValueError(f"gradient {name} {v!r} must be 0..31 in steps of 0.125")
    return v


def gradient_settings(style: str | None = None, scale: float | None = None,
                      offset: float | None = None) -> dict:
    """Gradient-light settings; only the given keys go out."""
    p: dict = {}
    if style is not None:
        if style not in GRADIENT_STYLES:
            raise ValueError(f"gradient style {style!r} not in {GRADIENT_STYLES}")
        p["gradient_style"] = style
    if scale is not None:
        p["gradient_scale"] = _eighths("scale", scale)
    if offset is not None:
        p["gradient_offset"] = _eighths("offset", offset)
    return p


# -- sequences ---------------------------------------------------------------

def effect(name: str, brightness_pct: float | None, transition_s: float) -> list[Step]:
    """Start a Hue effect; then, if given, its brightness as a later step
    (the effect resets brightness when it starts)."""
    steps = [Step({"state": "ON", "effect": name})]
    if brightness_pct is not None:
        steps.append(Step(effect_brightness(brightness_pct, transition_s),
                          EFFECT_BRIGHTNESS_AFTER_S))
    return steps


def plain_after_effect(payload: dict) -> list[Step]:
    """A plain look on a light that may be running an effect: stop it first."""
    return [Step(stop_effect()), Step(payload)]


class FollowUps:
    """Delayed steps waiting to go out, one per target key (a light, or a
    controller's set of lights). The owning controller publishes them from its
    tick, and cancels a key's pending step whenever it publishes anything
    else to that key, so a stale follow-up never lands on a newer command."""

    def __init__(self) -> None:
        self._pending: dict[Hashable, tuple[datetime, dict]] = {}

    def cancel(self, key: Hashable) -> None:
        self._pending.pop(key, None)

    def add(self, key: Hashable, at: datetime, payload: dict) -> None:
        self._pending[key] = (at, payload)

    def pending(self, key: Hashable) -> dict | None:
        item = self._pending.get(key)
        return item[1] if item else None

    def due(self, now: datetime) -> list[tuple[Hashable, dict]]:
        """Remove and return the steps whose time has come."""
        out = [(k, p) for k, (at, p) in self._pending.items() if now >= at]
        for k, _ in out:
            del self._pending[k]
        return out


def send(steps: list[Step], key: Hashable, now: datetime, publish, follow: FollowUps) -> None:
    """Publish `steps` to `key`: the immediate ones now via `publish(payload)`,
    the delayed one into `follow`. Cancels whatever `key` had pending."""
    follow.cancel(key)
    for s in steps:
        if s.after_s <= 0:
            publish(s.payload)
        else:
            follow.add(key, now + timedelta(seconds=s.after_s), s.payload)

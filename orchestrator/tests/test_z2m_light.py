"""z2m_light: the one place light payloads are built.

Payload tests here are checked against FakeHueLight, a model of how Z2M
2.14.3 and the Hue lights were *observed* to behave, not against literals
written from the same belief as the code. Each rule names its evidence; add
a rule only once a real light (or Z2M's source) has confirmed it.

The guard test at the bottom fails if any other module builds a light
payload itself.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from casatron import z2m_light
from casatron.color import Color
from casatron.config import ConfigError, Look, MotionLightConfig, load_config
from casatron.motion import MotionController

T0 = datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc)
EFFECT_DEFAULT = 84   # the brightness candle reset a Hue Flux strip to


class FakeHueLight:
    """A Hue light behind Z2M, as observed."""

    # Brightness that arrives this soon after an effect started is lost to
    # the effect's reset (measured on a Hue Flux strip: lost at 0 s, kept at
    # 0.5 s and later).
    EFFECT_RESET_WINDOW_S = 0.5

    def __init__(self) -> None:
        self.on = False
        self.brightness = 254
        self.color: str | int | None = None    # hex, or mireds
        self.effect: str | None = None
        self.effect_speed: float | None = None
        self._effect_at: datetime | None = None

    def apply(self, payload: dict, at: datetime) -> None:
        # Z2M publish.ts:145-155: for anything but OFF, state and brightness
        # are handled first, whatever order the keys were written in.
        keys = sorted(payload, key=lambda k: 0 if k in ("state", "brightness") else 1)
        if payload.get("state") == "OFF":
            keys.reverse()
        for k in keys:
            v = payload[k]
            if k == "state":
                self.on = v == "ON"
            elif k == "brightness":
                if self.on is False and "state" not in payload:
                    self.on = True   # Z2M sends a brightness alone as moveToLevelWithOnOff
                self.brightness = v
            elif k == "color":
                self.color = v["hex"]
            elif k == "color_temp":
                self.color = v
            elif k == "effect_speed":
                self.effect_speed = v    # no state key: the effect keeps running
            elif k == "effect":
                if v == "stop_hue_effect":
                    self.effect = None
                else:
                    # Starting an effect resets brightness (philips.ts:544-547;
                    # seen on a strip and a gradient lamp).
                    self.effect = v
                    self.brightness = EFFECT_DEFAULT
                    self._effect_at = at
        if ("brightness" in payload and "effect" not in payload and self._effect_at
                and at - self._effect_at < timedelta(seconds=self.EFFECT_RESET_WINDOW_S)):
            self.brightness = EFFECT_DEFAULT   # the reset landed after it


# -- conversions ---------------------------------------------------------

def test_brightness_and_mired():
    assert z2m_light.to_brightness(1) == 3
    assert z2m_light.to_brightness(0.1) == 1          # never 0
    assert z2m_light.to_brightness(100) == 254
    assert z2m_light.to_mired(4000) == 250
    assert z2m_light.to_mired(1500) == 500 and z2m_light.to_mired(9000) == 153


def test_power_on_payloads():
    assert z2m_light.power_on("previous") == {"power_on_behavior": "previous"}
    p = z2m_light.power_on("on", brightness_pct=50, kelvin=2700)
    assert p["hue_power_on_behavior"] == "on"
    assert p["hue_power_on_brightness"] == 127
    assert p["hue_power_on_color_temperature"] == 370
    wide = z2m_light.power_on("on", kelvin=20000, mired_range=(50, 1000))
    assert wide["hue_power_on_color_temperature"] == 50
    assert z2m_light.power_on("on", kelvin=1000, mired_range=(50, 1000)
                              )["hue_power_on_color_temperature"] == 1000
    assert z2m_light.power_on("on", kelvin=1000)["hue_power_on_color_temperature"] == 500
    assert z2m_light.power_on("off", brightness_pct=50) == {
        "hue_power_on_behavior": "on", "hue_power_on_brightness": 127}
    with pytest.raises(ValueError):
        z2m_light.power_on(None)
    assert z2m_light.POWER_ON_BEHAVIORS == ("off", "on", "toggle", "previous")


def test_identify_payloads():
    assert z2m_light.identify() == {"identify": "identify"}
    assert z2m_light.identify_effect("okay") == {"effect": "okay"}
    with pytest.raises(ValueError):
        z2m_light.identify_effect("candle")


def test_effect_speed_color_and_gradient_settings():
    assert z2m_light.effect_speed(0.456) == {"effect_speed": 0.46}
    assert z2m_light.effect_color(Color(rgb=(255, 0, 0))) == {"effect_color": "#ff0000"}
    assert z2m_light.gradient_settings() == {}
    assert z2m_light.gradient_settings(style="mirrored", scale=1.5, offset=31) == {
        "gradient_style": "mirrored", "gradient_scale": 1.5, "gradient_offset": 31}
    assert set(z2m_light.gradient_settings(scale=0.125)) == {"gradient_scale"}
    with pytest.raises(ValueError):
        z2m_light.gradient_settings(scale=0.3)
    with pytest.raises(ValueError):
        z2m_light.gradient_settings(offset=32)
    with pytest.raises(ValueError):
        z2m_light.gradient_settings(style="wavy")


def test_mired_range_clamps_per_light():
    assert z2m_light.to_mired(1000, (50, 1000)) == 1000
    assert z2m_light.to_mired(1000) == 500
    assert z2m_light.color(Color(kelvin=20000), 50, 0.4,
                           mired_range=(50, 1000))["color_temp"] == 50
    assert z2m_light.kelvin_bounds() == (2000, 6536)
    assert z2m_light.kelvin_bounds((50, 1000)) == (1000, 20000)


def test_effect_speed_alone_keeps_effect_running():
    # Z2M philips.ts: effect_speed rides manuSpecificPhilips2 without a state
    # key (2.14.3 source); checked on the real light at go-live.
    lamp = FakeHueLight()
    lamp.apply({"state": "ON", "effect": "candle"}, T0)
    lamp.apply(z2m_light.effect_speed(0.5), T0 + timedelta(seconds=5))
    assert lamp.effect == "candle" and lamp.effect_speed == 0.5


# -- the motion light against the fake ----------------------------------

class StairsRig:
    def __init__(self) -> None:
        self.light = FakeHueLight()
        self.now = T0
        cfg = MotionLightConfig(id="stairs", name="Stairs", lights=("strip",),
                                sensors=("s",), off_after_s=30,
                                motion_look=Look("white", 10, kelvin=2200))
        self.c = MotionController([cfg], lambda _cfg, p: self.light.apply(p, self.now),
                                  clock=None)

    def at(self, seconds: float) -> datetime:
        self.now = T0 + timedelta(seconds=seconds)
        return self.now

    def run(self, until_s: float) -> None:
        """Tick once a second, as the controller thread does."""
        t = (self.now - T0).total_seconds()
        while t < until_s:
            t = min(until_s, t + 1)
            self.c.tick(self.at(t))


LOOKS = [
    Look("white", 10, kelvin=2200),
    Look("color", 1, color="#ff3b30"),
    Look("color", 60, color="#00ff00"),
    Look("effect", 10, effect="candle"),
    Look("effect", 60, effect="sparkle"),
]
PRIOR = [None, Look("white", 80, kelvin=4000), Look("effect", 30, effect="fireplace")]


@pytest.mark.parametrize("prior", PRIOR, ids=lambda p: p.kind if p else "off")
@pytest.mark.parametrize("look", LOOKS, ids=lambda l: f"{l.kind}{l.brightness_pct}")
def test_lock_look_ends_at_its_brightness(look, prior):
    r = StairsRig()
    if prior is not None:
        r.c.update_settings("stairs", {"mode": "on", "lock_look": prior.to_json()}, r.at(0))
        r.run(5)
    r.c.update_settings("stairs", {"mode": "on", "lock_look": look.to_json()}, r.at(10))
    r.run(13)
    assert r.light.on
    assert r.light.brightness == z2m_light.to_brightness(look.brightness_pct)
    assert r.light.effect == (look.effect if look.kind == "effect" else None)


def test_motion_with_effect_look_comes_on_dim_every_time():
    r = StairsRig()
    r.c.update_settings("stairs", {"off_after_s": 0, "motion_look":
                                   {"kind": "effect", "brightness_pct": 10,
                                    "effect": "candle"}}, r.at(0))
    for i in range(5):
        base = 10 + i * 10
        r.c.on_sensor("stairs", "s", True, None, r.at(base), retained=False)
        r.run(base + 3)
        assert (r.light.on, r.light.effect, r.light.brightness) == (True, "candle", 25)
        r.c.on_sensor("stairs", "s", False, None, r.at(base + 4), retained=False)
        r.run(base + 6)
        assert not r.light.on


def test_colour_changes_keep_brightness():
    r = StairsRig()
    r.c.update_settings("stairs", {"mode": "on", "lock_look":
                                   {"kind": "effect", "brightness_pct": 1,
                                    "effect": "candle"}}, r.at(0))
    r.run(3)
    for i, hexc in enumerate(["#ff5fa2", "#ff3b30", "#ff8a00", "#ff3b30"]):
        r.c.update_settings("stairs", {"lock_look": {"kind": "color", "brightness_pct": 1,
                                                     "color": hexc}}, r.at(5 + i))
        assert (r.light.brightness, r.light.color, r.light.effect) == (3, hexc, None)


# -- the living room against the fake ---------------------------------------

def test_living_room_effect_honours_the_dimmer(tmp_path, store, clock):
    from test_light_effects import CAPS_YAML
    from test_light_controller import GID, Rig

    p = tmp_path / "config.yaml"
    p.write_text(CAPS_YAML)
    rig = Rig(load_config(p), store, clock)
    lamp = FakeHueLight()

    record = rig.ctl._publish_fn

    def publish(g, payload, lights=None):
        record(g, payload, lights)
        if lights is None or "floor_lamp" in lights:
            lamp.apply(payload, rig.clock.now())
    rig.ctl._publish_fn = publish

    rig.ctl.set_pattern_brightness(GID, 30, rig.ev.on_at - timedelta(hours=1))
    rig.turn_on()
    t = rig.ev.on_at + timedelta(minutes=10)
    rig.clock.set(t)
    rig.ctl.start_pattern(GID, "sparkle", t)
    rig.tick_range(t + timedelta(seconds=1), t + timedelta(seconds=4))
    assert (lamp.effect, lamp.brightness) == ("sparkle", z2m_light.to_brightness(30))


# -- one controller per light -------------------------------------------------

def test_config_rejects_a_light_in_a_group_and_a_motion_light(tmp_path):
    from test_light_controller import LIGHTS_YAML

    p = tmp_path / "config.yaml"
    p.write_text(LIGHTS_YAML + """\
motion_lights:
  - {id: stairs, lights: [floor_lamp], sensors: [s]}
""")
    with pytest.raises(ConfigError, match="floor_lamp.*also in light group"):
        load_config(p)


# -- guard: nobody else builds a light payload ------------------------------

SRC = Path(__file__).resolve().parents[1] / "src" / "casatron"
PAYLOAD_KEYS = {"effect", "brightness", "color_temp", "gradient", "transition",
                "power_on_behavior", "hue_power_on_behavior", "effect_speed",
                "effect_color", "gradient_style", "gradient_scale", "gradient_offset"}
# config.py maps look kinds to field names ({"effect": "effect"}); it never publishes.
# bridge_feed.py (Task 7) builds feed state for the Matter bridge, not Z2M payloads.
NOT_PAYLOADS = {"z2m_light.py", "config.py", "bridge_feed.py"}


def _payload_dicts(path: Path) -> list[int]:
    lines = []
    for node in ast.walk(ast.parse(path.read_text())):
        if not isinstance(node, ast.Dict):
            continue
        for k, v in zip(node.keys, node.values):
            if not (isinstance(k, ast.Constant) and isinstance(k.value, str)):
                continue
            if k.value in PAYLOAD_KEYS or (
                    k.value == "state" and isinstance(v, ast.Constant)
                    and v.value in ("ON", "OFF")):
                lines.append(node.lineno)
                break
    return lines


def test_only_z2m_light_builds_light_payloads():
    offenders = {f"{p.relative_to(SRC)}:{line}"
                 for p in SRC.rglob("*.py") if p.name not in NOT_PAYLOADS
                 for line in _payload_dicts(p)}
    assert not offenders, ("light payloads built outside z2m_light.py; "
                           f"add a function there instead: {sorted(offenders)}")


def test_guard_sees_a_payload():
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
        f.write('x = {"state": "ON", "brightness": 3}\n')
    assert _payload_dicts(Path(f.name)) == [1]
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
        f.write('x = {"effect_speed": 1}\n')
    assert _payload_dicts(Path(f.name)) == [1]

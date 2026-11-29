import pytest

from casatron import z2m_light
from casatron.color import Color, display_of


def test_rgb_payload():
    p = z2m_light.color(Color.from_hex("#ff00aa"), 50, 2.0)
    assert p == {"state": "ON", "color": {"hex": "#ff00aa"}, "brightness": 127, "transition": 2.0}


def test_kelvin_payload_uses_mireds_and_clamps():
    assert z2m_light.color(Color(kelvin=4000), None, 0.4) == {"state": "ON", "color_temp": 250, "transition": 0.4}
    assert z2m_light.color(Color(kelvin=1500), None, 0.4)["color_temp"] == 500
    assert z2m_light.color(Color(kelvin=9000), None, 0.4)["color_temp"] == 153


def test_brightness_only_and_floor():
    assert z2m_light.color(None, 1, 0.4) == {"state": "ON", "brightness": 3, "transition": 0.4}  # never 0
    assert z2m_light.color(None, 100, 0.4)["brightness"] == 254
    assert z2m_light.color(None, 0.1, 0.4)["brightness"] == 1


def test_from_hex_rejects_bad():
    for bad in ("ff00aa", "#ff00a", "#gg00aa", ""):
        with pytest.raises(ValueError):
            Color.from_hex(bad)


def test_color_needs_exactly_one():
    with pytest.raises(ValueError):
        Color()
    with pytest.raises(ValueError):
        Color(rgb=(1, 2, 3), kelvin=3000)


def test_hex_property():
    assert Color.from_hex("#FF00AA").hex == "#ff00aa"
    assert Color(kelvin=2700).hex.startswith("#")


def test_display_of_reported_states():
    assert display_of({"color_mode": "color_temp", "color_temp": 250}) == (None, 4000)
    hx, k = display_of({"color_mode": "hs", "color": {"hue": 300, "saturation": 100}})
    assert k is None and hx.lower() == "#ff00ff"
    hx, _ = display_of({"color_mode": "xy", "color": {"x": 0.701, "y": 0.299}})
    assert hx.startswith("#") and int(hx[1:3], 16) > 200          # reads red
    assert display_of({}) == (None, None)


# Z2M often reports both forms; color_mode says which one the bulb is showing.
_RED_HS = {"hue": 0, "saturation": 100}
_GREEN_XY = {"x": 0.17, "y": 0.7}


def _reads(hx):
    r, g = int(hx[1:3], 16), int(hx[3:5], 16)
    return "red" if r > g else "green"


def test_display_of_hs_mode_prefers_hue_saturation():
    hx, k = display_of({"color_mode": "hs", "color": {**_RED_HS, **_GREEN_XY}})
    assert k is None and _reads(hx) == "red"


def test_display_of_xy_mode_prefers_xy():
    hx, k = display_of({"color_mode": "xy", "color": {**_RED_HS, **_GREEN_XY}})
    assert k is None and _reads(hx) == "green"


def test_display_of_falls_back_when_chosen_form_missing():
    assert _reads(display_of({"color_mode": "hs", "color": _GREEN_XY})[0]) == "green"
    assert _reads(display_of({"color_mode": "xy", "color": _RED_HS})[0]) == "red"


def test_display_of_color_temp_mode_ignores_stale_color():
    stale = {**_RED_HS, **_GREEN_XY}
    assert display_of({"color_mode": "color_temp", "color_temp": 250,
                       "color": stale}) == (None, 4000)
    assert display_of({"color_mode": "color_temp", "color": stale}) == (None, None)


@pytest.mark.parametrize("k", [0, -5])
def test_color_rejects_non_positive_kelvin(k):
    with pytest.raises(ValueError):
        Color(kelvin=k)

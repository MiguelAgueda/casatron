import pytest

from casatron.color import Color, color_payload, display_of


def test_rgb_payload():
    p = color_payload(Color.from_hex("#ff00aa"), 50, 2.0)
    assert p == {"state": "ON", "color": {"hex": "#ff00aa"}, "brightness": 127, "transition": 2.0}


def test_kelvin_payload_uses_mireds_and_clamps():
    assert color_payload(Color(kelvin=4000), None, 0.4) == {"state": "ON", "color_temp": 250, "transition": 0.4}
    assert color_payload(Color(kelvin=1500), None, 0.4)["color_temp"] == 500
    assert color_payload(Color(kelvin=9000), None, 0.4)["color_temp"] == 153


def test_brightness_only_and_floor():
    assert color_payload(None, 1, 0.4) == {"state": "ON", "brightness": 3, "transition": 0.4}  # never 0
    assert color_payload(None, 100, 0.4)["brightness"] == 254
    assert color_payload(None, 0.1, 0.4)["brightness"] == 1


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


@pytest.mark.parametrize("k", [0, -5])
def test_color_rejects_non_positive_kelvin(k):
    with pytest.raises(ValueError):
        Color(kelvin=k)

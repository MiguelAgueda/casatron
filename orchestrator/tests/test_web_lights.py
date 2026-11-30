"""Tests for the light-group web API (state shape, commands, edits, suspend)."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from casatron.color import Color
from casatron.config import load_config
from casatron.evening import evening_for
from casatron.lights import LightRegistry
from casatron.registry import Registry
from casatron.web import create_app

from conftest import FakeClock

LIGHTS_YAML = """
mqtt: {host: 127.0.0.1, port: 1883, username: u, password: p}
timezone: America/Los_Angeles
web: {bind: 127.0.0.1, port: 8080}
db_path: ":memory:"
location: {lat: 34.05, lon: -118.24}
light_groups:
  - id: living-room
    name: "Living Room"
    z2m_group: living_room
    lights: [play_left, play_right, floor_lamp]
    remote: living_room_dimmer
"""

LA = ZoneInfo("America/Los_Angeles")
GID = "living-room"
GROUP_KEYS = {"id", "name", "on", "brightness_pct", "kelvin", "position", "mode",
              "manual_since", "manual_source", "target", "tonight", "ladder", "schedule",
              "suspend_until", "devices", "remote", "lights", "pattern", "patterns",
              "pattern_brightness_pct", "remote_power"}


class StubVerifier:
    def is_awaiting(self, unit_id):
        return False


class StubLights:
    def __init__(self):
        self.calls = []

    def command(self, group_id, now, **kw):
        self.calls.append(("command", group_id, kw))

    def resume(self, group_id, now):
        self.calls.append(("resume", group_id))

    def reapply(self, group_id, now):
        self.calls.append(("reapply", group_id))

    def set_lights(self, group_id, now, **kw):
        self.calls.append(("set_lights", group_id, kw))

    def start_pattern(self, group_id, pattern_id, now):
        from casatron import patterns
        patterns.get(pattern_id)
        self.calls.append(("start_pattern", group_id, pattern_id))

    def stop_pattern(self, group_id, now):
        self.calls.append(("stop_pattern", group_id))

    def set_pattern_brightness(self, group_id, pct, now):
        self.calls.append(("set_pattern_brightness", group_id, pct))


@pytest.fixture
def lcfg(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text(LIGHTS_YAML)
    return load_config(p)


@pytest.fixture
def lclock():
    return FakeClock(datetime(2026, 11, 5, 12, 0, tzinfo=LA))


@pytest.fixture
def lreg(lcfg, store):
    return LightRegistry(lcfg, store)


@pytest.fixture
def stub():
    return StubLights()


@pytest.fixture
def client(lcfg, store, lreg, stub, lclock):
    app = create_app(lcfg, Registry(lcfg, store), StubVerifier(), None, lclock,
                     light_registry=lreg, lights=stub)
    return TestClient(app)


def test_state_includes_light_groups_shape(client, lreg, lcfg, lclock):
    g = lreg.get(GID)
    g.reported_on = True
    g.reported_brightness = 254
    g.reported_color_temp = 250
    body = client.get("/api/state").json()
    assert body["units"] == []
    (gj,) = body["light_groups"]
    assert set(gj) == GROUP_KEYS
    assert gj["kelvin"] == 4000 and gj["brightness_pct"] == 100.0
    assert gj["target"] == {"on": False, "position": None}
    assert set(gj["tonight"]) == {"sunrise", "sunset", "on_at", "end_at", "end_time_at",
                                  "next_sunrise"}
    ev = evening_for(lclock.now(), lcfg.location, g.effective_schedule(), LA)
    assert gj["tonight"]["on_at"] == ev.on_at.isoformat()
    assert gj["schedule"] == {"enabled": True, "on_offset_min": 20, "end_time": "22:00",
                              "curve": "linear", "min_glide_min": 0}
    assert gj["tonight"]["end_time_at"] == ev.end_at.isoformat()   # no minimum glide
    assert set(gj["ladder"]) == {"bright", "soft"}
    assert gj["devices"][0] == {"name": "play_left", "online": None}
    assert gj["remote"] == {"name": "living_room_dimmer", "online": None, "battery": None}


def test_state_target_on_during_glide(client, lclock):
    lclock.set(datetime(2026, 11, 5, 18, 0, tzinfo=LA))
    t = client.get("/api/state").json()["light_groups"][0]["target"]
    assert t["on"] is True and 0 <= t["position"] <= 1


def test_state_light_groups_empty_for_ac_only_config(cfg, registry, clock):
    c = TestClient(create_app(cfg, registry, StubVerifier(), None, clock))
    assert c.get("/api/state").json()["light_groups"] == []


def test_command_position_delta_state_forwarded(client, stub):
    for body in ({"position": 0.37}, {"position": 1}, {"delta": -1}, {"state": "off"}):
        assert client.post(f"/api/lights/{GID}/command", json=body).status_code == 200
    assert [c[2] for c in stub.calls] == [{"position": 0.37}, {"position": 1.0},
                                          {"delta": -1}, {"state": "off"}]


@pytest.mark.parametrize("body", [
    {}, {"position": 0.5, "delta": 1}, {"position": -0.1}, {"position": 1.5},
    {"position": True}, {"position": "0.5"}, {"position": None}, {"step": 3},
    {"delta": 2}, {"state": "dim"}, {"bogus": 1}, [1],
])
def test_command_validation_422(client, stub, body):
    r = client.post(f"/api/lights/{GID}/command", json=body)
    assert r.status_code == 422 and r.json()["detail"]
    assert stub.calls == []


def test_resume_forwarded(client, stub):
    assert client.post(f"/api/lights/{GID}/resume").status_code == 200
    assert stub.calls == [("resume", GID)]


def test_schedule_edit_persists_and_reapplies(client, lreg, stub):
    r = client.post(f"/api/lights/{GID}/schedule",
                    json={"on_offset_min": 30, "end_time": "22:00"})
    assert r.status_code == 200
    s = lreg.get(GID).effective_schedule()
    assert s.on_offset_min == 30 and s.end_time.strftime("%H:%M") == "22:00"
    assert stub.calls == [("reapply", GID)]


def test_schedule_glide_options_edit(client, lreg, stub):
    r = client.post(f"/api/lights/{GID}/schedule", json={"curve": "even", "min_glide_min": 90})
    assert r.status_code == 200
    s = lreg.get(GID).effective_schedule()
    assert s.curve == "even" and s.min_glide_min == 90
    gj = client.get("/api/state").json()["light_groups"][0]
    assert gj["schedule"]["curve"] == "even" and gj["schedule"]["min_glide_min"] == 90


def test_ladder_edit_persists_and_reapplies(client, lreg, stub):
    r = client.post(f"/api/lights/{GID}/ladder", json={"soft": {"kelvin": 2000}})
    assert r.status_code == 200
    L = lreg.get(GID).effective_ladder()
    assert L.soft.kelvin == 2000
    assert stub.calls == [("reapply", GID)]


@pytest.mark.parametrize("body", [{"steps": 5}, {"bright": {"kelvin": 2100}}])
def test_invalid_ladder_edit_is_422_and_not_persisted(client, store, stub, body):
    r = client.post(f"/api/lights/{GID}/ladder", json=body)
    assert r.status_code == 422
    assert store.get_overrides(GID) == {}
    assert stub.calls == []


@pytest.mark.parametrize("body", [{"enabled": "false"}, {"enabled": 0}, {"end_time": "11:00"},
                                  {"on_offset_min": 1.5}, {"nope": 1},
                                  {"curve": 1}, {"curve": "tanh"}, {"min_glide_min": "90"},
                                  {"min_glide_min": False}, {"min_glide_min": 300}])
def test_invalid_schedule_edit_is_422_and_not_persisted(client, store, stub, body):
    assert client.post(f"/api/lights/{GID}/schedule", json=body).status_code == 422
    assert store.get_overrides(GID) == {}
    assert stub.calls == []


def test_light_name_endpoint_removed(client):
    resp = client.post(f"/api/lights/{GID}/name", json={"name": "X"})
    assert resp.status_code in (404, 405)


def test_suspend_default_does_not_turn_off(client, lreg, stub, lclock):
    until = (lclock.now() + timedelta(hours=2)).isoformat()
    assert client.post(f"/api/lights/{GID}/suspend", json={"until": until}).status_code == 200
    assert lreg.get(GID).suspension(lclock.now()) is not None
    assert stub.calls == []


def test_suspend_turn_off_now_and_cancel(client, lreg, stub, lclock):
    until = (lclock.now() + timedelta(hours=2)).isoformat()
    r = client.post(f"/api/lights/{GID}/suspend", json={"until": until, "turn_off_now": True})
    assert r.status_code == 200 and stub.calls == [("command", GID, {"state": "off"})]
    assert client.post(f"/api/lights/{GID}/suspend",
                       json={"until": until, "turn_off_now": "yes"}).status_code == 422
    assert client.delete(f"/api/lights/{GID}/suspend").status_code == 200
    assert lreg.get(GID).suspension(lclock.now()) is None


def test_suspend_past_422(client, lclock):
    until = (lclock.now() - timedelta(hours=1)).isoformat()
    assert client.post(f"/api/lights/{GID}/suspend", json={"until": until}).status_code == 422


def test_unknown_group_404(client):
    for method, path, kw in [
        ("post", "command", {"json": {"state": "on"}}), ("post", "resume", {}),
        ("post", "schedule", {"json": {"enabled": True}}),
        ("post", "ladder", {"json": {"soft": {"kelvin": 2000}}}),
        ("post", "suspend", {"json": {"until": "2030-01-01T00:00:00"}}),
        ("delete", "suspend", {}),
    ]:
        r = getattr(client, method)(f"/api/lights/nope/{path}", **kw)
        assert r.status_code == 404, path
        assert "unknown light group" in r.json()["detail"]


def test_light_endpoints_404_without_lights(cfg, registry, clock):
    c = TestClient(create_app(cfg, registry, StubVerifier(), None, clock))
    assert c.post(f"/api/lights/{GID}/resume").status_code == 404


MIXED_YAML = """
mqtt: {host: 127.0.0.1, port: 1883, username: u, password: p}
timezone: America/Los_Angeles
web: {bind: 127.0.0.1, port: 8080}
db_path: ":memory:"
location: {lat: 34.05, lon: -118.24}
units:
  - id: casita-1
    name: "Bedroom"
    climate_object_id: ac
    temp_sensor_object_id: room_temperature
light_groups:
  - id: living-room
    name: "Living Room"
    z2m_group: living_room
    lights: [play_left]
  - id: den
    name: "Den"
    z2m_group: den
    lights: [den_lamp]
"""


def test_one_bad_light_group_does_not_break_state(tmp_path, store, lclock, caplog):
    p = tmp_path / "mixed.yaml"
    p.write_text(MIXED_YAML)
    cfg = load_config(p)
    lreg = LightRegistry(cfg, store)
    store.set_override("den", "ladder.soft.kelvin", 1)  # corrupt row, bypassing validation
    c = TestClient(create_app(cfg, Registry(cfg, store), StubVerifier(), None, lclock,
                              light_registry=lreg, lights=StubLights()))
    r = c.get("/api/state")
    assert r.status_code == 200
    data = r.json()
    assert [u["id"] for u in data["units"]] == ["casita-1"]
    assert [g["id"] for g in data["light_groups"]] == ["living-room"]
    assert any("den" in rec.getMessage() for rec in caplog.records
               if rec.levelname == "ERROR")


def test_state_has_per_light_fields(client, lreg):
    g = lreg.get(GID)
    g.light_state["floor_lamp"] = {"state": "ON", "brightness": 254,
                                   "color_mode": "color_temp", "color_temp": 250}
    g.color_names["floor_lamp"] = "Warm"
    gj = client.get("/api/state").json()["light_groups"][0]
    assert gj["pattern"] is None and gj["remote_power"] == "binding"
    assert [l["name"] for l in gj["lights"]] == ["play_left", "play_right", "floor_lamp"]
    assert set(gj["lights"][0]) == {"name", "display_name", "online", "on",
                                    "brightness_pct", "hex", "kelvin", "color_name"}
    assert gj["lights"][0]["on"] is None
    fl = gj["lights"][2]
    assert fl["on"] is True and fl["color_name"] == "Warm" and fl["kelvin"] == 4000
    assert fl["display_name"] == "Floor lamp"
    assert gj["patterns"] and set(gj["patterns"][0]) == {
        "id", "name", "description", "loop_text", "palette", "kind"}
    g.set_runtime(pattern="aurora")
    gj = client.get("/api/state").json()["light_groups"][0]
    assert gj["pattern"]["id"] == "aurora" and gj["pattern"]["name"]


def test_set_color_one_light(client, stub):
    r = client.post(f"/api/lights/{GID}/set", json={
        "lights": ["floor_lamp"], "color": {"hex": "#e040fb", "name": "Magenta"}})
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert stub.calls == [("set_lights", GID, {
        "lights": ("floor_lamp",), "state": None, "color": Color(rgb=(224, 64, 251)),
        "brightness_pct": None, "color_name": "Magenta"})]


def test_set_kelvin_all(client, stub):
    r = client.post(f"/api/lights/{GID}/set",
                    json={"color": {"kelvin": 2700}, "brightness_pct": 40})
    assert r.status_code == 200
    (_, _, kw), = stub.calls
    assert kw["lights"] is None and kw["color"] == Color(kelvin=2700)
    assert kw["brightness_pct"] == 40 and kw["color_name"] is None


@pytest.mark.parametrize("body", [
    {}, {"color": {"hex": "e040fb"}}, {"color": {"kelvin": "2700"}}, {"brightness_pct": 0},
    {"brightness_pct": 101}, {"lights": [], "state": "on"}, {"lights": ["desk"], "state": "on"},
    {"state": "off", "color": {"hex": "#ffffff"}}, {"state": "dim"},
    {"color": {"hex": "#ffffff", "kelvin": 2700}},
    {"color": {"hex": "#ffffff", "name": "x" * 25}}, {"color": {"hex": "#ffffff", "name": 3}},
    {"color": {"kelvin": 0}}, {"color": {"kelvin": -5}}, {"color": {"kelvin": 20000}},
    {"color": {"hex": "#ffffff", "name": ""}},
    {"bogus": 1, "state": "on"}, [1], {"brightness_pct": True},
])
def test_set_rejects(client, stub, body):
    r = client.post(f"/api/lights/{GID}/set", json=body)
    assert r.status_code == 422 and r.json()["detail"]
    assert stub.calls == []


def test_pattern_start_stop(client, stub):
    assert client.post(f"/api/lights/{GID}/pattern", json={"id": "aurora"}).status_code == 200
    assert client.delete(f"/api/lights/{GID}/pattern").json() == {"ok": True}
    assert stub.calls == [("start_pattern", GID, "aurora"), ("stop_pattern", GID)]
    stub.calls.clear()
    for body in ({"id": "nope"}, {}, {"id": 3}):
        assert client.post(f"/api/lights/{GID}/pattern", json=body).status_code == 422
    assert stub.calls == []


def test_pattern_brightness(client, stub, lreg):
    assert client.get("/api/state").json()["light_groups"][0]["pattern_brightness_pct"] == 100
    lreg.get(GID).set_runtime(pattern_brightness_pct=35)
    assert client.get("/api/state").json()["light_groups"][0]["pattern_brightness_pct"] == 35
    r = client.post(f"/api/lights/{GID}/pattern/brightness", json={"brightness_pct": 40})
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert stub.calls == [("set_pattern_brightness", GID, 40)]
    stub.calls.clear()
    for body in ({}, {"brightness_pct": 0}, {"brightness_pct": 101}, {"brightness_pct": 50.5},
                 {"brightness_pct": True}, {"brightness_pct": "40"}, [40]):
        assert client.post(f"/api/lights/{GID}/pattern/brightness", json=body).status_code == 422
    assert stub.calls == []
    assert client.post("/api/lights/nope/pattern/brightness",
                       json={"brightness_pct": 40}).status_code == 404


def test_pattern_rejected_for_group_without_lights(tmp_path, store, stub, lclock):
    """No lights: list means no per-light unicasts, so a pattern cannot run."""
    p = tmp_path / "nolights.yaml"
    p.write_text(LIGHTS_YAML.replace("    lights: [play_left, play_right, floor_lamp]\n", ""))
    cfg = load_config(p)
    assert cfg.light_groups[0].lights == ()
    c = TestClient(create_app(cfg, Registry(cfg, store), StubVerifier(), None, lclock,
                              light_registry=LightRegistry(cfg, store), lights=stub))
    r = c.post(f"/api/lights/{GID}/pattern", json={"id": "aurora"})
    assert r.status_code == 422 and "lights" in r.json()["detail"]
    assert stub.calls == []


def test_unknown_group_404_set_and_pattern(client):
    assert client.post("/api/lights/nope/set", json={"state": "on"}).status_code == 404
    assert client.post("/api/lights/nope/pattern", json={"id": "aurora"}).status_code == 404
    assert client.delete("/api/lights/nope/pattern").status_code == 404


def test_patterns_json_lists_only_effects_some_light_runs(tmp_path, store):
    from casatron.lights import LightGroup
    from casatron.web import patterns_json
    p = tmp_path / "c.yaml"
    p.write_text(LIGHTS_YAML + """\
    light_names: {floor_lamp: Floor lamp}
    effects:
      play_left: [fireplace]
      play_right: [fireplace]
      floor_lamp: [fireplace, sparkle]
""")
    g = LightGroup(load_config(p).light_groups[0], store)
    rows = {r["id"]: r for r in patterns_json(g)}
    assert rows["fire"]["kind"] == "effect" and rows["fire"]["loop_text"] == "Hue effect"
    assert rows["sparkle"]["loop_text"] == "Floor lamp only"
    assert "candle" not in rows and "cosmos" not in rows
    assert rows["aurora"]["kind"] == "scripted" and rows["aurora"]["loop_text"] == "slow drift"


def test_patterns_json_without_effects_config_lists_only_scripted(tmp_path, store):
    from casatron.lights import LightGroup
    from casatron.web import patterns_json
    p = tmp_path / "c.yaml"
    p.write_text(LIGHTS_YAML)
    g = LightGroup(load_config(p).light_groups[0], store)
    assert {r["kind"] for r in patterns_json(g)} == {"scripted"}


# -- per-lamp fields and the source header --------------------------------

VALID_NEW = [
    {"effect": "sparkle"}, {"effect": "none"}, {"gradient": ["#ff0000", "#00ff00"]},
    {"color": {"hex": "#ff0000"}, "transition_s": 2.5}, {"transition_s": 0, "state": "on"},
    {"power_on_behavior": "toggle"}, {"power_on_brightness_pct": 50},
    {"power_on_kelvin": 2700}, {"identify": True}, {"identify_effect": "breathe"},
    {"effect_speed": 0.5}, {"effect_color": "#00ff00"}, {"gradient_style": "scattered"},
    {"gradient_scale": 1.5}, {"gradient_offset": 31}, {"effect": "candle", "brightness_pct": 30},
]
INVALID_NEW = [
    {"effect": 3}, {"effect": "sunrise"}, {"effect": "candle", "color": {"hex": "#ff0000"}},
    {"effect": "none", "brightness_pct": 5}, {"gradient": ["#ff0000"]},
    {"gradient": ["#ff0000"] * 10}, {"gradient": ["#ff0000", "red"]}, {"gradient": "x"},
    {"gradient": ["#ff0000", "#00ff00"], "color": {"hex": "#ff0000"}},
    {"state": "on", "transition_s": -1}, {"state": "on", "transition_s": 301},
    {"state": "on", "transition_s": True},
    {"power_on_behavior": "dim"}, {"power_on_brightness_pct": 0},
    {"power_on_brightness_pct": 101}, {"power_on_kelvin": 999}, {"power_on_kelvin": 10001},
    {"identify": False}, {"identify": "yes"}, {"identify_effect": "candle"},
    {"effect_speed": 1.1}, {"effect_speed": -0.1}, {"effect_color": "red"},
    {"gradient_style": "wavy"}, {"gradient_scale": 0.3}, {"gradient_scale": 32},
    {"gradient_offset": -0.125},
    {"state": "off", "effect": "candle"}, {"state": "off", "gradient": ["#ff0000", "#00ff00"]},
]


@pytest.mark.parametrize("body", VALID_NEW)
def test_set_new_fields_valid(client, stub, body):
    assert client.post(f"/api/lights/{GID}/set", json=body).status_code == 200
    (_, _, kw), = stub.calls
    assert "source" not in kw


@pytest.mark.parametrize("body", INVALID_NEW)
def test_set_new_fields_validation(client, stub, body):
    r = client.post(f"/api/lights/{GID}/set", json=body)
    assert r.status_code == 422 and r.json()["detail"]
    assert stub.calls == []


def test_set_new_fields_reach_the_controller(client, stub):
    client.post(f"/api/lights/{GID}/set", json={
        "lights": ["floor_lamp"], "effect": "sparkle", "transition_s": 3,
        "power_on_kelvin": 2700, "effect_speed": 0.25})
    (_, _, kw), = stub.calls
    assert kw["effect"] == "sparkle" and kw["transition_s"] == 3
    assert kw["settings"] == {"power_on_kelvin": 2700, "effect_speed": 0.25}
    client.post(f"/api/lights/{GID}/set", json={"gradient": ["#ff0000", "#00ff00"]})
    assert stub.calls[-1][2]["gradient"] == (Color(rgb=(255, 0, 0)), Color(rgb=(0, 255, 0)))


def test_source_header_reaches_manual_source(client, stub):
    for value, expect in (("matter", "matter"), ("other", None), ("", None)):
        stub.calls.clear()
        client.post(f"/api/lights/{GID}/set", json={"state": "on"},
                    headers={"X-Casatron-Source": value})
        (_, _, kw), = stub.calls
        assert kw.get("source") == expect


def test_set_effect_unknown_name_422(client, stub):
    r = client.post(f"/api/lights/{GID}/set", json={"effect": "disco"})
    assert r.status_code == 422 and "effect" in r.json()["detail"]
    assert stub.calls == []


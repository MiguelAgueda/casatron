"""GET /api/bridge/devices: the Matter bridge's feed of inventory, state and
raw remote events (spec 8.1), versioned and long-polled.

No broker and no sleeps: the real controllers (never started) and the
SensorRegistry are driven through MqttClient.dispatch, which pokes the feed
through its listener like production; time is a FakeClock.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from casatron import bridge_feed
from casatron.bridge_feed import EVENTS_MAX, TICK_S, WAIT_MAX_S, BridgeFeed
from casatron.config import ConfigError, load_config
from casatron.light_controller import LightController
from casatron.lights import LightRegistry
from casatron.motion import MotionController
from casatron.mqtt import (
    MqttClient,
    bind_light_groups,
    bind_motion_lights,
    bind_sensors,
    bind_units,
    climate_state_topic,
    z2m_availability_topic,
    z2m_state_topic,
)
from casatron.registry import Registry
from casatron.sensors import MOTION_SENSITIVITIES, SensorRegistry
from casatron.store import Store
from casatron.web import create_app

from conftest import FakeClock

LA = ZoneInfo("America/Los_Angeles")
T0 = datetime(2026, 11, 30, 2, 0, tzinfo=timezone.utc)   # 18:00 PST
SEED = 1_000
UNIT = "casita-1"
GID = "living-room"
REMOTE = "living_room_dimmer"

FEED_YAML = """
mqtt: {host: 127.0.0.1, port: 1883, username: u, password: p}
timezone: America/Los_Angeles
web: {bind: 127.0.0.1, port: 8080}
db_path: ":memory:"
location: {lat: 34.05, lon: -118.24}
sensors:
  stairs_motion_top: Stairs top
  stairs_motion_bottom: Stairs bottom
units:
  - id: casita-1
    name: "Bedroom"
    climate_object_id: ac
    temp_sensor_object_id: null
    temp_source: stairs_motion_top
    schedule: {enabled: false, mode: heat, setpoint_c: 22, fan: auto}
light_groups:
  - id: living-room
    name: "Living Room"
    z2m_group: living_room
    lights: [play_left, play_right, floor_lamp]
    light_names: {floor_lamp: Floor lamp}
    remote: living_room_dimmer
    gradient_lights: [floor_lamp]
    effects:
      play_left: [candle, fireplace, colorloop]
      play_right: [candle, fireplace, colorloop]
      floor_lamp: [candle, fireplace, colorloop, sparkle]
    color_temp_range: {floor_lamp: [153, 454]}
motion_lights:
  - id: stairs
    name: Stairs
    lights: [stairs_strip]
    sensors: [stairs_motion_top, stairs_motion_bottom]
    gradient: true
    color_temp_range: [50, 1000]
"""
MATTER_ON = "matter: {enabled: true, ac_off_timer_presets_min: [120]}\n"

LIGHT_KEYS = {"id", "kind", "group", "name", "online", "on", "brightness_pct", "hex",
              "kelvin", "effect", "effects", "gradient", "gradient_stops",
              "power_on_behavior",
              # contract additions
              "effect_speed", "effect_color", "gradient_style", "gradient_scale",
              "gradient_offset", "mired_min", "mired_max", "power_on_brightness_pct",
              "power_on_kelvin", "gradient_capable"}
GROUP_KEYS = LIGHT_KEYS - {"group"}
MOTION_KEYS = {"id", "kind", "name", "online", "mode", "lit", "effects", "lock_look",
               "motion_look",
               "shown", "gradient_capable", "gradient_stops", "mired_min", "mired_max",
               "strip"}
SENSOR_KEYS = {"id", "kind", "name", "online", "occupancy", "lux", "temp_c", "battery",
               "occupancy_timeout", "motion_sensitivity",
               "led_indication", "motion_sensitivities"}
AC_KEYS = {"id", "kind", "name", "online", "features", "state", "desired", "awaiting",
           "last_active_mode", "temp_c", "off_timer", "on_timer", "off_timer_presets_min",
           "extras_seen"}
REMOTE_KEYS = {"id", "kind", "name", "online", "battery", "buttons"}
STRIP_KEYS = {"effect_speed", "effect_color", "gradient_style", "gradient_scale",
              "gradient_offset", "power_on_behavior"}


class StubVerifier:
    def __init__(self) -> None:
        self.awaiting: set[str] = set()

    def send(self, unit, payload: dict) -> None:
        pass

    def on_state(self, unit_id, field, value) -> None:
        pass

    def is_awaiting(self, unit_id: str) -> bool:
        return unit_id in self.awaiting


class Rig:
    """Real controllers (not started), the real MQTT binding, a feed."""

    def __init__(self, tmp_path, matter: str = MATTER_ON, seed: int | None = SEED):
        p = tmp_path / "config.yaml"
        p.write_text(FEED_YAML + matter)
        self.cfg = load_config(p)
        self.clock = FakeClock(T0)
        self.store = Store(":memory:")
        self.sensors = SensorRegistry(self.cfg)
        self.registry = Registry(self.cfg, self.store, self.sensors)
        self.verifier = StubVerifier()
        self.light_registry = LightRegistry(self.cfg, self.store)
        self.sent: list[tuple[str, dict, tuple | None]] = []
        self.lights = LightController(
            self.light_registry, lambda g, p, l=None: self.sent.append((g.id, p, l)),
            self.clock, LA, self.cfg.location)
        self.motion = MotionController(self.cfg.motion_lights, lambda c, p: None, self.clock,
                                       store=self.store)
        self.feed = BridgeFeed(self.cfg, self.registry, self.verifier, self.clock,
                               light_registry=self.light_registry, lights=self.lights,
                               sensors=self.sensors, motion=self.motion, version_seed=seed)
        self.mqtt = MqttClient(self.cfg.mqtt)
        bind_sensors(self.mqtt, self.sensors, self.clock)
        bind_units(self.mqtt, self.registry, self.verifier, self.clock)
        bind_light_groups(self.mqtt, self.light_registry, self.lights, self.clock, feed=self.feed)
        bind_motion_lights(self.mqtt, self.cfg.motion_lights, self.motion, self.clock)
        self.mqtt.add_listener(self.feed.poke)

    def z2m(self, name: str, data: dict, retain: bool = False) -> None:
        self.mqtt.dispatch(z2m_state_topic(name), json.dumps(data), retain=retain)

    def snap(self) -> dict:
        return self.feed.snapshot()

    def version(self) -> int:
        return self.snap()["version"]

    def device(self, dev_id: str) -> dict:
        return next(d for d in self.snap()["devices"] if d["id"] == dev_id)

    def ids(self) -> list[str]:
        return [d["id"] for d in self.snap()["devices"]]

    def app(self, feed="own") -> TestClient:
        return TestClient(create_app(
            self.cfg, self.registry, self.verifier, None, self.clock,
            light_registry=self.light_registry, lights=self.lights, sensors=self.sensors,
            motion=self.motion, feed=self.feed if feed == "own" else feed))


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


# -- shape ----------------------------------------------------------------

def test_shape_per_kind(rig):
    snap = rig.snap()
    assert set(snap) == {"version", "layout", "devices", "events"}
    assert snap["layout"] == "composed" and snap["events"] == []
    by_kind: dict[str, list[dict]] = {}
    for d in snap["devices"]:
        by_kind.setdefault(d["kind"], []).append(d)
    expected = {"light": LIGHT_KEYS, "light_group": GROUP_KEYS, "motion_light": MOTION_KEYS,
                "sensor": SENSOR_KEYS, "ac": AC_KEYS, "remote": REMOTE_KEYS}
    assert set(by_kind) == set(expected)
    for kind, keys in expected.items():
        for d in by_kind[kind]:
            assert set(d) == keys, (kind, set(d) ^ keys)
    assert rig.ids() == [
        "living-room/play_left", "living-room/play_right", "living-room/floor_lamp",
        "living-room", "stairs", "stairs_motion_top", "stairs_motion_bottom",
        "casita-1", "living_room_dimmer"]

    lamp = rig.device("living-room/floor_lamp")
    assert (lamp["group"], lamp["name"], lamp["effect"]) == (GID, "Floor lamp", "none")
    assert lamp["effects"] == ["candle", "fireplace", "colorloop", "sparkle"]
    assert (lamp["gradient_capable"], lamp["gradient_stops"]) == (True, 5)
    assert (lamp["mired_min"], lamp["mired_max"]) == (153, 454)
    assert (lamp["power_on_brightness_pct"], lamp["power_on_kelvin"]) == (None, None)
    bar = rig.device("living-room/play_left")
    assert (bar["gradient_capable"], bar["gradient_stops"]) == (False, None)
    assert (bar["mired_min"], bar["mired_max"]) == (153, 500)
    group = rig.device(GID)
    assert group["name"] == "Living Room" and group["gradient_capable"] is False
    assert group["effects"] == ["candle", "fireplace", "colorloop", "sparkle"]
    assert (group["mired_min"], group["mired_max"]) == (153, 500)

    stairs = rig.device("stairs")
    assert (stairs["mode"], stairs["lit"], stairs["shown"]) == ("auto", False, None)
    assert (stairs["gradient_capable"], stairs["gradient_stops"]) == (True, 5)
    assert (stairs["mired_min"], stairs["mired_max"]) == (50, 1000)
    assert set(stairs["strip"]) == STRIP_KEYS
    assert stairs["lock_look"] == {"kind": "white", "brightness_pct": 100, "kelvin": 2700}

    top = rig.device("stairs_motion_top")
    assert top["name"] == "Stairs top"
    assert top["motion_sensitivities"] == list(MOTION_SENSITIVITIES)

    ac = rig.device(UNIT)
    assert ac["name"] == "Bedroom"
    assert ac["features"] == ["turbo", "quiet", "sleep", "on_timer", "off_timer"]
    assert ac["off_timer_presets_min"] == [120]
    assert (ac["off_timer"], ac["on_timer"], ac["extras_seen"]) == (None, None, False)
    assert ac["last_active_mode"] == "heat"
    assert set(ac["state"]) == set(ac["desired"]) == {
        "mode", "target_c", "fan", "swing", "quiet", "sleep", "powerful", "econo",
        "breeze", "display", "ion"}

    remote = rig.device(REMOTE)
    assert remote["name"] == "Living room dimmer"
    assert remote["buttons"] == ["on", "up", "down", "off"]
    json.dumps(snap)  # plain JSON throughout


def test_light_values_come_from_z2m_and_casatron(rig):
    rig.z2m("floor_lamp", {"state": "ON", "brightness": 102, "color_mode": "color_temp",
                           "color_temp": 370, "power_on_behavior": "previous",
                           "effect_speed": 0.5, "effect_color": "#ff0000",
                           "gradient_style": "mirrored", "gradient_scale": 1.5,
                           "gradient_offset": 0})
    rig.z2m("play_left", {"state": "OFF", "brightness": 254, "color_mode": "xy",
                          "color": {"x": 0.7006, "y": 0.2993}, "gradient_style": "linear"})
    rig.mqtt.dispatch(z2m_availability_topic("floor_lamp"), "online")
    lamp = rig.device("living-room/floor_lamp")
    assert (lamp["online"], lamp["on"], lamp["brightness_pct"]) == (True, True, 40)
    assert (lamp["hex"], lamp["kelvin"]) == (None, 2703)
    assert (lamp["power_on_behavior"], lamp["effect_speed"], lamp["effect_color"]) == (
        "previous", 0.5, "#ff0000")
    assert (lamp["gradient_style"], lamp["gradient_scale"], lamp["gradient_offset"]) == (
        "mirrored", 1.5, 0)
    bar = rig.device("living-room/play_left")
    assert (bar["on"], bar["brightness_pct"], bar["kelvin"]) == (False, 100, None)
    assert bar["hex"].startswith("#")
    # Not gradient-capable: gradient settings stay null whatever Z2M repeats.
    assert bar["gradient_style"] is None

    from casatron.color import Color
    rig.lights.set_lights(GID, rig.clock.now(), lights=("floor_lamp",),
                          gradient=(Color.from_hex("#ff0000"), Color.from_hex("#0000ff")),
                          settings={"power_on_brightness_pct": 30, "power_on_kelvin": 2000})
    rig.feed.poke()
    lamp = rig.device("living-room/floor_lamp")
    assert lamp["gradient"] == ["#ff0000", "#0000ff"]
    assert (lamp["power_on_brightness_pct"], lamp["power_on_kelvin"]) == (30, 2203)

    rig.lights.set_lights(GID, rig.clock.now(), effect="candle")
    rig.feed.poke()
    assert rig.device("living-room/floor_lamp")["effect"] == "candle"
    assert rig.device(GID)["effect"] == "candle"   # the one effect any lamp runs

    rig.z2m("living_room", {"state": "ON", "brightness": 127, "color_mode": "color_temp",
                            "color_temp": 250})
    group = rig.device(GID)
    assert (group["on"], group["brightness_pct"], group["kelvin"]) == (True, 50, 4000)


def test_group_aggregates_lamps(rig):
    for n in ("play_left", "play_right", "floor_lamp"):
        rig.z2m(n, {"state": "ON", "power_on_behavior": "previous", "effect_speed": 0.2})
    rig.mqtt.dispatch(z2m_availability_topic("play_left"), "offline")
    rig.mqtt.dispatch(z2m_availability_topic("floor_lamp"), "online")
    group = rig.device(GID)
    assert (group["online"], group["power_on_behavior"], group["effect_speed"]) == (
        True, "previous", 0.2)
    rig.z2m("play_right", {"effect_speed": 0.9})
    assert rig.device(GID)["effect_speed"] is None   # the lamps disagree


def test_ac_values(rig):
    unit = rig.registry.get(UNIT)
    unit.available = True
    unit.extras_seen = True
    rig.mqtt.dispatch(climate_state_topic(UNIT, "ac", "mode"), "heat_cool")
    rig.mqtt.dispatch(climate_state_topic(UNIT, "ac", "target_c"), "24.0")
    unit.set_desired_state({"mode": "auto", "target_c": 24.0, "fan": "turbo"})
    rig.verifier.awaiting.add(UNIT)
    now = rig.clock.now()
    unit.set_wake_plan(now + timedelta(minutes=60), now + timedelta(minutes=240))
    unit.set_timer_minutes("on", 60)
    unit.set_timer_minutes("off", 240)
    rig.feed.poke()
    ac = rig.device(UNIT)
    assert (ac["online"], ac["awaiting"], ac["extras_seen"]) == (True, True, True)
    assert ac["state"]["mode"] == "auto" and ac["state"]["target_c"] == 24.0
    assert ac["state"]["quiet"] is None   # never reported
    assert ac["desired"]["fan"] == "turbo" and ac["desired"]["quiet"] is False
    assert ac["last_active_mode"] == "auto"
    assert ac["off_timer"] is None
    assert ac["on_timer"] == {"at": (now + timedelta(minutes=60)).isoformat(), "minutes": 60,
                              "off_at": (now + timedelta(minutes=240)).isoformat()}
    # Once the AC started itself on the plan it is running on an off timer.
    rig.clock.advance(61 * 60)
    rig.feed.poke()
    ac = rig.device(UNIT)
    assert ac["on_timer"] is None
    assert ac["off_timer"] == {"at": (now + timedelta(minutes=240)).isoformat(),
                               "minutes": 240}


# -- staleness --------------------------------------------------------------

def test_stale_temperature_is_null(rig):
    rig.z2m("stairs_motion_top", {"temperature": 16.25, "illuminance": 3, "battery": 100,
                                  "occupancy": False, "occupancy_timeout": 0,
                                  "motion_sensitivity": "high", "led_indication": False})
    top = rig.device("stairs_motion_top")
    assert (top["temp_c"], top["lux"], top["battery"]) == (16.25, 3, 100)
    assert (top["occupancy_timeout"], top["motion_sensitivity"], top["led_indication"]) == (
        0, "high", False)
    assert rig.device(UNIT)["temp_c"] == 16.25   # the unit's source is this sensor
    v = rig.version()

    rig.clock.advance(71 * 60)
    rig.feed.poke()
    assert rig.device("stairs_motion_top")["temp_c"] is None
    assert rig.device(UNIT)["temp_c"] is None
    assert rig.version() == v + 1

    # A retained replay is not live: still null.
    rig.z2m("stairs_motion_top", {"temperature": 17.0}, retain=True)
    assert rig.device("stairs_motion_top")["temp_c"] is None
    assert rig.device(UNIT)["temp_c"] is None


# -- version ----------------------------------------------------------------

def test_version_moves_only_on_real_change(rig):
    v = rig.version()
    rig.feed.poke()
    rig.feed.poke()
    assert rig.version() == v
    rig.mqtt.dispatch("unrelated/topic", "x")   # the listener pokes; nothing changed
    assert rig.version() == v
    rig.z2m("stairs_motion_bottom", {"occupancy": True})
    assert rig.version() == v + 1
    assert rig.device("stairs_motion_bottom")["occupancy"] is True


def test_wait_returns_at_once_when_newer_and_after_timeout_when_not(rig):
    v = rig.version()
    start = time.monotonic()
    assert rig.feed.wait(v - 1, 5)["version"] == v
    assert time.monotonic() - start < 1
    assert rig.feed.wait(v, 0)["version"] == v
    # A client ahead of this counter (it remembers another run's) is answered at once.
    start = time.monotonic()
    assert rig.feed.wait(v + 100, 5)["version"] == v
    assert time.monotonic() - start < 1


def test_wait_wakes_on_poke_from_another_thread(rig):
    v = rig.version()
    out: dict = {}
    t = threading.Thread(target=lambda: out.update(rig.feed.wait(v, 5)))
    t.start()
    rig.z2m("stairs_motion_top", {"occupancy": True})   # changes state and pokes
    t.join(5)
    assert not t.is_alive()
    assert out["version"] == v + 1
    assert next(d for d in out["devices"] if d["id"] == "stairs_motion_top")["occupancy"]


def test_stop_wakes_a_waiting_poll_and_later_waits_return_at_once(rig):
    # uvicorn's graceful shutdown waits for in-flight requests: a parked
    # long-poll must not hold a Casatron restart for up to WAIT_MAX_S.
    v = rig.version()
    out: dict = {}
    t = threading.Thread(target=lambda: out.update(rig.feed.wait(v, WAIT_MAX_S)))
    t.start()
    time.sleep(0.05)            # let it park in wait_for
    assert t.is_alive()
    start = time.monotonic()
    rig.feed.stop()
    t.join(5)
    assert not t.is_alive()
    assert time.monotonic() - start < 1
    assert out["version"] == v  # the current snapshot, nothing changed
    start = time.monotonic()
    assert rig.feed.wait(v, WAIT_MAX_S)["version"] == v
    assert time.monotonic() - start < 1


def test_waking_server_wakes_the_feed_at_exit(rig):
    import signal

    import uvicorn

    from casatron.__main__ import FeedWakingServer

    v = rig.version()
    out: dict = {}
    t = threading.Thread(target=lambda: out.update(rig.feed.wait(v, WAIT_MAX_S)))
    t.start()
    time.sleep(0.05)
    server = FeedWakingServer(uvicorn.Config(app=None, log_config=None), rig.feed.stop)
    server.handle_exit(signal.SIGTERM, None)
    t.join(5)
    assert not t.is_alive()
    assert out["version"] == v
    assert server.should_exit


def test_off_timer_elapsing_bumps_version(rig):
    unit = rig.registry.get(UNIT)
    off_at = rig.clock.now() + timedelta(minutes=30)
    unit.set_off_timer(off_at)
    unit.set_timer_minutes("off", 30)
    rig.feed.poke()
    assert rig.device(UNIT)["off_timer"] == {"at": off_at.isoformat(), "minutes": 30}
    v = rig.version()
    rig.clock.advance(31 * 60)
    rig.feed.poke()
    assert rig.device(UNIT)["off_timer"] is None
    assert rig.version() == v + 1


def test_version_seed_is_time_derived_and_monotonic(tmp_path):
    assert Rig(tmp_path, seed=10**12).version() >= 10**12
    before = int(time.time() * 1000)
    r = Rig(tmp_path, seed=None)
    assert r.version() >= before
    r.feed.add_remote_event(REMOTE, "on_press", r.clock.now())
    assert r.snap()["events"][0]["seq"] > before


def test_event_seq_never_goes_back_across_a_restart(tmp_path, monkeypatch):
    """Ruling P9: the bridge drops events with seq <= the last it saw, so a
    restarted Casatron must number its events above the old run's. Both
    counters start from the wall clock in ms; a restart takes seconds."""
    wall_ms = 1_764_460_800_000
    monkeypatch.setattr(bridge_feed, "_wall_ms", lambda: wall_ms)
    first = Rig(tmp_path, seed=None)
    for _ in range(500):
        first.feed.add_remote_event(REMOTE, "up_press", first.clock.now())
        first.feed.poke()
    last_seq = first.snap()["events"][-1]["seq"]
    last_version = first.version()
    wall_ms += 2_000   # back two seconds later
    restarted = Rig(tmp_path, seed=None)
    restarted.feed.add_remote_event(REMOTE, "down_press", restarted.clock.now())
    assert restarted.snap()["events"][0]["seq"] > last_seq
    assert restarted.version() > last_version


# -- remote events ------------------------------------------------------------

def test_remote_events_raw_and_seq(rig):
    v = rig.version()
    rig.z2m(REMOTE, {"action": "up_hold_release", "battery": 90})
    rig.z2m(REMOTE, {"action": "down_press"})
    events = rig.snap()["events"]
    assert events == [
        {"seq": SEED + 1, "device": REMOTE, "action": "up_hold_release",
         "at": T0.isoformat()},
        {"seq": SEED + 2, "device": REMOTE, "action": "down_press", "at": T0.isoformat()},
    ]
    assert rig.version() >= v + 2
    assert rig.device(REMOTE)["battery"] == 90

    rig.z2m(REMOTE, {"action": "off_press"}, retain=True)   # a replay: not an event
    rig.z2m(REMOTE, {"battery": 80})                         # no action: not an event
    assert [e["seq"] for e in rig.snap()["events"]] == [SEED + 1, SEED + 2]

    for i in range(60):
        rig.z2m(REMOTE, {"action": "on_press_release"})
    events = rig.snap()["events"]
    assert len(events) == EVENTS_MAX == 50
    assert [e["seq"] for e in events] == list(range(SEED + 13, SEED + 63))


def test_remote_events_reach_the_feed_before_the_mapping(rig):
    # on_press still works the lights (remote_power binding: manual) after
    # the raw event is in the feed.
    rig.z2m(REMOTE, {"action": "on_press"})
    assert rig.snap()["events"][-1]["action"] == "on_press"
    assert rig.light_registry.get(GID).mode == "manual"


# -- exclude / disabled ---------------------------------------------------------

def test_exclude_and_disabled(tmp_path):
    r = Rig(tmp_path, matter="matter: {enabled: true, exclude: [living-room/play_left, "
                             "stairs_motion_bottom, living_room_dimmer]}\n")
    ids = r.ids()
    assert "living-room/play_left" not in ids and "stairs_motion_bottom" not in ids
    assert "living_room_dimmer" not in ids
    assert "living-room/play_right" in ids and GID in ids
    r.z2m(REMOTE, {"action": "on_press"})
    assert r.snap()["events"] == []   # an excluded remote's presses stay out too

    off = Rig(tmp_path, matter="matter: {enabled: false}\n")
    assert off.app().get("/api/bridge/devices?after=0&wait=0").status_code == 404
    assert off.app().get("/api/state").json()["matter_enabled"] is False
    on = Rig(tmp_path)
    assert on.app(feed=None).get("/api/bridge/devices").status_code == 404
    assert on.app().get("/api/state").json()["matter_enabled"] is True


# -- routes ---------------------------------------------------------------

def test_route_long_poll_wait_zero(rig):
    body = rig.app().get("/api/bridge/devices?after=0&wait=0")
    assert body.status_code == 200
    data = body.json()
    assert set(data) == {"version", "layout", "devices", "events"}
    assert data["version"] == rig.version()
    assert [d["id"] for d in data["devices"]] == rig.ids()


class RecordingFeed:
    def __init__(self) -> None:
        self.waits: list[tuple[int, int]] = []
        self.pokes = 0

    def wait(self, after, timeout_s):
        self.waits.append((after, timeout_s))
        return {"version": 1, "layout": "composed", "devices": [], "events": []}

    def poke(self):
        self.pokes += 1


def test_route_clamps_wait_and_rejects_bad_ints(rig):
    spy = RecordingFeed()
    client = rig.app(feed=spy)
    assert client.get("/api/bridge/devices?after=7&wait=999").status_code == 200
    assert client.get("/api/bridge/devices?after=7&wait=-3").status_code == 200
    assert client.get("/api/bridge/devices").status_code == 200
    assert spy.waits == [(7, WAIT_MAX_S), (7, 0), (0, 0)]
    assert WAIT_MAX_S == 30
    for bad in ("after=x", "wait=2.5", "after=1e3"):
        assert client.get(f"/api/bridge/devices?{bad}").status_code == 422
    assert spy.pokes == 0   # GETs never poke


def test_mutating_request_pokes(rig):
    """Ruling P10b: a request that really changes the feed moves the version
    without any MQTT echo; a GET does not."""
    client = rig.app()
    v = rig.version()
    assert client.get("/api/state").status_code == 200
    assert rig.version() == v
    r = client.post(f"/api/lights/{GID}/set", json={"lights": ["floor_lamp"], "effect": "candle"},
                    headers={"X-Casatron-Source": "matter"})
    assert r.status_code == 200
    assert rig.version() == v + 1
    assert rig.device("living-room/floor_lamp")["effect"] == "candle"
    # A failed (422) mutation changes nothing and the version stays.
    assert client.post(f"/api/lights/{GID}/set", json={"effect": "nope"}).status_code == 422
    assert rig.version() == v + 1


def test_page_footer_links_the_bridge(rig):
    page = rig.app().get("/").text
    assert "SmartThings bridge" in page and ":8484/" in page


# -- ticker -----------------------------------------------------------------

class GateClock(FakeClock):
    """sleep() blocks until the test lets one tick through."""

    def __init__(self, start):
        super().__init__(start)
        self.gate = threading.Semaphore(0)
        self.slept: list[float] = []

    def sleep(self, seconds):
        self.slept.append(seconds)
        assert self.gate.acquire(timeout=5)
        super().sleep(seconds)


def test_ticker_pokes_every_tick(rig):
    clock = GateClock(T0)
    unit = rig.registry.get(UNIT)
    unit.set_off_timer(T0 + timedelta(seconds=30))
    feed = BridgeFeed(rig.cfg, rig.registry, rig.verifier, clock, version_seed=SEED)
    assert next(d for d in feed.snapshot()["devices"] if d["id"] == UNIT)["off_timer"]
    feed.start()
    clock.advance(31)          # the timer elapses; only a tick can notice
    clock.gate.release()       # one tick
    assert feed.wait(SEED, 5)["version"] == SEED + 1
    feed.stop()
    clock.gate.release()
    feed._thread.join(5)
    assert not feed._thread.is_alive()
    assert clock.slept and all(s == TICK_S for s in clock.slept)


# -- MQTT listener ------------------------------------------------------------

def test_listeners_run_after_every_dispatch_and_errors_are_logged(rig, caplog):
    calls = []

    def broken():
        raise RuntimeError("boom")

    client = MqttClient(rig.cfg.mqtt)
    client.add_listener(broken)
    client.add_listener(lambda: calls.append(1))
    with caplog.at_level(logging.ERROR):
        client.dispatch("nobody/listens", "x")
    assert calls == [1]
    assert any("boom" in (r.exc_text or "") or r.exc_info for r in caplog.records)


# -- config -----------------------------------------------------------------

@pytest.mark.parametrize("block", [
    "matter: {layout: tiles}",
    "matter: {gradient_stops: 1}",
    "matter: {gradient_stops: 10}",
    "matter: {ac_off_timer_presets_min: [15]}",
])
def test_matter_config_validation(tmp_path, block):
    p = tmp_path / "config.yaml"
    p.write_text(FEED_YAML + block + "\n")
    with pytest.raises(ConfigError, match="matter"):
        load_config(p)


def test_module_constants():
    assert (bridge_feed.EVENTS_MAX, bridge_feed.WAIT_MAX_S, bridge_feed.TICK_S) == (50, 30, 1.0)

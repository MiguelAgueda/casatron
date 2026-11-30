"""Tests for casatron.web: FastAPI app, unit_json shape, and API endpoints.

verify.py and scheduler.py are being built by other agents in parallel, so
web.py must not import them. verifier/scheduler are duck-typed here via
local stub classes that just record calls.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from casatron.registry import Registry, TempReading
from casatron.web import TEMP_STALE_AFTER, create_app, unit_json

UNIT_ID = "casita-1"


class StubVerifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []
        self.awaiting: set[str] = set()

    def send(self, unit, payload: dict) -> None:
        self.sent.append((unit.id, dict(payload)))

    def is_awaiting(self, unit_id: str) -> bool:
        return unit_id in self.awaiting


class StubScheduler:
    def __init__(self) -> None:
        self.reset_calls: list[str] = []
        self.armed: list[tuple[str, int]] = []

    def reset_unit(self, unit_id: str) -> None:
        self.reset_calls.append(unit_id)

    def arm_off_timer(self, unit_id: str, minutes: int, delay_s: float) -> None:
        self.armed.append((unit_id, minutes))


@pytest.fixture
def verifier():
    return StubVerifier()


@pytest.fixture
def scheduler():
    return StubScheduler()


@pytest.fixture
def app(cfg, registry, verifier, scheduler, clock):
    return create_app(cfg, registry, verifier, scheduler, clock)


@pytest.fixture
def client(app):
    return TestClient(app)


def unit(registry):
    return registry.get(UNIT_ID)


# --- GET / ---------------------------------------------------------------


def test_index_returns_html(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]


# --- unit_json / GET /api/state -------------------------------------------


def test_unit_json_shape_no_temp(registry, clock):
    u = unit(registry)
    data = unit_json(u, clock.now())
    assert data["id"] == UNIT_ID
    assert data["name"] == "Bedroom"
    assert data["available"] is False
    assert data["last_seen"] is None
    assert data["temp"] is None
    assert data["state"] == {}
    assert data["last_commanded"] is None
    assert data["unconfirmed"] is False
    assert data["suspend_until"] is None
    sched = data["schedule"]
    assert sched["enabled"] is True
    assert sched["on_time"] == "22:30"
    assert sched["off_time"] == "07:00"
    assert sched["mode"] == "cool"
    assert sched["setpoint_c"] == 22.0
    assert sched["fan"] == "auto"
    assert sched["temp_gate"] == {"enabled": True, "above_c": 24.5}


def test_unit_json_temp_fresh_not_stale(registry, clock):
    u = unit(registry)
    u.temp = TempReading(value_c=23.5, at=clock.now())
    data = unit_json(u, clock.now())
    assert data["temp"]["value_c"] == 23.5
    assert data["temp"]["at"] == clock.now().isoformat()
    assert data["temp"]["stale"] is False


def test_unit_json_temp_stale_after_6_minutes(registry, clock):
    u = unit(registry)
    reading_time = clock.now() - timedelta(minutes=6)
    u.temp = TempReading(value_c=23.5, at=reading_time)
    data = unit_json(u, clock.now())
    assert data["temp"]["stale"] is True
    assert TEMP_STALE_AFTER == timedelta(minutes=5)


def test_unit_json_suspend_until(registry, clock):
    u = unit(registry)
    until = clock.now() + timedelta(days=1)
    u.suspend_until(until)
    data = unit_json(u, clock.now())
    assert data["suspend_until"] == until.isoformat()


def test_unit_json_state_roundtrip(registry, clock):
    u = unit(registry)
    u.last_commanded = {"mode": "cool", "target_c": 22.0}
    u.state = {"mode": "cool", "target_c": 22.0}
    u.unconfirmed = True
    data = unit_json(u, clock.now())
    assert data["last_commanded"] == {"mode": "cool", "target_c": 22.0}
    assert data["state"] == {"mode": "cool", "target_c": 22.0}
    assert data["unconfirmed"] is True


def test_api_state_shape(client, clock):
    resp = client.get("/api/state")
    assert resp.status_code == 200
    body = resp.json()
    assert body["now"] == clock.now().isoformat()
    assert len(body["units"]) == 1
    assert body["units"][0]["id"] == UNIT_ID


# --- names are config-only --------------------------------------------------


def test_unit_name_endpoint_removed(client):
    resp = client.post(f"/api/units/{UNIT_ID}/name", json={"name": "X"})
    assert resp.status_code in (404, 405)


# --- command ----------------------------------------------------------------


def test_command_valid_sends_exact_payload(client, verifier):
    resp = client.post(
        f"/api/units/{UNIT_ID}/command", json={"mode": "cool", "target_c": 22.5}
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert len(verifier.sent) == 1
    unit_id, payload = verifier.sent[0]
    assert unit_id == UNIT_ID
    # Whole °C, half up, as the firmware sends it.
    assert payload == {"mode": "cool", "target_c": 23.0}
    assert isinstance(payload["target_c"], float)


def test_command_bad_mode_422_no_send(client, verifier):
    resp = client.post(f"/api/units/{UNIT_ID}/command", json={"mode": "banana"})
    assert resp.status_code == 422
    assert verifier.sent == []


def test_command_target_c_out_of_range_422(client, verifier):
    resp = client.post(f"/api/units/{UNIT_ID}/command", json={"target_c": 40})
    assert resp.status_code == 422
    assert verifier.sent == []


def test_command_bad_fan_422(client, verifier):
    resp = client.post(f"/api/units/{UNIT_ID}/command", json={"fan": "sideways"})
    assert resp.status_code == 422
    assert verifier.sent == []


def test_command_bad_swing_422(client, verifier):
    resp = client.post(f"/api/units/{UNIT_ID}/command", json={"swing": "diagonal"})
    assert resp.status_code == 422
    assert verifier.sent == []


def test_command_empty_body_422(client, verifier):
    resp = client.post(f"/api/units/{UNIT_ID}/command", json={})
    assert resp.status_code == 422
    assert verifier.sent == []


def test_command_unknown_unit_404(client):
    resp = client.post("/api/units/nope/command", json={"mode": "off"})
    assert resp.status_code == 404


# --- schedule ---------------------------------------------------------------


def test_schedule_edit_valid(client, registry, scheduler):
    resp = client.post(
        f"/api/units/{UNIT_ID}/schedule", json={"schedule.mode": "heat"}
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert unit(registry).effective_schedule().mode == "heat"
    assert scheduler.reset_calls == [UNIT_ID]


def test_schedule_edit_invalid_422_no_reset(client, scheduler):
    resp = client.post(
        f"/api/units/{UNIT_ID}/schedule", json={"schedule.mode": "banana"}
    )
    assert resp.status_code == 422
    assert scheduler.reset_calls == []


def test_schedule_edit_survives_restart(client, cfg, store):
    resp = client.post(
        f"/api/units/{UNIT_ID}/schedule", json={"schedule.mode": "heat"}
    )
    assert resp.status_code == 200
    fresh = Registry(cfg, store)
    assert fresh.get(UNIT_ID).effective_schedule().mode == "heat"


def test_schedule_unknown_unit_404(client):
    resp = client.post("/api/units/nope/schedule", json={"schedule.mode": "heat"})
    assert resp.status_code == 404


# --- suspend ------------------------------------------------------------


def test_suspend_future_default_turn_off(client, registry, verifier, clock):
    until = clock.now() + timedelta(days=1)
    resp = client.post(
        f"/api/units/{UNIT_ID}/suspend", json={"until": until.isoformat()}
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert unit(registry).suspension(clock.now()) == until
    assert (UNIT_ID, {"mode": "off"}) in verifier.sent


def test_suspend_turn_off_now_false(client, registry, verifier, clock):
    until = clock.now() + timedelta(days=1)
    resp = client.post(
        f"/api/units/{UNIT_ID}/suspend",
        json={"until": until.isoformat(), "turn_off_now": False},
    )
    assert resp.status_code == 200
    assert unit(registry).suspension(clock.now()) == until
    assert verifier.sent == []


def test_suspend_past_until_422(client, verifier, clock):
    until = clock.now() - timedelta(days=1)
    resp = client.post(
        f"/api/units/{UNIT_ID}/suspend", json={"until": until.isoformat()}
    )
    assert resp.status_code == 422
    assert verifier.sent == []


def test_suspend_garbage_until_422(client, verifier):
    resp = client.post(
        f"/api/units/{UNIT_ID}/suspend", json={"until": "not-a-date"}
    )
    assert resp.status_code == 422
    assert verifier.sent == []


def test_suspend_missing_until_422(client):
    resp = client.post(f"/api/units/{UNIT_ID}/suspend", json={})
    assert resp.status_code == 422


def test_suspend_naive_until_treated_as_cfg_timezone(client, registry, clock, cfg):
    # clock.now() is 2026-08-25 19:00 UTC == 12:00 PDT. A naive "13:00" local
    # time (America/Los_Angeles, PDT = UTC-7) should become 20:00 UTC.
    naive_local = datetime(2026, 8, 25, 13, 0)
    resp = client.post(
        f"/api/units/{UNIT_ID}/suspend",
        json={"until": naive_local.isoformat(), "turn_off_now": False},
    )
    assert resp.status_code == 200
    expected_utc = naive_local.replace(tzinfo=cfg.timezone).astimezone(timezone.utc)
    assert unit(registry).suspension(clock.now()) == expected_utc


def test_suspend_delete_cancels(client, registry, clock):
    until = clock.now() + timedelta(days=1)
    client.post(
        f"/api/units/{UNIT_ID}/suspend",
        json={"until": until.isoformat(), "turn_off_now": False},
    )
    resp = client.delete(f"/api/units/{UNIT_ID}/suspend")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert unit(registry).suspension(clock.now()) is None


def test_suspend_unknown_unit_404(client, clock):
    until = clock.now() + timedelta(days=1)
    resp = client.post(
        "/api/units/nope/suspend", json={"until": until.isoformat()}
    )
    assert resp.status_code == 404


def test_suspend_delete_unknown_unit_404(client):
    resp = client.delete("/api/units/nope/suspend")
    assert resp.status_code == 404


# --- remote-only units --------------------------------------------------

SENSORLESS_YAML = """
mqtt: {host: 127.0.0.1, port: 1883, username: u, password: p}
timezone: America/Los_Angeles
web: {bind: 127.0.0.1, port: 8080}
db_path: ":memory:"
units:
  - id: casita-1
    name: "Bedroom"
    climate_object_id: ac
    temp_sensor_object_id: null
    schedule:
      enabled: true
      on_time: "22:30"
      off_time: "07:00"
      mode: cool
      setpoint_c: 22
      fan: auto
      temp_gate: {enabled: false, above_c: 24.5}
"""


@pytest.fixture
def sensorless_client(tmp_path, store, verifier, scheduler, clock):
    from casatron.config import load_config
    p = tmp_path / "sensorless.yaml"
    p.write_text(SENSORLESS_YAML)
    c = load_config(p)
    reg = Registry(c, store)
    return TestClient(create_app(c, reg, verifier, scheduler, clock))


def test_unit_json_reports_has_temp_sensor_true(registry, clock):
    payload = unit_json(registry.get(UNIT_ID), clock.now())
    assert payload["has_temp_sensor"] is True


def test_state_api_reports_has_temp_sensor_false_for_remote_only(sensorless_client):
    u = sensorless_client.get("/api/state").json()["units"][0]
    assert u["has_temp_sensor"] is False
    assert u["temp"] is None


def test_enabling_gate_on_remote_only_unit_is_rejected(sensorless_client):
    r = sensorless_client.post(
        f"/api/units/{UNIT_ID}/schedule",
        json={"schedule.temp_gate.enabled": True},
    )
    assert r.status_code == 422


# --- off timer ------------------------------------------------------------


def test_off_timer_arms_while_running(client, registry, verifier, clock):
    u = unit(registry)
    u.state = {"mode": "cool"}

    resp = client.post(f"/api/units/{UNIT_ID}/off_timer", json={"minutes": 120})

    assert resp.status_code == 200
    off_at = clock.now() + timedelta(minutes=120)
    assert resp.json() == {
        "ok": True, "off_at": off_at.isoformat(), "minutes": 120, "pending_on": False,
    }
    assert verifier.sent == [(UNIT_ID, {"mode": "cool", "off_timer_min": 120})]

    # The record itself is written by Verifier.send (see test_verify); once
    # written, /api/state renders it.
    u.set_off_timer(off_at)
    state = client.get("/api/state").json()["units"][0]
    assert state["off_timer_at"] == off_at.isoformat()


def test_off_timer_rounds_half_up(client, registry, verifier, clock):
    """The AC floors to 10-minute steps, so round half up before sending:
    round() would turn 45 into 40 (Python rounds half to even)."""
    u = unit(registry)
    u.state = {"mode": "cool"}

    assert client.post(f"/api/units/{UNIT_ID}/off_timer", json={"minutes": 45}).json()["minutes"] == 50
    assert client.post(f"/api/units/{UNIT_ID}/off_timer", json={"minutes": 44}).json()["minutes"] == 40
    assert [p["off_timer_min"] for _, p in verifier.sent] == [50, 40]


@pytest.mark.parametrize("minutes", [0, 5, 1441, "30", 30.5, True, None])
def test_off_timer_rejects_out_of_range(client, registry, verifier, minutes):
    unit(registry).state = {"mode": "cool"}
    resp = client.post(f"/api/units/{UNIT_ID}/off_timer", json={"minutes": minutes})
    assert resp.status_code == 422
    assert verifier.sent == []


def test_off_timer_while_off_sends_on_then_queues_followup(
    client, registry, verifier, scheduler, clock
):
    """The AC rejects a timer while it is off, so turn it on with the
    schedule's own settings and queue the timer for five seconds later. The
    temp gate is not evaluated: a manual tap is not a schedule."""
    u = unit(registry)
    u.state = {"mode": "off"}
    u.temp = TempReading(value_c=15.0, at=clock.now())  # gate would fail

    resp = client.post(f"/api/units/{UNIT_ID}/off_timer", json={"minutes": 120})

    assert resp.status_code == 200
    assert resp.json()["pending_on"] is True
    assert verifier.sent == [(UNIT_ID, {"mode": "cool", "target_c": 22.0, "fan": "auto"})]
    assert scheduler.armed == [(UNIT_ID, 120)]


def test_off_timer_unknown_state_treated_as_off(client, registry, verifier, scheduler):
    resp = client.post(f"/api/units/{UNIT_ID}/off_timer", json={"minutes": 30})
    assert resp.json()["pending_on"] is True
    assert scheduler.armed == [(UNIT_ID, 30)]


def test_delete_off_timer_sends_zero_while_running(client, registry, verifier):
    unit(registry).state = {"mode": "cool"}

    resp = client.delete(f"/api/units/{UNIT_ID}/off_timer")

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert verifier.sent == [(UNIT_ID, {"mode": "cool", "off_timer_min": 0})]


def test_delete_off_timer_sends_nothing_while_off(client, registry, verifier, clock):
    """An off unit has no timer to cancel; publishing would only beep."""
    u = unit(registry)
    u.state = {"mode": "off"}
    u.set_off_timer(clock.now() + timedelta(minutes=120))

    resp = client.delete(f"/api/units/{UNIT_ID}/off_timer")

    assert resp.status_code == 200
    assert verifier.sent == []
    assert u.off_timer(clock.now()) is None


def test_off_timer_unknown_unit_404(client):
    assert client.post("/api/units/nope/off_timer", json={"minutes": 30}).status_code == 404
    assert client.delete("/api/units/nope/off_timer").status_code == 404


def test_command_rejects_off_timer_min(client, verifier):
    resp = client.post(
        f"/api/units/{UNIT_ID}/command", json={"mode": "cool", "off_timer_min": 120}
    )
    assert resp.status_code == 422
    assert "off_timer" in resp.json()["detail"]
    assert verifier.sent == []


def test_page_command_accepts_turbo_and_extras_and_always_sends(client, registry, verifier):
    u = unit(registry)
    u.extras_seen = True
    body = {"fan": "turbo", "quiet": True, "sleep": True}
    u.state = {"mode": "cool", "target_c": 22.0, "fan": "turbo", "swing": "off",
               "quiet": True, "sleep": True}
    for _ in range(2):  # invariant 4: the page resends even what the mirror shows
        resp = client.post(f"/api/units/{UNIT_ID}/command", json=body)
        assert resp.status_code == 200
        assert resp.json() == {"ok": True}
    assert verifier.sent == [(UNIT_ID, body), (UNIT_ID, body)]


def test_page_command_turbo_needs_extras_and_features_apply(client, registry, verifier):
    resp = client.post(f"/api/units/{UNIT_ID}/command", json={"fan": "turbo"})
    assert resp.status_code == 422
    assert "reflash" in resp.json()["detail"]
    resp = client.post(f"/api/units/{UNIT_ID}/command", json={"ion": True})
    assert resp.status_code == 422
    assert verifier.sent == []


@pytest.mark.parametrize("body", [
    {"power": "on"},
    {"mode": "cool", "on_timer_min": 60},
    {"mode": "cool", "off_timer_min": 60},
    {"mode": "cool", "wake_mode": "heat"},
    {"mode": "cool", "nope": 1},
])
def test_page_command_rejects_power_and_timers(client, verifier, body):
    resp = client.post(f"/api/units/{UNIT_ID}/command", json=body)
    assert resp.status_code == 422
    assert verifier.sent == []


def test_page_on_timer_routes(client, registry, verifier, clock):
    u = unit(registry)
    u.state = {"mode": "heat"}

    resp = client.post(f"/api/units/{UNIT_ID}/on_timer", json={"minutes": 60})

    assert resp.status_code == 200
    assert resp.json() == {"ok": True,
                           "on_at": (clock.now() + timedelta(minutes=60)).isoformat(),
                           "turned_off": True}
    (_, p), = verifier.sent
    assert (p["mode"], p["wake_mode"], p["on_timer_min"]) == ("off", "heat", 60)
    assert "off_timer_min" not in p

    u.state = {"mode": "off"}
    resp = client.post(f"/api/units/{UNIT_ID}/on_timer", json={"minutes": 125, "mode": "cool"})
    assert resp.json()["turned_off"] is False
    p = verifier.sent[-1][1]
    assert (p["mode"], p["wake_mode"], p["on_timer_min"]) == ("off", "cool", 130)

    for bad in ({"minutes": 0}, {"minutes": 5}, {"minutes": "60"}, {"minutes": 1441},
                {"minutes": 60, "mode": "banana"}, {"minutes": 60, "fan": "low"}, {}, []):
        assert client.post(f"/api/units/{UNIT_ID}/on_timer", json=bad).status_code == 422
    assert len(verifier.sent) == 2

    # DELETE is the wake plan's cancel: an armed, unstarted plan gets one OFF.
    u.set_wake_plan(clock.now() + timedelta(hours=1), clock.now() + timedelta(hours=1))
    assert client.delete(f"/api/units/{UNIT_ID}/on_timer").json() == {"ok": True}
    assert verifier.sent[-1] == (UNIT_ID, {"mode": "off"})
    assert client.post("/api/units/nope/on_timer", json={"minutes": 60}).status_code == 404
    assert client.delete("/api/units/nope/on_timer").status_code == 404


def test_unit_json_lists_features(registry, clock):
    assert unit_json(unit(registry), clock.now())["features"] == [
        "turbo", "quiet", "sleep", "on_timer", "off_timer"]


def test_unit_json_omits_elapsed_off_timer(registry, clock):
    u = unit(registry)
    assert unit_json(u, clock.now())["off_timer_at"] is None

    off_at = clock.now() + timedelta(minutes=30)
    u.set_off_timer(off_at)
    assert unit_json(u, clock.now())["off_timer_at"] == off_at.isoformat()

    clock.advance(31 * 60)
    assert unit_json(u, clock.now())["off_timer_at"] is None


def test_api_state_awaiting_mirrors_verifier_not_state_diff(client, registry, verifier):
    """After the AC shuts itself off on its timer, state says off while the last
    command still says cool. That is not a command in flight: the API must
    report awaiting=False so the UI stops showing "sending...". Only the
    verifier's own window turns it on."""
    u = unit(registry)
    u.state = {"mode": "off", "target_c": 23.0, "fan": "medium", "swing": "off"}
    u.last_commanded = {"mode": "cool", "target_c": 23.0, "fan": "medium", "swing": "off", "off_timer_min": 10}
    data = client.get("/api/state").json()["units"][0]
    assert data["awaiting"] is False

    verifier.awaiting.add(UNIT_ID)
    data = client.get("/api/state").json()["units"][0]
    assert data["awaiting"] is True


# --- house layout + static ---------------------------------------------------


def test_house_endpoint_empty_without_section(client):
    assert client.get("/api/house").json() == {"floors": [], "devices": [], "planned": []}


def test_house_endpoint_serves_layout(tmp_path, store, verifier, scheduler, clock):
    from test_house import load
    hcfg = load(tmp_path)
    app = create_app(hcfg, Registry(hcfg, store), verifier, scheduler, clock)
    body = TestClient(app).get("/api/house").json()
    assert body["devices"][0] == {"kind": "ac", "ref": "casita-1", "room": "bedroom",
                                  "wall": "left", "at": 3.5}
    assert body["devices"][1]["fixtures"]["floor_lamp"] == [11.5, 7.5]
    assert body["floors"][1]["lift"] == 12
    assert body["planned"][2] == {"kind": "lights", "ref": None, "room": "kitchen", "fixtures": {}}


def test_static_house_js_served(client):
    resp = client.get("/static/house.js")
    assert resp.status_code == 200
    assert "javascript" in resp.headers["content-type"]


def test_index_is_dollhouse_shell(client):
    html = client.get("/").text
    assert 'id="house"' in html
    assert 'src="/static/house.js?v=' in html
    assert 'id="rows"' in html
    assert 'class="sheet"' in html
    # names come from config only: no editable name field on any card
    assert '<input class="name" data-field="name"' not in html
    assert not any('data-field="name"' in tag for tag in html.split("<") if tag.startswith("input"))


def test_house_js_is_cache_busted_by_content(client):
    import hashlib
    from pathlib import Path
    import casatron.web as web
    digest = hashlib.sha256((Path(web.__file__).parent / "static" / "house.js").read_bytes()).hexdigest()[:12]
    assert f'src="/static/house.js?v={digest}"' in client.get("/").text

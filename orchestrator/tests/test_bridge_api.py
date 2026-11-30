"""POST /api/bridge/units/{id}/command: the one place that decides whether a
Matter command becomes an IR frame (spec 8.2).

Decisions are asserted through the route with stub collaborators, like
test_web.py. Anything about the timer records (wake plan, timer minutes,
off timer rows) uses the real Verifier, because only Verifier.send records
them; the StubVerifier just collects payloads.
"""
from __future__ import annotations

import logging
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from conftest import CONFIG_YAML
from casatron.config import EXTRA_FIELDS, load_config
from casatron.registry import Registry
from casatron.verify import Verifier
from casatron.web import create_app

UNIT_ID = "casita-1"
MATTER_ON = "matter: {enabled: true}\n"
ALL_FEATURES = ("    features: [turbo, quiet, sleep, powerful, econo, breeze, display, ion,"
                " clean, on_timer, off_timer]\n")
BASE_STATE = {"mode": "cool", "target_c": 22.0, "fan": "auto", "swing": "off",
              **dict.fromkeys(EXTRA_FIELDS, False)}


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
        self.armed: list[tuple[str, int]] = []

    def reset_unit(self, unit_id: str) -> None:
        pass

    def arm_off_timer(self, unit_id: str, minutes: int, delay_s: float) -> None:
        self.armed.append((unit_id, minutes))


class Recorder:
    """The real Verifier's publish function."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []

    def __call__(self, unit, payload: dict) -> None:
        self.sent.append((unit.id, dict(payload)))


def load(tmp_path, unit_extra: str = "", matter: str = MATTER_ON):
    text = CONFIG_YAML.replace("    climate_object_id: ac\n",
                               "    climate_object_id: ac\n" + unit_extra) + matter
    p = tmp_path / "config.yaml"
    p.write_text(text)
    return load_config(p)


@pytest.fixture
def cfg(tmp_path):
    return load(tmp_path)


@pytest.fixture
def verifier():
    return StubVerifier()


@pytest.fixture
def scheduler():
    return StubScheduler()


@pytest.fixture
def client(cfg, registry, verifier, scheduler, clock):
    return TestClient(create_app(cfg, registry, verifier, scheduler, clock))


@pytest.fixture
def real(cfg, registry, scheduler, clock):
    """A client whose verifier is the real one; returns (client, recorder)."""
    rec = Recorder()
    app = create_app(cfg, registry, Verifier(registry, rec, clock), scheduler, clock)
    return TestClient(app), rec


def cmd(client, body, unit_id=UNIT_ID):
    return client.post(f"/api/bridge/units/{unit_id}/command", json=body)


def settle(registry, mode="cool", **over):
    """Mirror and desired state agree (all eleven fields)."""
    u = registry.get(UNIT_ID)
    state = {**BASE_STATE, "mode": mode, **over}
    u.state = dict(state)
    u.set_desired_state(dict(state))
    return u


def payloads(verifier):
    return [p for _, p in verifier.sent]


# --- stored / no change / sent --------------------------------------------


def test_off_unit_setting_change_is_stored_not_sent(client, registry, verifier):
    u = settle(registry, mode="off")
    resp = cmd(client, {"target_c": 25})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "sent": False, "reason": "stored"}
    assert verifier.sent == []
    assert u.desired_state()["target_c"] == 25.0


def test_stored_fields_ride_the_next_power_on(client, registry, verifier):
    u = settle(registry, mode="off")
    u.persist_last_active_mode("heat")
    cmd(client, {"quiet": True, "target_c": 27})
    assert cmd(client, {"power": "on"}).json()["reason"] == "sent"
    (p,) = payloads(verifier)
    assert (p["mode"], p["target_c"], p["quiet"]) == ("heat", 27.0, True)


def test_repeat_of_mirror_sends_nothing(client, registry, verifier):
    settle(registry)
    resp = cmd(client, {"mode": "cool"})
    assert resp.json() == {"ok": True, "sent": False, "reason": "no change"}
    assert verifier.sent == []


def test_repeat_with_half_degree_target_is_no_change(client, registry, verifier):
    # 21.5 goes out as 22 on IR (whole °C, half up), which is the mirror.
    settle(registry)
    assert cmd(client, {"target_c": 21.5}).json()["reason"] == "no change"


def test_field_never_reported_compares_against_desired(client, registry, verifier):
    # Old firmware: the extras are never reported, so the desired record counts.
    u = settle(registry)
    for f in EXTRA_FIELDS:
        del u.state[f]
    assert cmd(client, {"quiet": False}).json()["reason"] == "no change"
    assert cmd(client, {"quiet": True}).json()["reason"] == "sent"


def test_mirror_heat_cool_reads_as_auto(client, registry, verifier):
    # ESPHome reports the "auto" command back as "heat_cool".
    u = settle(registry, mode="auto")
    u.state["mode"] = "heat_cool"
    assert cmd(client, {"mode": "auto"}).json()["reason"] == "no change"
    assert cmd(client, {"fan": "low"}).json()["reason"] == "sent"
    assert payloads(verifier)[0]["mode"] == "auto"


def test_unconfirmed_defeats_no_change(client, registry, verifier):
    u = settle(registry)
    u.unconfirmed = True
    assert cmd(client, {"mode": "cool"}).json() == {"ok": True, "sent": True, "reason": "sent"}
    assert len(verifier.sent) == 1


def test_awaiting_defeats_no_change(client, registry, verifier):
    settle(registry)
    verifier.awaiting = {UNIT_ID}
    assert cmd(client, {"mode": "cool"}).json()["reason"] == "sent"
    assert len(verifier.sent) == 1


def test_setpoint_right_after_an_on_frame_is_sent(client, registry, verifier):
    # The ON is in flight; the mirror still says off. Not "off and staying off".
    u = settle(registry, mode="off")
    u.last_commanded = {**BASE_STATE, "mode": "heat"}
    verifier.awaiting = {UNIT_ID}
    assert cmd(client, {"target_c": 25}).json()["reason"] == "sent"
    p = payloads(verifier)[0]
    assert (p["mode"], p["target_c"]) == ("heat", 25.0)


def test_setpoint_right_after_an_off_frame_is_stored(client, registry, verifier):
    # The OFF is in flight; the stale mirror's cool must not turn it back on.
    u = settle(registry)
    u.last_commanded = {**BASE_STATE, "mode": "off"}
    verifier.awaiting = {UNIT_ID}
    assert cmd(client, {"target_c": 25}).json()["reason"] == "stored"
    assert verifier.sent == []


def test_power_on_uses_last_active_mode(client, registry, verifier):
    u = settle(registry, mode="off")
    u.persist_last_active_mode("heat")
    assert cmd(client, {"power": "on"}).json()["reason"] == "sent"
    assert payloads(verifier)[0]["mode"] == "heat"


def test_power_on_falls_back_to_schedule_mode(client, registry, verifier):
    settle(registry, mode="off")
    cmd(client, {"power": "on"})
    assert payloads(verifier)[0]["mode"] == "cool"  # the schedule's mode


def test_power_on_after_auto_sends_auto(client, registry, verifier):
    u = settle(registry, mode="off")
    u.persist_last_active_mode("heat_cool")  # as the node reports auto
    cmd(client, {"power": "on"})
    assert payloads(verifier)[0]["mode"] == "auto"


def test_mode_beats_power(client, registry, verifier):
    settle(registry, mode="off")
    cmd(client, {"power": "on", "mode": "dry"})
    assert payloads(verifier)[0]["mode"] == "dry"


def test_power_on_while_running_is_no_change(client, registry, verifier):
    u = settle(registry, mode="heat")
    u.persist_last_active_mode("heat")
    assert cmd(client, {"power": "on"}).json()["reason"] == "no change"


def test_off_to_off_unit_is_stored(client, registry, verifier):
    settle(registry, mode="off")
    assert cmd(client, {"mode": "off"}).json()["reason"] == "stored"
    assert verifier.sent == []


def test_real_change_sends_one_full_payload(client, registry, verifier):
    settle(registry)
    resp = cmd(client, {"quiet": True})
    assert resp.json()["reason"] == "sent"
    assert len(verifier.sent) == 1
    p = payloads(verifier)[0]
    assert p["quiet"] is True
    assert "sleep" in p
    assert p["mode"] == "cool"
    assert set(BASE_STATE) <= set(p)


def test_command_after_unit_stopped_itself_is_sent(client, registry, verifier):
    u = settle(registry)                 # desired cool
    u.state["mode"] = "off"              # the AC's own off timer elapsed
    assert cmd(client, {"mode": "cool"}).json()["reason"] == "sent"
    assert payloads(verifier)[0]["mode"] == "cool"


def test_running_unit_keeps_the_mirror_mode(client, registry, verifier):
    # The owner switched to heat on the remote; a setpoint from Matter keeps heat.
    u = settle(registry)
    u.state["mode"] = "heat"
    cmd(client, {"target_c": 26})
    assert payloads(verifier)[0]["mode"] == "heat"


def test_logged_with_source_matter(client, registry, caplog):
    settle(registry)
    with caplog.at_level(logging.INFO, logger="casatron.web"):
        cmd(client, {"quiet": True})
    assert any(f"command unit={UNIT_ID} source=matter" in r.getMessage() for r in caplog.records)


# --- timers -----------------------------------------------------------------


def test_on_timer_alone_sends_off_frame_with_wake_mode(real, registry, clock):
    client, rec = real
    u = settle(registry, mode="heat")
    assert cmd(client, {"on_timer_min": 60}).json()["reason"] == "sent"
    (_, p), = rec.sent
    assert (p["mode"], p["wake_mode"], p["on_timer_min"]) == ("off", "heat", 60)
    assert "off_timer_min" not in p
    plan = u.wake_plan(clock.now())
    assert plan.on_at == clock.now() + timedelta(minutes=60)
    assert plan.has_off_time is False
    assert u.timer_minutes("on") == 60
    assert u.timer_minutes("off") is None


def test_node_off_echo_keeps_the_plan_minutes(cfg, registry, scheduler, clock):
    """The node echoes mode=off for the frame that armed an on+off plan; that
    echo must not wipe the plan's "off" minutes (only its off_timers row)."""
    from casatron.mqtt import MqttClient, bind_units, climate_state_topic

    rec = Recorder()
    verifier = Verifier(registry, rec, clock)
    mqtt = MqttClient(cfg.mqtt)
    bind_units(mqtt, registry, verifier, clock)
    client = TestClient(create_app(cfg, registry, verifier, scheduler, clock))
    u = settle(registry, mode="heat")

    assert cmd(client, {"on_timer_min": 60, "off_timer_min": 240}).json()["reason"] == "sent"
    assert (u.timer_minutes("on"), u.timer_minutes("off")) == (60, 240)
    mqtt.dispatch(climate_state_topic(UNIT_ID, "ac", "mode"), "off")

    assert not verifier.is_awaiting(UNIT_ID)
    assert (u.timer_minutes("on"), u.timer_minutes("off")) == (60, 240)
    assert u.wake_plan(clock.now()).has_off_time is True

    # After the start (the AC running on the plan), an off report ends the
    # plan and drops both.
    clock.advance(120 * 60)
    mqtt.dispatch(climate_state_topic(UNIT_ID, "ac", "mode"), "heat")
    mqtt.dispatch(climate_state_topic(UNIT_ID, "ac", "mode"), "off")
    assert (u.timer_minutes("on"), u.timer_minutes("off")) == (None, None)


def test_on_timer_with_mode_wakes_in_that_mode(client, registry, verifier):
    settle(registry, mode="off")
    cmd(client, {"on_timer_min": 60, "mode": "dry"})
    p = payloads(verifier)[0]
    assert (p["mode"], p["wake_mode"]) == ("off", "dry")


def test_on_timer_on_off_unit_wakes_in_last_active_mode(client, registry, verifier):
    u = settle(registry, mode="off")
    u.persist_last_active_mode("heat")
    cmd(client, {"on_timer_min": 30})
    assert payloads(verifier)[0]["wake_mode"] == "heat"


def test_on_and_off_timer_together_one_frame(real, registry, clock):
    client, rec = real
    u = settle(registry, mode="off")
    assert cmd(client, {"on_timer_min": 60, "off_timer_min": 240}).json()["reason"] == "sent"
    (_, p), = rec.sent
    assert (p["mode"], p["on_timer_min"], p["off_timer_min"]) == ("off", 60, 240)
    plan = u.wake_plan(clock.now())
    assert plan.has_off_time is True
    assert plan.off_at == clock.now() + timedelta(minutes=240)
    assert (u.timer_minutes("on"), u.timer_minutes("off")) == (60, 240)


def test_off_timer_running_unit(real, registry, scheduler, clock):
    client, rec = real
    u = settle(registry)
    assert cmd(client, {"off_timer_min": 120}).json()["reason"] == "sent"
    (_, p), = rec.sent
    assert (p["mode"], p["off_timer_min"]) == ("cool", 120)
    assert u.off_timer(clock.now()) == clock.now() + timedelta(minutes=120)
    assert u.timer_minutes("off") == 120
    assert scheduler.armed == []


def test_off_timer_off_unit_turns_on_then_arms(client, registry, verifier, scheduler):
    u = settle(registry, mode="off")
    u.persist_last_active_mode("heat")
    assert cmd(client, {"off_timer_min": 120}).json()["reason"] == "sent"
    (p,) = payloads(verifier)
    assert p["mode"] == "heat"
    assert "off_timer_min" not in p
    assert scheduler.armed == [(UNIT_ID, 120)]


def test_timer_minutes_round_half_up_to_ten(client, registry, verifier):
    settle(registry)
    cmd(client, {"off_timer_min": 45})
    cmd(client, {"off_timer_min": 44})
    assert [p["off_timer_min"] for p in payloads(verifier)] == [50, 40]


def test_explicit_off_with_off_timer_is_a_plain_off(client, registry, verifier, scheduler):
    settle(registry)
    cmd(client, {"mode": "off", "off_timer_min": 60})
    (p,) = payloads(verifier)
    assert p["mode"] == "off"
    assert "off_timer_min" not in p
    assert scheduler.armed == []


def test_cancel_off_timer_running_and_off(client, registry, verifier, clock):
    u = settle(registry)
    assert cmd(client, {"off_timer_min": 0}).json()["reason"] == "sent"
    p = payloads(verifier)[0]
    assert (p["mode"], p["off_timer_min"]) == ("cool", 0)

    u.state["mode"] = "off"
    u.set_off_timer(clock.now() + timedelta(minutes=30))
    assert cmd(client, {"off_timer_min": 0}).json() == {"ok": True, "sent": False,
                                                        "reason": "stored"}
    assert len(verifier.sent) == 1
    assert u.off_timer(clock.now()) is None


def test_cancel_on_timer_before_start(client, registry, verifier, clock):
    u = settle(registry, mode="off")
    u.set_wake_plan(clock.now() + timedelta(hours=1), clock.now() + timedelta(hours=1))
    assert cmd(client, {"on_timer_min": 0}).json()["reason"] == "sent"
    (p,) = payloads(verifier)
    assert p["mode"] == "off"
    assert "on_timer_min" not in p


def test_cancel_on_timer_with_nothing_armed_clears_the_record(client, registry, verifier,
                                                              store, clock):
    settle(registry, mode="off")
    assert cmd(client, {"on_timer_min": 0}).json()["reason"] == "stored"
    assert verifier.sent == []
    assert store.get_wake_plan(UNIT_ID) is None


def test_cancel_on_timer_after_start_sends_nothing(client, registry, verifier, clock):
    # The AC already started itself; nothing is left to cancel.
    u = settle(registry)
    u.set_wake_plan(clock.now() - timedelta(hours=1), clock.now() + timedelta(hours=2))
    assert cmd(client, {"on_timer_min": 0}).json()["reason"] == "no change"
    assert verifier.sent == []
    assert u.wake_plan(clock.now()) is not None


# --- validation -------------------------------------------------------------


def test_fan_special_mutually_exclusive(tmp_path, store, verifier, scheduler, clock):
    cfg = load(tmp_path, ALL_FEATURES)
    reg = Registry(cfg, store)
    client = TestClient(create_app(cfg, reg, verifier, scheduler, clock))
    settle(reg, powerful=True)
    assert cmd(client, {"econo": True}).json()["reason"] == "sent"
    p = payloads(verifier)[0]
    assert (p["econo"], p["powerful"], p["breeze"]) == (True, False, False)
    assert cmd(client, {"econo": True, "breeze": True}).status_code == 422


def test_feature_not_enabled_is_422(client, registry, verifier):
    settle(registry)
    resp = cmd(client, {"powerful": True})
    assert resp.status_code == 422
    assert "powerful" in resp.json()["detail"]
    assert verifier.sent == []


@pytest.mark.parametrize("body", [
    {"target_c": 31},
    {"target_c": 15},
    {"target_c": "22"},
    {"target_c": True},
    {"fan": "x"},
    {"mode": "banana"},
    {"swing": "diagonal"},
    {"power": "off"},
    {"quiet": "yes"},
    {"off_timer_min": 5},
    {"off_timer_min": 1441},
    {"off_timer_min": 30.5},
    {"on_timer_min": True},
    {"on_timer_min": 120, "off_timer_min": 60},
    {"wake_mode": "cool"},
    {"nope": 1},
    {},
    [],
])
def test_bad_input_422(client, registry, verifier, scheduler, body):
    settle(registry)
    resp = cmd(client, body)
    assert resp.status_code == 422
    assert "detail" in resp.json()
    assert verifier.sent == []
    assert scheduler.armed == []


def test_turbo_refused_until_node_reports_extras(client, registry, verifier):
    u = settle(registry)
    resp = cmd(client, {"fan": "turbo"})
    assert resp.status_code == 422
    assert resp.json()["detail"] == (
        "turbo needs the casita firmware that reports extras; reflash first")
    u.extras_seen = True
    assert cmd(client, {"fan": "turbo"}).json()["reason"] == "sent"
    assert payloads(verifier)[0]["fan"] == "turbo"


def test_unknown_unit_404(client):
    assert cmd(client, {"mode": "cool"}, unit_id="nope").status_code == 404


@pytest.mark.parametrize("matter", ["", "matter: {enabled: false}\n"])
def test_bridge_routes_404_when_matter_disabled(tmp_path, store, verifier, scheduler, clock,
                                                matter):
    cfg = load(tmp_path, matter=matter)
    client = TestClient(create_app(cfg, Registry(cfg, store), verifier, scheduler, clock))
    assert cmd(client, {"mode": "cool"}).status_code == 404
    assert verifier.sent == []

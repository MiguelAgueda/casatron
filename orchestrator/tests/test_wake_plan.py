"""Wake plan: the AC's own on+off timers armed on one bedtime frame.

Covers the timing math (casatron.wake), the persisted record (store,
registry, Verifier.send), the scheduler standing aside, and the web API.
"""
from __future__ import annotations

from datetime import datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from casatron.registry import TempReading
from casatron.scheduler import Scheduler, evaluate_on
from casatron.store import Store
from casatron.verify import Verifier
from casatron.wake import plan_minutes
from casatron.web import create_app, unit_json

UNIT_ID = "casita-1"
LA = ZoneInfo("America/Los_Angeles")


def local(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=LA)


class Recorder:
    def __init__(self):
        self.sent: list[tuple[str, dict]] = []

    def __call__(self, unit, payload):
        self.sent.append((unit.id, dict(payload)))

    # Duck-types both the verifier's publish_fn and the scheduler/web verifier.
    def send(self, unit, payload):
        self.sent.append((unit.id, dict(payload)))

    def tick(self, now):
        pass

    def is_awaiting(self, unit_id):
        return False


class StubScheduler:
    def reset_unit(self, unit_id):
        pass

    def arm_off_timer(self, unit_id, minutes, delay_s):
        pass


# --- timing math -----------------------------------------------------------


def test_minutes_from_bedtime():
    now = local(2026, 11, 8, 23, 30)
    assert plan_minutes(dtime(5, 0), dtime(9, 0), now, LA) == (330, 570)


def test_minutes_round_to_nearest_step_half_up():
    # 05:00 from 23:37 is 323 min -> 320 (04:57); from 23:35 it is 325 -> 330.
    assert plan_minutes(dtime(5), dtime(9), local(2026, 11, 8, 23, 37), LA)[0] == 320
    assert plan_minutes(dtime(5), dtime(9), local(2026, 11, 8, 23, 35), LA)[0] == 330


def test_off_time_is_the_next_one_after_the_on_time():
    # Armed at 06:00 for "on 07:00, off 05:00": off is tomorrow's 05:00.
    now = local(2026, 11, 8, 6, 0)
    on_min, off_min = plan_minutes(dtime(7), dtime(5), now, LA)
    assert on_min == 60
    assert off_min == 23 * 60


def test_after_midnight_arm_uses_todays_times():
    now = local(2026, 11, 9, 2, 0)
    assert plan_minutes(dtime(5), dtime(9), now, LA) == (180, 420)


def test_dst_fall_back_night_counts_real_minutes():
    # 2026-11-01: clocks fall back at 02:00. 23:00 -> 05:00 is 7 real hours.
    now = local(2026, 10, 31, 23, 0)
    assert plan_minutes(dtime(5), dtime(9), now, LA) == (7 * 60, 11 * 60)


@pytest.mark.parametrize("on_t,off_t,now", [
    (dtime(4), dtime(4), local(2026, 11, 8, 22, 0)),     # same time
    (dtime(22, 4), dtime(23), local(2026, 11, 8, 22, 0)),  # on 4 min away
    (dtime(21), dtime(20), local(2026, 11, 8, 22, 0)),   # off ~46 h away
])
def test_rejects_what_the_ac_cannot_hold(on_t, off_t, now):
    with pytest.raises(ValueError):
        plan_minutes(on_t, off_t, now, LA)


# --- persistence and the verifier's record ---------------------------------


def test_wake_plan_survives_reopen(tmp_path):
    path = tmp_path / "c.db"
    on_at = datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc)
    s = Store(path)
    s.set_wake_plan(UNIT_ID, on_at, on_at + timedelta(hours=4))
    s.close()
    s = Store(path)
    assert s.get_wake_plan(UNIT_ID) == (on_at, on_at + timedelta(hours=4))
    s.clear_wake_plan(UNIT_ID)
    assert s.get_wake_plan(UNIT_ID) is None


def test_send_records_the_plan_not_an_off_timer(registry, clock):
    u = registry.get(UNIT_ID)
    u.state = {"mode": "off"}
    u.set_off_timer(clock.now() + timedelta(hours=1))
    v = Verifier(registry, Recorder(), clock)

    v.send(u, {"mode": "off", "wake_mode": "cool", "on_timer_min": 330, "off_timer_min": 570})

    plan = u.wake_plan(clock.now())
    assert plan.on_at == clock.now() + timedelta(minutes=330)
    assert plan.off_at == clock.now() + timedelta(minutes=570)
    assert u.off_timer(clock.now()) is None  # no "Off at" while the unit is off


def test_the_plan_frame_awaits_only_the_climate_fields(registry, clock):
    u = registry.get(UNIT_ID)
    u.state = {"mode": "off", "target_c": 22.0, "fan": "auto", "swing": "off"}
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(u, {"mode": "off", "target_c": 22.0, "fan": "auto", "wake_mode": "cool",
               "on_timer_min": 330, "off_timer_min": 570})

    assert not v.is_awaiting(UNIT_ID)  # wake_mode and the timers never echo
    assert pub.sent[0][1]["wake_mode"] == "cool"


def _armed(registry, clock, state_mode="off"):
    u = registry.get(UNIT_ID)
    u.state = {"mode": state_mode}
    u.set_wake_plan(clock.now() + timedelta(hours=5), clock.now() + timedelta(hours=9))
    return u, Verifier(registry, Recorder(), clock)


def test_manual_off_ends_the_plan(registry, clock):
    # An OFF goes out as the extended frame with zero timers: the AC's cancel.
    u, v = _armed(registry, clock)
    v.send(u, {"mode": "off"})
    assert u.wake_plan(clock.now()) is None


def test_a_fan_tap_while_off_ends_the_plan(registry, clock):
    # While off, every frame is an OFF frame, so it cancels the timers too.
    u, v = _armed(registry, clock)
    v.send(u, {"fan": "low"})
    assert u.wake_plan(clock.now()) is None


def test_manual_on_before_the_start_ends_the_plan(registry, clock):
    u, v = _armed(registry, clock)
    v.send(u, {"mode": "cool"})
    assert u.wake_plan(clock.now()) is None


def test_a_short_frame_after_the_start_keeps_the_plan(registry, clock):
    u, v = _armed(registry, clock, state_mode="cool")
    v.send(u, {"fan": "low"})
    assert u.wake_plan(clock.now()) is not None


def test_an_off_timer_frame_replaces_the_plan(registry, clock):
    u, v = _armed(registry, clock, state_mode="cool")
    v.send(u, {"mode": "cool", "off_timer_min": 60})
    assert u.wake_plan(clock.now()) is None
    assert u.off_timer(clock.now()) is not None


def test_plan_hidden_once_its_off_time_passes(registry, clock):
    u, _ = _armed(registry, clock)
    clock.advance(9 * 3600)
    assert u.wake_plan(clock.now()) is None


# --- the scheduler stands aside --------------------------------------------


def test_on_job_skipped_while_plan_armed(registry, clock):
    u, _ = _armed(registry, clock)
    u.temp = TempReading(30.0, clock.now())  # gate would pass
    d = evaluate_on(u, clock.now())
    assert d.action == "skipped"
    assert "wake plan" in d.reason


def test_startup_missed_off_skipped_while_plan_running(registry, store, clock, cfg):
    """A deploy at 05:00 while the AC runs on its own timer must not chime."""
    u = registry.get(UNIT_ID)
    store.set_last_mode(UNIT_ID, "cool")
    clock.set(local(2026, 8, 26, 12, 0))  # inside the 07:00-22:30 off period
    u.set_wake_plan(clock.now() - timedelta(hours=1), clock.now() + timedelta(hours=3))
    verifier = Recorder()

    Scheduler(registry, verifier, store, clock, cfg.timezone).startup()

    assert verifier.sent == []


def test_schedule_followup_skipped_while_plan_armed(registry, store, clock, cfg):
    u = registry.get(UNIT_ID)
    verifier = Recorder()
    sch = Scheduler(registry, verifier, store, clock, cfg.timezone)
    sch._followups.append((clock.now(), UNIT_ID, None))
    u.set_wake_plan(clock.now() + timedelta(hours=5), clock.now() + timedelta(hours=9))

    sch.tick(clock.now())

    assert verifier.sent == []


# --- web API ---------------------------------------------------------------


@pytest.fixture
def web(cfg, registry, clock):
    verifier = Recorder()
    client = TestClient(create_app(cfg, registry, verifier, StubScheduler(), clock))
    return client, verifier


def test_arm_sends_one_off_frame_with_both_timers(web, registry, clock):
    client, verifier = web
    clock.set(local(2026, 11, 8, 23, 30))
    registry.get(UNIT_ID).state = {"mode": "off"}

    resp = client.post(f"/api/units/{UNIT_ID}/wake_plan",
                       json={"on_time": "05:00", "off_time": "09:00"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["on_at"] == (clock.now() + timedelta(minutes=330)).isoformat()
    assert body["off_at"] == (clock.now() + timedelta(minutes=570)).isoformat()
    assert body["turned_off"] is False
    assert verifier.sent == [(UNIT_ID, {
        "mode": "off", "target_c": 22.0, "fan": "auto", "wake_mode": "cool",
        "on_timer_min": 330, "off_timer_min": 570,
    })]
    assert registry.get(UNIT_ID).wake_plan_settings() == {
        "on_time": "05:00", "off_time": "09:00", "mode": "cool", "setpoint_c": 22.0, "fan": "auto",
    }


def test_arm_with_its_own_start_settings(web, registry):
    client, verifier = web
    registry.get(UNIT_ID).state = {"mode": "off"}
    resp = client.post(f"/api/units/{UNIT_ID}/wake_plan", json={
        "on_time": "05:00", "off_time": "09:00", "mode": "heat", "target_c": 25, "fan": "low",
    })
    assert resp.status_code == 200
    frame = verifier.sent[0][1]
    assert (frame["wake_mode"], frame["target_c"], frame["fan"]) == ("heat", 25.0, "low")
    # The schedule is left alone; the row remembers what was armed.
    sched = registry.get(UNIT_ID).effective_schedule()
    assert (sched.mode, sched.setpoint_c, sched.fan) == ("cool", 22.0, "auto")
    s = registry.get(UNIT_ID).wake_plan_settings()
    assert (s["mode"], s["setpoint_c"], s["fan"]) == ("heat", 25.0, "low")


def test_settings_left_out_keep_the_last_armed(web, registry):
    client, verifier = web
    client.post(f"/api/units/{UNIT_ID}/wake_plan", json={
        "on_time": "05:00", "off_time": "09:00", "mode": "heat", "target_c": 25, "fan": "low",
    })
    client.post(f"/api/units/{UNIT_ID}/wake_plan", json={"on_time": "05:00", "off_time": "09:00"})
    frame = verifier.sent[1][1]
    assert (frame["wake_mode"], frame["target_c"], frame["fan"]) == ("heat", 25.0, "low")


def test_arm_while_running_reports_turning_off(web, registry):
    client, verifier = web
    registry.get(UNIT_ID).state = {"mode": "cool"}
    resp = client.post(f"/api/units/{UNIT_ID}/wake_plan",
                       json={"on_time": "05:00", "off_time": "09:00"})
    assert resp.json()["turned_off"] is True
    assert verifier.sent[0][1]["mode"] == "off"


def test_arm_normalizes_and_remembers_times(web, registry):
    client, _ = web
    client.post(f"/api/units/{UNIT_ID}/wake_plan", json={"on_time": "5:5", "off_time": "9:00"})
    s = registry.get(UNIT_ID).wake_plan_settings()
    assert (s["on_time"], s["off_time"]) == ("05:05", "09:00")


@pytest.mark.parametrize("body", [
    {"on_time": "05:00"},
    {"on_time": "25:00", "off_time": "09:00"},
    {"on_time": "05:00", "off_time": "05:00"},
    {"on_time": 4, "off_time": "09:00"},
    {"on_time": "05:00", "off_time": "09:00", "mode": "dry"},
    {"on_time": "05:00", "off_time": "09:00", "fan": "turbo"},
    {"on_time": "05:00", "off_time": "09:00", "target_c": 40},
    {"on_time": "05:00", "off_time": "09:00", "target_c": "22"},
    {"on_time": "05:00", "off_time": "09:00", "target_c": True},
    [],
])
def test_arm_rejects_bad_bodies(web, body):
    client, verifier = web
    assert client.post(f"/api/units/{UNIT_ID}/wake_plan", json=body).status_code == 422
    assert verifier.sent == []


def test_command_rejects_timer_fields(web):
    client, verifier = web
    for field in ("on_timer_min", "wake_mode"):
        resp = client.post(f"/api/units/{UNIT_ID}/command", json={"mode": "off", field: 1})
        assert resp.status_code == 422
    assert verifier.sent == []


def test_unit_json_before_and_after_the_start(registry, clock):
    u = registry.get(UNIT_ID)
    on_at, off_at = clock.now() + timedelta(hours=5), clock.now() + timedelta(hours=9)
    u.set_wake_plan(on_at, off_at)

    before = unit_json(u, clock.now())
    assert before["wake_plan"] == {"on_at": on_at.isoformat(), "off_at": off_at.isoformat()}
    assert before["off_timer_at"] is None

    clock.advance(6 * 3600)
    after = unit_json(u, clock.now())
    assert after["wake_plan"] is None
    assert after["off_timer_at"] == off_at.isoformat()

    assert after["wake_plan_settings"] == {
        "on_time": "05:00", "off_time": "09:00", "mode": "cool", "setpoint_c": 22.0, "fan": "auto",
    }


def test_wake_plan_without_off_time_shows_on_only(registry, clock):
    """An on timer by itself (the bridge's On timer) is a plan with no off time."""
    u = registry.get(UNIT_ID)
    u.state = {"mode": "off"}
    v = Verifier(registry, Recorder(), clock)

    v.send(u, {"mode": "off", "wake_mode": "cool", "on_timer_min": 60})

    plan = u.wake_plan(clock.now())
    assert plan.has_off_time is False
    data = unit_json(u, clock.now())
    assert data["wake_plan"] == {"on_at": (clock.now() + timedelta(minutes=60)).isoformat(),
                                 "off_at": None}
    assert (u.timer_minutes("on"), u.timer_minutes("off")) == (60, None)

    clock.advance(61 * 60)  # it started itself: no plan, no "Off at"
    after = unit_json(u, clock.now())
    assert after["wake_plan"] is None
    assert after["off_timer_at"] is None


def test_timer_minutes_follow_the_records(registry, clock):
    u = registry.get(UNIT_ID)
    u.state = {"mode": "off"}
    v = Verifier(registry, Recorder(), clock)

    v.send(u, {"mode": "off", "wake_mode": "cool", "on_timer_min": 330, "off_timer_min": 570})
    assert (u.timer_minutes("on"), u.timer_minutes("off")) == (330, 570)
    v.send(u, {"mode": "off"})  # the AC's cancel shape
    assert (u.timer_minutes("on"), u.timer_minutes("off")) == (None, None)

    u.state = {"mode": "cool"}
    v.send(u, {"mode": "cool", "off_timer_min": 120})
    assert (u.timer_minutes("on"), u.timer_minutes("off")) == (None, 120)
    v.send(u, {"fan": "low"})  # a short frame leaves the AC counting down
    assert u.timer_minutes("off") == 120
    v.send(u, {"mode": "cool", "off_timer_min": 0})
    assert u.timer_minutes("off") is None
    v.send(u, {"mode": "cool", "off_timer_min": 60})
    u.clear_off_timer()  # e.g. the node reported off when the timer elapsed
    assert u.timer_minutes("off") is None


def test_cancel_before_start_sends_one_off(web, registry, clock):
    client, verifier = web
    u = registry.get(UNIT_ID)
    u.set_wake_plan(clock.now() + timedelta(hours=5), clock.now() + timedelta(hours=9))
    assert client.delete(f"/api/units/{UNIT_ID}/wake_plan").json() == {"ok": True}
    assert verifier.sent == [(UNIT_ID, {"mode": "off"})]


def test_cancel_after_start_keeps_running(web, registry, clock):
    client, verifier = web
    u = registry.get(UNIT_ID)
    u.state = {"mode": "cool"}
    u.set_wake_plan(clock.now() - timedelta(hours=1), clock.now() + timedelta(hours=3))
    client.delete(f"/api/units/{UNIT_ID}/wake_plan")
    assert verifier.sent == [(UNIT_ID, {"mode": "cool", "off_timer_min": 0})]


def test_cancel_with_nothing_armed_sends_nothing(web):
    client, verifier = web
    assert client.delete(f"/api/units/{UNIT_ID}/wake_plan").status_code == 200
    assert verifier.sent == []


def test_wake_plan_unknown_unit_404(web):
    client, _ = web
    assert client.post("/api/units/nope/wake_plan",
                       json={"on_time": "05:00", "off_time": "09:00"}).status_code == 404
    assert client.delete("/api/units/nope/wake_plan").status_code == 404

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from casatron.config import load_config
from casatron.evening import evening_for, target_at
from casatron.ladder import OFF_PAYLOAD, on_payload, step_up
from casatron.light_controller import (
    GLIDE_INTERVAL_S,
    RESUME_TRANSITION_S,
    STARTUP_SETTLE_S,
    STEP_TRANSITION_S,
    LightController,
)
from casatron.lights import LightRegistry
from casatron.store import Store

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
ALLOWED_KEYS = {"state", "brightness", "color_temp", "transition"}


def local(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=LA)


class Rig:
    def __init__(self, lcfg, store, clock):
        self.lcfg = lcfg
        self.store = store
        self.calls: list[tuple[str, dict]] = []
        self.clock = clock
        clock.set(local(2026, 11, 5, 12, 0))
        self.registry = LightRegistry(lcfg, store)
        self.g = self.registry.get(GID)
        self.ctl = self.new_controller()
        self.L = self.g.effective_ladder()
        self.ev = evening_for(self.clock.now(), lcfg.location, self.g.effective_schedule(), LA)

    def new_controller(self):
        return LightController(
            self.registry, lambda g, p: self.calls.append((g.id, p)),
            self.clock, LA, self.lcfg.location)

    def tick_at(self, t):
        self.clock.set(t)
        self.ctl.tick(t)

    def tick_range(self, start, end, step_s=1):
        t = start
        while t <= end:
            self.tick_at(t)
            t += timedelta(seconds=step_s)

    def turn_on(self):
        self.tick_at(self.ev.on_at)
        assert len(self.calls) == 1
        self.calls.clear()


@pytest.fixture
def lcfg(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text(LIGHTS_YAML)
    return load_config(p)


@pytest.fixture
def rig(lcfg, store, clock):
    return Rig(lcfg, store, clock)


# -- turn-on ---------------------------------------------------------------


def test_turns_on_at_on_at_bright(rig):
    rig.tick_at(rig.ev.on_at)
    assert rig.calls == [(GID, on_payload(rig.L, 1.0, 2.0))]
    g = rig.g
    assert g.last_turn_on_day == date(2026, 11, 5) and g.mode == "schedule" and g.last_on
    assert g.last_position == 1.0


def test_nothing_before_on_at(rig):
    rig.tick_range(rig.ev.on_at - timedelta(minutes=5), rig.ev.on_at - timedelta(seconds=1))
    assert rig.calls == []


def test_no_turn_on_twice_same_day(rig):
    rig.turn_on()
    rig.tick_at(rig.ev.on_at + timedelta(seconds=1))
    rig.tick_at(rig.ev.on_at + timedelta(seconds=60))
    assert rig.calls == []


def test_glide_publishes_every_120s_aiming_ahead(rig):
    rig.turn_on()
    rig.tick_range(rig.ev.on_at + timedelta(seconds=1), rig.ev.on_at + timedelta(seconds=119))
    assert rig.calls == []
    t = rig.ev.on_at + timedelta(seconds=120)
    rig.tick_at(t)
    expected = target_at(rig.ev, rig.ev.on_at + timedelta(seconds=240)).position
    assert rig.calls == [(GID, on_payload(rig.L, expected, 120))]
    assert rig.g.last_position == pytest.approx(expected)
    rig.calls.clear()
    rig.tick_range(t + timedelta(seconds=1), t + timedelta(seconds=120))
    assert len(rig.calls) == 1
    assert rig.calls[0][1]["transition"] == GLIDE_INTERVAL_S


def test_glide_brightness_and_warmth_fall_monotonically(rig):
    rig.turn_on()
    rig.tick_range(rig.ev.on_at, rig.ev.end_at + timedelta(minutes=10), step_s=30)
    ons = [p for _, p in rig.calls]
    assert len(ons) > 50
    assert all(a["brightness"] >= b["brightness"] for a, b in zip(ons, ons[1:]))
    assert all(a["color_temp"] <= b["color_temp"] for a, b in zip(ons, ons[1:]))
    assert ons[-1] == on_payload(rig.L, 0.0, 120)


def test_hold_after_end_publishes_once_then_nothing(rig):
    rig.turn_on()
    end = rig.ev.end_at
    for s in (0, 120, 240):
        rig.tick_at(end + timedelta(seconds=s))
    assert rig.calls == [(GID, on_payload(rig.L, 0.0, 120))]


def test_turn_on_clears_manual(rig):
    rig.ctl.command(GID, local(2026, 11, 5, 15, 0), state="on")
    assert rig.g.mode == "manual" and rig.g.manual_source == "ui"
    rig.calls.clear()
    rig.tick_at(rig.ev.on_at)
    assert rig.calls == [(GID, on_payload(rig.L, 1.0, RESUME_TRANSITION_S))]
    assert rig.g.mode == "schedule"
    assert rig.g.manual_since is None and rig.g.manual_source is None


def test_turn_on_even_if_owner_turned_lights_off_earlier(rig):
    rig.ctl.command(GID, local(2026, 11, 5, 15, 0), state="off")
    rig.calls.clear()
    rig.tick_at(rig.ev.on_at)
    assert rig.calls == [(GID, on_payload(rig.L, 1.0, RESUME_TRANSITION_S))]


def test_no_turn_on_when_disabled_or_suspended(rig):
    rig.g.update_schedule({"enabled": False})
    rig.tick_range(rig.ev.on_at, rig.ev.on_at + timedelta(minutes=5), step_s=10)
    assert rig.calls == []
    rig.g.update_schedule({"enabled": True})
    rig.g.suspend_until(local(2026, 11, 7, 0, 0))
    rig.tick_range(rig.ev.on_at, rig.ev.end_at + timedelta(minutes=5), step_s=60)
    assert rig.calls == []
    assert rig.g.last_turn_on_day is None


def test_no_glide_while_suspended(rig):
    rig.turn_on()
    rig.g.suspend_until(local(2026, 11, 7, 0, 0))
    rig.tick_range(rig.ev.on_at, rig.ev.on_at + timedelta(minutes=30), step_s=10)
    assert rig.calls == []


def test_missed_turn_on_fires_before_end_not_after(rig, lcfg):
    late = rig.ev.on_at + timedelta(minutes=60)
    rig.tick_at(late)
    assert rig.calls == [(GID, on_payload(rig.L, target_at(rig.ev, late).position,
                                          RESUME_TRANSITION_S))]
    assert rig.g.last_turn_on_day == date(2026, 11, 5)

    # Ruling R6: a fresh controller (fresh store, last_turn_on_day=None)
    # ticking at end_at+1m publishes nothing.
    other = Store(":memory:")
    try:
        r2 = Rig(lcfg, other, rig.clock)
        assert r2.g.last_turn_on_day is None
        r2.tick_range(r2.ev.end_at + timedelta(minutes=1),
                      r2.ev.end_at + timedelta(minutes=10), step_s=10)
        r2.tick_at(local(2026, 11, 6, 3, 0))
        assert r2.calls == []
        assert r2.g.last_turn_on_day is None
    finally:
        other.close()


# -- remote ----------------------------------------------------------------


def test_remote_up_mid_glide_stops_glide(rig):
    """Review Focus 1: a remote press during a glide must win."""
    rig.turn_on()
    t = rig.ev.on_at + timedelta(minutes=30)
    rig.tick_range(rig.ev.on_at, t, step_s=10)
    rig.calls.clear()
    before = rig.g.last_position
    rig.ctl.on_remote(GID, "up", t)
    p = step_up(before, rig.L.steps)
    assert rig.calls == [(GID, on_payload(rig.L, p, 0.4))]
    assert rig.g.mode == "manual" and rig.g.manual_source == "remote"
    assert rig.g.manual_since == t
    assert rig.g.last_position == p
    rig.calls.clear()
    rig.tick_range(t, rig.ev.on_at + timedelta(minutes=40))
    assert rig.calls == []


def test_up_when_off_turns_on_at_last_position_without_step(rig):
    rig.g.set_runtime(last_on=False, last_position=0.4)
    t = local(2026, 11, 5, 22, 0)
    rig.ctl.on_remote(GID, "up", t)
    assert rig.calls == [(GID, on_payload(rig.L, 0.4, STEP_TRANSITION_S))]
    assert rig.g.last_on is True and rig.g.last_position == 0.4
    assert rig.g.mode == "manual" and rig.g.manual_source == "remote"


def test_down_at_bottom_stays_at_bottom(rig):
    rig.g.set_runtime(last_on=True, last_position=0.0)
    rig.ctl.on_remote(GID, "down", local(2026, 11, 5, 22, 0))
    assert rig.calls == [(GID, on_payload(rig.L, 0.0, STEP_TRANSITION_S))]
    assert rig.g.last_position == 0.0


def test_up_at_top_stays_at_top(rig):
    rig.g.set_runtime(last_on=True, last_position=1.0)
    rig.ctl.on_remote(GID, "up", local(2026, 11, 5, 22, 0))
    assert rig.calls == [(GID, on_payload(rig.L, 1.0, STEP_TRANSITION_S))]


def test_power_action_enters_manual_without_publishing(rig):
    rig.turn_on()
    t = rig.ev.on_at + timedelta(minutes=5)
    rig.ctl.on_remote(GID, "power", t)
    assert rig.calls == []
    assert rig.g.mode == "manual" and rig.g.manual_source == "remote"
    rig.tick_range(t, t + timedelta(minutes=10), step_s=10)
    assert rig.calls == []


def test_remote_resume_is_back_to_schedule(rig):
    rig.turn_on()
    t = rig.ev.on_at + timedelta(minutes=30)
    rig.ctl.on_remote(GID, "down", t)
    rig.calls.clear()
    rig.ctl.on_remote(GID, "resume", t)
    assert rig.calls == [(GID, on_payload(rig.L, target_at(rig.ev, t).position,
                                          RESUME_TRANSITION_S))]
    assert rig.g.mode == "schedule"


def test_unknown_remote_action_is_ignored(rig):
    rig.ctl.on_remote(GID, "brightness_move_up", local(2026, 11, 5, 18, 0))
    assert rig.calls == [] and rig.g.mode == "schedule"


# -- reported group state ---------------------------------------------------


def test_own_echo_does_not_enter_manual(rig):
    """Review Focus 2: Casatron's own ON echo is not an external change."""
    rig.turn_on()
    rig.ctl.on_group_state(GID, True, rig.ev.on_at + timedelta(seconds=1))
    assert rig.g.mode == "schedule"
    rig.tick_at(rig.ev.on_at + timedelta(seconds=120))
    assert len(rig.calls) == 1


def test_own_off_echo_does_not_enter_manual(rig):
    rig.g.set_runtime(last_on=True)
    t = local(2026, 11, 5, 15, 0)
    rig.ctl.resume(GID, t)
    assert rig.calls == [(GID, OFF_PAYLOAD)]
    rig.ctl.on_group_state(GID, False, t)
    assert rig.g.mode == "schedule"


def test_external_off_enters_manual_and_glide_stops(rig):
    rig.turn_on()
    t = rig.ev.on_at + timedelta(minutes=10)
    rig.ctl.on_group_state(GID, False, t)
    assert rig.g.mode == "manual" and rig.g.manual_source == "external"
    assert rig.g.last_on is False
    rig.tick_range(t, rig.ev.end_at + timedelta(minutes=5), step_s=10)
    assert rig.calls == []


def test_external_on_enters_manual(rig):
    t = local(2026, 11, 5, 15, 0)
    rig.ctl.on_group_state(GID, True, t)
    assert rig.g.mode == "manual" and rig.g.manual_source == "external"
    assert rig.g.last_on is True


def test_state_in_manual_updates_last_on_only(rig):
    rig.ctl.on_remote(GID, "power", local(2026, 11, 5, 15, 0))
    rig.ctl.on_group_state(GID, True, local(2026, 11, 5, 15, 1))
    assert rig.g.manual_source == "remote" and rig.g.last_on is True


def test_restart_with_lights_off_after_turn_on_is_manual(rig):
    rig.g.set_runtime(last_turn_on_day=date(2026, 11, 5), last_on=True, last_position=0.8)
    ctl = rig.new_controller()
    t = rig.ev.on_at + timedelta(minutes=60)
    ctl.on_group_state(GID, False, t)
    assert rig.g.mode == "manual" and rig.g.manual_source == "external"
    ctl.tick(t)
    ctl.tick(t + timedelta(minutes=5))
    assert rig.calls == []


def test_restart_in_schedule_with_lights_on_resumes_glide(rig):
    rig.g.set_runtime(last_turn_on_day=date(2026, 11, 5), last_on=True, last_position=0.8)
    ctl = rig.new_controller()
    t = rig.ev.on_at + timedelta(minutes=60)
    ctl.on_group_state(GID, True, t)
    ctl.tick(t)
    ahead = target_at(rig.ev, t + timedelta(seconds=120)).position
    assert rig.calls == [(GID, on_payload(rig.L, ahead, 120))]


def test_restart_without_group_state_does_not_glide(rig):
    """Retained Z2M state may never arrive; persisted last_on is not enough."""
    rig.g.set_runtime(mode="schedule", last_turn_on_day=date(2026, 11, 5),
                      last_on=True, last_position=0.0)
    ctl = rig.new_controller()
    t = local(2026, 11, 6, 3, 0)
    ctl.tick(t)
    ctl.tick(t + timedelta(minutes=5))
    assert rig.calls == []
    ctl.on_group_state(GID, True, t + timedelta(minutes=6))
    assert rig.g.mode == "schedule"
    ctl.tick(t + timedelta(minutes=6))
    assert rig.calls == [(GID, on_payload(rig.L, 0.0, 120))]


def test_late_turn_on_skipped_if_owner_acted_this_evening(rig):
    # Casatron missed on_at; the owner pressed Off on the UI after on_at.
    acted = rig.ev.on_at + timedelta(minutes=10)
    rig.ctl.command(GID, acted, state="off")
    rig.calls.clear()
    rig.tick_range(rig.ev.on_at + timedelta(minutes=20),
                   rig.ev.on_at + timedelta(minutes=25), step_s=10)
    assert rig.calls == []
    assert rig.g.mode == "manual" and rig.g.manual_since == acted
    assert rig.g.last_turn_on_day == date(2026, 11, 5)


def test_late_turn_on_still_clears_manual_from_before_on_at(rig):
    rig.ctl.command(GID, local(2026, 11, 5, 15, 0), state="off")
    rig.calls.clear()
    late = rig.ev.on_at + timedelta(minutes=20)
    rig.tick_at(late)
    assert rig.calls == [(GID, on_payload(rig.L, target_at(rig.ev, late).position,
                                          RESUME_TRANSITION_S))]
    assert rig.g.mode == "schedule"


# -- resume ----------------------------------------------------------------


def test_resume_before_on_at_turns_off(rig):
    rig.ctl.command(GID, local(2026, 11, 5, 14, 0), state="on")
    rig.calls.clear()
    t = local(2026, 11, 5, 15, 0)
    rig.ctl.resume(GID, t)
    assert rig.calls == [(GID, OFF_PAYLOAD)]
    assert rig.g.mode == "schedule" and rig.g.manual_source is None
    assert rig.g.last_on is False and rig.g.last_turn_on_day is None
    # The evening still starts at turn-on.
    rig.tick_at(rig.ev.on_at)
    assert rig.calls[-1] == (GID, on_payload(rig.L, 1.0, RESUME_TRANSITION_S))


def test_resume_during_glide_turns_on_at_glide_position(rig):
    rig.g.set_runtime(mode="manual", manual_source="ui", last_on=False)
    t = rig.ev.on_at + timedelta(minutes=45)
    rig.ctl.resume(GID, t)
    pos = target_at(rig.ev, t).position
    assert rig.calls == [(GID, on_payload(rig.L, pos, RESUME_TRANSITION_S))]
    assert rig.g.mode == "schedule" and rig.g.last_on is True
    assert rig.g.last_turn_on_day == date(2026, 11, 5)
    # R5: the glide timer restarts at resume.
    rig.calls.clear()
    rig.tick_range(t, t + timedelta(seconds=119))
    assert rig.calls == []
    rig.tick_at(t + timedelta(seconds=120))
    assert len(rig.calls) == 1


def test_resume_at_1am_turns_on_soft(rig):
    t = local(2026, 11, 6, 1, 0)
    rig.ctl.resume(GID, t)
    assert rig.calls == [(GID, on_payload(rig.L, 0.0, 2.0))]
    assert rig.g.last_turn_on_day == date(2026, 11, 5)


def test_resume_while_suspended_publishes_nothing_but_mode_schedule(rig):
    rig.g.set_runtime(mode="manual", manual_source="remote")
    rig.g.suspend_until(local(2026, 11, 7, 0, 0))
    rig.ctl.resume(GID, rig.ev.on_at + timedelta(minutes=30))
    assert rig.calls == []
    assert rig.g.mode == "schedule" and rig.g.manual_source is None


def test_resume_while_disabled_publishes_nothing(rig):
    rig.g.set_runtime(mode="manual", manual_source="remote")
    rig.g.update_schedule({"enabled": False})
    rig.ctl.resume(GID, rig.ev.on_at + timedelta(minutes=30))
    assert rig.calls == []
    assert rig.g.mode == "schedule"


# -- UI commands -----------------------------------------------------------


def test_ui_step_and_state_commands(rig):
    t = local(2026, 11, 5, 19, 0)
    rig.ctl.command(GID, t, step=10)
    assert rig.calls == [(GID, on_payload(rig.L, 1.0, STEP_TRANSITION_S))]
    assert rig.g.mode == "manual" and rig.g.manual_source == "ui"
    assert rig.g.last_on is True and rig.g.last_position == 1.0
    rig.ctl.command(GID, t, step=1)
    assert rig.calls[-1] == (GID, on_payload(rig.L, 0.0, STEP_TRANSITION_S))
    rig.ctl.command(GID, t, delta=1)
    assert rig.calls[-1] == (GID, on_payload(rig.L, step_up(0.0, 10), STEP_TRANSITION_S))
    rig.ctl.command(GID, t, state="off")
    assert rig.calls[-1] == (GID, OFF_PAYLOAD)
    assert rig.g.last_on is False
    rig.ctl.command(GID, t, state="on")
    assert rig.calls[-1] == (GID, on_payload(rig.L, step_up(0.0, 10), STEP_TRANSITION_S))
    assert rig.g.last_on is True
    assert rig.g.manual_source == "ui"


def test_command_requires_exactly_one_argument(rig):
    t = local(2026, 11, 5, 19, 0)
    for kwargs in ({}, {"step": 3, "delta": 1}, {"step": 3, "state": "on"},
                   {"delta": 1, "state": "off"}):
        with pytest.raises(ValueError):
            rig.ctl.command(GID, t, **kwargs)
    for kwargs in ({"step": 0}, {"step": 11}, {"delta": 0}, {"state": "dim"}):
        with pytest.raises(ValueError):
            rig.ctl.command(GID, t, **kwargs)
    assert rig.calls == [] and rig.g.mode == "schedule"


# -- reapply ---------------------------------------------------------------


def test_reapply_after_ladder_edit(rig):
    rig.turn_on()
    t = rig.ev.on_at + timedelta(minutes=50)
    rig.tick_range(rig.ev.on_at, t, step_s=10)
    rig.calls.clear()
    rig.g.update_ladder({"bright": {"kelvin": 3500}})
    L2 = rig.g.effective_ladder()
    rig.ctl.reapply(GID, t)
    assert rig.calls == [(GID, on_payload(L2, target_at(rig.ev, t).position,
                                          RESUME_TRANSITION_S))]
    # R5: the glide timer restarts at reapply.
    rig.calls.clear()
    rig.tick_range(t, t + timedelta(seconds=119))
    assert rig.calls == []


def test_reapply_does_nothing_in_manual_or_when_off(rig):
    t = rig.ev.on_at + timedelta(minutes=50)
    rig.ctl.reapply(GID, t)           # schedule, but lights off
    rig.ctl.command(GID, t, step=5)
    rig.calls.clear()
    rig.ctl.reapply(GID, t)           # manual
    assert rig.calls == []


def test_reapply_after_schedule_edit_uses_new_window(rig):
    rig.turn_on()
    t = rig.ev.on_at + timedelta(minutes=30)
    rig.g.update_schedule({"end_time": "22:00"})
    rig.ctl.reapply(GID, t)
    ev2 = evening_for(t, rig.lcfg.location, rig.g.effective_schedule(), LA)
    assert rig.calls == [(GID, on_payload(rig.L, target_at(ev2, t).position,
                                          RESUME_TRANSITION_S))]


# -- run loop --------------------------------------------------------------


def test_run_settles_then_ticks(rig, monkeypatch):
    rig.clock.set(rig.ev.on_at - timedelta(seconds=STARTUP_SETTLE_S))
    ticks = []
    ctl = rig.ctl

    def fake_tick(now):
        ticks.append(now)
        if len(ticks) == 3:
            ctl.stop()

    monkeypatch.setattr(ctl, "tick", fake_tick)
    ctl.run()
    assert ticks == [rig.ev.on_at + timedelta(seconds=i) for i in range(3)]


# -- invariants ------------------------------------------------------------


def test_no_payload_ever_has_color_keys(rig):
    ev = rig.ev
    rig.tick_range(local(2026, 11, 5, 12, 0), local(2026, 11, 6, 8, 0), step_s=30)
    t = ev.on_at + timedelta(minutes=30)
    rig.ctl.resume(GID, t)
    for a in ("up", "down", "power", "resume", "up"):
        rig.ctl.on_remote(GID, a, t)
    for kw in ({"step": 1}, {"step": 10}, {"delta": 1}, {"delta": -1},
               {"state": "off"}, {"state": "on"}):
        rig.ctl.command(GID, t, **kw)
    rig.ctl.resume(GID, local(2026, 11, 5, 15, 0))
    rig.ctl.resume(GID, t)
    rig.ctl.reapply(GID, t)
    assert len(rig.calls) > 50
    assert any(p["state"] == "OFF" for _, p in rig.calls)
    for _, p in rig.calls:
        assert set(p) <= ALLOWED_KEYS
        if p["state"] == "ON":
            assert set(p) == ALLOWED_KEYS

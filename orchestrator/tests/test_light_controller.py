import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from casatron import patterns
from casatron import z2m_light
from casatron.color import Color
from casatron.config import load_config
from casatron.evening import evening_for, target_at
from casatron.ladder import PRESS_STEPS, glide_shape, on_payload, step_up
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


def local(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=LA)


class Rig:
    def __init__(self, lcfg, store, clock):
        self.lcfg = lcfg
        self.store = store
        self.calls: list[tuple[str, dict]] = []
        self.sent: list[tuple[str, tuple[str, ...] | None, dict]] = []
        self.clock = clock
        clock.set(local(2026, 11, 5, 12, 0))
        self.registry = LightRegistry(lcfg, store)
        self.g = self.registry.get(GID)
        self.ctl = self.new_controller()
        self.L = self.g.effective_ladder()
        self.ev = evening_for(self.clock.now(), lcfg.location, self.g.effective_schedule(), LA)

    def new_controller(self):
        return LightController(
            self.registry,
            lambda g, p, lights=None: self.calls.append((g.id, p)) or self.sent.append((g.id, lights, p)),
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


@pytest.fixture
def rig_pi(tmp_path, store, clock):
    """Like rig, with the remote's power button handled on the Pi (spec 5.3)."""
    p = tmp_path / "config-pi.yaml"
    p.write_text(LIGHTS_YAML + "    remote_power: pi\n")
    cfg = load_config(p)
    assert cfg.light_groups[0].remote_power == "pi"
    return Rig(cfg, store, clock)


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


def test_even_curve_glide_aims_at_the_shaped_position(rig):
    rig.g.update_schedule({"curve": "even"})
    rig.turn_on()
    t = rig.ev.on_at + timedelta(seconds=120)
    rig.tick_at(t)
    shape = glide_shape(rig.L, "even")
    expected = target_at(rig.ev, t + timedelta(seconds=120), shape).position
    assert expected < target_at(rig.ev, t + timedelta(seconds=120)).position
    assert rig.calls == [(GID, on_payload(rig.L, expected, 120))]


def test_even_curve_resume_mid_glide_uses_shaped_position(rig):
    rig.g.update_schedule({"curve": "even"})
    mid = rig.ev.on_at + (rig.ev.end_at - rig.ev.on_at) / 2
    rig.clock.set(mid)
    rig.ctl.resume(GID, mid)
    p = glide_shape(rig.L, "even")(0.5)
    assert rig.calls[-1] == (GID, on_payload(rig.L, p, RESUME_TRANSITION_S))


def test_min_glide_moves_the_hold(rig):
    """A 4 h minimum glide on a Nov 5 evening (on ~16:37, end 22:00) ends ~20:37+."""
    rig.g.update_schedule({"min_glide_min": 240, "end_time": "12:00"})
    ev = evening_for(rig.clock.now(), rig.lcfg.location, rig.g.effective_schedule(), LA)
    assert ev.end_at == ev.on_at + timedelta(hours=4)
    rig.tick_at(ev.on_at)
    rig.calls.clear()
    t = ev.on_at + timedelta(hours=2)
    rig.ctl.resume(GID, t)
    assert rig.calls[-1][1]["brightness"] == on_payload(rig.L, 0.5, 2.0)["brightness"]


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
    p = step_up(before, PRESS_STEPS)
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


def test_power_binding_publishes_nothing(rig):
    """remote_power: binding (the default) is exactly the old behavior."""
    assert rig.g.cfg.remote_power == "binding"
    rig.turn_on()
    rig.sent.clear()
    t = rig.ev.on_at + timedelta(minutes=5)
    for dt in (0, 0.1, 2):  # no debounce either: nothing is published anyway
        rig.ctl.on_remote(GID, "power", t + timedelta(seconds=dt))
    assert rig.sent == []
    assert rig.g.mode == "manual" and rig.g.manual_source == "remote"
    assert rig.g.last_on is True


def test_power_pi_toggles_off_then_on(rig_pi):
    rig = rig_pi
    rig.turn_on()
    rig.sent.clear()
    t = rig.ev.on_at + timedelta(minutes=5)
    rig.ctl.on_remote(GID, "power", t)
    assert rig.sent == [(GID, None, z2m_light.off())]
    assert rig.g.mode == "manual" and rig.g.manual_source == "remote"
    assert rig.g.last_on is False
    assert rig.ctl.lights_on(GID) == {n: False for n in LIGHTS}
    rig.ctl.on_remote(GID, "power", t + timedelta(seconds=1))
    assert rig.sent[1:] == [(GID, None, {"state": "ON"})]
    assert rig.g.mode == "manual" and rig.g.manual_source == "remote"
    assert rig.g.last_on is True
    assert rig.ctl.lights_on(GID) == {n: True for n in LIGHTS}


def test_power_pi_any_light_on_turns_all_off(rig_pi):
    t = local(2026, 11, 5, 15, 0)
    rig_pi.ctl.on_light_state(GID, "floor_lamp", True, t)
    rig_pi.ctl.on_remote(GID, "power", t + timedelta(seconds=1))
    assert rig_pi.sent == [(GID, None, z2m_light.off())]


def test_power_pi_on_keeps_color_names(rig_pi):
    """{"state": "ON"} brings each bulb back as it was, swatch names too."""
    t = local(2026, 11, 5, 15, 0)
    rig_pi.ctl.set_lights(GID, t, lights=("floor_lamp",), color=MAGENTA, color_name="Magenta")
    rig_pi.ctl.on_remote(GID, "power", t + timedelta(seconds=1))
    rig_pi.ctl.on_remote(GID, "power", t + timedelta(seconds=2))
    assert rig_pi.sent[-1] == (GID, None, {"state": "ON"})
    assert rig_pi.g.color_names["floor_lamp"] == "Magenta"


def test_power_pi_debounce(rig_pi, caplog):
    rig = rig_pi
    rig.turn_on()
    rig.sent.clear()
    t = rig.ev.on_at + timedelta(minutes=5)
    with caplog.at_level("INFO", logger="casatron.light_controller"):
        rig.ctl.on_remote(GID, "power", t)
        rig.ctl.on_remote(GID, "power", t + timedelta(seconds=0.3))
    assert rig.sent == [(GID, None, z2m_light.off())]
    assert any("debounce" in r.getMessage() for r in caplog.records)
    # Measured from the last accepted press, so 0.6 s after it counts.
    rig.ctl.on_remote(GID, "power", t + timedelta(seconds=0.6))
    assert rig.sent[1:] == [(GID, None, {"state": "ON"})]


def test_power_pi_debounce_is_from_last_accepted_press(rig_pi):
    t = local(2026, 11, 5, 15, 0)
    for dt in (0, 0.3, 0.45):  # 0.45 is within 0.5 s of the accepted press at 0
        rig_pi.ctl.on_remote(GID, "power", t + timedelta(seconds=dt))
    assert rig_pi.sent == [(GID, None, {"state": "ON"})]
    rig_pi.ctl.on_remote(GID, "power", t + timedelta(seconds=0.5))
    assert rig_pi.sent[1:] == [(GID, None, z2m_light.off())]


def test_power_pi_unknown_state_turns_on(rig_pi):
    """Review Focus 3: nothing reported yet after a restart means off."""
    rig_pi.g.set_runtime(last_on=True)  # persisted from before the restart
    ctl = rig_pi.new_controller()
    ctl.on_remote(GID, "power", local(2026, 11, 5, 15, 0))
    assert rig_pi.sent == [(GID, None, {"state": "ON"})]
    assert rig_pi.g.mode == "manual" and rig_pi.g.manual_source == "remote"


def test_power_pi_falls_back_to_reported_group_state(rig_pi):
    """Spec 5.3: per-light state first, else the group's reported state."""
    t = local(2026, 11, 5, 15, 0)
    rig_pi.ctl.on_group_state(GID, True, t)
    rig_pi.ctl.on_remote(GID, "power", t + timedelta(seconds=1))
    assert rig_pi.sent == [(GID, None, z2m_light.off())]


def test_power_pi_light_reports_beat_group_state(rig_pi):
    t = local(2026, 11, 5, 15, 0)
    rig_pi.ctl.on_group_state(GID, True, t)
    for n in LIGHTS:
        rig_pi.ctl.on_light_state(GID, n, False, t + timedelta(seconds=1))
    rig_pi.ctl.on_remote(GID, "power", t + timedelta(seconds=2))
    assert rig_pi.sent == [(GID, None, {"state": "ON"})]


def test_power_pi_offline_light_with_retained_on_counts_off(rig_pi):
    """First press turns the lights on when the only "on" lamp is unpowered."""
    t = local(2026, 11, 5, 15, 0)
    rig_pi.ctl.on_light_state(GID, "floor_lamp", True, t)
    for n in ("play_left", "play_right"):
        rig_pi.ctl.on_light_state(GID, n, False, t)
    rig_pi.g.device_online["floor_lamp"] = False
    rig_pi.ctl.on_remote(GID, "power", t + timedelta(seconds=1))
    assert rig_pi.sent == [(GID, None, {"state": "ON"})]


def test_power_pi_stops_pattern(rig_pi, probe):
    rig = rig_pi
    t = _evening_pattern(rig)
    rig.tick_range(t, t + timedelta(seconds=1.9), step_s=0.1)
    at = t + timedelta(seconds=1.95)
    rig.sent.clear()
    rig.ctl.on_remote(GID, "power", at)
    assert rig.sent == [(GID, None, z2m_light.off())]
    assert rig.g.pattern is None and rig.g.pattern_started_at is None
    assert rig.g.mode == "manual" and rig.g.manual_source == "remote"
    rig.tick_range(at, t + timedelta(seconds=6), step_s=0.05)
    assert rig.sent == [(GID, None, z2m_light.off())]


def test_power_pi_logs_press_and_publish_times(rig_pi, caplog):
    t = local(2026, 11, 5, 15, 0)
    rig_pi.clock.set(t + timedelta(milliseconds=40))
    with caplog.at_level("INFO", logger="casatron.light_controller"):
        rig_pi.ctl.on_remote(GID, "power", t)
    msgs = [r for r in caplog.records if r.msg == "remote power: press at %s, published at %s"]
    assert len(msgs) == 1
    press, published = msgs[0].args
    assert press == t.astimezone(timezone.utc).isoformat()
    assert published == (t + timedelta(milliseconds=40)).astimezone(timezone.utc).isoformat()


def test_power_pi_other_buttons_unchanged(rig_pi):
    rig_pi.turn_on()
    t = rig_pi.ev.on_at + timedelta(minutes=30)
    rig_pi.ctl.on_remote(GID, "down", t)
    rig_pi.calls.clear()
    rig_pi.ctl.on_remote(GID, "resume", t)
    assert rig_pi.calls == [(GID, on_payload(rig_pi.L, target_at(rig_pi.ev, t).position,
                                             RESUME_TRANSITION_S))]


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
    assert rig.calls == [(GID, z2m_light.off())]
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
    assert rig.calls == [(GID, z2m_light.off())]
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


def test_ui_position_and_state_commands(rig):
    t = local(2026, 11, 5, 19, 0)
    rig.ctl.command(GID, t, position=1.0)
    assert rig.calls == [(GID, on_payload(rig.L, 1.0, STEP_TRANSITION_S))]
    assert rig.g.mode == "manual" and rig.g.manual_source == "ui"
    assert rig.g.last_on is True and rig.g.last_position == 1.0
    rig.ctl.command(GID, t, position=0)
    assert rig.calls[-1] == (GID, on_payload(rig.L, 0.0, STEP_TRANSITION_S))
    rig.ctl.command(GID, t, position=0.37)              # anywhere, not a grid point
    assert rig.calls[-1] == (GID, on_payload(rig.L, 0.37, STEP_TRANSITION_S))
    assert rig.g.last_position == 0.37
    rig.ctl.command(GID, t, delta=1)                    # a press: next 10% mark
    assert rig.calls[-1] == (GID, on_payload(rig.L, 0.4, STEP_TRANSITION_S))
    rig.ctl.command(GID, t, state="off")
    assert rig.calls[-1] == (GID, z2m_light.off())
    assert rig.g.last_on is False
    rig.ctl.command(GID, t, state="on")
    assert rig.calls[-1] == (GID, on_payload(rig.L, 0.4, STEP_TRANSITION_S))
    assert rig.g.last_on is True
    assert rig.g.manual_source == "ui"


def test_command_requires_exactly_one_argument(rig):
    t = local(2026, 11, 5, 19, 0)
    for kwargs in ({}, {"position": 0.3, "delta": 1}, {"position": 0.3, "state": "on"},
                   {"delta": 1, "state": "off"}):
        with pytest.raises(ValueError):
            rig.ctl.command(GID, t, **kwargs)
    for kwargs in ({"position": -0.01}, {"position": 1.01}, {"position": float("nan")},
                   {"position": True}, {"position": "0.5"}, {"delta": 0}, {"state": "dim"}):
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
    rig.ctl.command(GID, t, position=0.5)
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


# -- per-light commands and patterns (living room colors spec 5.2, 5.4) ----

LIGHTS = ("play_left", "play_right", "floor_lamp")
MAGENTA = Color.from_hex("#e040fb")


def _probe_frame(t, i, n):
    # Encodes i and n in the color so tests can read them back.
    return patterns.Frame(Color(rgb=(i, n, 0)), 50)


@pytest.fixture
def probe(monkeypatch):
    """A 2 s test pattern registered only for the test that uses it."""
    p = patterns.Pattern("probe", "Probe", "test", "test", ("#000000",), 2.0, _probe_frame)
    monkeypatch.setitem(patterns._REGISTRY, "probe", p)
    return p


def _probe_payload(i, n):
    return z2m_light.color(Color(rgb=(i, n, 0)), 50, 2.0)


def _evening_pattern(rig, pattern_id="probe"):
    """Turn on at on_at, start a pattern ten minutes later; returns that time."""
    rig.turn_on()
    rig.sent.clear()
    t = rig.ev.on_at + timedelta(minutes=10)
    rig.clock.set(t)
    rig.ctl.start_pattern(GID, pattern_id, t)
    return t


def test_set_lights_color_enters_manual_and_targets_one(rig):
    rig.turn_on()
    t = rig.ev.on_at + timedelta(minutes=5)
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), color=MAGENTA, color_name="Magenta")
    assert rig.g.mode == "manual" and rig.g.manual_source == "ui"
    assert rig.sent[-1] == (GID, ("floor_lamp",),
                            {"state": "ON", "color": {"hex": "#e040fb"}, "transition": 0.4})
    assert rig.g.color_names["floor_lamp"] == "Magenta"
    assert rig.g.color_names["play_left"] is None
    assert rig.g.last_on is True


def test_set_lights_brightness_all_lights(rig):
    t = local(2026, 11, 5, 15, 0)
    rig.ctl.set_lights(GID, t, brightness_pct=50)
    assert rig.sent == [(GID, None, z2m_light.color(None, 50, STEP_TRANSITION_S))]
    assert rig.ctl.lights_on(GID) == {n: True for n in LIGHTS}
    assert rig.g.last_on is True and rig.g.mode == "manual"


def test_set_lights_unknown_light_raises(rig):
    t = local(2026, 11, 5, 15, 0)
    with pytest.raises(ValueError):
        rig.ctl.set_lights(GID, t, lights=("kitchen",), color=MAGENTA)
    with pytest.raises(ValueError):
        rig.ctl.set_lights(GID, t, lights=("floor_lamp",))  # no change
    with pytest.raises(ValueError):
        rig.ctl.set_lights(GID, t, state="dim")
    with pytest.raises(ValueError):
        rig.ctl.set_lights(GID, t, brightness_pct=0)
    with pytest.raises(ValueError):
        rig.ctl.set_lights(GID, t, lights=(), state="on")
    assert rig.sent == [] and rig.g.mode == "schedule"


def test_set_lights_off_and_on_per_light(rig):
    rig.turn_on()
    t = rig.ev.on_at + timedelta(minutes=5)
    rig.ctl.set_lights(GID, t, lights=("play_left",), state="off")
    assert rig.sent[-1] == (GID, ("play_left",), z2m_light.off())
    assert rig.ctl.lights_on(GID) == {"play_left": False, "play_right": True, "floor_lamp": True}
    assert rig.g.last_on is True
    rig.ctl.set_lights(GID, t, lights=("play_right", "floor_lamp"), state="off")
    assert rig.g.last_on is False
    rig.ctl.set_lights(GID, t, lights=("floor_lamp",), state="on")
    assert rig.sent[-1] == (GID, ("floor_lamp",), {"state": "ON"})
    assert rig.g.last_on is True


def test_own_per_light_echo_is_not_external(rig):
    """Spec 6.4: last_on follows our own per-light commands before Z2M reports."""
    rig.turn_on()
    t = rig.ev.on_at + timedelta(minutes=5)
    rig.ctl.set_lights(GID, t, lights=LIGHTS, state="off")
    assert rig.g.last_on is False
    # Back to schedule while paused publishes nothing; the late group report
    # of our own off must not then look like an external change.
    rig.g.suspend_until(local(2026, 11, 7, 0, 0))
    rig.ctl.resume(GID, t)
    rig.ctl.on_group_state(GID, False, t + timedelta(seconds=1))
    assert rig.g.mode == "schedule"


def test_lights_on_most_recent_wins(rig):
    t = local(2026, 11, 5, 15, 0)
    assert rig.ctl.lights_on(GID) == {n: False for n in LIGHTS}
    rig.ctl.on_light_state(GID, "play_left", True, t)
    assert rig.ctl.lights_on(GID)["play_left"] is True
    rig.ctl.set_lights(GID, t + timedelta(seconds=1), lights=("play_left",), state="off")
    assert rig.ctl.lights_on(GID)["play_left"] is False
    rig.ctl.on_light_state(GID, "play_left", True, t + timedelta(seconds=2))
    assert rig.ctl.lights_on(GID)["play_left"] is True


def test_start_pattern_publishes_first_frame_to_each_on_light(rig):
    t = _evening_pattern(rig, "party")
    assert rig.g.pattern == "party" and rig.g.pattern_started_at == t
    assert rig.g.mode == "manual" and rig.g.manual_source == "pattern"
    assert [lights for _, lights, _ in rig.sent] == [(n,) for n in LIGHTS]
    for _, _, p in rig.sent:
        assert p["state"] == "ON" and p["transition"] == 2.0
    assert rig.g.color_names == {n: None for n in LIGHTS}


def test_start_pattern_indexes_lights_in_config_order(rig, probe):
    _evening_pattern(rig)
    assert rig.sent == [(GID, (n,), _probe_payload(i, 3)) for i, n in enumerate(LIGHTS)]


def test_start_pattern_unknown_id_raises(rig):
    with pytest.raises(KeyError):
        rig.ctl.start_pattern(GID, "disco", local(2026, 11, 5, 15, 0))
    assert rig.sent == [] and rig.g.mode == "schedule" and rig.g.pattern is None


def test_start_pattern_without_lights_raises(tmp_path, store, clock, probe):
    p = tmp_path / "nolights.yaml"
    p.write_text(LIGHTS_YAML.replace("    lights: [play_left, play_right, floor_lamp]\n", ""))
    rig = Rig(load_config(p), store, clock)
    with pytest.raises(ValueError, match="lights"):
        rig.ctl.start_pattern(GID, "probe", local(2026, 11, 5, 15, 0))
    assert rig.sent == [] and rig.g.pattern is None and rig.g.mode == "schedule"


def test_start_pattern_with_all_off_turns_all_on_first(rig, probe):
    t = local(2026, 11, 5, 15, 0)
    rig.ctl.start_pattern(GID, "probe", t)
    assert rig.sent[0] == (GID, None, {"state": "ON"})
    assert rig.sent[1:] == [(GID, (n,), _probe_payload(i, 3)) for i, n in enumerate(LIGHTS)]
    assert rig.g.last_on is True


def test_start_pattern_with_some_on_uses_only_those(rig, probe):
    t = local(2026, 11, 5, 15, 0)
    rig.ctl.on_light_state(GID, "play_right", True, t)
    rig.ctl.start_pattern(GID, "probe", t)
    assert rig.sent == [(GID, ("play_right",), _probe_payload(0, 1))]


def test_pattern_rate_floor(rig, probe):
    t = _evening_pattern(rig)
    rig.sent.clear()
    rig.tick_range(t + timedelta(seconds=0.25), t + timedelta(seconds=10), step_s=0.25)
    assert len(rig.sent) == 5 * 3
    for light in LIGHTS:
        assert sum(1 for _, ls, _ in rig.sent if ls == (light,)) == 5


def test_pattern_rate_floor_clamps_fast_patterns(rig, monkeypatch):
    fast = patterns.Pattern("fast", "Fast", "", "", ("#000000",), 0.1, _probe_frame)
    monkeypatch.setitem(patterns._REGISTRY, "fast", fast)
    t = _evening_pattern(rig, "fast")
    rig.sent.clear()
    rig.tick_range(t + timedelta(seconds=0.25), t + timedelta(seconds=10), step_s=0.25)
    assert len(rig.sent) == 5 * 3
    assert all(p["transition"] == 2.0 for _, _, p in rig.sent)


def test_pattern_frame_time_is_since_start(rig, monkeypatch):
    seen = []

    def frame(t, i, n):
        seen.append(t)
        return patterns.Frame(Color(kelvin=2700), 40)

    monkeypatch.setitem(patterns._REGISTRY, "clock",
                        patterns.Pattern("clock", "Clock", "", "", ("#000000",), 3.0, frame))
    t = _evening_pattern(rig, "clock")
    rig.tick_range(t, t + timedelta(seconds=6))
    assert seen == [0.0] * 3 + [3.0] * 3 + [6.0] * 3
    assert rig.sent[-1][2] == z2m_light.color(Color(kelvin=2700), 40, 3.0)


def test_pattern_skips_light_reported_off_after_last_command(rig, probe):
    """Review Focus 2: a frame never goes to a light that is off."""
    t = _evening_pattern(rig)
    rig.sent.clear()
    rig.ctl.on_light_state(GID, "play_right", False, t + timedelta(seconds=1))
    rig.tick_at(t + timedelta(seconds=2))
    assert rig.sent == [(GID, ("play_left",), _probe_payload(0, 2)),
                        (GID, ("floor_lamp",), _probe_payload(1, 2))]


def test_pattern_rejoins_light_switched_back_on(rig, probe):
    t = _evening_pattern(rig)
    rig.ctl.on_light_state(GID, "play_right", False, t + timedelta(seconds=1))
    rig.tick_at(t + timedelta(seconds=2))
    rig.ctl.on_light_state(GID, "play_right", True, t + timedelta(seconds=3))
    rig.sent.clear()
    rig.tick_at(t + timedelta(seconds=4))
    assert rig.sent == [(GID, (n,), _probe_payload(i, 3)) for i, n in enumerate(LIGHTS)]


def test_pattern_continues_when_one_light_switched_off_by_ui(rig, probe):
    t = _evening_pattern(rig)
    rig.ctl.set_lights(GID, t + timedelta(seconds=1), lights=("play_left",), state="off")
    assert rig.g.pattern == "probe"
    rig.sent.clear()
    rig.tick_at(t + timedelta(seconds=2))
    assert rig.sent == [(GID, ("play_right",), _probe_payload(0, 2)),
                        (GID, ("floor_lamp",), _probe_payload(1, 2))]


def test_pattern_ui_on_for_one_light_keeps_pattern(rig, probe):
    t = _evening_pattern(rig)
    rig.ctl.set_lights(GID, t + timedelta(seconds=1), lights=("play_left",), state="off")
    rig.ctl.set_lights(GID, t + timedelta(seconds=1), lights=("play_left",), state="on")
    assert rig.g.pattern == "probe"
    rig.sent.clear()
    rig.tick_at(t + timedelta(seconds=2))
    assert len(rig.sent) == 3


def test_pattern_stops_when_all_off(rig, probe):
    t = _evening_pattern(rig)
    rig.ctl.set_lights(GID, t + timedelta(seconds=1), lights=("play_left", "play_right"),
                       state="off")
    assert rig.g.pattern == "probe"
    rig.ctl.set_lights(GID, t + timedelta(seconds=1), lights=("floor_lamp",), state="off")
    assert rig.g.pattern is None and rig.g.mode == "manual"
    rig.sent.clear()
    rig.tick_range(t + timedelta(seconds=1), t + timedelta(seconds=10))
    assert rig.sent == []


def test_pattern_stops_when_every_light_reported_off(rig, probe):
    t = _evening_pattern(rig)
    for n in LIGHTS:
        rig.ctl.on_light_state(GID, n, False, t + timedelta(seconds=1))
    rig.sent.clear()
    rig.tick_range(t + timedelta(seconds=1), t + timedelta(seconds=10))
    assert rig.sent == [] and rig.g.pattern is None and rig.g.mode == "manual"


def test_color_pick_stops_pattern_others_hold(rig, probe):
    t = _evening_pattern(rig)
    rig.sent.clear()
    rig.ctl.set_lights(GID, t + timedelta(seconds=1), lights=("floor_lamp",), color=MAGENTA,
                       color_name="Magenta")
    assert rig.g.pattern is None and rig.g.manual_source == "ui"
    assert rig.sent == [(GID, ("floor_lamp",), z2m_light.color(MAGENTA, None, STEP_TRANSITION_S))]
    rig.tick_range(t + timedelta(seconds=1), t + timedelta(seconds=10))
    assert len(rig.sent) == 1


def test_stop_pattern_holds_last_frame_and_stays_manual(rig, probe):
    t = _evening_pattern(rig)
    rig.sent.clear()
    rig.ctl.stop_pattern(GID, t + timedelta(seconds=1))
    assert rig.g.pattern is None and rig.g.mode == "manual"
    rig.tick_range(t + timedelta(seconds=1), t + timedelta(minutes=10), step_s=1)
    assert rig.sent == []


def test_pattern_runs_while_schedule_paused(rig, probe):
    """Spec 5.2: colors and patterns work while the schedule is paused."""
    rig.g.suspend_until(local(2026, 11, 7, 0, 0))
    t = local(2026, 11, 5, 15, 0)
    rig.ctl.start_pattern(GID, "probe", t)
    rig.sent.clear()
    rig.tick_range(t, t + timedelta(seconds=4))
    assert len(rig.sent) == 2 * 3
    rig.tick_range(rig.ev.on_at, rig.ev.on_at + timedelta(seconds=1))
    assert rig.g.pattern == "probe"  # paused: no turn-on takes it over


def test_pattern_runs_while_schedule_disabled(rig, probe):
    rig.g.update_schedule({"enabled": False})
    t = local(2026, 11, 5, 15, 0)
    rig.ctl.start_pattern(GID, "probe", t)
    rig.sent.clear()
    rig.tick_range(t, t + timedelta(seconds=4))
    assert len(rig.sent) == 2 * 3


@pytest.mark.parametrize("stopper", ["resume", "remote_resume", "remote_up", "remote_power",
                                     "ui_position", "ui_delta", "ui_off", "ui_on", "all_off",
                                     "color_pick", "brightness", "stop", "pause_off"])
def test_stoppers_clear_pattern_and_no_stray_frame(rig, probe, stopper):
    """Review Focus 1: once stopped, no frame is ever published."""
    t = _evening_pattern(rig)
    rig.tick_range(t, t + timedelta(seconds=1.9), step_s=0.1)
    at = t + timedelta(seconds=1.95)
    ctl = rig.ctl
    {
        "resume": lambda: ctl.resume(GID, at),
        "remote_resume": lambda: ctl.on_remote(GID, "resume", at),
        "remote_up": lambda: ctl.on_remote(GID, "up", at),
        "remote_power": lambda: ctl.on_remote(GID, "power", at),
        "ui_position": lambda: ctl.command(GID, at, position=0.3),
        "ui_delta": lambda: ctl.command(GID, at, delta=-1),
        "ui_off": lambda: ctl.command(GID, at, state="off"),
        "ui_on": lambda: ctl.command(GID, at, state="on"),
        "all_off": lambda: ctl.set_lights(GID, at, state="off"),
        "color_pick": lambda: ctl.set_lights(GID, at, color=MAGENTA, color_name="Magenta"),
        "brightness": lambda: ctl.set_lights(GID, at, lights=("play_left",), brightness_pct=30),
        "stop": lambda: ctl.stop_pattern(GID, at),
        "pause_off": lambda: (rig.g.suspend_until(local(2026, 11, 7, 0, 0)),
                              ctl.command(GID, at, state="off")),
    }[stopper]()
    assert rig.g.pattern is None
    n = len(rig.sent)
    rig.tick_range(at, t + timedelta(seconds=6), step_s=0.05)
    assert rig.sent[n:] == []


def test_afternoon_pattern_replaced_at_turn_on(rig, probe):
    t = local(2026, 11, 5, 15, 0)
    rig.ctl.on_light_state(GID, "floor_lamp", True, t)
    rig.ctl.start_pattern(GID, "probe", t)
    rig.tick_at(rig.ev.on_at)
    assert rig.g.pattern is None and rig.g.mode == "schedule"
    assert rig.calls[-1] == (GID, on_payload(rig.L, 1.0, RESUME_TRANSITION_S))
    assert rig.sent[-1][1] is None
    n = len(rig.sent)
    rig.tick_range(rig.ev.on_at, rig.ev.on_at + timedelta(seconds=60))
    assert rig.sent[n:] == []


def test_pattern_after_on_at_survives_until_next_turn_on(rig, probe):
    t = _evening_pattern(rig)
    rig.tick_range(t, rig.ev.end_at + timedelta(minutes=10), step_s=60)
    assert rig.g.pattern == "probe" and rig.g.mode == "manual"
    assert rig.sent[-1][1] in [(n,) for n in LIGHTS]  # frames, never the glide
    assert all(lights is not None for _, lights, _ in rig.sent)
    ev2 = evening_for(local(2026, 11, 6, 12, 0), rig.lcfg.location,
                      rig.g.effective_schedule(), LA)
    rig.tick_at(local(2026, 11, 6, 12, 0))
    assert rig.g.pattern == "probe"
    rig.tick_at(ev2.on_at)
    assert rig.g.pattern is None and rig.g.mode == "schedule"
    assert rig.calls[-1] == (GID, on_payload(rig.L, 1.0, RESUME_TRANSITION_S))


def test_restart_clears_pattern_when_lights_off(rig, probe):
    """Review Focus 5: a restart never turns lights on to resume a pattern."""
    t = _evening_pattern(rig)
    rig.ctl = rig.new_controller()  # knows nothing about the lights
    rig.sent.clear()
    rig.tick_range(t + timedelta(seconds=10), t + timedelta(seconds=30))
    assert rig.g.pattern is None and rig.g.mode == "manual"
    assert rig.sent == []


def test_restart_resumes_pattern_when_a_light_reports_on(rig, probe):
    t = _evening_pattern(rig)
    rig.ctl = rig.new_controller()
    rig.ctl.on_light_state(GID, "floor_lamp", True, t + timedelta(seconds=9))
    rig.sent.clear()
    rig.tick_at(t + timedelta(seconds=10))
    assert rig.g.pattern == "probe"
    assert rig.sent == [(GID, ("floor_lamp",), _probe_payload(0, 1))]
    rig.tick_range(t + timedelta(seconds=11), t + timedelta(seconds=12))
    assert len(rig.sent) == 2


def test_restart_clears_pattern_when_only_on_light_is_offline(rig, probe):
    """A lamp cut at the wall keeps its retained ON; availability says it is off."""
    t = _evening_pattern(rig)
    rig.ctl = rig.new_controller()
    rig.ctl.on_light_state(GID, "floor_lamp", True, t + timedelta(seconds=9))
    rig.g.device_online["floor_lamp"] = False
    rig.sent.clear()
    rig.tick_range(t + timedelta(seconds=10), t + timedelta(seconds=30))
    assert rig.g.pattern is None and rig.g.mode == "manual"
    assert rig.g.manual_source == "external"
    assert rig.sent == []


def test_pattern_skips_offline_light_and_clears_when_rest_off(rig, probe):
    t = _evening_pattern(rig)
    rig.g.device_online["floor_lamp"] = False
    rig.sent.clear()
    rig.tick_range(t + timedelta(seconds=1), t + timedelta(seconds=3))
    assert rig.sent == [(GID, ("play_left",), _probe_payload(0, 2)),
                        (GID, ("play_right",), _probe_payload(1, 2))]
    rig.ctl.set_lights(GID, t + timedelta(seconds=3), lights=("play_left", "play_right"),
                       state="off")
    assert rig.g.pattern is None and rig.g.mode == "manual"
    assert rig.g.manual_source == "ui" and rig.g.last_on is False
    rig.sent.clear()
    rig.tick_range(t + timedelta(seconds=4), t + timedelta(seconds=10))
    assert rig.sent == []


def test_pattern_rejoins_light_back_online(rig, probe):
    t = _evening_pattern(rig)
    rig.g.device_online["floor_lamp"] = False
    rig.tick_at(t + timedelta(seconds=2))
    rig.g.device_online["floor_lamp"] = True
    rig.sent.clear()
    rig.tick_at(t + timedelta(seconds=4))
    assert rig.sent == [(GID, (n,), _probe_payload(i, 3)) for i, n in enumerate(LIGHTS)]


def test_unknown_persisted_pattern_is_cleared(rig):
    rig.g.set_runtime(mode="manual", manual_source="pattern", pattern="gone",
                      pattern_started_at=local(2026, 11, 5, 15, 0))
    rig.ctl.on_light_state(GID, "floor_lamp", True, local(2026, 11, 5, 15, 0))
    rig.tick_at(local(2026, 11, 5, 15, 1))
    assert rig.g.pattern is None and rig.sent == []


# Captured from the controller before per-light commands existed (264dbd4).
SCHEDULE_ONLY_GOLDEN = (162, "3cb027a0d5f312d24d8488c92f411ccf47c772159db00510a01199a4cc82f427")
# Re-captured when a remote press became 10% (PRESS_STEPS = 11) instead of 1/9
# (the old default 10 steps). Both goldens were re-captured again when the
# default end_time moved to 22:00; the evening is longer, nothing else changed.
SCHEDULE_MIXED_GOLDEN = (141, "70a2d60af9b7f072741b49381c780c89896faa2f5fafa46afb6f353ed5619cdf")


def _fingerprint(calls):
    blob = json.dumps(calls, sort_keys=True)
    return len(calls), hashlib.sha256(blob.encode()).hexdigest()


def test_schedule_payloads_unchanged(rig):
    """A full evening with no UI use publishes exactly today's payloads."""
    rig.tick_range(local(2026, 11, 5, 12, 0), local(2026, 11, 6, 7, 0), step_s=10)
    assert _fingerprint(rig.calls) == SCHEDULE_ONLY_GOLDEN
    assert all(lights is None for _, lights, _ in rig.sent)
    for _, p in rig.calls:
        assert set(p) == {"state", "brightness", "color_temp", "transition"}


def test_schedule_payloads_unchanged_with_manual_detours(rig):
    """Remote step, resume, pause and UI off still publish today's payloads."""
    ev = rig.ev

    def m(x):
        return ev.on_at + timedelta(minutes=x)

    rig.tick_range(local(2026, 11, 5, 12, 0), m(30), step_s=10)
    rig.ctl.on_remote(GID, "down", m(30))
    rig.tick_range(m(30), m(40), step_s=10)
    rig.ctl.resume(GID, m(40))
    rig.tick_range(m(40), m(60), step_s=10)
    rig.g.suspend_until(m(90))
    rig.tick_range(m(60), m(100), step_s=10)
    rig.ctl.command(GID, m(100), state="off")
    rig.tick_range(m(100), m(110), step_s=10)
    rig.ctl.on_remote(GID, "resume", m(110))
    rig.tick_range(m(110), ev.end_at + timedelta(minutes=30), step_s=10)
    assert _fingerprint(rig.calls) == SCHEDULE_MIXED_GOLDEN
    assert all(lights is None for _, lights, _ in rig.sent)


# -- fix round 1: manual source around patterns; bad pattern code ----------


def test_per_light_off_during_pattern_keeps_source_pattern(rig, probe):
    t = _evening_pattern(rig)
    rig.ctl.set_lights(GID, t + timedelta(seconds=1), lights=("play_left",), state="off")
    assert rig.g.pattern == "probe" and rig.g.manual_source == "pattern"
    rig.ctl.set_lights(GID, t + timedelta(seconds=1), lights=("play_left",), state="on")
    assert rig.g.pattern == "probe" and rig.g.manual_source == "pattern"


def test_last_light_off_during_pattern_falls_to_ui(rig, probe):
    t = _evening_pattern(rig)
    rig.ctl.set_lights(GID, t + timedelta(seconds=1), state="off")
    assert rig.g.pattern is None and rig.g.manual_source == "ui"


def test_color_pick_during_pattern_is_ui(rig, probe):
    t = _evening_pattern(rig)
    rig.ctl.set_lights(GID, t + timedelta(seconds=1), lights=("play_left",), color=MAGENTA)
    assert rig.g.pattern is None and rig.g.manual_source == "ui"


def test_stop_pattern_source_is_ui(rig, probe):
    t = _evening_pattern(rig)
    rig.ctl.stop_pattern(GID, t + timedelta(seconds=1))
    assert rig.g.pattern is None and rig.g.mode == "manual" and rig.g.manual_source == "ui"


def test_all_lights_reported_off_mid_pattern_source_is_external(rig, probe):
    t = _evening_pattern(rig)
    for n in LIGHTS:
        rig.ctl.on_light_state(GID, n, False, t + timedelta(seconds=1))
    rig.tick_at(t + timedelta(seconds=2))
    assert rig.g.pattern is None and rig.g.mode == "manual"
    assert rig.g.manual_source == "external"


def test_restart_clear_source_is_external(rig, probe):
    t = _evening_pattern(rig)
    rig.ctl = rig.new_controller()
    rig.tick_at(t + timedelta(seconds=10))
    assert rig.g.pattern is None and rig.g.mode == "manual"
    assert rig.g.manual_source == "external"


def test_unknown_persisted_pattern_source_is_ui(rig):
    rig.g.set_runtime(mode="manual", manual_source="pattern", pattern="gone",
                      pattern_started_at=local(2026, 11, 5, 15, 0))
    rig.ctl.on_light_state(GID, "floor_lamp", True, local(2026, 11, 5, 15, 0))
    rig.tick_at(local(2026, 11, 5, 15, 1))
    assert rig.g.pattern is None and rig.g.manual_source == "ui"


TWO_GROUPS_YAML = LIGHTS_YAML + """
  - id: office
    name: "Office"
    z2m_group: office
    lights: [desk]
"""


@pytest.mark.parametrize("bad", [
    lambda t, i, n: "not a frame",
    lambda t, i, n: patterns.Frame("#ff0000", 50),
    lambda t, i, n: 1 / 0,
    lambda t, i, n: patterns.Frame(Color(rgb=(1, 1, 1)), float("nan")),
])
def test_bad_pattern_code_never_escapes_tick(tmp_path, store, clock, monkeypatch, bad):
    p = tmp_path / "config.yaml"
    p.write_text(TWO_GROUPS_YAML)
    cfg = load_config(p)
    monkeypatch.setitem(patterns._REGISTRY, "bad",
                        patterns.Pattern("bad", "Bad", "", "", ("#000000",), 2.0, bad))
    sent = []
    clock.set(local(2026, 11, 5, 12, 0))
    reg = LightRegistry(cfg, store)
    ctl = LightController(reg, lambda g, pl, lights=None: sent.append((g.id, lights, pl)),
                          clock, LA, cfg.location)
    lr, office = reg.get(GID), reg.get("office")
    ev = evening_for(clock.now(), cfg.location, office.effective_schedule(), LA)
    # The bad pattern is persisted on the living room and a light is on there.
    lr.set_runtime(mode="manual", manual_source="pattern", pattern="bad",
                   manual_since=ev.on_at + timedelta(minutes=1),
                   pattern_started_at=ev.on_at + timedelta(minutes=1))
    lr.set_runtime(last_turn_on_day=ev.day)
    ctl.on_light_state(GID, "floor_lamp", True, ev.on_at)
    ctl.tick(ev.on_at + timedelta(minutes=2))  # must not raise
    assert lr.pattern is None and lr.mode == "manual" and lr.manual_source == "ui"
    assert [s for s in sent if s[0] == GID] == []
    # The office group, ticked after the living room, still turned on.
    assert sent == [("office", None, on_payload(office.effective_ladder(), target_at(
        ev, ev.on_at + timedelta(minutes=2)).position, RESUME_TRANSITION_S))]


def test_start_with_bad_pattern_clears_and_publishes_no_frame(rig, monkeypatch):
    monkeypatch.setitem(patterns._REGISTRY, "bad", patterns.Pattern(
        "bad", "Bad", "", "", ("#000000",), 2.0, lambda t, i, n: "nope"))
    rig.turn_on()
    rig.sent.clear()
    rig.ctl.start_pattern(GID, "bad", rig.ev.on_at + timedelta(minutes=1))
    assert rig.sent == [] and rig.g.pattern is None and rig.g.manual_source == "ui"


@pytest.mark.parametrize("pct,expected", [(250, 254), (0, 3), (-20, 3), (50, 127)])
def test_frame_brightness_clamped(rig, monkeypatch, pct, expected):
    monkeypatch.setitem(patterns._REGISTRY, "loud", patterns.Pattern(
        "loud", "Loud", "", "", ("#000000",), 2.0,
        lambda t, i, n: patterns.Frame(Color(rgb=(255, 0, 0)), pct)))
    _evening_pattern(rig, "loud")
    assert [p["brightness"] for _, _, p in rig.sent] == [expected] * 3


def test_test_patterns_do_not_leak():
    assert {"probe", "bad", "loud", "fast", "clock"}.isdisjoint(patterns._REGISTRY)

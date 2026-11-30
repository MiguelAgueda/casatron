"""Tests for casatron.verify — command send + confirm/retry state machine.

Uses the shared registry/store/clock fixtures from conftest.py (unit id
"casita-1", FakeClock starting 2026-08-25 19:00 UTC). No threads, no
sleep — tick()/on_state() are driven directly against the FakeClock.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from casatron.config import EXTRA_FIELDS
from casatron.verify import CONFIRM_TIMEOUT, TARGET_C_TOLERANCE, Verifier


EXTRAS_OFF = dict.fromkeys(EXTRA_FIELDS, False)  # every send carries the extras, seeded off


class Recorder:
    """Stand-in for the real MQTT atomic-set publish."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, unit, payload: dict) -> None:
        self.calls.append((unit.id, dict(payload)))


def test_full_confirm_single_publish_no_retry(registry, store, clock):
    unit = registry.get("casita-1")
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"mode": "cool", "target_c": 22.0, "fan": "auto"})

    assert len(pub.calls) == 1
    # Full state on every send: swing came from the config default ("off").
    assert unit.last_commanded == {"mode": "cool", "target_c": 22.0, "fan": "auto", "swing": "off", **EXTRAS_OFF}
    assert store.get_last_mode("casita-1") == "cool"

    v.on_state("casita-1", "mode", "cool")
    v.on_state("casita-1", "target_c", "22.0")
    v.on_state("casita-1", "fan", "auto")
    v.on_state("casita-1", "swing", "off")
    assert unit.unconfirmed is False

    clock.advance(11)
    v.tick(clock.now())
    assert len(pub.calls) == 1  # confirmed; no retry


def test_target_c_tolerance(registry, clock):
    unit = registry.get("casita-1")
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"target_c": 22.0})

    # Outside tolerance: does not confirm.
    v.on_state("casita-1", "target_c", "23.0")
    clock.advance(11)
    v.tick(clock.now())
    assert len(pub.calls) == 2  # retried because not confirmed

    # Within tolerance: confirms.
    v.on_state("casita-1", "target_c", "22.2")
    assert unit.unconfirmed is False
    assert abs(22.2 - 22.0) <= TARGET_C_TOLERANCE


def test_partial_confirmation_then_retry_then_confirm(registry, clock):
    unit = registry.get("casita-1")
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"mode": "cool", "target_c": 22.0})
    v.on_state("casita-1", "mode", "cool")

    clock.advance(CONFIRM_TIMEOUT.total_seconds() + 1)
    v.tick(clock.now())
    assert len(pub.calls) == 2  # retried; target_c still outstanding
    assert unit.unconfirmed is False  # not warned yet, only one attempt used

    v.on_state("casita-1", "target_c", "22.0")
    assert unit.unconfirmed is False


def test_no_confirmation_warns_after_two_attempts(registry, clock, caplog):
    unit = registry.get("casita-1")
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"mode": "cool"})

    clock.advance(11)
    v.tick(clock.now())
    assert len(pub.calls) == 2
    assert unit.unconfirmed is False

    clock.advance(11)
    with caplog.at_level(logging.WARNING):
        v.tick(clock.now())
    assert len(pub.calls) == 2  # no more retries
    assert unit.unconfirmed is True
    assert any("UNCONFIRMED" in r.message for r in caplog.records)

    # Further ticks change nothing.
    clock.advance(1000)
    v.tick(clock.now())
    assert len(pub.calls) == 2
    assert unit.unconfirmed is True


def test_late_state_after_unconfirmed_clears_flag(registry, clock):
    unit = registry.get("casita-1")
    unit.state = {"target_c": 22.0, "fan": "auto", "swing": "off"}  # only mode will be awaited
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"mode": "cool"})
    clock.advance(11)
    v.tick(clock.now())
    clock.advance(11)
    v.tick(clock.now())
    assert unit.unconfirmed is True

    v.on_state("casita-1", "mode", "cool")
    assert unit.unconfirmed is False


def test_mirror_pruning_makes_resend_instant_noop(registry, clock):
    unit = registry.get("casita-1")
    unit.state = {"mode": "off", "target_c": 22.0, "fan": "auto", "swing": "off"}
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"mode": "off"})
    assert len(pub.calls) == 1  # absolute-state resend still happens
    assert unit.unconfirmed is False

    clock.advance(11)
    v.tick(clock.now())
    assert len(pub.calls) == 1  # nothing pending, no retry
    assert unit.unconfirmed is False


def test_new_send_replaces_old_pending(registry, clock):
    unit = registry.get("casita-1")
    unit.state = {"target_c": 22.0, "fan": "auto", "swing": "off"}  # only mode will be awaited
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"mode": "cool", "target_c": 22.0})
    v.send(unit, {"mode": "heat", "target_c": 20.0})
    assert len(pub.calls) == 2

    # Stale state matching the old (replaced) command must not confirm anything.
    v.on_state("casita-1", "mode", "cool")
    v.on_state("casita-1", "target_c", "20.0")
    v.on_state("casita-1", "mode", "heat")
    assert unit.unconfirmed is False

    clock.advance(11)
    v.tick(clock.now())
    assert len(pub.calls) == 2  # fully confirmed, no retry


def test_unparseable_target_c_state_does_not_confirm_or_crash(registry, clock):
    unit = registry.get("casita-1")
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"target_c": 22.0})
    v.on_state("casita-1", "target_c", "not-a-number")  # must not raise
    assert unit.unconfirmed is False  # still pending, not yet timed out

    clock.advance(11)
    v.tick(clock.now())
    assert len(pub.calls) == 2  # retried since never confirmed


def test_unparseable_target_c_in_mirror_does_not_crash_on_send(registry, clock):
    unit = registry.get("casita-1")
    unit.state = {"target_c": "garbage"}
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"target_c": 22.0})  # must not raise
    assert len(pub.calls) == 1


def test_unverifiable_fields_are_published_but_not_awaited(registry, clock):
    """off_timer_min has no state topic on the node, so it must never be
    part of the confirmation set (else it times out and the retry re-arms
    the timer with another IR blast and another beep)."""
    unit = registry.get("casita-1")
    unit.state = {"mode": "cool", "target_c": 22.0, "fan": "auto", "swing": "off"}
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"mode": "cool", "off_timer_min": 510})
    assert len(pub.calls) == 1
    sent = pub.calls[0][1]
    assert sent["mode"] == "cool" and sent["off_timer_min"] == 510
    assert unit.unconfirmed is False

    clock.advance(11)
    v.tick(clock.now())
    assert len(pub.calls) == 1  # nothing pending: no retry, no second beep


def test_unverifiable_field_alongside_unconfirmed_mode_awaits_only_mode(registry, clock):
    unit = registry.get("casita-1")
    unit.state = {"target_c": 22.0, "fan": "auto", "swing": "off"}  # only mode will be awaited
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"mode": "cool", "off_timer_min": 510})
    v.on_state("casita-1", "mode", "cool")
    assert unit.unconfirmed is False

    clock.advance(11)
    v.tick(clock.now())
    assert len(pub.calls) == 1


# --------------------------------------------------------------------------
# off-timer record (a mirror of the last commanded timer; the AC never
# reports one back). Written here so both arming paths produce one row.
# --------------------------------------------------------------------------


def test_send_records_off_timer(registry, clock):
    unit = registry.get("casita-1")
    unit.state = {"mode": "cool"}
    v = Verifier(registry, Recorder(), clock)

    v.send(unit, {"mode": "cool", "off_timer_min": 120})

    assert unit.off_timer(clock.now()) == clock.now() + timedelta(minutes=120)


def test_send_zero_clears_off_timer(registry, clock):
    unit = registry.get("casita-1")
    unit.state = {"mode": "cool"}
    v = Verifier(registry, Recorder(), clock)

    v.send(unit, {"mode": "cool", "off_timer_min": 120})
    v.send(unit, {"mode": "cool", "off_timer_min": 0})

    assert unit.off_timer(clock.now()) is None


def test_send_mode_off_clears_off_timer(registry, clock):
    unit = registry.get("casita-1")
    unit.state = {"mode": "cool"}
    v = Verifier(registry, Recorder(), clock)

    v.send(unit, {"mode": "cool", "off_timer_min": 120})
    v.send(unit, {"mode": "off"})

    assert unit.off_timer(clock.now()) is None


def test_send_short_frame_leaves_off_timer_alone(registry, clock):
    """A fan/target change is a short frame: the AC keeps its countdown."""
    unit = registry.get("casita-1")
    unit.state = {"mode": "cool"}
    v = Verifier(registry, Recorder(), clock)

    v.send(unit, {"mode": "cool", "off_timer_min": 120})
    armed = unit.off_timer(clock.now())
    clock.advance(60)
    v.send(unit, {"fan": "low"})

    assert unit.off_timer(clock.now()) == armed


# --------------------------------------------------------------------------
# Full-state sends: Casatron owns the desired state, the node fills in nothing
# --------------------------------------------------------------------------


def test_send_always_publishes_full_state(registry, store, clock):
    """A partial command is merged over Casatron's persisted desired state so
    every frame carries mode/target_c/fan/swing. The node's own memory must
    never decide a field (2026-09-02: a plain 'cool' went out with swing
    vertical because the node remembered it)."""
    unit = registry.get("casita-1")
    store.set_desired("casita-1", {"mode": "cool", "target_c": 23.0, "fan": "medium", "swing": "off"})
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"target_c": 21.0})

    assert pub.calls == [("casita-1", {"mode": "cool", "target_c": 21.0, "fan": "medium", "swing": "off", **EXTRAS_OFF})]
    assert unit.last_commanded == {"mode": "cool", "target_c": 21.0, "fan": "medium", "swing": "off", **EXTRAS_OFF}


def test_send_persists_desired_state(registry, store, clock):
    unit = registry.get("casita-1")
    store.set_desired("casita-1", {"mode": "cool", "target_c": 23.0, "fan": "medium", "swing": "off"})
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"fan": "high", "off_timer_min": 60})

    assert store.get_desired("casita-1") == {"mode": "cool", "target_c": 23.0, "fan": "high", "swing": "off", **EXTRAS_OFF}
    sent = pub.calls[0][1]
    assert sent["off_timer_min"] == 60 and sent["fan"] == "high"


def test_send_seeds_desired_from_mirror_when_no_record(registry, store, clock):
    """First command ever on a fresh store: the node's last-transmitted state
    is the best available guess, and from then on Casatron owns it."""
    unit = registry.get("casita-1")
    unit.state = {"mode": "heat", "target_c": 24.0, "fan": "low", "swing": "vertical"}
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"mode": "cool"})

    assert pub.calls == [("casita-1", {"mode": "cool", "target_c": 24.0, "fan": "low", "swing": "vertical", **EXTRAS_OFF})]
    assert store.get_desired("casita-1") == {"mode": "cool", "target_c": 24.0, "fan": "low", "swing": "vertical", **EXTRAS_OFF}


def test_send_seeds_desired_from_config_when_nothing_known(registry, store, clock):
    """No record and an empty mirror: fall back to the schedule's own
    settings and swing off, so a frame is never built from node memory."""
    unit = registry.get("casita-1")
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"mode": "off"})

    assert pub.calls == [("casita-1", {"mode": "off", "target_c": 22.0, "fan": "auto", "swing": "off", **EXTRAS_OFF})]


def test_is_awaiting_only_inside_confirm_window(registry, clock):
    UNIT_ID = "casita-1"
    """is_awaiting mirrors the verifier's own window: true from send until the
    echo lands, false once confirmed, and false after it gives up (the UI shows
    the unconfirmed badge instead). An uncommanded state change afterwards --
    the AC turning itself off on its timer -- never makes it true again."""
    pub = Recorder()
    v = Verifier(registry, pub, clock)
    u = registry.get(UNIT_ID)
    assert v.is_awaiting(UNIT_ID) is False

    v.send(u, {"mode": "cool", "target_c": 22.0, "fan": "auto", "swing": "off"})
    assert v.is_awaiting(UNIT_ID) is True
    for f, val in (("mode", "cool"), ("target_c", "22.0"), ("fan", "auto"), ("swing", "off")):
        v.on_state(UNIT_ID, f, val)
    assert v.is_awaiting(UNIT_ID) is False

    # The AC's own off timer elapses: the node reports off, nothing was sent.
    v.on_state(UNIT_ID, "mode", "off")
    assert v.is_awaiting(UNIT_ID) is False

    # Give-up path: two timeouts -> unconfirmed, and no longer awaiting.
    v.send(u, {"mode": "heat", "target_c": 22.0, "fan": "auto", "swing": "off"})
    assert v.is_awaiting(UNIT_ID) is True
    clock.advance(11); v.tick(clock.now())
    assert v.is_awaiting(UNIT_ID) is True
    clock.advance(11); v.tick(clock.now())
    assert v.is_awaiting(UNIT_ID) is False
    assert u.unconfirmed is True


def test_half_degree_target_snaps_to_whole_c_like_the_firmware(registry, store, clock):
    """The AC takes whole °C and the firmware lrounds (half away from zero), so
    26.5 goes out as 27 on IR. Casatron must send and await 27, not 26.5 —
    the node otherwise reports "26" and verify retries (an extra chime).
    Regression for 2026-11-06 22:26: 80 °F -> 26.5 -> IR 27C -> UNCONFIRMED."""
    unit = registry.get("casita-1")
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"mode": "heat", "target_c": 26.5})

    assert pub.calls[-1][1]["target_c"] == 27.0
    assert unit.last_commanded["target_c"] == 27.0
    assert unit.desired_state()["target_c"] == 27.0

    for f, val in (("mode", "heat"), ("target_c", "27"), ("fan", "auto"), ("swing", "off")):
        v.on_state("casita-1", f, val)
    assert unit.unconfirmed is False
    clock.advance(11)
    v.tick(clock.now())
    assert len(pub.calls) == 1  # no retry


def test_whole_c_snapping_rounds_half_up_not_to_even(registry, clock):
    unit = registry.get("casita-1")
    pub = Recorder()
    v = Verifier(registry, pub, clock)
    for sent, want in ((24.5, 25.0), (22.4, 22.0), (22.6, 23.0), (16.0, 16.0)):
        v.send(unit, {"target_c": sent})
        assert pub.calls[-1][1]["target_c"] == want, sent


def test_stale_half_degree_desired_state_is_snapped_on_next_send(registry, store, clock):
    """A desired target_c persisted before the fix (e.g. 26.5) goes out whole."""
    unit = registry.get("casita-1")
    pub = Recorder()
    v = Verifier(registry, pub, clock)
    unit.set_desired_state({"mode": "heat", "target_c": 26.5, "fan": "medium", "swing": "off"})

    v.send(unit, {"fan": "high"})

    assert pub.calls[-1][1]["target_c"] == 27.0


# --- extra IR fields, turbo, last active mode -------------------------------

from casatron.config import DESIRED_FIELDS  # noqa: E402


def _confirm_old_fields(v, payload):
    for field in ("mode", "target_c", "fan", "swing"):
        v.on_state("casita-1", field, str(payload[field]))


def test_send_carries_every_extra_field_seeded_false(registry, store, clock):
    unit = registry.get("casita-1")
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"mode": "cool"})

    published = pub.calls[0][1]
    assert len(DESIRED_FIELDS) == 11
    for field in DESIRED_FIELDS:
        assert field in published
    for field in EXTRA_FIELDS:
        assert published[field] is False
        assert store.get_desired("casita-1")[field] is False
    assert len(EXTRA_FIELDS) == 7


def test_existing_desired_store_seeds_extras_false(registry, store):
    store.set_desired("casita-1", {
        "mode": "cool", "target_c": 22.0, "fan": "auto", "swing": "off"})
    unit = registry.get("casita-1")
    assert unit.full_state({})["quiet"] is False


def test_extras_merge_and_persist(registry, clock):
    unit = registry.get("casita-1")
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"quiet": True})
    v.send(unit, {"fan": "high"})

    assert pub.calls[1][1]["quiet"] is True


def test_extras_not_awaited_until_node_reports_them(registry, clock):
    unit = registry.get("casita-1")
    pub = Recorder()
    v = Verifier(registry, pub, clock)
    assert unit.extras_seen is False

    v.send(unit, {"quiet": True})
    _confirm_old_fields(v, pub.calls[0][1])
    clock.advance(11)
    v.tick(clock.now())

    assert len(pub.calls) == 1
    assert unit.unconfirmed is False


def test_extras_confirmed_from_state_topic(registry, clock):
    unit = registry.get("casita-1")
    pub = Recorder()
    v = Verifier(registry, pub, clock)
    unit.extras_seen = True

    v.send(unit, {"sleep": True})
    _confirm_old_fields(v, pub.calls[0][1])
    for field in EXTRA_FIELDS:
        v.on_state("casita-1", field, "true" if field == "sleep" else "false")
    clock.advance(11)
    v.tick(clock.now())
    assert len(pub.calls) == 1
    assert v.is_awaiting("casita-1") is False

    # Node reports sleep still off: the retry fires once at +10 s.
    v.send(unit, {"sleep": True})
    _confirm_old_fields(v, pub.calls[1][1])
    for field in EXTRA_FIELDS:
        v.on_state("casita-1", field, "false")
    clock.advance(11)
    v.tick(clock.now())
    assert len(pub.calls) == 3


def test_turbo_confirms_on_fan_state(registry, clock):
    unit = registry.get("casita-1")
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"fan": "turbo"})
    assert "fan" in v._pending["casita-1"].awaiting
    v.on_state("casita-1", "fan", "turbo")
    assert "fan" not in v._pending["casita-1"].awaiting


def test_last_active_mode(registry, store, clock, cfg):
    from casatron.registry import Registry

    unit = registry.get("casita-1")
    pub = Recorder()
    v = Verifier(registry, pub, clock)
    assert unit.last_active_mode() == "cool"

    v.send(unit, {"mode": "heat"})
    v.send(unit, {"mode": "off"})
    assert unit.last_active_mode() == "heat"

    unit.persist_last_active_mode("dry")
    assert unit.last_active_mode() == "dry"

    v.send(unit, {"mode": "off", "wake_mode": "fan_only", "on_timer_min": 60})
    assert unit.last_active_mode() == "fan_only"

    again = Registry(cfg, store).get("casita-1")
    assert again.last_active_mode() == "fan_only"


def test_auto_confirms_on_the_nodes_heat_cool_echo(registry, clock):
    """ESPHome reports the "auto" command back as "heat_cool": that is a
    confirmation, not a mismatch to retry (a second chime) and flag."""
    unit = registry.get("casita-1")
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"mode": "auto", "target_c": 22.0, "fan": "auto", "swing": "off"})
    for f, val in (("mode", "heat_cool"), ("target_c", "22.0"), ("fan", "auto"),
                   ("swing", "off")):
        v.on_state("casita-1", f, val)

    assert v.is_awaiting("casita-1") is False
    clock.advance(25)
    v.tick(clock.now())
    assert len(pub.calls) == 1  # no retry
    assert unit.unconfirmed is False


def test_mirror_already_heat_cool_needs_no_mode_await(registry, clock):
    unit = registry.get("casita-1")
    unit.state = {"mode": "heat_cool", "target_c": 22.0, "fan": "auto", "swing": "off"}
    v = Verifier(registry, Recorder(), clock)
    v.send(unit, {"mode": "auto"})
    assert v._pending.get("casita-1") is None or "mode" not in v._pending[
        "casita-1"].awaiting

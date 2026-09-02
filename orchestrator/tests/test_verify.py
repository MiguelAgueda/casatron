"""Tests for casatron.verify — command send + confirm/retry state machine.

Uses the shared registry/store/clock fixtures from conftest.py (unit id
"casita-1", FakeClock starting 2026-08-25 19:00 UTC). No threads, no
sleep — tick()/on_state() are driven directly against the FakeClock.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from casatron.verify import CONFIRM_TIMEOUT, TARGET_C_TOLERANCE, Verifier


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
    assert unit.last_commanded == {"mode": "cool", "target_c": 22.0, "fan": "auto"}
    assert store.get_last_mode("casita-1") == "cool"

    v.on_state("casita-1", "mode", "cool")
    v.on_state("casita-1", "target_c", "22.0")
    v.on_state("casita-1", "fan", "auto")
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
    unit.state = {"mode": "off"}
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
    unit.state = {"mode": "cool"}
    pub = Recorder()
    v = Verifier(registry, pub, clock)

    v.send(unit, {"mode": "cool", "off_timer_min": 510})
    assert pub.calls == [("casita-1", {"mode": "cool", "off_timer_min": 510})]
    assert unit.unconfirmed is False

    clock.advance(11)
    v.tick(clock.now())
    assert len(pub.calls) == 1  # nothing pending: no retry, no second beep


def test_unverifiable_field_alongside_unconfirmed_mode_awaits_only_mode(registry, clock):
    unit = registry.get("casita-1")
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

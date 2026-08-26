"""Tests for casatron.heartbeat. No threads are started — beat_once() is driven
directly against the FakeClock from conftest.py."""
from __future__ import annotations

from casatron.heartbeat import HEARTBEAT_TOPIC, INTERVAL_S, Heartbeat


class Recorder:
    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def __call__(self, topic: str, payload: str) -> None:
        self.calls.append((topic, payload))


def test_beat_once_publishes_epoch_seconds(clock):
    pub = Recorder()
    hb = Heartbeat(pub, clock)

    hb.beat_once()

    assert len(pub.calls) == 1
    topic, payload = pub.calls[0]
    assert topic == HEARTBEAT_TOPIC == "casatron/heartbeat"
    assert payload == str(int(clock.now().timestamp()))


def test_two_beats_after_advance_have_increasing_epochs(clock):
    pub = Recorder()
    hb = Heartbeat(pub, clock)

    hb.beat_once()
    clock.advance(60)
    hb.beat_once()

    assert len(pub.calls) == 2
    t1 = int(pub.calls[0][1])
    t2 = int(pub.calls[1][1])
    assert t2 - t1 == 60
    assert t2 > t1


def test_interval_is_sixty_seconds():
    assert INTERVAL_S == 60.0


def test_thread_is_named_daemon(clock):
    hb = Heartbeat(Recorder(), clock)
    assert hb.daemon is True
    assert hb.name == "heartbeat"

"""End-to-end test against a real local broker + fake_casita subprocess.

Run via `make integration`, which starts an anonymous mosquitto on
CASATRON_TEST_MQTT_PORT and tears it down. The scheduler is driven by a
hybrid clock: settable "now" for decisions (compressed clock) but real
short sleeps for MQTT round-trips.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from casatron.config import MqttConfig, load_config
from casatron.mqtt import MqttClient, bind_units, climate_set_topic
from casatron.registry import Registry
from casatron.scheduler import Scheduler
from casatron.store import Store
from casatron.verify import Verifier

pytestmark = pytest.mark.integration

PORT = int(os.environ.get("CASATRON_TEST_MQTT_PORT", "18830"))
TZ = ZoneInfo("America/Los_Angeles")


class HybridClock:
    """Settable now() for compressed scheduler time; real (capped) sleeps."""

    def __init__(self, start: datetime):
        self._now = start

    def now(self) -> datetime:
        return self._now

    def set(self, dt: datetime) -> None:
        self._now = dt

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)

    def sleep(self, seconds: float) -> None:
        time.sleep(min(seconds, 0.05))


def wait_for(predicate, timeout=10.0, interval=0.1, desc="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {desc}")


@pytest.fixture
def fake_casita_proc(request):
    """Launch fake_casita as a subprocess; extra args via request.param."""
    extra = getattr(request, "param", [])
    script = Path(__file__).parent / "fake_casita.py"
    proc = subprocess.Popen(
        [sys.executable, str(script), "--port", str(PORT),
         "--delay", "0.3", "--temp-interval", "0.5", "--base-temp", "26.0", *extra],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    yield proc
    proc.terminate()
    proc.wait(timeout=5)


@pytest.fixture
def rig(cfg, store, fake_casita_proc):
    """Registry + MqttClient + Verifier + Scheduler wired against the broker."""
    mqtt_cfg = MqttConfig(host="127.0.0.1", port=PORT, username="", password="")
    registry = Registry(cfg, store)
    client = MqttClient(mqtt_cfg, client_id="casatron-test")
    # 12:00 PDT on 2026-08-25
    clock = HybridClock(datetime(2026, 8, 25, 19, 0, tzinfo=timezone.utc))

    def publish_set(unit, payload):
        client.publish_json(climate_set_topic(unit.cfg.id, unit.cfg.climate_object_id), payload)

    verifier = Verifier(registry, publish_set, clock)
    bind_units(client, registry, verifier, clock)

    set_commands = []
    client.subscribe("casita-1/climate/ac/set",
                     lambda topic, payload: set_commands.append(payload))
    client.connect(timeout=10)

    scheduler = Scheduler(registry, verifier, store, clock, TZ)
    yield registry, client, clock, verifier, scheduler, set_commands
    client.stop()


def _pump(scheduler, clock, seconds=12.0, step=0.2):
    """Advance the hybrid clock and tick, letting real MQTT echoes land."""
    elapsed = 0.0
    while elapsed < seconds:
        time.sleep(step)
        clock.advance(step)
        scheduler.tick(clock.now())
        elapsed += step


def test_full_on_verify_off_cycle(rig):
    registry, client, clock, verifier, scheduler, set_commands = rig
    unit = registry.get("casita-1")

    wait_for(lambda: unit.available, desc="fake casita online")
    wait_for(lambda: unit.temp is not None, desc="temperature reading")
    assert unit.temp.value_c > 24.5  # gate will pass (base temp 26.0)

    scheduler.startup()

    # Jump to tonight's 22:30 PDT on-check.
    clock.set(datetime(2026, 8, 26, 5, 30, 1, tzinfo=timezone.utc))
    # Re-stamp the temp reading as fresh at the compressed "now".
    from casatron.registry import TempReading
    unit.temp = TempReading(unit.temp.value_c, clock.now())
    scheduler.tick(clock.now())

    wait_for(lambda: unit.state.get("mode") == "cool", desc="cool state echoed")
    _pump(scheduler, clock, seconds=1.0)
    assert unit.unconfirmed is False
    assert unit.last_commanded["mode"] == "cool"
    on_commands = len(set_commands)
    assert on_commands >= 1

    # Five seconds after ON, the off-timer follow-up goes out on the set
    # topic: same mode plus minutes until 07:00 (22:30 -> 07:00 = 510).
    _pump(scheduler, clock, seconds=6.0)
    wait_for(lambda: len(set_commands) >= on_commands + 1, desc="off-timer follow-up publish")
    timer_cmd = json.loads(set_commands[-1])
    # Full state on every frame (Casatron owns it), plus the one-shot timer.
    assert timer_cmd == {"mode": "cool", "target_c": 22.0, "fan": "auto", "swing": "off",
                         "quiet": False, "sleep": False, "powerful": False, "econo": False,
                         "breeze": False, "display": False, "ion": False,
                         "off_timer_min": 510}
    # The timer field has no state topic; it must not leave the unit unconfirmed.
    _pump(scheduler, clock, seconds=11.0)
    assert unit.unconfirmed is False
    after_timer = len(set_commands)

    # Jump to 07:00 PDT off job (on-check also due but fails harmlessly on stale temp).
    # Off is silent: nothing is published, the AC is on its own timer.
    clock.set(datetime(2026, 8, 26, 14, 0, 1, tzinfo=timezone.utc))
    scheduler.tick(clock.now())
    _pump(scheduler, clock, seconds=32.0, step=1.0)
    time.sleep(0.5)
    assert len(set_commands) == after_timer
    assert unit.state.get("mode") == "cool"  # fake casita never heard an OFF


@pytest.mark.parametrize("fake_casita_proc", [["--drop-first-command"]], indirect=True)
def test_dropped_first_command_retries_once_then_confirms(rig):
    registry, client, clock, verifier, scheduler, set_commands = rig
    unit = registry.get("casita-1")
    wait_for(lambda: unit.available, desc="fake casita online")

    verifier.send(unit, {"mode": "cool", "target_c": 22.0, "fan": "auto"})
    # First command is dropped by the fake; drive time past the 10s deadline.
    _pump(scheduler, clock, seconds=11.0)
    wait_for(lambda: unit.state.get("mode") == "cool", desc="state after retry")
    _pump(scheduler, clock, seconds=1.0)
    assert unit.unconfirmed is False
    # Exactly two publishes reached the set topic: original + one retry.
    time.sleep(0.5)
    assert len(set_commands) == 2

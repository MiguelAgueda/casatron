"""Publishes an epoch-seconds heartbeat to casatron/heartbeat every 60s.

Each casita node treats the absence of this heartbeat for a configurable window
(default 6h) as a dead-man's switch: it transmits AC OFF once (spec section 2,
section 8 watchdog). Because of that, this thread MUST be started only after the
MQTT connection is up and the service is fully initialized — a half-alive
orchestrator must not feed the node watchdog and mask its own outage. Enforcing
that ordering is the caller's job (__main__), not this module's.
"""
from __future__ import annotations

import logging
import threading
from typing import Callable

from casatron.clock import Clock

logger = logging.getLogger(__name__)

INTERVAL_S = 60.0

# mqtt.py declares this same topic constant; duplicated here (rather than
# importing casatron.mqtt) so this module has no dependency on it.
HEARTBEAT_TOPIC = "casatron/heartbeat"

# Performs the actual publish: QoS 1, retain=False, wired by the caller.
PublishFn = Callable[[str, str], None]


class Heartbeat(threading.Thread):
    def __init__(self, publish_fn: PublishFn, clock: Clock) -> None:
        super().__init__(daemon=True, name="heartbeat")
        self._publish_fn = publish_fn
        self._clock = clock
        self._stop_event = threading.Event()

    def beat_once(self) -> None:
        payload = str(int(self._clock.now().timestamp()))
        self._publish_fn(HEARTBEAT_TOPIC, payload)

    def run(self) -> None:
        logger.info("heartbeat started, interval=%ss", INTERVAL_S)
        while not self._stop_event.is_set():
            self.beat_once()
            self._clock.sleep(INTERVAL_S)

    def stop(self) -> None:
        self._stop_event.set()

"""IR self-check: the node's transmitted frames matched against what its own
receiver saw, so the log records whether IR actually left the LED.

Background (2026-09-07): the AC ignored every node frame for an hour while
Casatron's verifier reported success throughout, because the verifier only
confirms the node's MQTT echo of its climate state; IR is one-way. The node
now publishes each frame it transmits (``<device>/ir/tx``) and each burst its
receiver decodes (``<device>/ir/rx``, which sees the node's own LED reflected
off the AC as well as the OEM remote). This module:

- names every frame in the log (power/mode/temp/fan/swing/timers),
- logs ``IR self-check ok`` when a TX is echoed within ECHO_WINDOW,
- WARNs ``IR self-check FAILED`` when it is not (nothing left the LED, or
  the receiver cannot see it),
- logs remote presses as ``IR RX external``, a record Casatron never had.

Logging only: no climate state is changed here.
"""
from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

from casatron.clock import Clock

logger = logging.getLogger(__name__)

# The echo arrives within milliseconds of the transmission; two seconds is
# generous enough to absorb MQTT ordering on a busy node.
ECHO_WINDOW = timedelta(seconds=2)

SECTION_LEN = 7
MODES = {0: "auto", 1: "cool", 2: "dry", 3: "fan", 4: "heat"}
FANS = {0: "auto", 2: "low", 4: "med", 5: "high", 6: "auto2", 7: "turbo"}
SWINGS = {2: "V", 3: "H", 4: "both", 7: "off"}


def _parse_hex(hex_bytes: str) -> list[int]:
    try:
        return [int(tok, 16) for tok in hex_bytes.split()]
    except ValueError:
        return []


def describe_frame(hex_bytes: str) -> str:
    """Human-readable summary of a Samsung AQV frame given as 'AA BB ...'.

    Field layout follows samsung_aqv_frame.h: power in the header's last byte
    (0xF0 on / 0xC0 off), the data section's byte 2 swing, byte 4 temp,
    byte 5 fan+mode, and the optional middle section's timers.
    """
    b = _parse_hex(hex_bytes)
    if len(b) < SECTION_LEN or len(b) % SECTION_LEN:
        return "undecodable"
    power = "on" if b[6] == 0xF0 else "off" if b[6] == 0xC0 else f"0x{b[6]:02X}"
    if len(b) == SECTION_LEN:
        return f"power={power} (header section only)"
    data = b[-SECTION_LEN:]
    swing = SWINGS.get((data[2] >> 4) & 0x07, str((data[2] >> 4) & 0x07))
    temp = 16 + (data[4] >> 4)
    fan = FANS.get((data[5] >> 1) & 0x07, str((data[5] >> 1) & 0x07))
    mode = MODES.get((data[5] >> 4) & 0x07, str((data[5] >> 4) & 0x07))
    out = f"power={power} mode={mode} temp={temp}C fan={fan} swing={swing}"
    if len(b) == 3 * SECTION_LEN:
        t = b[SECTION_LEN:2 * SECTION_LEN]
        flags = t[5]
        off_min = ((t[2] >> 7) | ((t[3] & 0x0F) << 1)) * 60 + ((t[2] >> 4) & 0x07) * 10
        on_min = ((t[3] >> 7) | ((t[4] & 0x0F) << 1)) * 60 + ((t[3] >> 4) & 0x07) * 10
        timers = []
        if flags & 0x04:
            timers.append(f"off_timer={off_min // 60}h{off_min % 60:02d}")
        if flags & 0x02:
            timers.append(f"on_timer={on_min // 60}h{on_min % 60:02d}")
        out += " " + (" ".join(timers) if timers else "timers=none")
    return out


@dataclass
class _PendingTx:
    hex_bytes: str
    sent_at: datetime
    deadline: datetime


class IrSelfCheck(threading.Thread):
    """on_tx/on_rx are called from the MQTT thread; the thread body only
    drives tick() once a second so a missing echo is reported on time."""

    TICK_S = 1.0

    def __init__(self, clock: Clock, window: timedelta = ECHO_WINDOW) -> None:
        super().__init__(daemon=True, name="ir-self-check")
        self._clock = clock
        self._window = window
        self._lock = threading.Lock()
        self._pending: dict[str, _PendingTx] = {}
        self._stop_event = threading.Event()
        self.failures = 0  # lifetime count of TX frames never echoed

    def run(self) -> None:
        while not self._stop_event.is_set():
            self.tick(self._clock.now())
            self._clock.sleep(self.TICK_S)

    def stop(self) -> None:
        self._stop_event.set()

    def on_tx(self, unit_id: str, payload: str) -> None:
        msg = _load(unit_id, "tx", payload)
        if msg is None:
            return
        hex_bytes = str(msg.get("bytes", ""))
        now = self._clock.now()
        with self._lock:
            stale = self._pending.pop(unit_id, None)
            self._pending[unit_id] = _PendingTx(hex_bytes, now, now + self._window)
        if stale is not None:
            self._report_failure(unit_id, stale)
        logger.info(
            "unit=%s IR TX %d bytes: %s [%s]",
            unit_id, len(hex_bytes.split()), describe_frame(hex_bytes), hex_bytes,
        )

    def on_rx(self, unit_id: str, payload: str) -> None:
        msg = _load(unit_id, "rx", payload)
        if msg is None:
            return
        hex_bytes = str(msg.get("bytes", ""))
        edges = msg.get("edges", "?")
        if not msg.get("ok", False):
            logger.warning(
                "unit=%s IR RX garbled: %s edges, %d bytes decoded, checksum bad [%s]",
                unit_id, edges, len(hex_bytes.split()), hex_bytes,
            )
            return
        now = self._clock.now()
        with self._lock:
            pending = self._pending.get(unit_id)
            matched = pending is not None and pending.hex_bytes == hex_bytes
            if matched:
                del self._pending[unit_id]
        if matched:
            assert pending is not None
            logger.info(
                "unit=%s IR self-check ok: echo of %s after %.3fs",
                unit_id, describe_frame(hex_bytes), (now - pending.sent_at).total_seconds(),
            )
        else:
            logger.info(
                "unit=%s IR RX external %d bytes: %s [%s]",
                unit_id, len(hex_bytes.split()), describe_frame(hex_bytes), hex_bytes,
            )

    def tick(self, now: datetime) -> None:
        with self._lock:
            expired = [
                (unit_id, p) for unit_id, p in self._pending.items() if now >= p.deadline
            ]
            for unit_id, _ in expired:
                del self._pending[unit_id]
        for unit_id, pending in expired:
            self._report_failure(unit_id, pending)

    def _report_failure(self, unit_id: str, pending: _PendingTx) -> None:
        self.failures += 1
        logger.warning(
            "unit=%s IR self-check FAILED: no echo of %s within %ss -- nothing left the LED, "
            "or the receiver cannot see it [%s]",
            unit_id, describe_frame(pending.hex_bytes), self._window.total_seconds(),
            pending.hex_bytes,
        )


def _load(unit_id: str, kind: str, payload: str) -> dict | None:
    try:
        msg = json.loads(payload)
    except ValueError:
        msg = None
    if not isinstance(msg, dict) or "bytes" not in msg:
        logger.warning("unit=%s IR %s payload unparseable: %r", unit_id, kind, payload[:120])
        return None
    return msg

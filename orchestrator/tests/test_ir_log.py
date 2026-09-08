"""Tests for casatron.ir_log: the node's IR self-check as seen from the Pi.

The node publishes every frame it transmits (ir/tx) and every burst its
receiver decodes (ir/rx). IrSelfCheck matches them, names the frames in the
log, and warns when a TX has no echo -- the one signal that nothing left
the LED. Driven directly against the FakeClock, no broker.
"""
from __future__ import annotations

import json
import logging
from datetime import timedelta

from casatron.ir_log import ECHO_WINDOW, IrSelfCheck, describe_frame

ON_SHORT = "02 92 0F 00 00 00 F0 01 F2 FE 01 70 18 F0"
OFF_EXT = "02 B2 0F 00 00 00 C0 01 D2 0F 00 00 00 00 01 12 FF 01 70 18 C0"
TIMER_30 = "02 92 0F 00 00 00 F0 01 A2 3F 00 00 04 00 01 F2 FE 01 70 18 F0"
OEM_ON = "02 92 0F 00 00 00 F0 01 12 AF 01 A0 1A F0"


def test_describe_short_on_frame():
    assert describe_frame(ON_SHORT) == "power=on mode=cool temp=23C fan=med swing=off"


def test_describe_extended_off_frame_carries_mode_and_no_timer():
    assert describe_frame(OFF_EXT) == "power=off mode=cool temp=23C fan=med swing=off timers=none"


def test_describe_off_timer_frame():
    assert describe_frame(TIMER_30) == "power=on mode=cool temp=23C fan=med swing=off off_timer=0h30"


def test_describe_header_only_and_garbage():
    assert describe_frame("02 92 0F 00 00 00 F0") == "power=on (header section only)"
    assert describe_frame("") == "undecodable"


def tx(hex_bytes: str) -> str:
    return json.dumps({"bytes": hex_bytes, "len": len(hex_bytes.split())})


def rx(hex_bytes: str, ok: bool = True, edges: int = 231) -> str:
    return json.dumps({"bytes": hex_bytes, "len": len(hex_bytes.split()), "ok": ok, "edges": edges})


def test_tx_then_matching_rx_is_self_check_ok(clock, caplog):
    check = IrSelfCheck(clock)
    with caplog.at_level(logging.INFO, logger="casatron.ir_log"):
        check.on_tx("casita-1", tx(ON_SHORT))
        clock.advance(0.2)
        check.on_rx("casita-1", rx(ON_SHORT))
        check.tick(clock.now() + ECHO_WINDOW)
    msgs = [r.getMessage() for r in caplog.records]
    assert any("IR TX" in m and "power=on mode=cool temp=23C" in m for m in msgs)
    assert any("IR self-check ok" in m for m in msgs)
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)
    assert check.failures == 0


def test_tx_without_echo_warns_after_window(clock, caplog):
    check = IrSelfCheck(clock)
    with caplog.at_level(logging.INFO, logger="casatron.ir_log"):
        check.on_tx("casita-1", tx(OFF_EXT))
        check.tick(clock.now() + ECHO_WINDOW - timedelta(milliseconds=1))
        assert check.failures == 0
        check.tick(clock.now() + ECHO_WINDOW)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "IR self-check FAILED" in warnings[0] and "power=off" in warnings[0]
    assert check.failures == 1
    # Reported once, not on every subsequent tick.
    check.tick(clock.now() + ECHO_WINDOW * 3)
    assert check.failures == 1


def test_rx_with_no_pending_tx_is_logged_as_external(clock, caplog):
    check = IrSelfCheck(clock)
    with caplog.at_level(logging.INFO, logger="casatron.ir_log"):
        check.on_rx("casita-1", rx(OEM_ON))
    msgs = [r.getMessage() for r in caplog.records]
    assert any("IR RX external" in m and "temp=26C fan=high swing=V" in m for m in msgs)


def test_rx_that_differs_from_pending_tx_does_not_satisfy_it(clock, caplog):
    check = IrSelfCheck(clock)
    with caplog.at_level(logging.INFO, logger="casatron.ir_log"):
        check.on_tx("casita-1", tx(ON_SHORT))
        check.on_rx("casita-1", rx(OEM_ON))
        check.tick(clock.now() + ECHO_WINDOW)
    assert check.failures == 1


def test_garbled_rx_warns(clock, caplog):
    check = IrSelfCheck(clock)
    with caplog.at_level(logging.INFO, logger="casatron.ir_log"):
        check.on_rx("casita-1", rx("02 93 0F 00 00 00 F0", ok=False, edges=200))
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "garbled" in warnings[0] and "200 edges" in warnings[0]


def test_unparseable_payload_is_logged_not_raised(clock, caplog):
    check = IrSelfCheck(clock)
    with caplog.at_level(logging.INFO, logger="casatron.ir_log"):
        check.on_tx("casita-1", "not json")
        check.on_rx("casita-1", "{}")
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    assert check.failures == 0

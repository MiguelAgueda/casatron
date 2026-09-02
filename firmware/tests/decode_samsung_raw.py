#!/usr/bin/env python3
"""Decode ESPHome `remote_receiver` raw dumps of Samsung AC frames into bytes.

Feed it the node log (e.g. captured from the `<device>/debug` MQTT topic with
`dump: raw` enabled). It stitches the multi-line "Received Raw:" dumps back
together, splits each frame into 7-byte sections on the ~3000/9000 us section
header, decodes bits LSB-first by space length, checks the section checksums
with the same rule as samsung_aqv_frame.h, and names the interesting fields.

    python3 firmware/tests/decode_samsung_raw.py ircap.log
"""
from __future__ import annotations

import re
import sys

MODES = {0: "auto", 1: "cool", 2: "dry", 3: "fan", 4: "heat"}
FANS = {0: "auto", 2: "low", 4: "med", 5: "high", 6: "auto2", 7: "turbo"}
SWINGS = {2: "V", 3: "H", 4: "both", 7: "off"}


def stitch(lines: list[str]) -> list[list[int]]:
    """Return one list of signed durations per 'Received Raw' dump."""
    frames: list[list[int]] = []
    current: list[int] | None = None
    for raw_line in lines:
        line = re.sub(r"\x1b\[[0-9;]*m", "", raw_line)
        if "remote.raw" not in line:
            continue
        if "Received Raw:" in line:
            if current:
                frames.append(current)
            current = []
            body = line.split("Received Raw:", 1)[1]
        else:
            if current is None:
                continue
            body = line.split("]:", 1)[1] if "]:" in line else ""
        current.extend(int(tok) for tok in re.findall(r"-?\d+", body))
    if current:
        frames.append(current)
    return frames


def near(v: int, target: int, tol: float = 0.35) -> bool:
    return abs(abs(v) - target) <= target * tol


def decode(durations: list[int]) -> list[bytes]:
    """Split on section headers, decode each section to 7 bytes."""
    sections: list[bytes] = []
    i = 0
    n = len(durations)
    while i < n - 1:
        if durations[i] > 0 and near(durations[i], 3000) and durations[i + 1] < 0 and near(durations[i + 1], 9000):
            i += 2
            bits: list[int] = []
            while i < n - 1 and len(bits) < 56:
                mark, space = durations[i], durations[i + 1]
                if mark <= 0 or space >= 0 or not near(mark, 500, 0.6):
                    break
                if near(space, 1500, 0.4):
                    bits.append(1)
                elif near(space, 500, 0.6):
                    bits.append(0)
                else:
                    break
                i += 2
            if len(bits) == 56:
                out = bytearray()
                for b in range(7):
                    byte = 0
                    for k in range(8):
                        byte |= bits[b * 8 + k] << k
                    out.append(byte)
                sections.append(bytes(out))
        else:
            i += 1
    return sections


def section_checksum_ok(s: bytes) -> bool:
    total = bin(s[0]).count("1") + bin(s[1] & 0x0F).count("1") + bin(s[2] & 0xF0).count("1")
    total += sum(bin(b).count("1") for b in s[3:7])
    total = (~total) & 0xFF
    return (s[1] >> 4) == (total & 0x0F) and (s[2] & 0x0F) == (total >> 4)


def describe(sections: list[bytes]) -> str:
    hexs = " | ".join(" ".join(f"{b:02X}" for b in s) for s in sections)
    ok = all(section_checksum_ok(s) for s in sections)
    kind = {2: "short", 3: "extended"}.get(len(sections), f"{len(sections)}-section")
    parts = [f"{kind} {'checksums ok' if ok else 'CHECKSUM MISMATCH'}: {hexs}"]
    if not sections:
        return parts[0]
    hdr = sections[0]
    data = sections[-1]
    power = {0xF0: "on", 0xC0: "off"}.get(data[6], f"?{data[6]:02X}")
    mode = MODES.get((data[5] >> 4) & 0x07, "?")
    fan = FANS.get((data[5] >> 1) & 0x07, "?")
    temp = 16 + (data[4] >> 4)
    swing = SWINGS.get((data[2] >> 4) & 0x07, "?")
    parts.append(f"  power={power} mode={mode} temp={temp}C fan={fan} swing={swing} data3=0x{data[3]:02X}"
                 f" hdr5=0x{hdr[5]:02X}")
    if len(sections) == 3:
        t = sections[1]
        off_h = ((t[3] & 0x0F) << 1) | (t[2] >> 7)
        off_m = ((t[2] >> 4) & 0x07) * 10
        on_h = ((t[4] & 0x0F) << 1) | (t[3] >> 7)
        on_m = ((t[3] >> 4) & 0x07) * 10
        f = t[5]
        parts.append(f"  timers: off={off_h:02d}:{off_m:02d}{' (enabled)' if f & 0x04 else ''}"
                     f" on={on_h:02d}:{on_m:02d}{' (enabled)' if f & 0x02 else ''}"
                     f" flags=0x{f:02X}{' offDay' if f & 0x01 else ''}{' sleep' if f & 0x08 else ''}"
                     f"{' onDay' if f & 0x10 else ''}")
    return "\n".join(parts)


def main(argv: list[str]) -> int:
    text = sys.stdin.read() if len(argv) < 2 else open(argv[1], encoding="utf-8", errors="replace").read()
    lines = text.splitlines()
    frames = stitch(lines)
    if not frames:
        print("no 'Received Raw' dumps found")
        return 1
    for idx, durations in enumerate(frames, 1):
        sections = decode(durations)
        print(f"#{idx} ({len(durations)} edges)")
        print(describe(sections))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

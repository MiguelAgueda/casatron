# Casita wiring

Physical build for a casita node: a Seeed XIAO ESP32-C6 driving a Samsung wall
AC over IR, with a TSOP38238 receiver for the IR self-check and debugging. Pin
assignments here match `firmware/packages/casita.yaml`; change both together or
neither. Check every pad against Seeed's own XIAO ESP32-C6 pinout
(https://wiki.seeedstudio.com/xiao_esp32c6_getting_started/) before wiring.

The shipped firmware has no temperature sensor; the room temperature comes
from a Zigbee sensor (`temp_source`, see [lights.md](lights.md)). The TMP102
wiring below is for adding one to the board yourself. The firmware does not
configure it, so you would also add an ESPHome `i2c:` block and a `tmp102`
sensor to your board's YAML, and set the unit's `temp_sensor_object_id` to
that sensor's object id.

## Pin map

The silkscreen pad is what you count on the board; the GPIO number is what the
YAML wants.

| Pad   | GPIO | Net      | Connects to                              |
|-------|------|----------|------------------------------------------|
| D4    | 22   | I²C SDA  | TMP102 `SDA` (optional, see above)       |
| D5    | 23   | I²C SCL  | TMP102 `SCL` (optional, see above)       |
| D9    | 20   | IR_RX    | TSOP38238 output net                     |
| D10   | 18   | IR_TX    | 330 Ω → transistor base net              |
| 3V3   | —    | +3V3     | TMP102 supply; TSOP supply via 100 Ω     |
| 5V    | —    | VBUS     | IR LED series resistor; bulk caps        |
| GND   | —    | GND      | common return for all three blocks       |

**Two GPIOs on this board are unusable:**

- `GPIO3` is the RF antenna switch power. Not a pad, and driving it fights the
  antenna.
- `GPIO4` is JTAG MTMS and is not broken out.

Every broken-out pad (D0–D10) avoids the ESP32-C6 strapping pins, so there is
no boot-mode trap to design around.

## Netlist

**Rails**

- `3V3` → 3.3 V rail, `GND` → ground rail, `5V` → its own rail.
- Jumper the two ground rails together. One common ground.
- 100 µF electrolytic + 0.1 µF ceramic across the 5 V rail, near the IR driver.

`5V` on this board is VBUS — live only while USB is plugged in. On battery the
IR transmitter goes dark while everything else keeps working, which looks like a
protocol fault and isn't one.

**TMP102 breakout** — *optional; the shipped firmware does not configure it.*
Silkscreen-labeled, so pads are named directly.

| Pad    | Goes to | Note                                          |
|--------|---------|-----------------------------------------------|
| `VCC`  | 3V3     | **3.3 V only.** 5 V destroys it.              |
| `GND`  | GND     |                                               |
| `SDA`  | D4      | GPIO22                                        |
| `SCL`  | D5      | GPIO23                                        |
| `ADD0` | —       | pulled low on the board → address `0x48`      |
| `ALT`  | —       | alert output, unused                          |

Most TMP102 breakouts carry their own I²C pull-ups. If yours does, don't add
more.

**IR transmit**

- D10 → 330 Ω → transistor **base** net
- 5 V rail → 22 Ω → LED **anode**
- LED **cathode** → transistor **collector** net
- transistor **emitter** net → GND

**TSOP38238 receiver** (optional; capture and debug only)

- 3V3 → 100 Ω → receiver **supply** net
- 0.1 µF from that supply net → GND
- receiver **ground** net → GND
- receiver **output** net → D9

Supply range is 2.0–5.5 V, but its output feeds a 3.3 V GPIO, so run it from
3V3. The R/C filter is Vishay's recommended circuit for a supply with ripple or
spikes — which this one has, since it shares a ground with an LED driver
switching ~100 mA. Keep the receiver away from the IR LED and ideally not facing
it, or it hears our own transmissions.

## Datasheet first

The 2N4401, the IR LED, and the TSOP38238 all have unmarked leads. **This
document deliberately names only circuit functions — base/collector/emitter,
anode/cathode, supply/ground/output — and never claims which physical lead is
which.** Map function to lead from the datasheet for the part actually in hand;
`datasheets/` holds the ones collected so far.

Pin numbers are only meaningful relative to the viewing face the drawing
specifies. Counting leads from the flat face versus the rounded back mirrors the
order: 1 and 3 trade places, 2 stays put. See troubleshooting below — this
already cost one debugging session.

## Component values

| Component        | Value           | Why                                                                                                                    |
|------------------|-----------------|------------------------------------------------------------------------------------------------------------------------|
| Base resistor    | 330 Ω           | (3.3 − 0.7) ÷ 330 ≈ 7.9 mA base drive; forced β ≈ 13 at 100 mA, so the transistor saturates hard. A 1 kΩ gives only ~2.6 mA — switches, but doesn't saturate, and costs range. |
| Series resistor  | 22 Ω            | (5 − 1.35 LED − 0.2 sat) ÷ 22 ≈ 157 mA peak with typical VF. The worst case is the highest supply (USB allows up to 5.25 V) with the lowest VF: about 170 mA at typical VF, so check the datasheet's minimum VF against the TSAL6400's 200 mA peak rating at 50% duty. 47 Ω (~70 mA) works but noticeably shortens range. 10 Ω would exceed the rating with one LED. |
| Bulk capacitance | 100 µF + 0.1 µF | Local reserve so 100 mA bursts don't sag VBUS and brown out the radio.                                                  |
| TSOP supply      | 100 Ω + 0.1 µF  | Vishay's recommended supply filter.                                                                                     |

The LED is a Vishay TSAL6400 (`datasheets/tsal6400.pdf`, rev 2.1). Its limits:
100 mA continuous; 200 mA peak at 50% duty (Fig. 3 holds that line flat for any
pulse length, and our 38 kHz carrier is exactly a 50% duty train inside each
mark); 1.5 A single 100 µs surge, irrelevant here. VF is 1.35 V typical and
1.6 V max at 100 mA. A higher VF only lowers the current; size the resistor
for the highest supply and lowest VF, so the peak stays under the rating. Radiant intensity at
100 mA is 25 to 125 mW/sr, a 5x part-to-part spread, and roughly proportional
to current (Fig. 5), so a weak specimen at 100 mA can emit less than a good
one at 30 mA; range problems can be the part, not the circuit. Half-intensity
angle is ±25°: aim matters. Peak current buys range; average dissipation over a
handful of 250 ms frames a day is negligible.

Substitutions, if the exact values aren't on hand: 18–27 Ω keeps the LED near
its rated peak; anything up to 47 Ω still works but costs range. Parallel what you have if needed — 2×47 Ω,
3×68 Ω. The 0.1 µF on the 5 V rail can be skipped since a 38 kHz carrier is slow
enough for the 100 µF to cover alone; the one on the TSOP supply is not fussy and
any 0.01–1 µF ceramic, or even an electrolytic, does the job.

## Bring-up order

Power up between stages rather than building the whole thing and hoping.

1. **Rails only.** Flash and confirm WiFi associates and MQTT connects with
   nothing else attached.
2. **TMP102** *(only if you added it to your firmware)*. Watch for the I²C scan finding `0x48`
   and a plausible `Got Temperature=` line. Nothing found means SDA/SCL swapped
   or no supply. Skip this stage otherwise.
3. **IR transmitter.** Send a command and confirm the AC responds.
4. **TSOP receiver.** Optional; add `dump: raw` under `remote_receiver:`
   temporarily to capture the OEM remote, then remove it — it's noisy.

## Gotchas

**USB-CDC logging is unreliable on this board.** The ESP32-C6's USB Serial/JTAG
peripheral stops feeding output after a few seconds while the device keeps
running perfectly. `esphome logs ... --device /dev/ttyACM0` will silently go
quiet and looks exactly like a crashed or unresponsive node. It isn't.

Use MQTT instead — ESPHome publishes to `<device>/debug` by default and
reads broker credentials from `secrets.yaml` itself:

```
cd firmware/<device> && ../.venv/bin/esphome logs <device>.yaml --device MQTT
```

**IR transmits blind.** The AC sends nothing back. A confirmed climate state in
the orchestrator means the node executed the transmit call — not that photons
left the LED, and not that the AC heard it. Everything past GPIO18 has to be
verified physically. The node logs every frame it sends
(`samsung_aqv.climate: TX ...` with the hex bytes), and it also
publishes each transmitted frame and each frame its own receiver decodes (see
"IR self-check" in [mqtt.md](mqtt.md)): `IR self-check ok` in the Casatron log proves
the LED emitted a correct frame. `IR self-check FAILED` means the receiver did
not see the echo: either nothing left the LED, or the receiver missed it.

**Range margin is thin, and it shrinks while the AC runs.** An indoor unit's
receiver needs more light while its fan and inverter are running, so a node
that lands every frame on an idle AC can miss them once it runs, even while the
IR self-check confirms each frame left the LED. Site the node as close to the
receiver window as the room allows, test it with the AC *running* (an ON from
the off state is the easiest frame to land and proves nothing about the rest),
and if range is ever marginal again, measure the actual LED current before
changing anything else — the bring-up checks below tell you how. More current
(a lower series resistor within the LED's and transistor's pulsed ratings, per
their datasheets) or a second LED in series are the hardware options; the
alternative captured timings in `samsung_aqv_frame.h` are the software one.

**OFF frames carry a mode byte, and the AC remembers it.** Recorded failure
(2026-09-02): the stock `heatpumpir` platform hardcodes mode=HEAT into every
Samsung power-OFF frame, so after any Casatron OFF the unit came back on in
HEAT. The in-tree `samsung_aqv` component sends OFF with the last active mode
instead. If the unit ever powers on in the wrong mode again, read the last
`TX` line in the node log before suspecting anything else.

**The orchestrator's `/api/state` is the fastest way to check the software half:**

```
curl -s http://<pi-host>/api/state | python3 -m json.tool
```

`available`, `last_seen`, `temp.stale`, and `unconfirmed` between them tell you
whether the whole UI → orchestrator → MQTT → node path is healthy, without
touching a scope.

## Remote functions

Each IR function the Matter bridge can expose is encoded in the firmware
(`samsung_aqv_frame.h`) from IRremoteESP8266's bit map, but remotes and units
differ. The default `features:` (turbo, quiet, sleep, on_timer, off_timer) are
the common ones. Before adding another to the unit's `features:` in
`/etc/casatron/config.yaml`, capture the OEM remote sending it, check the
encoder makes the same bytes, and watch the unit react. A function the remote
lacks, or the unit ignores, stays out. The table is a worksheet for your unit.

| Function | Capture file | Frame bytes | Encoder matches | Unit response | Exposed |
|---|---|---|---|---|---|
| turbo | | | | |  |
| quiet | | | | |  |
| sleep | | | | |  |
| powerful | | | | |  |
| econo | | | | |  |
| breeze | | | | |  |
| display | | | | |  |
| ion | | | | |  |
| clean | | | | |  |
| on timer alone | | | | |  |
| swing vertical | | | | |  |
| swing horizontal | | | | |  |
| swing both | | | | |  |
| data byte 5 bit 0 | | | | |  |

## Troubleshooting: no response from the AC

Work outward from the pad, since everything upstream is cheap to verify.

1. **Is the software path good?** `curl` `/api/state` as above. `available: true`
   and `unconfirmed: false` mean the last command was confirmed. Check that
   it is the one you just sent (its `TX` line in the node log, and the IR
   self-check for it) before concluding the fault is physical.
2. **Is GPIO18 toggling?** Scope the D10 pad while sending a command.
3. **Is base drive landing?** Scope the transistor lead the 330 Ω feeds. You want
   the signal **clamped to ~0.6–0.8 V**, not the full 3.3 V swing seen at D10.
   That clamp is a junction conducting. It hints that the lead is the base, but
   it does not prove the pinout: check the leads against the datasheet for
   the exact part. A full unclamped swing means nothing
   is loading the pin — wrong lead, or an open junction.
4. **Is the transistor saturating?** Scope the lead going to the LED. Idle sits
   near 5 V; during a burst it should slam to ~0.2–0.3 V.

**Recorded failure (2026-08-31):** step 3 clamped correctly but step 4 only fell
from ~4.5 V to ~3.7 V. Leaving ~1.3 V across the LED and 33 Ω combined means
essentially no current — a couple of mA against an intended ~105 mA, far too
little to see on a phone camera. A transistor that clamps its base junction
correctly but has effective gain below 1 and won't saturate is the signature of
**collector and emitter swapped**: wired backwards, a BJT still conducts, but
reverse-active gain collapses from ~100 to roughly 1–5. Root cause was a mirrored
TO-92 pinout. Not the protocol, not the firmware, not MQTT.

**Off timer facts (measured 2026-09-02).** The AC rejects a timer frame while
it is off: no beep, nothing happens. Send ON first, then the timer on a second
frame a few seconds later. It accepts 10-minute values even though the OEM
remote only offers whole hours, and it shuts down silently when the timer
elapses. The timer lives in the middle section of the 21-byte frame, in the
fields IRremoteESP8266 labels "off"; the OEM remote for this unit was only
ever seen setting the "on" fields, so those labels were confirmed by the
10-minute shutdown test rather than by capture.

Only once the LED is confirmed emitting is the protocol worth suspecting. The
encoder is checked on the host against real remote captures (`make
firmware-test`), so a protocol fault is far more likely to be timing than
bytes: `samsung_aqv_frame.h` documents the alternative captured timings to try.
To compare against the OEM remote directly, add `dump: raw` under
`remote_receiver:` and hold the remote up to the TSOP.

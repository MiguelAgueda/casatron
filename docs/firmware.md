# Firmware

One firmware, many nodes. The whole node lives in `firmware/packages/casita.yaml`;
each physical board gets a directory `firmware/<device-name>/` holding a
short `<device-name>.yaml` (substitutions for the name and timezone, then the
package)
and its own `secrets.yaml` with that node's broker user. The device name is the
ESPHome name, the MQTT topic prefix, and the `units[].id` in the Pi config.

Start from `firmware/example/`: copy it to `firmware/<device-name>/`. Your own
device directories are gitignored, and so is `local.mk`, where you can set
`DEVICE` and `PI_HOST` once instead of passing them to every `make`.
Install ESPHome once with `make firmware-venv` (it creates `firmware/.venv`).

```
cp -r firmware/example firmware/<device>
mv firmware/<device>/example.yaml firmware/<device>/<device>.yaml   # set device_name, friendly_name, timezone
cp firmware/<device>/secrets.example.yaml firmware/<device>/secrets.yaml
# edit secrets.yaml: real WiFi/OTA creds, and this node's broker user
(cd firmware/<device> && ../.venv/bin/esphome config <device>.yaml)   # validate first
make flash DEVICE=<device> PORT=/dev/ttyACM0                           # USB only, see Makefile
```

A new node also needs a broker user on the Pi (`sudo mosquitto_passwd
/etc/mosquitto/passwd <device>` then `sudo systemctl reload mosquitto`) and a
`units:` entry in `/etc/casatron/config.yaml`.

`secrets.yaml` is gitignored.

The AC is driven by an in-tree ESPHome external component,
`firmware/components/samsung_aqv`, not by the stock `heatpumpir` platform.
`samsung_aqv_frame.h` is a pure, C-compatible encoder for the Samsung AQV
14/21-byte frames (layout and checksum per IRremoteESP8266's captures);
`samsung_aqv.cpp` is the thin `climate_ir` subclass that turns bytes into
marks and spaces. Frame length depends only on the command: OFF and timer
frames are the 21-byte extended form, everything else (power ON included) the
14-byte short form, exactly as the OEM remote was captured doing. The node
does remember the last active mode, which goes into OFF frames (see below),
and restores its climate state after a reboot. `make firmware-test` compiles
the encoder with plain gcc and checks it byte-for-byte against real remote
captures, apart from a few known differences the test lists; run it before
flashing.

Why not heatpumpir: its Samsung encoder is stateless and hardcodes mode=HEAT
into every power-OFF frame. The AC remembers that byte, so every Casatron OFF
left the unit primed to heat the next time it powered on. It also has no way
to set the AC's off timer. The in-tree encoder sends OFF with the last active
mode and exposes the timer.

The GPIO pins in `packages/casita.yaml` are set for
a Seeed XIAO ESP32-C6 build: I²C on pads D4/D5 (GPIO22/23), IR transmit on D10
(GPIO18), IR receive on D9 (GPIO20). Note GPIO3 and GPIO4 are *not* usable on
this board — GPIO3 is the RF antenna switch power and GPIO4 is JTAG MTMS, neither
is broken out. On a different board, re-map these to match the physical build.

Wiring, parts and bench checks: [wiring.md](wiring.md).

[← Back to the README](../README.md)

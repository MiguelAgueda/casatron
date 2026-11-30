# Casatron

Casatron is a homebrew home-automation orchestrator for IR-only Samsung wall AC units,
controlled over WiFi by ESP32 nodes ("casitas") running ESPHome. It runs as a single
Python service on a Pi, schedules and verifies IR commands over MQTT, and serves one
mobile-friendly web page as its only control surface. It deliberately does not rebuild
Home Assistant — no discovery, no dashboards, no continuous control loops.

```
 Phone / browser ───► Pi ("the Pi")
                       ├─ Mosquitto (MQTT broker, localhost + LAN)
                       ├─ Casatron (Python service, systemd)
                       │   ├─ Web UI (single page, only control surface)
                       │   ├─ Scheduler (tz-aware, one-shot evaluations)
                       │   ├─ Suspend-until-date logic
                       │   ├─ Command verify + retry
                       │   └─ Heartbeat publisher (1/min)
                                │ MQTT over LAN
                       ┌────────▼─────────────────────────────┐
                       │ casita node (ESP32-C6, ESPHome)      │
                       │ climate entity + temp sensor + a     │
                       │ dead-man's-switch watchdog. No UI,   │
                       │ no schedule of its own.               │
                       └────────┬─────────────────────────────┘
                                │ IR (38kHz, line of sight)
                          [ Samsung wall AC ]
```

## Design invariants

1. **The orchestrator is the only brain.** Casitas hold no schedules and serve no UI.
2. **Dead-man's switch on nodes.** No orchestrator heartbeat for 6h → the casita
   transmits AC OFF once. This is the only autonomous behavior a casita has,
   and it is suppressed while the AC is counting down an off timer the node
   armed: the AC will shut itself off silently, and a fallback OFF would only
   add a chime, likely at night.
3. **The AC scheduler is one-shot, not a thermostat.** Conditions are evaluated at trigger
   time only — no continuous loop, no hysteresis, no overnight re-evaluation.
   Off is silent: the on-time job sends ON, then five seconds later the same
   mode plus the AC's off timer set to the gap until off_time. Nothing is
   transmitted at off_time. The only OFF frames Casatron ever sends are a
   manual Off from the UI, a suspension, and the startup missed-off rule.
   The UI's "off in N minutes" is the third way that same timer gets armed
   (turning the unit on first if it was off, since the AC rejects a timer
   while off); the armed instant is persisted, so the card reads "Off at …"
   whichever path armed it, and a restart mid-timer neither re-transmits it
   nor fires the missed-off rule.
   The **wake plan** (e.g. "on at 05:30, off at 08:00") uses the AC's on timer and
   off timer together: one OFF frame at bedtime, sent when you tap Arm,
   carries both durations and the mode, setpoint and fan to start in (picked
   on the row, independent of the schedule), and the unit starts and
   stops itself with nothing transmitted overnight. While a plan is armed the
   scheduler sends nothing to that unit (no on-job, no follow-up, no startup
   missed-off). Design: `docs/superpowers/specs/2026-11-08-wake-plan-design.md`.
   The lights' glide (see Lights) is the one deliberate exception: it
   republishes every two minutes during the evening, because a fade needs a
   target that moves.
4. **AC commands are absolute state**, not toggles. Sending OFF to an already-off
   unit is safe and expected.
5. **All persistent orchestrator state survives restarts** (suspensions especially).

## Lights

Casatron also drives a Zigbee group of Hue lights (for example Play bars and a floor
lamp) through Zigbee2MQTT on the same Pi and Mosquitto broker. The group turns
on shortly before sunset (`astral`) and glides from a white to a soft orange
along a ladder until `end_time`; a Hue Dimmer remote can take over, and the web
page has a Timeline card for it. On the page, a slider sets any point between
the soft and bright ends (`POST /api/lights/{id}/command {"position": 0..1}`),
and each +/− press on the page or the remote moves 10% of the way. The schedule
can glide in a straight line or on an "even-looking" curve (the brightness's
cube root falls linearly), and a shortest glide stretches the end past
`end_time` when a late summer sunset leaves too little time. Setup, including the dongle, is in
`docs/zigbee-setup.md`; the design is
`docs/superpowers/specs/2026-11-05-ambient-lights-design.md`.

Per-light control, colors and named patterns are overrides on the schedule;
the Hue button returns to it. The web page uses `POST /api/lights/{id}/set`
and `POST` / `DELETE` `/api/lights/{id}/pattern`.

Patterns come in two kinds (design:
`docs/superpowers/specs/2026-11-07-hue-effects-and-synced-patterns-design.md`):

- **Hue effects** (Fireplace, Candlelight, Color loop, Sparkle, …) run inside
  the lights. Casatron sends each light `{"effect": …}` once and
  `{"effect": "stop_hue_effect"}` when it stops. Which light runs which effect
  is set in config (`effects:`), because Z2M lists every effect for every Hue
  light; a light without the effect holds a steady matching color. The Play
  bars run candle, fireplace and colorloop (firmware 1.93.7); the floor lamp
  runs all ten (measured 2026-11-07).
- **Casatron patterns** are frames from the Pi, at least 2 s apart, the same
  on every light at once. Lights in `gradient_lights:` get the frame's
  `gradient` (several colors along the lamp), the others its `color`.

To add a scripted pattern, write a frame function `(t, i, n) -> Frame` in
`orchestrator/src/casatron/patterns/builtin.py` (or a new module, imported at
the bottom of `patterns/__init__.py`) and `register(Pattern(...))` it; ids must
be unique. Give the Frame a `gradient` (2–9 colors, start to end) for gradient
lights; `_spread` in `builtin.py` builds one from a color-along-the-lamp
function. Ignore `i` to keep the lights in sync.

The remote's power button: with `remote_power: binding` (the default) the
remote's Zigbee binding toggles the group directly, and Casatron only goes
manual. With `remote_power: pi`, Casatron toggles the lights itself, so the
button needs the Pi, broker and Z2M up.

Motion lights (`motion_lights:` in config, `casatron/motion.py`): the stairs
strip has three modes, set from the page's Stairs card. **Auto** follows the
two Hue motion sensors: on while either sees motion, off `off_after_s` after
both clear, and with dark-only it turns on only if the sensor that saw the
motion reads below `dark_below_lux`. **Lock on** / **Lock off** hold it
regardless, across restarts. Motion and lock-on each have their own look:
white (brightness and colour temperature), a colour, or a Hue effect. Casatron
decides, not a Zigbee binding; every turn-on sends brightness together with
the colour or effect, and a plain look after an effect sends
`stop_hue_effect` first. Retained sensor state never turns the strip on. When the strip is plugged
back in (Z2M `device_announce`, or availability offline -> online), Casatron
re-sends what it should be showing two seconds later. Each change logs
`motion <id>: ...`. Page edits: `POST /api/motion/{id}/settings`.

Zigbee sensors (`sensors:` in config, `casatron/sensors.py`): Casatron keeps
each sensor's temperature, light level, motion and battery (`/api/state`
`sensors`). An AC unit's schedule temperature gate can read one of them
instead of its casita's own sensor: the AC card's "Temperature from" dropdown
(`schedule.temp_source`, or `temp_source:` on the unit). The gate itself is
unchanged: one look at `on_time`. A Zigbee reading counts only once a live
(not retained) report arrives and goes stale after 70 minutes; the sensors
report any 0.1 °C change and at least hourly (`docs/zigbee-setup.md`).

Per-lamp and per-group settings go through the same `POST /api/lights/{id}/set`:
besides `lights`, `state`, `color` and `brightness_pct` it takes `effect` (a
configured effect, or `"none"`), `gradient` (2 to 9 hex colours),
`transition_s` (0..300), `power_on_behavior`, `power_on_brightness_pct`,
`power_on_kelvin`, `identify` and `identify_effect`, `effect_speed`,
`effect_color`, `gradient_style`, `gradient_scale` and `gradient_offset`. A
light's usable colour-temperature span is `color_temp_range` in config
(mireds, default 153 to 500; a map of light to `[min, max]` on a light group, a
plain `[min, max]` on a motion light). The Matter bridge marks its requests
with the header `X-Casatron-Source: matter`. A level, colour or effect write
from SmartThings to a lamp that is off does not turn it on; an on command, or
one that carries an on/off (WithOnOff), does.

Z2M topics used (base `zigbee2mqtt`; shapes live in `casatron/mqtt.py`):

- publishes `zigbee2mqtt/<light>/set`, one per light (a group listing no
  lights falls back to `zigbee2mqtt/<group>/set`)
- subscribes to `zigbee2mqtt/<group>` (state; the group must be retained in Z2M
  for restart safety), `zigbee2mqtt/<light>` (retained per-light state; drives
  pattern resume and the power toggle), `zigbee2mqtt/<light>/availability`
  (an offline light counts as off), and `zigbee2mqtt/<remote>` (`action`,
  `battery`)

Every light command, from the schedule, the patterns or the motion lights,
is built in one module, `z2m_light.py`, together with what is known about
how Z2M and the Hue lights handle them. Two examples: Z2M re-orders keys
itself, and starting a Hue effect resets its brightness, so the brightness
follows a second later. A test fails if any other module builds a light
payload, and payload tests check the result on a model of the light
(`tests/test_z2m_light.py`), not the bytes sent.
The schedule never turns lights off by itself, and a missed turn-on is never
fired after `end_time`.

On a first install `deploy.sh` copies `config.example.yaml` to
`/etc/casatron/config.yaml`, and that file now ships a live `light_groups`
block and a placeholder `location`. A fresh install must edit or remove them
before relying on the lights; an existing config is never overwritten.

## Quickstart (laptop)

```
make venv         # creates orchestrator/.venv, pip installs -e "orchestrator[dev]"
make test         # unit tests, no broker required
```

Then, in three terminals:

```
# terminal A — a local broker (any Mosquitto works; anonymous is fine for this)
mosquitto -v

# terminal B — a simulated casita node
make fake-casita

# terminal C — the orchestrator itself, against config.example.yaml
make run-local
```

Open http://localhost:8080 — you should see the "Bedroom" unit from
`orchestrator/config.example.yaml`, its simulated temperature drifting, and
commands from the UI landing on `fake_casita`'s log lines within ~1s.

## Testing

- `make test` — pytest, no broker needed; covers scheduler gate logic (cool/heat
  directions), the off-timer follow-up and silent off_time, the manual
  "off in N minutes" control (rounding, the on-then-arm path, cancel),
  suspend skip/resume/persistence, missed-off-on-startup, the verify/retry
  state machine, and config+store merge. Time-dependent logic is driven by an
  injected clock, never `sleep`.
- `make firmware-test` — the Samsung IR frame encoder against real remote
  captures (plain gcc).
- `make integration` — spins up a throwaway anonymous broker on a high port,
  runs `tests/test_integration.py` (which launches `fake_casita.py` itself)
  through one full on-check → verify → off cycle on a compressed clock, then
  tears the broker down. Uses a native `mosquitto` if installed; otherwise it
  falls back to an `eclipse-mosquitto:2` container via podman (or docker), so
  no local Mosquitto install is needed (see `tests/run_integration.sh`).

## MQTT contract

Broker: Mosquitto on the Pi, username/password auth. ESPHome publishes under a
per-device prefix equal to the device name; topic shapes are centralized in
`orchestrator/src/casatron/mqtt.py` so a version drift is a one-line fix. See
the spec (`docs/superpowers/specs/2026-08-25-casatron-spec.md`, §3) for the
full topic table.

The one command path Casatron uses is the atomic
`<device>/climate/<object_id>/set` JSON topic — never the individual per-field
`.../mode/command`, `.../target_temperature/command`, etc. Each individual
ESPHome command topic triggers its own immediate IR transmission; sending a
multi-field change as several publishes would mean several IR blasts with
stale intermediate values, and a missed final blast could strand the AC in a
mixed state. Casatron therefore sends every command — including plain on/off —
as one JSON publish (`{"mode":"cool","target_c":22.0,"fan":"auto","swing":"off"}`)
so the casita builds a single `ClimateCall` and transmits once. Every publish
carries all eleven `DESIRED_FIELDS` (`mode`, `target_c`, `fan`, `swing`, `quiet`,
`sleep`, `powerful`, `econo`, `breeze`, `display`, `ion`): Casatron persists the full desired state per unit
(SQLite `desired_state`) and merges each partial UI or scheduler command over
it, so the node never fills in a field from its own memory and a frame can
only contain what Casatron decided. On a fresh store the record is seeded
from the node's last-transmitted state, then from the configured schedule
settings with swing off. The individual command topics stay enabled on the node for manual
`mosquitto_pub` debugging, but the orchestrator never publishes to them.

The last seven fields are on/off IR flags that seed `false`. `fan` also takes
`turbo` (a fan code in the same frame, confirmed on the existing
`.../fan_mode/state` topic as `turbo`). Another one-shot field, `"clean_toggle":
true`, sends the unit's self-clean toggle (clean is a toggle in the protocol,
not a state); it is never persisted and never awaited. The node confirms the
seven flags on a retained topic, `<device>/climate/<object_id>/extras/state`,
published after every transmit:
`{"quiet":false,"sleep":false,"powerful":false,"econo":false,"breeze":false,"display":false,"ion":false}`.
The old firmware never publishes it, so Casatron refuses `turbo` until the node
has reported extras once. The verifier reads the node's `heat_cool` mode as
`auto`, so an Auto command confirms.

One extra field: `"off_timer_min": N` arms the AC's own off timer (N minutes
from now, 10-minute resolution, max 24h; 0 clears it) on the same IR frame as
the rest of the command. The unit then shuts itself down later with no second
transmission and no beep. Two rules learned from the physical unit: the AC
only accepts a timer while it is already running (a combined power-on plus
timer frame is silently rejected), and it floors the value to 10 minutes. The
field is one-shot and has no state topic; the verifier publishes it but never
waits on it. The node mirrors the countdown locally and flips its climate
entity to `off` when it elapses, so the state topics agree with the AC.
`"on_timer_min": N` and `"wake_mode": "cool"` ride on an OFF frame (sent only
by `POST /api/units/{id}/wake_plan`): the AC starts itself in that mode N
minutes from now, and `off_timer_min`, also counted from now, stops it. The
node mirrors both countdowns, so its climate entity reads the mode at the
start and `off` at the end.

**IR self-check.** The verifier's confirmation only proves the node
transmitted; IR is one-way and the AC never answers. Since 2026-09-07 the node
also publishes every frame it sends to `<device>/ir/tx` and every burst its
receiver decodes to `<device>/ir/rx` (`{"bytes": "02 92 ...", "len": 14,
"ok": true, "edges": 231}`). The receiver sees the node's own LED reflected
off the AC as well as the OEM remote. Casatron (`ir_log.py`) names each frame
in the log, writes `IR self-check ok` when a TX is echoed within two seconds,
`IR self-check FAILED` (WARNING) when it is not -- nothing left the LED, or
the receiver cannot see it -- and `IR RX external` for remote presses. It
never changes state. The decoder (`samsung_aqv_decode` in
`samsung_aqv_frame.h`) is tested against the OEM remote captures kept in
`firmware/tests/captures/`; regenerate `capture_vectors.h` with
`gen_capture_vectors.py` if those change.

## Config and the merge rule

`config.yaml` (see `orchestrator/config.example.yaml`) defines defaults: MQTT
connection, timezone, web bind address, and the unit registry with each unit's
schedule. Runtime edits made from the UI — display names, schedule fields,
suspensions — persist to the SQLite store at `db_path` as flat override keys
and **win over the config file on restart**. The merge is intentionally
simple: at startup, load the file, then apply any store overrides for a unit
on top of it, key by key. There's no partial-merge logic for nested schedule
objects beyond that — an override key like `schedule.setpoint_c` replaces just
that field.

## One-time Pi setup

The scripted path (installs mosquitto + prerequisites, installs the broker
config, prompts for MQTT passwords, enables the broker, then runs a first
deploy — idempotent, safe to re-run):

```
deploy/setup-pi.sh pi@raspberrypi.local casita-1   # extra args = extra MQTT users
```

Afterwards edit `/etc/casatron/config.yaml` on the Pi so `mqtt.password`
matches the `casatron` password you set and `web.port` is `80` (the systemd
unit grants `CAP_NET_BIND_SERVICE`, so no root and no proxy), then
`sudo systemctl restart casatron`. The UI is then at http://raspberrypi.local/.

Or manually:

```
sudo apt install mosquitto
sudo cp deploy/mosquitto.conf /etc/mosquitto/conf.d/casatron.conf
sudo mosquitto_passwd -c /etc/mosquitto/passwd casatron       # orchestrator's user
sudo mosquitto_passwd /etc/mosquitto/passwd casita-1    # one per casita, if desired
sudo systemctl restart mosquitto
```

Zigbee2MQTT (Node + the dongle) is installed separately, once, with
`deploy/setup-zigbee.sh pi@raspberrypi.local`; see `docs/zigbee-setup.md`.

## Deploying

```
make deploy PI_HOST=pi@raspberrypi.local
```

This runs `deploy/deploy.sh`, which: rsyncs `orchestrator/` and `deploy/` to
`/opt/casatron` on the Pi (excluding venvs, caches, and `tests/`), creates
`/opt/casatron/venv` if missing and installs casatron editable into it (so
package-data templates resolve regardless of how it's installed), ensures
`/var/log/casatron` and `/etc/casatron` exist, copies `config.example.yaml`
to `/etc/casatron/config.yaml` **only if that file doesn't already exist**
(it never overwrites a live config), installs/refreshes the systemd unit, and
restarts the service — printing `systemctl status` and the last 20 journal
lines as a smoke check. It's idempotent; re-run it any time.

After the first deploy, edit `/etc/casatron/config.yaml` on the Pi directly
for schedule/unit changes that should ship as defaults (day-to-day tweaks
belong in the UI instead, since those persist to SQLite already).

## SmartThings (Matter bridge)

`matter/` is a separate Node service (matter.js, `casatron-matter`) that
presents Casatron to SmartThings as one Matter bridge. Your SmartThings hub
commissions it; every light, group, sensor, remote, the stairs light and each AC
appear as devices. It talks only to Casatron's HTTP API and never touches MQTT.
Design: `docs/superpowers/specs/2026-11-29-matter-bridge-design.md`.

Not goals: no cloud, no second source of truth (Casatron decides, the bridge
mirrors), no automatic AC transmissions (an AC command goes out only in
response to a controller command: no queue, no retry, no replay), and no
control surface of its own (its page is read-only).

**Enable it in Casatron.** The bridge's inventory comes from the `matter:` block
of `/etc/casatron/config.yaml`; without `enabled: true` the `/api/bridge/*`
routes return 404 and the bridge idles.

```yaml
matter:
  enabled: true
  exclude: []                   # Casatron ids to keep out of SmartThings
  layout: plain                 # one tile per device; or composed / flat (every part; see below)
  gradient_stops: 5             # per gradient lamp, 2..9
  ac_off_timer_presets_min: []  # optional extra one-tap off-timer switches
```

**What SmartThings shows (`plain`, the default).**

- **One tile per device**, with what SmartThings' stock drivers draw for it:
  - lamps, the group and the stairs strip: on/off, brightness, colour and white temperature;
  - each motion sensor: motion, lux, temperature and battery;
  - the remote: one tile with four buttons, for routines;
  - the AC: power, mode, setpoint, fan mode, fan speed (100 % is turbo) and sleep.
- **One extra tile, "Stairs motion".** On means the strip follows motion.
- **On Casatron's page only:** effects, gradients, the sensor LED and
  settings, and the AC's swing, quiet and timers. Stock SmartThings draws no
  control for these. Its light driver makes every extra On/Off part a
  numbered tile of its own ("Stairs 1" … "Stairs 8"), and no stock driver
  renders Mode Select.
- **`composed` and `flat` put every part back** for a controller that draws them.

**Changing the layout** leaves the parts that went away behind as dead tiles,
because SmartThings never deletes a child tile on its own. To clear them,
remove the bridge in SmartThings and pair it again.

Per AC, `features:` on the unit picks which IR functions are exposed (names in
`config.example.yaml`). The default is `[turbo, quiet, sleep, on_timer,
off_timer]`. Powerful, econo, breeze, display, ion and clean are encoded in the
frames but exposed only once a go-live capture confirms the remote has them
(`docs/wiring.md`, "Remote functions").

**Go-live order: firmware first, then Casatron, then the bridge.** Flash the
node (it adds the extras topic and the new IR bits), `make deploy` Casatron
with the `matter:` block, then `make deploy-matter`. Casatron refuses turbo until the
node has reported extras once, which the old firmware never does. The full
checklist is in `docs/superpowers/plans/2026-11-29-matter-bridge.md`.

**Deploying the bridge** is `make deploy-matter PI_HOST=<user>@<pi-host>`,
deliberately separate from `make deploy`: restarting the bridge makes every
device blink offline in SmartThings, so it is not bounced on every Casatron
deploy. It rsyncs `matter/` to `/opt/casatron/matter`, runs `npm ci` only when
the lock file changed, installs `casatron-matter.service` and restarts it.
State (fabric keys, passcode, endpoint numbers) lives in
`/var/lib/casatron-matter`, outside the rsync target.

**Pairing.** The page at `http://raspberrypi.local:8484/` shows the manual code
and QR only while the bridge is uncommissioned. `make matter-pair` prints the
bare 11-digit code, or says it is already commissioned. In SmartThings: Add
device, Matter, then the manual code, with your SmartThings hub as the commissioner.
matter.js closes the pairing window 48 hours after the bridge starts if nobody
has paired. To pair later, restart it first:
`sudo systemctl restart casatron-matter`.

**Identity.** Each endpoint's id comes from the Casatron id and the part, never
from list position, and endpoint numbers survive restarts and AC feature
changes. A device that drops out of Casatron's feed stays in SmartThings as
unreachable for 24 hours, across restarts, and is then removed. If Casatron
itself is unreachable for 30 seconds every device shows unreachable.

**Backup and reset.** `make matter-backup PI_HOST=...` writes
`backups/casatron-matter-<date>.tar.gz` (gitignored, mode 0600; it holds the
fabric keys). `make matter-reset PI_HOST=...` asks you to type `RESET`, then
erases the bridge's state; delete the bridge in SmartThings and pair again.

**Memory.** The service runs node with `--max-old-space-size=128` under
`MemoryHigh=260M` and `MemoryMax=340M` on the Pi 3. With everything exposed
there are many endpoints in `composed` (fewer in `plain`); steady memory is measured at go-live (over 260 MB
means rethinking the runtime, not the scope). On Raspberry Pi OS the two Memory limits
may not be enforced: the kernel can boot with `cgroup_disable=memory` (the Pi
firmware adds it), so only the heap cap applies. Enforcing them needs
`cgroup_enable=memory` in `/boot/firmware/cmdline.txt` and a reboot.

Make targets: `matter-test` (npm test and typecheck), `matter-run-local`
(against a local Casatron on :8080), `deploy-matter`, `matter-pair`,
`matter-backup`, `matter-reset`.

## Firmware

One firmware, many nodes. The whole node lives in `firmware/packages/casita.yaml`;
each physical board gets a directory `firmware/<device-name>/` holding a
two-line `<device-name>.yaml` (substitutions for the name, then the package)
and its own `secrets.yaml` with that node's broker user. The device name is the
ESPHome name, the MQTT topic prefix, and the `units[].id` in the Pi config.

Nodes are named `casita-1`, `casita-2` and so on.

```
cp firmware/casita-1/secrets.example.yaml firmware/<device>/secrets.yaml
# edit secrets.yaml: real WiFi/OTA creds, and this node's broker user
cd firmware/<device> && ../.venv/bin/esphome config <device>.yaml   # validate first
make flash DEVICE=<device> PORT=/dev/ttyACM0                         # USB only, see Makefile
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
marks and spaces. Frame shape is stateless: OFF and timer frames are the
21-byte extended form, everything else (power ON included) the 14-byte short
form, exactly as the OEM remote was captured doing. The node keeps no memory
of what it sent before, so a reboot cannot change the next frame. `make firmware-test` compiles the encoder with plain gcc and
checks it byte-for-byte against real remote captures; run it before flashing.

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

## Design choices

Where the spec left a detail unspecified, the simplest option that preserves
the invariants above was chosen:

- **Templates live inside the package** (`orchestrator/src/casatron/templates/`,
  declared as package-data) rather than at the repo top level, so the web UI's
  templates resolve under any install mode (editable install, wheel, or
  straight `pip install .` on the Pi).
- **`clock.py`** is an injectable clock module (`Clock` protocol + `SystemClock`)
  used by the scheduler, verifier, and heartbeat, so all time-dependent logic
  is testable without `sleep`.
- **Fan and swing option sets are hardcoded** to what the `samsung_aqv`
  component exposes (`auto/low/medium/high` and `off/vertical/horizontal/both`)
  rather than introspected from the entity at runtime — simpler, and the spec
  allows it.
- **`db_path` and `log_file` are config keys**, not hardcoded paths — the example
  config uses local paths for laptop use; the Pi's `/etc/casatron/config.yaml`
  points them at `/opt/casatron/casatron.db` and `/var/log/casatron/casatron.log`.
- **A missed "off" job does not fire when the unit's last known mode was never
  recorded** (e.g., first boot, or the store was wiped) — conservative, since
  firing OFF confidently requires knowing the unit wasn't already off.
- **`astral`** computes sunrise and sunset for the lights schedule: a small,
  pure-Python dependency, rather than a hand-rolled NOAA formula.
- **FastAPI/uvicorn/pydantic wheels on the Pi's armv7 Python** come from
  piwheels, which is preconfigured as an extra index on Raspberry Pi OS — no
  native compilation needed, keeping first deploy fast on a Pi 3.

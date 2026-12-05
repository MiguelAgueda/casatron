# SmartThings (Matter bridge)

`matter/` is a separate Node service (matter.js, `casatron-matter`) that
presents Casatron to SmartThings as one Matter bridge. Your SmartThings hub
commissions it; every light, group, sensor, remote, motion light and AC appears as a
device. It talks only to Casatron's HTTP API and never touches MQTT.

Not goals: no cloud, no second source of truth (Casatron decides, the bridge
mirrors), no automatic AC transmissions (an AC command goes out only in
response to a controller command: no queue, no retry, no replay), and no
control surface of its own (its page is read-only).

**Before you start.** The bridge needs Node.js 22.13 or newer on the Pi (check
with `node --version`). `deploy/setup-zigbee.sh` installs a new enough one when
Node is missing, but keeps an older 22.x it finds, and a Pi without Zigbee needs
Node installed by hand. `deploy/casatron-matter.service` assumes Casatron is on port 80
(`CASATRON_URL`) and the Pi is on ethernet (`MATTER_MDNS_NETWORKINTERFACE=eth0`;
use `wlan0` on wifi). Change them there before `make deploy-matter` if yours
differ.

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
  - lamps, groups and motion lights: on/off, brightness, colour and white temperature;
  - each motion sensor: motion, lux, temperature and battery;
  - the remote: one tile with four buttons, for routines;
  - the AC: power, mode, setpoint, fan mode, fan speed (100 % is turbo) and sleep.
- **One extra tile per motion light, "<name> motion".** On means the light
  follows motion.
- **On Casatron's page only:** effects, gradients, the sensor LED and
  settings, and the AC's swing, quiet and timers. Stock SmartThings draws no
  control for these. Its light driver makes every extra On/Off part a
  numbered tile of its own ("Stairs 1", "Stairs 2", ...), and no stock driver
  renders Mode Select.
- **`composed` and `flat` put every part back** for a controller that draws them.

**Changing the layout** leaves the parts that went away behind as dead tiles,
because SmartThings never deletes a child tile on its own. To clear them,
remove the bridge in SmartThings and pair it again.

Per AC, `features:` on the unit picks which IR functions are exposed (names in
`config.example.yaml`). The default is `[turbo, quiet, sleep, on_timer,
off_timer]`. Powerful, econo, breeze, display, ion and clean are encoded in the
frames but exposed only once you have checked that your remote has them
([wiring.md](wiring.md), "Remote functions").

**Order: firmware first, then Casatron, then the bridge.** Flash each node,
`make deploy` Casatron with the `matter:` block, then `make deploy-matter`.
Casatron refuses turbo until a node has reported its extras topic once.

**Deploying the bridge** is `make deploy-matter` (set `PI_HOST` in `local.mk`),
deliberately separate from `make deploy`: restarting the bridge makes every
device blink offline in SmartThings, so it is not bounced on every Casatron
deploy. It rsyncs `matter/` to `/opt/casatron/matter`, runs `npm ci` only when
the lock file changed, installs `casatron-matter.service` and restarts it.
State (fabric keys, passcode, endpoint numbers) lives in
`/var/lib/casatron-matter`, outside the rsync target.

**Pairing.** The page at `http://<pi-host>:8484/` shows the manual code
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
`MemoryHigh=260M` and `MemoryMax=340M` on the Pi 3. The endpoint count grows
with your devices and the layout (`plain` has the fewest); over 260 MB of
steady memory means rethinking the runtime, not the scope. On Raspberry Pi OS
the two Memory limits may not be enforced: the kernel can boot with
`cgroup_disable=memory` (the Pi firmware adds it), so only the heap cap applies.
Enforcing them needs `cgroup_enable=memory` in `/boot/firmware/cmdline.txt`
and a reboot.

Make targets: `matter-test` (npm test and typecheck), `matter-run-local`
(against a local Casatron on :8080), `deploy-matter`, `matter-pair`,
`matter-backup`, `matter-reset`. Run `cd matter && npm ci` once before the
local ones.

[← Back to the README](../README.md)

# Zigbee ambient lights: one-time setup

Checklist for putting a group of Zigbee lights (written for Philips Hue) and a
Hue Dimmer remote under Casatron. The names below (`living_room`,
`living_room_dimmer`, ...) match `orchestrator/config.example.yaml`; use your own.
Do the steps in order. Hardware is a Sonoff ZBDongle-E (a USB stick; there is
no pin wiring), plugged into the Pi through a short USB extension cable so the
radio sits away from the Pi's USB 3 and WiFi noise.

Versions this guide was written against (checked 2026-11-05): Zigbee2MQTT
2.14.3, Node.js 22.23.4 (Z2M needs `^22.2 || ^24`), pnpm via corepack. If you
bump `Z2M_VERSION` or `NODE_VERSION` in `deploy/setup-zigbee.sh`, re-check the
Z2M Linux install page and the settings key names below.

## 1. Flash the dongle firmware (from the laptop)

ZBDongle-E units often ship with EmberZNet firmware older than Z2M's `ember`
driver supports. Z2M supports EmberZNet 7.4.x through 9.1.x; its adapter page
asks for NCP 7.4.4 or newer for this dongle.

1. Plug the dongle into the **laptop**.
2. Get a current EmberZNet **NCP** (`ncp-uart-hw`) build for the ZBDongle-E from
   one of:
   - the darkxst builder's web flasher (Chrome or Edge):
     https://darkxst.github.io/silabs-firmware-builder/ (pre-built files in
     https://github.com/darkxst/silabs-firmware-builder/tree/main/firmware_builds,
     folder `zbdonglee`), or
   - Sonoff's own firmware repo, `Dongle-E` folder, NCP_7.4.4 or newer:
     https://github.com/itead/Sonoff_Zigbee_Dongle_Firmware
3. Flash it with the web flasher, or with `universal-silabs-flasher`
   (https://github.com/NabuCasa/universal-silabs-flasher) for a `.gbl` file.
4. The ZBDongle-E has **no hardware flow control**: leave `rtscts` unset in Z2M
   (the template does).

Pick the build whose filename matches this dongle and the default baud rate the
flasher offers; read the builder's README for the current recommendation.

## 2. Check the house WiFi channel, then run the script

Zigbee channel 25 is set in the template because it sits clear of the
common 2.4 GHz WiFi channels 1, 6 and 11 (only WiFi channels 12-14, used in some
regions and by some routers, overlap it). Look at your router's 2.4 GHz channel
first. If it is on 12-14, choose a different ZLL channel (11, 15, 20 or 25) by
editing `channel:` in `deploy/z2m-configuration.yaml` **before** the first run. Changing the channel after pairing means re-pairing everything.

Requires `deploy/setup-pi.sh` to have run (Mosquitto). Run it from your laptop:

```
deploy/setup-zigbee.sh <user>@<pi-host>
```

The script prints the Pi's arch, model, free memory and Node version, aborts on
anything other than `armv7l`/`aarch64`, installs Node only if the existing one
is too old, clones Zigbee2MQTT at the pinned tag, creates the `zigbee2mqtt`
MQTT user (one password, asked twice to confirm; the same value goes to the broker and to
Z2M's `data/secret.yaml`), writes `configuration.yaml` only if absent, adds the service user to `dialout`
if needed, and enables `zigbee2mqtt.service`. It shows status and the last
journal lines, then warns if Z2M has not logged "Connected to MQTT server".
Re-running is safe and never touches an existing configuration or network key.

Afterwards confirm the journal says the adapter started (no "unsupported
firmware" or serial errors). The Z2M frontend is at `http://<pi-host>:8081/`
(private-network trust boundary, no auth, like the rest of Casatron). Back up
`/opt/zigbee2mqtt/data/configuration.yaml` (it holds the generated network key)
and never commit it. A 1 GB Pi 3 can be slow during `pnpm install`; let it run.

**Confirm once that the broker accepted the password.** The script pipes the
password (twice) into `mosquitto_passwd` on stdin, so it never appears in a
command line, `ps` or sudo's log. This relies on the Pi's `mosquitto_passwd`
reading a non-tty stdin. If it works,
the script carries on past "zigbee2mqtt MQTT user" and Z2M logs "Connected to
MQTT server".

If instead the script stops at that step with a `mosquitto_passwd` error, or Z2M
logs "Not authorized", set the password by hand the way `setup-pi.sh` does:

1. `ssh -t <user>@<pi-host> 'sudo mosquitto_passwd /etc/mosquitto/passwd zigbee2mqtt && sudo systemctl reload mosquitto'`
   (it prompts on the Pi's terminal, twice).
2. Put the same password in Z2M's secret file as one line,
   `password: 'the-password'` (a `'` inside it is written `''`):
   `ssh -t <user>@<pi-host> 'umask 077; nano /opt/zigbee2mqtt/data/secret.yaml'`.
3. Re-run `deploy/setup-zigbee.sh <user>@<pi-host>`. It now finds
   `secret.yaml`, keeps the password, and finishes the remaining steps.

## 3. Pair the lights

Zigbee2MQTT 2.x has no `permit_join` setting in `configuration.yaml`: open
joining from the frontend (the join button, top right; open for 254 s) or by
publishing to `zigbee2mqtt/bridge/request/permit_join`.

- Factory-new Hue lights normally join as soon as joining is open.
- A used light must be factory reset first. Check that model's page in the Z2M
  supported-devices list for the reset procedure; Z2M can also touchlink-reset
  lights from the frontend.
- Pair one light at a time, close to the dongle, and confirm "successfully
  paired" in the log before the next.

## 4. Friendly names (must match `config.yaml`)

Rename in the frontend (Settings tab of each device; leave "update HA entity
ids" off, Home Assistant is disabled). These names are the exact strings in
`/etc/casatron/config.yaml`:

| Thing | Friendly name used in `config.yaml` | Key |
|---|---|---|
| Hue Play left | `play_left` | `lights` |
| Hue Play right | `play_right` | `lights` |
| Floor lamp | `floor_lamp` | `lights` |
| Hue Dimmer remote | `living_room_dimmer` | `remote` |
| Zigbee group | `living_room` | `z2m_group` |

If you pick different names, change `config.yaml` to match; a mismatch means
Casatron silently sees no state. A light's name also appears in
`gradient_lights`, `effects`, `light_names` and the house's light `fixtures`,
and the group's id in `house.devices`; rename them together.

## 5. Create the group, and set retain on it

1. Frontend, Groups tab: create group `living_room` and add all the lights.
2. Casatron reads the group's state, and the remote's on/off is bound to the
   group. Casatron's own commands go to each light directly (the `lights` list
   in `config.yaml`), because group commands are Zigbee broadcasts and the
   coordinator rate-limits those, which made fast +/- presses fail with BUSY.
3. **Enable retain on the group as well as the devices.** `device_options.retain:
   true` in the template covers devices only. At startup Casatron also asks Z2M
   for each group's state (`zigbee2mqtt/living_room/get`), so a restart learns
   whether the lights are on even without this; the retained group topic is the
   second line of defence (it is already there the moment Casatron subscribes,
   and it covers a Z2M that is still starting). The simplest way is the frontend: open the group's Settings tab and turn
   retain on. If you edit the file by hand instead, run
   `sudo systemctl stop zigbee2mqtt` first (Z2M rewrites `configuration.yaml`
   and would overwrite your edit), then add `retain: true` to your group's entry
   under the `groups:` key. Use the id Z2M assigned (look at the existing
   `groups:` block; do not invent one):

   ```yaml
   groups:
     <id Z2M assigned>:
       friendly_name: living_room
       retain: true
   ```

   Start it again afterwards. (The `version: 5` line at the top of the file
   enables per-entity retain.)
4. `sudo systemctl restart zigbee2mqtt`, toggle the group once, then check from
   the Pi with `mosquitto_sub -W 5 -v -C 1 -t zigbee2mqtt/living_room`. It
   should print a state immediately, which means the message is retained. To
   keep the password out of shell history and `ps`, put `-u casatron` and
   `-P <password>` on two lines in `~/.config/mosquitto_sub` and
   `~/.config/mosquitto_pub` (mode 600); the clients read them as default
   options (see the man pages' configuration file section).

## 6. Pair the remote, bind only on/off to the group

The on/off binding (step 2) is needed only with `remote_power: binding`, the
default. With `remote_power: pi`, Casatron handles the power button itself; see
"Switching to `remote_power: pi`" at the end of this section.

1. Open joining and pair the Hue Dimmer; rename it `living_room_dimmer`. In the
   device's **Exposes/Dev console** or the log, press every button and **write down
   the `action` names** Z2M reports for your model (RWL020/021 have separate On
   and Off buttons, RWL022 combines them). Casatron's map in
   `orchestrator/src/casatron/mqtt.py` (`REMOTE_ACTIONS`) was checked against an
   RWL022 (Hue dimmer switch gen 2) on 2026-11-06: power = `on_press` on every
   press, + / - = `up_press` / `down_press` then `up_hold` / `down_hold`, and the
   **Hue button = `off_press`**. A different model may name them differently;
   unknown actions are ignored, so a wrong name makes a button dead rather than
   harmful.
2. Frontend, remote's **Bind** tab. The remote's existing binding to the
   **coordinator** must stay (Casatron receives every `action` through it). Add a
   binding to the group `living_room` for **only the on/off cluster
   (`genOnOff`)**. Do not bind the level (`genLevelCtrl`) or color clusters: with
   a direct level binding the lights would change brightness on their own while
   Casatron also moved them along the ladder, and the two would fight.
3. Test: pressing On/Off toggles the lights directly, and the press still shows up
   as an `action` in the Z2M log (so Casatron also sees it). If actions stop
   arriving after binding, the web page's external-change detection still catches
   on/off; if the direct binding causes any other trouble, remove it and the
   remote's on/off then needs the Pi.

### Switching to `remote_power: pi`

Why: with the binding, the RWL022's power button does
not send a Zigbee toggle. It alternates On and Off from its own memory of what
it last sent. When Casatron turned the lights on at sunset, the remote still
"thought" they were off, so the next press sent a no-op On and only the second
press sent Off. With `pi`, Casatron
decides from the lights' real state, so one press always works.

1. Deploy with `remote_power: binding` (the default) first.
2. In the Z2M frontend's **Bind** tab for `living_room_dimmer`, unbind genOnOff
   from group `living_room`. Keep the coordinator binding. The remote is a
   sleepy device: press one of its buttons right before clicking Unbind, or the
   request times out ("Failed to unbind").
3. Set `remote_power: pi` on the light group in `/etc/casatron/config.yaml`.
4. Restart Casatron.
5. Press power twice, about a second apart, and check the log. Each accepted
   press logs `remote power: press at <t>, published at <t>`. The gap between
   the two times on one line should be under 0.5 s. "press at" is when
   Casatron received the message, so it does not include the remote-to-Z2M
   hop. A press within 0.5 s of the last accepted one is ignored and logs
   `<group>: remote power: ignoring press at <t> (debounce, last <t>)`;
   that is expected.

Rollback: re-add the genOnOff binding to `living_room`, set
`remote_power: binding`, restart.

## 7. Power-on behavior: previous

Hue's factory default turns the lights on after a power cut, which would mean
lights on at 3am after a blip. For **each** light, in the frontend
(Exposes), set `power_on_behavior` to `previous` and confirm it sticks.

## 8. Record each light's color-temp range

In each light's Exposes tab, read the reported `color_temp` min/max (mireds),
and note the equivalent kelvin (`1,000,000 / mireds`). Different models can have different ranges. Write
each range down.

## 9. Check the ladder ends sit inside every light's range

The default ladder is bright = 100 % / 4000 K (250 mireds) to soft = 25 % /
2200 K (about 455 mireds). Every light's range from step 8 must cover both
ends: its min mireds at or below 250, its max at or above about 455. If any
light cannot reach an end, narrow the ladder (in `config.yaml`, or from the web
page's Timeline card) so it stays inside the **smallest common range**.
Otherwise that light would clamp at its limit and the lights would not match.

## 10. Tell Casatron

Deploy first (`make deploy PI_HOST=<user>@<pi-host>`). Note that
`deploy.sh` copies `config.example.yaml` to `/etc/casatron/config.yaml` **only
on a first install**; it ships a live `light_groups` block with the names above.
On the Pi, edit `/etc/casatron/config.yaml`:

- `location: {lat: ..., lon: ...}` set to your real coordinates (sunset only).
- `light_groups:` with `z2m_group`, `lights` and `remote` equal to the friendly
  names from step 4, and the ladder from step 9. Without lights, remove
  `light_groups` and the house's light device that points at it.
- `mqtt.password` must be correct for the `casatron` user, which can read and
  write the `zigbee2mqtt/#` topics (the shared broker config has no ACLs).

Then `sudo systemctl restart casatron` and open `http://<pi-host>/`; the
Timeline card shows the group and each light's reachability.

## 11. First-night checks

- Watch the commands at turn-on with `mosquitto_sub -v -t 'zigbee2mqtt/+/set'`:
  one ON per light with `state`, `brightness`, `color_temp`, `transition`,
  then one per light every 2 minutes.
- Press + / - and the Hue button on the remote and check the card's mode.
- Pull a light's power: it shows unreachable, and nothing retries per light.
- Restart Casatron during the evening: it resumes the glide, and never turns
  lights on after the evening's end (normally `end_time`).

## Motion lights and Zigbee sensors

The example config has a light strip on its stairs with a Hue motion sensor at
each end (`stairs_strip`, `stairs_motion_bottom`, `stairs_motion_top`) and a
sensor in the bedroom (`bedroom_sensor`) that the AC reads; use your own names.
Tested with Z2M 2.14.3.

1. Pair the strip first, where it will live: it is mains-powered and routes,
   so the battery sensors join through it when paired in place.
2. Pair the sensors where they will live. To tell them apart, watch
   `zigbee2mqtt/<ieee>` and wave at one: it reports `"occupancy": true`.
3. **Temperature reporting.** Out of the box Z2M configures Hue motion sensors to
   report temperature only on a 1.00 °C change (`reportable_change: 100`, in
   hundredths) or hourly. Casatron's AC temperature gate can read them, so set
   any sensor an AC reads to report any 0.1 °C change (min 60 s, max
   3600 s unchanged). Re-apply this after any re-pair, battery swap or Z2M
   re-configure, which restores the defaults:

   ```
   mosquitto_pub -t zigbee2mqtt/bridge/request/device/reporting/configure \
     -m '{"id":"<sensor>","endpoint":2,"cluster":"msTemperatureMeasurement","attribute":"measuredValue","minimum_report_interval":60,"maximum_report_interval":3600,"reportable_change":10}'
   ```

   (credentials from `~/.config/mosquitto_pub`, see section 5, step 4). Z2M answers on
   `zigbee2mqtt/bridge/response/device/reporting/configure` with
   `"status":"ok"`; `configured_reportings` in `zigbee2mqtt/bridge/devices`
   shows the result. Casatron logs `sensor <name>: temperature unchanged for
   <N> min` if a sensor's value sits still for 6 hours, the usual sign it
   reverted. Light-level reporting is left at its defaults.
4. No binding from sensor to strip. Casatron drives the strip from the
   sensors' `occupancy` (`motion_lights:` in `config.yaml`).
5. Check on the Pi: walk past a sensor and watch
   `sudo journalctl -u casatron -f | grep motion`.

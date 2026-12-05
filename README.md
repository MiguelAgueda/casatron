<p align="center">
  <img src="docs/images/logo.svg" width="112" alt="Casatron logo">
</p>

<h1 align="center">Casatron</h1>

<p align="center">
  A small, local home controller for IR-only air conditioners and Zigbee lights.<br>
  One Raspberry Pi, one web page, no cloud.
</p>

<p align="center">
  <img src="docs/images/home.png" width="250" alt="The home screen: a dollhouse view of the house with the bedroom AC cooling and the living room lights on">
  &nbsp;
  <img src="docs/images/ac.png" width="250" alt="The AC controls: temperature, mode, target and schedule">
  &nbsp;
  <img src="docs/images/lights.png" width="250" alt="The lights controls: schedule, brightness and patterns">
</p>

## What it does

- **Puts IR-only wall ACs on a schedule.** A small ESP32 board ("casita") next
  to each AC sends the IR frames. Casatron turns the AC on at a set time,
  only if the room is warm (or cold) enough by a Zigbee temperature sensor,
  and lets the AC's own timer switch it off silently.
- **Checks every command.** Each command is one complete IR frame, confirmed
  by the board and checked against its own IR receiver.
- **Runs evening lights.** Zigbee lights come on before sunset and glide from
  white to a soft orange; a Hue remote, colors, Hue effects and patterns
  override the schedule until you hand it back or the next evening starts.
- **Follows motion.** A light strip turns on while motion sensors see someone,
  with its own look for motion and for "locked on".
- **Draws your home.** The home screen is a dollhouse of your floor plan,
  drawn from your config; tap a room to control it.
- **Works with SmartThings (optional).** A Matter bridge shows every AC, light,
  sensor and remote in SmartThings, while Casatron stays in charge.

## How it works

```
 phone / browser ──► Raspberry Pi
                      ├─ Casatron (Python): web page, scheduler, verifier
                      ├─ Mosquitto (MQTT)
                      ├─ Zigbee2MQTT + USB dongle ──► Zigbee lights, remotes, sensors
                      └─ Matter bridge (optional) ──► SmartThings
                              │ MQTT over your network
                      casita board (ESP32-C6, ESPHome)
                              │ IR
                      wall AC
```

The Pi is the only brain. Boards hold no schedules and serve no UI; if they
lose the Pi for six hours they switch their AC off once and wait. More in
[architecture](docs/architecture.md).

## What you need

- A Raspberry Pi (a Pi 3 is enough) running Raspberry Pi OS.
- Per AC: one casita board, a Seeed XIAO ESP32-C6 with an IR LED and an IR
  receiver ([wiring](docs/wiring.md)). The IR encoder
  speaks the Samsung AQV protocol used by Samsung wall units.
- Optional: a Zigbee USB dongle (Sonoff ZBDongle-E) for Zigbee lights,
  remotes and sensors (tested with Philips Hue). A Zigbee sensor in an AC's
  room lets its schedule check the temperature first.

## Get started

1. **Try it on your laptop**, with a pretend board and no hardware:
   [development](docs/development.md).
2. **Set up the Pi** and deploy: [deploy](docs/deploy.md).
3. **Build and flash a casita** for each AC: [firmware](docs/firmware.md) and
   [wiring](docs/wiring.md).
4. **Add lights** (optional): [Zigbee setup](docs/zigbee-setup.md) and
   [lights](docs/lights.md).
5. **Add SmartThings** (optional): [Matter bridge](docs/matter.md).

Your own setup never goes in the repo. Board configs live in
`firmware/<device>/` (copy `firmware/example/`), `make` settings in `local.mk`,
and the house, schedules and devices in `/etc/casatron/config.yaml` on the Pi.
All of these are gitignored or off the repo; start from
[`orchestrator/config.example.yaml`](orchestrator/config.example.yaml).

## Documentation

| | |
|---|---|
| [Architecture](docs/architecture.md) | design rules, config merge, design choices |
| [MQTT contract](docs/mqtt.md) | topics, the one-frame command, IR self-check |
| [Lights](docs/lights.md) | schedule, patterns, motion lights, Zigbee sensors |
| [Development](docs/development.md) | laptop quickstart and tests |
| [Deploy](docs/deploy.md) | one-time Pi setup and deploying |
| [Firmware](docs/firmware.md) | the casita firmware and the Samsung IR encoder |
| [Wiring](docs/wiring.md) | parts, pins and bench checks for a casita |
| [Zigbee setup](docs/zigbee-setup.md) | dongle, Zigbee2MQTT, pairing lights and sensors |
| [Matter bridge](docs/matter.md) | SmartThings through Matter |

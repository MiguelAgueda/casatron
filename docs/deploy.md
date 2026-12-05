# Deploying to a Raspberry Pi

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
`sudo systemctl restart casatron`. The UI is then at http://<pi-host>/.

Or manually:

```
sudo apt install mosquitto
sudo cp deploy/mosquitto.conf /etc/mosquitto/conf.d/casatron.conf
sudo mosquitto_passwd -c /etc/mosquitto/passwd casatron       # orchestrator's user
sudo mosquitto_passwd /etc/mosquitto/passwd casita-1    # one per casita, if desired
sudo systemctl restart mosquitto
```

Zigbee2MQTT (Node + the dongle) is installed separately, once, with
`deploy/setup-zigbee.sh pi@raspberrypi.local`; see [zigbee-setup.md](zigbee-setup.md).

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

Put your own `PI_HOST` (and `DEVICE` for flashing) in a `local.mk` file at the
repo root; it is gitignored and the Makefile reads it, so a plain
`make deploy` targets your Pi.

On a first install `deploy.sh` copies `config.example.yaml` to
`/etc/casatron/config.yaml`, and that file now ships a live `light_groups`
block and a placeholder `location`. A fresh install must edit or remove them
before relying on the lights; an existing config is never overwritten.

[← Back to the README](../README.md)

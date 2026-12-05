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
sudo apt install mosquitto mosquitto-clients python3-venv rsync
sudo cp deploy/mosquitto.conf /etc/mosquitto/conf.d/casatron.conf
sudo mosquitto_passwd -c /etc/mosquitto/passwd casatron   # -c creates the file: first user only
sudo mosquitto_passwd /etc/mosquitto/passwd casita-1      # one per casita
sudo chown root:mosquitto /etc/mosquitto/passwd && sudo chmod 640 /etc/mosquitto/passwd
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

**After the first deploy**, edit `/etc/casatron/config.yaml` on the Pi. It
starts as a copy of `config.example.yaml`, a made-up example house. Set
`mqtt.password`, `web.port`, `timezone` and `location`; replace `units:` with
your own boards; and change or remove `house`, `light_groups`, `motion_lights`
and `sensors` to match what you have. Then `sudo systemctl restart casatron`.
Later changes that should stay as defaults go in this file too; day-to-day
tweaks belong in the UI, which saves them on the Pi.

Put your own `PI_HOST` (and `DEVICE` for flashing) in a `local.mk` file at the
repo root; it is gitignored and the Makefile reads it, so a plain
`make deploy` targets your Pi.

[← Back to the README](../README.md)

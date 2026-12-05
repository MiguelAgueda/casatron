# Development

## Quickstart (laptop)

Needs Python 3.11 or newer.

```
make venv         # creates orchestrator/.venv, pip installs -e "orchestrator[dev]"
make test         # unit tests, no broker required
```

Then, in three terminals (a fourth, `make fake-z2m`, adds a pretend Zigbee
light group and remote; it simulates no sensors):

```
# terminal A — a local broker (any Mosquitto works; anonymous is fine for this)
mosquitto -v

# terminal B — a simulated casita node
make fake-casita

# terminal C — the orchestrator itself, against config.example.yaml
make run-local
```

Open http://localhost:8080 — you should see the "Bedroom" unit from
`orchestrator/config.example.yaml` and commands from the UI landing on `fake_casita`'s log lines within ~1s. The example
unit reads its temperature from a Zigbee sensor that no simulator provides, so
it shows none here; the UI preview below shows one.

To look at the web UI with pretend devices and no broker at all:

```
cd orchestrator && .venv/bin/python tools/preview_ui.py --scenario evening   # http://127.0.0.1:8099
```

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

[← Back to the README](../README.md)

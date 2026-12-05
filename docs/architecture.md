# Architecture

Casatron is a single Python service on a Raspberry Pi. It schedules and
verifies IR commands to the AC units over MQTT, drives Zigbee lights through
Zigbee2MQTT, and serves one mobile-friendly web page as its only control
surface. It deliberately does not rebuild Home Assistant: no discovery, no
dashboards, no continuous control loops.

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
   manual Off (from the UI or SmartThings), a suspension, the startup
   missed-off rule, and a frame that arms the on timer (the wake plan,
   `POST /api/units/{id}/on_timer`, or a SmartThings timer), which also
   switches a running AC off.
   The UI's "off in N minutes" is the third way that same timer gets armed
   (turning the unit on first if it was off, since the AC rejects a timer
   while off); the armed instant is persisted, so the card reads "Off at …"
   whichever path armed it, and a restart mid-timer neither re-transmits it
   nor fires the missed-off rule.
   The **wake plan** (e.g. "on at 06:00, off at 09:00") uses the AC's on timer and
   off timer together: one OFF frame at bedtime, sent when you tap Arm,
   carries both durations and the mode, setpoint and fan to start in (picked
   on the row, independent of the schedule), and the unit starts and
   stops itself with nothing transmitted overnight. While a plan is armed the
   scheduler sends nothing to that unit (no on-job, no follow-up, no startup
   missed-off).
   The lights' glide (see [Lights](lights.md)) is the one deliberate exception: it
   republishes every two minutes during the evening, because a fade needs a
   target that moves.
4. **AC commands are absolute state**, not toggles. Sending OFF to an already-off
   unit is safe and expected.
5. **All persistent orchestrator state survives restarts** (suspensions especially).

## Config and the merge rule

`config.yaml` (see `orchestrator/config.example.yaml`) defines defaults: MQTT
connection, timezone, web bind address, and the unit registry with each unit's
schedule. Runtime edits made from the UI (schedule fields,
suspensions and the like) persist to the SQLite store at `db_path` as flat override keys
and **win over the config file on restart**. The merge is intentionally
simple: at startup, load the file, then apply any store overrides for a unit
on top of it, key by key. There's no partial-merge logic for nested schedule
objects beyond that — an override key like `schedule.setpoint_c` replaces just
that field.

## Design choices

Where several options would do, the simplest one that preserves the
invariants above was chosen:

- **Templates live inside the package** (`orchestrator/src/casatron/templates/`,
  declared as package-data) rather than at the repo top level, so the web UI's
  templates resolve under any install mode (editable install, wheel, or
  straight `pip install .` on the Pi).
- **`clock.py`** is an injectable clock module (`Clock` protocol + `SystemClock`)
  used by the scheduler, verifier, and heartbeat, so all time-dependent logic
  is testable without `sleep`.
- **Fan and swing option sets are hardcoded** to what the `samsung_aqv`
  component exposes (`auto/low/medium/high` and `off/vertical/horizontal/both`)
  rather than introspected from the entity at runtime (simpler).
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

See also: [MQTT contract](mqtt.md).

[← Back to the README](../README.md)

# MQTT contract

Broker: Mosquitto on the Pi, username/password auth. ESPHome publishes under a
per-device prefix equal to the device name; topic shapes are centralized in
`orchestrator/src/casatron/mqtt.py` so a version drift is a one-line fix; that
file has the full topic table.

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
Firmware from before this topic never publishes it, so Casatron refuses `turbo` until the node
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
`"on_timer_min": N` and `"wake_mode": "cool"` ride on an OFF frame (sent by
`POST /api/units/{id}/wake_plan`, `POST /api/units/{id}/on_timer` or the
Matter bridge's AC command; arming one switches a running AC off): the AC starts itself in that mode N
minutes from now, and `off_timer_min`, also counted from now, stops it. The
node mirrors both countdowns, so its climate entity reads the mode at the
start and `off` at the end.

**IR self-check.** The verifier's confirmation only proves the node
transmitted; IR is one-way and the AC never answers. The node also
publishes every frame it sends to `<device>/ir/tx` and every burst its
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


[← Back to the README](../README.md)

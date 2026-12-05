# Lights

Casatron also drives a Zigbee group of lights (Hue, for example) through Zigbee2MQTT on the same Pi and Mosquitto broker. The group turns
on shortly before sunset (`astral`) and glides from a white to a soft orange
along a ladder until `end_time`; a Hue Dimmer remote can take over, and the web
page has a Timeline card for it. On the page, a slider sets any point between
the soft and bright ends (`POST /api/lights/{id}/command {"position": 0..1}`),
and each +/− press on the page or the remote moves 10% of the way. The schedule
can glide in a straight line or on an "even-looking" curve (the brightness's
cube root falls linearly), and a shortest glide stretches the end past
`end_time` when a late summer sunset leaves too little time. Setup, including the dongle, is in
[zigbee-setup.md](zigbee-setup.md).

Per-light control, colors and named patterns are overrides on the schedule;
the Hue button returns to it. The web page uses `POST /api/lights/{id}/set`
and `POST` / `DELETE` `/api/lights/{id}/pattern`.

Patterns come in two kinds:

- **Hue effects** (Fireplace, Candlelight, Color loop, Sparkle, …) run inside
  the lights. Casatron sends each light `{"effect": …}` once and
  `{"effect": "stop_hue_effect"}` when it stops. Which light runs which effect
  is set in config (`effects:`), because Z2M lists every effect for every Hue
  light; a light without the effect holds a steady matching color. Hue Play
  bars, for example, run only candle, fireplace and colorloop, while a Hue
  gradient floor lamp runs all ten.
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

Motion lights (`motion_lights:` in config, `casatron/motion.py`): a motion
light (the example has a stairs strip) has three modes, set from its card on
the page. **Auto** follows the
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
report any 0.1 °C change and at least hourly ([zigbee-setup.md](zigbee-setup.md)).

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
fired after the evening's end (normally `end_time`; a minimum glide can move
it later). Manual control lasts until you hand the lights back, or until the
next evening's scheduled turn-on.


[← Back to the README](../README.md)

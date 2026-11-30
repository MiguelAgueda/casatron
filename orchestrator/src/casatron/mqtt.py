"""MQTT broker client and topic helpers.

This module is the single source of truth for every ESPHome MQTT topic
shape Casatron speaks. ESPHome's standard MQTT climate/sensor layout can
drift slightly between releases (naming of the birth/LWT topic, per-field
climate command/state topics, etc.) — the shapes here should be
re-verified against the current ESPHome docs on any ESPHome upgrade.
Because every topic string is constructed in exactly one place (this
module), a shape drift is a one-line fix instead of a codebase-wide
search-and-replace.
"""
from __future__ import annotations

import json
import logging
import threading
from typing import Callable

import paho.mqtt.client as paho

from casatron import z2m_light
from casatron.config import EXTRA_FIELDS, LightGroupConfig, MotionLightConfig, MqttConfig
from casatron.lights import LightRegistry
from casatron.registry import Registry, TempReading
from casatron.sensors import SensorRegistry

logger = logging.getLogger(__name__)

HEARTBEAT_TOPIC = "casatron/heartbeat"

# Maps the payload field names used in the atomic climate "set" command
# (and in Unit.state / verifier.on_state) to the ESPHome climate state
# topic segment that reports the confirmed value for that field.
FIELD_STATE_TOPIC = {
    "mode": "mode",
    "target_c": "target_temperature",
    "fan": "fan_mode",
    "swing": "swing_mode",
}


def status_topic(device: str) -> str:
    """LWT / availability topic: payload is 'online' or 'offline'."""
    return f"{device}/status"


def sensor_state_topic(device: str, object_id: str) -> str:
    """Sensor state topic: payload is a float string, e.g. room temp in C."""
    return f"{device}/sensor/{object_id}/state"


def climate_set_topic(device: str, object_id: str) -> str:
    """Atomic climate command topic: the ONLY command path Casatron uses.

    Payload is JSON, e.g. {"mode": "cool", "target_c": 22.0, "fan": "auto"}.
    """
    return f"{device}/climate/{object_id}/set"


def climate_extras_state_topic(device: str, object_id: str) -> str:
    """Retained JSON of the seven extra IR flags, published after every transmit."""
    return f"{device}/climate/{object_id}/extras/state"


def climate_state_topic(device: str, object_id: str, field: str) -> str:
    """Confirmed-state topic for one climate field (mode/target_c/fan/swing)."""
    return f"{device}/climate/{object_id}/{FIELD_STATE_TOPIC[field]}/state"


def ir_tx_topic(device: str) -> str:
    """Every frame the node transmits: {"bytes": "02 92 ...", "len": 14}."""
    return f"{device}/ir/tx"


def ir_rx_topic(device: str) -> str:
    """Every burst the node's receiver decoded (its own LED or the OEM remote):
    {"bytes": "...", "len": N, "ok": <checksums pass>, "edges": <raw edge count>}."""
    return f"{device}/ir/rx"


Z2M_BASE = "zigbee2mqtt"

# Z2M action -> semantic action for the Hue Dimmer switch gen 2 (RWL022),
# checked against the real remote on 2026-11-06 (Z2M 2.14.3):
#   power button -> on_press (every press; the remote does not say on vs off,
#                   so the lights' on/off comes from the direct genOnOff binding)
#   + / -        -> up_press / down_press, then up_hold / down_hold about every
#                   0.8 s while held (each one is a single step; no timer)
#   Hue button   -> off_press (RWL022 reports it in the old Off button's slot)
# Unknown actions (including every *_release) are ignored.
REMOTE_ACTIONS = {
    "on_press": "power",
    "up_press": "up",
    "up_hold": "up",
    "down_press": "down",
    "down_hold": "down",
    "off_press": "resume",
}


def z2m_state_topic(name: str) -> str:
    """State of a Z2M device or group: JSON like {"state": "ON", "brightness": 254}."""
    return f"{Z2M_BASE}/{name}"


def z2m_set_topic(name: str) -> str:
    return f"{Z2M_BASE}/{name}/set"


def publish_light_command(client: MqttClient, group: LightGroupConfig, payload: dict,
                          lights: tuple[str, ...] | None = None) -> None:
    """Send one light command to every light in the group, one publish each.

    Not to the Z2M group: a group command is a Zigbee broadcast, and the
    coordinator lets only about 15 broadcasts through per ~9 s (two per ladder
    step: level and colour temperature). Fast remote presses then failed with
    BUSY and could leave brightness from one step with warmth from another
    (measured 2026-11-06). Per-light sends are acked unicasts without that
    limit. The group stays for state readback and the remote's on/off binding.
    A group listing no lights falls back to the group topic. `lights` limits
    the send to a subset; None means every light."""
    for name in (lights if lights is not None else group.lights or (group.z2m_group,)):
        client.publish_json(z2m_set_topic(name), payload)


def sensor_settings_payload(changes: dict) -> dict:
    """A Z2M /set payload for a motion sensor's settings. `identify: true`
    becomes the identify command (built in z2m_light, the one place that
    knows it); everything else goes as-is."""
    out = {k: v for k, v in changes.items() if k != "identify"}
    if changes.get("identify") is True:
        out.update(z2m_light.identify())
    return out


def publish_sensor_settings(client: MqttClient, sensor_id: str, changes: dict) -> None:
    client.publish_json(z2m_set_topic(sensor_id), sensor_settings_payload(changes))


Z2M_BRIDGE_EVENT_TOPIC = f"{Z2M_BASE}/bridge/event"   # device_joined/announce/interview...


def z2m_get_topic(name: str) -> str:
    """Ask Z2M for current state; it answers (not retained) on z2m_state_topic."""
    return f"{Z2M_BASE}/{name}/get"


def z2m_availability_topic(name: str) -> str:
    """Payload is {"state": "online"|"offline"} or the bare string."""
    return f"{Z2M_BASE}/{name}/availability"


Handler = Callable[[str, str], None]
# A handler subscribed with with_retain=True is called as
# handler(topic, payload, retain) instead.
RetainHandler = Callable[[str, str, bool], None]


class MqttClient:
    """Threaded paho-mqtt wrapper: connect, subscribe with topic filters,
    publish (always QoS 1), and dispatch incoming messages to handlers.
    """

    def __init__(self, cfg: MqttConfig, client_id: str = "casatron"):
        self._cfg = cfg
        self._handlers: list[tuple[str, Handler]] = []
        # Called with no arguments after every dispatch (the bridge feed's poke).
        self._listeners: list[Callable[[], None]] = []
        # Handlers that also want the message's retain flag (see subscribe).
        self._retain_aware: set = set()
        self._connected = threading.Event()
        self._client = paho.Client(
            callback_api_version=paho.CallbackAPIVersion.VERSION2,
            client_id=client_id,
        )
        if cfg.username:
            self._client.username_pw_set(cfg.username, cfg.password)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message

    def connect(self, timeout: float = 30.0) -> None:
        self._client.connect(self._cfg.host, self._cfg.port)
        self._client.loop_start()
        if not self._connected.wait(timeout):
            raise TimeoutError(
                f"timed out connecting to MQTT broker at {self._cfg.host}:{self._cfg.port}"
            )

    def subscribe(self, topic_filter: str, handler: Handler | RetainHandler, *,
                  with_retain: bool = False) -> None:
        """Register `handler` for `topic_filter`. With `with_retain=True` it is
        called with a third argument: whether the broker delivered the message
        as a retained replay (an old message, not a live event)."""
        self._handlers.append((topic_filter, handler))
        if with_retain:
            self._retain_aware.add(handler)
        if self._connected.is_set():
            self._client.subscribe(topic_filter, qos=1)

    def add_listener(self, fn: Callable[[], None]) -> None:
        """Call `fn()` after every dispatch, once its handlers have run. A
        listener that raises is logged and does not stop the others."""
        self._listeners.append(fn)

    def publish(self, topic: str, payload: str, retain: bool = False) -> None:
        self._client.publish(topic, payload, qos=1, retain=retain)

    def publish_json(self, topic: str, payload: dict) -> None:
        self.publish(topic, json.dumps(payload))

    def stop(self) -> None:
        self._client.loop_stop()
        self._client.disconnect()

    def dispatch(self, topic: str, payload: str, retain: bool = False) -> None:
        """Route an incoming (topic, payload) to every handler whose
        registered filter matches. Public so tests can drive it directly
        without a broker. A handler that raises is logged and does not
        prevent other handlers from running. `retain` reaches only handlers
        subscribed with with_retain=True. Listeners (add_listener) run last.
        """
        for topic_filter, handler in self._handlers:
            if paho.topic_matches_sub(topic_filter, topic):
                try:
                    if handler in self._retain_aware:
                        handler(topic, payload, retain)
                    else:
                        handler(topic, payload)
                except Exception:
                    logger.exception(
                        "handler for filter %r raised while handling topic %r", topic_filter, topic
                    )
        for listener in self._listeners:
            try:
                listener()
            except Exception:
                logger.exception("dispatch listener %r raised after topic %r", listener, topic)

    # -- paho callbacks (CallbackAPIVersion.VERSION2 signatures) --------

    def _on_connect(self, client, userdata, connect_flags, reason_code, properties) -> None:
        if reason_code != 0:
            logger.warning("MQTT connect failed: %s", reason_code)
            return
        logger.info("MQTT connected to %s:%s", self._cfg.host, self._cfg.port)
        for topic_filter, _handler in self._handlers:
            client.subscribe(topic_filter, qos=1)
        self._connected.set()

    def _on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties) -> None:
        logger.warning("MQTT disconnected: %s", reason_code)
        self._connected.clear()

    def _on_message(self, client, userdata, message) -> None:
        payload = message.payload.decode("utf-8", errors="replace")
        self.dispatch(message.topic, payload, retain=bool(message.retain))


def bind_units(client: MqttClient, registry: Registry, verifier, clock, ir_check=None) -> None:
    """Subscribe every unit's status/sensor/climate-state topics and route
    incoming state into the unit's runtime attributes and into the
    (duck-typed) verifier.

    `verifier` need only provide `.on_state(unit_id, field, value_str)` —
    this module does not import casatron.verify. `ir_check`, if given, gets
    `.on_tx(unit_id, payload)` / `.on_rx(unit_id, payload)` for the node's
    IR self-check topics (casatron.ir_log); without it those topics are not
    subscribed.
    """
    for unit in registry.units:
        device = unit.cfg.id

        if ir_check is not None:

            def on_ir_tx(topic: str, payload: str, unit=unit) -> None:
                ir_check.on_tx(unit.id, payload)

            def on_ir_rx(topic: str, payload: str, unit=unit) -> None:
                ir_check.on_rx(unit.id, payload)

            client.subscribe(ir_tx_topic(device), on_ir_tx)
            client.subscribe(ir_rx_topic(device), on_ir_rx)

        def on_status(topic: str, payload: str, unit=unit) -> None:
            unit.available = payload == "online"
            unit.last_seen = clock.now()
            logger.info("unit %s status -> %s", unit.id, payload)

        client.subscribe(status_topic(device), on_status)

        # A remote-only unit (temp_sensor_object_id: null) has no sensor topic
        # to subscribe to. Skipping it entirely keeps unit.temp permanently
        # None rather than leaving a frozen last-known reading in the UI.
        if unit.cfg.temp_sensor_object_id is not None:

            def on_temp(topic: str, payload: str, unit=unit) -> None:
                try:
                    value = float(payload)
                except ValueError:
                    logger.warning("unit %s: unparseable temperature payload %r", unit.id, payload)
                    return
                unit.temp = TempReading(value, clock.now())
                unit.last_seen = clock.now()

            client.subscribe(sensor_state_topic(device, unit.cfg.temp_sensor_object_id), on_temp)

        for field in FIELD_STATE_TOPIC:

            def on_field_state(topic: str, payload: str, unit=unit, field=field) -> None:
                unit.last_seen = clock.now()
                if field == "target_c":
                    try:
                        unit.state[field] = float(payload)
                    except ValueError:
                        logger.warning(
                            "unit %s: unparseable %s payload %r", unit.id, field, payload
                        )
                else:
                    unit.state[field] = payload
                    if field == "mode":
                        unit.persist_last_mode(payload)
                        unit.persist_last_active_mode(payload)
                        if payload == "off":
                            # The node flips its climate entity to off when the
                            # AC's own off timer elapses -- the only positive
                            # evidence the unit actually stopped.
                            unit.clear_off_timer()
                            # Same for a wake plan, but only once the AC has
                            # started on it: before then "off" is just the
                            # echo of the frame that armed it.
                            plan = unit.wake_plan(clock.now())
                            if plan is not None and plan.started(clock.now()):
                                unit.clear_wake_plan()
                # Always feed the verifier the raw string, parseable or not.
                verifier.on_state(unit.id, field, payload)

            client.subscribe(
                climate_state_topic(device, unit.cfg.climate_object_id, field), on_field_state
            )

        _bind_extras(client, unit, verifier, clock)


def _bind_extras(client: MqttClient, unit, verifier, clock) -> None:
    def on_extras(topic: str, payload: str) -> None:
        try:
            data = json.loads(payload)
        except ValueError:
            logger.warning("unit %s: unparseable extras payload %r", unit.id, payload)
            return
        if not isinstance(data, dict):
            logger.warning("unit %s: unexpected extras payload %r", unit.id, payload)
            return
        unit.last_seen = clock.now()
        unit.extras_seen = True
        for field in EXTRA_FIELDS:
            value = data.get(field)
            if isinstance(value, bool):
                unit.state[field] = value
                verifier.on_state(unit.id, field, "true" if value else "false")

    client.subscribe(
        climate_extras_state_topic(unit.cfg.id, unit.cfg.climate_object_id), on_extras)


def _parse_z2m_json(what: str, payload: str) -> dict | None:
    try:
        data = json.loads(payload)
    except ValueError:
        logger.warning("%s: unparseable Z2M payload %r", what, payload)
        return None
    if not isinstance(data, dict):
        logger.warning("%s: unexpected Z2M payload %r", what, payload)
        return None
    return data


def _parse_availability(what: str, payload: str) -> bool | None:
    state: object = payload.strip()
    if isinstance(state, str) and state.startswith("{"):
        data = _parse_z2m_json(what, payload)
        state = data.get("state") if data is not None else None
    if state == "online":
        return True
    if state == "offline":
        return False
    logger.warning("%s: unrecognised availability payload %r", what, payload)
    return None


def bind_light_groups(client: MqttClient, registry: LightRegistry, controller, clock,
                      feed=None) -> None:
    """Subscribe every light group's Z2M topics (group state, each light's and
    the remote's availability, remote state) and route them into the group's
    live attributes and the (duck-typed) controller, which need only provide
    `.on_remote(group_id, action, now)`, `.on_group_state(group_id, on, now)`
    and `.on_light_state(group_id, light, on, now)`.
    Malformed payloads are logged and ignored; nothing raises out of a handler.
    A retained remote message is a replay of an old press: its battery reading
    is kept but its action is never acted on. Group state is live either way.
    `feed` (the Matter bridge feed, optional) gets every live remote action
    raw, as `feed.add_remote_event(remote, action, now)`, before the
    semantic mapping below drops the ones Casatron does not act on.
    """
    for group in registry.groups:
        gid = group.id

        def on_group(topic: str, payload: str, group=group) -> None:
            data = _parse_z2m_json(f"group {group.id}", payload)
            if data is None:
                return
            state = data.get("state")
            if state not in ("ON", "OFF"):
                logger.warning("group %s: ignoring state payload %r", group.id, payload)
                return
            group.group_state = data
            group.reported_on = state == "ON"
            brightness = data.get("brightness")
            if isinstance(brightness, int) and not isinstance(brightness, bool):
                group.reported_brightness = brightness
            color_temp = data.get("color_temp")
            if isinstance(color_temp, int) and not isinstance(color_temp, bool):
                group.reported_color_temp = color_temp
            controller.on_group_state(group.id, state == "ON", clock.now())

        client.subscribe(z2m_state_topic(group.cfg.z2m_group), on_group)

        for light in group.cfg.lights:

            def on_light_avail(topic: str, payload: str, group=group, light=light) -> None:
                online = _parse_availability(f"light {light}", payload)
                if online is not None:
                    group.device_online[light] = online

            client.subscribe(z2m_availability_topic(light), on_light_avail)

            def on_light_state(topic: str, payload: str, group=group, light=light) -> None:
                data = _parse_z2m_json(f"light {light}", payload)
                if data is None:
                    return
                group.light_state[light] = data
                state = data.get("state")
                if state in ("ON", "OFF"):
                    controller.on_light_state(group.id, light, state == "ON", clock.now())

            client.subscribe(z2m_state_topic(light), on_light_state)

        remote = group.cfg.remote
        if remote is None:
            continue

        def on_remote_state(topic: str, payload: str, retain: bool, group=group,
                            remote=remote) -> None:
            data = _parse_z2m_json(f"remote {remote}", payload)
            if data is None:
                return
            battery = data.get("battery")
            if isinstance(battery, (int, float)) and not isinstance(battery, bool):
                group.remote_battery = int(battery)
            action = data.get("action")
            if not isinstance(action, str) or not action:
                return
            if retain:
                # Z2M retains device state (device_options.retain), so the
                # broker replays the last press on every (re)connect. That is
                # history, not a button press: never act on it.
                logger.info("remote %s: ignoring retained action %r", remote, action)
                return
            if feed is not None:
                feed.add_remote_event(remote, action, clock.now())
            semantic = REMOTE_ACTIONS.get(action)
            if semantic is None:
                logger.debug("remote %s: ignoring action %r", remote, action)
                return
            controller.on_remote(group.id, semantic, clock.now())

        def on_remote_avail(topic: str, payload: str, group=group, remote=remote) -> None:
            online = _parse_availability(f"remote {remote}", payload)
            if online is not None:
                group.remote_online = online

        client.subscribe(z2m_state_topic(remote), on_remote_state, with_retain=True)
        client.subscribe(z2m_availability_topic(remote), on_remote_avail)


def request_light_group_states(client: MqttClient, registry: LightRegistry) -> None:
    """Once at startup, after connect: ask Z2M for each group's current state.

    The reply arrives on the group state topic, where bind_light_groups treats
    it as live state. This makes resume after a restart independent of the
    group topic being retained (a manual Z2M step that is easy to miss).
    """
    for group in registry.groups:
        client.publish_json(z2m_get_topic(group.cfg.z2m_group), {"state": ""})


def bind_motion_lights(client: MqttClient, configs: list[MotionLightConfig], controller,
                       clock) -> None:
    """Subscribe each motion light's sensors (Z2M device state, retained) and
    its lights' availability, and route them into the (duck-typed)
    controller's `.on_sensor(motion_id, sensor, occupied, lux, now, retained)`
    `.on_strip_availability(motion_id, online, light)` and
    `.on_strip_state(motion_id, light, data)` (the light's Z2M state, for its
    own settings). `occupied` is the
    message's boolean `occupancy` and `lux` its numeric `illuminance`, each
    None when absent or malformed; a message with neither is ignored."""
    for cfg in configs:
        for sensor in cfg.sensors:

            def on_sensor(topic: str, payload: str, retain: bool, mid=cfg.id,
                          sensor=sensor) -> None:
                data = _parse_z2m_json(f"motion sensor {sensor}", payload)
                if data is None:
                    return
                occupied = data.get("occupancy")
                if not isinstance(occupied, bool):
                    occupied = None
                lux = data.get("illuminance")
                if isinstance(lux, bool) or not isinstance(lux, (int, float)):
                    lux = None
                if occupied is None and lux is None:
                    return
                controller.on_sensor(mid, sensor, occupied, lux, clock.now(), retain)

            client.subscribe(z2m_state_topic(sensor), on_sensor, with_retain=True)

        for light in cfg.lights:

            def on_light_avail(topic: str, payload: str, mid=cfg.id, light=light) -> None:
                online = _parse_availability(f"light {light}", payload)
                if online is not None:
                    controller.on_strip_availability(mid, online, light, clock.now())

            client.subscribe(z2m_availability_topic(light), on_light_avail)

            def on_strip_state(topic: str, payload: str, retain: bool, mid=cfg.id,
                               light=light) -> None:
                data = _parse_z2m_json(f"motion light {light}", payload)
                if data is not None:
                    controller.on_strip_state(mid, light, data)

            client.subscribe(z2m_state_topic(light), on_strip_state, with_retain=True)

    owners: dict[str, list[str]] = {}
    for cfg in configs:
        for light in cfg.lights:
            owners.setdefault(light, []).append(cfg.id)
    if not owners:
        return

    def on_bridge_event(topic: str, payload: str, retain: bool) -> None:
        # A light announces itself when it powers up (plugged back in). Only
        # live events count; Z2M does not retain these, but be safe.
        if retain:
            return
        data = _parse_z2m_json("bridge event", payload)
        if data is None or data.get("type") != "device_announce":
            return
        dev = data.get("data")
        name = dev.get("friendly_name") if isinstance(dev, dict) else None
        for mid in owners.get(name, ()):
            controller.on_light_rejoined(mid, name, clock.now())

    client.subscribe(Z2M_BRIDGE_EVENT_TOPIC, on_bridge_event, with_retain=True)

def bind_sensors(client: MqttClient, sensors: SensorRegistry, clock) -> None:
    """Subscribe every tracked Zigbee sensor's state (with its retain flag:
    a replay never counts as a live temperature) and availability, and route
    them into the SensorRegistry. Malformed payloads are logged and ignored."""
    for sensor_id in sensors.ids:

        def on_state(topic: str, payload: str, retain: bool, sensor_id=sensor_id) -> None:
            data = _parse_z2m_json(f"sensor {sensor_id}", payload)
            if data is not None:
                sensors.on_state(sensor_id, data, clock.now(), retain)

        def on_avail(topic: str, payload: str, sensor_id=sensor_id) -> None:
            online = _parse_availability(f"sensor {sensor_id}", payload)
            if online is not None:
                sensors.on_availability(sensor_id, online)

        client.subscribe(z2m_state_topic(sensor_id), on_state, with_retain=True)
        client.subscribe(z2m_availability_topic(sensor_id), on_avail)

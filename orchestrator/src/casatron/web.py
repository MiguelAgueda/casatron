"""FastAPI app serving the single mobile-first Casatron web UI.

No app-level auth by design: the private network is the auth boundary.
Request bodies are parsed as plain dicts (no pydantic models) so validation
stays identical to the registry's own validation rules.

``verifier`` and ``scheduler`` are duck-typed collaborators supplied by the
caller (``casatron.verify.Verifier`` and ``casatron.scheduler.Scheduler`` in
production, stub objects in tests):

- verifier.send(unit, payload: dict) -> None
- scheduler.reset_unit(unit_id: str) -> None
- scheduler.arm_off_timer(unit_id: str, minutes: int, delay_s: float) -> None

A wake plan (POST /api/units/{id}/wake_plan) needs no scheduler call: it is
one frame, and the scheduler reads the plan from the store to stand aside.

The Matter bridge commands an AC only through POST
/api/bridge/units/{id}/command; casatron.ac_command decides whether that
becomes a frame, and _execute_plan carries the decision out.

This module must not import casatron.verify or casatron.scheduler.
"""
from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta
from pathlib import Path
from collections.abc import Callable
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from casatron.ac_command import CommandError, CommandPlan, plan_command, validate_fields
from casatron.clock import Clock
from casatron.config import (
    DESIRED_FIELDS,
    Config,
    ConfigError,
    Location,
    OFF_TIMER_FOLLOWUP_DELAY_S,
    OFF_TIMER_MAX_MIN,
    OFF_TIMER_MIN_MIN,
    VALID_FAN_MODES,
    VALID_SCHEDULE_MODES,
    parse_hhmm,
    round_timer_min,
    validate_setpoint,
)
from casatron.wake import plan_minutes
from casatron.evening import evening_for, target_at
from casatron.ladder import brightness_pct_of, kelvin_of
from casatron import patterns as patterns_mod
from casatron import z2m_light
from casatron.color import Color, display_of
from casatron.light_controller import SETTING_KEYS
from casatron.lights import LightGroup, LightRegistry
from casatron.bridge_feed import WAIT_MAX_S, BridgeFeed
from casatron.registry import TEMP_STALE_AFTER, Registry, Unit  # noqa: F401 (re-exported)
from casatron.sensors import (
    SensorRegistry,
    SensorState,
    validate_sensor_settings,
)

logger = logging.getLogger(__name__)

_TEMPLATES_DIR = Path(__file__).parent / "templates"
_STATIC_DIR = Path(__file__).parent / "static"


def unit_json(unit: Unit, now: datetime, awaiting: bool = False) -> dict:
    """Serialize a unit's full UI-facing state to a plain dict.

    `awaiting` is the verifier's own "inside the confirm window" flag; the UI
    shows "sending…" only while it is true.
    """
    temp: dict[str, Any] | None = None
    reading = unit.source_reading()
    if reading is not None:
        temp = {
            "value_c": reading.value_c,
            "at": reading.at.isoformat(),
            "stale": unit.temp_stale(now),
            "source": unit.temp_source(),
            "source_name": unit.temp_source_name(),
        }
    sched = unit.effective_schedule()
    suspend_until = unit.suspension(now)
    off_timer_at = unit.off_timer(now)
    plan = unit.wake_plan(now)
    if plan is not None and plan.started(now) and off_timer_at is None:
        # Once the AC has started itself it is simply running on an off
        # timer, and the card's existing "Off at ..." row says so.
        off_timer_at = plan.off_at
    wake = unit.wake_plan_settings()
    return {
        "id": unit.id,
        "name": unit.name,
        "features": list(unit.cfg.features),
        "available": unit.available,
        "last_seen": unit.last_seen.isoformat() if unit.last_seen else None,
        # False => remote-only unit; the UI hides the temperature hero and the
        # gate controls rather than showing an empty reading.
        "has_temp_sensor": unit.has_temp_sensor,
        # Where the hero's temperature and the gate's reading come from.
        "temp_source": unit.temp_source(),
        "temp_sources": unit.temp_sources(),
        "has_temp_source": unit.has_temp_source,
        "temp": temp,
        "state": unit.state,
        "last_commanded": unit.last_commanded,
        "unconfirmed": unit.unconfirmed,
        "awaiting": awaiting,
        "suspend_until": suspend_until.isoformat() if suspend_until else None,
        # When the AC will shut itself down on its own off timer, whether the
        # schedule armed it or the UI did. None once it has elapsed.
        "off_timer_at": off_timer_at.isoformat() if off_timer_at else None,
        # An armed on timer (with its off time, if the plan has one) the AC
        # has not started on yet; after the start it shows up as off_timer_at.
        "wake_plan": (
            {"on_at": plan.on_at.isoformat(),
             "off_at": plan.off_at.isoformat() if plan.has_off_time else None}
            if plan is not None and not plan.started(now) else None
        ),
        # The row's last-armed times and start settings, to prefill it.
        "wake_plan_settings": wake,
        "schedule": {
            "enabled": sched.enabled,
            "on_time": sched.on_time.strftime("%H:%M"),
            "off_time": sched.off_time.strftime("%H:%M"),
            "mode": sched.mode,
            "setpoint_c": sched.setpoint_c,
            "fan": sched.fan,
            "temp_gate": {
                "enabled": sched.temp_gate.enabled,
                "above_c": sched.temp_gate.above_c,
            },
        },
    }


def sensor_json(s: SensorState, now: datetime) -> dict:
    t, lux_at = s.temperature, s.illuminance_at
    return {
        "id": s.id,
        "name": s.name,
        "online": s.online,
        "temperature": None if t is None else {
            "value_c": t.value_c,
            "at": t.at.isoformat(),
            "stale": s.temperature_stale(now),
        },
        "illuminance": None if s.illuminance is None else {
            "lux": s.illuminance,
            "at": lux_at.isoformat() if lux_at else None,
        },
        "occupancy": s.occupancy,
        "last_motion_at": s.last_motion_at.isoformat() if s.last_motion_at else None,
        "battery": s.battery,
    }


def patterns_json(group: LightGroup) -> list[dict]:
    """The group's pattern list. An effect no light in the group runs is left
    out; one only some lights run says which ("Floor lamp only")."""
    out = []
    for p in patterns_mod.all_patterns():
        loop_text = p.loop_text
        if p.effect is not None:
            runs = [n for n in group.cfg.lights if group.cfg.runs_effect(n, p.effect)]
            if not runs:
                continue
            if len(runs) < len(group.cfg.lights):
                loop_text = " and ".join(group.cfg.display_name(n) for n in runs) + " only"
        out.append({"id": p.id, "name": p.name, "description": p.description,
                    "loop_text": loop_text, "palette": p.palette, "kind": p.kind})
    return out


def light_group_json(group: LightGroup, now: datetime, tz: ZoneInfo,
                     location: Location) -> dict:
    """Serialize a light group's full UI-facing state to a plain dict."""
    ladder = group.effective_ladder()
    sched = group.effective_schedule()
    ev = evening_for(now, location, sched, tz)
    target = target_at(ev, now, group.glide_shape())
    suspend_until = group.suspension(now)
    bri, ct = group.reported_brightness, group.reported_color_temp
    light_rows = []
    for n in group.cfg.lights:
        st = group.light_state.get(n) or {}
        hex_, kelvin = display_of(st)
        raw_bri = st.get("brightness")
        light_rows.append({
            "name": n,
            "display_name": group.cfg.display_name(n),
            "online": group.device_online.get(n),
            "on": {"ON": True, "OFF": False}.get(st.get("state")),
            "brightness_pct": brightness_pct_of(raw_bri) if raw_bri is not None else None,
            "hex": hex_,
            "kelvin": kelvin,
            "color_name": group.color_names.get(n),
        })
    active = None
    if group.pattern is not None:
        try:
            active = {"id": group.pattern, "name": patterns_mod.get(group.pattern).name}
        except KeyError:
            active = {"id": group.pattern, "name": group.pattern}
    return {
        "lights": light_rows,
        "pattern": active,
        "patterns": patterns_json(group),
        "pattern_brightness_pct": group.pattern_brightness_pct,
        "remote_power": group.cfg.remote_power,
        "id": group.id,
        "name": group.name,
        "on": group.reported_on,
        "brightness_pct": brightness_pct_of(bri) if bri is not None else None,
        "kelvin": kelvin_of(ct) if ct else None,
        "position": group.last_position,
        "mode": group.mode,
        "manual_since": group.manual_since.isoformat() if group.manual_since else None,
        "manual_source": group.manual_source,
        "target": {
            "on": target.on,
            "position": target.position if target.on else None,
        },
        "tonight": {
            "sunrise": ev.sunrise.isoformat(),
            "sunset": ev.sunset.isoformat(),
            "on_at": ev.on_at.isoformat(),
            "end_at": ev.end_at.isoformat(),
            # end_time tonight before any minimum glide: the editor's drafts start here
            "end_time_at": datetime.combine(ev.day, sched.end_time, tzinfo=tz).isoformat(),
            "next_sunrise": ev.next_sunrise.isoformat(),
        },
        "ladder": {
            "bright": {"brightness_pct": ladder.bright.brightness_pct,
                       "kelvin": ladder.bright.kelvin},
            "soft": {"brightness_pct": ladder.soft.brightness_pct,
                     "kelvin": ladder.soft.kelvin},
        },
        "schedule": {
            "enabled": sched.enabled,
            "on_offset_min": sched.on_offset_min,
            "end_time": sched.end_time.strftime("%H:%M"),
            "curve": sched.curve,
            "min_glide_min": sched.min_glide_min,
        },
        "suspend_until": suspend_until.isoformat() if suspend_until else None,
        "devices": [{"name": n, "online": group.device_online.get(n)}
                    for n in group.cfg.lights],
        "remote": {
            "name": group.cfg.remote,
            "online": group.remote_online,
            "battery": group.remote_battery,
        },
    }


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


SETTING_FIELDS = SETTING_KEYS
SET_FIELDS = {"lights", "state", "color", "brightness_pct", "effect", "gradient",
              "transition_s", *SETTING_FIELDS}


def _check_setting(key: str, v: Any) -> str | None:
    """Why `v` is not a valid value for the lamp setting `key`, or None."""
    if key == "power_on_behavior":
        return None if v in z2m_light.POWER_ON_BEHAVIORS else (
            "power_on_behavior must be one of " + ", ".join(z2m_light.POWER_ON_BEHAVIORS))
    if key == "power_on_brightness_pct":
        return None if _is_int(v) and 1 <= v <= 100 else (
            "power_on_brightness_pct must be an integer from 1 to 100")
    if key == "power_on_kelvin":
        return None if _is_int(v) and 1000 <= v <= 10000 else (
            "power_on_kelvin must be an integer from 1000 to 10000")
    if key == "identify":
        return None if v is True else "identify must be true"
    if key == "identify_effect":
        return None if v in z2m_light.IDENTIFY_EFFECTS else (
            "identify_effect must be one of " + ", ".join(z2m_light.IDENTIFY_EFFECTS))
    if key == "effect_speed":
        return None if _is_num(v) and 0 <= v <= 1 else "effect_speed must be a number from 0 to 1"
    if key == "effect_color":
        try:
            Color.from_hex(v)
        except ValueError:
            return "effect_color must be a hex string like #rrggbb"
        return None
    if key == "gradient_style":
        return None if v in z2m_light.GRADIENT_STYLES else (
            "gradient_style must be one of " + ", ".join(z2m_light.GRADIENT_STYLES))
    # gradient_scale, gradient_offset
    return None if _is_num(v) and 0 <= v <= 31 and (v * 8) == int(v * 8) else (
        f"{key} must be a number from 0 to 31 in steps of 0.125")


def _check_ladder_body(body: Any) -> str | None:
    if not isinstance(body, dict) or not body:
        return "ladder body must be a non-empty object"
    for key, val in body.items():
        if key in ("bright", "soft"):
            if not isinstance(val, dict):
                return f"{key} must be an object"
            for k2, v2 in val.items():
                if k2 == "kelvin":
                    if not _is_int(v2):
                        return f"{key}.kelvin must be an integer"
                elif k2 == "brightness_pct":
                    if not _is_num(v2):
                        return f"{key}.brightness_pct must be a number"
                else:
                    return f"unknown ladder field {key}.{k2}"
        else:
            return f"unknown ladder field {key!r}"
    return None


def _check_schedule_body(body: Any) -> str | None:
    if not isinstance(body, dict) or not body:
        return "schedule body must be a non-empty object"
    for key, val in body.items():
        if key == "enabled":
            if not isinstance(val, bool):
                return "enabled must be a boolean"
        elif key == "on_offset_min":
            if not _is_int(val):
                return "on_offset_min must be an integer"
        elif key == "end_time":
            if not isinstance(val, str):
                return "end_time must be an HH:MM string"
        elif key == "curve":
            if not isinstance(val, str):
                return "curve must be a string"
        elif key == "min_glide_min":
            if not _is_int(val):
                return "min_glide_min must be an integer"
        else:
            return f"unknown schedule field {key!r}"
    return None


def create_app(cfg: Config, registry: Registry, verifier: Any, scheduler: Any, clock: Clock,
               light_registry: LightRegistry | None = None, lights: Any = None,
               sensors: SensorRegistry | None = None, motion: Any = None,
               sensor_publish: Callable[[str, dict], None] | None = None,
               feed: BridgeFeed | None = None) -> FastAPI:
    """``lights`` is the duck-typed LightController: command / resume / reapply.
    ``sensors`` defaults to the registry's own, which the units read.
    ``motion`` is the duck-typed MotionController: ids / state_json /
    update_settings. ``sensor_publish(sensor_id, changes)`` sends validated
    sensor settings to the sensor's Z2M set topic. ``feed`` is the Matter
    bridge's feed (wait / poke); every non-GET request pokes it."""
    if sensors is None:
        sensors = registry.sensors
    app = FastAPI()
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    if feed is not None:

        @app.middleware("http")
        async def _poke_feed(request: Request, call_next):
            # After the route has changed state, so the bridge sees the
            # change without waiting for an MQTT echo or the next tick. The
            # rebuild takes locks; keep it off the event loop.
            response = await call_next(request)
            if request.method != "GET":
                try:
                    await run_in_threadpool(feed.poke)
                except Exception:
                    # The change is made; the ticker retries within TICK_S.
                    logger.exception("bridge feed poke after %s %s failed",
                                     request.method, request.url.path)
            return response

    def _unit_or_404(unit_id: str) -> Unit:
        try:
            return registry.get(unit_id)
        except KeyError:
            raise _NotFound(unit_id) from None

    def _group_or_404(group_id: str) -> LightGroup:
        if light_registry is None or lights is None:
            raise _NotFound(group_id, "light group")
        try:
            return light_registry.get(group_id)
        except KeyError:
            raise _NotFound(group_id, "light group") from None

    @app.exception_handler(_NotFound)
    async def _not_found_handler(request: Request, exc: "_NotFound") -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": f"unknown {exc.kind} {exc.unit_id!r}"})

    # Content hash on the script URL so a phone never pairs a cached old
    # house.js with a newer page after a deploy.
    house_js_v = hashlib.sha256((_STATIC_DIR / "house.js").read_bytes()).hexdigest()[:12]

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request, "index.html", {"house_js_v": house_js_v})

    def _light_groups_json(now: datetime) -> list[dict]:
        # One broken group (say a corrupt stored override) must not take the
        # whole page down: log it and leave that group out.
        out = []
        for g in light_registry.groups if light_registry else []:
            try:
                out.append(light_group_json(g, now, cfg.timezone, cfg.location))
            except Exception:
                logger.exception("light group %s: cannot build state; omitted", g.id)
        return out

    @app.get("/api/house")
    async def api_house() -> dict:
        # Static floor plan for the dollhouse; empty when config has no house:.
        if cfg.house is None:
            return {"floors": [], "devices": [], "planned": []}
        return cfg.house.to_json()

    @app.get("/api/state")
    async def api_state() -> dict:
        now = clock.now()
        return {
            "now": now.isoformat(),
            "units": [unit_json(u, now, verifier.is_awaiting(u.id)) for u in registry.units],
            "light_groups": _light_groups_json(now),
            "sensors": [sensor_json(sensors.get(sid), now) for sid in sensors.ids],
            "motion_lights": _motion_lights_json(now),
            "matter_enabled": cfg.matter.enabled,
        }

    @app.get("/api/bridge/devices")
    def api_bridge_devices(after: int = 0, wait: int = 0) -> dict:
        """The Matter bridge's long-poll (spec 8.1). A sync def: FastAPI runs
        it in its threadpool, so a waiting poll never blocks the loop."""
        if not cfg.matter.enabled or feed is None:
            return _error(404, "the Matter bridge is not enabled (matter.enabled)")
        return feed.wait(after, max(0, min(WAIT_MAX_S, wait)))

    def _motion_lights_json(now: datetime) -> list[dict]:
        out = []
        for mid in motion.ids if motion is not None else []:
            try:
                out.append(motion.state_json(mid, now))
            except Exception:
                logger.exception("motion light %s: cannot build state; omitted", mid)
        return out

    @app.post("/api/motion/{motion_id}/settings")
    async def api_motion_settings(motion_id: str, request: Request) -> dict:
        if motion is None or motion_id not in motion.ids:
            raise _NotFound(motion_id, "motion light")
        body = await request.json()
        if not isinstance(body, dict):
            return _error(422, "settings body must be an object")
        try:
            source = ("matter" if request.headers.get("x-casatron-source") == "matter"
                      else "ui")
            motion.update_settings(motion_id, body, clock.now(), source=source)
        except (ValueError, ConfigError) as exc:
            return _error(422, str(exc))
        return {"ok": True}

    @app.post("/api/sensors/{sensor_id}/settings")
    async def api_sensor_settings(sensor_id: str, request: Request) -> dict:
        if sensor_publish is None or sensor_id not in sensors.ids:
            raise _NotFound(sensor_id, "sensor")
        body = await request.json()
        try:
            changes = validate_sensor_settings(body)
        except ValueError as exc:
            return _error(422, str(exc))
        sensor_publish(sensor_id, changes)
        return {"ok": True}

    @app.post("/api/units/{unit_id}/command")
    async def api_command(unit_id: str, request: Request) -> dict:
        # The page sends on every call, even a repeat (invariant 4); only the
        # bridge route below drops a command that changes nothing.
        unit = _unit_or_404(unit_id)
        body = await request.json()
        try:
            payload = validate_fields(unit, body, bridge=False)
        except CommandError as exc:
            return _error(422, str(exc))
        logger.info("command unit=%s payload=%s", unit_id, payload)
        verifier.send(unit, payload)
        return {"ok": True}

    def _execute_plan(unit: Unit, plan: CommandPlan, source: str) -> None:
        """Carry out ac_command's decision: at most one frame."""
        logger.info(
            "command unit=%s source=%s reason=%s payload=%s store=%s arm_off_min=%s clear=%s",
            unit.id, source, plan.reason, plan.payload, plan.store,
            plan.arm_off_timer_min, plan.clear,
        )
        if plan.payload is not None:
            verifier.send(unit, plan.payload)
        if plan.store:
            full = unit.full_state(plan.store)
            unit.set_desired_state({k: full[k] for k in DESIRED_FIELDS})
        if plan.arm_off_timer_min:
            scheduler.arm_off_timer(unit.id, plan.arm_off_timer_min,
                                    delay_s=OFF_TIMER_FOLLOWUP_DELAY_S)
        if plan.clear == "off_timer":
            unit.clear_off_timer()
        elif plan.clear == "wake_plan":
            unit.clear_wake_plan()

    @app.post("/api/bridge/units/{unit_id}/command")
    async def api_bridge_command(unit_id: str, request: Request) -> dict:
        """The only way the Matter bridge commands an AC (spec 8.2)."""
        if not cfg.matter.enabled:
            return _error(404, "the Matter bridge is not enabled (matter.enabled)")
        unit = _unit_or_404(unit_id)
        body = await request.json()
        try:
            fields = validate_fields(unit, body, bridge=True)
        except CommandError as exc:
            return _error(422, str(exc))
        plan = plan_command(unit, fields, awaiting=verifier.is_awaiting(unit_id),
                            now=clock.now())
        _execute_plan(unit, plan, "matter")
        return {"ok": True, "sent": plan.payload is not None, "reason": plan.reason}

    @app.post("/api/units/{unit_id}/schedule")
    async def api_schedule(unit_id: str, request: Request) -> dict:
        unit = _unit_or_404(unit_id)
        body = await request.json()
        if not isinstance(body, dict):
            return _error(422, "schedule body must be an object")
        try:
            unit.update_schedule(body)
        except (ValueError, ConfigError) as exc:
            return _error(422, str(exc))
        scheduler.reset_unit(unit_id)
        return {"ok": True}

    @app.post("/api/units/{unit_id}/off_timer")
    async def api_off_timer(unit_id: str, request: Request) -> dict:
        """Arm the AC's own off timer: "off in N minutes"."""
        unit = _unit_or_404(unit_id)
        body = await request.json()
        raw = body.get("minutes") if isinstance(body, dict) else None
        if not isinstance(raw, int) or isinstance(raw, bool):
            return _error(422, "minutes must be an integer")
        if not OFF_TIMER_MIN_MIN <= raw <= OFF_TIMER_MAX_MIN:
            return _error(
                422, f"minutes must be between {OFF_TIMER_MIN_MIN} and {OFF_TIMER_MAX_MIN}"
            )
        # The AC's timer floors to 10-minute steps, so round half up here and
        # report the effective time back.
        minutes = round_timer_min(raw)
        off_at = clock.now() + timedelta(minutes=minutes)

        mode = unit.state.get("mode")
        if mode is not None and mode != "off":
            logger.info(
                "off-timer unit=%s -> ARMING %d min (off at %s)",
                unit_id, minutes, off_at.isoformat(),
            )
            verifier.send(unit, {"mode": mode, "off_timer_min": minutes})
            return {"ok": True, "off_at": off_at.isoformat(), "minutes": minutes,
                    "pending_on": False}

        # The AC silently swallows a timer while it is off, so turn it on with
        # the schedule's own settings and let the scheduler send the timer on a
        # second frame a few seconds later. The temp gate is deliberately not
        # evaluated: a manual tap is not a schedule.
        sched = unit.effective_schedule()
        logger.info(
            "off-timer unit=%s -> ON then ARMING %d min in %ss (off at %s)",
            unit_id, minutes, OFF_TIMER_FOLLOWUP_DELAY_S, off_at.isoformat(),
        )
        verifier.send(unit, {"mode": sched.mode, "target_c": sched.setpoint_c, "fan": sched.fan})
        scheduler.arm_off_timer(unit_id, minutes, delay_s=OFF_TIMER_FOLLOWUP_DELAY_S)
        return {"ok": True, "off_at": off_at.isoformat(), "minutes": minutes,
                "pending_on": True}

    @app.delete("/api/units/{unit_id}/off_timer")
    async def api_cancel_off_timer(unit_id: str) -> dict:
        unit = _unit_or_404(unit_id)
        mode = unit.state.get("mode")
        if mode is not None and mode != "off":
            logger.info("off-timer unit=%s -> CANCELLED", unit_id)
            verifier.send(unit, {"mode": mode, "off_timer_min": 0})
        else:
            # An off unit holds no timer to cancel; a frame would only beep.
            logger.info("off-timer unit=%s -> CANCELLED (unit off, nothing sent)", unit_id)
            unit.clear_off_timer()
        return {"ok": True}

    @app.post("/api/units/{unit_id}/wake_plan")
    async def api_wake_plan(unit_id: str, request: Request) -> dict:
        """Arm the AC's own on and off timers together: "on at X, off at Y".

        One frame, sent now while the owner is awake, with the unit off: the
        AC then starts and stops itself and nothing is transmitted overnight.
        A running unit is turned off by the same frame -- the AC only holds
        an on timer while it is off.
        """
        unit = _unit_or_404(unit_id)
        body = await request.json()
        if not isinstance(body, dict):
            return _error(422, "wake plan body must be an object")
        # Start settings are the row's own; any left out keep what was last
        # armed (the schedule's settings before the first arm).
        last = unit.wake_plan_settings()
        mode = body.get("mode", last["mode"])
        fan = body.get("fan", last["fan"])
        try:
            on_t = parse_hhmm(body.get("on_time"), "on_time")
            off_t = parse_hhmm(body.get("off_time"), "off_time")
            if mode not in VALID_SCHEDULE_MODES:
                raise ValueError(f"mode must be one of {sorted(VALID_SCHEDULE_MODES)}")
            if fan not in VALID_FAN_MODES:
                raise ValueError(f"fan must be one of {sorted(VALID_FAN_MODES)}")
            raw_target = body.get("target_c", last["setpoint_c"])
            if isinstance(raw_target, bool) or not isinstance(raw_target, (int, float)):
                raise ValueError("target_c must be a number")
            target_c = validate_setpoint(raw_target, "target_c")
            now = clock.now()
            on_min, off_min = plan_minutes(on_t, off_t, now, cfg.timezone)
        except (ConfigError, ValueError) as exc:
            return _error(422, str(exc))

        turned_off = unit.state.get("mode") not in (None, "off")
        on_at = now + timedelta(minutes=on_min)
        off_at = now + timedelta(minutes=off_min)
        logger.info(
            "wake-plan unit=%s -> ARMING on in %d min (%s), off in %d min (%s), %s %s°C fan %s%s",
            unit_id, on_min, on_at.isoformat(), off_min, off_at.isoformat(),
            mode, target_c, fan, ", turning off now" if turned_off else "",
        )
        verifier.send(unit, {
            "mode": "off", "target_c": target_c, "fan": fan,
            "wake_mode": mode, "on_timer_min": on_min, "off_timer_min": off_min,
        })
        unit.set_wake_plan_settings({
            "on_time": on_t.strftime("%H:%M"), "off_time": off_t.strftime("%H:%M"),
            "mode": mode, "setpoint_c": target_c, "fan": fan,
        })
        return {"ok": True, "on_at": on_at.isoformat(), "off_at": off_at.isoformat(),
                "turned_off": turned_off}

    @app.post("/api/units/{unit_id}/on_timer")
    async def api_on_timer(unit_id: str, request: Request) -> dict:
        """The AC's own on timer by itself: "on in N minutes", optionally in
        `mode` (else the last running mode). One OFF frame carries it, so a
        running unit turns off now."""
        unit = _unit_or_404(unit_id)
        body = await request.json()
        if not isinstance(body, dict):
            return _error(422, "on timer body must be an object")
        extra = set(body) - {"minutes", "mode"}
        if extra:
            return _error(422, f"unknown fields {sorted(extra)}")
        if body.get("minutes") == 0:
            return _error(422, "minutes must be at least 10; DELETE cancels")
        fields = {"on_timer_min": body.get("minutes")}
        if "mode" in body:
            fields["mode"] = body["mode"]
        try:
            fields = validate_fields(unit, fields, bridge=True)
        except CommandError as exc:
            return _error(422, str(exc).replace("on_timer_min", "minutes"))
        now = clock.now()
        turned_off = unit.state.get("mode") not in (None, "off")
        plan = plan_command(unit, fields, awaiting=verifier.is_awaiting(unit_id), now=now)
        _execute_plan(unit, plan, "page")
        on_at = now + timedelta(minutes=fields["on_timer_min"])
        return {"ok": True, "on_at": on_at.isoformat(), "turned_off": turned_off}

    @app.delete("/api/units/{unit_id}/on_timer")
    async def api_cancel_on_timer(unit_id: str) -> dict:
        # An on timer is recorded as a wake plan, so it cancels like one.
        return await api_cancel_wake_plan(unit_id)

    @app.delete("/api/units/{unit_id}/wake_plan")
    async def api_cancel_wake_plan(unit_id: str) -> dict:
        unit = _unit_or_404(unit_id)
        now = clock.now()
        plan = unit.wake_plan(now)
        if plan is None:
            unit.clear_wake_plan()
            return {"ok": True}
        if not plan.started(now):
            # An OFF goes out as the extended frame with zero timers, which is
            # the AC's own cancel. One chime, and the owner just tapped.
            logger.info("wake-plan unit=%s -> CANCELLED before start", unit_id)
            verifier.send(unit, {"mode": "off"})
        else:
            # Already running on it: keep it running, drop the off timer.
            logger.info("wake-plan unit=%s -> CANCELLED while running", unit_id)
            verifier.send(unit, {"mode": unit.state.get("mode") or "off", "off_timer_min": 0})
        return {"ok": True}

    @app.post("/api/units/{unit_id}/suspend")
    async def api_suspend(unit_id: str, request: Request) -> dict:
        unit = _unit_or_404(unit_id)
        body = await request.json()
        if not isinstance(body, dict):
            return _error(422, "suspend body must be an object")
        raw_until = body.get("until")
        if not isinstance(raw_until, str):
            return _error(422, "until must be an ISO datetime string")
        try:
            until = datetime.fromisoformat(raw_until)
        except ValueError:
            return _error(422, f"invalid until datetime: {raw_until!r}")
        if until.tzinfo is None:
            until = until.replace(tzinfo=cfg.timezone)
        now = clock.now()
        if until <= now:
            return _error(422, "until must be strictly in the future")
        turn_off_now = bool(body.get("turn_off_now", True))
        unit.suspend_until(until)
        if turn_off_now:
            logger.info("suspend unit=%s until=%s turn_off_now=True", unit_id, until.isoformat())
            verifier.send(unit, {"mode": "off"})
        else:
            logger.info("suspend unit=%s until=%s turn_off_now=False", unit_id, until.isoformat())
        return {"ok": True}

    @app.delete("/api/units/{unit_id}/suspend")
    async def api_cancel_suspend(unit_id: str) -> dict:
        unit = _unit_or_404(unit_id)
        unit.cancel_suspension()
        return {"ok": True}

    # --- light groups ---------------------------------------------------

    @app.post("/api/lights/{group_id}/command")
    async def api_light_command(group_id: str, request: Request) -> dict:
        _group_or_404(group_id)
        body = await request.json()
        if not isinstance(body, dict) or len(body) != 1:
            return _error(422, "command body must be an object with exactly one of "
                               "position, delta, state")
        (key, val), = body.items()
        if key == "position":
            if not _is_num(val) or not 0 <= val <= 1:
                return _error(422, "position must be a number from 0 to 1")
            val = float(val)
        elif key == "delta":
            if not _is_int(val) or val not in (1, -1):
                return _error(422, "delta must be 1 or -1")
        elif key == "state":
            if val not in ("on", "off"):
                return _error(422, "state must be 'on' or 'off'")
        else:
            return _error(422, "command must be one of position, delta, state")
        logger.info("light command group=%s %s=%s", group_id, key, val)
        try:
            lights.command(group_id, clock.now(), **{key: val})
        except ValueError as exc:
            return _error(422, str(exc))
        return {"ok": True}

    @app.post("/api/lights/{group_id}/set")
    async def api_light_set(group_id: str, request: Request) -> dict:
        g = _group_or_404(group_id)
        body = await request.json()
        if not isinstance(body, dict):
            return _error(422, "set body must be an object")
        extra = set(body) - SET_FIELDS
        if extra:
            return _error(422, f"unknown fields {sorted(extra)}")
        names = None
        if "lights" in body:
            names = body["lights"]
            if (not isinstance(names, list) or not names
                    or not all(isinstance(n, str) for n in names)):
                return _error(422, "lights must be a non-empty list of names")
            unknown = [n for n in names if n not in g.cfg.lights]
            if unknown:
                return _error(422, f"unknown lights {unknown}")
            names = tuple(names)
        state = body.get("state")
        if "state" in body and state not in ("on", "off"):
            return _error(422, "state must be 'on' or 'off'")
        bri = body.get("brightness_pct")
        if "brightness_pct" in body and (not _is_int(bri) or not 1 <= bri <= 100):
            return _error(422, "brightness_pct must be an integer from 1 to 100")
        color = None
        color_name = None
        if "color" in body:
            c = body["color"]
            if not isinstance(c, dict):
                return _error(422, "color must be an object")
            if set(c) - {"hex", "kelvin", "name"}:
                return _error(422, "color accepts only hex, kelvin and name")
            if ("hex" in c) == ("kelvin" in c):
                return _error(422, "color needs exactly one of hex or kelvin")
            if "name" in c:
                color_name = c["name"]
                if not isinstance(color_name, str) or not 1 <= len(color_name) <= 24:
                    return _error(422, "color name must be a string of 1 to 24 characters")
            if "hex" in c:
                if not isinstance(c["hex"], str):
                    return _error(422, "hex must be a string like #rrggbb")
                try:
                    color = Color.from_hex(c["hex"])
                except ValueError as exc:
                    return _error(422, str(exc))
            else:
                if not _is_int(c["kelvin"]) or not 1000 <= c["kelvin"] <= 10000:
                    return _error(422, "kelvin must be an integer from 1000 to 10000")
                try:
                    color = Color(kelvin=c["kelvin"])
                except ValueError as exc:
                    return _error(422, str(exc))
        extras: dict[str, Any] = {}
        if "effect" in body:
            eff = body["effect"]
            if not isinstance(eff, str) or (eff != "none" and eff not in patterns_mod.HUE_EFFECTS):
                return _error(422, "effect must be 'none' or one of "
                                   + ", ".join(patterns_mod.HUE_EFFECTS))
            extras["effect"] = eff
        if "gradient" in body:
            gr = body["gradient"]
            if (not isinstance(gr, list)
                    or not 2 <= len(gr) <= patterns_mod.GRADIENT_MAX):
                return _error(422, f"gradient must be a list of 2 to "
                                   f"{patterns_mod.GRADIENT_MAX} hex colours")
            try:
                extras["gradient"] = tuple(Color.from_hex(h) for h in gr)
            except ValueError as exc:
                return _error(422, str(exc))
        if "transition_s" in body:
            ts = body["transition_s"]
            if not _is_num(ts) or not 0 <= ts <= 300:
                return _error(422, "transition_s must be a number from 0 to 300")
            extras["transition_s"] = ts
        settings: dict[str, Any] = {}
        for key in SETTING_FIELDS:
            if key not in body:
                continue
            v = body[key]
            msg = _check_setting(key, v)
            if msg:
                return _error(422, msg)
            settings[key] = v
        if (state is None and color is None and bri is None and not settings
                and "effect" not in extras and "gradient" not in extras):
            return _error(422, "one of state, color, brightness_pct, effect, gradient "
                               "or a lamp setting is required")
        if state == "off" and (color is not None or bri is not None
                               or "effect" in extras or "gradient" in extras):
            return _error(422, "state off cannot be combined with color, brightness_pct, "
                               "effect or gradient")
        if "effect" in extras and (color is not None or "gradient" in extras):
            return _error(422, "effect cannot be combined with color or gradient")
        if "gradient" in extras and color is not None:
            return _error(422, "gradient cannot be combined with color")
        if extras.get("effect") == "none" and bri is not None:
            return _error(422, "effect none cannot be combined with brightness_pct")
        if settings:
            extras["settings"] = settings
        if request.headers.get("x-casatron-source") == "matter":
            extras["source"] = "matter"
        logger.info("light set group=%s lights=%s state=%s color=%s brightness_pct=%s %s",
                    group_id, names, state, color, bri, extras)
        try:
            lights.set_lights(group_id, clock.now(), lights=names, state=state,
                              color=color, brightness_pct=bri, color_name=color_name,
                              **extras)
        except (ValueError, KeyError) as exc:
            return _error(422, str(exc))
        return {"ok": True}

    @app.post("/api/lights/{group_id}/pattern")
    async def api_light_pattern_start(group_id: str, request: Request) -> dict:
        group = _group_or_404(group_id)
        body = await request.json()
        pid = body.get("id") if isinstance(body, dict) else None
        if not isinstance(pid, str):
            return _error(422, "pattern body must be {\"id\": <pattern id>}")
        try:
            patterns_mod.get(pid)
        except KeyError:
            return _error(422, f"unknown pattern {pid!r}")
        if not group.cfg.lights:
            return _error(422, f"group {group_id} lists no lights; patterns need lights:")
        logger.info("light pattern start group=%s id=%s", group_id, pid)
        try:
            lights.start_pattern(group_id, pid, clock.now())
        except (ValueError, KeyError) as exc:
            return _error(422, str(exc))
        return {"ok": True}

    @app.post("/api/lights/{group_id}/pattern/brightness")
    async def api_light_pattern_brightness(group_id: str, request: Request) -> dict:
        _group_or_404(group_id)
        body = await request.json()
        pct = body.get("brightness_pct") if isinstance(body, dict) else None
        if not _is_int(pct) or not 1 <= pct <= 100:
            return _error(422, "brightness_pct must be an integer from 1 to 100")
        logger.info("light pattern brightness group=%s pct=%s", group_id, pct)
        lights.set_pattern_brightness(group_id, pct, clock.now())
        return {"ok": True}

    @app.delete("/api/lights/{group_id}/pattern")
    async def api_light_pattern_stop(group_id: str) -> dict:
        _group_or_404(group_id)
        logger.info("light pattern stop group=%s", group_id)
        lights.stop_pattern(group_id, clock.now())
        return {"ok": True}

    @app.post("/api/lights/{group_id}/resume")
    async def api_light_resume(group_id: str) -> dict:
        _group_or_404(group_id)
        lights.resume(group_id, clock.now())
        return {"ok": True}

    @app.post("/api/lights/{group_id}/schedule")
    async def api_light_schedule(group_id: str, request: Request) -> dict:
        group = _group_or_404(group_id)
        body = await request.json()
        problem = _check_schedule_body(body)
        if problem:
            return _error(422, problem)
        try:
            group.update_schedule(body)
        except ConfigError as exc:
            return _error(422, str(exc))
        lights.reapply(group_id, clock.now())
        return {"ok": True}

    @app.post("/api/lights/{group_id}/ladder")
    async def api_light_ladder(group_id: str, request: Request) -> dict:
        group = _group_or_404(group_id)
        body = await request.json()
        problem = _check_ladder_body(body)
        if problem:
            return _error(422, problem)
        try:
            group.update_ladder(body)
        except ConfigError as exc:
            return _error(422, str(exc))
        lights.reapply(group_id, clock.now())
        return {"ok": True}

    @app.post("/api/lights/{group_id}/suspend")
    async def api_light_suspend(group_id: str, request: Request) -> dict:
        group = _group_or_404(group_id)
        body = await request.json()
        if not isinstance(body, dict):
            return _error(422, "suspend body must be an object")
        raw_until = body.get("until")
        if not isinstance(raw_until, str):
            return _error(422, "until must be an ISO datetime string")
        try:
            until = datetime.fromisoformat(raw_until)
        except ValueError:
            return _error(422, f"invalid until datetime: {raw_until!r}")
        if until.tzinfo is None:
            until = until.replace(tzinfo=cfg.timezone)
        turn_off_now = body.get("turn_off_now", False)
        if not isinstance(turn_off_now, bool):
            return _error(422, "turn_off_now must be a boolean")
        now = clock.now()
        if until <= now:
            return _error(422, "until must be strictly in the future")
        group.suspend_until(until)
        logger.info("suspend group=%s until=%s turn_off_now=%s",
                    group_id, until.isoformat(), turn_off_now)
        if turn_off_now:
            lights.command(group_id, now, state="off")
        return {"ok": True}

    @app.delete("/api/lights/{group_id}/suspend")
    async def api_light_cancel_suspend(group_id: str) -> dict:
        _group_or_404(group_id).cancel_suspension()
        return {"ok": True}

    return app


class _NotFound(Exception):
    def __init__(self, unit_id: str, kind: str = "unit") -> None:
        self.unit_id = unit_id
        self.kind = kind


def _error(status_code: int, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"detail": detail})

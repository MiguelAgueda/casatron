"""Local preview of the Casatron web UI with pretend devices.

Serves the real web app (create_app) on top of an in-memory store, with stub
collaborators in place of MQTT: nothing here can reach the Pi, the AC or the
lights. Every request that could change something (any non-GET) is printed as
a `COMMAND ...` line, so "no command without a tap" can be checked by
watching stdout.

    python tools/preview_ui.py --scenario evening      # 127.0.0.1:8099
    python tools/preview_ui.py --scenario off --host 0.0.0.0   # phone on LAN

Scenarios: evening, off, offline, paused, nohouse, colors (by hand: floor lamp
magenta, play right off), pattern (Aurora playing).
"""
from __future__ import annotations

import argparse
import colorsys
import dataclasses
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import uvicorn
from fastapi import Request
from fastapi.responses import FileResponse

from casatron.config import load_config
from casatron.ladder import on_payload
from casatron.light_controller import LightController
from casatron.lights import LightRegistry
from casatron.registry import Registry, TempReading
from casatron.store import Store
from casatron.web import create_app

HERE = Path(__file__).parent
TZ = ZoneInfo("America/New_York")  # config.example.yaml's timezone
SCENARIOS = ("evening", "off", "offline", "paused", "nohouse", "colors", "pattern")


class FixedClock:
    def __init__(self, at: datetime) -> None:
        self._now = at.astimezone(timezone.utc)

    def now(self) -> datetime:
        return self._now

    def sleep(self, seconds: float) -> None:
        pass


class PretendVerifier:
    """Applies a sent command to the unit's confirmed state 300 ms later."""

    def __init__(self, clock) -> None:
        self._awaiting: set[str] = set()
        self._clock = clock

    def send(self, unit, payload: dict) -> None:
        self._awaiting.add(unit.id)
        # Record the AC's timers the way Verifier.send does, so the timer
        # rows render their armed states.
        now = self._clock.now()
        if payload.get("on_timer_min"):
            unit.set_wake_plan(now + timedelta(minutes=payload["on_timer_min"]),
                               now + timedelta(minutes=payload["off_timer_min"]))
        elif payload.get("mode") == "off" or "off_timer_min" in payload:
            unit.clear_wake_plan()

        def confirm() -> None:
            # ESPHome reports the "auto" command back as "heat_cool"; echo it
            # the way the real casita does.
            state = {k: v for k, v in payload.items() if k in ("mode", "target_c", "fan", "swing")}
            if state.get("mode") == "auto":
                state["mode"] = "heat_cool"
            unit.state.update(state)
            self._awaiting.discard(unit.id)

        threading.Timer(0.3, confirm).start()

    def is_awaiting(self, unit_id: str) -> bool:
        return unit_id in self._awaiting


class PretendScheduler:
    def __init__(self, registry: Registry, clock: FixedClock) -> None:
        self._registry, self._clock = registry, clock

    def reset_unit(self, unit_id: str) -> None:
        pass

    def arm_off_timer(self, unit_id: str, minutes: int, delay_s: float) -> None:
        self._registry.get(unit_id).set_off_timer(self._clock.now() + timedelta(minutes=minutes))


def hex_color(hex_: str) -> dict:
    """A Z2M-style reported color for #rrggbb (hue/saturation, as Hue reports)."""
    r, g, b = (int(hex_[i:i + 2], 16) / 255 for i in (1, 3, 5))
    h, s, _ = colorsys.rgb_to_hsv(r, g, b)
    return {"hue": round(h * 360), "saturation": round(s * 100)}


def light_publisher(lreg: LightRegistry):
    """Stands in for Zigbee2MQTT: what is "sent" is immediately "reported"."""
    def publish(group, payload: dict, lights=None) -> None:
        g = lreg.get(group.id)
        on = payload.get("state") == "ON"
        for n in (lights if lights is not None else g.cfg.lights):
            st = g.light_state.setdefault(n, {})
            st["state"] = "ON" if on else "OFF"
            if "brightness" in payload:
                st["brightness"] = payload["brightness"]
            if "color_temp" in payload:
                st.update(color_mode="color_temp", color_temp=payload["color_temp"])
            if "color" in payload:
                st.update(color_mode="hs", color=hex_color(payload["color"]["hex"]))
        if g.cfg.lights:
            g.reported_on = any(g.light_state[n].get("state") == "ON" for n in g.cfg.lights)
        else:
            g.reported_on = on
        if "brightness" in payload:
            g.reported_brightness = payload["brightness"]
        if "color_temp" in payload:
            g.reported_color_temp = payload["color_temp"]
    return publish


def build(scenario: str):
    cfg = load_config(HERE.parent / "config.example.yaml")
    cfg = dataclasses.replace(cfg, db_path=":memory:")
    if scenario == "nohouse":
        cfg = dataclasses.replace(cfg, house=None)
    hour, minute = (14, 15) if scenario == "off" else (19, 42)
    clock = FixedClock(datetime(2026, 11, 6, hour, minute, tzinfo=TZ))
    now = clock.now()
    store = Store(":memory:")
    registry = Registry(cfg, store)
    lreg = LightRegistry(cfg, store)
    lights = LightController(lreg, light_publisher(lreg), clock, cfg.timezone, cfg.location)

    on = scenario != "off"

    def report(g, name: str, state: str, brightness: int | None = None,
               color_temp: int | None = None, hex_: str | None = None) -> None:
        """Seed one light's Z2M report, and tell the controller it is on/off."""
        st: dict = {"state": state}
        if brightness is not None:
            st["brightness"] = brightness
        if color_temp is not None:
            st.update(color_mode="color_temp", color_temp=color_temp)
        if hex_ is not None:
            st.update(color_mode="hs", color=hex_color(hex_))
        g.light_state[name] = st
        lights.on_light_state(g.id, name, state == "ON", now)

    for u in registry.units:
        u.available = scenario != "offline"
        u.last_seen = datetime(2026, 11, 6, 19, 31, tzinfo=TZ).astimezone(timezone.utc)
        u.temp = TempReading(value_c=25.78 if on else 26.17, at=now - timedelta(minutes=1))
        if u.temp_source() not in ("node", "none"):   # a Zigbee sensor reads the room
            registry.sensors.on_state(u.temp_source(), {"temperature": u.temp.value_c},
                                      now - timedelta(minutes=1), retained=False)
        u.state = ({"mode": "cool", "target_c": 22.2, "fan": "auto", "swing": "off"} if on
                   else {"mode": "off", "target_c": 22.2, "fan": "auto", "swing": "off"})
    for g in lreg.groups:
        g.device_online = {n: True for n in g.cfg.lights}
        g.remote_online, g.remote_battery = True, 87
        if scenario == "offline" and "floor_lamp" in g.device_online:
            g.device_online["floor_lamp"] = False
        if on:
            ladder = g.effective_ladder()
            pos = 5 / 9
            p = on_payload(ladder, pos, 0)
            g.reported_on, g.reported_brightness, g.reported_color_temp = True, p["brightness"], p["color_temp"]
            g.set_runtime(mode="schedule", last_on=True, last_position=pos)
            for n in g.cfg.lights:
                report(g, n, "ON", p["brightness"], color_temp=p["color_temp"])
        else:
            g.reported_on = False
            g.set_runtime(mode="schedule", last_on=False)
            for n in g.cfg.lights:
                report(g, n, "OFF")
        since = now - timedelta(minutes=12)
        if scenario == "colors" and g.cfg.lights:
            # by hand from the app: floor lamp magenta, play right switched off
            if "floor_lamp" in g.cfg.lights:
                report(g, "floor_lamp", "ON", 170, hex_="#e040fb")
                g.color_names["floor_lamp"] = "Magenta"
            if "play_right" in g.cfg.lights:
                report(g, "play_right", "OFF")
            g.set_runtime(mode="manual", manual_since=since, manual_source="ui")
        if scenario == "pattern" and g.cfg.lights:
            # Aurora playing (frames are not sent here: nothing ticks the controller)
            for n, hex_, bri in zip(g.cfg.lights, ("#1ee0a0", "#6a5cf0", "#a040d8"), (190, 150, 170)):
                report(g, n, "ON", bri, hex_=hex_)
            g.set_runtime(mode="manual", manual_since=since, manual_source="pattern",
                          pattern="aurora", pattern_started_at=since)
    if scenario == "paused":
        for u in registry.units:
            u.suspend_until(now + timedelta(hours=24))
        for g in lreg.groups:
            g.suspend_until(now + timedelta(hours=24))

    app = create_app(cfg, registry, PretendVerifier(clock), PretendScheduler(registry, clock), clock,
                     light_registry=lreg, lights=lights)

    @app.middleware("http")
    async def log_commands(request: Request, call_next):
        if request.method != "GET":
            body = (await request.body()).decode(errors="replace")
            print(f"COMMAND {request.method} {request.url.path} {body}", flush=True)
        return await call_next(request)

    @app.get("/dev/house")
    async def dev_house():
        return FileResponse(HERE / "house_fixture.html")

    return app


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--scenario", choices=SCENARIOS, default="evening")
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    uvicorn.run(build(args.scenario), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()

"""The AC command planner: validates a command body and decides whether it
becomes an IR frame (spec 8.2).

Every bedroom AC frame chimes, so this is where a Matter command that would
change nothing is dropped. The decision is pure: plan_command reads the unit
and returns a CommandPlan; web.py carries it out (verifier.send, the desired
state, the scheduler's follow-up, the record clears). This module imports
neither casatron.verify nor casatron.scheduler.

Rules, in order (plan_command):

1. Resolve the mode: `mode`, else `power: "on"` -> the last active mode, else
   the mirror's mode, else the desired mode. While a frame is awaiting
   confirmation, its mode stands in for the mirror's.
2. Timers. An on timer is one OFF frame carrying it (and an off timer given
   with it). An off timer arms on a running unit, or turns an off unit on and
   leaves the timer to the scheduler's follow-up frame. 0 cancels either.
3. A unit that is off and stays off, with no timer: store, do not send. A
   frame to an off unit is an OFF frame with zero timers, the AC's own
   "cancel timers", so a setting change would silently cancel an on timer.
4. Nothing differs from the mirror, nothing is awaiting, and the unit is not
   unconfirmed: no change, do not send.
5. Otherwise send once.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from casatron.config import (
    DESIRED_FIELDS,
    EXTRA_FIELDS,
    FAN_SPECIAL_FIELDS,
    OFF_TIMER_MAX_MIN,
    OFF_TIMER_MIN_MIN,
    SETPOINT_MAX_C,
    SETPOINT_MIN_C,
    VALID_COMMAND_FAN_MODES,
    VALID_COMMAND_MODES,
    VALID_SWING_MODES,
    round_timer_min,
    whole_c,
)
from casatron.registry import Unit

TIMER_FIELDS = ("on_timer_min", "off_timer_min")
# Fields only the bridge may send; the page has its own timer routes and
# always names the mode.
BRIDGE_ONLY_FIELDS = ("power",) + TIMER_FIELDS
_FIELDS = ("mode", "target_c", "fan", "swing") + EXTRA_FIELDS + ("clean_toggle",)

# The feature a field needs (fan "turbo" needs "turbo"; see AC_FEATURES).
_FEATURE_OF = {**{f: f for f in EXTRA_FIELDS}, "clean_toggle": "clean",
               "on_timer_min": "on_timer", "off_timer_min": "off_timer"}

TURBO_NEEDS_EXTRAS = "turbo needs the casita firmware that reports extras; reflash first"

# ESPHome's MQTT climate reports the "auto" command back as "heat_cool".
_REPORTED_MODES = {"heat_cool": "auto"}


class CommandError(ValueError):
    """A command body the AC cannot take; the route answers 422."""


@dataclass(frozen=True)
class CommandPlan:
    reason: str                          # "sent" | "stored" | "no change"
    payload: dict | None = None          # for verifier.send; None: nothing goes out
    store: dict | None = None            # merged into the desired state instead
    arm_off_timer_min: int | None = None  # scheduler follow-up after the ON frame
    clear: str | None = None             # "off_timer" | "wake_plan" | None


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _timer(name: str, raw) -> int:
    if not isinstance(raw, int) or isinstance(raw, bool):
        raise CommandError(f"{name} must be an integer")
    if raw == 0:
        return 0
    if not OFF_TIMER_MIN_MIN <= raw <= OFF_TIMER_MAX_MIN:
        raise CommandError(
            f"{name} must be 0 (cancel) or between {OFF_TIMER_MIN_MIN} and {OFF_TIMER_MAX_MIN}")
    return round_timer_min(raw)


def validate_fields(unit: Unit, body: dict, *, bridge: bool) -> dict:
    """Check and normalise a command body; raises CommandError.

    target_c becomes whole °C (half up, like the firmware); timers round half
    up to the AC's 10-minute step, 10..1440, 0 cancels. The page
    (bridge=False) may not send power or the timers. A field whose feature
    the unit lacks is refused, and fan "turbo" until the node reports extras.
    A FanSpecial flag set true sets the other two false.
    """
    if not isinstance(body, dict) or not body:
        raise CommandError("command body must be a non-empty object")
    if not bridge:
        if "off_timer_min" in body:
            raise CommandError("use POST /api/units/{id}/off_timer")
        if "on_timer_min" in body or "wake_mode" in body:
            raise CommandError("use POST /api/units/{id}/on_timer or /wake_plan")
        if "power" in body:
            raise CommandError("power is for the bridge; send mode")
    allowed = _FIELDS + (BRIDGE_ONLY_FIELDS if bridge else ())
    unknown = sorted(set(body) - set(allowed))
    if unknown:
        raise CommandError(f"unknown fields {unknown}")

    out: dict = {}
    for name, value in body.items():
        feature = _FEATURE_OF.get(name)
        if feature is not None and not unit.has_feature(feature):
            raise CommandError(f"{name}: unit {unit.id!r} does not have the {feature} feature")
        if name == "mode":
            if value not in VALID_COMMAND_MODES:
                raise CommandError(f"mode must be one of {sorted(VALID_COMMAND_MODES)}")
        elif name == "power":
            if value != "on":
                raise CommandError('power must be "on" (send mode "off" to turn off)')
        elif name == "target_c":
            if not _is_num(value) or not SETPOINT_MIN_C <= value <= SETPOINT_MAX_C:
                raise CommandError(
                    f"target_c must be a number between {SETPOINT_MIN_C} and {SETPOINT_MAX_C}")
            value = whole_c(value)
        elif name == "fan":
            if value not in VALID_COMMAND_FAN_MODES:
                raise CommandError(f"fan must be one of {sorted(VALID_COMMAND_FAN_MODES)}")
            if value == "turbo":
                if not unit.has_feature("turbo"):
                    raise CommandError(f"fan: unit {unit.id!r} does not have the turbo feature")
                if not unit.extras_seen:
                    raise CommandError(TURBO_NEEDS_EXTRAS)
        elif name == "swing":
            if value not in VALID_SWING_MODES:
                raise CommandError(f"swing must be one of {sorted(VALID_SWING_MODES)}")
        elif name in EXTRA_FIELDS:
            if not isinstance(value, bool):
                raise CommandError(f"{name} must be true or false")
        elif name == "clean_toggle":
            if value is not True:
                raise CommandError("clean_toggle must be true (it toggles the clean function)")
        else:  # a timer
            value = _timer(name, value)
        out[name] = value

    specials_on = [f for f in FAN_SPECIAL_FIELDS if out.get(f) is True]
    if len(specials_on) > 1:
        raise CommandError(f"only one of {', '.join(FAN_SPECIAL_FIELDS)} can be on")
    if specials_on:
        # One field on the wire: turning one on turns the others off.
        out.update({f: False for f in FAN_SPECIAL_FIELDS if f != specials_on[0]})

    on_min, off_min = out.get("on_timer_min"), out.get("off_timer_min")
    if on_min and off_min and off_min <= on_min:
        raise CommandError("off_timer_min must be later than on_timer_min "
                           "(both count from now)")
    return out


def _command_mode(mode: str | None) -> str | None:
    return _REPORTED_MODES.get(mode, mode)


def _mirror(unit: Unit) -> dict:
    """The node-confirmed state in command terms (auto, not heat_cool)."""
    state = dict(unit.state)
    if "mode" in state:
        state["mode"] = _command_mode(state["mode"])
    return state


def _same(field: str, a, b) -> bool:
    if field == "target_c":
        try:
            return whole_c(a) == whole_c(b)
        except (TypeError, ValueError):
            return False
    return a == b


def _matches_mirror(unit: Unit, full: dict, mirror: dict) -> bool:
    """Every DESIRED_FIELDS entry equals the mirror. A field the node never
    reported (old firmware, no extras topic) compares against the desired
    record; one in neither is a change."""
    desired = unit.desired_state()
    for field in DESIRED_FIELDS:
        if mirror.get(field) is not None:
            ref = mirror[field]
        elif field in desired:
            ref = desired[field]
        else:
            return False
        if not _same(field, full[field], ref):
            return False
    return True


def plan_command(unit: Unit, fields: dict, *, awaiting: bool, now: datetime) -> CommandPlan:
    """Decide what a validated bridge command does (spec 8.2; module docstring)."""
    mirror = _mirror(unit)
    mirror_mode = mirror.get("mode")
    if awaiting and unit.last_commanded and unit.last_commanded.get("mode"):
        # A frame is in flight and the mirror has not caught up: the unit is
        # going where that frame sends it. Otherwise a setpoint just after an
        # ON would be "stored" (still off), and one just after an OFF would
        # carry the stale running mode and turn the unit back on.
        mirror_mode = _command_mode(unit.last_commanded["mode"])
    running = mirror_mode not in (None, "off")

    # 1. Resolve the mode.
    if "mode" in fields:
        mode = fields["mode"]
    elif fields.get("power") == "on":
        mode = _command_mode(unit.last_active_mode())
    elif mirror_mode is not None:
        mode = mirror_mode
    else:
        mode = _command_mode(unit.full_state({})["mode"])

    rest = {k: v for k, v in fields.items()
            if k not in ("power", "mode") and k not in TIMER_FIELDS}
    on_min, off_min = fields.get("on_timer_min"), fields.get("off_timer_min")

    def send(partial: dict, **extra) -> CommandPlan:
        return CommandPlan(reason="sent", payload=unit.full_state(partial), **extra)

    # 2. Timers.
    if on_min:
        # The AC holds an on timer only while off: one OFF frame carries it,
        # turning a running unit off, and it starts later in the wake mode.
        wake = mode if mode != "off" else _command_mode(unit.last_active_mode())
        partial = {"mode": "off", "wake_mode": wake, "on_timer_min": on_min, **rest}
        if off_min:
            partial["off_timer_min"] = off_min
        return send(partial)
    if off_min and fields.get("mode") != "off":
        if running:
            return send({"mode": mode, "off_timer_min": off_min, **rest})
        # The AC swallows a timer while off: turn it on, and the scheduler
        # sends the timer on a second frame once it is running.
        on_mode = mode if mode != "off" else _command_mode(unit.last_active_mode())
        return send({"mode": on_mode, **rest}, arm_off_timer_min=off_min)
    # An off timer given with an explicit "off" is moot: the OFF frame wins.

    clear = None
    if off_min == 0:
        if running and mode != "off":
            return send({"mode": mode, "off_timer_min": 0, **rest})
        if not running:
            clear = "off_timer"  # an off unit holds no off timer: drop the record
    if on_min == 0:
        plan = unit.wake_plan(now)
        if plan is not None and not plan.started(now) and not running and mode == "off":
            return send({"mode": "off", **rest})  # OFF with zero timers: the AC's cancel
        if (plan is None or not plan.started(now)) and clear is None:
            # Nothing armed, or a stale record on a running unit (any ON
            # before the start replaced the AC's timers). A started plan has
            # nothing left to cancel and is kept for its "Off at".
            clear = "wake_plan"

    timer_only = not rest and "mode" not in fields and "power" not in fields
    if timer_only and any(f in fields for f in TIMER_FIELDS):
        return CommandPlan(reason="stored", clear=clear) if clear else CommandPlan("no change")

    # 3. Off and staying off, no timer: store, do not send.
    one_shot = "clean_toggle" in rest  # a one-shot action is never "stored"
    if not running and mode == "off" and not one_shot:
        store = {"mode": "off", **rest} if "mode" in fields else rest
        return CommandPlan(reason="stored", store=store or None, clear=clear)

    # 4. No change.
    partial = {"mode": mode, **rest}
    full = unit.full_state(partial)
    if (not one_shot and not unit.unconfirmed and not awaiting
            and _matches_mirror(unit, full, mirror)):
        if clear:
            return CommandPlan(reason="stored", clear=clear)
        return CommandPlan(reason="no change")

    # 5. Send once.
    return CommandPlan(reason="sent", payload=full, clear=clear)

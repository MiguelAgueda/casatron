// The stairs strip (spec 6.2): the "Stairs" light, built and wired like any
// light (Task 14's light module), plus the "Stairs motion" On/Off Plug-in Unit
// that stands for Casatron's `auto` mode: a child of the light (composed) or
// its own bridged node next to it (flat).
//
// | Casatron mode | "Stairs motion" | "Stairs" light                   |
// | auto          | on              | on while lit by motion, else off |
// | on            | off             | on                               |
// | off           | off             | off                              |
//
// Loop safety (spec 9): `applyStairs` only calls `endpoint.set()` (through
// `applyLight`) and has no router. `wireStairs` reaches `router.stairs` only
// from remote-actor listeners; the light's off gate applies here too.
import type { Endpoint } from "@matter/main";
import { stairsAttrs } from "../convert.ts";
import type { IntentRouter, StairsView } from "../intents.ts";
import type { EndpointSpec } from "../layout.ts";
import type { Look, MotionLightDevice } from "../types.ts";
import { applyOnOffChild, buildOnOffChild, wireOnOffChild } from "./common.ts";
import { applyLight, buildLight, buildLightPart, stopCount, viewOf, wireLightWith, type LightSink, type LightState } from "./light.ts";

/** TagList number of the motion switch (the light's own parts use 1..14). */
const MOTION_TAG = 15;

// -- the state the light shows -----------------------------------------------------------

/** The look the strip shows: the shown look while lit, else the lock look
 *  (what a controller's level or colour edits, spec 6.2). */
const lookOf = (d: MotionLightDevice): Look | null => (d.lit && d.shown !== null ? d.shown : d.lock_look);

/** The stairs as a `LightState`, for `applyLight`. */
function lightState(d: MotionLightDevice, on: boolean): LightState {
  const s: LightState = {
    online: d.online,
    on,
    brightness_pct: null,
    hex: null,
    kelvin: null,
    effect: "none",
    effects: d.effects,
    gradient: null,
    power_on_behavior: d.strip.power_on_behavior,
    power_on_brightness_pct: null,
    power_on_kelvin: null,
    effect_speed: d.strip.effect_speed,
    effect_color: d.strip.effect_color,
    gradient_style: d.strip.gradient_style,
    gradient_scale: d.strip.gradient_scale,
    gradient_offset: d.strip.gradient_offset,
    mired_min: d.mired_min,
    mired_max: d.mired_max,
  };
  const look = lookOf(d);
  if (look === null) return s;
  if (typeof look.brightness_pct === "number") s.brightness_pct = look.brightness_pct;
  // Look JSON (config.py Look.to_json): white `kelvin`, color `color`, effect `effect`, gradient `colors`.
  switch (look.kind) {
    case "white":
      if (typeof look.kelvin === "number") s.kelvin = look.kelvin;
      break;
    case "color":
    case "colour":
      s.hex = look.color ?? look.hex ?? null;
      break;
    case "effect":
      s.effect = look.effect ?? "none";
      break;
    case "gradient": {
      const colors = look.colors ?? [];
      s.gradient = colors.length > 0 ? colors : null;
      s.hex = colors[0] ?? null;
      break;
    }
  }
  return s;
}

// -- build ---------------------------------------------------------------------------------

/** "Stairs motion": an On/Off child of the light, or its own bridged node (flat). */
function buildMotionSwitch(spec: EndpointSpec, d: MotionLightDevice, flat: boolean): Endpoint {
  // Composed, the part's label is "motion"; flat, it is already "Stairs motion".
  const label = flat ? spec.label : `${d.name} ${spec.label}`;
  return buildOnOffChild(spec, { tag: MOTION_TAG, label, online: d.online, on: stairsAttrs(d.mode, d.lit).switchOn, flat });
}

/** The endpoint for a stairs spec: the "Stairs" light (with gradient stops when
 *  the strip is gradient-capable) and its "Stairs motion" child (composed), or
 *  one part on its own (flat layout). */
export function buildStairs(spec: EndpointSpec, d: MotionLightDevice): Endpoint {
  if (spec.kind === "stairs_motion") return buildMotionSwitch(spec, d, true);
  const ep = buildLight(spec, d);
  if (spec.kind === "stairs_light") {
    for (const c of spec.children) if (c.kind === "stairs_motion") ep.parts.add(buildMotionSwitch(c, d, false));
  }
  return ep;
}

/** One part of the stairs light (the motion switch, a stop or a setting)
 *  inside it, for a part added to a strip already in place. */
export function buildStairsPart(spec: EndpointSpec, d: MotionLightDevice): Endpoint {
  return spec.kind === "stairs_motion" ? buildMotionSwitch(spec, d, false) : buildLightPart(spec, d);
}

/** What the stairs light shows, for the router: the look shown, and the lock
 *  look a controller's edit starts from. `level` is the light's CurrentLevel. */
export function stairsView(d: MotionLightDevice, level: number | null): StairsView {
  return { ...viewOf(lightState(d, true), { lightName: null, stops: stopCount(d), level }), lockLook: d.lock_look ?? {} };
}

// -- apply (feed → attributes; local set() only) ----------------------------------------------

const applyMotionSwitch = (ep: Endpoint, spec: EndpointSpec, d: MotionLightDevice, flat: boolean): Promise<void> =>
  applyOnOffChild(ep, spec, d.online, stairsAttrs(d.mode, d.lit).switchOn, flat);

/** Show a stairs snapshot: mode and `lit` on the two OnOffs (spec 6.2 table),
 *  and the look shown on the light. Local `set()` only (spec 9.2). */
export async function applyStairs(ep: Endpoint, spec: EndpointSpec, d: MotionLightDevice): Promise<void> {
  if (spec.kind === "stairs_motion") return applyMotionSwitch(ep, spec, d, true);
  await applyLight(ep, spec, lightState(d, stairsAttrs(d.mode, d.lit).lightOn));
  if (spec.kind !== "stairs_light") return;
  for (const c of spec.children) {
    const child = ep.parts.get(c.id);
    if (child !== undefined && c.kind === "stairs_motion") await applyMotionSwitch(child, c, d, false);
  }
}

// -- wire (controller → router; remote actor only) ----------------------------------------------

const wireMotionSwitch = (ep: Endpoint, spec: EndpointSpec, router: IntentRouter, view: () => StairsView): void =>
  wireOnOffChild(ep, (motionSwitch) => router.stairs(spec, { motionSwitch }, view()));

/** Wire a stairs endpoint (and its parts) to `router.stairs`: the light as any
 *  light (light On/Off = lock on/off; level, colour, effect = the lock look),
 *  and the motion switch (On = auto, Off = off). */
export function wireStairs(ep: Endpoint, spec: EndpointSpec, router: IntentRouter, view: () => StairsView): void {
  if (spec.kind === "stairs_motion") return wireMotionSwitch(ep, spec, router, view);
  const sink: LightSink = {
    change: (s, change) => router.stairs(s, change, view()),
    restoreOnly: (id) => router.restoreOnly(id),
  };
  wireLightWith(ep, spec, sink);
  if (spec.kind !== "stairs_light") return;
  for (const c of spec.children) {
    const child = ep.parts.get(c.id);
    if (child !== undefined && c.kind === "stairs_motion") wireMotionSwitch(child, c, router, view);
  }
}

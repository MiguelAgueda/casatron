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
import { Endpoint } from "@matter/main";
import { BridgedDeviceBasicInformationServer, DescriptorServer } from "@matter/main/behaviors";
import { OnOffPlugInUnitDevice } from "@matter/main/devices";
import { stairsAttrs } from "../convert.ts";
import type { IntentRouter, StairsView } from "../intents.ts";
import type { EndpointSpec } from "../layout.ts";
import type { Look, MotionLightDevice } from "../types.ts";
import { bridgedInfo, numberTag, remote } from "./common.ts";
import { applyLight, buildLight, wireLightWith, type LightSink, type LightState } from "./light.ts";

// -- endpoint types ------------------------------------------------------------------

/** "Stairs motion", inside the stairs light. */
const MotionSwitchDevice = OnOffPlugInUnitDevice.with(DescriptorServer.with("TagList"));
const FlatMotionSwitchDevice = MotionSwitchDevice.with(BridgedDeviceBasicInformationServer);

type MotionSwitchEp = Endpoint<typeof FlatMotionSwitchDevice>;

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

function buildMotionSwitch(spec: EndpointSpec, d: MotionLightDevice, flat: boolean): Endpoint {
  // Composed, the part's label is "motion"; flat, it is already "Stairs motion".
  const label = flat ? spec.label : `${d.name} ${spec.label}`;
  return new Endpoint(flat ? FlatMotionSwitchDevice : MotionSwitchDevice, {
    id: spec.id,
    descriptor: { tagList: numberTag(MOTION_TAG, label) },
    ...(flat ? { bridgedDeviceBasicInformation: bridgedInfo(spec, d.online, false) } : {}),
    onOff: { onOff: stairsAttrs(d.mode, d.lit).switchOn },
  });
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

// -- apply (feed → attributes; local set() only) ----------------------------------------------

async function applyMotionSwitch(ep: Endpoint, spec: EndpointSpec, d: MotionLightDevice, flat: boolean): Promise<void> {
  await (ep as MotionSwitchEp).set({
    ...(flat ? { bridgedDeviceBasicInformation: bridgedInfo(spec, d.online, false) } : {}),
    onOff: { onOff: stairsAttrs(d.mode, d.lit).switchOn },
  });
}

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

function wireMotionSwitch(ep: Endpoint, spec: EndpointSpec, router: IntentRouter, view: () => StairsView): void {
  (ep as MotionSwitchEp).events.onOff.onOff$Changed.on(remote((v: boolean) => router.stairs(spec, { motionSwitch: v }, view())));
}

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

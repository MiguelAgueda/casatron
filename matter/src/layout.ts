// The endpoint layout planner: a pure function from the feed's device list to
// the planned Matter endpoint tree. Every id derives from the Casatron id and
// the part, never from a list position, so a controller's endpoint paths stay
// put when devices are added, removed or reordered.
import type { AcDevice, Feed, FeedDevice, LightDevice, LightGroupDevice, MotionLightDevice, RemoteDevice, SensorDevice } from "./types.ts";

export type PartKind =
  | "light" | "light_group" | "gradient_stop" | "effect_speed" | "effect_color"
  | "gradient_style" | "gradient_scale" | "gradient_offset"
  | "stairs_light" | "stairs_motion" | "sensor" | "sensor_led" | "remote" | "button"
  | "ac" | "ac_switch" | "ac_clean" | "ac_off_timer" | "ac_on_timer" | "ac_preset";

export interface EndpointSpec {
  id: string;
  kind: PartKind;
  /** The Casatron device this endpoint belongs to (the feed's `id`). */
  deviceId: string;
  /** Composed: the part's own label ("gradient 1"; the device's name for a parent).
   *  A part lifted to the top level (flat; plain's stairs motion): "<parent label> <part label>". */
  label: string;
  /** The AC extra field (`quiet`, ...) or the remote button name a part stands for. */
  field?: string;
  /** Gradient stop number (1-based) or the off-timer preset's minutes. */
  index?: number;
  children: EndpointSpec[];
}

const AC_SWITCHES = ["quiet", "powerful", "econo", "breeze", "display", "ion"] as const;
const REMOTE_BUTTONS = ["power", "brighter", "dimmer", "hue"] as const;

const sanitise = (id: string): string => id.replace(/[^A-Za-z0-9_-]/g, "-");

function part(parent: EndpointSpec, suffix: string, kind: PartKind, label: string, extra: { field?: string; index?: number } = {}): EndpointSpec {
  return { id: `${parent.id}-${suffix}`, kind, deviceId: parent.deviceId, label, ...extra, children: [] };
}

function root(id: string, kind: PartKind, device: FeedDevice): EndpointSpec {
  return { id, kind, deviceId: device.id, label: device.name, children: [] };
}

function strip(spec: EndpointSpec, stops: number | null, gradientCapable: boolean): void {
  if (gradientCapable && stops !== null) {
    for (let n = 1; n <= stops; n++) spec.children.push(part(spec, `gradient-${n}`, "gradient_stop", `gradient ${n}`, { index: n }));
  }
  spec.children.push(part(spec, "effect-speed", "effect_speed", "effect speed"));
  spec.children.push(part(spec, "effect-color", "effect_color", "effect colour"));
  if (gradientCapable) {
    spec.children.push(part(spec, "gradient-style", "gradient_style", "gradient style"));
    spec.children.push(part(spec, "gradient-scale", "gradient_scale", "gradient scale"));
    spec.children.push(part(spec, "gradient-offset", "gradient_offset", "gradient offset"));
  }
}

function light(d: LightDevice): EndpointSpec {
  const spec = root(`light-${sanitise(d.id)}`, "light", d);
  strip(spec, d.gradient_stops, d.gradient_capable);
  return spec;
}

function group(d: LightGroupDevice): EndpointSpec {
  return root(`group-${sanitise(d.id)}`, "light_group", d);
}

function stairs(d: MotionLightDevice): EndpointSpec {
  const spec = root(`motion-${sanitise(d.id)}`, "stairs_light", d);
  spec.children.push(part(spec, "motion", "stairs_motion", "motion"));
  strip(spec, d.gradient_stops, d.gradient_capable);
  return spec;
}

function sensor(d: SensorDevice): EndpointSpec {
  const spec = root(`sensor-${sanitise(d.id)}`, "sensor", d);
  // Always planned (every sensor here has the LED): a null setting (Casatron
  // just restarted) shows off, and never costs the child its endpoint number.
  spec.children.push(part(spec, "led", "sensor_led", "LED"));
  return spec;
}

function remote(d: RemoteDevice): EndpointSpec {
  const spec = root(`remote-${sanitise(d.id)}`, "remote", d);
  for (const b of REMOTE_BUTTONS) spec.children.push(part(spec, b, "button", b[0]!.toUpperCase() + b.slice(1), { field: b }));
  return spec;
}

function presetLabel(minutes: number): string {
  return `off in ${minutes % 60 === 0 ? `${minutes / 60} h` : `${minutes} min`}`;
}

function ac(d: AcDevice): EndpointSpec {
  const spec = root(`ac-${sanitise(d.id)}`, "ac", d);
  const has = (f: string) => d.features.includes(f);
  for (const f of AC_SWITCHES) if (has(f)) spec.children.push(part(spec, f, "ac_switch", f, { field: f }));
  if (has("clean")) spec.children.push(part(spec, "clean", "ac_clean", "clean"));
  if (has("off_timer")) spec.children.push(part(spec, "off-timer", "ac_off_timer", "off timer"));
  if (has("on_timer")) spec.children.push(part(spec, "on-timer", "ac_on_timer", "on timer"));
  // One-tap "off in N" switches ride on the off timer, so they need that feature.
  if (has("off_timer")) {
    for (const m of d.off_timer_presets_min) {
      spec.children.push(part(spec, `off-in-${m}`, "ac_preset", presetLabel(m), { index: m }));
    }
  }
  return spec;
}

/** The device kinds the bridge knows how to show. */
export const KNOWN_KINDS: ReadonlySet<string> = new Set(["light", "light_group", "motion_light", "sensor", "remote", "ac"]);

/** False for a kind a newer Casatron may send that this bridge cannot show. */
export const isKnownKind = (d: { kind: unknown }): boolean => typeof d.kind === "string" && KNOWN_KINDS.has(d.kind);

function plan(d: FeedDevice): EndpointSpec {
  switch (d.kind) {
    case "light": return light(d);
    case "light_group": return group(d);
    case "motion_light": return stairs(d);
    case "sensor": return sensor(d);
    case "remote": return remote(d);
    case "ac": return ac(d);
  }
}

/** Lift a child to the top level as its own device, "<parent label> <part label>". */
const lift = (parent: EndpointSpec, child: EndpointSpec): EndpointSpec => ({ ...child, label: `${parent.label} ${child.label}` });

/** The top-level endpoints under the aggregator, by the feed's `layout`:
 *  - `plain` (the default, and any layout this bridge does not know): one
 *    endpoint per device, which SmartThings shows as one tile. The remote keeps
 *    its button children (SmartThings folds them into one remote), and the
 *    stairs' follow-motion switch is lifted to its own device, "Stairs motion".
 *    Every other part is left out.
 *  - `composed`: every part as a child of its device (SmartThings shows each
 *    extra On/Off part as a numbered tile of its own).
 *  - `flat`: every child lifted to the top level, right after its parent.
 *  A device of an unknown kind is left out. */
export function planEndpoints(feed: Feed): EndpointSpec[] {
  const tops = feed.devices.filter(isKnownKind).map(plan);
  if (feed.layout === "composed") return tops;
  if (feed.layout === "flat") return tops.flatMap((t) => [{ ...t, children: [] }, ...t.children.map((c) => lift(t, c))]);
  return tops.flatMap((t) => {
    if (t.kind === "remote") return [t];
    return [{ ...t, children: [] }, ...t.children.filter((c) => c.kind === "stairs_motion").map((c) => lift(t, c))];
  });
}

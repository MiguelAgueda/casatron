// What every device module shares: the bridged-node identity of an endpoint,
// a composed child's TagList, ModeSelect labels, battery PowerSource
// attributes, the On/Off Plug-in Unit child (sensor LED, "Stairs motion", the
// AC's switches), the Mode Select child (light settings, the AC's timers) and
// the remote-actor guard on `$Changed` listeners (spec 9.1).
import { CommonNumberTag, Endpoint } from "@matter/main";
import { BridgedDeviceBasicInformationServer, DescriptorServer, ModeSelectServer } from "@matter/main/behaviors";
import { ModeSelectDevice, OnOffPlugInUnitDevice } from "@matter/main/devices";
import { hasRemoteActor } from "@matter/main/protocol";
import { batteryChargeLevel, batteryToPercent, type ModeOption } from "../convert.ts";
import type { EndpointSpec } from "../layout.ts";

/** A stable 32-character-or-shorter id (BasicInformation strings are at most 32). */
export function idField(s: string): string {
  if (s.length <= 32) return s;
  let h = 0x811c9dc5;
  for (const ch of s) h = Math.imul(h ^ ch.charCodeAt(0), 0x01000193) >>> 0;
  return `${s.slice(0, 23)}-${h.toString(16).padStart(8, "0")}`;
}

/** BridgedDeviceBasicInformation for an endpoint: the device's own ids on its
 *  main endpoint, the endpoint id on a part that is its own bridged node (flat). */
export function bridgedInfo(spec: EndpointSpec, online: boolean | null, isMain: boolean) {
  return {
    nodeLabel: spec.label.slice(0, 32),
    reachable: online !== false,
    serialNumber: idField(spec.deviceId),
    uniqueId: idField(isMain ? spec.deviceId : spec.id),
  };
}

/** A one-entry TagList in the Common Number namespace, with a label. */
export function numberTag(n: number, label: string) {
  const tag = Object.values(CommonNumberTag).find((t) => t.tag === n);
  if (tag === undefined) throw new Error(`no CommonNumberTag ${n}`);
  return [{ ...tag, label: label.slice(0, 64) }];
}

export type ActionContext = Parameters<typeof hasRemoteActor>[0];

/** A `$Changed` listener that runs only for a controller's change (a remote actor).
 *  `context` carries the command's transaction, which holds its notes. */
export const remote = <V>(fn: (value: V, context: ActionContext) => void) => (value: V, _old: V, context?: ActionContext): void => {
  if (hasRemoteActor(context)) fn(value, context);
};

/** A ModeSelect label for a Casatron value: "very_high" → "Very high". */
export const modeLabel = (s: string): string => {
  const t = s.replace(/_/g, " ");
  return t.charAt(0).toUpperCase() + t.slice(1);
};

// -- battery (PowerSource with the Battery feature) -------------------------------------

const POWER_SOURCE_ACTIVE = 1;
const BAT_REPLACEABILITY_UNSPECIFIED = 0;
const BAT_CHARGE_OK = 0;

/** The PowerSource attributes a battery percentage shows; none when it is unknown. */
export const batteryAttrs = (battery: number | null) =>
  battery === null ? {} : { batPercentRemaining: batteryToPercent(battery), batChargeLevel: batteryChargeLevel(battery) };

/** The initial PowerSource state of a battery device. */
export const batteryInit = (battery: number | null) => ({
  status: POWER_SOURCE_ACTIVE,
  order: 0,
  description: "Battery",
  batReplaceability: BAT_REPLACEABILITY_UNSPECIFIED,
  batChargeLevel: BAT_CHARGE_OK as 0 | 1 | 2,
  batReplacementNeeded: false,
  batPercentRemaining: null as number | null,
  ...batteryAttrs(battery),
});

// -- an On/Off child (the sensor LED, "Stairs motion", the AC's switches) ------------------------------------

/** An On/Off Plug-in Unit inside its device, named by a TagList. */
const OnOffChildDevice = OnOffPlugInUnitDevice.with(DescriptorServer.with("TagList"));
/** The same as its own bridged node (flat layout). */
const FlatOnOffChildDevice = OnOffChildDevice.with(BridgedDeviceBasicInformationServer);

type OnOffChildEp = Endpoint<typeof FlatOnOffChildDevice>;

/** An On/Off child for `spec`, tagged `CommonNumberTag` `tag` with `label`. */
export function buildOnOffChild(
  spec: EndpointSpec,
  opts: { tag: number; label: string; online: boolean | null; on: boolean; flat: boolean },
): Endpoint {
  return new Endpoint(opts.flat ? FlatOnOffChildDevice : OnOffChildDevice, {
    id: spec.id,
    descriptor: { tagList: numberTag(opts.tag, opts.label) },
    ...(opts.flat ? { bridgedDeviceBasicInformation: bridgedInfo(spec, opts.online, false) } : {}),
    onOff: { onOff: opts.on },
  });
}

/** Show an On/Off child's state (`on` null leaves it). Local `set()` only. */
export async function applyOnOffChild(ep: Endpoint, spec: EndpointSpec, online: boolean | null, on: boolean | null, flat: boolean): Promise<void> {
  await (ep as OnOffChildEp).set({
    ...(flat ? { bridgedDeviceBasicInformation: bridgedInfo(spec, online, false) } : {}),
    onOff: on === null ? {} : { onOff: on },
  });
}

/** Call `onChange` with a controller's OnOff change on the child (remote actor only). */
export function wireOnOffChild(ep: Endpoint, onChange: (on: boolean) => void): void {
  (ep as OnOffChildEp).events.onOff.onOff$Changed.on(remote((v: boolean) => onChange(v)));
}

// -- a Mode Select child (light settings, the AC's timers) ----------------------------------

/** A Mode Select inside its device, named by a TagList. */
const ModeChildDevice = ModeSelectDevice.with(DescriptorServer.with("TagList"), ModeSelectServer);
/** The same as its own bridged node (flat layout). */
const FlatModeChildDevice = ModeChildDevice.with(BridgedDeviceBasicInformationServer);

type ModeChildEp = Endpoint<typeof FlatModeChildDevice>;

/** A Mode Select child for `spec` showing `mode` of `modes`, tagged `CommonNumberTag` `tag` with `label`. */
export function buildModeChild(
  spec: EndpointSpec,
  opts: { tag: number; label: string; online: boolean | null; description: string; modes: ModeOption[]; mode: number; flat: boolean },
): Endpoint {
  return new Endpoint(opts.flat ? FlatModeChildDevice : ModeChildDevice, {
    id: spec.id,
    descriptor: { tagList: numberTag(opts.tag, opts.label) },
    ...(opts.flat ? { bridgedDeviceBasicInformation: bridgedInfo(spec, opts.online, false) } : {}),
    modeSelect: {
      description: opts.description,
      standardNamespace: null,
      supportedModes: opts.modes.map((m) => ({ ...m, semanticTags: [] })),
      currentMode: opts.mode,
    },
  });
}

/** Show a Mode Select child's mode (`mode` undefined leaves it). Local `set()` only. */
export async function applyModeChild(ep: Endpoint, spec: EndpointSpec, online: boolean | null, mode: number | undefined, flat: boolean): Promise<void> {
  await (ep as ModeChildEp).set({
    ...(flat ? { bridgedDeviceBasicInformation: bridgedInfo(spec, online, false) } : {}),
    modeSelect: mode === undefined ? {} : { currentMode: mode },
  });
}

/** Call `onChange` with a controller's CurrentMode change on the child (remote actor only). */
export function wireModeChild(ep: Endpoint, onChange: (mode: number) => void): void {
  (ep as ModeChildEp).events.modeSelect.currentMode$Changed.on(remote((v: number) => onChange(v)));
}

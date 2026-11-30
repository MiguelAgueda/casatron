// Light endpoints (spec 6.1): a lamp or the group as one Extended Color Light that
// also lists Mode Select (effects); a lamp's gradient stops, effect speed and
// colour and gradient style/scale/offset as children (composed) or as their own
// bridged nodes (flat).
//
// Loop safety (spec 9): `applyLight` only ever calls `endpoint.set()` and has no
// router. `wireLight` reaches the router only from listeners whose action context
// has a remote actor, which a local `set()` never has.
import { Endpoint } from "@matter/main";
import {
  BridgedDeviceBasicInformationServer,
  DescriptorServer,
  ModeSelectServer,
  OnOffServer,
} from "@matter/main/behaviors";
import { ExtendedColorLightDevice, ModeSelectDevice } from "@matter/main/devices";
import { hexToHs, hexToXy, kelvinToHex, kelvinToMireds, pctToLevel, stepModes, type ModeOption } from "../convert.ts";
import type { IntentRouter, LightChange, LightColor, LightView } from "../intents.ts";
import type { EndpointSpec } from "../layout.ts";
import {
  CasatronColorControl,
  CasatronIdentify,
  CasatronLevelControl,
  takeIdentifyEffect,
  takeLoopStopped,
  takeTransition,
  takeWithOnOff,
} from "../servers.ts";
import {
  applyModeChild,
  bridgedInfo,
  buildModeChild,
  modeLabel,
  numberTag,
  remote,
  wireModeChild,
  type ActionContext,
} from "./common.ts";
import type { GradientStyle, LightDevice, LightGroupDevice, MotionLightDevice, PowerOnBehavior } from "../types.ts";

// -- endpoint types ------------------------------------------------------------------

const LightServers = [OnOffServer.with("Lighting"), CasatronLevelControl, CasatronColorControl, CasatronIdentify] as const;

/** A lamp, the group or the stairs light. */
export const MainLightDevice = ExtendedColorLightDevice.with(
  DescriptorServer,
  BridgedDeviceBasicInformationServer,
  ...LightServers,
  ModeSelectServer,
);
/** A gradient stop or the effect colour, inside its lamp. */
const ChildLightDevice = ExtendedColorLightDevice.with(DescriptorServer.with("TagList"), ...LightServers);
const FlatLightDevice = ChildLightDevice.with(BridgedDeviceBasicInformationServer);
// Effect speed, gradient style, scale and offset are Mode Select children (common.ts).

type MainEp = Endpoint<typeof MainLightDevice>;
type ChildLightEp = Endpoint<typeof FlatLightDevice>;

/** Endpoint numbers are kept by matter.js per id; these kinds belong to this module. */
const MAIN_KINDS = new Set(["light", "light_group", "stairs_light"]);
const LIGHT_PART_KINDS = new Set(["gradient_stop", "effect_color"]);
const MODE_PART_KINDS = new Set(["effect_speed", "gradient_style", "gradient_scale", "gradient_offset"]);

// -- constants -----------------------------------------------------------------------

const COLOR_MODE_HS = 0;
const COLOR_MODE_XY = 1;
const COLOR_MODE_CT = 2;
const ENHANCED_MODE_EHS = 3;
const LOOP_ACTIVE = 1;
const IDENTIFY_LIGHT_OUTPUT = 1;
const DEFAULT_MIREDS = 370;
const START_UP: Record<PowerOnBehavior, number | null> = { off: 0, on: 1, toggle: 2, previous: null };
const GRADIENT_STYLES: GradientStyle[] = ["linear", "scattered", "mirrored"];
const STEP_COUNT = 249; // 0 .. 31 in steps of 0.125

/** TagList number of each non-stop child (stops use their own number, 1..9). */
const PART_TAG: Record<string, number> = {
  effect_speed: 10,
  effect_color: 11,
  gradient_style: 12,
  gradient_scale: 13,
  gradient_offset: 14,
};

const fmtStep = (v: number): string => String(v);

const MODE_PARTS: Record<string, { description: string; modes: () => ModeOption[] }> = {
  effect_speed: { description: "Effect speed", modes: () => stepModes(101, 1, (v) => `${v}%`) },
  gradient_style: { description: "Gradient style", modes: () => GRADIENT_STYLES.map((s, mode) => ({ label: modeLabel(s), mode })) },
  gradient_scale: { description: "Gradient scale", modes: () => stepModes(STEP_COUNT, 0.125, fmtStep) },
  gradient_offset: { description: "Gradient offset", modes: () => stepModes(STEP_COUNT, 0.125, fmtStep) },
};

// -- the state a light endpoint shows -----------------------------------------------------

/** What `applyLight` shows: the feed fields of a lamp or the group (the stairs
 *  module builds one from the strip's look). */
export interface LightState {
  online: boolean | null;
  on: boolean | null;
  brightness_pct: number | null;
  hex: string | null;
  kelvin: number | null;
  effect: string;
  effects: string[];
  gradient: string[] | null;
  power_on_behavior: PowerOnBehavior | null;
  power_on_brightness_pct: number | null;
  power_on_kelvin: number | null;
  effect_speed: number | null;
  effect_color: string | null;
  gradient_style: GradientStyle | null;
  gradient_scale: number | null;
  gradient_offset: number | null;
  mired_min: number;
  mired_max: number;
}

type LightLike = LightDevice | LightGroupDevice | MotionLightDevice;

function stateOf(d: LightLike): LightState {
  if (d.kind !== "motion_light") return d;
  return {
    online: d.online,
    on: null,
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
}

const isHex = (s: unknown): s is string => typeof s === "string" && /^#[0-9a-fA-F]{6}$/.test(s);
const clamp = (v: number, lo: number, hi: number): number => Math.min(hi, Math.max(lo, v));

/** hs + enhanced hue + xy for a hex colour, in hue/saturation mode. */
function hexAttrs(hex: string) {
  const { hue, saturation } = hexToHs(hex);
  const { x, y } = hexToXy(hex);
  return {
    currentHue: hue,
    currentSaturation: saturation,
    enhancedCurrentHue: Math.round((hue / 254) * 65535),
    currentX: x,
    currentY: y,
    colorMode: COLOR_MODE_HS,
    enhancedColorMode: COLOR_MODE_HS,
  };
}

/** The ColorControl attributes for the lamp's colour (hex) or white (kelvin); none for an effect. */
function colourAttrs(s: Pick<LightState, "hex" | "kelvin" | "mired_min" | "mired_max">) {
  if (isHex(s.hex)) return hexAttrs(s.hex);
  if (s.kelvin !== null) {
    return {
      colorTemperatureMireds: kelvinToMireds(s.kelvin, s.mired_min, s.mired_max),
      colorMode: COLOR_MODE_CT,
      enhancedColorMode: COLOR_MODE_CT,
    };
  }
  return {};
}

/** The plain colour a gradient stop shows when the lamp has no gradient. */
function plainHex(s: LightState): string | null {
  if (isHex(s.hex)) return s.hex;
  if (s.kelvin !== null) return kelvinToHex(s.kelvin);
  return null;
}

function stopHex(s: LightState, index: number): string | null {
  const g = s.gradient?.[index - 1];
  return isHex(g) ? g : plainHex(s);
}

function effectMode(s: LightState): number {
  if (s.effect === "none") return 0;
  const i = s.effects.indexOf(s.effect);
  return i < 0 ? 0 : i + 1;
}

/** OnOff and CurrentLevel (kept when off: only a known brightness is shown). */
function onLevelAttrs(s: LightState) {
  return {
    onOff: s.on === null ? {} : { onOff: s.on },
    levelControl: s.brightness_pct === null ? {} : { currentLevel: pctToLevel(s.brightness_pct) },
  };
}

function startUpAttrs(s: LightState) {
  const out: { onOff: { startUpOnOff?: number | null }; levelControl: { startUpCurrentLevel?: number }; colorControl: { startUpColorTemperatureMireds?: number } } = {
    onOff: {},
    levelControl: {},
    colorControl: {},
  };
  if (s.power_on_behavior !== null) out.onOff.startUpOnOff = START_UP[s.power_on_behavior];
  if (s.power_on_brightness_pct !== null) out.levelControl.startUpCurrentLevel = pctToLevel(s.power_on_brightness_pct);
  if (s.power_on_kelvin !== null) out.colorControl.startUpColorTemperatureMireds = kelvinToMireds(s.power_on_kelvin, s.mired_min, s.mired_max);
  return out;
}

/** The ModeSelect mode a child shows, or undefined when the feed has no value. */
function partMode(kind: string, s: LightState): number | undefined {
  switch (kind) {
    case "effect_speed": return s.effect_speed === null ? undefined : clamp(Math.round(s.effect_speed * 100), 0, 100);
    case "gradient_style": {
      const i = s.gradient_style === null ? -1 : GRADIENT_STYLES.indexOf(s.gradient_style);
      return i < 0 ? undefined : i;
    }
    case "gradient_scale": return s.gradient_scale === null ? undefined : clamp(Math.round(s.gradient_scale / 0.125), 0, STEP_COUNT - 1);
    case "gradient_offset": return s.gradient_offset === null ? undefined : clamp(Math.round(s.gradient_offset / 0.125), 0, STEP_COUNT - 1);
    default: return undefined;
  }
}

/** The colour a light child shows: its gradient stop, or the effect colour. */
function partHex(spec: EndpointSpec, s: LightState): string | null {
  if (spec.kind === "effect_color") return isHex(s.effect_color) ? s.effect_color : null;
  return stopHex(s, spec.index ?? 1);
}

// -- bridged node identity -------------------------------------------------------------------

const bridged = (spec: EndpointSpec, s: LightState, isMain: boolean) => bridgedInfo(spec, s.online, isMain);

const tagNumber = (spec: EndpointSpec): number => (spec.kind === "gradient_stop" ? spec.index ?? 1 : PART_TAG[spec.kind] ?? 0);

// -- build ---------------------------------------------------------------------------------

function colourInit(s: LightState, hex: string | null) {
  const colour = hex !== null ? hexAttrs(hex) : colourAttrs(s);
  return {
    colorMode: COLOR_MODE_CT,
    enhancedColorMode: COLOR_MODE_CT,
    colorTemperatureMireds: clamp(DEFAULT_MIREDS, s.mired_min, s.mired_max),
    remainingTime: 0,
    colorTempPhysicalMinMireds: s.mired_min,
    colorTempPhysicalMaxMireds: s.mired_max,
    coupleColorTempToLevelMinMireds: s.mired_min,
    ...colour,
  };
}

function levelInit(s: LightState) {
  return { currentLevel: s.brightness_pct === null ? 254 : pctToLevel(s.brightness_pct), remainingTime: 0 };
}

function buildPart(spec: EndpointSpec, s: LightState, flat: boolean): Endpoint {
  if (LIGHT_PART_KINDS.has(spec.kind)) {
    const type = flat ? FlatLightDevice : ChildLightDevice;
    return new Endpoint(type, {
      id: spec.id,
      descriptor: { tagList: numberTag(tagNumber(spec), spec.label) },
      ...(flat ? { bridgedDeviceBasicInformation: bridged(spec, s, false) } : {}),
      onOff: { onOff: s.on === true },
      levelControl: levelInit(s),
      colorControl: colourInit(s, partHex(spec, s)),
      identify: { identifyType: IDENTIFY_LIGHT_OUTPUT },
    });
  }
  const part = MODE_PARTS[spec.kind];
  if (part === undefined) throw new Error(`not a light part: ${spec.kind}`);
  return buildModeChild(spec, {
    tag: tagNumber(spec),
    label: spec.label,
    online: s.online,
    description: part.description,
    modes: part.modes(),
    mode: partMode(spec.kind, s) ?? 0,
    flat,
  });
}

/** The "Effect" ModeSelect's modes: None, then each effect in the feed's order. */
export function effectModes(effects: string[]): { label: string; mode: number; semanticTags: [] }[] {
  return [{ label: "None", mode: 0, semanticTags: [] }, ...effects.map((e, i) => ({ label: modeLabel(e), mode: i + 1, semanticTags: [] as [] }))];
}

/** One light part (a gradient stop, the effect colour or a Mode Select
 *  setting) inside its lamp, for a part added to a lamp already in place. */
export function buildLightPart(spec: EndpointSpec, d: LightLike): Endpoint {
  return buildPart(spec, stateOf(d), false);
}

/** The endpoint for a light spec: a lamp, the group or the stairs light with its
 *  light parts (composed), or one part on its own (flat layout). Children of other
 *  kinds (the stairs motion switch) are left to their own module. */
export function buildLight(spec: EndpointSpec, d: LightLike): Endpoint {
  const s = stateOf(d);
  if (!MAIN_KINDS.has(spec.kind)) return buildPart(spec, s, true);
  const parts = spec.children
    .filter((c) => LIGHT_PART_KINDS.has(c.kind) || MODE_PART_KINDS.has(c.kind))
    .map((c) => buildPart(c, s, false));
  const startUp = startUpAttrs(s);
  return new Endpoint(MainLightDevice, {
    id: spec.id,
    descriptor: {
      deviceTypeList: [
        { deviceType: ExtendedColorLightDevice.deviceType, revision: ExtendedColorLightDevice.deviceRevision },
        { deviceType: ModeSelectDevice.deviceType, revision: ModeSelectDevice.deviceRevision },
      ],
    },
    bridgedDeviceBasicInformation: bridged(spec, s, true),
    onOff: { onOff: s.on === true, ...startUp.onOff },
    levelControl: { ...levelInit(s), ...startUp.levelControl },
    colorControl: { ...colourInit(s, null), ...startUp.colorControl },
    modeSelect: {
      description: "Effect",
      standardNamespace: null,
      supportedModes: effectModes(s.effects),
      currentMode: effectMode(s),
    },
    identify: { identifyType: IDENTIFY_LIGHT_OUTPUT },
    parts,
  });
}

// -- apply (feed → attributes; local set() only) ----------------------------------------------

async function applyPart(ep: Endpoint, spec: EndpointSpec, s: LightState, flat: boolean): Promise<void> {
  if (!LIGHT_PART_KINDS.has(spec.kind)) return applyModeChild(ep, spec, s.online, partMode(spec.kind, s), flat);
  const info = flat ? { bridgedDeviceBasicInformation: bridged(spec, s, false) } : {};
  const hex = partHex(spec, s);
  const { onOff, levelControl } = onLevelAttrs(s);
  await (ep as ChildLightEp).set({ ...info, onOff, levelControl, colorControl: hex === null ? {} : hexAttrs(hex) });
}

/** Show a feed snapshot (a lamp, the group, or a `LightState` built for the
 *  stairs) on a light endpoint and its parts. Local `set()` only: it never
 *  reaches the router (spec 9.2). */
export async function applyLight(ep: Endpoint, spec: EndpointSpec, s: LightState): Promise<void> {
  if (!MAIN_KINDS.has(spec.kind)) return applyPart(ep, spec, s, true);
  const { onOff, levelControl } = onLevelAttrs(s);
  const startUp = startUpAttrs(s);
  await (ep as MainEp).set({
    bridgedDeviceBasicInformation: bridged(spec, s, true),
    onOff: { ...onOff, ...startUp.onOff },
    levelControl: { ...levelControl, ...startUp.levelControl },
    colorControl: {
      ...colourAttrs(s),
      ...startUp.colorControl,
      colorLoopActive: s.effect === "colorloop" ? LOOP_ACTIVE : 0,
    },
    modeSelect: { currentMode: effectMode(s) },
  });
  for (const c of spec.children) {
    const child = ep.parts.get(c.id);
    if (child !== undefined && (LIGHT_PART_KINDS.has(c.kind) || MODE_PART_KINDS.has(c.kind))) await applyPart(child, c, s, false);
  }
}

// -- the view a controller's change is completed from ---------------------------------------------

/** What a light endpoint shows, for the router: `level` is the endpoint's
 *  CurrentLevel (null: from the feed), `stops` the number of gradient stops. */
export function viewOf(s: LightState, opts: { lightName: string | null; stops: number; level: number | null }): LightView {
  return {
    lightName: opts.lightName,
    effects: s.effects,
    level: opts.level ?? pctToLevel(s.brightness_pct ?? 100),
    stopColors: Array.from({ length: opts.stops }, (_, i) => stopHex(s, i + 1) ?? ""),
    plainHex: s.hex,
    plainKelvin: s.kelvin,
  };
}

/** How many gradient stops a lamp or the strip has (none unless gradient-capable). */
export const stopCount = (d: { gradient_capable: boolean; gradient_stops: number | null }): number =>
  d.gradient_capable && d.gradient_stops !== null ? d.gradient_stops : 0;

/** The view of a lamp (its name in the group: the id after "/") or the group (null). */
export function lightView(d: LightDevice | LightGroupDevice, level: number | null): LightView {
  const lightName = d.kind === "light_group" ? null : d.id.slice(d.id.indexOf("/") + 1);
  return viewOf(d, { lightName, stops: stopCount(d), level });
}

// -- wire (controller → router; remote actor only) ----------------------------------------------

/** Where a light endpoint's controller changes go: `router.light`, or for the stairs `router.stairs`. */
export interface LightSink {
  change(spec: EndpointSpec, change: LightChange): void;
  restoreOnly(endpointId: string): void;
}

type ColourState = {
  colorMode: number;
  enhancedColorMode: number;
  currentHue?: number;
  currentSaturation?: number;
  enhancedCurrentHue?: number;
  currentX?: number;
  currentY?: number;
  colorTemperatureMireds?: number;
  colorLoopActive?: number;
};

/** The colour an endpoint shows now, by its colour mode. */
function colourOf(c: ColourState): LightColor | null {
  if (c.enhancedColorMode === ENHANCED_MODE_EHS && c.enhancedCurrentHue !== undefined && c.currentSaturation !== undefined) {
    return { mode: "ehs", enhancedHue: c.enhancedCurrentHue, saturation: c.currentSaturation };
  }
  switch (c.colorMode) {
    case COLOR_MODE_HS:
      return c.currentHue === undefined || c.currentSaturation === undefined ? null : { mode: "hs", hue: c.currentHue, saturation: c.currentSaturation };
    case COLOR_MODE_XY:
      return c.currentX === undefined || c.currentY === undefined ? null : { mode: "xy", x: c.currentX, y: c.currentY };
    case COLOR_MODE_CT:
      return c.colorTemperatureMireds === undefined ? null : { mode: "ct", mireds: c.colorTemperatureMireds };
    default:
      return null;
  }
}

const COLOUR_ATTRS = ["currentHue", "enhancedCurrentHue", "currentSaturation", "currentX", "currentY", "colorTemperatureMireds"] as const;

/** Withhold a look change made while the light is off, unless a *WithOnOff
 *  command turned it on or off: Casatron cannot pre-stage a look on an off lamp
 *  (Matter ExecuteIfOff), so the feed's values are put back instead. */
function offGate(ep: ChildLightEp | MainEp, sink: LightSink, id: string, send: () => void, viaWithOnOff = false): void {
  if (ep.state.onOff.onOff === false && !viaWithOnOff) {
    sink.restoreOnly(id);
    return;
  }
  send();
}

/** The listeners every Extended Color Light endpoint of a light shares: OnOff,
 *  level, colour and identify. `onOffLevel` says whether OnOff and level are the
 *  lamp's or mean nothing; `colour` turns a colour into the router's change (a
 *  stop's colour is that stop's; the effect colour is a setting); `gated` applies
 *  the off gate to colours. */
function wireLightServers(
  ep: ChildLightEp | MainEp,
  spec: EndpointSpec,
  sink: LightSink,
  opts: { onOffLevel: "lamp" | "restore"; colour: (c: LightColor) => LightChange; gated: boolean },
): void {
  const id = spec.id;
  const send = (change: LightChange, context: ActionContext) => {
    const t = takeTransition(id, context);
    sink.change(spec, t === undefined ? change : { ...change, transitionDs: t });
  };
  const ev = ep.events;

  ev.onOff.onOff$Changed.on(remote((v: boolean, context) => {
    if (opts.onOffLevel === "restore") return sink.restoreOnly(id);
    send({ onOff: v }, context);
  }));
  ev.levelControl.currentLevel$Changed.on(remote((v: number | null, context) => {
    if (v === null) return;
    if (opts.onOffLevel === "restore") return sink.restoreOnly(id);
    offGate(ep, sink, id, () => send({ level: v }, context), takeWithOnOff(id, context));
  }));
  const onColour = remote((_v: unknown, context) => {
    const c = ep.state.colorControl as ColourState;
    // A running colour loop moves the hue itself, and stopping one puts the
    // stored hue back: neither is a colour anyone chose.
    if (c.colorLoopActive === LOOP_ACTIVE || takeLoopStopped(id, context)) return;
    const colour = colourOf(c);
    if (colour === null) return;
    const go = () => send(opts.colour(colour), context);
    if (opts.gated) offGate(ep, sink, id, go);
    else go();
  });
  for (const attr of COLOUR_ATTRS) ev.colorControl[`${attr}$Changed`].on(onColour);

  ev.identify.identifyTime$Changed.on(remote((v: number) => {
    if (v > 0) sink.change(spec, { identify: true });
  }));
  // TriggerEffect changes no attribute: CasatronIdentify notes a controller's
  // effect, and the event it emits carries it here (ruling P10a).
  ev.identify.effectTriggered.on(() => {
    const effect = takeIdentifyEffect(id);
    if (effect !== undefined) sink.change(spec, { identifyEffect: effect });
  });
}

function wireMain(ep: MainEp, spec: EndpointSpec, sink: LightSink): void {
  wireLightServers(ep, spec, sink, { onOffLevel: "lamp", colour: (color) => ({ color }), gated: true });
  const id = spec.id;
  const ev = ep.events;
  const gated = (change: () => LightChange) => offGate(ep, sink, id, () => sink.change(spec, change()));
  ev.colorControl.colorLoopActive$Changed.on(remote((v: number) => gated(() => ({ colorLoop: v === LOOP_ACTIVE }))));
  ev.modeSelect.currentMode$Changed.on(remote((v: number) => gated(() => ({ effectMode: v }))));
  ev.onOff.startUpOnOff$Changed.on(remote((v: number | null) => sink.change(spec, { startUpOnOff: v })));
  ev.levelControl.startUpCurrentLevel$Changed.on(remote((v: number | null) => sink.change(spec, { startUpLevel: v })));
  ev.colorControl.startUpColorTemperatureMireds$Changed.on(remote((v: number | null) => sink.change(spec, { startUpMireds: v })));
  // LevelControl.Options and ColorControl.Options (SmartThings writes them on its
  // own) are not observed: a write with no native meaning goes nowhere (9.3).
}

function wirePart(ep: Endpoint, spec: EndpointSpec, sink: LightSink): void {
  if (spec.kind === "gradient_stop") {
    const index = spec.index ?? 1;
    // A stop's OnOff and level are the lamp's; its colour is that stop's.
    wireLightServers(ep as ChildLightEp, spec, sink, { onOffLevel: "lamp", colour: (color) => ({ stop: { index }, color }), gated: true });
    return;
  }
  if (spec.kind === "effect_color") {
    // The effect colour is a lamp setting; its OnOff and level mean nothing.
    wireLightServers(ep as ChildLightEp, spec, sink, { onOffLevel: "restore", colour: (effectColor) => ({ effectColor }), gated: false });
    return;
  }
  const key = ({
    effect_speed: "effectSpeedMode",
    gradient_style: "gradientStyleMode",
    gradient_scale: "gradientScaleMode",
    gradient_offset: "gradientOffsetMode",
  } as const)[spec.kind as "effect_speed" | "gradient_style" | "gradient_scale" | "gradient_offset"];
  if (key === undefined) return;
  wireModeChild(ep, (v) => sink.change(spec, { [key]: v }));
}

/** Wire a light endpoint (and its parts) to a sink: every listener is behind
 *  `hasRemoteActor`, so only a controller's change reaches it (spec 9.1). */
export function wireLightWith(ep: Endpoint, spec: EndpointSpec, sink: LightSink): void {
  if (!MAIN_KINDS.has(spec.kind)) return wirePart(ep, spec, sink);
  wireMain(ep as MainEp, spec, sink);
  for (const c of spec.children) {
    const child = ep.parts.get(c.id);
    if (child !== undefined && (LIGHT_PART_KINDS.has(c.kind) || MODE_PART_KINDS.has(c.kind))) wirePart(child, c, sink);
  }
}

/** Wire a lamp's or the group's endpoint to `router.light`. */
export function wireLight(ep: Endpoint, spec: EndpointSpec, router: IntentRouter, view: () => LightView): void {
  wireLightWith(ep, spec, {
    change: (s, change) => router.light(s, change, view()),
    restoreOnly: (id) => router.restoreOnly(id),
  });
}

// Intents: a controller's change to a Matter endpoint, turned into the
// Casatron call that carries it out (spec 6, 9). This is the only way into the
// CommandSink, and it is reached only from the remote-actor paths of the
// endpoint wiring; the code that applies the feed never calls it (9.1, 9.2).
//
// - Light, stairs and sensor changes for one device gather for 50 ms, then
//   make one call with the last value of each field (Review Focus 4).
// - AC fields go through the router's own 700 ms coalescer (ruling P8).
// - Optimistic echo (9.7): an endpoint a controller wrote is held, so the feed
//   does not overwrite it: 3 s from the call for lights, stairs and sensors;
//   for the AC until a feed shows `awaiting` cleared after the call, at most 25 s.
// - A failed call is logged, its endpoints released and restored to the feed,
//   and the command forgotten: no queue, no retry, no replay (9.4). A write
//   with no native meaning is restored at once and makes no call (9.3).
import { AcCoalescer, type AcOutcome } from "./coalescer.ts";
import type { AcCommandResult, CommandSink } from "./commands.ts";
import {
  centiToWholeC,
  enhancedHsToHex,
  fanFromFanMode,
  fanFromPercent,
  fanFromSpeed,
  hsToHex,
  kelvinToHex,
  levelToPct,
  miredsToKelvin,
  rockToSwing,
  systemModeToMode,
  xyToHex,
  type Fan,
  type FanModeName,
  type Rock,
} from "./convert.ts";
import type { EndpointSpec } from "./layout.ts";
import type { Timers } from "./timers.ts";
import type { AcBody, GradientStyle, IdentifyEffect, LightSetBody, PowerOnBehavior } from "./types.ts";

// -- changes and views ------------------------------------------------------------

export type LightColor =
  | { mode: "hs"; hue: number; saturation: number }
  | { mode: "ehs"; enhancedHue: number; saturation: number }
  | { mode: "xy"; x: number; y: number }
  | { mode: "ct"; mireds: number };

/** What a controller changed on a light endpoint (or one of its children). */
export interface LightChange {
  onOff?: boolean;
  /** CurrentLevel, 0..254. */
  level?: number;
  /** The main colour, or with `stop` the colour of that gradient stop. */
  color?: LightColor;
  /** ModeSelect "Effect": 0 None, n the n-th of the view's effects. */
  effectMode?: number;
  colorLoop?: boolean;
  /** The command's TransitionTime, tenths of a second. */
  transitionDs?: number;
  /** StartUpOnOff: 0 off, 1 on, 2 toggle, null previous. */
  startUpOnOff?: number | null;
  startUpLevel?: number | null;
  startUpMireds?: number | null;
  identify?: true;
  /** Identify.TriggerEffect effect id (ruling P10a). */
  identifyEffect?: number;
  /** A gradient stop (1-based) whose colour is `color`. */
  stop?: { index: number };
  effectSpeedMode?: number;
  effectColor?: LightChange["color"];
  gradientStyleMode?: number;
  gradientScaleMode?: number;
  gradientOffsetMode?: number;
}

/** What the endpoint shows now, so a partial write can be completed. */
export interface LightView {
  /** The lamp's name in its group; null for the group endpoint. */
  lightName: string | null;
  effects: string[];
  /** CurrentLevel, 0..254. */
  level: number;
  /** The colour of each gradient stop; they mirror the plain colour when the lamp shows no gradient. */
  stopColors: string[];
  plainHex: string | null;
  plainKelvin: number | null;
}

export type StairsChange = LightChange & { motionSwitch?: boolean };
export type StairsView = LightView & { lockLook: object };

export interface SensorChange {
  holdTime?: number;
  sensitivityMode?: number;
  led?: boolean;
  identify?: true;
}

export interface AcChange {
  onOff?: boolean;
  /** Thermostat SystemMode number. */
  systemMode?: number;
  /** Either occupied setpoint, hundredths of a degree. */
  setpoint?: number;
  fanMode?: FanModeName | number;
  speedSetting?: number | null;
  percentSetting?: number | null;
  rockSetting?: Rock;
  windSetting?: { sleepWind?: boolean; naturalWind?: boolean };
  /** An extras child's OnOff (`quiet`, `powerful`, ...). */
  switch?: { field: string; on: boolean };
  /** The momentary clean child's OnOff. */
  clean?: boolean;
  /** Timer ModeSelect: 0 cancels, n is n*10 minutes. */
  offTimerMode?: number;
  onTimerMode?: number;
  /** An "off in N" preset child's OnOff. */
  preset?: { minutes: number; on: boolean };
}

// -- small mappings ----------------------------------------------------------------

const clamp = (v: number, lo: number, hi: number): number => Math.min(hi, Math.max(lo, v));

const POWER_ON: Record<number, PowerOnBehavior> = { 0: "off", 1: "on", 2: "toggle" };
const IDENTIFY_EFFECTS: Record<number, IdentifyEffect> = {
  0: "blink",
  1: "breathe",
  2: "okay",
  11: "channel_change",
  254: "finish_effect",
  255: "stop_effect",
};
const GRADIENT_STYLES: GradientStyle[] = ["linear", "scattered", "mirrored"];
const MOTION_SENSITIVITIES = ["low", "medium", "high", "very_high", "max"] as const;
const AC_SWITCH_FIELDS = ["quiet", "sleep", "powerful", "econo", "breeze", "display", "ion"] as const;

/** Matter Identify effect id to Casatron's `identify_effect`, or null. */
export const identifyEffectName = (id: number): IdentifyEffect | null => IDENTIFY_EFFECTS[id] ?? null;

const kelvinOf = (mireds: number): number => clamp(miredsToKelvin(mireds), 1000, 10000);

function hexOf(c: LightColor): string {
  switch (c.mode) {
    case "hs": return hsToHex(c.hue, c.saturation);
    case "ehs": return enhancedHsToHex(c.enhancedHue, c.saturation);
    case "xy": return xyToHex(c.x, c.y);
    case "ct": return kelvinToHex(kelvinOf(c.mireds));
  }
}

const isHex = (s: unknown): s is string => typeof s === "string" && /^#[0-9a-fA-F]{6}$/.test(s);

/** The colour a stop with no colour of its own shows: the lamp's plain colour or white. */
function plainOf(view: LightView): string {
  if (isHex(view.plainHex)) return view.plainHex.toLowerCase();
  return kelvinToHex(view.plainKelvin ?? 2700);
}

/** All N stops: the view's, with `edits` (1-based) applied; never a short list. */
function gradientOf(view: LightView, edits: Map<number, LightColor>): string[] | null {
  const valid = [...edits].filter(([i]) => Number.isInteger(i) && i >= 1 && i <= 9);
  if (valid.length === 0) return null;
  const n = clamp(Math.max(view.stopColors.length, ...valid.map(([i]) => i)), 2, 9);
  const plain = plainOf(view);
  const out = Array.from({ length: n }, (_, i) => {
    const c = view.stopColors[i];
    return isHex(c) ? c.toLowerCase() : plain;
  });
  for (const [i, c] of valid) out[i - 1] = hexOf(c);
  return out;
}

/** The effect a change selects: a name, "none", or null when it selects nothing that exists. */
function effectOf(change: LightChange, view: LightView): string | null | undefined {
  if (change.effectMode !== undefined) {
    if (change.effectMode === 0) return "none";
    return view.effects[change.effectMode - 1] ?? null;
  }
  if (change.colorLoop !== undefined) return change.colorLoop ? "colorloop" : "none";
  return undefined;
}

/** The lamp settings a change carries (the same keys on /set and the stairs `strip`). */
function settingsOf(change: LightChange): Record<string, unknown> {
  const s: Record<string, unknown> = {};
  if (change.startUpOnOff !== undefined) {
    const b = change.startUpOnOff === null ? "previous" : POWER_ON[change.startUpOnOff];
    if (b !== undefined) s.power_on_behavior = b;
  }
  if (change.startUpLevel != null) s.power_on_brightness_pct = levelToPct(change.startUpLevel);
  if (change.startUpMireds != null) s.power_on_kelvin = kelvinOf(change.startUpMireds);
  if (change.identify === true) s.identify = true;
  if (change.identifyEffect !== undefined) {
    const e = identifyEffectName(change.identifyEffect);
    if (e !== null) s.identify_effect = e;
  }
  if (change.effectSpeedMode !== undefined) s.effect_speed = clamp(Math.round(change.effectSpeedMode), 0, 100) / 100;
  if (change.effectColor !== undefined) s.effect_color = hexOf(change.effectColor);
  if (change.gradientStyleMode !== undefined) {
    const st = GRADIENT_STYLES[change.gradientStyleMode];
    if (st !== undefined) s.gradient_style = st;
  }
  if (change.gradientScaleMode !== undefined) s.gradient_scale = clamp(Math.round(change.gradientScaleMode), 0, 248) * 0.125;
  if (change.gradientOffsetMode !== undefined) s.gradient_offset = clamp(Math.round(change.gradientOffsetMode), 0, 248) * 0.125;
  return s;
}

/** A change's stop edit, split from the change (a stop's colour is not the lamp's colour). */
function splitStop<C extends LightChange>(change: C): { rest: C; stops: Map<number, LightColor> } {
  const stops = new Map<number, LightColor>();
  if (change.stop === undefined) return { rest: change, stops };
  const { stop, color, ...rest } = change;
  if (color !== undefined) stops.set(stop.index, color);
  return { rest: rest as C, stops };
}

const LOOK_KEYS = ["color", "effectMode", "colorLoop"] as const;
const hasLook = (c: LightChange, stops: Map<number, LightColor>): boolean =>
  stops.size > 0 || c.level !== undefined || LOOK_KEYS.some((k) => c[k] !== undefined);

// -- body builders ---------------------------------------------------------------------

function buildLight(change: LightChange, stops: Map<number, LightColor>, view: LightView): LightSetBody | null {
  const body: LightSetBody = {};
  const off = change.onOff === false;
  if (change.onOff !== undefined) body.state = off ? "off" : "on";
  // Off cannot be combined with a look on /set; off wins.
  if (!off) {
    const gradient = gradientOf(view, stops);
    const effect = effectOf(change, view);
    if (gradient !== null) body.gradient = gradient;
    else if (change.color !== undefined) {
      body.color = change.color.mode === "ct" ? { kelvin: kelvinOf(change.color.mireds) } : { hex: hexOf(change.color) };
    } else if (effect !== undefined && effect !== null) body.effect = effect;
    // An effect's brightness is the endpoint's level (spec 6.1); "none" takes none.
    if (body.effect !== undefined && body.effect !== "none") body.brightness_pct = levelToPct(change.level ?? view.level);
    else if (body.effect === undefined && change.level !== undefined) body.brightness_pct = levelToPct(change.level);
  }
  const looks = body.state !== undefined || body.gradient !== undefined || body.color !== undefined
    || body.effect !== undefined || body.brightness_pct !== undefined;
  if (looks && change.transitionDs !== undefined) body.transition_s = clamp(change.transitionDs, 0, 3000) / 10;
  Object.assign(body, settingsOf(change));
  if (Object.keys(body).length === 0) return null;
  return view.lightName === null ? body : { lights: [view.lightName], ...body };
}

/** The body of `POST /api/lights/{group}/set` for one change; null when nothing in it maps. */
export function lightBody(change: LightChange, view: LightView): LightSetBody | null {
  const { rest, stops } = splitStop(change);
  return buildLight(rest, stops, view);
}

type LookJson = { kind: string; brightness_pct: number; [field: string]: unknown };

const LOOK_FIELD: Record<string, string> = { white: "kelvin", color: "color", effect: "effect", gradient: "colors" };

/** The stairs lock look with the changed field (spec 6.2), or null if the change selects nothing. */
function lockLookOf(change: StairsChange, stops: Map<number, LightColor>, view: StairsView): LookJson | null {
  const cur = view.lockLook as Partial<LookJson>;
  const kind = typeof cur.kind === "string" && cur.kind in LOOK_FIELD ? cur.kind : "white";
  const bri = change.level !== undefined
    ? levelToPct(change.level)
    : typeof cur.brightness_pct === "number" ? cur.brightness_pct : levelToPct(view.level);
  const look = (k: string, value: unknown): LookJson => ({ kind: k, brightness_pct: bri, [LOOK_FIELD[k]!]: value });
  const plain = (): LookJson =>
    kind !== "effect" && cur[LOOK_FIELD[kind]!] !== undefined
      ? look(kind, cur[LOOK_FIELD[kind]!])
      : isHex(view.plainHex) ? look("color", view.plainHex.toLowerCase()) : look("white", view.plainKelvin ?? 2700);

  const gradient = gradientOf(view, stops);
  if (gradient !== null) return look("gradient", gradient);
  if (change.color !== undefined) {
    return change.color.mode === "ct" ? look("white", miredsToKelvin(change.color.mireds)) : look("color", hexOf(change.color));
  }
  const effect = effectOf(change, view);
  if (effect === null) return null;
  if (effect === "none") return plain();
  if (effect !== undefined) return look("effect", effect);
  if (change.level !== undefined) {
    // A level alone keeps the look's kind and value, effects included.
    const value = cur[LOOK_FIELD[kind]!];
    return value !== undefined ? look(kind, value) : plain();
  }
  return null;
}

function buildStairs(change: StairsChange, stops: Map<number, LightColor>, view: StairsView): object | null {
  const body: Record<string, unknown> = {};
  const look = hasLook(change, stops) ? lockLookOf(change, stops, view) : null;
  if (change.onOff === false) body.mode = "off";
  else if (change.motionSwitch !== undefined) body.mode = change.motionSwitch ? "auto" : "off";
  else if (change.onOff === true || look !== null) body.mode = "on";
  if (look !== null && change.onOff !== false) body.lock_look = look;
  const strip = settingsOf(change);
  if (Object.keys(strip).length > 0) body.strip = strip;
  return Object.keys(body).length === 0 ? null : body;
}

/** The body of `POST /api/motion/{id}/settings` for the stairs strip (spec 6.2); null when nothing maps. */
export function stairsBody(change: StairsChange, view: StairsView): object | null {
  const { rest, stops } = splitStop(change);
  return buildStairs(rest, stops, view);
}

/** The body of `POST /api/sensors/{id}/settings`; null when nothing maps. */
export function sensorBody(change: SensorChange): object | null {
  const body: Record<string, unknown> = {};
  if (change.holdTime !== undefined) body.occupancy_timeout = clamp(Math.round(change.holdTime), 0, 65535);
  if (change.sensitivityMode !== undefined) {
    const s = MOTION_SENSITIVITIES[change.sensitivityMode];
    if (s !== undefined) body.motion_sensitivity = s;
  }
  if (change.led !== undefined) body.led_indication = change.led;
  if (change.identify === true) body.identify = true;
  return Object.keys(body).length === 0 ? null : body;
}

const timerMinutes = (mode: number): number => clamp(Math.round(mode), 0, 144) * 10;

/** The AC command fields for a change; null when any part of it has no native
 *  meaning (FanMode Off, SystemMode Sleep, a preset switched off, ...). */
export function acFields(change: AcChange, speedMax: number): Partial<AcBody> | null {
  const max = speedMax >= 4 ? 4 : 3;
  const f: Partial<AcBody> = {};
  if (change.onOff !== undefined) {
    if (change.onOff) f.power = "on";
    else f.mode = "off";
  }
  if (change.systemMode !== undefined) {
    const m = systemModeToMode(change.systemMode);
    if (m === null) return null;
    f.mode = m;
  }
  if (change.setpoint !== undefined) f.target_c = centiToWholeC(change.setpoint);
  // FanMode Off, speed 0 and percent 0 are fan-off, which the AC does not have.
  const fans: (Fan | null)[] = [];
  if (change.fanMode !== undefined) fans.push(fanFromFanMode(change.fanMode));
  if (change.speedSetting !== undefined) fans.push(change.speedSetting === null ? null : fanFromSpeed(change.speedSetting, max));
  if (change.percentSetting !== undefined) fans.push(change.percentSetting === null ? null : fanFromPercent(change.percentSetting, max));
  for (const fan of fans) {
    if (fan === null) return null;
    f.fan = fan;
  }
  if (change.rockSetting !== undefined) f.swing = rockToSwing(change.rockSetting);
  if (change.windSetting !== undefined) f.sleep = change.windSetting.sleepWind === true;
  if (change.switch !== undefined) {
    const field = AC_SWITCH_FIELDS.find((k) => k === change.switch!.field);
    if (field === undefined) return null;
    f[field] = change.switch.on;
  }
  if (change.clean !== undefined) {
    if (!change.clean) return null;
    f.clean_toggle = true;
  }
  if (change.offTimerMode !== undefined) f.off_timer_min = timerMinutes(change.offTimerMode);
  if (change.onTimerMode !== undefined) f.on_timer_min = timerMinutes(change.onTimerMode);
  if (change.preset !== undefined) {
    if (!change.preset.on) return null;
    f.off_timer_min = change.preset.minutes;
  }
  return Object.keys(f).length === 0 ? null : f;
}

// -- echo guard ---------------------------------------------------------------------------

/** Which endpoints the feed must leave alone for now (spec 9.7). */
export class EchoGuard {
  #timers: Timers;
  #onExpire: ((endpointId: string) => void) | undefined;
  #holds = new Map<string, { until: number; handle: unknown }>();

  /** `onExpire` (optional) is called when a hold runs out on its own, not on `release`,
   *  so the owner can re-apply a feed it skipped while the endpoint was held. */
  constructor(timers: Timers, onExpire?: (endpointId: string) => void) {
    this.#timers = timers;
    this.#onExpire = onExpire;
  }

  /** Hold `endpointId` for `ms` from now (replacing any hold it has). */
  hold(endpointId: string, ms: number): void {
    this.release(endpointId);
    const handle = this.#onExpire === undefined
      ? undefined
      : this.#timers.setTimeout(() => {
        this.#holds.delete(endpointId);
        this.#onExpire?.(endpointId);
      }, ms);
    this.#holds.set(endpointId, { until: this.#timers.now() + ms, handle });
  }

  held(endpointId: string): boolean {
    const h = this.#holds.get(endpointId);
    return h !== undefined && this.#timers.now() < h.until;
  }

  release(endpointId: string): void {
    const h = this.#holds.get(endpointId);
    if (h === undefined) return;
    if (h.handle !== undefined) this.#timers.clearTimeout(h.handle);
    this.#holds.delete(endpointId);
  }
}

// -- the router ---------------------------------------------------------------------------

export interface IntentRouterOpts {
  /** Light, stairs and sensor changes for one device gather this long. Default 50. */
  lightGatherMs?: number;
  /** The echo hold for lights, stairs and sensors, from the call. Default 3000. */
  echoMs?: number;
  /** The longest AC hold, waiting for `awaiting` to clear. Default 25000. */
  acEchoMaxMs?: number;
  /** The AC coalescing window. Default 700. */
  acWindowMs?: number;
  log?: (msg: string, err?: unknown) => void;
}

type Kind = "light" | "stairs" | "sensor";

/** One device's gathering burst. `token` marks which burst last wrote each endpoint. */
interface Burst {
  kind: Kind;
  spec: EndpointSpec;
  change: StairsChange & SensorChange;
  stops: Map<number, LightColor>;
  view: StairsView | LightView | null;
  ids: Set<string>;
  held: Set<string>;
  token: object;
}

/** Keys that only trigger something on the device and set no attribute to echo. */
const NO_ECHO = new Set(["identify", "identifyEffect", "transitionDs"]);

const lightGroupOf = (spec: EndpointSpec): string => {
  if (spec.kind === "light_group") return spec.deviceId;
  const slash = spec.deviceId.indexOf("/");
  return slash < 0 ? spec.deviceId : spec.deviceId.slice(0, slash);
};

export class IntentRouter {
  #sink: CommandSink;
  #echo: EchoGuard;
  #restore: (endpointIds: string[]) => void;
  #timers: Timers;
  #gatherMs: number;
  #echoMs: number;
  #acEchoMaxMs: number;
  #log: (msg: string, err?: unknown) => void;
  #coalescer: AcCoalescer<AcCommandResult>;

  #bursts = new Map<string, Burst>();
  /** The burst (light/stairs/sensor) or AC window that last took a write from each endpoint. */
  #latest = new Map<string, object>();
  /** Endpoints in each AC window still waiting for its outcome. */
  #acWindows = new Map<Promise<AcOutcome<AcCommandResult>>, Set<string>>();
  /** Per unit: endpoints whose AC call was sent and that wait for `awaiting` to clear. */
  #acConfirm = new Map<string, Set<string>>();

  constructor(
    sink: CommandSink,
    echo: EchoGuard,
    restore: (endpointIds: string[]) => void,
    timers: Timers,
    opts: IntentRouterOpts = {},
  ) {
    this.#sink = sink;
    this.#echo = echo;
    this.#restore = restore;
    this.#timers = timers;
    this.#gatherMs = opts.lightGatherMs ?? 50;
    this.#echoMs = opts.echoMs ?? 3000;
    this.#acEchoMaxMs = opts.acEchoMaxMs ?? 25000;
    this.#log = opts.log ?? ((msg, err) => console.warn(msg, err ?? ""));
    // Ruling P8: the router owns the coalescer, so it sees each window's outcome.
    this.#coalescer = new AcCoalescer((unit, body) => sink.acCommand(unit, body), timers, opts.acWindowMs ?? 700);
  }

  light(spec: EndpointSpec, change: LightChange, view: LightView): void {
    if (lightBody(change, view) === null) return this.restoreOnly(spec.id);
    this.#gather("light", spec, change, view);
  }

  stairs(spec: EndpointSpec, change: StairsChange, view: StairsView): void {
    if (stairsBody(change, view) === null) return this.restoreOnly(spec.id);
    this.#gather("stairs", spec, change, view);
  }

  sensor(spec: EndpointSpec, change: SensorChange): void {
    if (sensorBody(change) === null) return this.restoreOnly(spec.id);
    this.#gather("sensor", spec, change, null);
  }

  ac(unitId: string, endpointId: string, change: AcChange, speedMax: number): void {
    const fields = acFields(change, speedMax);
    if (fields === null) return this.restoreOnly(endpointId);
    this.#acConfirm.get(unitId)?.delete(endpointId);
    // Held through the window and the call; re-held from the answer.
    this.#echo.hold(endpointId, this.#acEchoMaxMs);
    const window = this.#coalescer.add(unitId, fields);
    this.#latest.set(endpointId, window);
    let ids = this.#acWindows.get(window);
    if (ids === undefined) {
      ids = new Set();
      this.#acWindows.set(window, ids);
      void window.then((o) => this.#acSettled(unitId, window, o));
    }
    ids.add(endpointId);
  }

  /** Called with every feed snapshot of an AC unit, before the held check. */
  acFeedSeen(unitId: string, awaiting: boolean): void {
    if (awaiting) return;
    const ids = this.#acConfirm.get(unitId);
    if (ids === undefined) return;
    this.#acConfirm.delete(unitId);
    for (const id of ids) this.#echo.release(id);
  }

  /** A write with no native meaning: put the feed's values back; no call. */
  restoreOnly(endpointId: string): void {
    this.#restore([endpointId]);
  }

  // -- lights, stairs, sensors --------------------------------------------------------

  #gather(kind: Kind, spec: EndpointSpec, change: StairsChange & SensorChange, view: StairsView | LightView | null): void {
    const key = `${kind}:${spec.deviceId}`;
    let b = this.#bursts.get(key);
    if (b === undefined) {
      b = { kind, spec, change: {}, stops: new Map(), view, ids: new Set(), held: new Set(), token: {} };
      this.#bursts.set(key, b);
      this.#timers.setTimeout(() => this.#flush(key), this.#gatherMs);
    }
    b.spec = spec;
    b.view = view;
    merge(b, change);
    b.ids.add(spec.id);
    this.#latest.set(spec.id, b.token);
    if (Object.entries(change).some(([k, v]) => v !== undefined && !NO_ECHO.has(k))) {
      b.held.add(spec.id);
      this.#echo.hold(spec.id, this.#echoMs);
    }
  }

  #flush(key: string): void {
    const b = this.#bursts.get(key);
    if (b === undefined) return;
    this.#bursts.delete(key);
    const ids = [...b.ids];
    let call: () => Promise<void>;
    let body: object | null;
    if (b.kind === "light") {
      const lb = buildLight(b.change, b.stops, b.view as LightView);
      body = lb;
      call = () => this.#sink.lightSet(lightGroupOf(b.spec), lb!);
    } else if (b.kind === "stairs") {
      body = buildStairs(b.change, b.stops, b.view as StairsView);
      call = () => this.#sink.motionSettings(b.spec.deviceId, body!);
    } else {
      body = sensorBody(b.change);
      call = () => this.#sink.sensorSettings(b.spec.deviceId, body!);
    }
    if (body === null) {
      this.#failed(b.token, ids, null);
      return;
    }
    for (const id of b.held) this.#echo.hold(id, this.#echoMs);
    let p: Promise<void>;
    try {
      p = call();
    } catch (err) {
      p = Promise.reject(err);
    }
    p.then(
      () => {
        for (const id of ids) if (this.#latest.get(id) === b.token) this.#latest.delete(id);
      },
      (err: unknown) => this.#failed(b.token, ids, err),
    );
  }

  /** Release and restore the endpoints whose latest write was in `token`'s burst or window. */
  #failed(token: object, ids: Iterable<string>, err: unknown): void {
    const mine = this.#mine(token, ids);
    if (mine.length === 0) return;
    if (err !== null) this.#log(`casatron call failed; restoring ${mine.join(", ")}`, err);
    for (const id of mine) this.#echo.release(id);
    this.#restore(mine);
  }

  #mine(token: object, ids: Iterable<string>): string[] {
    const mine: string[] = [];
    for (const id of ids) {
      if (this.#latest.get(id) !== token) continue;
      this.#latest.delete(id);
      mine.push(id);
    }
    return mine;
  }

  // -- AC ---------------------------------------------------------------------------------

  #acSettled(unitId: string, window: Promise<AcOutcome<AcCommandResult>>, o: AcOutcome<AcCommandResult>): void {
    const ids = this.#acWindows.get(window) ?? new Set<string>();
    this.#acWindows.delete(window);
    if (!o.ok) {
      this.#failed(window, ids, o.skipped ? null : o.error);
      return;
    }
    if (!o.result.sent || o.result.reason === "stored" || o.result.reason === "no change") {
      // Casatron stored it or it changed nothing: nothing will confirm it.
      this.#failed(window, ids, null);
      return;
    }
    const mine = this.#mine(window, ids);
    if (mine.length === 0) return;
    let waiting = this.#acConfirm.get(unitId);
    if (waiting === undefined) {
      waiting = new Set();
      this.#acConfirm.set(unitId, waiting);
    }
    for (const id of mine) {
      this.#echo.hold(id, this.#acEchoMaxMs);
      waiting.add(id);
    }
  }
}

/** Merge a change into a burst: the last value of each field wins, and the
 *  last look wins (a colour, an effect, a colour loop and gradient stops
 *  replace each other; a level goes with any of them). */
function merge(b: Burst, change: StairsChange & SensorChange): void {
  const { rest, stops } = splitStop(change);
  const into = b.change as Record<string, unknown>;
  if (stops.size > 0 || LOOK_KEYS.some((k) => rest[k] !== undefined)) {
    for (const k of LOOK_KEYS) delete into[k];
    if (stops.size === 0) b.stops.clear();
  }
  for (const [i, c] of stops) b.stops.set(i, c);
  if (rest.motionSwitch !== undefined) delete into.onOff;
  if (rest.onOff !== undefined) delete into.motionSwitch;
  for (const [k, v] of Object.entries(rest)) if (v !== undefined) into[k] = v;
}

// The AC (spec 6.5): a Room Air Conditioner endpoint (OnOff, Thermostat with
// Heating, Cooling and AutoMode, FanControl with speed, rock and wind) and its
// parts: an On/Off Plug-in Unit per on/off extra (quiet, powerful, ...), the
// momentary clean switch, the "Off timer" and "On timer" Mode Selects and the
// optional "off in N" preset switches. They are children of the AC (composed)
// or their own bridged nodes (flat). Every feature the unit has gets its
// construct (`features`, plan decision 11); none is trimmed.
//
// Loop safety (spec 9): `applyAc` and `primeSystemModes` only call
// `endpoint.set()` and have no router; the Bridge calls `router.acFeedSeen`
// with each snapshot (ruling P8). `wireAc` reaches `router.ac` only from
// listeners whose action context has a remote actor, which a local `set()`
// never has; every AC field goes through the router's 700 ms coalescer.
import { Endpoint } from "@matter/main";
import { BridgedDeviceBasicInformationServer, ThermostatServer } from "@matter/main/behaviors";
import { FanControl, Thermostat } from "@matter/main/clusters";
import { RoomAirConditionerDevice } from "@matter/main/devices";
import {
  fanToAttrs,
  minutesToTimerMode,
  modeToSystemMode,
  swingToRock,
  tempToMeasured,
  timerModes,
  type Fan,
  type Swing,
} from "../convert.ts";
import type { AcChange, IntentRouter } from "../intents.ts";
import type { EndpointSpec } from "../layout.ts";
import { CasatronFanControl } from "../servers.ts";
import { realTimers, type Timers } from "../timers.ts";
import type { AcDevice, AcFields, AcTimer } from "../types.ts";
import {
  applyModeChild,
  applyOnOffChild,
  bridgedInfo,
  buildModeChild,
  buildOnOffChild,
  remote,
  wireModeChild,
  wireOnOffChild,
} from "./common.ts";

// -- endpoint type -------------------------------------------------------------------

const AcThermostat = ThermostatServer.with("Heating", "Cooling", "AutoMode");

/** The AC's main endpoint. RoomAirConditionerDevice brings OnOff and Identify. */
export const AcEndpointDevice = RoomAirConditionerDevice.with(BridgedDeviceBasicInformationServer, AcThermostat, CasatronFanControl);
/** The same for a unit without the sleep function: FanControl's Wind feature
 *  needs at least one wind (strict refuses WindSupport 0), and sleep is its only one. */
const AcNoWindEndpointDevice = RoomAirConditionerDevice.with(
  BridgedDeviceBasicInformationServer,
  AcThermostat,
  CasatronFanControl.with("MultiSpeed", "Auto", "Step", "Rocking"),
);

type AcEp = Endpoint<typeof AcEndpointDevice>;

// -- constants -----------------------------------------------------------------------

const SETPOINT_MIN = 1600;
const SETPOINT_MAX = 3000;
const DEFAULT_SETPOINT = 2400;
const TIMER_MODE_MAX = 144;
/** How long the clean switch shows on after a controller turns it on. */
const CLEAN_MOMENT_MS = 1000;
/** How long `primeSystemModes` shows each mode (spec 13). */
const PRIME_STEP_MS = 500;
/** One field on the wire (plan decision 10): turning one on turns the others off. */
const FAN_SPECIALS = ["powerful", "breeze", "econo"];
/** A part sends no fan field, so the speed range it passes is never read. */
const PART_SPEED_MAX = 3;

/** TagList number of each part (CommonNumberTag); every preset shares one, told apart by its label. */
const SWITCH_TAG: Record<string, number> = { quiet: 1, powerful: 2, econo: 3, breeze: 4, display: 5, ion: 6 };
const PART_TAG: Record<string, number> = { ac_clean: 7, ac_off_timer: 8, ac_on_timer: 9, ac_preset: 10 };
const TIMER_DESCRIPTION: Record<string, string> = { ac_off_timer: "Off timer", ac_on_timer: "On timer" };
const PART_KINDS = new Set(["ac_switch", "ac_clean", "ac_off_timer", "ac_on_timer", "ac_preset"]);

const clamp = (v: number, lo: number, hi: number): number => Math.min(hi, Math.max(lo, v));

/** The SystemMode each AC endpoint shows now, so priming ends on the feed's latest. */
const shownSystemMode = new WeakMap<Endpoint, number>();

// -- the attributes a snapshot shows ---------------------------------------------------

/** What the AC shows: the commanded values while Casatron awaits the node's
 *  confirmation, else the node-confirmed mirror (spec 6.5). */
const sourceOf = (d: AcDevice): AcFields => (d.awaiting ? d.desired : d.state);

const speedMaxOf = (d: AcDevice): 3 | 4 => (d.features.includes("turbo") ? 4 : 3);

const setpointOf = (c: number): number => clamp(Math.round(c * 100), SETPOINT_MIN, SETPOINT_MAX);

function fanAttrs(fan: Fan, speedMax: 3 | 4) {
  const a = fanToAttrs(fan, speedMax);
  return {
    fanMode: FanControl.FanMode[a.fanMode],
    speedSetting: a.speedSetting,
    percentSetting: a.percentSetting,
    speedCurrent: a.speedSetting ?? 0,
    percentCurrent: a.percentSetting ?? 0,
  };
}

const rockOf = (swing: Swing) => ({ ...swingToRock(swing), rockRound: false });

/** The main endpoint's attributes for the known parts of a snapshot; an
 *  unreported field (null) leaves what is shown. */
function mainAttrs(d: AcDevice, speedMax: 3 | 4, sleepWind: boolean) {
  const src = sourceOf(d);
  const onOff: { onOff?: boolean } = {};
  const thermostat: Record<string, number | null> = { localTemperature: tempToMeasured(d.temp_c) };
  let fanControl: Record<string, unknown> = {};
  if (src.mode !== null) {
    onOff.onOff = src.mode !== "off";
    const systemMode = modeToSystemMode(src.mode);
    if (systemMode !== null) thermostat.systemMode = systemMode;
  }
  // The AC has one setpoint; while off it is the one the next power-on uses.
  const target = src.mode === "off" ? d.desired.target_c ?? src.target_c : src.target_c;
  if (target !== null) {
    thermostat.occupiedHeatingSetpoint = setpointOf(target);
    thermostat.occupiedCoolingSetpoint = setpointOf(target);
  }
  if (src.fan !== null) fanControl = fanAttrs(src.fan, speedMax);
  if (src.swing !== null) fanControl.rockSetting = rockOf(src.swing);
  if (src.sleep !== null && sleepWind) fanControl.windSetting = { sleepWind: src.sleep, naturalWind: false };
  return { onOff, thermostat, fanControl };
}

/** A timer's armed duration as a ModeSelect mode; "Off" once it has elapsed. */
function timerMode(t: AcTimer | null, now: number): number {
  if (t === null || t.minutes === null) return 0;
  const at = Date.parse(t.at);
  if (Number.isFinite(at) && at <= now) return 0;
  return clamp(minutesToTimerMode(t.minutes), 0, TIMER_MODE_MAX);
}

/** What a part shows: a switch's OnOff (null leaves it) or a timer's mode. */
function partValue(spec: EndpointSpec, d: AcDevice, now: number): boolean | null | number {
  switch (spec.kind) {
    case "ac_switch": {
      const v = sourceOf(d)[spec.field as keyof AcFields];
      return typeof v === "boolean" ? v : null;
    }
    case "ac_clean": return false;
    case "ac_off_timer": return timerMode(d.off_timer, now);
    case "ac_on_timer": return timerMode(d.on_timer, now);
    case "ac_preset": return timerMode(d.off_timer, now) > 0 && d.off_timer?.minutes === spec.index;
    default: throw new Error(`not an AC part: ${spec.kind}`);
  }
}

const partTag = (spec: EndpointSpec): number => (spec.kind === "ac_switch" ? SWITCH_TAG[spec.field ?? ""] : PART_TAG[spec.kind]) ?? 0;

// -- build ---------------------------------------------------------------------------------

function buildPart(spec: EndpointSpec, d: AcDevice, now: number, flat: boolean): Endpoint {
  // Composed, the part's label is "quiet"; flat, it is already "Bedroom AC quiet".
  const label = flat ? spec.label : `${d.name} ${spec.label}`;
  const value = partValue(spec, d, now);
  const description = TIMER_DESCRIPTION[spec.kind];
  if (description !== undefined) {
    return buildModeChild(spec, { tag: partTag(spec), label, online: d.online, description, modes: timerModes(), mode: value as number, flat });
  }
  return buildOnOffChild(spec, { tag: partTag(spec), label, online: d.online, on: value === true, flat });
}

/** One part (a switch, clean, a timer or a preset) inside its AC, for a part
 *  added to an AC already in place. */
export function buildAcPart(spec: EndpointSpec, d: AcDevice, now: number): Endpoint {
  return buildPart(spec, d, now, false);
}

/** The endpoint for an AC spec: the Room Air Conditioner with its parts
 *  (composed), or one part on its own (flat layout). `now` (ms) decides
 *  whether a timer has elapsed. */
export function buildAc(spec: EndpointSpec, d: AcDevice, now: number = Date.now()): Endpoint {
  if (PART_KINDS.has(spec.kind)) return buildPart(spec, d, now, true);
  const speedMax = speedMaxOf(d);
  const sleepWind = d.features.includes("sleep");
  const a = mainAttrs(d, speedMax, sleepWind);
  const ep = new Endpoint(sleepWind ? AcEndpointDevice : AcNoWindEndpointDevice, {
    id: spec.id,
    bridgedDeviceBasicInformation: bridgedInfo(spec, d.online, true),
    onOff: { onOff: false, ...a.onOff },
    thermostat: {
      controlSequenceOfOperation: Thermostat.ControlSequenceOfOperation.CoolingAndHeating,
      minSetpointDeadBand: 0,
      absMinHeatSetpointLimit: SETPOINT_MIN,
      absMaxHeatSetpointLimit: SETPOINT_MAX,
      minHeatSetpointLimit: SETPOINT_MIN,
      maxHeatSetpointLimit: SETPOINT_MAX,
      absMinCoolSetpointLimit: SETPOINT_MIN,
      absMaxCoolSetpointLimit: SETPOINT_MAX,
      minCoolSetpointLimit: SETPOINT_MIN,
      maxCoolSetpointLimit: SETPOINT_MAX,
      systemMode: Thermostat.SystemMode.Off,
      occupiedHeatingSetpoint: DEFAULT_SETPOINT,
      occupiedCoolingSetpoint: DEFAULT_SETPOINT,
      ...a.thermostat,
    },
    fanControl: {
      fanModeSequence: FanControl.FanModeSequence.OffLowMedHighAuto,
      speedMax,
      rockSupport: { rockUpDown: true, rockLeftRight: true, rockRound: false },
      rockSetting: rockOf("off"),
      ...(sleepWind ? { windSupport: { sleepWind: true, naturalWind: false }, windSetting: { sleepWind: false, naturalWind: false } } : {}),
      ...fanAttrs("auto", speedMax),
      ...a.fanControl,
    },
    parts: spec.children.filter((c) => PART_KINDS.has(c.kind)).map((c) => buildPart(c, d, now, false)),
  });
  shownSystemMode.set(ep, (a.thermostat.systemMode as number | undefined) ?? Thermostat.SystemMode.Off);
  return ep;
}

// -- apply (feed → attributes; local set() only) ----------------------------------------------

async function applyPart(ep: Endpoint, spec: EndpointSpec, d: AcDevice, now: number, flat: boolean): Promise<void> {
  const value = partValue(spec, d, now);
  if (typeof value === "number") return applyModeChild(ep, spec, d.online, value, flat);
  return applyOnOffChild(ep, spec, d.online, value, flat);
}

/** Show an AC snapshot on its endpoint and parts. `now` (ms) decides whether
 *  a timer has elapsed. Local `set()` only: it never reaches the router (spec 9.2). */
export async function applyAc(ep: Endpoint, spec: EndpointSpec, d: AcDevice, now: number): Promise<void> {
  if (PART_KINDS.has(spec.kind)) return applyPart(ep, spec, d, now, true);
  const main = ep as AcEp;
  const f = main.state.fanControl;
  // Without the Wind feature (no sleep function) windSupport is undefined.
  const a = mainAttrs(d, f.speedMax >= 4 ? 4 : 3, f.windSupport?.sleepWind === true);
  await main.set({ bridgedDeviceBasicInformation: bridgedInfo(spec, d.online, true), ...a });
  if (typeof a.thermostat.systemMode === "number") shownSystemMode.set(ep, a.thermostat.systemMode);
  for (const c of spec.children) {
    const child = ep.parts.get(c.id);
    if (child !== undefined && PART_KINDS.has(c.kind)) await applyPart(child, c, d, now, false);
  }
}

/** Show Dry and FanOnly on SystemMode for half a second each, then the mode the
 *  feed shows (spec 13: SmartThings lists a mode only after it was reported).
 *  For first commissioning only. A local `set()` of the attribute: it reaches
 *  neither the router nor the AC (spec 9.1). Rejects if the endpoint goes away
 *  meanwhile; the caller logs it. */
export async function primeSystemModes(ep: Endpoint, timers: Timers = realTimers): Promise<void> {
  const main = ep as AcEp;
  const start = main.state.thermostat.systemMode;
  for (const mode of [Thermostat.SystemMode.Dry, Thermostat.SystemMode.FanOnly]) {
    await main.set({ thermostat: { systemMode: mode } });
    await new Promise<void>((resolve) => timers.setTimeout(resolve, PRIME_STEP_MS));
  }
  await main.set({ thermostat: { systemMode: shownSystemMode.get(ep) ?? start } });
}

// -- wire (controller → router; remote actor only) ----------------------------------------------

/** Wire a part: a switch, clean, a timer or a preset. */
function wirePart(ep: Endpoint, spec: EndpointSpec, router: IntentRouter, timers: Timers): void {
  const send = (change: AcChange, endpointId = spec.id) => router.ac(spec.deviceId, endpointId, change, PART_SPEED_MAX);
  switch (spec.kind) {
    case "ac_switch": {
      const field = spec.field ?? "";
      wireOnOffChild(ep, (on) => {
        if (on && FAN_SPECIALS.includes(field)) {
          // Casatron refuses two specials on in one command: the others go off
          // in the same window, for the ones this unit has (their parts exist).
          const base = spec.id.slice(0, spec.id.length - field.length - 1);
          for (const other of FAN_SPECIALS) {
            if (other !== field && ep.owner?.parts.has(`${base}-${other}`)) send({ switch: { field: other, on: false } });
          }
        }
        send({ switch: { field, on } });
      });
      return;
    }
    case "ac_clean":
      wireOnOffChild(ep, (on) => {
        send({ clean: on });
        // Momentary (plan decision 9): it falls back to off on its own, locally.
        if (on) {
          timers.setTimeout(() => {
            void applyOnOffChild(ep, spec, null, false, false).catch((err: unknown) => console.warn(`clean fallback on ${spec.id}`, err));
          }, CLEAN_MOMENT_MS);
        }
      });
      return;
    case "ac_off_timer":
      wireModeChild(ep, (mode) => send({ offTimerMode: mode }));
      return;
    case "ac_on_timer":
      wireModeChild(ep, (mode) => send({ onTimerMode: mode }));
      return;
    case "ac_preset": {
      const minutes = spec.index ?? 0;
      wireOnOffChild(ep, (on) => send({ preset: { minutes, on } }));
      return;
    }
  }
}

/** Wire an AC endpoint (and its parts) to `router.ac`: power, mode, setpoints,
 *  fan, rock, wind, the switches, clean, timers and presets. Every listener is
 *  behind `hasRemoteActor`, so only a controller's change reaches the router.
 *  `timers` runs the clean switch's fall back to off. */
export function wireAc(ep: Endpoint, spec: EndpointSpec, router: IntentRouter, timers: Timers = realTimers): void {
  if (PART_KINDS.has(spec.kind)) return wirePart(ep, spec, router, timers);
  const main = ep as AcEp;
  const send = (change: AcChange) => router.ac(spec.deviceId, spec.id, change, main.state.fanControl.speedMax);
  const ev = main.events;
  ev.onOff.onOff$Changed.on(remote((v: boolean) => send({ onOff: v })));
  ev.thermostat.systemMode$Changed.on(remote((v: number) => send({ systemMode: v })));
  // Thermostat may move the other setpoint in the same write (deadband 0): both carry the value.
  ev.thermostat.occupiedCoolingSetpoint$Changed.on(remote((v: number) => send({ setpoint: v })));
  ev.thermostat.occupiedHeatingSetpoint$Changed.on(remote((v: number) => send({ setpoint: v })));
  ev.fanControl.fanMode$Changed.on(remote((v: number) => send({ fanMode: v })));
  ev.fanControl.speedSetting$Changed.on(remote((v: number | null) => send({ speedSetting: v })));
  ev.fanControl.percentSetting$Changed.on(remote((v: number | null) => send({ percentSetting: v })));
  ev.fanControl.rockSetting$Changed.on(remote((v: FanControl.Rock) =>
    send({ rockSetting: { rockUpDown: v.rockUpDown === true, rockLeftRight: v.rockLeftRight === true } })));
  // Absent without the Wind feature (a unit without the sleep function).
  ev.fanControl.windSetting$Changed?.on(remote((v: FanControl.Wind) => send({ windSetting: { sleepWind: v.sleepWind, naturalWind: v.naturalWind } })));
  for (const c of spec.children) {
    const child = ep.parts.get(c.id);
    if (child !== undefined && PART_KINDS.has(c.kind)) wirePart(child, c, router, timers);
  }
}

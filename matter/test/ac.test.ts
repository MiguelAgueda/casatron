import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { after, afterEach, before, test } from "node:test";
import type { Endpoint } from "@matter/main";
import type { AcCommandResult, CommandSink } from "../src/commands.ts";
import { applyAc, buildAc, primeSystemModes, wireAc } from "../src/devices/ac.ts";
import { EchoGuard, IntentRouter } from "../src/intents.ts";
import { planEndpoints, type EndpointSpec } from "../src/layout.ts";
import type { AcBody, AcDevice, AcFields, Feed } from "../src/types.ts";
import { FakeTimers } from "./fake-timers.ts";
import { actAsController, closeTestNode, makeTestNode, type TestNode } from "./helpers.ts";

// -- fixtures ---------------------------------------------------------------------------

const FEED: Feed = JSON.parse(readFileSync(new URL("./fixtures/feed.json", import.meta.url), "utf8"));
const UNIT = "casita-1";
const AC_ID = "ac-casita-1";
const ALL_FEATURES = ["turbo", "quiet", "sleep", "powerful", "econo", "breeze", "display", "ion", "clean", "on_timer", "off_timer"];
const NOW = Date.parse("2026-11-30T12:00:00Z");
const LATER = new Date(NOW + 60 * 60_000).toISOString();
const EARLIER = new Date(NOW - 60_000).toISOString();

const fields = (over: Partial<AcFields> = {}): AcFields => ({
  mode: "cool",
  target_c: 24,
  fan: "medium",
  swing: "vertical",
  quiet: false,
  sleep: false,
  powerful: false,
  econo: false,
  breeze: false,
  display: false,
  ion: false,
  ...over,
});

const acDev = (over: Partial<AcDevice> = {}): AcDevice => ({
  ...(structuredClone(FEED.devices.find((d) => d.id === UNIT)) as AcDevice),
  state: fields(),
  desired: fields(),
  ...over,
});

const specsOf = (d: AcDevice, layout: "composed" | "flat" = "composed"): EndpointSpec[] =>
  planEndpoints({ ...FEED, layout, devices: [d] });
const acSpec = (d: AcDevice = acDev()): EndpointSpec => specsOf(d)[0]!;

/** A router that records every call made on it. */
function recordingRouter() {
  const calls: { method: string; args: unknown[] }[] = [];
  const router = new Proxy({} as IntentRouter, {
    get: (_t, method: string) => (...args: unknown[]) => {
      calls.push({ method, args });
    },
  });
  return { router, calls };
}

/** A real router over a recording sink and restore callback, on fake timers. */
function realRouter(result: AcCommandResult = { sent: true, reason: "sent" }) {
  const timers = new FakeTimers();
  const bodies: { id: string; body: AcBody }[] = [];
  const restored: string[][] = [];
  let other = 0;
  const sink: CommandSink = {
    lightSet: async () => void other++,
    motionSettings: async () => void other++,
    sensorSettings: async () => void other++,
    acCommand: async (id, body) => {
      bodies.push({ id, body });
      return result;
    },
  };
  const router = new IntentRouter(sink, new EchoGuard(timers), (ids) => restored.push(ids), timers);
  const routed: string[] = [];
  for (const m of ["light", "stairs", "sensor", "ac", "acFeedSeen", "restoreOnly"] as const) {
    const orig = (router[m] as (...a: unknown[]) => unknown).bind(router);
    (router as unknown as Record<string, unknown>)[m] = (...a: unknown[]) => {
      routed.push(m);
      return orig(...a);
    };
  }
  return { timers, router, bodies, restored, routed, other: () => other };
}

const remoteCtx = { subject: 1 };
const settle = () => new Promise<void>((r) => setImmediate(r));
const FAN_EVENTS = { fanControl: ["fanMode", "percentSetting", "speedSetting"] };

// -- one in-process node for the file -------------------------------------------------

let t: TestNode;
let added: Endpoint[] = [];

before(async () => {
  t = await makeTestNode();
});

after(async () => {
  await closeTestNode(t);
});

afterEach(async () => {
  for (const ep of added.reverse()) await ep.delete();
  added = [];
});

async function add(ep: Endpoint): Promise<any> {
  await t.aggregator.add(ep);
  added.push(ep);
  return ep;
}

const types = (ep: any): number[] => ep.state.descriptor.deviceTypeList.map((d: { deviceType: number }) => d.deviceType);
const tags = (ep: any) => ep.state.descriptor.tagList.map((x: { namespaceId: number; tag: number; label: string }) => [x.namespaceId, x.tag, x.label]);
const part = (ep: any, suffix: string): any => ep.parts.get(`${AC_ID}-${suffix}`);
const fan = (ep: any) => {
  const f = ep.state.fanControl;
  return [f.fanMode, f.speedSetting, f.percentSetting, f.speedCurrent, f.percentCurrent];
};
const setpoints = (ep: any) => [ep.state.thermostat.occupiedHeatingSetpoint, ep.state.thermostat.occupiedCoolingSetpoint];

// -- build ----------------------------------------------------------------------------

test("test_ac_builds_strict_with_parts", async () => {
  const d = acDev();
  const spec = acSpec(d);
  assert.deepEqual(d.features, ["turbo", "quiet", "sleep", "on_timer", "off_timer"], "the fixture has the default features");
  const ep = await add(buildAc(spec, d, NOW));

  assert.equal(ep.id, AC_ID);
  assert.deepEqual([...ep.parts].map((p: Endpoint) => p.id), [
    `${AC_ID}-quiet`, `${AC_ID}-off-timer`, `${AC_ID}-on-timer`, `${AC_ID}-off-in-120`,
  ]);
  assert.ok(types(ep).includes(0x0072), `deviceTypeList ${types(ep)}`);
  const info = ep.state.bridgedDeviceBasicInformation;
  assert.deepEqual([info.nodeLabel, info.uniqueId, info.reachable], ["Bedroom", UNIT, true]);

  const th = ep.state.thermostat;
  assert.equal(th.controlSequenceOfOperation, 4);
  assert.equal(th.minSetpointDeadBand, 0);
  assert.deepEqual(
    [th.absMinHeatSetpointLimit, th.absMaxHeatSetpointLimit, th.minHeatSetpointLimit, th.maxHeatSetpointLimit],
    [1600, 3000, 1600, 3000],
  );
  assert.deepEqual(
    [th.absMinCoolSetpointLimit, th.absMaxCoolSetpointLimit, th.minCoolSetpointLimit, th.maxCoolSetpointLimit],
    [1600, 3000, 1600, 3000],
  );
  assert.equal(th.systemMode, 3);
  assert.deepEqual(setpoints(ep), [2400, 2400], "equal setpoints pass strict validation");
  assert.equal(th.localTemperature, 2400);
  assert.equal(ep.state.onOff.onOff, true);

  const f = ep.state.fanControl;
  assert.equal(f.fanModeSequence, 2);
  assert.equal(f.speedMax, 4);
  assert.deepEqual(fan(ep), [2, 2, 50, 2, 50]);
  assert.deepEqual({ ...f.rockSupport }, { rockUpDown: true, rockLeftRight: true, rockRound: false });
  assert.deepEqual({ ...f.rockSetting }, { rockUpDown: true, rockLeftRight: false, rockRound: false });
  assert.deepEqual({ ...f.windSupport }, { sleepWind: true, naturalWind: false });
  assert.deepEqual({ ...f.windSetting }, { sleepWind: false, naturalWind: false });

  const quiet = part(ep, "quiet");
  assert.deepEqual(types(quiet), [0x010a]);
  assert.deepEqual(tags(quiet), [[7, 1, "Bedroom quiet"]]);
  assert.equal(quiet.state.onOff.onOff, false);

  for (const [suffix, description, tag] of [["off-timer", "Off timer", 8], ["on-timer", "On timer", 9]] as const) {
    const timer = part(ep, suffix);
    assert.deepEqual(types(timer), [0x0027]);
    assert.deepEqual(tags(timer), [[7, tag, `Bedroom ${description.toLowerCase()}`]]);
    const ms = timer.state.modeSelect;
    assert.equal(ms.description, description);
    assert.equal(ms.supportedModes.length, 145);
    assert.deepEqual([0, 1, 6, 9, 144].map((i) => ms.supportedModes[i].label), ["Off", "10 min", "1 h", "1 h 30 min", "24 h"]);
    assert.equal(ms.currentMode, 0);
  }

  const preset = part(ep, "off-in-120");
  assert.deepEqual(types(preset), [0x010a]);
  assert.deepEqual(tags(preset), [[7, 10, "Bedroom off in 2 h"]]);
  assert.equal(preset.state.onOff.onOff, false);
});

test("test_ac_builds_every_feature_strict", async () => {
  const d = acDev({ features: ALL_FEATURES, off_timer_presets_min: [30, 120] });
  const ep = await add(buildAc(acSpec(d), d, NOW));
  assert.deepEqual([...ep.parts].map((p: Endpoint) => p.id.slice(AC_ID.length + 1)), [
    "quiet", "powerful", "econo", "breeze", "display", "ion", "clean", "off-timer", "on-timer", "off-in-30", "off-in-120",
  ]);
  assert.deepEqual(
    ["powerful", "econo", "breeze", "display", "ion", "clean"].map((s) => tags(part(ep, s))[0]),
    [[7, 2, "Bedroom powerful"], [7, 3, "Bedroom econo"], [7, 4, "Bedroom breeze"],
      [7, 5, "Bedroom display"], [7, 6, "Bedroom ion"], [7, 7, "Bedroom clean"]],
  );
  assert.equal(part(ep, "clean").state.onOff.onOff, false);
  assert.deepEqual(tags(part(ep, "off-in-30")), [[7, 10, "Bedroom off in 30 min"]]);
});

test("test_ac_without_turbo_or_sleep", async () => {
  const d = acDev({ features: ["quiet"], state: fields({ fan: "high", sleep: true }) });
  const spec = acSpec(d);
  assert.deepEqual(spec.children.map((c) => c.id), [`${AC_ID}-quiet`], "no timers, no presets");
  const ep = await add(buildAc(spec, d, NOW));
  assert.equal(ep.state.fanControl.speedMax, 3);
  assert.deepEqual(fan(ep), [3, 3, 100, 3, 100]);
  // Strict refuses the Wind feature with no wind supported: without sleep there is no Wind.
  assert.equal(ep.state.fanControl.windSupport, undefined);
  assert.equal(ep.state.fanControl.windSetting, undefined);
  await applyAc(ep, spec, acDev({ features: ["quiet"], state: fields({ fan: "low", sleep: true }) }), NOW);
  assert.deepEqual(fan(ep), [1, 1, 33, 1, 33]);
  assert.equal(ep.state.fanControl.windSetting, undefined);
  const rr = realRouter();
  wireAc(ep, spec, rr.router);
  ep.events.fanControl.speedSetting$Changed.emit(3, 1, remoteCtx);
  rr.timers.advance(700);
  assert.deepEqual(rr.bodies, [{ id: UNIT, body: { fan: "high" } }], "speed 3 of 3 is high, not turbo");
});

test("test_ac_flat_layout_builds_strict", async () => {
  const d = acDev({ features: ALL_FEATURES });
  const flat = specsOf(d, "flat");
  assert.equal(flat.length, 11);
  const eps: any[] = [];
  for (const s of flat) eps.push(await add(buildAc(s, d, NOW)));
  assert.equal(eps[0].parts.size, 0);
  const byId = (suffix: string) => eps[flat.findIndex((s) => s.id === `${AC_ID}-${suffix}`)];
  assert.equal(byId("quiet").state.bridgedDeviceBasicInformation.nodeLabel, "Bedroom quiet");
  assert.equal(byId("off-timer").state.modeSelect.description, "Off timer");
  assert.deepEqual(tags(byId("off-timer")), [[7, 8, "Bedroom off timer"]]);

  await applyAc(byId("off-timer"), flat.find((s) => s.id === `${AC_ID}-off-timer`)!,
    acDev({ features: ALL_FEATURES, online: false, off_timer: { at: LATER, minutes: 90 } }), NOW);
  assert.equal(byId("off-timer").state.modeSelect.currentMode, 9);
  assert.equal(byId("off-timer").state.bridgedDeviceBasicInformation.reachable, false);

  const rr = realRouter();
  const quietSpec = flat.find((s) => s.id === `${AC_ID}-quiet`)!;
  wireAc(byId("quiet"), quietSpec, rr.router);
  byId("quiet").events.onOff.onOff$Changed.emit(true, false, remoteCtx);
  rr.timers.advance(700);
  assert.deepEqual(rr.bodies, [{ id: UNIT, body: { quiet: true } }]);

  // Exclusive specials find their siblings next to them under the aggregator.
  rr.bodies.length = 0;
  wireAc(byId("breeze"), flat.find((s) => s.id === `${AC_ID}-breeze`)!, rr.router);
  byId("breeze").events.onOff.onOff$Changed.emit(true, false, remoteCtx);
  rr.timers.advance(700);
  assert.deepEqual(rr.bodies, [{ id: UNIT, body: { powerful: false, econo: false, breeze: true } }]);
});

// -- apply (feed → attributes) --------------------------------------------------------------

test("test_apply_state_vs_desired_while_awaiting", async () => {
  const spec = acSpec();
  const ep = await add(buildAc(spec, acDev(), NOW));
  const desired = fields({ mode: "heat", target_c: 28, fan: "high", swing: "both", quiet: true, sleep: true });
  const state = fields({ mode: "dry", target_c: 18, fan: "low", swing: "horizontal" });

  await applyAc(ep, spec, acDev({ awaiting: true, desired, state, temp_c: 21.37 }), NOW);
  assert.equal(ep.state.onOff.onOff, true);
  assert.equal(ep.state.thermostat.systemMode, 4);
  assert.deepEqual(setpoints(ep), [2800, 2800]);
  assert.equal(ep.state.thermostat.localTemperature, 2137);
  assert.deepEqual(fan(ep), [3, 3, 75, 3, 75]);
  assert.deepEqual({ ...ep.state.fanControl.rockSetting }, { rockUpDown: true, rockLeftRight: true, rockRound: false });
  assert.equal(ep.state.fanControl.windSetting.sleepWind, true);
  assert.equal(part(ep, "quiet").state.onOff.onOff, true);

  await applyAc(ep, spec, acDev({ awaiting: false, desired, state, temp_c: null }), NOW);
  assert.equal(ep.state.thermostat.systemMode, 8);
  assert.deepEqual(setpoints(ep), [1800, 1800]);
  assert.equal(ep.state.thermostat.localTemperature, null, "stale or no source");
  assert.deepEqual(fan(ep), [1, 1, 25, 1, 25]);
  assert.deepEqual({ ...ep.state.fanControl.rockSetting }, { rockUpDown: false, rockLeftRight: true, rockRound: false });
  assert.equal(ep.state.fanControl.windSetting.sleepWind, false);
  assert.equal(part(ep, "quiet").state.onOff.onOff, false);

  // A field the node never reported leaves what is shown.
  const unreported = fields({ mode: null, target_c: null, fan: null, swing: null, quiet: null, sleep: null });
  await applyAc(ep, spec, acDev({ state: unreported, desired: unreported, online: false }), NOW);
  assert.equal(ep.state.thermostat.systemMode, 8);
  assert.deepEqual(setpoints(ep), [1800, 1800]);
  assert.deepEqual(fan(ep), [1, 1, 25, 1, 25]);
  assert.equal(part(ep, "quiet").state.onOff.onOff, false);
  assert.equal(ep.state.bridgedDeviceBasicInformation.reachable, false);

  // fan_only and auto.
  await applyAc(ep, spec, acDev({ state: fields({ mode: "fan_only" }) }), NOW);
  assert.equal(ep.state.thermostat.systemMode, 7);
  await applyAc(ep, spec, acDev({ state: fields({ mode: "auto", target_c: 31 }) }), NOW);
  assert.equal(ep.state.thermostat.systemMode, 1);
  assert.deepEqual(setpoints(ep), [3000, 3000], "clamped to the limits");
});

test("test_apply_fan_turbo_is_high_speed_4_percent_100", async () => {
  const spec = acSpec();
  const ep = await add(buildAc(spec, acDev(), NOW));
  await applyAc(ep, spec, acDev({ state: fields({ fan: "turbo" }) }), NOW);
  assert.deepEqual(fan(ep), [3, 4, 100, 4, 100]);
  await applyAc(ep, spec, acDev({ state: fields({ fan: "auto" }) }), NOW);
  assert.deepEqual(fan(ep), [5, null, null, 0, 0]);
  await applyAc(ep, spec, acDev({ state: fields({ fan: "medium" }) }), NOW);
  assert.deepEqual(fan(ep), [2, 2, 50, 2, 50]);
});

test("test_apply_off_uses_desired_setpoint", async () => {
  const spec = acSpec();
  const ep = await add(buildAc(spec, acDev(), NOW));
  await applyAc(ep, spec, acDev({ state: fields({ mode: "off", target_c: 20 }), desired: fields({ mode: "off", target_c: 26 }) }), NOW);
  assert.equal(ep.state.onOff.onOff, false);
  assert.equal(ep.state.thermostat.systemMode, 0);
  assert.deepEqual(setpoints(ep), [2600, 2600]);
});

test("test_apply_timers_and_presets", async () => {
  const d = acDev({ features: ALL_FEATURES, off_timer_presets_min: [30, 120] });
  const spec = acSpec(d);
  const ep = await add(buildAc(spec, d, NOW));
  const modes = () => [part(ep, "off-timer").state.modeSelect.currentMode, part(ep, "on-timer").state.modeSelect.currentMode];
  const presets = () => [part(ep, "off-in-30").state.onOff.onOff, part(ep, "off-in-120").state.onOff.onOff];

  await applyAc(ep, spec, { ...d, off_timer: { at: LATER, minutes: 120 }, on_timer: { at: LATER, minutes: 480, off_at: null } }, NOW);
  assert.deepEqual(modes(), [12, 48]);
  assert.deepEqual(presets(), [false, true]);

  await applyAc(ep, spec, { ...d, off_timer: { at: LATER, minutes: 30 }, on_timer: null }, NOW);
  assert.deepEqual(modes(), [3, 0]);
  assert.deepEqual(presets(), [true, false]);

  // Elapsed (the feed ticks later than the timer), unknown minutes, out of range.
  await applyAc(ep, spec, { ...d, off_timer: { at: EARLIER, minutes: 30 } }, NOW);
  assert.deepEqual(modes(), [0, 0]);
  assert.deepEqual(presets(), [false, false]);
  await applyAc(ep, spec, { ...d, off_timer: { at: LATER, minutes: null } }, NOW);
  assert.deepEqual(modes(), [0, 0]);
  await applyAc(ep, spec, { ...d, off_timer: { at: LATER, minutes: 5000 } }, NOW);
  assert.deepEqual(modes(), [144, 0]);

  // Extras from the source; clean always shows off.
  await applyAc(ep, spec, { ...d, state: fields({ powerful: true, display: true, ion: true }) }, NOW);
  assert.deepEqual(
    ["quiet", "powerful", "econo", "breeze", "display", "ion", "clean"].map((s) => part(ep, s).state.onOff.onOff),
    [false, true, false, false, true, true, false],
  );
});

// -- wire (controller → router) ---------------------------------------------------------------

test("test_remote_writes_coalesce_into_one_call", async () => {
  const spec = acSpec();
  const ep = await add(buildAc(spec, acDev({ state: fields({ mode: "off" }) }), NOW));
  const rr = realRouter();
  wireAc(ep, spec, rr.router);

  // Local changes route nothing.
  ep.events.onOff.onOff$Changed.emit(true, false, {});
  ep.events.thermostat.systemMode$Changed.emit(3, 0, {});

  ep.events.onOff.onOff$Changed.emit(true, false, remoteCtx);
  ep.events.thermostat.systemMode$Changed.emit(3, 0, remoteCtx);
  ep.events.thermostat.occupiedCoolingSetpoint$Changed.emit(2300, 2400, remoteCtx);
  rr.timers.advance(699);
  assert.deepEqual(rr.bodies, []);
  rr.timers.advance(1);
  assert.deepEqual(rr.bodies, [{ id: UNIT, body: { mode: "cool", target_c: 23 } }]);
  assert.deepEqual(rr.routed, ["ac", "ac", "ac"]);
});

test("test_remote_writes_route_every_ac_field", async () => {
  const spec = acSpec();
  const ep = await add(buildAc(spec, acDev(), NOW));
  const rr = realRouter();
  wireAc(ep, spec, rr.router);
  const window = (fire: () => void): AcBody => {
    rr.bodies.length = 0;
    fire();
    rr.timers.advance(700);
    assert.equal(rr.bodies.length, 1);
    return rr.bodies[0]!.body;
  };
  const ev = ep.events;
  assert.deepEqual(window(() => ev.onOff.onOff$Changed.emit(false, true, remoteCtx)), { mode: "off" });
  assert.deepEqual(window(() => ev.onOff.onOff$Changed.emit(true, false, remoteCtx)), { power: "on" });
  assert.deepEqual(window(() => ev.thermostat.occupiedHeatingSetpoint$Changed.emit(2650, 2400, remoteCtx)), { target_c: 27 });
  assert.deepEqual(window(() => ev.fanControl.fanMode$Changed.emit(1, 2, remoteCtx)), { fan: "low" });
  assert.deepEqual(window(() => ev.fanControl.speedSetting$Changed.emit(4, 2, remoteCtx)), { fan: "turbo" });
  assert.deepEqual(window(() => ev.fanControl.percentSetting$Changed.emit(60, 50, remoteCtx)), { fan: "high" });
  assert.deepEqual(
    window(() => ev.fanControl.rockSetting$Changed.emit({ rockUpDown: false, rockLeftRight: true, rockRound: false }, {}, remoteCtx)),
    { swing: "horizontal" },
  );
  assert.deepEqual(window(() => ev.fanControl.windSetting$Changed.emit({ sleepWind: true, naturalWind: false }, {}, remoteCtx)), { sleep: true });
  assert.deepEqual(window(() => part(ep, "quiet").events.onOff.onOff$Changed.emit(true, false, remoteCtx)), { quiet: true });
  assert.deepEqual(window(() => part(ep, "off-in-120").events.onOff.onOff$Changed.emit(true, false, remoteCtx)), { off_timer_min: 120 });

  // A real command: SetpointRaiseLower moves both setpoints by +1 °C.
  rr.bodies.length = 0;
  await actAsController(ep, (a) => a.thermostat.setpointRaiseLower({ mode: 2, amount: 10 }), {
    thermostat: ["occupiedHeatingSetpoint", "occupiedCoolingSetpoint"],
  });
  rr.timers.advance(700);
  assert.deepEqual(rr.bodies, [{ id: UNIT, body: { target_c: 25 } }]);
  assert.deepEqual(rr.restored, []);
});

test("test_off_timer_mode_maps_to_minutes", async () => {
  const spec = acSpec();
  const ep = await add(buildAc(spec, acDev(), NOW));
  const rr = realRouter();
  wireAc(ep, spec, rr.router);

  await actAsController(part(ep, "off-timer"), (a) => a.modeSelect.changeToMode({ newMode: 12 }));
  assert.equal(part(ep, "off-timer").state.modeSelect.currentMode, 12);
  rr.timers.advance(700);
  assert.deepEqual(rr.bodies, [{ id: UNIT, body: { off_timer_min: 120 } }]);

  // Both timers in one window go out on one frame.
  rr.bodies.length = 0;
  await actAsController(part(ep, "on-timer"), (a) => a.modeSelect.changeToMode({ newMode: 48 }));
  await actAsController(part(ep, "off-timer"), (a) => a.modeSelect.changeToMode({ newMode: 60 }));
  rr.timers.advance(700);
  assert.deepEqual(rr.bodies, [{ id: UNIT, body: { on_timer_min: 480, off_timer_min: 600 } }]);

  // Mode 0 cancels.
  rr.bodies.length = 0;
  part(ep, "off-timer").events.modeSelect.currentMode$Changed.emit(0, 60, remoteCtx);
  rr.timers.advance(700);
  assert.deepEqual(rr.bodies, [{ id: UNIT, body: { off_timer_min: 0 } }]);
});

test("test_fan_mode_off_restores", async () => {
  const spec = acSpec();
  const ep = await add(buildAc(spec, acDev(), NOW));
  const rr = realRouter();
  wireAc(ep, spec, rr.router);
  ep.events.fanControl.fanMode$Changed.emit(0, 2, remoteCtx);
  ep.events.fanControl.speedSetting$Changed.emit(0, 2, remoteCtx);
  ep.events.fanControl.percentSetting$Changed.emit(0, 50, remoteCtx);
  // SystemMode Sleep and a preset switched off mean nothing to the AC either.
  ep.events.thermostat.systemMode$Changed.emit(9, 3, remoteCtx);
  part(ep, "off-in-120").events.onOff.onOff$Changed.emit(false, true, remoteCtx);
  rr.timers.advance(10_000);
  assert.deepEqual(rr.bodies, []);
  assert.deepEqual(rr.restored, [[AC_ID], [AC_ID], [AC_ID], [AC_ID], [`${AC_ID}-off-in-120`]]);
});

test("test_step_moves_speed", async () => {
  const spec = acSpec();
  const ep = await add(buildAc(spec, acDev(), NOW));
  const step = (direction: 0 | 1, wrap = false) =>
    ep.act((a: any) => a.fanControl.step({ direction, wrap, lowestOff: false }));

  assert.equal(ep.state.fanControl.speedSetting, 2);
  await step(0);
  assert.deepEqual(fan(ep).slice(0, 3), [3, 3, 75]);
  await step(0);
  assert.deepEqual(fan(ep).slice(0, 3), [3, 4, 100], "turbo shows FanMode High");
  await step(0);
  assert.equal(ep.state.fanControl.speedSetting, 4, "no wrap: stays at speedMax");
  await step(0, true);
  assert.deepEqual(fan(ep).slice(0, 3), [1, 1, 25], "wrap: back to the lowest");
  await step(1);
  assert.equal(ep.state.fanControl.speedSetting, 1, "lowestOff is ignored: the AC has no fan-off");
  await step(1, true);
  assert.equal(ep.state.fanControl.speedSetting, 4);

  // From auto (no speed), a step starts at the lowest speed.
  await applyAc(ep, spec, acDev({ state: fields({ fan: "auto" }) }), NOW);
  await step(1);
  assert.deepEqual(fan(ep).slice(0, 3), [1, 1, 25]);

  // A controller's Step reaches the router as one fan field: speed 3 → 4 is turbo.
  await applyAc(ep, spec, acDev({ state: fields({ fan: "high" }) }), NOW);
  const rr = realRouter();
  wireAc(ep, spec, rr.router);
  await actAsController(ep, (a) => a.fanControl.step({ direction: 0, wrap: false, lowestOff: true }), FAN_EVENTS);
  rr.timers.advance(700);
  assert.deepEqual(rr.bodies, [{ id: UNIT, body: { fan: "turbo" } }]);
});

test("test_step_without_turbo", async () => {
  const d = acDev({ features: ["quiet"] });
  const spec = acSpec(d);
  const ep = await add(buildAc(spec, d, NOW));
  await ep.act((a: any) => a.fanControl.step({ direction: 0, wrap: false, lowestOff: false }));
  assert.deepEqual(fan(ep).slice(0, 3), [3, 3, 100]);
  const rr = realRouter();
  wireAc(ep, spec, rr.router);
  await actAsController(ep, (a) => a.fanControl.step({ direction: 1, wrap: false, lowestOff: false }), FAN_EVENTS);
  rr.timers.advance(700);
  assert.deepEqual(rr.bodies, [{ id: UNIT, body: { fan: "medium" } }]);
});

test("test_clean_is_momentary", async () => {
  const d = acDev({ features: ALL_FEATURES });
  const spec = acSpec(d);
  const ep = await add(buildAc(spec, d, NOW));
  const rr = realRouter();
  wireAc(ep, spec, rr.router, rr.timers);
  const clean = part(ep, "clean");

  await actAsController(clean, (a) => a.onOff.on());
  assert.equal(clean.state.onOff.onOff, true);
  rr.timers.advance(700);
  assert.deepEqual(rr.bodies, [{ id: UNIT, body: { clean_toggle: true } }]);
  // The fall back is a local set(); wait for it to commit before the endpoint is deleted.
  const fellBack = new Promise<void>((resolve) => clean.events.onOff.onOff$Changed.on((v: boolean) => v || resolve()));
  rr.timers.advance(300);
  await fellBack;
  await settle();
  assert.equal(clean.state.onOff.onOff, false, "falls back to off");
  assert.equal(rr.bodies.length, 1, "falling back is local: no second call");

  // Switching it off is not a command.
  rr.bodies.length = 0;
  clean.events.onOff.onOff$Changed.emit(false, true, remoteCtx);
  rr.timers.advance(5000);
  assert.deepEqual(rr.bodies, []);
  assert.deepEqual(rr.restored, [[`${AC_ID}-clean`]]);
});

test("test_fan_specials_are_exclusive", async () => {
  const d = acDev({ features: ALL_FEATURES });
  const spec = acSpec(d);
  const ep = await add(buildAc(spec, d, NOW));
  const rr = realRouter();
  wireAc(ep, spec, rr.router);

  // Two on within one window: the last one wins, the others go off.
  part(ep, "powerful").events.onOff.onOff$Changed.emit(true, false, remoteCtx);
  part(ep, "econo").events.onOff.onOff$Changed.emit(true, false, remoteCtx);
  rr.timers.advance(700);
  assert.deepEqual(rr.bodies, [{ id: UNIT, body: { powerful: false, breeze: false, econo: true } }]);

  // Off touches nothing else; non-special switches touch nothing else.
  rr.bodies.length = 0;
  part(ep, "econo").events.onOff.onOff$Changed.emit(false, true, remoteCtx);
  part(ep, "ion").events.onOff.onOff$Changed.emit(true, false, remoteCtx);
  rr.timers.advance(700);
  assert.deepEqual(rr.bodies, [{ id: UNIT, body: { econo: false, ion: true } }]);

  // Only the specials the unit has are sent.
  const d2 = acDev({ features: ["powerful", "econo"] });
  const spec2 = acSpec(d2);
  for (const ep2 of added.splice(0)) await ep2.delete();
  const ep2 = await add(buildAc(spec2, d2, NOW));
  const rr2 = realRouter();
  wireAc(ep2, spec2, rr2.router);
  part(ep2, "econo").events.onOff.onOff$Changed.emit(true, false, remoteCtx);
  rr2.timers.advance(700);
  assert.deepEqual(rr2.bodies, [{ id: UNIT, body: { powerful: false, econo: true } }]);
});

// -- loop safety (spec 9) -----------------------------------------------------------------------

test("test_apply_makes_zero_calls", async () => {
  const d = acDev({ features: ALL_FEATURES, off_timer_presets_min: [30, 120] });
  const spec = acSpec(d);
  const ep = await add(buildAc(spec, d, NOW));
  const rr = recordingRouter();
  const real = realRouter();
  wireAc(ep, spec, rr.router, real.timers);
  wireAc(ep, spec, real.router, real.timers);

  const snaps: AcDevice[] = [
    { ...d, awaiting: true, desired: fields({ mode: "heat", target_c: 30, fan: "turbo", swing: "both", quiet: true, sleep: true, powerful: true }) },
    { ...d, awaiting: false, state: fields({ mode: "off", target_c: 16, fan: "auto", swing: "off", econo: true, display: true, ion: true }) },
    { ...d, awaiting: true, state: fields({ mode: "off" }), desired: fields({ mode: "dry", fan: "low", breeze: true }) },
    { ...d, off_timer: { at: LATER, minutes: 120 }, on_timer: { at: LATER, minutes: 60, off_at: LATER } },
    { ...d, off_timer: { at: LATER, minutes: 30 }, on_timer: null, temp_c: null, online: false },
    { ...d, off_timer: { at: EARLIER, minutes: 30 }, state: fields({ mode: "fan_only", fan: "high", swing: "horizontal" }) },
    { ...d, state: fields({ mode: null, target_c: null, fan: null, swing: null, quiet: null, sleep: null }), desired: fields({ mode: null }) },
    { ...d, state: fields({ mode: "auto", target_c: 22 }) },
  ];
  for (const snap of snaps) await applyAc(ep, spec, snap, NOW);
  await settle();
  real.timers.advance(30_000);
  await settle();
  assert.deepEqual(rr.calls, []);
  assert.deepEqual(real.routed, []);
  assert.deepEqual(real.bodies, []);
  assert.deepEqual(real.restored, []);
  assert.equal(real.other(), 0);
});

test("test_prime_system_modes_makes_zero_calls", { timeout: 10_000 }, async () => {
  const spec = acSpec();
  const ep = await add(buildAc(spec, acDev(), NOW));
  const rr = recordingRouter();
  const real = realRouter();
  wireAc(ep, spec, rr.router, real.timers);
  wireAc(ep, spec, real.router, real.timers);
  const seen: number[] = [];
  ep.events.thermostat.systemMode$Changed.on((v: number) => void seen.push(v));

  const timers = new FakeTimers();
  // Each mode is set (and committed) before its 500 ms timer starts, so the
  // timer being scheduled marks the step; ask for it before it can happen.
  let next = timers.nextTimer();
  const nextStep = async () => {
    await next;
    next = timers.nextTimer();
    assert.equal(timers.pending, 1);
  };
  const done = primeSystemModes(ep, timers);
  await nextStep();
  assert.equal(ep.state.thermostat.systemMode, 8, "Dry");
  timers.advance(499);
  await settle();
  assert.equal(ep.state.thermostat.systemMode, 8);
  timers.advance(1);
  await nextStep();
  assert.equal(ep.state.thermostat.systemMode, 7, "FanOnly");
  // A snapshot while priming: priming ends on what the feed shows, not on what it started from.
  await applyAc(ep, spec, acDev({ state: fields({ mode: "heat" }) }), NOW);
  timers.advance(500);
  await done;
  assert.equal(ep.state.thermostat.systemMode, 4);
  assert.deepEqual(seen, [8, 7, 4]);
  assert.equal(ep.state.onOff.onOff, true);

  // Without a snapshot it goes back to where it was.
  seen.length = 0;
  next = timers.nextTimer();
  const again = primeSystemModes(ep, timers);
  for (let i = 0; i < 2; i++) {
    await nextStep();
    timers.advance(500);
  }
  await again;
  assert.deepEqual(seen, [8, 7, 4]);

  real.timers.advance(30_000);
  await settle();
  assert.deepEqual(rr.calls, []);
  assert.deepEqual(real.routed, []);
  assert.deepEqual(real.bodies, []);
  assert.deepEqual(real.restored, []);
});

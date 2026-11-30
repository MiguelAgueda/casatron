import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { after, afterEach, before, test } from "node:test";
import type { Endpoint } from "@matter/main";
import type { CommandSink } from "../src/commands.ts";
import { applyLight, buildLight, wireLight } from "../src/devices/light.ts";
import { hexToHs } from "../src/convert.ts";
import { EchoGuard, IntentRouter, type LightChange, type LightView } from "../src/intents.ts";
import { planEndpoints, type EndpointSpec } from "../src/layout.ts";
import { CasatronIdentify, noteIdentifyEffect, takeIdentifyEffect } from "../src/servers.ts";
import type { Feed, LightDevice, LightGroupDevice, LightSetBody } from "../src/types.ts";
import { FakeTimers } from "./fake-timers.ts";
import { actAsController, closeTestNode, makeTestNode, type TestNode } from "./helpers.ts";

// -- fixtures ---------------------------------------------------------------------------

const FEED: Feed = JSON.parse(readFileSync(new URL("./fixtures/feed.json", import.meta.url), "utf8"));
const device = <T>(id: string): T => structuredClone(FEED.devices.find((d) => d.id === id)) as T;
const specFor = (feed: Feed, deviceId: string): EndpointSpec => {
  const s = planEndpoints(feed).find((x) => x.deviceId === deviceId && (x.kind === "light" || x.kind === "light_group"));
  assert.ok(s, deviceId);
  return s;
};

const FLOOR = "living-room/floor_lamp";
const LAMP_ID = "light-living-room-floor_lamp";
const floorLamp = (over: Partial<LightDevice> = {}): LightDevice => ({ ...device<LightDevice>(FLOOR), ...over });
const floorSpec = (): EndpointSpec => specFor(FEED, FLOOR);

const view = (): LightView => ({
  lightName: "floor_lamp",
  effects: ["candle"],
  level: 127,
  stopColors: Array(5).fill("#ffaa00"),
  plainHex: "#ffaa00",
  plainKelvin: null,
});

/** A router that records every call made on it. */
function recordingRouter() {
  const calls: { method: string; args: unknown[] }[] = [];
  const router = new Proxy({} as IntentRouter, {
    get: (_t, method: string) => (...args: unknown[]) => {
      calls.push({ method, args });
    },
  });
  const lights = () => calls.filter((c) => c.method === "light").map((c) => ({ spec: (c.args[0] as EndpointSpec).id, change: c.args[1] as LightChange }));
  const restores = () => calls.filter((c) => c.method === "restoreOnly").map((c) => c.args[0] as string);
  return { router, calls, lights, restores };
}

/** A real router over a recording sink and restore callback, on fake timers. */
function realRouter() {
  const timers = new FakeTimers();
  const sets: { group: string; body: LightSetBody }[] = [];
  const restored: string[][] = [];
  let sinkCalls = 0;
  const sink: CommandSink = {
    lightSet: async (group, body) => {
      sinkCalls++;
      sets.push({ group, body });
    },
    motionSettings: async () => void sinkCalls++,
    sensorSettings: async () => void sinkCalls++,
    acCommand: async () => {
      sinkCalls++;
      return { sent: true, reason: "sent" };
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
  return { timers, router, sets, restored, routed, sinkCalls: () => sinkCalls };
}

const remoteCtx = { subject: 1 };
const settle = () => new Promise<void>((r) => setImmediate(r));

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

async function addLight(spec: EndpointSpec, d: Parameters<typeof buildLight>[1]): Promise<any> {
  const ep = buildLight(spec, d);
  await t.aggregator.add(ep);
  added.push(ep);
  return ep;
}

// -- build ----------------------------------------------------------------------------

test("test_light_tree_builds_under_strict", async () => {
  const spec = floorSpec();
  const ep = await addLight(spec, floorLamp());
  // partsList fills asynchronously after add (the only real timer in the bridge tests).
  await new Promise((r) => setTimeout(r, 50));

  assert.equal(ep.id, LAMP_ID);
  assert.deepEqual(
    [...ep.parts].map((p: Endpoint) => p.id),
    [
      ...[1, 2, 3, 4, 5].map((n) => `${LAMP_ID}-gradient-${n}`),
      `${LAMP_ID}-effect-speed`,
      `${LAMP_ID}-effect-color`,
      `${LAMP_ID}-gradient-style`,
      `${LAMP_ID}-gradient-scale`,
      `${LAMP_ID}-gradient-offset`,
    ],
  );
  const types = ep.state.descriptor.deviceTypeList.map((d: { deviceType: number }) => d.deviceType);
  assert.ok(types.includes(269) && types.includes(39), `deviceTypeList ${types}`);
  assert.equal(ep.state.descriptor.partsList.length, 10);
  assert.equal(ep.state.bridgedDeviceBasicInformation.nodeLabel, "Floor Lamp");
  assert.equal(ep.state.bridgedDeviceBasicInformation.uniqueId, FLOOR);
  assert.equal(ep.state.identify.identifyType, 1);
  assert.equal(ep.state.colorControl.colorTempPhysicalMinMireds, 153);
  assert.equal(ep.state.colorControl.colorTempPhysicalMaxMireds, 500);
  assert.equal(ep.state.colorControl.coupleColorTempToLevelMinMireds, 153);
  assert.equal(ep.state.colorControl.remainingTime, 0);
  assert.equal(ep.state.modeSelect.description, "Effect");
  assert.deepEqual(ep.state.modeSelect.supportedModes.map((m: { label: string }) => m.label), ["None", "Candle"]);

  const stop2 = ep.parts.get(`${LAMP_ID}-gradient-2`);
  assert.deepEqual(stop2.state.descriptor.tagList.map((x: { namespaceId: number; tag: number; label: string }) => [x.namespaceId, x.tag, x.label]), [[7, 2, "gradient 2"]]);
  assert.equal(stop2.state.descriptor.deviceTypeList[0].deviceType, 269);
  const speed = ep.parts.get(`${LAMP_ID}-effect-speed`);
  assert.equal(speed.state.descriptor.deviceTypeList[0].deviceType, 39);
  assert.equal(speed.state.modeSelect.supportedModes.length, 101);
  assert.equal(speed.state.modeSelect.currentMode, 50);
  const scale = ep.parts.get(`${LAMP_ID}-gradient-scale`);
  assert.equal(scale.state.modeSelect.supportedModes.length, 249);
  assert.equal(scale.state.modeSelect.supportedModes[248].label, "31");
});

test("test_flat_layout_children_are_bridged_nodes_under_strict", async () => {
  const flat = planEndpoints({ ...FEED, layout: "flat" }).filter((s) => s.deviceId === FLOOR);
  assert.equal(flat.length, 11);
  const eps = [];
  for (const s of flat) eps.push(await addLight(s, floorLamp()));
  assert.equal(eps[0].parts.size, 0);
  const stop1 = eps[1];
  assert.equal(stop1.id, `${LAMP_ID}-gradient-1`);
  assert.equal(stop1.state.bridgedDeviceBasicInformation.nodeLabel, "Floor Lamp gradient 1");
  assert.ok(stop1.state.bridgedDeviceBasicInformation.uniqueId.length <= 32);
  assert.notEqual(stop1.state.bridgedDeviceBasicInformation.uniqueId, eps[0].state.bridgedDeviceBasicInformation.uniqueId);

  // Flat parts apply and wire on their own.
  const rr = recordingRouter();
  wireLight(stop1, flat[1]!, rr.router, view);
  await applyLight(stop1, flat[1]!, floorLamp({ gradient: ["#0000ff", "#00ff00", "#ff0000", "#ff0000", "#ff0000"], online: false }));
  assert.equal(stop1.state.colorControl.currentHue, hexToHs("#0000ff").hue);
  assert.equal(stop1.state.bridgedDeviceBasicInformation.reachable, false);
  assert.equal(rr.calls.length, 0);
  stop1.events.colorControl.currentHue$Changed.emit(10, 0, remoteCtx);
  assert.equal(rr.lights()[0]?.change.stop?.index, 1);
});

test("test_group_endpoint_has_no_children_and_union_effects", async () => {
  const group: LightGroupDevice = { ...device<LightGroupDevice>("living-room"), effects: ["candle", "fireplace", "colorloop", "prism"], effect: "prism" };
  const spec = specFor(FEED, "living-room");
  assert.equal(spec.id, "group-living-room");
  const ep = await addLight(spec, group);
  assert.equal(ep.parts.size, 0);
  assert.deepEqual(ep.state.modeSelect.supportedModes.map((m: { label: string; mode: number }) => [m.mode, m.label]), [
    [0, "None"], [1, "Candle"], [2, "Fireplace"], [3, "Colorloop"], [4, "Prism"],
  ]);
  assert.equal(ep.state.modeSelect.currentMode, 4);
  assert.equal(ep.state.bridgedDeviceBasicInformation.nodeLabel, "Living Room");

  const rr = recordingRouter();
  wireLight(ep, spec, rr.router, view);
  ep.events.modeSelect.currentMode$Changed.emit(2, 4, remoteCtx);
  assert.deepEqual(rr.lights(), [{ spec: "group-living-room", change: { effectMode: 2 } }]);
});

// -- apply ----------------------------------------------------------------------------

test("test_apply_sets_attributes", async () => {
  const spec = floorSpec();
  const ep = await addLight(spec, floorLamp());

  await applyLight(ep, spec, floorLamp({ on: true, hex: "#ff0000", kelvin: null, brightness_pct: 40 }));
  assert.equal(ep.state.onOff.onOff, true);
  assert.equal(ep.state.levelControl.currentLevel, 102);
  assert.equal(ep.state.colorControl.colorMode, 0);
  assert.deepEqual([ep.state.colorControl.currentHue, ep.state.colorControl.currentSaturation], [0, 254]);

  await applyLight(ep, spec, floorLamp({ hex: null, kelvin: 2700 }));
  assert.equal(ep.state.colorControl.colorTemperatureMireds, 370);
  assert.equal(ep.state.colorControl.colorMode, 2);

  await applyLight(ep, spec, floorLamp({ effect: "candle" }));
  assert.equal(ep.state.modeSelect.currentMode, 1);
  await applyLight(ep, spec, floorLamp({ effect: "none" }));
  assert.equal(ep.state.modeSelect.currentMode, 0);

  // Off keeps the level; power-on, stops, extras, reachable.
  await applyLight(ep, spec, floorLamp({
    on: false,
    brightness_pct: 40,
    online: false,
    power_on_behavior: "on",
    power_on_brightness_pct: 100,
    power_on_kelvin: 4000,
    gradient: ["#0000ff", "#00ff00", "#ff0000", "#00ffff", "#ff00ff"],
    effect_speed: 0.25,
    effect_color: "#00ff00",
    gradient_style: "mirrored",
    gradient_scale: 1.5,
    gradient_offset: 0.125,
  }));
  assert.equal(ep.state.onOff.onOff, false);
  assert.equal(ep.state.levelControl.currentLevel, 102);
  assert.equal(ep.state.bridgedDeviceBasicInformation.reachable, false);
  assert.equal(ep.state.onOff.startUpOnOff, 1);
  assert.equal(ep.state.levelControl.startUpCurrentLevel, 254);
  assert.equal(ep.state.colorControl.startUpColorTemperatureMireds, 250);
  const part = (suffix: string) => ep.parts.get(`${LAMP_ID}-${suffix}`);
  assert.equal(part("gradient-1").state.colorControl.currentHue, hexToHs("#0000ff").hue);
  assert.equal(part("gradient-2").state.colorControl.currentHue, hexToHs("#00ff00").hue);
  assert.equal(part("gradient-1").state.onOff.onOff, false);
  assert.equal(part("gradient-1").state.levelControl.currentLevel, 102);
  assert.equal(part("effect-speed").state.modeSelect.currentMode, 25);
  assert.equal(part("effect-color").state.colorControl.currentHue, hexToHs("#00ff00").hue);
  assert.equal(part("gradient-style").state.modeSelect.currentMode, 2);
  assert.equal(part("gradient-scale").state.modeSelect.currentMode, 12);
  assert.equal(part("gradient-offset").state.modeSelect.currentMode, 1);

  // A plain colour with no gradient: every stop shows it; a white shows its colour.
  await applyLight(ep, spec, floorLamp({ gradient: null, hex: null, kelvin: 6500 }));
  assert.equal(part("gradient-3").state.colorControl.colorMode, 0);
  assert.notEqual(part("gradient-3").state.colorControl.currentSaturation, 254);

  // colorloop shows on ColorLoopActive too.
  await applyLight(ep, spec, floorLamp({ effect: "colorloop", effects: ["candle", "colorloop"] }));
  assert.equal(ep.state.colorControl.colorLoopActive, 1);
});

test("test_apply_makes_zero_router_calls", async () => {
  const spec = floorSpec();
  const ep = await addLight(spec, floorLamp());
  const rr = recordingRouter();
  wireLight(ep, spec, rr.router, view);
  const real = realRouter();
  wireLight(ep, spec, real.router, view);

  for (const snap of [
    floorLamp({ on: false, hex: "#ff0000", brightness_pct: 10, effect: "candle", power_on_behavior: "off" }),
    floorLamp({ on: true, hex: null, kelvin: 3000, brightness_pct: 90, effect: "none", gradient: ["#000000", "#ffffff", "#ff0000", "#00ff00", "#0000ff"], effect_speed: 1, gradient_style: "scattered", gradient_scale: 31, gradient_offset: 2 }),
    floorLamp({ on: true, hex: "#123456", effect: "colorloop", effects: ["candle", "colorloop"], power_on_behavior: "previous", power_on_kelvin: 2200, power_on_brightness_pct: 5, online: false }),
  ]) {
    await applyLight(ep, spec, snap);
  }
  await settle();
  real.timers.advance(10_000);
  await settle();

  assert.deepEqual(rr.calls, []);
  assert.deepEqual(real.routed, []);
  assert.equal(real.sinkCalls(), 0);
  assert.deepEqual(real.restored, []);
});

// -- controller changes ------------------------------------------------------------------

test("test_remote_change_routes_once", async () => {
  const spec = floorSpec();
  const ep = await addLight(spec, floorLamp({ on: false }));
  const rr = recordingRouter();
  wireLight(ep, spec, rr.router, view);

  ep.events.onOff.onOff$Changed.emit(true, false, remoteCtx);
  assert.deepEqual(rr.lights(), [{ spec: LAMP_ID, change: { onOff: true } }]);

  ep.events.onOff.onOff$Changed.emit(true, false, {});
  assert.equal(rr.calls.length, 1);
});

test("test_transition_captured_from_command", async () => {
  const spec = floorSpec();
  const ep = await addLight(spec, floorLamp());
  const rr = recordingRouter();
  wireLight(ep, spec, rr.router, view);

  // A local act runs the handler (which notes the transition) and makes no call.
  await ep.act((a: any) => a.levelControl.moveToLevel({ level: 90, transitionTime: 25, optionsMask: {}, optionsOverride: {} }));
  assert.equal(rr.calls.length, 0);
  await actAsController(ep, (a) => a.levelControl.moveToLevel({ level: 100, transitionTime: 25, optionsMask: {}, optionsOverride: {} }));
  assert.deepEqual(rr.lights(), [{ spec: LAMP_ID, change: { level: 100, transitionDs: 25 } }]);

  // The note is the command's: a change from another transaction carries none.
  ep.events.levelControl.currentLevel$Changed.emit(110, 100, remoteCtx);
  assert.deepEqual(rr.lights()[1], { spec: LAMP_ID, change: { level: 110 } });

  // Colour commands note theirs too (the switch to colour-temperature mode moves no other attribute here).
  await actAsController(ep, (a) => a.colorControl.moveToColorTemperature({ colorTemperatureMireds: 300, transitionTime: 7, optionsMask: {}, optionsOverride: {} }));
  assert.deepEqual(rr.lights().slice(2), [{ spec: LAMP_ID, change: { color: { mode: "ct", mireds: 300 }, transitionDs: 7 } }]);
});

test("test_look_write_while_off_restores_only", async () => {
  // Ruling T13 3(d): Matter ExecuteIfOff; Casatron cannot pre-stage a look.
  const spec = floorSpec();
  const ep = await addLight(spec, floorLamp({ on: false }));
  const rr = recordingRouter();
  wireLight(ep, spec, rr.router, view);

  await actAsController(ep, (a) => a.levelControl.moveToLevel({ level: 200, transitionTime: 0, optionsMask: { executeIfOff: true }, optionsOverride: { executeIfOff: true } }));
  assert.equal(ep.state.levelControl.currentLevel, 200);
  assert.equal(ep.state.onOff.onOff, false);
  ep.events.colorControl.currentHue$Changed.emit(10, 0, remoteCtx);
  ep.events.colorControl.colorTemperatureMireds$Changed.emit(300, 370, remoteCtx);
  ep.events.modeSelect.currentMode$Changed.emit(1, 0, remoteCtx);
  ep.events.colorControl.colorLoopActive$Changed.emit(1, 0, remoteCtx);
  const stop = ep.parts.get(`${LAMP_ID}-gradient-2`);
  stop.events.colorControl.currentHue$Changed.emit(10, 0, remoteCtx);

  assert.deepEqual(rr.lights(), []);
  assert.deepEqual(rr.restores(), [LAMP_ID, LAMP_ID, LAMP_ID, LAMP_ID, LAMP_ID, `${LAMP_ID}-gradient-2`]);

  // Settings are not looks: they still route while off.
  ep.events.onOff.startUpOnOff$Changed.emit(1, null, remoteCtx);
  assert.deepEqual(rr.lights(), [{ spec: LAMP_ID, change: { startUpOnOff: 1 } }]);
});

test("test_move_to_level_with_on_off_turns_the_lamp_on", async () => {
  const spec = floorSpec();
  const ep = await addLight(spec, floorLamp({ on: false }));
  const real = realRouter();
  wireLight(ep, spec, real.router, view);

  await actAsController(ep, (a) => a.levelControl.moveToLevelWithOnOff({ level: 100, transitionTime: 10, optionsMask: {}, optionsOverride: {} }));
  assert.equal(ep.state.onOff.onOff, true);
  real.timers.advance(50);
  await settle();
  assert.deepEqual(real.sets, [{ group: "living-room", body: { lights: ["floor_lamp"], state: "on", brightness_pct: 39, transition_s: 1 } }]);
  assert.deepEqual(real.restored, []);
});

test("test_move_to_level_with_on_off_to_min_turns_the_lamp_off", async () => {
  const spec = floorSpec();
  const ep = await addLight(spec, floorLamp({ on: true }));
  const real = realRouter();
  wireLight(ep, spec, real.router, view);

  await actAsController(ep, (a) => a.levelControl.moveToLevelWithOnOff({ level: 1, transitionTime: null, optionsMask: {}, optionsOverride: {} }));
  assert.equal(ep.state.onOff.onOff, false);
  real.timers.advance(50);
  await settle();
  assert.deepEqual(real.sets, [{ group: "living-room", body: { lights: ["floor_lamp"], state: "off" } }]);
  assert.deepEqual(real.restored, []);
});

test("test_children_route_to_the_lamp", async () => {
  const spec = floorSpec();
  const ep = await addLight(spec, floorLamp({ on: true }));
  const rr = recordingRouter();
  wireLight(ep, spec, rr.router, view);
  const part = (suffix: string) => ep.parts.get(`${LAMP_ID}-${suffix}`);

  // A stop's colour is that stop's; its OnOff and level are the lamp's.
  await actAsController(part("gradient-3"), (a) => a.colorControl.moveToHueAndSaturation({ hue: 170, saturation: 254, transitionTime: 4, optionsMask: {}, optionsOverride: {} }));
  part("gradient-3").events.onOff.onOff$Changed.emit(false, true, remoteCtx);
  part("gradient-3").events.levelControl.currentLevel$Changed.emit(50, 127, remoteCtx);
  // The effect colour is a setting; its OnOff and level mean nothing.
  await actAsController(part("effect-color"), (a) => a.colorControl.moveToHue({ hue: 85, direction: 0, transitionTime: 0, optionsMask: {}, optionsOverride: {} }));
  part("effect-color").events.onOff.onOff$Changed.emit(false, true, remoteCtx);
  part("effect-color").events.levelControl.currentLevel$Changed.emit(5, 127, remoteCtx);
  // ModeSelect parts.
  part("effect-speed").events.modeSelect.currentMode$Changed.emit(75, 50, remoteCtx);
  part("gradient-style").events.modeSelect.currentMode$Changed.emit(1, 0, remoteCtx);
  part("gradient-scale").events.modeSelect.currentMode$Changed.emit(16, 8, remoteCtx);
  part("gradient-offset").events.modeSelect.currentMode$Changed.emit(3, 0, remoteCtx);

  assert.deepEqual(rr.lights(), [
    { spec: `${LAMP_ID}-gradient-3`, change: { stop: { index: 3 }, color: { mode: "hs", hue: 170, saturation: 254 }, transitionDs: 4 } },
    { spec: `${LAMP_ID}-gradient-3`, change: { onOff: false } },
    { spec: `${LAMP_ID}-gradient-3`, change: { level: 50 } },
    { spec: `${LAMP_ID}-effect-color`, change: { effectColor: { mode: "hs", hue: 85, saturation: 254 }, transitionDs: 0 } },
    { spec: `${LAMP_ID}-effect-speed`, change: { effectSpeedMode: 75 } },
    { spec: `${LAMP_ID}-gradient-style`, change: { gradientStyleMode: 1 } },
    { spec: `${LAMP_ID}-gradient-scale`, change: { gradientScaleMode: 16 } },
    { spec: `${LAMP_ID}-gradient-offset`, change: { gradientOffsetMode: 3 } },
  ]);
  assert.deepEqual(rr.restores(), [`${LAMP_ID}-effect-color`, `${LAMP_ID}-effect-color`]);
});

test("test_main_endpoint_writes_route", async () => {
  const spec = floorSpec();
  const ep = await addLight(spec, floorLamp({ on: true }));
  const rr = recordingRouter();
  wireLight(ep, spec, rr.router, view);

  await actAsController(ep, (a) => a.colorControl.moveToColor({ colorX: 20000, colorY: 10000, transitionTime: 0, optionsMask: {}, optionsOverride: {} }));
  ep.events.modeSelect.currentMode$Changed.emit(1, 0, remoteCtx);
  ep.events.colorControl.colorLoopActive$Changed.emit(1, 0, remoteCtx);
  ep.events.levelControl.startUpCurrentLevel$Changed.emit(200, null, remoteCtx);
  ep.events.colorControl.startUpColorTemperatureMireds$Changed.emit(250, null, remoteCtx);
  ep.events.identify.identifyTime$Changed.emit(5, 0, remoteCtx);
  ep.events.identify.identifyTime$Changed.emit(0, 5, remoteCtx);
  // Options writes SmartThings makes on its own have no meaning: not observed.
  ep.events.levelControl.options$Changed.emit({ executeIfOff: true, coupleColorTempToLevel: false }, {}, remoteCtx);
  ep.events.colorControl.options$Changed.emit({ executeIfOff: true }, {}, remoteCtx);

  assert.deepEqual(rr.lights().map((c) => c.change), [
    // currentX and currentY each changed; the router gathers them into one call.
    { color: { mode: "xy", x: 20000, y: 10000 }, transitionDs: 0 },
    { color: { mode: "xy", x: 20000, y: 10000 }, transitionDs: 0 },
    { effectMode: 1 },
    { colorLoop: true },
    { startUpLevel: 200 },
    { startUpMireds: 250 },
    { identify: true },
  ]);
  assert.deepEqual(rr.restores(), []);
});

test("test_identify_trigger_effect_reaches_the_router", async () => {
  // P10a: the server notes a controller's TriggerEffect; the wiring hands it to the router.
  // What the wiring's effectTriggered listener reads while the event is emitted.
  const seenByListener: (number | undefined)[] = [];
  const fake = (subject: number | undefined) => ({
    context: subject === undefined ? {} : { subject },
    endpoint: { id: "probe-ep" },
    events: { effectTriggered: { emit: () => seenByListener.push(takeIdentifyEffect("probe-ep")) } },
  });
  CasatronIdentify.prototype.triggerEffect.call(fake(undefined) as never, { effectIdentifier: 2, effectVariant: 0 });
  CasatronIdentify.prototype.triggerEffect.call(fake(1) as never, { effectIdentifier: 2, effectVariant: 0 });
  assert.deepEqual(seenByListener, [undefined, 2]);
  // The note never outlives the event, even when nothing read it.
  CasatronIdentify.prototype.triggerEffect.call({ ...fake(1), events: { effectTriggered: { emit: () => {} } } } as never, { effectIdentifier: 0, effectVariant: 0 });
  assert.equal(takeIdentifyEffect("probe-ep"), undefined);

  const spec = floorSpec();
  const ep = await addLight(spec, floorLamp());
  const rr = recordingRouter();
  wireLight(ep, spec, rr.router, view);
  // A local TriggerEffect notes nothing and routes nothing.
  await ep.act((a: any) => a.identify.triggerEffect({ effectIdentifier: 1, effectVariant: 0 }));
  assert.equal(rr.calls.length, 0);
  // What a controller's TriggerEffect leaves: the note, then the event.
  noteIdentifyEffect(LAMP_ID, 11);
  ep.events.identify.effectTriggered.emit({ effectIdentifier: 11, effectVariant: 0 });
  assert.deepEqual(rr.lights(), [{ spec: LAMP_ID, change: { identifyEffect: 11 } }]);
});

test("test_colour_loop_stop_sends_effect_none_only", async () => {
  // A loop the feed shows (started by Casatron); a controller stops it. matter.js
  // puts the stored hue back in the same transaction: that is no colour choice.
  const spec = floorSpec();
  const looping = floorLamp({ on: true, hex: "#00ff00", effect: "colorloop", effects: ["candle", "colorloop"] });
  const ep = await addLight(spec, looping);
  await applyLight(ep, spec, looping);
  assert.equal(ep.state.colorControl.colorLoopActive, 1);
  const before = ep.state.colorControl.enhancedCurrentHue;
  const real = realRouter();
  wireLight(ep, spec, real.router, () => ({ ...view(), effects: ["candle", "colorloop"] }));
  const rr = recordingRouter();
  wireLight(ep, spec, rr.router, view);

  await actAsController(ep, (a) => a.colorControl.colorLoopSet({
    updateFlags: { updateAction: true }, action: 0, direction: 0, time: 10, startHue: 0, optionsMask: {}, optionsOverride: {},
  }));
  assert.equal(ep.state.colorControl.colorLoopActive, 0);
  assert.notEqual(ep.state.colorControl.enhancedCurrentHue, before, "the stored hue came back");
  // Only the loop's end reaches the router: no colour, whatever order the events come in.
  assert.deepEqual(rr.lights(), [{ spec: LAMP_ID, change: { colorLoop: false } }]);
  real.timers.advance(50);
  await settle();
  assert.deepEqual(real.sets, [{ group: "living-room", body: { lights: ["floor_lamp"], effect: "none" } }]);
});

test("test_noop_command_leaves_no_transition_for_a_later_change", async () => {
  const spec = floorSpec();
  const ep = await addLight(spec, floorLamp({ on: false, brightness_pct: 50 }));
  const real = realRouter();
  wireLight(ep, spec, real.router, view);

  // To the level it already has: no attribute changes, so nothing is sent.
  await actAsController(ep, (a) => a.levelControl.moveToLevel({ level: 127, transitionTime: 3000, optionsMask: { executeIfOff: true }, optionsOverride: { executeIfOff: true } }));
  real.timers.advance(5000);
  await actAsController(ep, (a) => a.onOff.on());
  real.timers.advance(50);
  await settle();
  assert.deepEqual(real.sets, [{ group: "living-room", body: { lights: ["floor_lamp"], state: "on" } }]);
});

test("test_level_transition_survives_colour_temperature_coupling", async () => {
  const spec = floorSpec();
  const ep = await addLight(spec, floorLamp({ on: true, hex: null, kelvin: 2700, brightness_pct: 50 }));
  const rr = recordingRouter();
  wireLight(ep, spec, rr.router, view);

  await actAsController(ep, (a) => a.levelControl.moveToLevel({
    level: 254, transitionTime: 25, optionsMask: { coupleColorTempToLevel: true }, optionsOverride: { coupleColorTempToLevel: true },
  }));
  const changes = rr.lights().map((c) => c.change);
  assert.ok(changes.some((c) => c.level === 254), JSON.stringify(changes));
  assert.ok(changes.some((c) => c.color?.mode === "ct" && c.color.mireds === 153), JSON.stringify(changes));
  assert.ok(changes.every((c) => c.transitionDs === 25), JSON.stringify(changes));
});

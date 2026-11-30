import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { after, afterEach, before, test } from "node:test";
import type { Endpoint } from "@matter/main";
import type { CommandSink } from "../src/commands.ts";
import { applyRemote, buildRemote, SwitchEmitter, wireRemote } from "../src/devices/remote.ts";
import { applySensor, buildSensor, wireSensor } from "../src/devices/sensor.ts";
import { applyStairs, buildStairs, wireStairs } from "../src/devices/stairs.ts";
import { hexToHs } from "../src/convert.ts";
import { EchoGuard, IntentRouter, type StairsView } from "../src/intents.ts";
import { planEndpoints, type EndpointSpec } from "../src/layout.ts";
import { noteIdentifyEffect } from "../src/servers.ts";
import type { Feed, MotionLightDevice, RemoteDevice, SensorDevice } from "../src/types.ts";
import { FakeTimers } from "./fake-timers.ts";
import { actAsController, closeTestNode, makeTestNode, type TestNode } from "./helpers.ts";

// -- fixtures ---------------------------------------------------------------------------

const FEED: Feed = JSON.parse(readFileSync(new URL("./fixtures/feed.json", import.meta.url), "utf8"));
const device = <T>(id: string): T => structuredClone(FEED.devices.find((d) => d.id === id)) as T;
const topSpec = (deviceId: string, layout: "composed" | "flat" = "composed"): EndpointSpec[] =>
  planEndpoints({ ...FEED, layout }).filter((s) => s.deviceId === deviceId);

const SENSOR = "stairs_motion_top";
const SENSOR_ID = "sensor-stairs_motion_top";
const REMOTE = "living_room_dimmer";
const REMOTE_ID = "remote-living_room_dimmer";
const STAIRS_ID = "motion-stairs";

const sensor = (over: Partial<SensorDevice> = {}): SensorDevice => ({ ...device<SensorDevice>(SENSOR), battery: 100, ...over });
const remoteDev = (over: Partial<RemoteDevice> = {}): RemoteDevice => ({ ...device<RemoteDevice>(REMOTE), ...over });
const stairs = (over: Partial<MotionLightDevice> = {}): MotionLightDevice => ({
  ...device<MotionLightDevice>("stairs"),
  lock_look: { kind: "white", brightness_pct: 50, kelvin: 2700 },
  motion_look: { kind: "white", brightness_pct: 1, kelvin: 2000 },
  ...over,
});

const stairsView = (): StairsView => ({
  lightName: null,
  effects: ["candle"],
  level: 127,
  stopColors: Array(5).fill("#ffaa00"),
  plainHex: null,
  plainKelvin: 2700,
  lockLook: { kind: "white", brightness_pct: 50, kelvin: 2700 },
});

/** A router that records every call made on it. */
function recordingRouter() {
  const calls: { method: string; spec?: string; change?: unknown }[] = [];
  const router = new Proxy({} as IntentRouter, {
    get: (_t, method: string) => (...args: unknown[]) => {
      const spec = args[0] as EndpointSpec | string | undefined;
      calls.push({ method, spec: typeof spec === "string" ? spec : spec?.id, change: args[1] });
    },
  });
  return { router, calls };
}

/** A real router over a recording sink and restore callback, on fake timers. */
function realRouter() {
  const timers = new FakeTimers();
  const bodies: { kind: string; id: string; body: object }[] = [];
  const restored: string[][] = [];
  const sink: CommandSink = {
    lightSet: async (id, body) => void bodies.push({ kind: "light", id, body }),
    motionSettings: async (id, body) => void bodies.push({ kind: "motion", id, body }),
    sensorSettings: async (id, body) => void bodies.push({ kind: "sensor", id, body }),
    acCommand: async (id, body) => {
      bodies.push({ kind: "ac", id, body });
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
  return { timers, router, bodies, restored, routed };
}

const remoteCtx = { subject: 1 };
const settle = () => new Promise<void>((r) => setImmediate(r));
const SWITCH_EVENTS = ["initialPress", "longPress", "shortRelease", "longRelease", "multiPressOngoing", "multiPressComplete"];

/** Every Switch event each button emits, as [button number, event, payload]. */
function recordSwitchEvents(buttons: any[]) {
  const seen: [number, string, unknown][] = [];
  buttons.forEach((b, i) => {
    for (const name of SWITCH_EVENTS) b.events.switch[name]?.on((payload: unknown) => seen.push([i + 1, name, payload]));
  });
  return seen;
}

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

// -- sensors ---------------------------------------------------------------------------

test("test_sensor_builds_strict_and_applies", async () => {
  const [spec] = topSpec(SENSOR);
  const ep = await add(buildSensor(spec!, sensor()));

  assert.equal(ep.id, SENSOR_ID);
  for (const dt of [0x0107, 0x0106, 0x0302]) assert.ok(types(ep).includes(dt), `deviceTypeList ${types(ep)}`);
  const occ = ep.state.occupancySensing;
  assert.equal(occ.occupancySensorType, 0);
  assert.deepEqual({ ...occ.occupancySensorTypeBitmap }, { pir: true, ultrasonic: false, physicalContact: false });
  assert.deepEqual({ ...occ.holdTimeLimits }, { holdTimeMin: 1, holdTimeMax: 65535, holdTimeDefault: 1 });
  assert.equal(occ.holdTime, 1, "timeout 0 shows as 1 (strict forbids 0)");
  assert.equal(occ.occupancy.occupied, false);
  assert.equal(ep.state.illuminanceMeasurement.measuredValue, 10001);
  assert.equal(ep.state.illuminanceMeasurement.minMeasuredValue, 1);
  assert.equal(ep.state.illuminanceMeasurement.maxMeasuredValue, 0xfffe);
  assert.equal(ep.state.temperatureMeasurement.measuredValue, 2050);
  assert.equal(ep.state.temperatureMeasurement.minMeasuredValue, -4000);
  assert.equal(ep.state.temperatureMeasurement.maxMeasuredValue, 8500);
  const ps = ep.state.powerSource;
  assert.deepEqual([ps.status, ps.order, ps.description, ps.batReplaceability, ps.batPercentRemaining], [1, 0, "Battery", 0, 200]);
  assert.equal(ep.state.modeSelect.description, "Motion sensitivity");
  assert.deepEqual(ep.state.modeSelect.supportedModes.map((m: { label: string; mode: number }) => [m.mode, m.label]), [
    [0, "Low"], [1, "Medium"], [2, "High"], [3, "Very high"], [4, "Max"],
  ]);
  assert.equal(ep.state.modeSelect.currentMode, 1);
  assert.equal(ep.state.identify.identifyType, 2);
  assert.equal(ep.state.bridgedDeviceBasicInformation.nodeLabel, "Stairs Motion Top");
  assert.equal(ep.state.bridgedDeviceBasicInformation.uniqueId, SENSOR);
  const led = ep.parts.get(`${SENSOR_ID}-led`);
  assert.deepEqual(types(led), [0x010a]);
  assert.deepEqual(tags(led), [[7, 1, "LED"]]);
  assert.equal(led.state.onOff.onOff, true);

  await applySensor(ep, spec!, sensor({
    occupancy: true, lux: 0, temp_c: null, battery: 15, occupancy_timeout: 30,
    motion_sensitivity: "very_high", led_indication: false, online: false,
  }));
  assert.equal(ep.state.occupancySensing.occupancy.occupied, true);
  assert.equal(ep.state.occupancySensing.holdTime, 30);
  assert.equal(ep.state.illuminanceMeasurement.measuredValue, 0);
  assert.equal(ep.state.temperatureMeasurement.measuredValue, null, "stale temperature is null");
  assert.equal(ep.state.powerSource.batPercentRemaining, 30);
  assert.equal(ep.state.powerSource.batChargeLevel, 1);
  assert.equal(ep.state.modeSelect.currentMode, 3);
  assert.equal(led.state.onOff.onOff, false);
  assert.equal(ep.state.bridgedDeviceBasicInformation.reachable, false);

  // Timeout 0 again shows 1; unknown values leave what is shown.
  await applySensor(ep, spec!, sensor({ occupancy_timeout: 0, lux: null, battery: null, occupancy: null }));
  assert.equal(ep.state.occupancySensing.holdTime, 1);
  assert.equal(ep.state.illuminanceMeasurement.measuredValue, null);
  assert.equal(ep.state.powerSource.batPercentRemaining, 30);
  assert.equal(ep.state.occupancySensing.occupancy.occupied, true);
});

test("test_sensor_flat_layout_builds_strict", async () => {
  const flat = topSpec(SENSOR, "flat");
  assert.deepEqual(flat.map((s) => s.id), [SENSOR_ID, `${SENSOR_ID}-led`]);
  const eps = [];
  for (const s of flat) eps.push(await add(buildSensor(s, sensor())));
  assert.equal(eps[0].parts.size, 0);
  assert.equal(eps[1].state.bridgedDeviceBasicInformation.nodeLabel, "Stairs Motion Top LED");
  assert.notEqual(eps[1].state.bridgedDeviceBasicInformation.uniqueId, eps[0].state.bridgedDeviceBasicInformation.uniqueId);
  await applySensor(eps[1], flat[1]!, sensor({ led_indication: false, online: false }));
  assert.equal(eps[1].state.onOff.onOff, false);
  assert.equal(eps[1].state.bridgedDeviceBasicInformation.reachable, false);

  const rr = recordingRouter();
  wireSensor(eps[1], flat[1]!, rr.router);
  eps[1].events.onOff.onOff$Changed.emit(true, false, remoteCtx);
  assert.deepEqual(rr.calls, [{ method: "sensor", spec: `${SENSOR_ID}-led`, change: { led: true } }]);
});

test("test_sensor_remote_writes_route", async () => {
  const [spec] = topSpec(SENSOR);
  const ep = await add(buildSensor(spec!, sensor()));
  const led = ep.parts.get(`${SENSOR_ID}-led`);
  const rr = recordingRouter();
  wireSensor(ep, spec!, rr.router);

  ep.events.occupancySensing.holdTime$Changed.emit(60, 1, remoteCtx);
  ep.events.modeSelect.currentMode$Changed.emit(3, 1, remoteCtx);
  led.events.onOff.onOff$Changed.emit(false, true, remoteCtx);
  ep.events.identify.identifyTime$Changed.emit(5, 0, remoteCtx);
  ep.events.identify.identifyTime$Changed.emit(0, 5, remoteCtx);
  // Local changes (the feed's own set()) route nothing.
  ep.events.occupancySensing.holdTime$Changed.emit(90, 60, {});
  ep.events.modeSelect.currentMode$Changed.emit(2, 3, {});
  led.events.onOff.onOff$Changed.emit(true, false, {});
  ep.events.identify.identifyTime$Changed.emit(5, 0, {});

  assert.deepEqual(rr.calls, [
    { method: "sensor", spec: SENSOR_ID, change: { holdTime: 60 } },
    { method: "sensor", spec: SENSOR_ID, change: { sensitivityMode: 3 } },
    { method: "sensor", spec: `${SENSOR_ID}-led`, change: { led: false } },
    { method: "sensor", spec: SENSOR_ID, change: { identify: true } },
  ]);

  // A controller's ChangeToMode on the sensitivity ModeSelect (a real command handler).
  rr.calls.length = 0;
  await actAsController(ep, (a) => a.modeSelect.changeToMode({ newMode: 4 }));
  assert.equal(ep.state.modeSelect.currentMode, 4);
  assert.deepEqual(rr.calls, [{ method: "sensor", spec: SENSOR_ID, change: { sensitivityMode: 4 } }]);

  // Identify.TriggerEffect: a local one routes nothing; a controller's (noted by
  // CasatronIdentify, then the event) asks the sensor to identify.
  rr.calls.length = 0;
  await ep.act((a: any) => a.identify.triggerEffect({ effectIdentifier: 0, effectVariant: 0 }));
  assert.deepEqual(rr.calls, []);
  noteIdentifyEffect(SENSOR_ID, 1);
  ep.events.identify.effectTriggered.emit({ effectIdentifier: 1, effectVariant: 0 });
  assert.deepEqual(rr.calls, [{ method: "sensor", spec: SENSOR_ID, change: { identify: true } }]);

  // Through the real router: one settings call with every field.
  const real = realRouter();
  wireSensor(ep, spec!, real.router);
  ep.events.occupancySensing.holdTime$Changed.emit(60, 1, remoteCtx);
  ep.events.modeSelect.currentMode$Changed.emit(3, 1, remoteCtx);
  led.events.onOff.onOff$Changed.emit(false, true, remoteCtx);
  ep.events.identify.identifyTime$Changed.emit(5, 0, remoteCtx);
  real.timers.advance(50);
  await settle();
  assert.deepEqual(real.bodies, [
    { kind: "sensor", id: SENSOR, body: { occupancy_timeout: 60, motion_sensitivity: "very_high", led_indication: false, identify: true } },
  ]);
});

// -- the remote ----------------------------------------------------------------------------

async function addRemote(): Promise<{ ep: any; buttons: any[] }> {
  const [spec] = topSpec(REMOTE);
  const ep = await add(buildRemote(spec!, remoteDev()));
  const buttons = spec!.children.map((c) => ep.parts.get(c.id));
  return { ep, buttons };
}

test("test_remote_builds_strict", async () => {
  const { ep, buttons } = await addRemote();
  assert.equal(ep.id, REMOTE_ID);
  assert.ok(types(ep).includes(0x0013));
  assert.equal(ep.state.bridgedDeviceBasicInformation.nodeLabel, "Living Room Dimmer");
  assert.equal(ep.state.powerSource.batPercentRemaining, 160);
  assert.deepEqual(buttons.map((b) => b.id), ["power", "brighter", "dimmer", "hue"].map((b) => `${REMOTE_ID}-${b}`));
  assert.deepEqual(buttons.map((b) => tags(b)[0]), [[67, 2, "Power"], [67, 3, "Brighter"], [67, 4, "Dimmer"], [67, 8, "Hue"]]);
  for (const b of buttons) {
    assert.deepEqual(types(b), [0x000f]);
    const s = b.state.switch;
    assert.deepEqual([s.numberOfPositions, s.currentPosition, s.multiPressMax], [2, 0, 2]);
    assert.deepEqual(b.behaviors.supported.switch.features, {
      latchingSwitch: false,
      momentarySwitch: true,
      momentarySwitchRelease: true,
      momentarySwitchLongPress: true,
      momentarySwitchMultiPress: true,
      actionSwitch: false,
    });
  }
  assert.deepEqual(buttons[1].state.fixedLabel.labelList.map((l: object) => ({ ...l })), [{ label: "Button", value: "Brighter" }]);

  await applyRemote(ep, topSpec(REMOTE)[0]!, remoteDev({ battery: 5, online: false }));
  assert.equal(ep.state.powerSource.batPercentRemaining, 10);
  assert.equal(ep.state.powerSource.batChargeLevel, 2);
  assert.equal(ep.state.bridgedDeviceBasicInformation.reachable, false);
});

test("test_remote_flat_layout_builds_strict", async () => {
  // Flat: the parent and four bridged buttons.
  const flat = topSpec(REMOTE, "flat");
  const eps = [];
  for (const s of flat) eps.push(await add(buildRemote(s, remoteDev())));
  assert.equal(eps[0].parts.size, 0);
  assert.equal(eps[2].state.bridgedDeviceBasicInformation.nodeLabel, "Living Room Dimmer Brighter");
  assert.deepEqual(tags(eps[2]), [[67, 3, "Brighter"]]);
  await applyRemote(eps[2], flat[2]!, remoteDev({ online: false }));
  assert.equal(eps[2].state.bridgedDeviceBasicInformation.reachable, false);
});

test("test_switch_events_sequence", async () => {
  const { buttons } = await addRemote();
  const seen = recordSwitchEvents(buttons);
  const emitter = new SwitchEmitter(buttons);

  // CurrentPosition is 1 from the press to the release, then 0.
  const positions: number[] = [];
  for (const a of ["up_press", "up_hold", "up_hold", "up_hold_release"]) {
    await emitter.onAction(a);
    positions.push(buttons[1].state.switch.currentPosition);
  }
  assert.deepEqual(positions, [1, 1, 1, 0]);
  assert.deepEqual(seen, [
    [2, "initialPress", { newPosition: 1 }],
    [2, "longPress", { newPosition: 1 }],
    [2, "longRelease", { previousPosition: 1 }],
  ]);

  // A new hold after the release is reported again.
  seen.length = 0;
  for (const a of ["down_press", "down_hold", "down_hold", "down_hold_release"]) await emitter.onAction(a);
  assert.deepEqual(seen.map(([b, e]) => [b, e]), [[3, "initialPress"], [3, "longPress"], [3, "longRelease"]]);
});

test("test_press_release_emits_short_and_multi_complete", async () => {
  const { buttons } = await addRemote();
  const seen = recordSwitchEvents(buttons);
  const emitter = new SwitchEmitter(buttons);

  const positions: number[] = [];
  for (const [a, b] of [["on_press", 0], ["on_press_release", 0], ["off_press", 3], ["off_press_release", 3]] as const) {
    await emitter.onAction(a);
    positions.push(buttons[b].state.switch.currentPosition);
  }
  assert.deepEqual(positions, [1, 0, 1, 0]);
  // Longer than matter.js's SwitchServer multi-press delay (300 ms): no event
  // of its own follows a position change (the button uses the plain behavior).
  await new Promise((r) => setTimeout(r, 350));
  assert.deepEqual(seen, [
    [1, "initialPress", { newPosition: 1 }],
    [1, "shortRelease", { previousPosition: 1 }],
    [1, "multiPressComplete", { previousPosition: 1, totalNumberOfPressesCounted: 1 }],
    [4, "initialPress", { newPosition: 1 }],
    [4, "shortRelease", { previousPosition: 1 }],
    [4, "multiPressComplete", { previousPosition: 1, totalNumberOfPressesCounted: 1 }],
  ]);
});

test("test_recall_action_ignored", async () => {
  const { buttons } = await addRemote();
  const seen = recordSwitchEvents(buttons);
  const logged: string[] = [];
  const emitter = new SwitchEmitter(buttons, (msg) => logged.push(msg));

  await emitter.onAction("recall_0");
  await emitter.onAction("on_double_press");
  assert.deepEqual(seen, []);
  assert.equal(logged.length, 2);
  assert.match(logged[0]!, /recall_0/);
});

test("test_remote_is_read_only", async () => {
  const [spec] = topSpec(REMOTE);
  const { ep, buttons } = await addRemote();
  const rr = recordingRouter();
  wireRemote(ep, spec!, rr.router);
  // What a controller can write on the remote changes nothing in Casatron.
  ep.events.bridgedDeviceBasicInformation.nodeLabel$Changed.emit("x", "Living Room Dimmer", remoteCtx);
  buttons[0].events.identify.identifyTime$Changed.emit(5, 0, remoteCtx);
  await actAsController(buttons[1], (a) => a.identify.identify({ identifyTime: 3 }));
  assert.deepEqual(rr.calls, []);
});

// -- the stairs strip --------------------------------------------------------------------------

test("test_stairs_modes_apply", async () => {
  const [spec] = topSpec("stairs");
  const ep = await add(buildStairs(spec!, stairs()));
  const motion = ep.parts.get(`${STAIRS_ID}-motion`);

  assert.equal(ep.id, STAIRS_ID);
  assert.ok(types(ep).includes(269) && types(ep).includes(39));
  assert.equal(ep.state.bridgedDeviceBasicInformation.nodeLabel, "Stairs");
  assert.ok(ep.parts.get(`${STAIRS_ID}-gradient-5`), "gradient stops when gradient-capable");
  assert.deepEqual(types(motion), [0x010a]);
  assert.deepEqual(tags(motion), [[7, 15, "Stairs motion"]]);

  const table: [MotionLightDevice["mode"], boolean, boolean, boolean][] = [
    // mode, lit, "Stairs motion", "Stairs" light
    ["auto", false, true, false],
    ["auto", true, true, true],
    ["on", true, false, true],
    ["on", false, false, true],
    ["off", false, false, false],
  ];
  for (const [mode, lit, switchOn, lightOn] of table) {
    await applyStairs(ep, spec!, stairs({ mode, lit }));
    assert.deepEqual([motion.state.onOff.onOff, ep.state.onOff.onOff], [switchOn, lightOn], `${mode} lit=${lit}`);
  }

  // The look shown: the shown look while lit, else the lock look.
  await applyStairs(ep, spec!, stairs({ mode: "auto", lit: true, shown: { kind: "color", brightness_pct: 40, color: "#ff0000" } }));
  assert.equal(ep.state.levelControl.currentLevel, 102);
  assert.deepEqual([ep.state.colorControl.colorMode, ep.state.colorControl.currentHue, ep.state.colorControl.currentSaturation], [0, 0, 254]);
  assert.equal(ep.parts.get(`${STAIRS_ID}-gradient-1`).state.colorControl.currentHue, 0);
  // Not lit: the lock look, whatever `shown` says.
  await applyStairs(ep, spec!, stairs({ mode: "auto", lit: false, shown: { kind: "color", brightness_pct: 40, color: "#ff0000" } }));
  assert.equal(ep.state.levelControl.currentLevel, 127);
  assert.deepEqual([ep.state.colorControl.colorMode, ep.state.colorControl.colorTemperatureMireds], [2, 370]);
  await applyStairs(ep, spec!, stairs({ mode: "on", lit: true, shown: { kind: "effect", brightness_pct: 100, effect: "candle" } }));
  assert.equal(ep.state.modeSelect.currentMode, 1);
  assert.equal(ep.state.levelControl.currentLevel, 254);
  await applyStairs(ep, spec!, stairs({
    mode: "on", lit: true, shown: { kind: "gradient", brightness_pct: 20, colors: ["#0000ff", "#00ff00"] },
    strip: { ...stairs().strip, effect_speed: 0.3 }, online: false,
  }));
  assert.equal(ep.state.modeSelect.currentMode, 0);
  assert.equal(ep.parts.get(`${STAIRS_ID}-gradient-1`).state.colorControl.currentHue, hexToHs("#0000ff").hue);
  assert.equal(ep.parts.get(`${STAIRS_ID}-gradient-2`).state.colorControl.currentHue, hexToHs("#00ff00").hue);
  assert.equal(ep.parts.get(`${STAIRS_ID}-effect-speed`).state.modeSelect.currentMode, 30);
  assert.equal(ep.state.bridgedDeviceBasicInformation.reachable, false);

  // Not gradient-capable: no stops.
  const plain = stairs({ gradient_capable: false, gradient_stops: null });
  const [plainSpec] = planEndpoints({ ...FEED, devices: [plain] }).filter((s) => s.deviceId === "stairs");
  assert.ok(plainSpec);
  await ep.delete();
  added = added.filter((e) => e !== ep);
  const ep2 = await add(buildStairs(plainSpec, plain));
  assert.equal(ep2.parts.get(`${STAIRS_ID}-gradient-1`), undefined);
  assert.ok(ep2.parts.get(`${STAIRS_ID}-motion`));
});

test("test_stairs_flat_layout_builds_strict", async () => {
  const flat = topSpec("stairs", "flat");
  assert.equal(flat[1]!.kind, "stairs_motion");
  const eps = [];
  for (const s of flat) eps.push(await add(buildStairs(s, stairs())));
  assert.equal(eps[0].parts.size, 0);
  const motion = eps[1];
  assert.equal(motion.id, `${STAIRS_ID}-motion`);
  assert.equal(motion.state.bridgedDeviceBasicInformation.nodeLabel, "Stairs motion");
  await applyStairs(motion, flat[1]!, stairs({ mode: "off", online: false }));
  assert.equal(motion.state.onOff.onOff, false);
  assert.equal(motion.state.bridgedDeviceBasicInformation.reachable, false);

  const real = realRouter();
  for (const [i, s] of flat.entries()) wireStairs(eps[i], s, real.router, stairsView);
  await actAsController(motion, (a) => a.onOff.on());
  real.timers.advance(50);
  await settle();
  assert.deepEqual(real.bodies, [{ kind: "motion", id: "stairs", body: { mode: "auto" } }]);
});

test("test_stairs_writes_route", async () => {
  const [spec] = topSpec("stairs");
  const ep = await add(buildStairs(spec!, stairs()));
  const motion = ep.parts.get(`${STAIRS_ID}-motion`);
  await applyStairs(ep, spec!, stairs({ mode: "on", lit: true }));
  const real = realRouter();
  wireStairs(ep, spec!, real.router, stairsView);
  const step = async () => {
    real.timers.advance(5000);
    await settle();
  };

  await actAsController(ep, (a) => a.onOff.off());
  await step();
  await actAsController(motion, (a) => a.onOff.on());
  await step();
  await actAsController(motion, (a) => a.onOff.off());
  await step();
  await actAsController(ep, (a) => a.onOff.on());
  await step();
  await actAsController(ep, (a) => a.levelControl.moveToLevel({ level: 254, transitionTime: null, optionsMask: {}, optionsOverride: {} }));
  await step();
  assert.deepEqual(real.bodies.map((b) => [b.kind, b.id, b.body]), [
    ["motion", "stairs", { mode: "off" }],
    ["motion", "stairs", { mode: "auto" }],
    ["motion", "stairs", { mode: "off" }],
    ["motion", "stairs", { mode: "on" }],
    ["motion", "stairs", { mode: "on", lock_look: { kind: "white", brightness_pct: 100, kelvin: 2700 } }],
  ]);
  assert.deepEqual(real.restored, []);

  // The off gate holds for the stairs light too: a level while off is put back.
  await actAsController(ep, (a) => a.onOff.off());
  await step();
  const before = real.bodies.length;
  await actAsController(ep, (a) => a.levelControl.moveToLevel({ level: 50, transitionTime: null, optionsMask: { executeIfOff: true }, optionsOverride: { executeIfOff: true } }));
  await step();
  assert.equal(real.bodies.length, before);
  assert.deepEqual(real.restored, [[STAIRS_ID]]);

  // Local changes route nothing.
  const rr = recordingRouter();
  wireStairs(ep, spec!, rr.router, stairsView);
  motion.events.onOff.onOff$Changed.emit(true, false, {});
  ep.events.onOff.onOff$Changed.emit(true, false, {});
  assert.deepEqual(rr.calls, []);
  motion.events.onOff.onOff$Changed.emit(true, false, remoteCtx);
  assert.deepEqual(rr.calls, [{ method: "stairs", spec: `${STAIRS_ID}-motion`, change: { motionSwitch: true } }]);
});

// -- loop safety (spec 9) -----------------------------------------------------------------------

test("test_sensor_remote_stairs_apply_makes_zero_router_calls", async () => {
  const [sensorSpec] = topSpec(SENSOR);
  const [remoteSpec] = topSpec(REMOTE);
  const [stairsSpec] = topSpec("stairs");
  const sensorEp = await add(buildSensor(sensorSpec!, sensor()));
  const remoteEp = await add(buildRemote(remoteSpec!, remoteDev()));
  const stairsEp = await add(buildStairs(stairsSpec!, stairs()));

  const rr = recordingRouter();
  const real = realRouter();
  for (const router of [rr.router, real.router]) {
    wireSensor(sensorEp, sensorSpec!, router);
    wireRemote(remoteEp, remoteSpec!, router);
    wireStairs(stairsEp, stairsSpec!, router, stairsView);
  }

  for (const snap of [
    sensor({ occupancy: true, lux: 300, temp_c: 18, battery: 50, occupancy_timeout: 120, motion_sensitivity: "max", led_indication: false }),
    sensor({ occupancy: false, lux: 0, temp_c: null, battery: 5, occupancy_timeout: 0, motion_sensitivity: "low", led_indication: true, online: false }),
  ]) await applySensor(sensorEp, sensorSpec!, snap);
  for (const snap of [remoteDev({ battery: 10, online: false }), remoteDev({ battery: 100, name: "Dimmer" })]) {
    await applyRemote(remoteEp, remoteSpec!, snap);
  }
  for (const snap of [
    stairs({ mode: "auto", lit: true, shown: { kind: "color", brightness_pct: 30, color: "#00ff00" } }),
    stairs({ mode: "on", lit: true, shown: { kind: "effect", brightness_pct: 80, effect: "candle" }, strip: { ...stairs().strip, effect_speed: 1, gradient_style: "mirrored" } }),
    stairs({ mode: "off", lit: false, lock_look: { kind: "gradient", brightness_pct: 10, colors: ["#ff0000", "#0000ff"] }, online: false }),
    stairs({ mode: "auto", lit: false, lock_look: { kind: "white", brightness_pct: 70, kelvin: 4000 } }),
  ]) await applyStairs(stairsEp, stairsSpec!, snap);
  // Remote events from the feed become Switch events, never Casatron calls.
  const emitter = new SwitchEmitter(remoteSpec!.children.map((c) => remoteEp.parts.get(c.id)));
  for (const a of ["on_press", "on_press_release", "up_hold", "up_hold_release"]) await emitter.onAction(a);

  await settle();
  real.timers.advance(10_000);
  await settle();
  assert.deepEqual(rr.calls, []);
  assert.deepEqual(real.routed, []);
  assert.deepEqual(real.bodies, []);
  assert.deepEqual(real.restored, []);
});

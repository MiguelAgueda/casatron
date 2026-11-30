import assert from "node:assert/strict";
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { type Endpoint, Logger, LogLevel } from "@matter/main";
import { Bridge, createBridge } from "../src/bridge.ts";
import { DeviceCache } from "../src/cache.ts";
import type { AcCommandResult, CommandSink } from "../src/commands.ts";
import { pctToLevel } from "../src/convert.ts";
import type { EchoGuard, IntentRouter } from "../src/intents.ts";
import { planEndpoints } from "../src/layout.ts";
import { createBridgeNode, hookLifecycle } from "../src/node.ts";
import type { AcDevice, AcFields, Feed, FeedDevice, LightDevice, MotionLightDevice, RemoteEvent, SensorDevice } from "../src/types.ts";
import { FakeTimers } from "./fake-timers.ts";
import { closeTestNode, makeTestEnvironment, makeTestNode, type TestNode } from "./helpers.ts";

// -- fixtures ---------------------------------------------------------------------------

const FEED: Feed = JSON.parse(readFileSync(new URL("./fixtures/feed.json", import.meta.url), "utf8"));
const START = Date.parse("2026-11-30T12:00:00Z");
const DAY = 24 * 60 * 60 * 1000;

const LAMP = "living-room/floor_lamp";
const LAMP_ID = "light-living-room-floor_lamp";
const SENSOR = "stairs_motion_top";
const SENSOR_ID = "sensor-stairs_motion_top";
const REMOTE = "living_room_dimmer";
const REMOTE_ID = "remote-living_room_dimmer";
const UNIT = "casita-1";
const AC_ID = "ac-casita-1";
const STAIRS = "stairs";

const remoteCtx = { subject: 1 };
const settle = () => new Promise<void>((r) => setImmediate(r));

const clone = <T>(v: T): T => structuredClone(v);
const dev = <T extends FeedDevice>(id: string): T => clone(FEED.devices.find((d) => d.id === id)) as T;

/** The fixture with some devices replaced (by id) and others removed. */
function feedWith(opts: { replace?: FeedDevice[]; remove?: string[]; layout?: string; events?: RemoteEvent[]; version?: number } = {}): Feed {
  const replace = new Map((opts.replace ?? []).map((d) => [d.id, d]));
  return {
    version: opts.version ?? FEED.version,
    layout: opts.layout ?? FEED.layout,
    devices: FEED.devices.filter((d) => !(opts.remove ?? []).includes(d.id)).map((d) => clone(replace.get(d.id) ?? d)),
    events: opts.events ?? [],
  };
}

const fields = (over: Partial<AcFields> = {}): AcFields => ({
  mode: "heat",
  target_c: 22,
  fan: "auto",
  swing: "off",
  quiet: false,
  sleep: false,
  powerful: false,
  econo: false,
  breeze: false,
  display: false,
  ion: false,
  ...over,
});

const acWith = (over: Partial<AcDevice> = {}): AcDevice => ({ ...dev<AcDevice>(UNIT), state: fields(), desired: fields(), ...over });

/** Every endpoint id the plan gives, top-level and children. */
const planIds = (feed: Feed): string[] => planEndpoints(feed).flatMap((s) => [s.id, ...s.children.map((c) => c.id)]);

// -- harness ----------------------------------------------------------------------------

interface Harness {
  t: TestNode;
  timers: FakeTimers;
  bridge: Bridge;
  router: IntentRouter;
  echo: EchoGuard;
  cache: DeviceCache;
  calls: { method: string; args: unknown[] }[];
  logs: string[];
}

/** A recording CommandSink (every method is a Casatron call). */
function recordingSink(calls: Harness["calls"], ac: AcCommandResult = { sent: true, reason: "sent" }, failLights = false): CommandSink {
  return {
    lightSet: async (...args) => {
      calls.push({ method: "lightSet", args });
      if (failLights) throw new Error("HTTP 500");
    },
    motionSettings: async (...args) => void calls.push({ method: "motionSettings", args }),
    sensorSettings: async (...args) => void calls.push({ method: "sensorSettings", args }),
    acCommand: async (...args) => {
      calls.push({ method: "acCommand", args });
      return ac;
    },
  };
}

async function setup(opts: { dir?: string; startedAt?: number; ac?: AcCommandResult; failLights?: boolean } = {}): Promise<Harness> {
  const t = await makeTestNode(opts.dir);
  const timers = new FakeTimers();
  const calls: Harness["calls"] = [];
  const logs: string[] = [];
  const cache = new DeviceCache(t.dir);
  const { bridge, router, echo } = createBridge({
    aggregator: t.aggregator,
    sink: recordingSink(calls, opts.ac, opts.failLights),
    cache,
    timers,
    startedAt: opts.startedAt ?? START,
    log: (msg, err) => {
      logs.push(msg);
      if (process.env.BRIDGE_TEST_DEBUG) console.log("LOG", msg, err);
    },
  });
  return { t, timers, bridge, router, echo, cache, calls, logs };
}

const tempDir = () => mkdtempSync(join(tmpdir(), "casatron-bridge-test-"));

/** Close every node still open (a failed assertion must not leave one running), then remove `dir`. */
async function cleanup(dir: string, ...hs: (Harness | undefined)[]): Promise<void> {
  for (const h of hs) if (h !== undefined) await h.t.node.close().catch(() => undefined);
  rmSync(dir, { recursive: true, force: true });
}

/** The endpoint with `id` (top level or a child) under the aggregator. */
function find(h: Harness, id: string): any {
  for (const top of h.t.aggregator.parts) {
    if (top.id === id) return top;
    for (const c of top.parts) if (c.id === id) return c;
  }
  return undefined;
}

const numbers = (h: Harness): Record<string, number> =>
  Object.fromEntries(h.bridge.summary().endpoints.map((e) => [e.id, e.number]));

/** Reachable of every top-level endpoint (each carries BridgedDeviceBasicInformation). */
const reachability = (h: Harness): Record<string, boolean> =>
  Object.fromEntries([...h.t.aggregator.parts].map((ep: any) => [ep.id, ep.state.bridgedDeviceBasicInformation.reachable]));

// -- reconcile ------------------------------------------------------------------------

test("test_apply_feed_adds_and_keeps_numbers", async () => {
  const dir = tempDir();
  let a: Harness | undefined;
  let b: Harness | undefined;
  try {
    a = await setup({ dir });
    await a.bridge.applyFeed(FEED);
    const ids = a.bridge.summary().endpoints.map((e) => e.id);
    assert.deepEqual(new Set(ids), new Set(planIds(FEED)));
    assert.equal(ids.length, 44);
    const before = numbers(a);
    assert.equal(new Set(Object.values(before)).size, 44, "every endpoint has its own number");
    // State is applied, not just built.
    assert.equal(find(a, LAMP_ID).state.levelControl.currentLevel, pctToLevel(50));
    assert.equal(find(a, SENSOR_ID).state.illuminanceMeasurement.measuredValue, 10001);
    const lamp = a.bridge.summary().endpoints.find((e) => e.id === LAMP_ID)!;
    assert.equal(lamp.deviceId, LAMP);
    assert.ok(lamp.clusters.includes("onOff") && lamp.clusters.includes("modeSelect"), lamp.clusters.join(","));
    assert.ok(a.bridge.summary().lastFeedAt !== null);
    await a.t.node.close();
    a = undefined;

    b = await setup({ dir });
    await b.bridge.applyFeed({ ...FEED, devices: [...FEED.devices].reverse() });
    assert.deepEqual(numbers(b), before);
  } finally {
    await cleanup(dir, a, b);
  }
});

test("test_new_device_appears_without_restart", async () => {
  const h = await setup();
  try {
    await h.bridge.applyFeed(feedWith({ remove: [UNIT] }));
    assert.equal(find(h, AC_ID), undefined);
    const lampNumber = numbers(h)[LAMP_ID];

    await h.bridge.applyFeed(feedWith({ replace: [acWith()] }));
    const ac = find(h, AC_ID);
    assert.ok(ac, "the AC was added");
    assert.deepEqual([...ac.parts].map((p: Endpoint) => p.id), [`${AC_ID}-quiet`, `${AC_ID}-off-timer`, `${AC_ID}-on-timer`, `${AC_ID}-off-in-120`]);
    assert.equal(ac.state.thermostat.systemMode, 4); // heat, applied
    assert.equal(numbers(h)[LAMP_ID], lampNumber);
    // The new device is wired: a controller's change reaches Casatron.
    await ac.set({ thermostat: { systemMode: 3 } });
    ac.events.thermostat.systemMode$Changed.emit(3, 4, remoteCtx);
    h.timers.advance(700);
    await settle();
    assert.deepEqual(h.calls.map((c) => c.method), ["acCommand"]);
    assert.deepEqual(h.calls[0]!.args, [UNIT, { mode: "cool" }]);
  } finally {
    await closeTestNode(h.t);
  }
});

test("test_missing_device_unreachable_then_removed_after_24h", async () => {
  const h = await setup();
  try {
    await h.bridge.applyFeed(FEED);
    h.timers.advance(1000);
    await h.bridge.applyFeed(feedWith({ remove: [SENSOR] }));
    const sensor = find(h, SENSOR_ID);
    assert.ok(sensor, "kept while missing");
    assert.equal(sensor.state.bridgedDeviceBasicInformation.reachable, false);
    assert.ok(find(h, `${SENSOR_ID}-led`));
    assert.equal(h.cache.load()[SENSOR]!.missingSince, 1000);
    assert.equal(reachability(h)[LAMP_ID], true);

    h.timers.advance(DAY - 1);
    await h.bridge.applyFeed(feedWith({ remove: [SENSOR] }));
    assert.ok(find(h, SENSOR_ID), "still kept at 24 h - 1 ms");
    assert.equal(find(h, SENSOR_ID).state.bridgedDeviceBasicInformation.reachable, false);

    h.timers.advance(1);
    await h.bridge.applyFeed(feedWith({ remove: [SENSOR] }));
    assert.equal(find(h, SENSOR_ID), undefined, "removed after 24 h");
    assert.equal(h.cache.load()[SENSOR], undefined);
    assert.ok(!h.bridge.summary().endpoints.some((e) => e.deviceId === SENSOR));

    // It comes back as a new device.
    await h.bridge.applyFeed(FEED);
    assert.equal(find(h, SENSOR_ID).state.bridgedDeviceBasicInformation.reachable, true);
  } finally {
    await closeTestNode(h.t);
  }
});

test("test_missing_device_that_returns_is_reachable_again", async () => {
  const h = await setup();
  try {
    await h.bridge.applyFeed(FEED);
    await h.bridge.applyFeed(feedWith({ remove: [SENSOR] }));
    assert.equal(find(h, SENSOR_ID).state.bridgedDeviceBasicInformation.reachable, false);
    h.timers.advance(DAY - 1);
    const number = numbers(h)[SENSOR_ID];
    await h.bridge.applyFeed(FEED);
    assert.equal(find(h, SENSOR_ID).state.bridgedDeviceBasicInformation.reachable, true);
    assert.equal(numbers(h)[SENSOR_ID], number);
    assert.equal(h.cache.load()[SENSOR]!.missingSince, null);
    h.timers.advance(2);
    await h.bridge.applyFeed(FEED);
    assert.ok(find(h, SENSOR_ID), "the missing clock was reset");
  } finally {
    await closeTestNode(h.t);
  }
});

test("test_casatron_unreachable_marks_all", async () => {
  const h = await setup();
  try {
    await h.bridge.applyFeed(FEED);
    const tops = Object.keys(reachability(h));
    assert.equal(tops.length, 9);
    assert.ok(Object.values(reachability(h)).every((r) => r === true));

    await h.bridge.setCasatronReachable(false);
    assert.deepEqual(reachability(h), Object.fromEntries(tops.map((id) => [id, false])));

    // A restore while Casatron is down keeps the endpoint unreachable.
    h.router.restoreOnly(LAMP_ID);
    await h.bridge.settled();
    assert.equal(reachability(h)[LAMP_ID], false);

    await h.bridge.setCasatronReachable(true);
    await h.bridge.applyFeed(FEED);
    assert.ok(Object.values(reachability(h)).every((r) => r === true));
    assert.equal(h.calls.length, 0);
  } finally {
    await closeTestNode(h.t);
  }
});

test("test_casatron_unreachable_marks_flat_parts_too", async () => {
  const h = await setup();
  try {
    await h.bridge.applyFeed(feedWith({ layout: "flat" }));
    assert.equal(Object.keys(reachability(h)).length, 44);
    await h.bridge.setCasatronReachable(false);
    assert.ok(Object.values(reachability(h)).every((r) => r === false));
  } finally {
    await closeTestNode(h.t);
  }
});

test("test_start_from_cache_when_casatron_down", async () => {
  const dir = tempDir();
  let a: Harness | undefined;
  let b: Harness | undefined;
  try {
    // An earlier bridge saw the feed and wrote known-devices.json.
    a = await setup({ dir });
    await a.bridge.applyFeed(FEED);
    const before = numbers(a);
    await a.t.node.close();
    a = undefined;
    assert.ok(existsSync(join(dir, "known-devices.json")));

    // Casatron is down: no feed at all.
    b = await setup({ dir });
    await b.bridge.startFromCache();
    assert.deepEqual(new Set(Object.keys(numbers(b))), new Set(planIds(FEED)));
    assert.deepEqual(numbers(b), before);
    assert.ok(Object.values(reachability(b)).every((r) => r === false), JSON.stringify(reachability(b)));
    b.timers.advance(60_000);
    await settle();
    await b.bridge.settled();
    assert.equal(b.calls.length, 0, "zero Casatron calls");

    // The feed returns: reachable.
    await b.bridge.setCasatronReachable(true);
    await b.bridge.applyFeed(FEED);
    assert.ok(Object.values(reachability(b)).every((r) => r === true));
    assert.equal(b.calls.length, 0);
  } finally {
    await cleanup(dir, a, b);
  }
});

test("test_start_from_cache_keeps_the_flat_layout", async () => {
  const dir = tempDir();
  let a: Harness | undefined;
  let b: Harness | undefined;
  try {
    a = await setup({ dir });
    const flat = feedWith({ layout: "flat" });
    await a.bridge.applyFeed(flat);
    const before = numbers(a);
    await a.t.node.close();
    a = undefined;

    b = await setup({ dir });
    await b.bridge.startFromCache();
    assert.deepEqual(numbers(b), before);
    assert.equal([...b.t.aggregator.parts].length, 44);
  } finally {
    await cleanup(dir, a, b);
  }
});

test("test_restart_keeps_missing_device_unreachable", async () => {
  const dir = tempDir();
  let a: Harness | undefined;
  let b: Harness | undefined;
  try {
    a = await setup({ dir });
    await a.bridge.applyFeed(FEED);
    const before = numbers(a);
    a.timers.advance(1000);
    await a.bridge.applyFeed(feedWith({ remove: [SENSOR] }));
    await a.t.node.close();
    a = undefined;

    // A normal start (Casatron up) whose first feed still lacks the sensor.
    b = await setup({ dir });
    b.timers.advance(5000);
    await b.bridge.applyFeed(feedWith({ remove: [SENSOR] }));
    const sensor = find(b, SENSOR_ID);
    assert.ok(sensor, "the missing sensor keeps its endpoint across the restart");
    assert.equal(sensor.state.bridgedDeviceBasicInformation.reachable, false);
    assert.equal(numbers(b)[SENSOR_ID], before[SENSOR_ID]);
    assert.equal(numbers(b)[`${SENSOR_ID}-led`], before[`${SENSOR_ID}-led`]);
    assert.equal(b.cache.load()[SENSOR]!.missingSince, 1000, "the 24 h clock keeps running from before the restart");

    // Removed once 24 h from when it went missing are up, not 24 h from the restart.
    b.timers.advance(DAY - 5000 - 1);
    await b.bridge.applyFeed(feedWith({ remove: [SENSOR] }));
    assert.ok(find(b, SENSOR_ID));
    b.timers.advance(1001);
    await b.bridge.applyFeed(feedWith({ remove: [SENSOR] }));
    assert.equal(find(b, SENSOR_ID), undefined);
    assert.equal(b.cache.load()[SENSOR], undefined);
  } finally {
    await cleanup(dir, a, b);
  }
});

test("test_stale_stored_effect_mode_is_retried_and_keeps_the_number", async () => {
  const dir = tempDir();
  let a: Harness | undefined;
  let b: Harness | undefined;
  try {
    // An earlier run showed effect 3 of 3; matter.js stored CurrentMode 3.
    a = await setup({ dir });
    const lamp = dev<LightDevice>(LAMP);
    const three = { ...lamp, effects: ["candle", "prism", "sparkle"] };
    await a.bridge.applyFeed(feedWith({ replace: [{ ...three, effect: "none" }] }));
    await a.bridge.applyFeed(feedWith({ replace: [{ ...three, effect: "sparkle" }] }));
    assert.equal(find(a, LAMP_ID).state.modeSelect.currentMode, 3);
    const before = numbers(a);
    await a.t.node.close();
    a = undefined;

    // Now the lamp has one effect: the first add fails on the stored mode, the rebuild takes.
    b = await setup({ dir });
    Logger.level = LogLevel.FATAL;
    try {
      await b.bridge.applyFeed(FEED);
    } finally {
      Logger.level = LogLevel.ERROR;
    }
    assert.ok(b.logs.some((l) => l === `adding ${LAMP_ID} failed; trying once more`), b.logs.join("\n"));
    const ep = find(b, LAMP_ID);
    assert.ok(ep);
    assert.deepEqual(ep.state.modeSelect.supportedModes.map((m: { label: string }) => m.label), ["None", "Candle"]);
    assert.equal(ep.state.modeSelect.currentMode, 0);
    assert.equal(numbers(b)[LAMP_ID], before[LAMP_ID]);
    assert.equal(numbers(b)[`${LAMP_ID}-gradient-1`], before[`${LAMP_ID}-gradient-1`]);
  } finally {
    await cleanup(dir, a, b);
  }
});

// -- remote events ------------------------------------------------------------------------

test("test_events_before_start_are_ignored", async () => {
  const h = await setup();
  try {
    await h.bridge.applyFeed(FEED);
    const remote = find(h, REMOTE_ID);
    const pressed: string[] = [];
    for (const [i, btn] of [...remote.parts].entries()) {
      btn.events.switch.initialPress.on(() => void pressed.push(`press ${i + 1}`));
      btn.events.switch.longPress.on(() => void pressed.push(`hold ${i + 1}`));
    }
    const at = (ms: number) => new Date(START + ms).toISOString();
    const ev = (seq: number, action: string, ms: number, device = REMOTE): RemoteEvent => ({ seq, device, action, at: at(ms) });

    // seq 10 happened before the bridge started; seq 11 after.
    await h.bridge.applyFeed(feedWith({ events: [ev(10, "on_press", -1000), ev(11, "up_press", 1000)] }));
    assert.deepEqual(pressed, ["press 2"]);

    // The same events again (a later snapshot still lists them): nothing new.
    await h.bridge.applyFeed(feedWith({ events: [ev(10, "on_press", -1000), ev(11, "up_press", 1000)] }));
    assert.deepEqual(pressed, ["press 2"]);

    // A lower seq is dropped even if its time is later; a higher one goes through.
    await h.bridge.applyFeed(feedWith({ events: [ev(9, "off_press", 2000), ev(12, "down_hold", 3000), ev(13, "on_press", 4000, "unknown_remote")] }));
    assert.deepEqual(pressed, ["press 2", "hold 3"]);
    assert.equal(h.calls.length, 0);
  } finally {
    await closeTestNode(h.t);
  }
});

// -- loop safety (spec 9.2), end to end ----------------------------------------------------

test("test_any_snapshot_makes_zero_calls", async () => {
  const h = await setup();
  try {
    const lamp = dev<LightDevice>(LAMP);
    const stairs = dev<MotionLightDevice>(STAIRS);
    const sensor = dev<SensorDevice>(SENSOR);
    const at = (ms: number) => new Date(START + ms).toISOString();
    const snapshots: Feed[] = [
      FEED,
      feedWith({
        replace: [
          { ...lamp, on: false, brightness_pct: 10, hex: null, kelvin: 2700, effect: "candle", effects: ["candle", "prism"], gradient_stops: 3 },
          { ...stairs, mode: "on", lit: true, shown: { kind: "color", brightness_pct: 40, color: "#00ff00" }, lock_look: { kind: "white", brightness_pct: 1, kelvin: 2000 } },
          { ...sensor, occupancy: true, lux: 0, temp_c: null, battery: 5, motion_sensitivity: "max", led_indication: false },
          acWith({ awaiting: true, desired: fields({ mode: "cool", fan: "turbo", quiet: true }), off_timer: { at: at(3_600_000), minutes: 120 } }),
        ],
        events: [{ seq: 100, device: REMOTE, action: "up_press", at: at(10) }, { seq: 101, device: REMOTE, action: "up_press_release", at: at(20) }],
      }),
      feedWith({
        replace: [
          { ...lamp, gradient: ["#ff0000", "#00ff00", "#0000ff", "#ffffff", "#000000", "#ff00ff"], gradient_stops: 6, effect: "none" },
          acWith({ features: ["turbo", "quiet", "sleep", "econo", "clean", "on_timer", "off_timer"], state: fields({ mode: "dry", econo: true }) }),
          { ...sensor, led_indication: null, online: false },
        ],
        remove: ["stairs_motion_bottom"],
        events: [{ seq: 102, device: REMOTE, action: "down_hold", at: at(30) }],
      }),
      feedWith({ layout: "flat", replace: [acWith({ online: false, on_timer: { at: at(-5), minutes: 30, off_at: null } })] }),
      feedWith({ replace: [{ ...lamp, online: null, effects: [] }, acWith({ state: fields({ mode: "off", fan: "low", swing: "both", sleep: true }) })] }),
    ];
    for (const s of snapshots) {
      await h.bridge.applyFeed(s);
      h.timers.advance(30_000);
      await settle();
      await h.bridge.settled();
    }
    await h.bridge.setCasatronReachable(false);
    await h.bridge.setCasatronReachable(true);
    h.timers.advance(60_000);
    await settle();
    assert.deepEqual(h.calls, [], "applying feeds made Casatron calls");
    assert.deepEqual(h.logs.filter((l) => /fail|error/i.test(l)), []);
  } finally {
    await closeTestNode(h.t);
  }
});

test("test_unknown_device_kind_is_left_out_and_logged_once", async () => {
  const h = await setup();
  try {
    const odd = { id: "garage_door", kind: "cover", name: "Garage Door", online: true } as unknown as FeedDevice;
    const withOdd = (lampOn: boolean): Feed => {
      const f = feedWith({ replace: [{ ...dev<LightDevice>(LAMP), on: lampOn }] });
      f.devices.push(clone(odd));
      return f;
    };
    await h.bridge.applyFeed(withOdd(false));
    assert.deepEqual(planIds(FEED).filter((id) => find(h, id) === undefined), [], "every known device is built");
    assert.equal(find(h, LAMP_ID).state.onOff.onOff, false);
    // Later snapshots still apply; the unknown kind is logged once.
    await h.bridge.applyFeed(withOdd(true));
    assert.equal(find(h, LAMP_ID).state.onOff.onOff, true);
    assert.equal(h.logs.filter((l) => l.includes("garage_door")).length, 1, h.logs.join("\n"));
    assert.equal(h.calls.length, 0);
  } finally {
    await closeTestNode(h.t);
  }
});

// -- child spec changes ---------------------------------------------------------------------

test("test_child_spec_changes_add_and_remove_children_by_id", async () => {
  const h = await setup();
  try {
    await h.bridge.applyFeed(FEED);
    const before = numbers(h);
    const lamp = dev<LightDevice>(LAMP);

    // Effects list grows: the ModeSelect modes change in place; currentMode follows.
    await h.bridge.applyFeed(feedWith({ replace: [{ ...lamp, effects: ["candle", "prism", "sparkle"], effect: "sparkle" }] }));
    const ep = find(h, LAMP_ID);
    assert.deepEqual(ep.state.modeSelect.supportedModes.map((m: { label: string }) => m.label), ["None", "Candle", "Prism", "Sparkle"]);
    assert.equal(ep.state.modeSelect.currentMode, 3);
    assert.equal(numbers(h)[LAMP_ID], before[LAMP_ID]);

    // Stops 5 → 3: stops 4 and 5 go; the rest keep their numbers.
    await h.bridge.applyFeed(feedWith({ replace: [{ ...lamp, gradient_stops: 3 }] }));
    assert.equal(find(h, `${LAMP_ID}-gradient-4`), undefined);
    assert.equal(find(h, `${LAMP_ID}-gradient-5`), undefined);
    assert.equal(numbers(h)[`${LAMP_ID}-gradient-3`], before[`${LAMP_ID}-gradient-3`]);
    assert.equal(numbers(h)[`${LAMP_ID}-effect-speed`], before[`${LAMP_ID}-effect-speed`]);

    // Stops 3 → 6: the new stops are added, applied and wired.
    const six = { ...lamp, gradient_stops: 6, gradient: ["#ff0000", "#00ff00", "#0000ff", "#ffffff", "#ff00ff", "#00ffff"] };
    await h.bridge.applyFeed(feedWith({ replace: [six] }));
    const stop6 = find(h, `${LAMP_ID}-gradient-6`);
    assert.ok(stop6);
    assert.equal(stop6.state.onOff.onOff, true);
    await stop6.set({ colorControl: { currentHue: 0, currentSaturation: 254, colorMode: 0, enhancedColorMode: 0 } });
    stop6.events.colorControl.currentHue$Changed.emit(0, 1, remoteCtx);
    h.timers.advance(50);
    await settle();
    assert.equal(h.calls.length, 1);
    const [group, body] = h.calls[0]!.args as [string, { gradient: string[]; lights: string[] }];
    assert.equal(group, "living-room");
    assert.deepEqual(body.lights, ["floor_lamp"]);
    assert.equal(body.gradient.length, 6);
    assert.equal(body.gradient[5], "#ff0000");
    assert.equal(body.gradient[0], "#ff0000");
    assert.equal(body.gradient[1], "#00ff00");
    h.calls.length = 0;
    h.timers.advance(5000);
    await settle();
    await h.bridge.settled();

    // AC features: econo added, quiet removed; the sensor LED setting turns unknown.
    assert.equal(find(h, `${SENSOR_ID}-led`).state.onOff.onOff, true);
    await h.bridge.applyFeed(feedWith({
      replace: [six, acWith({ features: ["turbo", "sleep", "econo", "on_timer", "off_timer"] }), { ...dev<SensorDevice>(SENSOR), led_indication: null }],
    }));
    const ac = find(h, AC_ID);
    assert.deepEqual([...ac.parts].map((p: Endpoint) => p.id).sort(), [`${AC_ID}-econo`, `${AC_ID}-off-in-120`, `${AC_ID}-off-timer`, `${AC_ID}-on-timer`]);
    assert.equal(numbers(h)[AC_ID], before[AC_ID]);
    assert.equal(numbers(h)[`${AC_ID}-off-timer`], before[`${AC_ID}-off-timer`]);
    // The LED stays, with its endpoint number, and shows off while unknown.
    assert.equal(numbers(h)[`${SENSOR_ID}-led`], before[`${SENSOR_ID}-led`]);
    assert.equal(find(h, `${SENSOR_ID}-led`).state.onOff.onOff, false);
    assert.equal(h.calls.length, 0);
  } finally {
    await closeTestNode(h.t);
  }
});

test("test_switch_to_plain_keeps_main_numbers_and_lifts_stairs_motion", async () => {
  const h = await setup();
  try {
    await h.bridge.applyFeed(FEED);
    const before = numbers(h);
    const plain = feedWith({ layout: "plain" });
    await h.bridge.applyFeed(plain);
    await h.bridge.settled();
    const ids = h.bridge.summary().endpoints.map((e) => e.id);
    assert.deepEqual(new Set(ids), new Set(planIds(plain)));
    assert.equal(ids.length, 14, "9 devices + Stairs motion + the remote's 4 buttons");
    // Every device keeps its endpoint number; only the parts went away.
    for (const s of planEndpoints(plain)) if (s.kind !== "stairs_motion") assert.equal(numbers(h)[s.id], before[s.id], s.id);
    // Stairs motion is now its own bridged device under the aggregator, named and reachable.
    const motion = [...h.t.aggregator.parts].find((ep: any) => ep.id === "motion-stairs-motion") as any;
    assert.ok(motion, "Stairs motion is top level");
    assert.equal(motion.state.bridgedDeviceBasicInformation.nodeLabel, "Stairs motion");
    assert.equal(motion.state.bridgedDeviceBasicInformation.reachable, true);
    assert.equal(find(h, LAMP_ID).parts.size, 0);
    assert.equal(find(h, AC_ID).parts.size, 0);
    assert.equal(find(h, REMOTE_ID).parts.size, 4);
    assert.equal(h.calls.length, 0, "a layout change makes no Casatron call");
  } finally {
    await closeTestNode(h.t);
  }
});

test("test_ac_without_turbo_is_rebuilt_with_its_new_shape", async () => {
  const h = await setup();
  try {
    await h.bridge.applyFeed(FEED);
    assert.equal(find(h, AC_ID).state.fanControl.speedMax, 4);
    const before = numbers(h);
    await h.bridge.applyFeed(feedWith({ replace: [acWith({ features: ["quiet", "on_timer", "off_timer"] })] }));
    const ac = find(h, AC_ID);
    assert.equal(ac.state.fanControl.speedMax, 3);
    assert.equal(ac.state.fanControl.windSupport, undefined);
    assert.equal(ac.state.thermostat.systemMode, 4);
    // Rebuilt under the same ids: the AC and its parts keep their endpoint numbers.
    const after = numbers(h);
    for (const id of [AC_ID, `${AC_ID}-quiet`, `${AC_ID}-off-timer`, `${AC_ID}-on-timer`]) assert.equal(after[id], before[id], id);
    assert.equal(after[`${AC_ID}-off-in-120`], before[`${AC_ID}-off-in-120`]);
    // And back (turbo and sleep again): still the same number.
    await h.bridge.applyFeed(FEED);
    assert.equal(find(h, AC_ID).state.fanControl.speedMax, 4);
    assert.equal(numbers(h)[AC_ID], before[AC_ID]);
  } finally {
    await closeTestNode(h.t);
  }
});

// -- echo holds (carries P8, Task 13) ---------------------------------------------------------

test("test_ac_feed_seen_before_held_check", async () => {
  const h = await setup();
  try {
    await h.bridge.applyFeed(feedWith({ replace: [acWith()] }));
    const ac = find(h, AC_ID);
    assert.equal(ac.state.thermostat.systemMode, 4);

    // A controller sets Cool: one call, then the AC is held until confirmed.
    await ac.set({ thermostat: { systemMode: 3 } });
    ac.events.thermostat.systemMode$Changed.emit(3, 4, remoteCtx);
    h.timers.advance(700);
    await settle();
    assert.equal(h.calls.length, 1);
    assert.ok(h.echo.held(AC_ID));

    // Casatron still awaits the node: the snapshot (desired dry) is not shown.
    await h.bridge.applyFeed(feedWith({ replace: [acWith({ awaiting: true, desired: fields({ mode: "dry" }) })] }));
    assert.equal(ac.state.thermostat.systemMode, 3);

    // The first awaiting:false snapshot ends the hold and is shown at once.
    await h.bridge.applyFeed(feedWith({ replace: [acWith({ state: fields({ mode: "heat" }) })] }));
    assert.equal(h.echo.held(AC_ID), false);
    assert.equal(ac.state.thermostat.systemMode, 4);
    assert.equal(h.calls.length, 1);
  } finally {
    await closeTestNode(h.t);
  }
});

test("test_hold_expiry_reapplies_the_latest_snapshot", async () => {
  const h = await setup();
  try {
    await h.bridge.applyFeed(FEED);
    const lamp = find(h, LAMP_ID);
    await lamp.set({ levelControl: { currentLevel: 200 } });
    lamp.events.levelControl.currentLevel$Changed.emit(200, 127, remoteCtx);
    h.timers.advance(50);
    await settle();
    assert.equal(h.calls.length, 1);
    assert.ok(h.echo.held(LAMP_ID));

    // A snapshot during the hold is skipped...
    await h.bridge.applyFeed(feedWith({ replace: [{ ...dev<LightDevice>(LAMP), brightness_pct: 30 }] }));
    assert.equal(lamp.state.levelControl.currentLevel, 200);
    // ...and shown when the hold runs out, with no new feed.
    h.timers.advance(3000);
    await h.bridge.settled();
    assert.equal(h.echo.held(LAMP_ID), false);
    assert.equal(lamp.state.levelControl.currentLevel, pctToLevel(30));
    assert.equal(h.calls.length, 1);
  } finally {
    await closeTestNode(h.t);
  }
});

test("test_restore_applies_the_feed_even_while_held", async () => {
  const h = await setup();
  try {
    await h.bridge.applyFeed(FEED);
    const lamp = find(h, LAMP_ID);
    h.echo.hold(LAMP_ID, 10_000);
    await lamp.set({ levelControl: { currentLevel: 10 } });
    h.router.restoreOnly(LAMP_ID);
    await h.bridge.settled();
    assert.equal(lamp.state.levelControl.currentLevel, pctToLevel(50));
    assert.ok(h.echo.held(LAMP_ID), "restore does not release the hold");
  } finally {
    await closeTestNode(h.t);
  }
});

test("test_failed_call_restores_the_feed", async () => {
  const h = await setup({ failLights: true });
  try {
    await h.bridge.applyFeed(FEED);
    const lamp = find(h, LAMP_ID);
    await lamp.set({ levelControl: { currentLevel: 200 } });
    lamp.events.levelControl.currentLevel$Changed.emit(200, 127, remoteCtx);
    h.timers.advance(50);
    await settle();
    await h.bridge.settled();
    assert.equal(h.calls.length, 1);
    assert.equal(h.echo.held(LAMP_ID), false);
    assert.equal(lamp.state.levelControl.currentLevel, pctToLevel(50));
    h.timers.advance(30_000);
    await settle();
    assert.equal(h.calls.length, 1, "never retried");
  } finally {
    await closeTestNode(h.t);
  }
});

test("test_restore_never_throws", async () => {
  const h = await setup();
  const rejections: unknown[] = [];
  const onRejection = (err: unknown) => void rejections.push(err);
  process.on("unhandledRejection", onRejection);
  try {
    await h.bridge.applyFeed(FEED);
    // The sensor endpoint goes away behind the bridge's back: applying to it rejects.
    await find(h, SENSOR_ID).delete();
    assert.doesNotThrow(() => h.router.restoreOnly(SENSOR_ID));
    assert.doesNotThrow(() => h.bridge.restore(["no-such-endpoint"]));
    assert.doesNotThrow(() => h.bridge.restore(null as unknown as string[]));
    await h.bridge.settled();
    await settle();
    assert.deepEqual(rejections, []);
    assert.ok(h.logs.some((l) => l.includes(SENSOR_ID)), h.logs.join("\n"));
    // The bridge keeps working.
    await h.bridge.applyFeed(FEED);
    assert.equal(find(h, LAMP_ID).state.levelControl.currentLevel, pctToLevel(50));
  } finally {
    process.off("unhandledRejection", onRejection);
    await closeTestNode(h.t);
  }
});

// -- node lifecycle ------------------------------------------------------------------------------

test("test_prime_system_modes_on_commissioned_and_catch_rejection", { timeout: 10_000 }, async () => {
  const h = await setup();
  const rejections: unknown[] = [];
  const onRejection = (err: unknown) => void rejections.push(err);
  process.on("unhandledRejection", onRejection);
  try {
    await h.bridge.applyFeed(feedWith({ replace: [acWith()] }));
    const ac = find(h, AC_ID);
    const modes: number[] = [];
    ac.events.thermostat.systemMode$Changed.on((v: number) => void modes.push(v));
    /** Resolves once `n` modes have been shown (event-driven, not polled). */
    const shown = (n: number) => new Promise<void>((resolve) => {
      const check = () => void (modes.length >= n && resolve());
      check();
      ac.events.thermostat.systemMode$Changed.on(check);
    });
    hookLifecycle(h.t.node, h.bridge, (msg) => void h.logs.push(msg));

    /** The walk sets a mode, then waits 500 ms on the bridge's timers: the
     *  timer being scheduled marks the step. `next` is asked for before the
     *  walk (or its previous step) can schedule it. */
    let next = h.timers.nextTimer();
    const step = async () => {
      await next;
      next = h.timers.nextTimer();
      assert.equal(h.timers.pending, 1);
      h.timers.advance(500);
    };
    h.t.node.lifecycle.commissioned.emit({} as never);
    await step();
    await step();
    await shown(3);
    assert.deepEqual(modes, [8, 7, 4]);
    assert.equal(h.calls.length, 0);

    // The AC goes away mid-walk: the rejection is caught and logged.
    // (matter.js logs the failed set at ERROR; expected here, so kept out of the output.)
    Logger.level = LogLevel.FATAL;
    try {
      next = h.timers.nextTimer();
      const prime = h.bridge.primeAcModes();
      await step();
      await ac.delete();
      h.timers.advance(500);
      await prime;
      await settle();
    } finally {
      Logger.level = LogLevel.ERROR;
    }
    assert.deepEqual(rejections, []);
    assert.ok(h.logs.some((l) => l.includes("prim")), h.logs.join("\n"));
  } finally {
    process.off("unhandledRejection", onRejection);
    await closeTestNode(h.t);
  }
});

test("test_lifecycle_reset_runs_once_the_erased_node_is_back_online", async () => {
  // matter.js: decommissioned (last fabric gone), then erase() once idle, which
  // takes the node offline and back online. A commissioning before the erase cancels it.
  const h = await setup();
  try {
    let resets = 0;
    hookLifecycle(h.t.node, { primeAcModes: async () => undefined }, (msg) => void h.logs.push(msg), () => void resets++);
    const lc = h.t.node.lifecycle;
    await lc.online.emit({} as never);
    assert.equal(resets, 0, "a plain start is no reset");
    lc.decommissioned.emit({} as never);
    assert.equal(resets, 0, "nothing before the erase finishes");
    await lc.online.emit({} as never);
    assert.equal(resets, 1);
    await lc.online.emit({} as never);
    assert.equal(resets, 1, "once per decommissioning");
    // Commissioned again before the erase: matter.js keeps the node, so no rebuild.
    lc.decommissioned.emit({} as never);
    lc.commissioned.emit({} as never);
    await lc.online.emit({} as never);
    assert.equal(resets, 1);
  } finally {
    await closeTestNode(h.t);
  }
});

test("test_bridge_node_identity", async () => {
  const dir = tempDir();
  try {
    const { node, aggregator } = await createBridgeNode({
      port: 5540,
      pairing: { passcode: 24681357, discriminator: 3840 },
      environment: makeTestEnvironment(dir),
    });
    try {
      assert.equal(node.id, "casatron");
      assert.equal(aggregator.id, "aggregator");
      const bi = (node.state as any).basicInformation;
      assert.equal(bi.vendorName, "Casatron");
      assert.equal(bi.vendorId, 0xfff1);
      assert.equal(bi.productId, 0x8000);
      assert.equal(bi.productName, "Casatron bridge");
      assert.equal(bi.nodeLabel, "Casatron");
      assert.equal(bi.serialNumber, "casatron-bridge");
      assert.equal(bi.uniqueId, "casatron");
      const c = (node.state as any).commissioning;
      assert.equal(c.passcode, 24681357);
      assert.equal(c.discriminator, 3840);
      assert.match(c.pairingCodes.manualPairingCode, /^\d{11}$/);
      assert.equal((node.state as any).network.port, 5540);
    } finally {
      await node.close();
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

// -- cache ---------------------------------------------------------------------------------------

test("test_cache_saves_atomically_and_loads", () => {
  const dir = tempDir();
  try {
    const cache = new DeviceCache(dir);
    assert.deepEqual(cache.load(), {});
    assert.equal(cache.loadLayout(), null);
    const entries = { [SENSOR]: { device: dev<SensorDevice>(SENSOR), missingSince: 5 } };
    cache.save(entries, "flat");
    assert.deepEqual(cache.load(), entries);
    assert.equal(cache.loadLayout(), "flat");
    assert.ok(existsSync(join(dir, "known-devices.json")));
    assert.ok(!existsSync(join(dir, "known-devices.json.tmp")), "the temporary file was renamed");
    // A corrupt file reads as empty rather than stopping the bridge.
    writeFileSync(join(dir, "known-devices.json"), "{oops");
    assert.deepEqual(new DeviceCache(dir).load(), {});
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

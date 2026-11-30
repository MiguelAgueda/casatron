import assert from "node:assert/strict";
import { test } from "node:test";
import { CommandError, type AcCommandResult, type CommandSink } from "../src/commands.ts";
import { hexToXy, xyToHex } from "../src/convert.ts";
import {
  acFields,
  EchoGuard,
  IntentRouter,
  lightBody,
  sensorBody,
  stairsBody,
  type LightView,
  type StairsView,
} from "../src/intents.ts";
import type { EndpointSpec } from "../src/layout.ts";
import type { AcBody } from "../src/types.ts";
import { FakeTimers } from "./fake-timers.ts";

// -- fixtures ----------------------------------------------------------------------

const spec = (id: string, kind: EndpointSpec["kind"], deviceId: string, extra: Partial<EndpointSpec> = {}): EndpointSpec => ({
  id,
  kind,
  deviceId,
  label: id,
  children: [],
  ...extra,
});

const LAMP = spec("light-living-room-floor_lamp", "light", "living-room/floor_lamp");
const STOP3 = spec("light-living-room-floor_lamp-gradient-3", "gradient_stop", "living-room/floor_lamp", { index: 3 });
const PLAY = spec("light-living-room-play_left", "light", "living-room/play_left");
const GROUP = spec("group-living-room", "light_group", "living-room");
const STAIRS = spec("motion-stairs", "stairs_light", "stairs");
const STAIRS_MOTION = spec("motion-stairs-motion", "stairs_motion", "stairs");
const SENSOR = spec("sensor-stairs_motion_top", "sensor", "stairs_motion_top");

const EFFECTS = ["candle", "fireplace", "colorloop", "sunrise"];
const PEACH = "#ff933c";

const lampView = (over: Partial<LightView> = {}): LightView => ({
  lightName: "floor_lamp",
  effects: EFFECTS,
  level: 127, // 50 %
  stopColors: Array(5).fill(PEACH),
  plainHex: PEACH,
  plainKelvin: null,
  ...over,
});

const groupView = (): LightView => ({ ...lampView(), lightName: null, stopColors: [] });

const stairsView = (over: Partial<StairsView> = {}): StairsView => ({
  lightName: null,
  effects: EFFECTS,
  level: 254,
  stopColors: Array(5).fill("#ffa757"),
  plainHex: null,
  plainKelvin: 2700,
  lockLook: { kind: "white", brightness_pct: 100, kelvin: 2700 },
  ...over,
});

const RED = { mode: "hs", hue: 0, saturation: 254 } as const;
const BLUE = { mode: "ehs", enhancedHue: 43690, saturation: 254 } as const;

interface Call {
  at: number;
  method: string;
  target: string;
  body: unknown;
}

// A recording CommandSink. Each method's reply is replaceable per test.
function recordingSink(timers: FakeTimers) {
  const calls: Call[] = [];
  const replies = {
    light: async (): Promise<void> => {},
    motion: async (): Promise<void> => {},
    sensor: async (): Promise<void> => {},
    ac: async (): Promise<AcCommandResult> => ({ sent: true, reason: "sent" }),
  };
  const sink: CommandSink = {
    lightSet(group, body) {
      calls.push({ at: timers.now(), method: "lightSet", target: group, body: structuredClone(body) });
      return replies.light();
    },
    motionSettings(id, body) {
      calls.push({ at: timers.now(), method: "motionSettings", target: id, body: structuredClone(body) });
      return replies.motion();
    },
    sensorSettings(id, body) {
      calls.push({ at: timers.now(), method: "sensorSettings", target: id, body: structuredClone(body) });
      return replies.sensor();
    },
    acCommand(unit, body) {
      calls.push({ at: timers.now(), method: "acCommand", target: unit, body: structuredClone(body) });
      return replies.ac();
    },
  };
  return { sink, calls, replies };
}

function setup() {
  const timers = new FakeTimers();
  const { sink, calls, replies } = recordingSink(timers);
  const echo = new EchoGuard(timers);
  const restored: string[][] = [];
  const logged: unknown[] = [];
  const router = new IntentRouter(sink, echo, (ids) => restored.push([...ids]), timers, {
    log: (_msg, err) => logged.push(err),
  });
  return { timers, calls, replies, echo, restored, logged, router };
}

// Let promise callbacks (the sink's replies, the router's outcome handlers) run.
const settle = () => new Promise<void>((r) => setImmediate(r));

function deferred<T>() {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

// -- lightBody -------------------------------------------------------------------------

test("test_light_body_table", () => {
  const v = lampView();
  const L = { lights: ["floor_lamp"] };
  const green = hexToXy("#00ff00");
  const rows: [string, Parameters<typeof lightBody>[0], object | null][] = [
    ["off", { onOff: false }, { ...L, state: "off" }],
    ["on", { onOff: true }, { ...L, state: "on" }],
    ["level", { level: 200 }, { ...L, brightness_pct: 79 }],
    ["level 0 is 1 %", { level: 0 }, { ...L, brightness_pct: 1 }],
    ["hs", { color: RED }, { ...L, color: { hex: "#ff0000" } }],
    ["enhanced hs", { color: BLUE }, { ...L, color: { hex: "#0000ff" } }],
    ["xy", { color: { mode: "xy", ...green } }, { ...L, color: { hex: xyToHex(green.x, green.y) } }],
    ["ct", { color: { mode: "ct", mireds: 370 } }, { ...L, color: { kelvin: 2703 } }],
    ["effect none", { effectMode: 0 }, { ...L, effect: "none" }],
    ["effect 1 at the endpoint's level", { effectMode: 1 }, { ...L, effect: "candle", brightness_pct: 50 }],
    ["effect with level", { effectMode: 2, level: 254 }, { ...L, effect: "fireplace", brightness_pct: 100 }],
    ["effect out of range", { effectMode: 9 }, null],
    ["colour loop on", { colorLoop: true }, { ...L, effect: "colorloop", brightness_pct: 50 }],
    ["colour loop off", { colorLoop: false }, { ...L, effect: "none" }],
    ["transition", { level: 100, transitionDs: 25 }, { ...L, brightness_pct: 39, transition_s: 2.5 }],
    ["transition alone", { transitionDs: 10 }, null],
    ["start-up off", { startUpOnOff: 0 }, { ...L, power_on_behavior: "off" }],
    ["start-up on", { startUpOnOff: 1 }, { ...L, power_on_behavior: "on" }],
    ["start-up toggle", { startUpOnOff: 2 }, { ...L, power_on_behavior: "toggle" }],
    ["start-up previous", { startUpOnOff: null }, { ...L, power_on_behavior: "previous" }],
    ["start-up level", { startUpLevel: 254 }, { ...L, power_on_brightness_pct: 100 }],
    ["start-up level null", { startUpLevel: null }, null],
    ["start-up mireds", { startUpMireds: 370 }, { ...L, power_on_kelvin: 2703 }],
    ["start-up mireds null", { startUpMireds: null }, null],
    ["identify", { identify: true }, { ...L, identify: true }],
    ["identify blink", { identifyEffect: 0 }, { ...L, identify_effect: "blink" }],
    ["identify breathe", { identifyEffect: 1 }, { ...L, identify_effect: "breathe" }],
    ["identify okay", { identifyEffect: 2 }, { ...L, identify_effect: "okay" }],
    ["identify channel change", { identifyEffect: 11 }, { ...L, identify_effect: "channel_change" }],
    ["identify finish", { identifyEffect: 254 }, { ...L, identify_effect: "finish_effect" }],
    ["identify stop", { identifyEffect: 255 }, { ...L, identify_effect: "stop_effect" }],
    ["identify unknown effect", { identifyEffect: 7 }, null],
    ["stop 1", { stop: { index: 1 }, color: RED }, { ...L, gradient: ["#ff0000", PEACH, PEACH, PEACH, PEACH] }],
    ["effect speed", { effectSpeedMode: 50 }, { ...L, effect_speed: 0.5 }],
    ["effect colour", { effectColor: RED }, { ...L, effect_color: "#ff0000" }],
    ["effect colour white", { effectColor: { mode: "ct", mireds: 370 } }, { ...L, effect_color: "#ffa758" }],
    ["gradient style", { gradientStyleMode: 2 }, { ...L, gradient_style: "mirrored" }],
    ["gradient scale", { gradientScaleMode: 8 }, { ...L, gradient_scale: 1 }],
    ["gradient offset", { gradientOffsetMode: 248 }, { ...L, gradient_offset: 31 }],
    ["off wins over a look", { onOff: false, level: 100, color: RED }, { ...L, state: "off" }],
    ["effect none drops level", { effectMode: 0, level: 100 }, { ...L, effect: "none" }],
    ["nothing", {}, null],
  ];
  for (const [name, change, want] of rows) {
    assert.deepEqual(lightBody(change, v), want, name);
  }
  // The group endpoint omits `lights`, so Casatron applies it to every lamp.
  assert.deepEqual(lightBody({ onOff: true, level: 254 }, groupView()), { state: "on", brightness_pct: 100 });
  assert.deepEqual(lightBody({ effectMode: 3 }, groupView()), { effect: "colorloop", brightness_pct: 50 });
});

test("test_stop_write_without_gradient_fills_from_plain_colour", async () => {
  // Review Focus 5: the lamp shows a plain colour (feed gradient null), so the
  // stops mirror it. Writing stop 3 sends all five, only the third changed.
  const { timers, calls, router } = setup();
  router.light(STOP3, { stop: { index: 3 }, color: BLUE }, lampView());
  timers.advance(50);
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0]!.body, { lights: ["floor_lamp"], gradient: [PEACH, PEACH, "#0000ff", PEACH, PEACH] });
  assert.equal(calls[0]!.target, "living-room");

  // A white lamp whose view lists fewer stops than the stop written: the
  // missing ones take the plain white, never a short list.
  const white = lampView({ stopColors: ["#ffa757", "#ffa757"], plainHex: null, plainKelvin: 2700 });
  assert.deepEqual(lightBody({ stop: { index: 4 }, color: RED }, white), {
    lights: ["floor_lamp"],
    gradient: ["#ffa757", "#ffa757", "#ffa757", "#ff0000"],
  });
});

// -- the router: lights ------------------------------------------------------------------

test("test_light_burst_is_one_call_with_last_values", async () => {
  // Review Focus 4: on + level + colour + level again inside 50 ms -> one call.
  const { timers, calls, router } = setup();
  router.light(LAMP, { onOff: true }, lampView());
  timers.advance(10);
  router.light(LAMP, { level: 100 }, lampView());
  timers.advance(10);
  router.light(LAMP, { color: RED }, lampView());
  timers.advance(10);
  router.light(LAMP, { level: 200 }, lampView());
  timers.advance(19); // 49 ms
  assert.equal(calls.length, 0);
  timers.advance(1); // 50 ms
  assert.deepEqual(calls, [
    {
      at: 50,
      method: "lightSet",
      target: "living-room",
      body: { lights: ["floor_lamp"], state: "on", brightness_pct: 79, color: { hex: "#ff0000" } },
    },
  ]);
  timers.advance(5000);
  assert.equal(calls.length, 1);

  // A level drag: ten writes inside 50 ms, one call with the last level.
  for (let i = 1; i <= 10; i++) {
    router.light(LAMP, { level: i * 20 }, lampView());
    timers.advance(4);
  }
  timers.advance(50);
  assert.equal(calls.length, 2);
  assert.deepEqual(calls[1]!.body, { lights: ["floor_lamp"], brightness_pct: 79 });

  // Lamps gather on their own: two lamps in one gesture make two calls.
  router.light(LAMP, { onOff: false }, lampView());
  router.light(PLAY, { onOff: false }, lampView({ lightName: "play_left" }));
  timers.advance(50);
  assert.deepEqual(
    calls.slice(2).map((c) => c.body),
    [{ lights: ["floor_lamp"], state: "off" }, { lights: ["play_left"], state: "off" }],
  );
});

test("test_effect_and_level_in_one_burst_make_one_effect_call", async () => {
  // Carried from Task 4: a level-only call right after an effect starts can
  // cancel Casatron's effect brightness follow-up, so the burst is one body.
  const { timers, calls, router } = setup();
  router.light(LAMP, { effectMode: 2 }, lampView());
  timers.advance(20);
  router.light(LAMP, { level: 254 }, lampView());
  timers.advance(30);
  assert.deepEqual(calls.map((c) => c.body), [{ lights: ["floor_lamp"], effect: "fireplace", brightness_pct: 100 }]);

  // Level first, then the effect: the same one body.
  router.light(LAMP, { level: 64 }, lampView());
  router.light(LAMP, { effectMode: 1 }, lampView());
  timers.advance(50);
  assert.deepEqual(calls[1]!.body, { lights: ["floor_lamp"], effect: "candle", brightness_pct: 25 });

  // The last look wins: a colour then an effect is the effect; an effect then a colour is the colour.
  router.light(LAMP, { color: RED }, lampView());
  router.light(LAMP, { effectMode: 1 }, lampView());
  timers.advance(50);
  router.light(LAMP, { effectMode: 1 }, lampView());
  router.light(LAMP, { color: RED }, lampView());
  timers.advance(50);
  assert.deepEqual(calls.slice(2).map((c) => c.body), [
    { lights: ["floor_lamp"], effect: "candle", brightness_pct: 50 },
    { lights: ["floor_lamp"], color: { hex: "#ff0000" } },
  ]);

  // Two stops in one burst: one gradient with both changed.
  router.light(STOP3, { stop: { index: 3 }, color: BLUE }, lampView());
  router.light(LAMP, { stop: { index: 1 }, color: RED }, lampView());
  timers.advance(50);
  assert.deepEqual(calls[4]!.body, { lights: ["floor_lamp"], gradient: ["#ff0000", PEACH, "#0000ff", PEACH, PEACH] });
});

test("test_failed_call_restores_and_is_not_retried", async () => {
  const { timers, calls, replies, echo, restored, logged, router } = setup();
  replies.light = async () => {
    throw new CommandError(422, "effect must be 'none' or one of ...");
  };
  router.light(LAMP, { level: 200 }, lampView());
  timers.advance(50);
  await settle();
  assert.equal(calls.length, 1);
  assert.deepEqual(restored, [[LAMP.id]]);
  assert.equal(echo.held(LAMP.id), false);
  assert.equal(logged.length, 1);
  assert.ok(logged[0] instanceof CommandError);
  timers.advance(10000);
  await settle();
  assert.equal(calls.length, 1);

  // A network error (or a sink that throws at once) is handled the same way.
  replies.light = () => {
    throw new TypeError("fetch failed");
  };
  router.light(LAMP, { onOff: true }, lampView());
  timers.advance(50);
  await settle();
  assert.equal(calls.length, 2);
  assert.deepEqual(restored, [[LAMP.id], [LAMP.id]]);
  timers.advance(10000);
  await settle();
  assert.equal(calls.length, 2);
});

test("test_echo_hold_3s_lights", async () => {
  const { timers, echo, router } = setup();
  router.light(LAMP, { level: 200 }, lampView());
  // Held while the burst gathers, so a feed in those 50 ms can't undo the write.
  assert.equal(echo.held(LAMP.id), true);
  timers.advance(50); // the call
  await settle();
  timers.advance(2999);
  assert.equal(echo.held(LAMP.id), true);
  timers.advance(1); // 3 s after the call
  assert.equal(echo.held(LAMP.id), false);

  // Sensors and stairs hold 3 s from the call too.
  router.sensor(SENSOR, { holdTime: 30 });
  router.stairs(STAIRS, { onOff: true }, stairsView());
  timers.advance(50);
  timers.advance(2999);
  assert.equal(echo.held(SENSOR.id), true);
  assert.equal(echo.held(STAIRS.id), true);
  timers.advance(1);
  assert.equal(echo.held(SENSOR.id), false);
  assert.equal(echo.held(STAIRS.id), false);
});

test("test_null_light_body_restores_at_once_without_call", async () => {
  const { timers, calls, echo, restored, router } = setup();
  router.light(LAMP, { effectMode: 9 }, lampView());
  assert.deepEqual(restored, [[LAMP.id]]);
  assert.equal(echo.held(LAMP.id), false);
  timers.advance(1000);
  assert.equal(calls.length, 0);
});

test("test_older_burst_failure_does_not_restore_a_newer_write", async () => {
  // Restore is decided per call: a call that fails after the same endpoint has
  // written again must not undo the newer write.
  const { timers, calls, replies, echo, restored, router } = setup();
  const first = deferred<void>();
  replies.light = () => first.promise;
  router.light(LAMP, { level: 100 }, lampView());
  timers.advance(50); // call 1 in flight
  replies.light = async () => {};
  router.light(LAMP, { level: 200 }, lampView());
  first.reject(new CommandError(500, "boom"));
  await settle();
  assert.deepEqual(restored, []);
  assert.equal(echo.held(LAMP.id), true);
  timers.advance(50);
  await settle();
  assert.equal(calls.length, 2);
  assert.deepEqual(restored, []);
});

test("test_identify_trigger_effect_goes_through_the_router", async () => {
  // Ruling P10a: Identify.TriggerEffect is a controller command like any other.
  const { timers, calls, echo, router } = setup();
  router.light(LAMP, { identifyEffect: 1 }, lampView());
  // No attribute was commanded, so the feed is not held off.
  assert.equal(echo.held(LAMP.id), false);
  router.stairs(STAIRS, { identifyEffect: 254 }, stairsView());
  router.light(GROUP, { identify: true }, groupView());
  timers.advance(50);
  assert.deepEqual(
    calls.map((c) => [c.method, c.target, c.body]),
    [
      ["lightSet", "living-room", { lights: ["floor_lamp"], identify_effect: "breathe" }],
      ["motionSettings", "stairs", { strip: { identify_effect: "finish_effect" } }],
      ["lightSet", "living-room", { identify: true }],
    ],
  );
  assert.equal(echo.held(LAMP.id), false);
});

// -- stairs and sensors ---------------------------------------------------------------------

test("test_stairs_body_table", () => {
  const v = stairsView();
  const rows: [string, Parameters<typeof stairsBody>[0], object | null][] = [
    ["light on locks on", { onOff: true }, { mode: "on" }],
    ["light off locks off", { onOff: false }, { mode: "off" }],
    ["switch on is auto", { motionSwitch: true }, { mode: "auto" }],
    ["switch off is off", { motionSwitch: false }, { mode: "off" }],
    ["level", { level: 127 }, { mode: "on", lock_look: { kind: "white", brightness_pct: 50, kelvin: 2700 } }],
    ["colour", { color: RED }, { mode: "on", lock_look: { kind: "color", brightness_pct: 100, color: "#ff0000" } }],
    ["white", { color: { mode: "ct", mireds: 500 } }, { mode: "on", lock_look: { kind: "white", brightness_pct: 100, kelvin: 2000 } }],
    ["effect", { effectMode: 4, level: 64 }, { mode: "on", lock_look: { kind: "effect", brightness_pct: 25, effect: "sunrise" } }],
    ["colour loop", { colorLoop: true }, { mode: "on", lock_look: { kind: "effect", brightness_pct: 100, effect: "colorloop" } }],
    ["effect out of range", { effectMode: 9 }, null],
    [
      "stop",
      { stop: { index: 2 }, color: RED },
      { mode: "on", lock_look: { kind: "gradient", brightness_pct: 100, colors: ["#ffa757", "#ff0000", "#ffa757", "#ffa757", "#ffa757"] } },
    ],
    ["power-on", { startUpOnOff: 1 }, { strip: { power_on_behavior: "on" } }],
    ["power-on level", { startUpLevel: 127 }, { strip: { power_on_brightness_pct: 50 } }],
    ["power-on white", { startUpMireds: 250 }, { strip: { power_on_kelvin: 4000 } }],
    ["identify", { identify: true }, { strip: { identify: true } }],
    [
      "extras",
      { effectSpeedMode: 25, effectColor: RED, gradientStyleMode: 1, gradientScaleMode: 4, gradientOffsetMode: 12 },
      { strip: { effect_speed: 0.25, effect_color: "#ff0000", gradient_style: "scattered", gradient_scale: 0.5, gradient_offset: 1.5 } },
    ],
    ["transition alone", { transitionDs: 5 }, null],
    ["off wins over a look", { onOff: false, level: 10 }, { mode: "off" }],
    ["nothing", {}, null],
  ];
  for (const [name, change, want] of rows) {
    assert.deepEqual(stairsBody(change, v), want, name);
  }
  // An effect lock look: level keeps the effect; effect "None" goes back to a plain look.
  const fx = stairsView({ lockLook: { kind: "effect", brightness_pct: 40, effect: "candle" }, plainKelvin: null, plainHex: null });
  assert.deepEqual(stairsBody({ level: 254 }, fx), { mode: "on", lock_look: { kind: "effect", brightness_pct: 100, effect: "candle" } });
  assert.deepEqual(stairsBody({ effectMode: 0 }, fx), { mode: "on", lock_look: { kind: "white", brightness_pct: 40, kelvin: 2700 } });
  assert.deepEqual(stairsBody({ effectMode: 0 }, { ...fx, plainHex: "#00ff00" }), {
    mode: "on",
    lock_look: { kind: "color", brightness_pct: 40, color: "#00ff00" },
  });
  // A plain lock look keeps its kind on effect "None".
  assert.deepEqual(stairsBody({ effectMode: 0 }, v), { mode: "on", lock_look: { kind: "white", brightness_pct: 100, kelvin: 2700 } });
});

test("test_stairs_writes_route", async () => {
  const { timers, calls, echo, router } = setup();
  router.stairs(STAIRS, { onOff: false }, stairsView());
  timers.advance(50);
  router.stairs(STAIRS_MOTION, { motionSwitch: true }, stairsView());
  timers.advance(50);
  assert.deepEqual(
    calls.map((c) => [c.method, c.target, c.body]),
    [
      ["motionSettings", "stairs", { mode: "off" }],
      ["motionSettings", "stairs", { mode: "auto" }],
    ],
  );
  assert.equal(echo.held(STAIRS_MOTION.id), true);
  // The last mode in a burst wins: light On then switch On is auto.
  router.stairs(STAIRS, { onOff: true }, stairsView());
  router.stairs(STAIRS_MOTION, { motionSwitch: true }, stairsView());
  timers.advance(50);
  assert.deepEqual(calls[2]!.body, { mode: "auto" });
});

test("test_sensor_body_table", async () => {
  assert.deepEqual(sensorBody({ holdTime: 1 }), { occupancy_timeout: 1 });
  assert.deepEqual(sensorBody({ holdTime: 90 }), { occupancy_timeout: 90 });
  assert.deepEqual(sensorBody({ sensitivityMode: 0 }), { motion_sensitivity: "low" });
  assert.deepEqual(sensorBody({ sensitivityMode: 3 }), { motion_sensitivity: "very_high" });
  assert.deepEqual(sensorBody({ sensitivityMode: 4 }), { motion_sensitivity: "max" });
  assert.equal(sensorBody({ sensitivityMode: 5 }), null);
  assert.deepEqual(sensorBody({ led: false }), { led_indication: false });
  assert.deepEqual(sensorBody({ identify: true }), { identify: true });
  assert.equal(sensorBody({}), null);

  const { timers, calls, restored, router } = setup();
  router.sensor(SENSOR, { holdTime: 1 });
  timers.advance(50);
  assert.deepEqual(calls.map((c) => [c.method, c.target, c.body]), [["sensorSettings", "stairs_motion_top", { occupancy_timeout: 1 }]]);
  router.sensor(SENSOR, { sensitivityMode: 7 });
  assert.deepEqual(restored, [[SENSOR.id]]);
});

// -- AC ----------------------------------------------------------------------------------

const UNIT = "casita-1";
const AC = "ac-casita-1";
const QUIET = "ac-casita-1-quiet";

test("test_ac_fields_table", () => {
  const rows: [string, Parameters<typeof acFields>[0], Partial<AcBody> | null][] = [
    ["off", { onOff: false }, { mode: "off" }],
    ["on", { onOff: true }, { power: "on" }],
    ["system mode cool", { systemMode: 3 }, { mode: "cool" }],
    ["system mode fan only", { systemMode: 7 }, { mode: "fan_only" }],
    ["system mode sleep", { systemMode: 9 }, null],
    ["setpoint", { setpoint: 2349 }, { target_c: 23 }],
    ["setpoint clamped", { setpoint: 3500 }, { target_c: 30 }],
    ["fan mode low", { fanMode: 1 }, { fan: "low" }],
    ["fan mode auto by name", { fanMode: "Auto" }, { fan: "auto" }],
    ["fan mode off", { fanMode: 0 }, null],
    ["speed 4 is turbo", { speedSetting: 4 }, { fan: "turbo" }],
    ["speed 0", { speedSetting: 0 }, null],
    ["percent 60", { percentSetting: 60 }, { fan: "high" }],
    ["rock both", { rockSetting: { rockUpDown: true, rockLeftRight: true } }, { swing: "both" }],
    ["rock none", { rockSetting: { rockUpDown: false, rockLeftRight: false } }, { swing: "off" }],
    ["sleep wind", { windSetting: { sleepWind: true } }, { sleep: true }],
    ["no wind", { windSetting: {} }, { sleep: false }],
    ["quiet switch", { switch: { field: "quiet", on: true } }, { quiet: true }],
    ["unknown switch", { switch: { field: "beep", on: true } }, null],
    ["clean", { clean: true }, { clean_toggle: true }],
    ["clean off", { clean: false }, null],
    ["off timer", { offTimerMode: 12 }, { off_timer_min: 120 }],
    ["off timer cancel", { offTimerMode: 0 }, { off_timer_min: 0 }],
    ["on timer", { onTimerMode: 144 }, { on_timer_min: 1440 }],
    ["preset on", { preset: { minutes: 120, on: true } }, { off_timer_min: 120 }],
    ["preset off", { preset: { minutes: 120, on: false } }, null],
    ["nothing", {}, null],
  ];
  for (const [name, change, want] of rows) {
    assert.deepEqual(acFields(change, 4), want, name);
  }
  assert.deepEqual(acFields({ speedSetting: 4 }, 3), { fan: "high" });
});

test("test_fan_mode_off_restores_without_call", async () => {
  const { timers, calls, echo, restored, router } = setup();
  router.ac(UNIT, AC, { fanMode: 0 }, 4);
  assert.deepEqual(restored, [[AC]]);
  assert.equal(echo.held(AC), false);
  timers.advance(1000);
  await settle();
  assert.equal(calls.length, 0);
});

test("test_ac_hold_until_awaiting_clears", async () => {
  const { timers, calls, echo, restored, router } = setup();
  router.ac(UNIT, AC, { onOff: true }, 4);
  timers.advance(100);
  router.ac(UNIT, AC, { systemMode: 3 }, 4);
  router.ac(UNIT, AC, { setpoint: 2300 }, 4);
  assert.equal(echo.held(AC), true);
  // A feed that arrives before the call says nothing about this command.
  router.acFeedSeen(UNIT, false);
  assert.equal(echo.held(AC), true);
  timers.advance(600); // 700 ms: the call
  assert.deepEqual(calls.map((c) => [c.method, c.target, c.body]), [["acCommand", UNIT, { mode: "cool", target_c: 23 }]]);
  await settle();
  router.acFeedSeen(UNIT, true);
  timers.advance(10000);
  assert.equal(echo.held(AC), true);
  router.acFeedSeen(UNIT, false);
  assert.equal(echo.held(AC), false);
  assert.deepEqual(restored, []);

  // Without a feed saying `awaiting` cleared, the hold ends 25 s after the call.
  router.ac(UNIT, QUIET, { switch: { field: "quiet", on: true } }, 4);
  timers.advance(700);
  await settle();
  timers.advance(24999);
  assert.equal(echo.held(QUIET), true);
  timers.advance(1);
  assert.equal(echo.held(QUIET), false);
  assert.equal(calls.length, 2);
});

test("test_ac_stored_reason_restores", async () => {
  const { timers, replies, echo, restored, router } = setup();
  replies.ac = async () => ({ sent: false, reason: "stored" });
  router.ac(UNIT, AC, { setpoint: 2400 }, 4);
  router.ac(UNIT, QUIET, { switch: { field: "quiet", on: true } }, 4);
  timers.advance(700);
  await settle();
  // One window, one restore with both of its endpoints.
  assert.deepEqual(restored, [[AC, QUIET]]);
  assert.equal(echo.held(AC), false);
  assert.equal(echo.held(QUIET), false);

  replies.ac = async () => ({ sent: false, reason: "no change" });
  router.ac(UNIT, AC, { setpoint: 2400 }, 4);
  timers.advance(700);
  await settle();
  assert.deepEqual(restored, [[AC, QUIET], [AC]]);
  assert.equal(echo.held(AC), false);
});

test("test_ac_failure_restores_per_window", async () => {
  // Ruling P8: each window's outcome decides for the endpoints that wrote in
  // it, whatever order two windows settle in.
  const { timers, calls, replies, echo, restored, logged, router } = setup();
  const w1 = deferred<AcCommandResult>();
  replies.ac = () => w1.promise;
  router.ac(UNIT, AC, { systemMode: 3 }, 4);
  router.ac(UNIT, QUIET, { switch: { field: "quiet", on: true } }, 4);
  timers.advance(700); // window 1 in flight
  replies.ac = async () => ({ sent: true, reason: "sent" });
  router.ac(UNIT, AC, { setpoint: 2200 }, 4);
  timers.advance(700); // window 2 sent and answered
  await settle();
  w1.reject(new CommandError(422, "bad"));
  await settle();
  // Window 1 failed: QUIET wrote only there, so it is restored. AC wrote again
  // in window 2, which succeeded, so AC keeps its hold.
  assert.deepEqual(restored, [[QUIET]]);
  assert.equal(echo.held(QUIET), false);
  assert.equal(echo.held(AC), true);
  assert.equal(logged.length, 1);
  assert.equal(calls.length, 2);
  timers.advance(30000);
  await settle();
  assert.equal(calls.length, 2);
});

// -- EchoGuard -------------------------------------------------------------------------------

test("test_echo_guard_hold_release_and_expiry", () => {
  const timers = new FakeTimers();
  const expired: string[] = [];
  const echo = new EchoGuard(timers, (id) => expired.push(id));
  assert.equal(echo.held("a"), false);
  echo.hold("a", 3000);
  echo.hold("b", 3000);
  timers.advance(1000);
  echo.hold("a", 3000); // a new hold restarts the time
  echo.release("b"); // a release is not an expiry
  timers.advance(2999);
  assert.equal(echo.held("a"), true);
  assert.deepEqual(expired, []);
  timers.advance(1);
  assert.equal(echo.held("a"), false);
  assert.deepEqual(expired, ["a"]);
  assert.equal(timers.pending, 0);
});

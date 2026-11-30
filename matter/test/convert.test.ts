import assert from "node:assert/strict";
import { test } from "node:test";
import {
  actionToSwitch,
  batteryChargeLevel,
  batteryToPercent,
  centiToWholeC,
  enhancedHsToHex,
  fanFromFanMode,
  fanFromPercent,
  fanFromSpeed,
  fanToAttrs,
  hexToHs,
  hexToXy,
  hsToHex,
  kelvinToHex,
  kelvinToMireds,
  levelToPct,
  luxToMeasured,
  miredsToKelvin,
  minutesToTimerMode,
  modeToSystemMode,
  pctToLevel,
  rockToSwing,
  stairsAttrs,
  stepModes,
  swingToRock,
  systemModeToMode,
  tempToMeasured,
  timerModeToMinutes,
  timerModes,
  xyToHex,
} from "../src/convert.ts";
import { FakeTimers } from "./fake-timers.ts";

function near(hexA: string, hexB: string, tol: number): void {
  for (const i of [1, 3, 5]) {
    const a = parseInt(hexA.slice(i, i + 2), 16);
    const b = parseInt(hexB.slice(i, i + 2), 16);
    assert.ok(Math.abs(a - b) <= tol, `${hexA} vs ${hexB}`);
  }
}

test("level <-> percent", () => {
  assert.equal(levelToPct(1), 1);
  assert.equal(levelToPct(254), 100);
  assert.equal(levelToPct(127), 50);
  assert.equal(levelToPct(0), 1);
  assert.equal(pctToLevel(100), 254);
  assert.equal(pctToLevel(0), 1);
  assert.equal(pctToLevel(1), 3);
  assert.equal(pctToLevel(50), 127);
  assert.equal(pctToLevel(500), 254);
});

test("mireds <-> kelvin", () => {
  assert.equal(miredsToKelvin(153), 6536);
  assert.equal(miredsToKelvin(500), 2000);
  assert.equal(kelvinToMireds(6536, 153, 500), 153);
  assert.equal(kelvinToMireds(2000, 153, 500), 500);
  assert.equal(kelvinToMireds(10000, 153, 500), 153);
  assert.equal(kelvinToMireds(1000, 153, 500), 500);
  assert.equal(kelvinToMireds(2700, 153, 500), 370);
});

test("kelvin to hex matches color.py _kelvin_to_hex", () => {
  const want: [number, string][] = [
    [1000, "#ff4400"], [1900, "#ff8400"], [2200, "#ff9227"], [2700, "#ffa757"], [2703, "#ffa758"],
    [4000, "#ffcea6"], [6500, "#fffefa"], [6536, "#fffffb"], [10000, "#cadaff"],
  ];
  for (const [k, hex] of want) assert.equal(kelvinToHex(k), hex, String(k));
  assert.equal(kelvinToHex(500), "#ff4400"); // clamped to 1000 K
});

test("colour: hs, enhanced hs, xy to hex", () => {
  assert.equal(hsToHex(0, 254), "#ff0000");
  assert.equal(hsToHex(0, 0), "#ffffff");
  near(hsToHex(85, 254), "#00ff00", 2); // 85/254 of 360 = 120.47 deg
  assert.equal(enhancedHsToHex(0, 254), "#ff0000");
  near(enhancedHsToHex(21845, 254), "#00ff00", 1); // a third of 65535
  assert.equal(enhancedHsToHex(65535, 0), "#ffffff");
  assert.equal(xyToHex(0.64 * 65536, 0.33 * 65536), "#ff0000");
  near(xyToHex(0.3127 * 65536, 0.329 * 65536), "#ffffff", 2);
  assert.equal(xyToHex(0, 0), "#ffffff");
});

test("colour round trips within 2 per channel", () => {
  for (const hex of ["#ff0000", "#00ff00", "#0000ff", "#ffff00", "#00ffff"]) {
    const hs = hexToHs(hex);
    assert.ok(hs.hue >= 0 && hs.hue <= 254 && hs.saturation >= 0 && hs.saturation <= 254);
    near(hsToHex(hs.hue, hs.saturation), hex, 2);
    const xy = hexToXy(hex);
    assert.ok(xy.x >= 0 && xy.x <= 65279 && xy.y >= 0 && xy.y <= 65279);
    near(xyToHex(xy.x, xy.y), hex, 2);
  }
  assert.deepEqual(hexToHs("#ffffff"), { hue: 0, saturation: 0 });
  assert.deepEqual(hexToHs("#ff0000"), { hue: 0, saturation: 254 });
});

test("colour round trip of an in-between hue is within hue quantisation", () => {
  const hs = hexToHs("#ff8800");
  near(hsToHex(hs.hue, hs.saturation), "#ff8800", 4); // 254 hue steps: about 1.4 degrees each
  const xy = hexToXy("#ff8800");
  near(xyToHex(xy.x, xy.y), "#ff8800", 2);
});

test("sensor measurements", () => {
  assert.equal(luxToMeasured(0), 0);
  assert.equal(luxToMeasured(-3), 0);
  assert.equal(luxToMeasured(1), 1);
  assert.equal(luxToMeasured(10), 10001);
  assert.equal(luxToMeasured(1e9), 0xfffe);
  assert.equal(tempToMeasured(16.25), 1625);
  assert.equal(tempToMeasured(-0.5), -50);
  assert.equal(tempToMeasured(null), null);
  assert.equal(batteryToPercent(100), 200);
  assert.equal(batteryToPercent(0), 0);
  assert.equal(batteryToPercent(55), 110);
  assert.equal(batteryToPercent(150), 200);
  assert.equal(batteryChargeLevel(100), 0);
  assert.equal(batteryChargeLevel(21), 0);
  assert.equal(batteryChargeLevel(20), 1);
  assert.equal(batteryChargeLevel(11), 1);
  assert.equal(batteryChargeLevel(10), 2);
  assert.equal(batteryChargeLevel(0), 2);
});

test("fan to attributes", () => {
  assert.deepEqual(fanToAttrs("low", 4), { fanMode: "Low", speedSetting: 1, percentSetting: 25 });
  assert.deepEqual(fanToAttrs("medium", 4), { fanMode: "Medium", speedSetting: 2, percentSetting: 50 });
  assert.deepEqual(fanToAttrs("high", 4), { fanMode: "High", speedSetting: 3, percentSetting: 75 });
  assert.deepEqual(fanToAttrs("turbo", 4), { fanMode: "High", speedSetting: 4, percentSetting: 100 });
  assert.deepEqual(fanToAttrs("auto", 4), { fanMode: "Auto", speedSetting: null, percentSetting: null });
  assert.deepEqual(fanToAttrs("low", 3), { fanMode: "Low", speedSetting: 1, percentSetting: 33 });
  assert.deepEqual(fanToAttrs("medium", 3), { fanMode: "Medium", speedSetting: 2, percentSetting: 66 });
  assert.deepEqual(fanToAttrs("high", 3), { fanMode: "High", speedSetting: 3, percentSetting: 100 });
});

test("fan from speed, percent and fan mode", () => {
  assert.equal(fanFromSpeed(1, 4), "low");
  assert.equal(fanFromSpeed(2, 4), "medium");
  assert.equal(fanFromSpeed(3, 4), "high");
  assert.equal(fanFromSpeed(4, 4), "turbo");
  assert.equal(fanFromSpeed(0, 4), null);
  assert.equal(fanFromSpeed(3, 3), "high");
  assert.equal(fanFromSpeed(4, 3), "high");
  assert.equal(fanFromPercent(1, 4), "low");
  assert.equal(fanFromPercent(25, 4), "low");
  assert.equal(fanFromPercent(26, 4), "medium");
  assert.equal(fanFromPercent(50, 4), "medium");
  assert.equal(fanFromPercent(51, 4), "high");
  assert.equal(fanFromPercent(75, 4), "high");
  assert.equal(fanFromPercent(76, 4), "turbo");
  assert.equal(fanFromPercent(100, 4), "turbo");
  assert.equal(fanFromPercent(0, 4), null);
  assert.equal(fanFromPercent(33, 3), "low");
  assert.equal(fanFromPercent(34, 3), "medium");
  assert.equal(fanFromPercent(66, 3), "medium");
  assert.equal(fanFromPercent(67, 3), "high");
  assert.equal(fanFromPercent(0, 3), null);
  assert.equal(fanFromFanMode("Low"), "low");
  assert.equal(fanFromFanMode("Medium"), "medium");
  assert.equal(fanFromFanMode("High"), "high");
  assert.equal(fanFromFanMode("Auto"), "auto");
  assert.equal(fanFromFanMode("On"), "high");
  assert.equal(fanFromFanMode("Smart"), "auto");
  assert.equal(fanFromFanMode("Off"), null);
});

test("swing <-> rock", () => {
  assert.deepEqual(swingToRock("off"), { rockUpDown: false, rockLeftRight: false });
  assert.deepEqual(swingToRock("vertical"), { rockUpDown: true, rockLeftRight: false });
  assert.deepEqual(swingToRock("horizontal"), { rockUpDown: false, rockLeftRight: true });
  assert.deepEqual(swingToRock("both"), { rockUpDown: true, rockLeftRight: true });
  for (const s of ["off", "vertical", "horizontal", "both"] as const) {
    assert.equal(rockToSwing(swingToRock(s)), s);
  }
});

test("system mode and setpoint", () => {
  const rows: [number, string][] = [[0, "off"], [1, "auto"], [3, "cool"], [4, "heat"], [8, "dry"], [7, "fan_only"]];
  for (const [n, m] of rows) {
    assert.equal(systemModeToMode(n), m);
    assert.equal(modeToSystemMode(m), n);
  }
  assert.equal(systemModeToMode(5), null);
  assert.equal(systemModeToMode(9), null);
  assert.equal(modeToSystemMode("heat_cool"), null);
  assert.equal(centiToWholeC(2150), 22);
  assert.equal(centiToWholeC(2149), 21);
  assert.equal(centiToWholeC(500), 16);
  assert.equal(centiToWholeC(4000), 30);
  assert.equal(centiToWholeC(1600), 16);
});

test("timer modes", () => {
  const modes = timerModes();
  assert.equal(modes.length, 145);
  assert.deepEqual(modes[0], { label: "Off", mode: 0 });
  assert.equal(modes[1]?.label, "10 min");
  assert.equal(modes[5]?.label, "50 min");
  assert.equal(modes[6]?.label, "1 h");
  assert.equal(modes[7]?.label, "1 h 10 min");
  assert.equal(modes[144]?.label, "24 h");
  assert.deepEqual(modes[144], { label: "24 h", mode: 144 });
  assert.equal(minutesToTimerMode(120), 12);
  assert.equal(minutesToTimerMode(14), 1);
  assert.equal(minutesToTimerMode(0), 0);
  assert.equal(timerModeToMinutes(12), 120);
  assert.equal(timerModeToMinutes(0), 0);
  assert.equal(timerModeToMinutes(144), 1440);
});

test("step modes", () => {
  const speed = stepModes(101, 1, (v) => `${v}%`);
  assert.equal(speed.length, 101);
  assert.deepEqual(speed[0], { label: "0%", mode: 0 });
  assert.deepEqual(speed[100], { label: "100%", mode: 100 });
  const grad = stepModes(249, 0.125, (v) => String(v));
  assert.equal(grad.length, 249);
  assert.deepEqual(grad[0], { label: "0", mode: 0 });
  assert.deepEqual(grad[1], { label: "0.125", mode: 1 });
  assert.deepEqual(grad[248], { label: "31", mode: 248 });
});

test("stairs attributes", () => {
  assert.deepEqual(stairsAttrs("auto", false), { switchOn: true, lightOn: false });
  assert.deepEqual(stairsAttrs("auto", true), { switchOn: true, lightOn: true });
  assert.deepEqual(stairsAttrs("on", false), { switchOn: false, lightOn: true });
  assert.deepEqual(stairsAttrs("off", true), { switchOn: false, lightOn: false });
});

test("remote actions", () => {
  assert.deepEqual(actionToSwitch("on_press"), { button: 1, kind: "press" });
  assert.deepEqual(actionToSwitch("up_hold"), { button: 2, kind: "hold" });
  assert.deepEqual(actionToSwitch("down_press_release"), { button: 3, kind: "press_release" });
  assert.deepEqual(actionToSwitch("off_hold_release"), { button: 4, kind: "hold_release" });
  assert.deepEqual(actionToSwitch("up_hold_release"), { button: 2, kind: "hold_release" });
  assert.equal(actionToSwitch("recall_1"), null);
  assert.equal(actionToSwitch("on_wobble"), null);
  assert.equal(actionToSwitch(""), null);
});

test("fake timers fire in order and honour clear", () => {
  const t = new FakeTimers();
  const seen: string[] = [];
  t.setTimeout(() => seen.push("b"), 20);
  t.setTimeout(() => {
    seen.push("a");
    t.setTimeout(() => seen.push("c"), 5);
  }, 10);
  const h = t.setTimeout(() => seen.push("x"), 15);
  t.clearTimeout(h);
  t.advance(9);
  assert.deepEqual(seen, []);
  t.advance(11);
  assert.deepEqual(seen, ["a", "c", "b"]);
  assert.equal(t.now(), 20);
});

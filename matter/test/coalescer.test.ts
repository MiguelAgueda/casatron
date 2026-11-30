import assert from "node:assert/strict";
import { test } from "node:test";
import { AcCoalescer, type AcOutcome } from "../src/coalescer.ts";
import type { AcBody } from "../src/types.ts";
import { FakeTimers } from "./fake-timers.ts";

interface Call {
  at: number;
  unit: string;
  body: AcBody;
}

type Result = { sent: boolean; reason: string };

function setup(reply: (unit: string, body: AcBody) => Promise<Result> = async () => ({ sent: true, reason: "sent" })) {
  const timers = new FakeTimers();
  const calls: Call[] = [];
  const co = new AcCoalescer<Result>((unit, body) => {
    calls.push({ at: timers.now(), unit, body: { ...body } });
    return reply(unit, body);
  }, timers);
  return { timers, calls, co };
}

test("test_ac_writes_in_window_make_one_call", async () => {
  const { timers, calls, co } = setup();
  const p1 = co.add("casita-1", { mode: "cool" });
  timers.advance(300);
  const p2 = co.add("casita-1", { target_c: 23 });
  timers.advance(350); // 650 ms
  const p3 = co.add("casita-1", { fan: "high" });
  timers.advance(49); // 699 ms: the window is still open
  assert.equal(calls.length, 0);
  timers.advance(1); // 700 ms
  assert.deepEqual(calls, [{ at: 700, unit: "casita-1", body: { mode: "cool", target_c: 23, fan: "high" } }]);
  timers.advance(5000);
  assert.equal(calls.length, 1);
  // Every add of the window sees the one call's outcome (ruling P8).
  const expected: AcOutcome<Result> = {
    ok: true,
    body: { mode: "cool", target_c: 23, fan: "high" },
    result: { sent: true, reason: "sent" },
  };
  assert.deepEqual(await p1, expected);
  assert.deepEqual(await p2, expected);
  assert.deepEqual(await p3, expected);
  assert.equal(p1, p2);
});

test("test_mode_beats_power", () => {
  const { timers, calls, co } = setup();
  co.add("u", { power: "on" });
  co.add("u", { mode: "cool" });
  timers.advance(700);
  co.add("u", { mode: "heat" });
  co.add("u", { power: "on" });
  timers.advance(700);
  co.add("u", { power: "on", target_c: 22 });
  timers.advance(700);
  assert.deepEqual(
    calls.map((c) => c.body),
    [{ mode: "cool" }, { mode: "heat" }, { power: "on", target_c: 22 }],
  );
});

test("test_off_and_on_in_one_window_the_later_wins", () => {
  // A controller's Off is mode "off" and its On is power "on": within one
  // window the later gesture wins, never "mode beats power".
  const { timers, calls, co } = setup();
  co.add("u", { mode: "off" });
  timers.advance(300);
  co.add("u", { power: "on" });
  timers.advance(400);
  co.add("u", { power: "on" });
  timers.advance(300);
  co.add("u", { mode: "off" });
  timers.advance(400);
  // Off, On, then a real mode in the same window: the mode still beats power.
  co.add("u", { mode: "off" });
  co.add("u", { power: "on" });
  co.add("u", { mode: "cool" });
  timers.advance(700);
  // Off, then On with a setpoint: power on and the setpoint.
  co.add("u", { mode: "off" });
  co.add("u", { power: "on", target_c: 21 });
  timers.advance(700);
  assert.deepEqual(
    calls.map((c) => c.body),
    [{ power: "on" }, { mode: "off" }, { mode: "cool" }, { power: "on", target_c: 21 }],
  );
});

test("test_last_write_wins", () => {
  const { timers, calls, co } = setup();
  co.add("u", { target_c: 20, fan: "low" });
  timers.advance(100);
  co.add("u", { target_c: 21 });
  co.add("u", { target_c: 24, fan: undefined }); // an undefined field is no write
  co.add("u", { swing: "vertical" });
  timers.advance(600);
  assert.deepEqual(calls.map((c) => c.body), [{ target_c: 24, fan: "low", swing: "vertical" }]);
});

test("test_separate_units_separate_windows", () => {
  const { timers, calls, co } = setup();
  co.add("a", { mode: "cool" });
  timers.advance(400);
  co.add("b", { mode: "heat" });
  co.add("a", { target_c: 22 });
  timers.advance(300); // 700
  assert.deepEqual(calls, [{ at: 700, unit: "a", body: { mode: "cool", target_c: 22 } }]);
  timers.advance(400); // 1100
  assert.deepEqual(calls.slice(1), [{ at: 1100, unit: "b", body: { mode: "heat" } }]);
});

test("test_write_after_window_is_a_new_call", () => {
  const { timers, calls, co } = setup();
  co.add("u", { mode: "cool", target_c: 22 });
  timers.advance(700);
  timers.advance(100); // 800
  co.add("u", { fan: "auto" });
  timers.advance(699);
  assert.equal(calls.length, 1);
  timers.advance(1); // 1500
  assert.deepEqual(calls, [
    { at: 700, unit: "u", body: { mode: "cool", target_c: 22 } },
    { at: 1500, unit: "u", body: { fan: "auto" } }, // nothing carried over
  ]);
});

test("window opens at the first field and a later write does not extend it", () => {
  const { timers, calls, co } = setup();
  co.add("u", { mode: "cool" });
  timers.advance(699);
  co.add("u", { target_c: 25 });
  timers.advance(1);
  assert.deepEqual(calls, [{ at: 700, unit: "u", body: { mode: "cool", target_c: 25 } }]);
});

test("add reports the window's result and a later window gets its own promise", async () => {
  const replies: Result[] = [{ sent: false, reason: "stored" }, { sent: true, reason: "sent" }];
  const { timers, co } = setup(async () => replies.shift()!);
  const first = co.add("u", { target_c: 22 });
  timers.advance(700);
  const second = co.add("u", { mode: "cool" });
  assert.notEqual(first, second);
  timers.advance(700);
  assert.deepEqual(await first, { ok: true, body: { target_c: 22 }, result: { sent: false, reason: "stored" } });
  assert.deepEqual(await second, { ok: true, body: { mode: "cool" }, result: { sent: true, reason: "sent" } });
});

test("add reports a failed send as an error outcome, never retried", async () => {
  const boom = new Error("422 turbo needs the casita firmware");
  const { timers, calls, co } = setup(async () => {
    throw boom;
  });
  const p = co.add("u", { fan: "turbo" });
  timers.advance(700);
  assert.deepEqual(await p, { ok: false, body: { fan: "turbo" }, error: boom });
  timers.advance(60_000);
  assert.equal(calls.length, 1);
});

test("a send that throws synchronously is reported too", async () => {
  const timers = new FakeTimers();
  const boom = new Error("sync");
  const co = new AcCoalescer(() => {
    throw boom;
  }, timers);
  const p = co.add("u", { mode: "dry" });
  timers.advance(700);
  assert.deepEqual(await p, { ok: false, body: { mode: "dry" }, error: boom });
});

test("the window length is configurable", () => {
  const timers = new FakeTimers();
  const calls: AcBody[] = [];
  const co = new AcCoalescer(async (_u, b) => calls.push(b), timers, 100);
  co.add("u", { mode: "cool" });
  timers.advance(99);
  assert.equal(calls.length, 0);
  timers.advance(1);
  assert.equal(calls.length, 1);
});

test("an empty window sends nothing and reports a skipped outcome", async () => {
  const { timers, calls, co } = setup();
  const p = co.add("u", { fan: undefined });
  timers.advance(700);
  const o = await p;
  assert.equal(calls.length, 0);
  assert.equal(o.ok, false);
  assert.deepEqual(o.body, {});
  assert.equal(!o.ok && o.skipped, true);
  // The next add opens a fresh window that does send.
  co.add("u", { mode: "cool" });
  timers.advance(700);
  assert.equal(calls.length, 1);
});

import assert from "node:assert/strict";
import { test } from "node:test";
import { CasatronCommands, CommandError, CommandTimeoutError } from "../src/commands.ts";
import { FakeTimers } from "./fake-timers.ts";

interface Seen {
  method: string;
  url: string;
  headers: Record<string, string>;
  body: unknown;
}

function fakeFetch(reply: (url: string) => Response | Promise<Response>) {
  const seen: Seen[] = [];
  const fn = (async (input: string | URL | Request, init?: RequestInit) => {
    const url = String(input);
    seen.push({
      method: init?.method ?? "GET",
      url,
      headers: Object.fromEntries(new Headers(init?.headers).entries()),
      body: typeof init?.body === "string" ? JSON.parse(init.body) : init?.body,
    });
    return reply(url);
  }) as typeof fetch;
  return { fn, seen };
}

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

test("test_commands_post_shape_and_source_header", async () => {
  const { fn, seen } = fakeFetch((url) =>
    url.includes("/api/bridge/") ? json(200, { ok: true, sent: false, reason: "stored" }) : json(200, { ok: true }),
  );
  const c = new CasatronCommands("http://casatron.test/", fn);

  await c.lightSet("living-room", { lights: ["living-room/floor_lamp"], brightness_pct: 40 });
  await c.motionSettings("stairs", { mode: "auto" });
  await c.sensorSettings("stairs_motion_top", { occupancy_timeout: 1 });
  const r = await c.acCommand("casita-1", { mode: "cool", target_c: 23 });

  assert.deepEqual(r, { sent: false, reason: "stored" });
  assert.deepEqual(
    seen.map((s) => [s.method, s.url, s.body]),
    [
      ["POST", "http://casatron.test/api/lights/living-room/set", { lights: ["living-room/floor_lamp"], brightness_pct: 40 }],
      ["POST", "http://casatron.test/api/motion/stairs/settings", { mode: "auto" }],
      ["POST", "http://casatron.test/api/sensors/stairs_motion_top/settings", { occupancy_timeout: 1 }],
      ["POST", "http://casatron.test/api/bridge/units/casita-1/command", { mode: "cool", target_c: 23 }],
    ],
  );
  for (const s of seen) {
    assert.equal(s.headers["content-type"], "application/json");
    assert.equal(s.headers["x-casatron-source"], "matter");
  }
});

test("test_command_error_is_thrown_not_retried", async () => {
  const { fn, seen } = fakeFetch(() =>
    json(422, { detail: "turbo needs the casita firmware that reports extras; reflash first" }),
  );
  const c = new CasatronCommands("http://casatron.test", fn);
  await assert.rejects(c.acCommand("casita-1", { fan: "turbo" }), (e: unknown) => {
    assert.ok(e instanceof CommandError);
    assert.equal(e.status, 422);
    assert.equal(e.detail, "turbo needs the casita firmware that reports extras; reflash first");
    return true;
  });
  assert.equal(seen.length, 1);
});

test("a 5xx without a JSON body throws CommandError with the text, once", async () => {
  const { fn, seen } = fakeFetch(() => new Response("Internal Server Error", { status: 500 }));
  const c = new CasatronCommands("http://casatron.test", fn);
  await assert.rejects(c.lightSet("living-room", { state: "off" }), (e: unknown) => {
    assert.ok(e instanceof CommandError);
    assert.equal(e.status, 500);
    assert.equal(e.detail, "Internal Server Error");
    return true;
  });
  assert.equal(seen.length, 1);
});

test("a network error propagates as-is, once", async () => {
  let calls = 0;
  const fn = (async () => {
    calls++;
    throw new TypeError("fetch failed");
  }) as typeof fetch;
  const c = new CasatronCommands("http://casatron.test", fn);
  await assert.rejects(c.sensorSettings("s", { led_indication: true }), TypeError);
  assert.equal(calls, 1);
});

test("an AC response without sent/reason is a CommandError", async () => {
  const { fn } = fakeFetch(() => json(200, { ok: true }));
  const c = new CasatronCommands("http://casatron.test", fn);
  await assert.rejects(c.acCommand("u", { mode: "off" }), CommandError);
});

test("ids are path-encoded", async () => {
  const { fn, seen } = fakeFetch(() => json(200, { ok: true }));
  const c = new CasatronCommands("http://casatron.test", fn);
  await c.lightSet("a b/c", { state: "on" });
  assert.equal(seen[0]!.url, "http://casatron.test/api/lights/a%20b%2Fc/set");
});

test("CommandError carries status and detail", () => {
  const e = new CommandError(422);
  assert.equal(e.status, 422);
  assert.equal(e.detail, "");
  assert.ok(e instanceof Error);
  assert.equal(e.name, "CommandError");
});

// A fetch that never answers on its own; it rejects only if `honourSignal` and the signal aborts.
function hungFetch(honourSignal: boolean) {
  const signals: AbortSignal[] = [];
  let calls = 0;
  const fn = ((_input: string | URL | Request, init?: RequestInit) => {
    calls++;
    return new Promise<Response>((_res, rej) => {
      const s = init?.signal;
      if (s) signals.push(s);
      if (honourSignal && s) s.addEventListener("abort", () => rej(s.reason));
    });
  }) as typeof fetch;
  return { fn, signals, calls: () => calls };
}

test("test_request_times_out_after_10s_once", async () => {
  for (const honourSignal of [true, false]) {
    const timers = new FakeTimers();
    const { fn, signals, calls } = hungFetch(honourSignal);
    const c = new CasatronCommands("http://casatron.test", fn, { timers });
    const outcome: { v: unknown } = { v: "pending" };
    const p = c.lightSet("living-room", { state: "on" }).then(
      () => (outcome.v = "resolved"),
      (e: unknown) => (outcome.v = e),
    );
    timers.advance(9999);
    await new Promise((r) => setImmediate(r));
    const now = (): unknown => outcome.v;
    assert.equal(now(), "pending");
    timers.advance(1);
    await p;
    const err = now();
    assert.ok(err instanceof CommandTimeoutError, String(err));
    assert.equal(err.ms, 10000);
    assert.equal(signals[0]!.aborted, true);
    assert.equal(calls(), 1);
    // A timeout, not a retry.
    timers.advance(60_000);
    await new Promise((r) => setImmediate(r));
    assert.equal(calls(), 1);
    assert.equal(timers.pending, 0);
  }
});

test("an answered request clears its timeout", async () => {
  const timers = new FakeTimers();
  const { fn } = fakeFetch(() => json(200, { ok: true }));
  const c = new CasatronCommands("http://casatron.test", fn, { timers, timeoutMs: 500 });
  await c.motionSettings("stairs", { mode: "on" });
  assert.equal(timers.pending, 0);
});

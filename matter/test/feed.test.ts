import assert from "node:assert/strict";
import { test } from "node:test";
import { FeedClient, FeedLoop } from "../src/feed.ts";
import type { Feed } from "../src/types.ts";
import { FakeTimers } from "./fake-timers.ts";

const BASE = "http://casatron.test";

const feed = (version: number): Feed => ({ version, layout: "composed", devices: [], events: [] });
const ok = (version: number) => new Response(JSON.stringify(feed(version)), { status: 200 });

type Step = Response | Error | "hang";

/** A fetch that answers from a script; once the script is empty it hangs (a held long-poll). */
function scriptedFetch(script: Step[] | ((n: number) => Step)) {
  const calls: { method: string; path: string }[] = [];
  const fn = ((input: string | URL | Request, init?: RequestInit) => {
    const u = new URL(String(input));
    calls.push({ method: init?.method ?? "GET", path: u.pathname + u.search });
    const step = Array.isArray(script) ? (script.shift() ?? "hang") : script(calls.length);
    if (step === "hang") {
      return new Promise<Response>((_res, rej) => {
        init?.signal?.addEventListener("abort", () => rej(init.signal!.reason));
      });
    }
    return step instanceof Error ? Promise.reject(step) : Promise.resolve(step);
  }) as typeof fetch;
  return { fn, calls, afters: () => calls.map((c) => Number(new URL(BASE + c.path).searchParams.get("after"))) };
}

/** Let every pending promise chain settle. */
async function flush(): Promise<void> {
  for (let i = 0; i < 10; i++) await new Promise((r) => setImmediate(r));
}

/** Advance fake time in steps, settling promises between steps. */
async function tick(timers: FakeTimers, ms: number, step = 500): Promise<void> {
  for (let done = 0; done < ms; done += step) {
    timers.advance(Math.min(step, ms - done));
    await flush();
  }
}

function recorder() {
  const log: string[] = [];
  const feeds: number[] = [];
  return {
    log,
    feeds,
    handlers: {
      onFeed: async (f: Feed) => {
        feeds.push(f.version);
      },
      onReachable: (r: boolean) => {
        log.push(`reachable:${r}`);
      },
      onDisabled: () => {
        log.push("disabled");
      },
    },
  };
}

test("test_poll_url_and_disabled", async () => {
  const { fn, calls } = scriptedFetch([ok(7), new Response('{"detail":"off"}', { status: 404 }), new Response("x", { status: 500 })]);
  const c = new FeedClient(BASE + "/", fn);
  assert.deepEqual(await c.poll(5, 25), feed(7));
  assert.equal(await c.poll(0, 0), "disabled");
  await assert.rejects(c.poll(7, 25), /500/);
  assert.deepEqual(calls, [
    { method: "GET", path: "/api/bridge/devices?after=5&wait=25" },
    { method: "GET", path: "/api/bridge/devices?after=0&wait=0" },
    { method: "GET", path: "/api/bridge/devices?after=7&wait=25" },
  ]);
});

test("a 200 whose body is not a feed is an error", async () => {
  const { fn } = scriptedFetch([new Response('{"devices": []}', { status: 200 }), new Response("not json", { status: 200 })]);
  const c = new FeedClient(BASE, fn);
  await assert.rejects(c.poll(0, 25));
  await assert.rejects(c.poll(0, 25));
});

test("test_poll_resets_after_to_zero_after_error", async () => {
  // Casatron restarts: a network error, then a 5xx, then it comes back with a
  // LOWER version (clock skew). The poll after each error must use after=0.
  const timers = new FakeTimers();
  const s = scriptedFetch([ok(100), new TypeError("fetch failed"), ok(101), new Response("boom", { status: 502 }), ok(5)]);
  const r = recorder();
  const loop = new FeedLoop(new FeedClient(BASE, s.fn), r.handlers, timers);
  loop.start();
  await flush();
  assert.deepEqual(s.afters(), [0, 100]); // success → the response's version
  await tick(timers, 1500);
  assert.deepEqual(s.afters(), [0, 100]); // waiting retryMs (2 s) after the error
  await tick(timers, 500);
  assert.deepEqual(s.afters(), [0, 100, 0, 101]); // the poll at after=101 gets the 502
  await tick(timers, 2000);
  assert.deepEqual(s.afters(), [0, 100, 0, 101, 0, 5]); // never max(seen)
  assert.deepEqual(r.feeds, [100, 101, 5]);
  loop.stop();
});

test("next after is the response's version even when it goes down without an error", async () => {
  const timers = new FakeTimers();
  const s = scriptedFetch([ok(500), ok(3), ok(4)]);
  const r = recorder();
  const loop = new FeedLoop(new FeedClient(BASE, s.fn), r.handlers, timers);
  loop.start();
  await flush();
  assert.deepEqual(s.afters(), [0, 500, 3, 4]);
  assert.deepEqual(r.feeds, [500, 3, 4]);
  assert.deepEqual(s.calls[0]!.path, "/api/bridge/devices?after=0&wait=25");
  loop.stop();
});

test("test_unreachable_after_30s_then_reachable", async () => {
  const timers = new FakeTimers();
  let up = false;
  let first = true;
  const s = scriptedFetch(() => {
    if (first) {
      first = false;
      return ok(1); // one success at t=0
    }
    return up ? "hang" : new TypeError("fetch failed");
  });
  const r = recorder();
  const loop = new FeedLoop(new FeedClient(BASE, s.fn), r.handlers, timers);
  loop.start();
  await flush();
  assert.deepEqual(r.log, []); // reachable is assumed at start; the first success says nothing
  await tick(timers, 29_500); // every retry fails
  assert.ok(s.calls.length > 10);
  assert.deepEqual(r.log, []);
  await tick(timers, 500); // t = 30 s since the last success
  assert.deepEqual(r.log, ["reachable:false"]);
  await tick(timers, 30_000);
  assert.deepEqual(r.log, ["reachable:false"]); // once, not every retry
  up = true;
  first = true; // the next poll succeeds, then a long-poll is held
  await tick(timers, 2000);
  assert.deepEqual(r.log, ["reachable:false", "reachable:true"]);
  await tick(timers, 10_000);
  assert.deepEqual(r.log, ["reachable:false", "reachable:true"]);
  loop.stop();
});

test("unreachable fires 30 s after start when Casatron never answers", async () => {
  const timers = new FakeTimers();
  const s = scriptedFetch(() => new TypeError("fetch failed"));
  const r = recorder();
  const loop = new FeedLoop(new FeedClient(BASE, s.fn), r.handlers, timers);
  loop.start();
  await tick(timers, 29_999, 1000);
  assert.deepEqual(r.log, []);
  await tick(timers, 1);
  assert.deepEqual(r.log, ["reachable:false"]);
  assert.ok(s.afters().every((a) => a === 0));
  loop.stop();
});

test("a held poll that never returns still turns unreachable after 30 s", async () => {
  const timers = new FakeTimers();
  const s = scriptedFetch([]); // hangs at once
  const r = recorder();
  const loop = new FeedLoop(new FeedClient(BASE, s.fn), r.handlers, timers);
  loop.start();
  await tick(timers, 30_000, 5000);
  assert.deepEqual(r.log, ["reachable:false"]);
  loop.stop();
});

test("404 → onDisabled once, polls every 30 s with after=0, then resumes", async () => {
  const timers = new FakeTimers();
  const off = () => new Response('{"detail":"off"}', { status: 404 });
  const s = scriptedFetch([off(), off(), off(), ok(9)]);
  const r = recorder();
  const loop = new FeedLoop(new FeedClient(BASE, s.fn), r.handlers, timers);
  loop.start();
  await flush();
  assert.equal(s.calls.length, 1);
  await tick(timers, 29_500);
  assert.equal(s.calls.length, 1);
  await tick(timers, 500);
  assert.equal(s.calls.length, 2);
  await tick(timers, 60_000, 1000); // disabled long past 30 s: never "unreachable"
  assert.deepEqual(r.log, ["disabled"]);
  assert.deepEqual(r.feeds, [9]);
  assert.deepEqual(s.afters(), [0, 0, 0, 0, 9]);
  loop.stop();
});

test("an onFeed failure is a feed error: after=0, retry after 2 s, reported", async () => {
  const timers = new FakeTimers();
  const s = scriptedFetch([ok(40), ok(41)]);
  const errors: unknown[] = [];
  let failed = false;
  const loop = new FeedLoop(
    new FeedClient(BASE, s.fn),
    {
      onFeed: async () => {
        if (!failed) {
          failed = true;
          throw new Error("apply failed");
        }
      },
      onReachable: () => {},
      onDisabled: () => {},
      onError: (e) => errors.push(e),
    },
    timers,
  );
  loop.start();
  await flush();
  assert.deepEqual(s.afters(), [0]);
  await tick(timers, 2000);
  assert.deepEqual(s.afters(), [0, 0, 41]);
  assert.equal(errors.length, 1);
  loop.stop();
});

test("stop() ends polling and aborts the held poll", async () => {
  const timers = new FakeTimers();
  const s = scriptedFetch(() => new TypeError("fetch failed"));
  const r = recorder();
  const loop = new FeedLoop(new FeedClient(BASE, s.fn), r.handlers, timers);
  loop.start();
  await flush();
  loop.stop();
  const n = s.calls.length;
  await tick(timers, 120_000, 2000);
  assert.equal(s.calls.length, n);
  assert.deepEqual(r.log, []);
  assert.equal(timers.pending, 0);

  const h = scriptedFetch([]);
  const loop2 = new FeedLoop(new FeedClient(BASE, h.fn), r.handlers, timers);
  loop2.start();
  await flush();
  loop2.stop(); // the hanging fetch rejects with the abort; nothing is retried
  await tick(timers, 10_000, 2000);
  assert.equal(h.calls.length, 1);
});

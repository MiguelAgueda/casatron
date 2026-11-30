import assert from "node:assert/strict";
import { existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { DeviceCache } from "../src/cache.ts";
import { planEndpoints } from "../src/layout.ts";
import { BridgeService, formatPlan, pageStatusOf, readConfig } from "../src/main.ts";
import { createBridgeNode } from "../src/node.ts";
import { loadOrCreatePairing } from "../src/pairing.ts";
import type { Feed } from "../src/types.ts";
import { FakeTimers } from "./fake-timers.ts";
import { actAsController, makeTestEnvironment } from "./helpers.ts";

const FEED: Feed = JSON.parse(readFileSync(new URL("./fixtures/feed.json", import.meta.url), "utf8"));
const BASE = "http://casatron.test";
const START = Date.parse("2026-11-30T12:00:00Z");

// -- config and --plan ----------------------------------------------------------------------

test("test_read_config_defaults_and_flags", () => {
  assert.deepEqual(readConfig({ MATTER_STORAGE_PATH: "/var/lib/casatron-matter" }, []), {
    casatronUrl: "http://127.0.0.1:80",
    storagePath: "/var/lib/casatron-matter",
    matterPort: 5540,
    pagePort: 8484,
    plan: false,
  });
  assert.deepEqual(
    readConfig({ CASATRON_URL: "http://127.0.0.1:8080", MATTER_STORAGE_PATH: "/tmp/x", MATTER_PORT: "5541", BRIDGE_PAGE_PORT: "9000" }, ["--plan"]),
    { casatronUrl: "http://127.0.0.1:8080", storagePath: "/tmp/x", matterPort: 5541, pagePort: 9000, plan: true },
  );
  // --plan needs no storage; running the bridge does.
  assert.equal(readConfig({}, ["--plan"]).storagePath, null);
  assert.throws(() => readConfig({}, []), /MATTER_STORAGE_PATH/);
  assert.throws(() => readConfig({ MATTER_STORAGE_PATH: "/x", MATTER_PORT: "nope" }, []), /MATTER_PORT/);
});

test("test_format_plan_is_an_indented_tree", () => {
  const text = formatPlan(planEndpoints(FEED));
  const lines = text.trimEnd().split("\n");
  assert.equal(lines.length, 44);
  assert.equal(lines[0], "light-living-room-play_left  light  \"Play Left\"  (living-room/play_left)");
  assert.ok(lines.includes("  light-living-room-floor_lamp-gradient-3  gradient_stop  \"gradient 3\""), text);
  assert.ok(lines.includes("ac-casita-1  ac  \"Bedroom\"  (casita-1)"), text);
  assert.ok(lines.includes("  ac-casita-1-off-in-120  ac_preset  \"off in 2 h\""), text);
});

// -- the service: startup, cache, disabled ---------------------------------------------------

type Step = Response | Error | "hang";

/** A fetch that answers feed polls from a script (then holds them, like a quiet
 *  long-poll) and records every request. */
function scriptedFetch(script: Step[]) {
  const calls: { method: string; path: string }[] = [];
  const fn = ((input: string | URL | Request, init?: RequestInit) => {
    const u = new URL(String(input));
    calls.push({ method: init?.method ?? "GET", path: u.pathname });
    const step = script.shift() ?? "hang";
    if (step === "hang") {
      return new Promise<Response>((_res, rej) => {
        init?.signal?.addEventListener("abort", () => rej(init.signal!.reason));
      });
    }
    return step instanceof Error ? Promise.reject(step) : Promise.resolve(step);
  }) as typeof fetch;
  return { fn, calls, script };
}

const ok = (f: Feed) => new Response(JSON.stringify(f), { status: 200 });
const refused = () => new TypeError("fetch failed: ECONNREFUSED");

async function flush(): Promise<void> {
  for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r));
}

async function tick(timers: FakeTimers, ms: number, step = 1000): Promise<void> {
  for (let done = 0; done < ms; done += step) {
    timers.advance(Math.min(step, ms - done));
    await flush();
  }
}

/** Wait (real time, bounded) until `cond` holds: node start/close are real async work. */
async function until(cond: () => boolean, what: string): Promise<void> {
  for (let i = 0; i < 500 && !cond(); i++) await new Promise((r) => setTimeout(r, 10));
  assert.ok(cond(), `timed out waiting for ${what}`);
}

function service(dir: string, fetchFn: typeof fetch) {
  const timers = new FakeTimers();
  const logs: string[] = [];
  const fatal: unknown[] = [];
  const svc = new BridgeService({
    casatronUrl: BASE,
    cache: new DeviceCache(dir),
    timers,
    startedAt: START,
    fetch: fetchFn,
    log: (msg) => void logs.push(msg),
    onFatal: (err) => void fatal.push(err),
    createNode: () => createBridgeNode({ port: 5540, pairing: { passcode: 24681357, discriminator: 3840 }, environment: makeTestEnvironment(dir) }),
  });
  return { svc, timers, logs, fatal };
}

const reachable = (svc: BridgeService): boolean[] =>
  [...(svc.aggregator?.parts ?? [])].map((ep: any) => ep.state.bridgedDeviceBasicInformation.reachable);

test("test_service_waits_for_the_first_feed_then_starts_the_node", async () => {
  const dir = mkdtempSync(join(tmpdir(), "casatron-main-test-"));
  const f = scriptedFetch([ok(FEED)]);
  const { svc, fatal } = service(dir, f.fn);
  try {
    svc.start();
    await until(() => svc.node?.lifecycle.isOnline === true, "the node to start");
    assert.equal([...svc.aggregator!.parts].length, 9);
    assert.ok(reachable(svc).every((r) => r));
    assert.ok(f.calls.every((c) => c.method === "GET"), JSON.stringify(f.calls));
    assert.deepEqual(fatal, []);
    const ps = svc.pageStatus();
    assert.equal(ps.commissioned, false);
    assert.match(ps.manualCode ?? "", /^\d{11}$/);
    assert.match(ps.qrCode ?? "", /^MT:/);
    assert.ok((ps.qrText ?? "").length > 0);
    assert.ok(ps.endpoints.length >= 9 && ps.lastFeedAt !== null && ps.casatronReachable);
    assert.ok(svc.pairingLines().some((l) => /\d{4}-\d{3}-\d{4}|\d{11}/.test(l)), svc.pairingLines().join("\n"));
  } finally {
    await svc.stop();
    rmSync(dir, { recursive: true, force: true });
  }
  assert.equal(svc.node, null);
});

test("test_service_starts_from_cache_after_30s_unreachable", async () => {
  const dir = mkdtempSync(join(tmpdir(), "casatron-main-test-"));
  new DeviceCache(dir).save(Object.fromEntries(FEED.devices.map((d) => [d.id, { device: d, missingSince: null }])), "composed");
  // Casatron refuses every poll (FeedLoop retries every 2 s).
  const f = scriptedFetch(Array.from({ length: 16 }, refused));
  const { svc, timers, logs } = service(dir, f.fn);
  try {
    svc.start();
    await flush();
    assert.ok(logs.some((l) => l.includes("ECONNREFUSED")), "feed errors are logged");
    await tick(timers, 29_000);
    assert.equal(svc.node, null, "no node before 30 s");
    await tick(timers, 1_000);
    await until(() => svc.node?.lifecycle.isOnline === true, "the node to start from the cache");
    assert.equal([...svc.aggregator!.parts].length, 9);
    assert.ok(reachable(svc).every((r) => r === false), "every endpoint unreachable");
    assert.ok(f.calls.every((c) => c.method === "GET"), "zero Casatron calls");

    // The feed returns: reachable.
    f.script.length = 0;
    f.script.push(ok(FEED));
    await tick(timers, 2_000);
    await until(() => reachable(svc).every((r) => r), "reachable again");
    assert.ok(f.calls.every((c) => c.method === "GET"));
  } finally {
    await svc.stop();
    rmSync(dir, { recursive: true, force: true });
  }
});

test("test_service_with_empty_cache_waits_for_casatron", async () => {
  const dir = mkdtempSync(join(tmpdir(), "casatron-main-test-"));
  const f = scriptedFetch(Array.from({ length: 40 }, refused));
  const { svc, timers } = service(dir, f.fn);
  try {
    svc.start();
    await tick(timers, 60_000);
    assert.equal(svc.node, null);
  } finally {
    await svc.stop();
    rmSync(dir, { recursive: true, force: true });
  }
});

test("test_service_disabled_closes_the_node_and_polls_every_30s", async () => {
  const dir = mkdtempSync(join(tmpdir(), "casatron-main-test-"));
  const disabled = () => new Response('{"detail":"Not Found"}', { status: 404 });
  // One feed (the node starts), then Casatron says the bridge is disabled.
  const f = scriptedFetch([ok(FEED), disabled(), disabled()]);
  const { svc, timers, logs } = service(dir, f.fn);
  try {
    svc.start();
    await until(() => logs.some((l) => /node closed/i.test(l)), "the node to close");
    const started = logs.findIndex((l) => /node started/i.test(l));
    const off = logs.findIndex((l) => /disabled/i.test(l));
    assert.ok(started >= 0 && off > started, logs.join("\n"));
    assert.equal(svc.node, null);
    const polls = f.calls.length;
    assert.equal(polls, 2);
    await tick(timers, 29_000);
    assert.equal(f.calls.length, polls, "no poll before 30 s");
    await tick(timers, 1_000);
    assert.equal(f.calls.length, polls + 1);
    await flush();
    assert.equal(svc.node, null, "still no node while disabled");
  } finally {
    await svc.stop();
    rmSync(dir, { recursive: true, force: true });
  }
});

test("test_service_rebuilds_after_the_last_fabric_is_removed", async () => {
  // matter.js factory-resets the node once its last fabric is gone (decommissioned,
  // then ServerNode.erase() when idle). The erase closes every behaviour, so the
  // bridge's listeners die with it; the service rebuilds the stack.
  const dir = mkdtempSync(join(tmpdir(), "casatron-main-test-"));
  const pairing = loadOrCreatePairing(dir);
  const pairingText = readFileSync(join(dir, "pairing.json"), "utf8");
  const f = scriptedFetch([ok(FEED)]);
  const timers = new FakeTimers();
  const logs: string[] = [];
  const fatal: unknown[] = [];
  const svc = new BridgeService({
    casatronUrl: BASE,
    cache: new DeviceCache(dir),
    timers,
    startedAt: START,
    fetch: f.fn,
    log: (msg) => void logs.push(msg),
    onFatal: (err) => void fatal.push(err),
    createNode: () => createBridgeNode({ port: 5540, pairing, environment: makeTestEnvironment(dir) }),
  });
  const lamp = (): any => [...svc.aggregator!.parts].find((p) => p.id === "light-living-room-floor_lamp");
  const posts = () => f.calls.filter((c) => c.method === "POST");
  try {
    svc.start();
    await until(() => svc.node?.lifecycle.isOnline === true, "the node to start");
    const first = svc.node!;
    const code = svc.pageStatus().manualCode;
    assert.ok(existsSync(join(dir, "known-devices.json")));

    // Before: a controller Off reaches Casatron.
    f.script.push(new Response("{}", { status: 200 }));
    await actAsController(lamp(), (a) => a.onOff.off());
    await tick(timers, 100, 100); // the light gather window
    await until(() => posts().length === 1, "the first POST");

    // The last fabric is removed: matter.js emits decommissioned, then erases the node.
    await first.act((agent) => first.lifecycle.decommissioned.emit(agent.context));
    await first.erase();
    await until(() => svc.node !== null && svc.node !== first && svc.node.lifecycle.isOnline, "the rebuilt node");
    await flush();

    // The rebuilt node shows the same devices, reachable, with the same pairing code.
    assert.equal([...svc.aggregator!.parts].length, 9);
    assert.ok(reachable(svc).every((r) => r));
    assert.equal(svc.pageStatus().manualCode, code);
    assert.equal(readFileSync(join(dir, "pairing.json"), "utf8"), pairingText, "pairing.json survives");
    assert.ok(existsSync(join(dir, "known-devices.json")), "the device cache survives");

    // After: a controller change still reaches Casatron (the rebuilt lamp shows the feed's On).
    assert.equal(lamp().state.onOff.onOff, true);
    f.script.push(new Response("{}", { status: 200 }));
    await actAsController(lamp(), (a) => a.onOff.off());
    await tick(timers, 100, 100);
    await until(() => posts().length === 2, "a POST after the rebuild");
    assert.deepEqual(fatal, []);
    assert.ok(logs.some((l) => /rebuil/i.test(l)), logs.join("\n"));
  } finally {
    await svc.stop();
    rmSync(dir, { recursive: true, force: true });
  }
});

test("test_page_status_of_a_commissioned_node_has_no_codes", () => {
  const node = { state: { commissioning: {
    commissioned: true,
    pairingCodes: { manualPairingCode: "34970112332", qrPairingCode: "MT:Y.K9042C00KA0648G00" },
    fabrics: { 1: { label: "ST", rootVendorId: 0x1234 } },
  } } } as any;
  const ps = pageStatusOf(node, { summary: () => ({ endpoints: [], lastFeedAt: 5 }), casatronReachable: true });
  assert.equal(ps.commissioned, true);
  assert.deepEqual([ps.manualCode, ps.qrCode, ps.qrText], [null, null, null]);
  assert.deepEqual(ps.fabrics, [{ label: "ST", vendorId: 0x1234 }]);
});

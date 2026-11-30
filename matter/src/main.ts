// casatron-matter: the Matter bridge's entry point (spec 5, 10-12).
//
//   CASATRON_URL         Casatron's API (default http://127.0.0.1:80)
//   MATTER_STORAGE_PATH  matter.js storage, pairing.json, known-devices.json (required)
//   MATTER_PORT          Matter UDP port (default 5540)
//   BRIDGE_PAGE_PORT     the read-only status page (default 8484)
//   MATTER_MDNS_NETWORKINTERFACE, MATTER_ENDPOINT_VALIDATION are read by matter.js.
//
// `--plan`: one feed poll, print the planned endpoint tree, exit (no Matter node).
//
// Startup: pairing → the first feed (or, after 30 s without Casatron and with a
// non-empty cache, the cached devices, all unreachable) → node.start(). A 404
// from the feed (bridge disabled in Casatron) closes the node, or never starts
// one, and the feed is polled every 30 s.
import { realpathSync } from "node:fs";
import { fileURLToPath } from "node:url";
import type { Endpoint, ServerNode } from "@matter/main";
import { QrCode } from "@matter/main/types";
import { Bridge, createBridge } from "./bridge.ts";
import { DeviceCache } from "./cache.ts";
import { CasatronCommands } from "./commands.ts";
import { FeedClient, FeedLoop, type FeedLoopOpts } from "./feed.ts";
import { planEndpoints, type EndpointSpec } from "./layout.ts";
import { startPage, type PageStatus } from "./page.ts";
import { createBridgeNode, hookLifecycle, pairingLines, type Log } from "./node.ts";
import { loadOrCreatePairing } from "./pairing.ts";
import { realTimers, type Timers } from "./timers.ts";
import type { Feed } from "./types.ts";

// -- config ------------------------------------------------------------------------------

export interface Config {
  casatronUrl: string;
  /** Null only with `--plan`, which needs none. */
  storagePath: string | null;
  matterPort: number;
  pagePort: number;
  plan: boolean;
}

function port(env: Record<string, string | undefined>, name: string, fallback: number): number {
  const v = env[name];
  if (v === undefined || v === "") return fallback;
  const n = Number(v);
  if (!Number.isInteger(n) || n < 0 || n > 65535) throw new Error(`${name} must be a port number, not ${JSON.stringify(v)}`);
  return n;
}

export function readConfig(env: Record<string, string | undefined>, argv: string[]): Config {
  const plan = argv.includes("--plan");
  const storagePath = env.MATTER_STORAGE_PATH || null;
  if (storagePath === null && !plan) throw new Error("MATTER_STORAGE_PATH is required (the systemd unit sets /var/lib/casatron-matter)");
  return {
    casatronUrl: env.CASATRON_URL || "http://127.0.0.1:80",
    storagePath,
    matterPort: port(env, "MATTER_PORT", 5540),
    pagePort: port(env, "BRIDGE_PAGE_PORT", 8484),
    plan,
  };
}

/** The planned endpoints as an indented tree: `id  kind  "label"  (Casatron id)`. */
export function formatPlan(specs: EndpointSpec[]): string {
  const lines: string[] = [];
  for (const s of specs) {
    lines.push(`${s.id}  ${s.kind}  ${JSON.stringify(s.label)}  (${s.deviceId})`);
    for (const c of s.children) lines.push(`  ${c.id}  ${c.kind}  ${JSON.stringify(c.label)}`);
  }
  return `${lines.join("\n")}\n`;
}

function emptyStatus(): PageStatus {
  return { commissioned: false, manualCode: null, qrCode: null, qrText: null, fabrics: [], endpoints: [], lastFeedAt: null, casatronReachable: false };
}

type PageNode = { state: { commissioning: Pick<ServerNode["state"]["commissioning"], "commissioned" | "pairingCodes" | "fabrics"> } };

/** The page's view of a node and bridge. Pairing codes only while uncommissioned. */
export function pageStatusOf(node: PageNode, bridge: Pick<Bridge, "summary" | "casatronReachable">): PageStatus {
  const status = emptyStatus();
  const c = node.state.commissioning;
  status.commissioned = c.commissioned;
  if (!c.commissioned) {
    status.manualCode = c.pairingCodes.manualPairingCode;
    status.qrCode = c.pairingCodes.qrPairingCode;
    status.qrText = QrCode.get(c.pairingCodes.qrPairingCode).trimEnd();
  }
  status.fabrics = Object.values(c.fabrics).map((f) => ({ label: f.label, vendorId: Number(f.rootVendorId) }));
  const sum = bridge.summary();
  status.endpoints = sum.endpoints;
  status.lastFeedAt = sum.lastFeedAt;
  status.casatronReachable = bridge.casatronReachable;
  return status;
}

// -- the service ---------------------------------------------------------------------------

export interface ServiceDeps {
  casatronUrl: string;
  cache: DeviceCache;
  timers: Timers;
  /** Wall-clock ms of the start; remote actions from before are ignored. */
  startedAt: number;
  log: Log;
  createNode: () => Promise<{ node: ServerNode; aggregator: Endpoint }>;
  fetch?: typeof fetch;
  /** The node could not be created or started: the process should exit (systemd restarts it). */
  onFatal?: (err: unknown) => void;
  loopOpts?: FeedLoopOpts;
}

interface Stack {
  node: ServerNode;
  aggregator: Endpoint;
  bridge: Bridge;
}

/** The feed loop and, once there is something to show, the node and the bridge. */
export class BridgeService {
  #d: ServiceDeps;
  #loop: FeedLoop;
  #sink: CasatronCommands;
  #stack: Promise<Stack> | null = null;
  #ready: Stack | null = null;
  #closing: Promise<void> = Promise.resolve();
  /** The last feed, and whether Casatron answers: what a rebuilt stack shows first. */
  #lastFeed: Feed | null = null;
  #casatronOk = true;

  constructor(deps: ServiceDeps) {
    this.#d = deps;
    const fetchFn = deps.fetch ?? fetch;
    this.#sink = new CasatronCommands(deps.casatronUrl, fetchFn, { timers: deps.timers });
    this.#loop = new FeedLoop(new FeedClient(deps.casatronUrl, fetchFn), {
      onFeed: (f) => this.#onFeed(f),
      onReachable: (ok) => this.#onReachable(ok),
      onDisabled: () => this.#onDisabled(),
      onError: (err) => deps.log(`Casatron feed: ${err instanceof Error ? err.message : String(err)}`),
    }, deps.timers, deps.loopOpts);
  }

  get node(): ServerNode | null {
    return this.#ready?.node ?? null;
  }

  get aggregator(): Endpoint | null {
    return this.#ready?.aggregator ?? null;
  }

  get bridge(): Bridge | null {
    return this.#ready?.bridge ?? null;
  }

  /** What to pair with while uncommissioned (logged at start; for the page too). */
  pairingLines(): string[] {
    return this.#ready === null ? [] : pairingLines(this.#ready.node);
  }

  /** What the page shows: pairing codes only while uncommissioned. */
  pageStatus(): PageStatus {
    const s = this.#ready;
    return s === null ? emptyStatus() : pageStatusOf(s.node, s.bridge);
  }

  start(): void {
    this.#loop.start();
  }

  async stop(): Promise<void> {
    this.#loop.stop();
    const s = this.#stack;
    this.#stack = null;
    this.#ready = null;
    if (s !== null) await this.#close(s);
    await this.#closing;
  }

  async #onFeed(f: Feed): Promise<void> {
    this.#lastFeed = f;
    this.#casatronOk = true;
    if (this.#stack === null) {
      // The first feed builds the endpoints before the node is announced.
      await this.#create((b) => b.applyFeed(f));
      return;
    }
    const s = await this.#stack;
    await s.bridge.applyFeed(f);
  }

  #onReachable(ok: boolean): void {
    this.#casatronOk = ok;
    if (this.#stack !== null) {
      this.#stack
        .then((s) => s.bridge.setCasatronReachable(ok))
        .catch((err: unknown) => this.#d.log("marking reachability failed", err));
      if (!ok) this.#d.log("Casatron unreachable for 30 s: every device shows unreachable");
      return;
    }
    if (ok) return;
    if (Object.keys(this.#d.cache.load()).length === 0) {
      this.#d.log("Casatron unreachable and no known devices yet: waiting for the feed");
      return;
    }
    this.#d.log("Casatron unreachable for 30 s: starting from known-devices.json");
    this.#create((b) => b.startFromCache()).catch(() => undefined);
  }

  #onDisabled(): void {
    this.#d.log("the Matter bridge is disabled in Casatron (matter.enabled); polling every 30 s");
    const s = this.#stack;
    this.#stack = null;
    this.#ready = null;
    if (s !== null) this.#closing = this.#close(s);
  }

  /** The node was factory reset after its last fabric was removed (hookLifecycle):
   *  the erase closed every behaviour, so the bridge's listeners are gone and a
   *  controller's change would reach nothing. Rebuild the stack the way a
   *  re-enable does: close that node and create a fresh one showing the last feed.
   *  pairing.json and known-devices.json are the bridge's own files, untouched by
   *  the erase, so the owner pairs again with the same code. If the rebuild
   *  fails, onFatal exits the process and systemd restarts it. */
  #onReset(stack: Promise<Stack>): void {
    if (this.#stack !== stack) return;
    this.#d.log("the Matter node was factory reset (last fabric removed): rebuilding the bridge; pair again with the same code");
    this.#stack = null;
    this.#ready = null;
    const before = this.#closing;
    this.#closing = before.then(() => this.#close(stack));
    const feed = this.#lastFeed;
    const ok = this.#casatronOk;
    // Remote actions in the last feed happened before this rebuild: never shown again.
    const startedAt = Math.max(this.#d.startedAt, this.#d.timers.now());
    this.#create(async (b) => {
      if (feed === null) {
        await b.startFromCache();
        return;
      }
      await b.applyFeed({ ...feed, events: [] });
      if (!ok) await b.setCasatronReachable(false);
    }, startedAt).catch(() => undefined);
  }

  /** Create the node and the bridge, run `first` (endpoints in place), then start the node. */
  #create(first: (b: Bridge) => Promise<void>, startedAt = this.#d.startedAt): Promise<Stack> {
    let p!: Promise<Stack>;
    p = (async () => {
      await this.#closing;
      const { node, aggregator } = await this.#d.createNode();
      const { bridge } = createBridge({
        aggregator,
        sink: this.#sink,
        cache: this.#d.cache,
        timers: this.#d.timers,
        startedAt,
        log: this.#d.log,
      });
      hookLifecycle(node, bridge, this.#d.log, () => this.#onReset(p));
      await first(bridge);
      await node.start();
      const s = { node, aggregator, bridge };
      if (this.#stack === p) this.#ready = s;
      this.#d.log("Matter node started");
      for (const line of pairingLines(node)) this.#d.log(line);
      return s;
    })();
    this.#stack = p;
    p.catch((err: unknown) => {
      if (this.#stack === p) this.#stack = null;
      this.#d.log("the Matter node could not start", err);
      this.#d.onFatal?.(err);
    });
    return p;
  }

  async #close(s: Promise<Stack>): Promise<void> {
    try {
      const { node, bridge } = await s;
      await bridge.settled();
      await node.close();
      this.#d.log("Matter node closed");
    } catch (err) {
      this.#d.log("closing the Matter node failed", err);
    }
  }
}

// -- entry point ---------------------------------------------------------------------------------

const log: Log = (msg, err) => (err === undefined ? console.log(msg) : console.warn(msg, err));

async function printPlan(casatronUrl: string): Promise<number> {
  const r = await new FeedClient(casatronUrl).poll(0, 0);
  if (r === "disabled") {
    console.error("the Matter bridge is disabled in Casatron (GET /api/bridge/devices answered 404)");
    return 1;
  }
  process.stdout.write(formatPlan(planEndpoints(r)));
  return 0;
}

export async function main(argv: string[], env: Record<string, string | undefined>): Promise<void> {
  const config = readConfig(env, argv);
  if (config.plan) {
    process.exitCode = await printPlan(config.casatronUrl);
    return;
  }
  const storage = config.storagePath!;
  const pairing = loadOrCreatePairing(storage);
  const svc = new BridgeService({
    casatronUrl: config.casatronUrl,
    cache: new DeviceCache(storage),
    timers: realTimers,
    startedAt: Date.now(),
    log,
    createNode: () => createBridgeNode({ port: config.matterPort, pairing }),
    onFatal: () => process.exit(1),
  });
  let stopping = false;
  const shutdown = (signal: string) => {
    if (stopping) return;
    stopping = true;
    log(`${signal}: closing the Matter node`);
    setTimeout(() => process.exit(0), 10_000).unref();
    svc.stop().then(() => process.exit(0), (err: unknown) => {
      log("shutdown failed", err);
      process.exit(1);
    });
  };
  process.on("SIGTERM", () => shutdown("SIGTERM"));
  process.on("SIGINT", () => shutdown("SIGINT"));
  log(`casatron-matter: Casatron at ${config.casatronUrl}, Matter port ${config.matterPort}, storage ${storage}`);
  startPage(config.pagePort, () => svc.pageStatus()).then(
    (p) => log(`status page on port ${p.port}`),
    (err: unknown) => log("the status page could not start", err),
  );
  svc.start();
}

const invoked = process.argv[1] !== undefined && realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url));
if (invoked) {
  main(process.argv.slice(2), process.env).catch((err: unknown) => {
    console.error(err instanceof Error ? err.message : err);
    process.exit(1);
  });
}

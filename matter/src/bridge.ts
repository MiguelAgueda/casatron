// The bridge (spec 9, 11): reconciles each feed snapshot into the endpoint tree
// under the aggregator and shows it, keeps a missing device 24 h, marks
// everything unreachable while Casatron is, rebuilds from the cache when
// Casatron is down at start, and turns remote actions into Switch events.
//
// Loop safety (spec 9.2): applying the feed only calls the device modules'
// `apply*` (local `set()`); this module never imports commands.ts. The router
// is used for `acFeedSeen` and is handed to the endpoints' wiring, which reaches
// it only from a controller's change.
//
// Echo holds (9.7): an endpoint a controller changed is held by the EchoGuard;
// its device tree is not shown a snapshot while any of its endpoints is held.
// When a hold runs out (EchoGuard `onExpire`) the latest snapshot is shown, as
// the long-poll does not repeat a snapshot it skipped. The router's restore
// (a failed or meaningless write) shows the latest snapshot even while held.
// Every change to the tree runs one at a time.
import { Endpoint } from "@matter/main";
import { applyAc, buildAc, buildAcPart, primeSystemModes, wireAc } from "./devices/ac.ts";
import { applyLight, buildLight, buildLightPart, effectModes, lightView, wireLight } from "./devices/light.ts";
import { applyRemote, buildRemote, buildRemotePart, SwitchEmitter, wireRemote } from "./devices/remote.ts";
import { applySensor, buildSensor, buildSensorPart, wireSensor } from "./devices/sensor.ts";
import { applyStairs, buildStairs, buildStairsPart, stairsView, wireStairs } from "./devices/stairs.ts";
import type { CacheEntry, DeviceCache } from "./cache.ts";
import { EchoGuard, IntentRouter, type IntentRouterOpts } from "./intents.ts";
import { isKnownKind, planEndpoints, type EndpointSpec } from "./layout.ts";
import type { Log } from "./node.ts";
import type { Timers } from "./timers.ts";
import type { Feed, FeedDevice, RemoteEvent } from "./types.ts";

/** A device missing from the feed is kept (unreachable) this long (spec 11). */
export const MISSING_KEEP_MS = 24 * 60 * 60 * 1000;

const MAIN_LIGHT_KINDS = new Set(["light", "light_group", "stairs_light"]);

export interface BridgeDeps {
  aggregator: Endpoint;
  router: IntentRouter;
  /** The router's EchoGuard: its holds decide what a snapshot may change. */
  echo: EchoGuard;
  cache: DeviceCache;
  timers: Timers;
  /** Wall-clock ms the bridge started; remote actions from before are ignored. */
  startedAt: number;
  log: Log;
}

/** A top-level endpoint under the aggregator, with the spec it was built from. */
interface Tree {
  spec: EndpointSpec;
  ep: Endpoint;
  /** What `build` decides once and cannot change in place (the AC's fan features). */
  shape: string;
}

const treeIds = (spec: EndpointSpec): string[] => [spec.id, ...spec.children.map((c) => c.id)];

/** The parts of a device's main endpoint fixed at build: a change rebuilds the tree. */
function shapeOf(spec: EndpointSpec, d: FeedDevice): string {
  if (spec.kind === "ac" && d.kind === "ac") return `ac:${d.features.includes("turbo")}:${d.features.includes("sleep")}`;
  return spec.kind;
}

export class Bridge {
  #aggregator: Endpoint;
  #router: IntentRouter;
  #echo: EchoGuard;
  #cache: DeviceCache;
  #timers: Timers;
  #startedAt: number;
  #log: Log;

  /** Top-level endpoint id → its tree. */
  #trees = new Map<string, Tree>();
  /** Any endpoint id (top level or child) → its top-level id. */
  #owner = new Map<string, string>();
  /** Latest snapshot per Casatron id (listed or missing). */
  #devices = new Map<string, FeedDevice>();
  /** Casatron id → when it went missing from the feed. */
  #missing = new Map<string, number>();
  #emitters = new Map<string, { buttons: Endpoint[]; emitter: SwitchEmitter }>();
  /** "id kind" of each device of an unknown kind already logged (left out, logged once). */
  #unknown = new Set<string>();
  /** Specs that failed to build twice, with the spec JSON (retried when it changes). */
  #broken = new Map<string, string>();
  #layout: unknown = "composed";
  #casatronReachable = true;
  #lastSeq = 0;
  #lastFeedAt: number | null = null;
  #saved = "";
  #seeded = false;
  #queue: Promise<void> = Promise.resolve();

  constructor(deps: BridgeDeps) {
    this.#aggregator = deps.aggregator;
    this.#router = deps.router;
    this.#echo = deps.echo;
    this.#cache = deps.cache;
    this.#timers = deps.timers;
    this.#startedAt = deps.startedAt;
    this.#log = deps.log;
  }

  // -- public -------------------------------------------------------------------------

  /** Reconcile and show one feed snapshot. Never rejects for one bad device: it is logged. */
  applyFeed(feed: Feed): Promise<void> {
    return this.#serial(() => this.#applyFeed(feed));
  }

  /** Casatron unreachable (30 s without a feed): every endpoint `Reachable` false. The
   *  next snapshot shows the feed's own `online` again. */
  setCasatronReachable(ok: boolean): Promise<void> {
    return this.#serial(async () => {
      this.#casatronReachable = ok;
      if (ok) return;
      for (const t of this.#trees.values()) {
        await this.#guard(t.spec.id, () => (t.ep as Endpoint).set({ bridgedDeviceBasicInformation: { reachable: false } } as never));
      }
    });
  }

  /** Casatron is down at start: build the endpoints `known-devices.json` lists,
   *  all unreachable, until the feed returns (Review Focus 2). Makes no call. */
  startFromCache(): Promise<void> {
    return this.#serial(async () => {
      this.#layout = this.#cache.loadLayout() ?? "composed";
      this.#casatronReachable = false;
      this.#seed();
      await this.#reconcile();
      this.#saved = this.#fingerprint();
      this.#log(`started from the cache: ${this.#devices.size} devices, unreachable until Casatron answers`);
    });
  }

  /** The router's restore callback: show the latest snapshot on the trees of
   *  `endpointIds`, held or not (spec 9.4). Never throws or rejects. */
  restore(endpointIds: string[]): void {
    try {
      const ids = [...endpointIds];
      void this.#serial(async () => {
        for (const top of new Set(ids.map((id) => this.#owner.get(id)))) {
          if (top !== undefined) await this.#showTree(top, "restore");
        }
      }).catch((err: unknown) => this.#log("restore failed", err));
    } catch (err) {
      this.#log("restore failed", err);
    }
  }

  /** The EchoGuard's `onExpire`: a hold ran out, so show the latest snapshot the
   *  feed may have sent meanwhile (unless another endpoint of the tree is still held). */
  reapply(endpointId: string): void {
    try {
      void this.#serial(async () => {
        const top = this.#owner.get(endpointId);
        const t = top === undefined ? undefined : this.#trees.get(top);
        if (t === undefined || this.#held(t)) return;
        await this.#showTree(t.spec.id, "re-apply");
      }).catch((err: unknown) => this.#log("re-apply failed", err));
    } catch (err) {
      this.#log("re-apply failed", err);
    }
  }

  /** Show Dry and FanOnly on each AC (first commissioning, spec 13). Never rejects. */
  async primeAcModes(): Promise<void> {
    const acs = [...this.#trees.values()].filter((t) => t.spec.kind === "ac");
    await Promise.all(acs.map((t) =>
      primeSystemModes(t.ep, this.#timers).catch((err: unknown) => this.#log(`priming the modes of ${t.spec.id} failed`, err))));
  }

  /** Resolves when every queued change has run (for tests and shutdown). */
  settled(): Promise<void> {
    return this.#queue;
  }

  get casatronReachable(): boolean {
    return this.#casatronReachable;
  }

  summary(): { endpoints: { id: string; number: number; deviceId: string; clusters: string[] }[]; lastFeedAt: number | null } {
    const endpoints: { id: string; number: number; deviceId: string; clusters: string[] }[] = [];
    const add = (ep: Endpoint, deviceId: string) => endpoints.push({
      id: ep.id,
      number: ep.lifecycle.hasNumber ? ep.number : 0,
      deviceId,
      clusters: Object.keys(ep.behaviors.supported),
    });
    for (const t of this.#trees.values()) {
      add(t.ep, t.spec.deviceId);
      for (const c of t.ep.parts) add(c, t.spec.deviceId);
    }
    return { endpoints, lastFeedAt: this.#lastFeedAt };
  }

  // -- feed ----------------------------------------------------------------------------

  async #applyFeed(feed: Feed): Promise<void> {
    const now = this.#timers.now();
    this.#lastFeedAt = now;
    this.#casatronReachable = true;
    this.#layout = feed.layout;
    const devices = this.#knownDevices(feed.devices);
    // Ruling P8: every AC snapshot is seen before any held check, so an AC hold
    // ends on the first `awaiting: false` after its call answered.
    for (const d of devices) if (d.kind === "ac") this.#router.acFeedSeen(d.id, d.awaiting);
    // A device missing at this start keeps its endpoint and its 24 h clock (spec 11).
    this.#seed();

    const listed = new Set<string>();
    for (const d of devices) {
      listed.add(d.id);
      this.#devices.set(d.id, d);
      this.#missing.delete(d.id);
    }
    for (const id of [...this.#devices.keys()]) {
      if (listed.has(id)) continue;
      const since = this.#missing.get(id);
      if (since === undefined) {
        this.#missing.set(id, now);
        this.#log(`${id} is missing from the feed: unreachable, removed after 24 h`);
      } else if (now - since >= MISSING_KEEP_MS) {
        this.#devices.delete(id);
        this.#missing.delete(id);
        this.#log(`${id} has been missing for 24 h: removed`);
      }
    }
    await this.#reconcile();
    await this.#events(feed.events);
    this.#save();
  }

  /** The feed's devices of a kind this bridge can show (a newer Casatron may send
   *  others): the rest are left out, each logged once, and never stall the feed. */
  #knownDevices(devices: FeedDevice[]): FeedDevice[] {
    return devices.filter((d) => {
      if (isKnownKind(d)) return true;
      const key = `${String(d.id)} ${String(d.kind)}`;
      if (!this.#unknown.has(key)) {
        this.#unknown.add(key);
        this.#log(`${String(d.id)} has a device kind this bridge does not know (${JSON.stringify(d.kind)}): left out`);
      }
      return false;
    });
  }

  /** Once per start: the devices `known-devices.json` lists, with their missing clocks. */
  #seed(): void {
    if (this.#seeded) return;
    this.#seeded = true;
    for (const [id, e] of Object.entries(this.#cache.load())) {
      if (this.#devices.has(id)) continue;
      this.#devices.set(id, e.device);
      if (e.missingSince !== null) this.#missing.set(id, e.missingSince);
    }
  }

  // -- the tree ---------------------------------------------------------------------------

  /** Make the endpoints match the plan of the known devices, then show each tree. */
  async #reconcile(): Promise<void> {
    const plan = planEndpoints({ version: 0, layout: this.#layout, devices: [...this.#devices.values()], events: [] });
    const planned = new Set(plan.map((s) => s.id));
    for (const [id, t] of [...this.#trees]) {
      if (!planned.has(id)) await this.#removeTree(t, "no longer planned", "delete");
    }
    for (const spec of plan) {
      const d = this.#devices.get(spec.deviceId);
      if (d !== undefined) await this.#guard(spec.id, () => this.#ensureTree(spec, d));
    }
    this.#owner.clear();
    for (const t of this.#trees.values()) for (const id of treeIds(t.spec)) this.#owner.set(id, t.spec.id);
    this.#refreshEmitters(plan);
    for (const t of this.#trees.values()) {
      if (!this.#held(t)) await this.#guard(t.spec.id, () => this.#apply(t));
    }
  }

  async #ensureTree(spec: EndpointSpec, d: FeedDevice): Promise<void> {
    const shape = shapeOf(spec, d);
    let t = this.#trees.get(spec.id);
    if (t !== undefined && t.shape !== shape) {
      // close(), not delete(): delete() erases the stored endpoint numbers, and the
      // rebuild under the same ids must keep them (the controller's devices stay).
      if (!(await this.#removeTree(t, "its endpoint type changed (rebuilt)", "close"))) return;
      t = undefined;
    }
    if (t === undefined) {
      await this.#addTree(spec, d, shape);
      return;
    }
    await this.#updateChildren(t, spec, d);
    t.spec = spec;
  }

  async #addTree(spec: EndpointSpec, d: FeedDevice, shape: string): Promise<void> {
    const key = JSON.stringify(spec);
    if (this.#broken.get(spec.id) === key) return;
    let ep = this.#build(spec, d);
    try {
      await this.#aggregator.add(ep);
    } catch (err) {
      // A value matter.js stored from an earlier run can clash with a new build
      // (a ModeSelect mode that no longer exists); a fresh build takes once.
      this.#log(`adding ${spec.id} failed; trying once more`, err);
      try {
        ep = this.#build(spec, d);
        await this.#aggregator.add(ep);
      } catch (err2) {
        this.#broken.set(spec.id, key);
        this.#log(`could not add ${spec.id}; left out until its plan changes`, err2);
        return;
      }
    }
    this.#broken.delete(spec.id);
    this.#wire(spec, ep, d);
    this.#trees.set(spec.id, { spec, ep, shape });
  }

  /** Take a tree away: `delete` erases its stored state (gone for good: 24 h
   *  missing, or no longer planned); `close` keeps it, numbers included, for a
   *  rebuild under the same ids. The tree is forgotten only once that worked. */
  async #removeTree(t: Tree, why: string, how: "delete" | "close"): Promise<boolean> {
    this.#log(`removing ${t.spec.id}: ${why}`);
    try {
      await (how === "delete" ? t.ep.delete() : t.ep.close());
    } catch (err) {
      this.#log(`removing ${t.spec.id} failed; kept for now`, err);
      return false;
    }
    this.#trees.delete(t.spec.id);
    return true;
  }

  /** Children added or removed by id (stops, AC features, the sensor LED), and
   *  the effect list's modes updated in place: the endpoints keep their numbers. */
  async #updateChildren(t: Tree, spec: EndpointSpec, d: FeedDevice): Promise<void> {
    const want = new Set(spec.children.map((c) => c.id));
    for (const child of [...t.ep.parts]) {
      if (!want.has(child.id)) await this.#guard(child.id, () => child.delete());
    }
    for (const c of spec.children) {
      if (t.ep.parts.has(c.id)) continue;
      await this.#guard(c.id, async () => {
        const child = this.#buildChild(c, d);
        await t.ep.add(child);
        this.#wire(c, child, d);
      });
    }
    if (MAIN_LIGHT_KINDS.has(spec.kind) && "effects" in d) {
      const modes = effectModes(d.effects);
      const ms = (t.ep.state as { modeSelect?: { supportedModes: { label: string }[] } }).modeSelect;
      if (ms !== undefined && JSON.stringify(ms.supportedModes.map((m) => m.label)) !== JSON.stringify(modes.map((m) => m.label))) {
        // currentMode 0 (None) exists in every list; the apply that follows shows the real one.
        await t.ep.set({ modeSelect: { supportedModes: modes, currentMode: 0 } } as never);
      }
    }
  }

  #build(spec: EndpointSpec, d: FeedDevice): Endpoint {
    switch (d.kind) {
      case "light":
      case "light_group": return buildLight(spec, d);
      case "motion_light": return buildStairs(spec, d);
      case "sensor": return buildSensor(spec, d);
      case "remote": return buildRemote(spec, d);
      case "ac": return buildAc(spec, d, this.#timers.now());
    }
  }

  /** A composed child built on its own, to add to a parent already in place. */
  #buildChild(spec: EndpointSpec, d: FeedDevice): Endpoint {
    switch (d.kind) {
      case "light":
      case "light_group": return buildLightPart(spec, d);
      case "motion_light": return buildStairsPart(spec, d);
      case "sensor": return buildSensorPart(spec, d);
      case "ac": return buildAcPart(spec, d, this.#timers.now());
      case "remote": return buildRemotePart(spec, d);
    }
  }

  /** Wire an endpoint (and its children) to the router: controller changes only. */
  #wire(spec: EndpointSpec, ep: Endpoint, d: FeedDevice): void {
    const id = d.id;
    switch (d.kind) {
      case "light":
      case "light_group":
        wireLight(ep, spec, this.#router, () => lightView(this.#devices.get(id) as typeof d, this.#levelOf(id)));
        return;
      case "motion_light":
        wireStairs(ep, spec, this.#router, () => stairsView(this.#devices.get(id) as typeof d, this.#levelOf(id)));
        return;
      case "sensor": return wireSensor(ep, spec, this.#router);
      case "remote": return wireRemote(ep, spec, this.#router);
      case "ac": return wireAc(ep, spec, this.#router, this.#timers);
    }
  }

  /** The CurrentLevel the device's light endpoint shows now (null: none built). */
  #levelOf(deviceId: string): number | null {
    for (const t of this.#trees.values()) {
      if (t.spec.deviceId !== deviceId || !MAIN_LIGHT_KINDS.has(t.spec.kind)) continue;
      const level = (t.ep.state as { levelControl?: { currentLevel: number | null } }).levelControl?.currentLevel;
      return typeof level === "number" ? level : null;
    }
    return null;
  }

  // -- showing a snapshot (local set() only) -------------------------------------------------

  #held(t: Tree): boolean {
    return treeIds(t.spec).some((id) => this.#echo.held(id));
  }

  /** Show the latest snapshot on a tree: unreachable while Casatron is or the device is missing. */
  async #apply(t: Tree): Promise<void> {
    const d = this.#devices.get(t.spec.deviceId);
    if (d === undefined) return;
    const shown = this.#casatronReachable && !this.#missing.has(d.id) ? d : ({ ...d, online: false } as FeedDevice);
    switch (shown.kind) {
      case "light":
      case "light_group": return applyLight(t.ep, t.spec, shown);
      case "motion_light": return applyStairs(t.ep, t.spec, shown);
      case "sensor": return applySensor(t.ep, t.spec, shown);
      case "remote": return applyRemote(t.ep, t.spec, shown);
      case "ac": return applyAc(t.ep, t.spec, shown, this.#timers.now());
    }
  }

  async #showTree(top: string, why: string): Promise<void> {
    const t = this.#trees.get(top);
    if (t !== undefined) await this.#guard(t.spec.id, () => this.#apply(t), why);
  }

  // -- remote events -------------------------------------------------------------------------

  /** One SwitchEmitter per remote, over its buttons in plan order (power, brighter, dimmer, Hue). */
  #refreshEmitters(plan: EndpointSpec[]): void {
    const buttons = new Map<string, Endpoint[]>();
    for (const spec of plan) {
      for (const s of [spec, ...spec.children]) {
        if (s.kind !== "button") continue;
        const ep = this.#endpoint(s.id);
        if (ep === undefined) continue;
        const list = buttons.get(s.deviceId) ?? [];
        list.push(ep);
        buttons.set(s.deviceId, list);
      }
    }
    for (const id of [...this.#emitters.keys()]) if (!buttons.has(id)) this.#emitters.delete(id);
    for (const [id, eps] of buttons) {
      const cur = this.#emitters.get(id);
      if (cur !== undefined && cur.buttons.length === eps.length && cur.buttons.every((b, i) => b === eps[i])) continue;
      this.#emitters.set(id, { buttons: eps, emitter: new SwitchEmitter(eps, (msg) => this.#log(msg)) });
    }
  }

  /** Remote actions newer than the last one seen and not older than the bridge's start. */
  async #events(events: RemoteEvent[]): Promise<void> {
    for (const e of [...events].sort((a, b) => a.seq - b.seq)) {
      if (!(e.seq > this.#lastSeq)) continue;
      this.#lastSeq = e.seq;
      if (!(Date.parse(e.at) >= this.#startedAt)) continue;
      const em = this.#emitters.get(e.device);
      if (em === undefined) continue;
      await this.#guard(e.device, () => em.emitter.onAction(e.action), `action ${e.action}`);
    }
  }

  #endpoint(id: string): Endpoint | undefined {
    const top = this.#owner.get(id);
    const t = top === undefined ? undefined : this.#trees.get(top);
    if (t === undefined) return undefined;
    return top === id ? t.ep : t.ep.parts.get(id);
  }

  // -- cache ------------------------------------------------------------------------------------

  /** What the cache must keep: the plan, the build shapes and the missing clocks. */
  #fingerprint(): string {
    const devices = [...this.#devices.values()];
    return JSON.stringify({
      layout: this.#layout,
      plan: planEndpoints({ version: 0, layout: this.#layout, devices, events: [] }),
      shapes: devices.map((d) => (d.kind === "ac" ? d.features : d.kind)),
      missing: [...this.#missing],
    });
  }

  #save(): void {
    const print = this.#fingerprint();
    if (print === this.#saved) return;
    const entries: Record<string, CacheEntry> = {};
    for (const [id, device] of this.#devices) entries[id] = { device, missingSince: this.#missing.get(id) ?? null };
    try {
      this.#cache.save(entries, this.#layout);
      this.#saved = print;
    } catch (err) {
      this.#log("saving known-devices.json failed", err);
    }
  }

  // -- plumbing -----------------------------------------------------------------------------------

  /** Run one change to the tree after the ones before it. */
  #serial(fn: () => Promise<void>): Promise<void> {
    const p = this.#queue.then(fn);
    this.#queue = p.catch(() => undefined);
    return p;
  }

  /** Run `fn`, logging (not throwing) its failure: one bad endpoint never stops the rest. */
  async #guard(id: string, fn: () => Promise<unknown>, what = "update"): Promise<void> {
    try {
      await fn();
    } catch (err) {
      this.#log(`${what} of ${id} failed`, err);
    }
  }
}

/** The bridge with its router and echo guard wired together: the guard's
 *  `onExpire` re-applies the latest snapshot, and the router's restore shows it. */
export function createBridge(deps: {
  aggregator: Endpoint;
  /** The router's Casatron calls (commands.ts); this module never imports it. */
  sink: ConstructorParameters<typeof IntentRouter>[0];
  cache: DeviceCache;
  timers: Timers;
  startedAt: number;
  log: Log;
  routerOpts?: Omit<IntentRouterOpts, "log">;
}): { bridge: Bridge; router: IntentRouter; echo: EchoGuard } {
  let bridge: Bridge | null = null;
  const echo = new EchoGuard(deps.timers, (id) => bridge?.reapply(id));
  const router = new IntentRouter(deps.sink, echo, (ids) => bridge?.restore(ids), deps.timers, { ...deps.routerOpts, log: deps.log });
  bridge = new Bridge({ aggregator: deps.aggregator, router, echo, cache: deps.cache, timers: deps.timers, startedAt: deps.startedAt, log: deps.log });
  return { bridge, router, echo };
}

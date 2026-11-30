// An in-process Matter node for tests: MockNetwork (no real sockets), strict
// endpoint validation, storage in a temporary directory, and an aggregator to
// add bridged endpoints to.
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Endpoint, Environment, Logger, LogLevel, MockNetwork, Network, NetworkSimulator, ServerNode, VendorId } from "@matter/main";
import { AggregatorEndpoint } from "@matter/main/endpoints";

export interface TestNode {
  node: ServerNode;
  aggregator: Endpoint<AggregatorEndpoint>;
  dir: string;
  ownsDir: boolean;
}

let macSeq = 0;

/** An environment (child of the default) with MockNetwork (no real sockets),
 *  strict endpoint validation and storage in `storage`. */
export function makeTestEnvironment(storage: string): Environment {
  Logger.level = LogLevel.ERROR;
  const env = new Environment("test", Environment.default);
  const mac = `00:11:22:33:44:${(++macSeq % 256).toString(16).padStart(2, "0")}`;
  env.set(Network, new MockNetwork(new NetworkSimulator(), mac, ["10.10.10.1"]));
  env.vars.set("storage.path", storage);
  env.vars.set("endpoint.validation", "strict");
  return env;
}

/** A node (not started: endpoints add and validate without it) in its own environment. `dir` is the storage directory; a fresh
 *  `mkdtemp` one when omitted (removed again by `closeTestNode`). */
export async function makeTestNode(dir?: string): Promise<TestNode> {
  const ownsDir = dir === undefined;
  const storage = dir ?? (await mkdtemp(join(tmpdir(), "casatron-matter-test-")));
  const env = makeTestEnvironment(storage);
  const node = await ServerNode.create({
    id: "casatron-test",
    environment: env,
    basicInformation: { vendorId: VendorId(0xfff1), productId: 0x8000, vendorName: "Casatron", productName: "Casatron bridge" },
  });
  const aggregator = new Endpoint(AggregatorEndpoint, { id: "aggregator" });
  await node.add(aggregator);
  return { node, aggregator, dir: storage, ownsDir };
}

export async function closeTestNode(t: TestNode): Promise<void> {
  await t.node.close();
  if (t.ownsDir) await rm(t.dir, { recursive: true, force: true });
}

/** The `$Changed` events `actAsController` replays, per cluster. */
export const CONTROLLER_EVENTS: Record<string, string[]> = {
  onOff: ["onOff", "startUpOnOff"],
  levelControl: ["currentLevel", "startUpCurrentLevel"],
  colorControl: [
    "currentHue", "enhancedCurrentHue", "currentSaturation", "currentX", "currentY",
    "colorTemperatureMireds", "colorLoopActive", "startUpColorTemperatureMireds",
  ],
  modeSelect: ["currentMode"],
  identify: ["identifyTime"],
};

type Changed = { on(fn: (...a: unknown[]) => void): void; off(fn: (...a: unknown[]) => void): void; emit(...a: unknown[]): void };

/** Run a command as a controller would: the real handler runs in a local `act`
 *  (whose own events carry no remote actor), then every attribute change it made
 *  is emitted again, in order, with the same action context plus a remote
 *  `subject`, so it keeps the command's transaction and its notes. A real remote
 *  invoke needs a commissioned controller (a go-live check). */
export async function actAsController(
  ep: Endpoint,
  fn: (agent: any) => unknown,
  events: Record<string, string[]> = CONTROLLER_EVENTS,
): Promise<void> {
  const seen: [Changed, unknown, unknown, object][] = [];
  const off: (() => void)[] = [];
  for (const [cluster, attrs] of Object.entries(events)) {
    if (!(ep.behaviors.supported as Record<string, unknown>)[cluster]) continue;
    for (const attr of attrs) {
      const obs = (ep.events as unknown as Record<string, Record<string, Changed>>)[cluster]?.[`${attr}$Changed`];
      if (obs === undefined) continue;
      const h = (v: unknown, old: unknown, ctx: unknown) => void seen.push([obs, v, old, (ctx ?? {}) as object]);
      obs.on(h);
      off.push(() => obs.off(h));
    }
  }
  try {
    await ep.act(fn as never);
  } finally {
    for (const f of off) f();
  }
  for (const [obs, v, old, ctx] of seen) obs.emit(v, old, Object.create(ctx, { subject: { value: 1 } }));
}

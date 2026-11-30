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

/** A started node in its own environment. `dir` is the storage directory; a fresh
 *  `mkdtemp` one when omitted (removed again by `closeTestNode`). */
export async function makeTestNode(dir?: string): Promise<TestNode> {
  Logger.level = LogLevel.ERROR;
  const ownsDir = dir === undefined;
  const storage = dir ?? (await mkdtemp(join(tmpdir(), "casatron-matter-test-")));
  const env = new Environment("test", Environment.default);
  const mac = `00:11:22:33:44:${(++macSeq % 256).toString(16).padStart(2, "0")}`;
  env.set(Network, new MockNetwork(new NetworkSimulator(), mac, ["10.10.10.1"]));
  env.vars.set("storage.path", storage);
  env.vars.set("endpoint.validation", "strict");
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

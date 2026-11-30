// The Matter node (spec 10, 11): one ServerNode "casatron" (test vendor 0xFFF1,
// product 0x8000) with an Aggregator that holds the bridged endpoints. Storage,
// the mDNS interface and strict validation come from the environment
// (MATTER_STORAGE_PATH, MATTER_MDNS_NETWORKINTERFACE, MATTER_ENDPOINT_VALIDATION).
import { Endpoint, type Environment, ServerNode, VendorId } from "@matter/main";
import { AggregatorEndpoint } from "@matter/main/endpoints";
import { QrCode } from "@matter/main/types";
import type { Pairing } from "./pairing.ts";

export type Log = (msg: string, err?: unknown) => void;

/** The bridge node and its aggregator (not started). `environment` is for tests
 *  (MockNetwork); the default environment reads the MATTER_* variables. */
export async function createBridgeNode(opts: {
  port: number;
  pairing: Pairing;
  environment?: Environment;
}): Promise<{ node: ServerNode; aggregator: Endpoint<AggregatorEndpoint> }> {
  const node = await ServerNode.create({
    id: "casatron",
    ...(opts.environment === undefined ? {} : { environment: opts.environment }),
    network: { port: opts.port },
    productDescription: { name: "Casatron", deviceType: AggregatorEndpoint.deviceType },
    basicInformation: {
      vendorName: "Casatron",
      vendorId: VendorId(0xfff1),
      productId: 0x8000,
      productName: "Casatron bridge",
      nodeLabel: "Casatron",
      serialNumber: "casatron-bridge",
      uniqueId: "casatron",
    },
    commissioning: { passcode: opts.pairing.passcode, discriminator: opts.pairing.discriminator },
  });
  const aggregator = new Endpoint(AggregatorEndpoint, { id: "aggregator" });
  await node.add(aggregator);
  return { node, aggregator };
}

/** The pairing instructions while the node is uncommissioned (none once it is):
 *  the 11-digit manual code (the main path, spec 10) and the QR. */
export function pairingLines(node: ServerNode): string[] {
  const c = node.state.commissioning;
  if (c.commissioned) return [];
  const { manualPairingCode, qrPairingCode } = c.pairingCodes;
  return [
    `Matter bridge is not commissioned. Manual pairing code: ${manualPairingCode}`,
    `QR code (${qrPairingCode}):`,
    QrCode.get(qrPairingCode).trimEnd(),
  ];
}

/** What the bridge does on commissioning events. */
export interface LifecycleBridge {
  /** Show the AC's SystemModes once (spec 13); never rejects. */
  primeAcModes(): Promise<void>;
}

/** On first commissioning, prime the AC's SystemModes. When the last fabric is
 *  removed, open the commissioning window again so the code works [verify at go-live]. */
export function hookLifecycle(node: ServerNode, bridge: LifecycleBridge, log: Log): void {
  node.lifecycle.commissioned.on(() => {
    log("Matter bridge commissioned");
    bridge.primeAcModes().catch((err: unknown) => log("priming the AC modes failed", err));
  });
  node.lifecycle.decommissioned.on(() => {
    if (node.state.commissioning.commissioned) return;
    log("Matter bridge decommissioned; opening the commissioning window");
    Promise.resolve()
      .then(() => node.act((agent) => agent.commissioning.enterCommissionableMode()))
      .then(() => {
        for (const line of pairingLines(node)) log(line);
      })
      .catch((err: unknown) => log("could not open the commissioning window", err));
  });
}

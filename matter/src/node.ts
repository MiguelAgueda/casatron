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

/** On first commissioning, prime the AC's SystemModes.
 *
 *  When the last fabric is removed (the bridge deleted in SmartThings), matter.js
 *  emits `decommissioned` and, once no session or fail-safe is left, factory
 *  resets the node (`ServerNode.erase()`): storage erased, every behaviour closed
 *  and the node started again, uncommissioned and so open for commissioning. The
 *  close disposes the behaviours' event emitters, so every `$Changed` listener
 *  the bridge attached is gone. `onReset` runs once the node is back online after
 *  that erase, for the caller to rebuild the bridge on a fresh node. A new
 *  commissioning before the erase cancels it (matter.js keeps the node as is). */
export function hookLifecycle(node: ServerNode, bridge: LifecycleBridge, log: Log, onReset?: () => void): void {
  let resetPending = false;
  node.lifecycle.commissioned.on(() => {
    resetPending = false;
    log("Matter bridge commissioned");
    bridge.primeAcModes().catch((err: unknown) => log("priming the AC modes failed", err));
  });
  node.lifecycle.decommissioned.on(() => {
    if (node.state.commissioning.commissioned) return;
    resetPending = true;
    log("Matter bridge decommissioned (last fabric removed); matter.js resets the node once idle");
  });
  node.lifecycle.online.on(() => {
    if (!resetPending) return;
    resetPending = false;
    log("the Matter node was reset");
    try {
      onReset?.();
    } catch (err) {
      log("handling the node reset failed", err);
    }
  });
}

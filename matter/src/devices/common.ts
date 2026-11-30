// What every device module shares: the bridged-node identity of an endpoint,
// a composed child's TagList, and the remote-actor guard on `$Changed`
// listeners (spec 9.1).
import { CommonNumberTag } from "@matter/main";
import { hasRemoteActor } from "@matter/main/protocol";
import type { EndpointSpec } from "../layout.ts";

/** A stable 32-character-or-shorter id (BasicInformation strings are at most 32). */
export function idField(s: string): string {
  if (s.length <= 32) return s;
  let h = 0x811c9dc5;
  for (const ch of s) h = Math.imul(h ^ ch.charCodeAt(0), 0x01000193) >>> 0;
  return `${s.slice(0, 23)}-${h.toString(16).padStart(8, "0")}`;
}

/** BridgedDeviceBasicInformation for an endpoint: the device's own ids on its
 *  main endpoint, the endpoint id on a part that is its own bridged node (flat). */
export function bridgedInfo(spec: EndpointSpec, online: boolean | null, isMain: boolean) {
  return {
    nodeLabel: spec.label.slice(0, 32),
    reachable: online !== false,
    serialNumber: idField(spec.deviceId),
    uniqueId: idField(isMain ? spec.deviceId : spec.id),
  };
}

/** A one-entry TagList in the Common Number namespace, with a label. */
export function numberTag(n: number, label: string) {
  const tag = Object.values(CommonNumberTag).find((t) => t.tag === n);
  if (tag === undefined) throw new Error(`no CommonNumberTag ${n}`);
  return [{ ...tag, label: label.slice(0, 64) }];
}

export type ActionContext = Parameters<typeof hasRemoteActor>[0];

/** A `$Changed` listener that runs only for a controller's change (a remote actor).
 *  `context` carries the command's transaction, which holds its notes. */
export const remote = <V>(fn: (value: V, context: ActionContext) => void) => (value: V, _old: V, context?: ActionContext): void => {
  if (hasRemoteActor(context)) fn(value, context);
};

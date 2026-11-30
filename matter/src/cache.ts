// `known-devices.json`: the devices the bridge has seen, so it can rebuild the
// same endpoints, all unreachable, while Casatron is down (Review Focus 2), and
// keep a missing device for 24 h across restarts (spec 11). Written atomically
// (temporary file + rename), and only when the endpoint plan changes, not on
// every state change (SD card).
import { mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import type { FeedDevice } from "./types.ts";

export interface CacheEntry {
  device: FeedDevice;
  /** When the device was first missing from the feed (ms), or null while it is listed. */
  missingSince: number | null;
}

interface CacheFile {
  layout: unknown;
  devices: Record<string, CacheEntry>;
}

export class DeviceCache {
  #file: string;
  #dir: string;

  constructor(dir: string) {
    this.#dir = dir;
    this.#file = join(dir, "known-devices.json");
  }

  #read(): CacheFile | null {
    try {
      const f = JSON.parse(readFileSync(this.#file, "utf8")) as Partial<CacheFile> | null;
      if (f === null || typeof f !== "object" || f.devices === null || typeof f.devices !== "object") return null;
      return { layout: f.layout ?? null, devices: f.devices };
    } catch {
      // Missing or corrupt: the bridge waits for the feed instead.
      return null;
    }
  }

  /** The known devices by Casatron id; empty when there is no readable cache. */
  load(): Record<string, CacheEntry> {
    return this.#read()?.devices ?? {};
  }

  /** The feed's `layout` when the cache was saved (null when unknown). */
  loadLayout(): unknown {
    return this.#read()?.layout ?? null;
  }

  save(entries: Record<string, CacheEntry>, layout: unknown = null): void {
    mkdirSync(this.#dir, { recursive: true });
    const tmp = `${this.#file}.tmp`;
    writeFileSync(tmp, JSON.stringify({ layout, devices: entries } satisfies CacheFile));
    renameSync(tmp, this.#file);
  }
}

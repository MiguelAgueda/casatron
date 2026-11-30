// The long-poll of GET /api/bridge/devices (spec 8.1): the bridge's only
// source of inventory, state and events. GET only; this module never POSTs.
//
// Feed contract (contracts.md): the next `after` is always the response's
// `version` (never max(seen)), and after any error the next poll uses
// `after=0`, so a Casatron restart with a lower version can't stall the loop.
import type { Timers } from "./timers.ts";
import type { Feed } from "./types.ts";

/** Grace on top of `wait` before a held poll is abandoned as hung. */
const POLL_GRACE_MS = 10_000;

export class FeedClient {
  #base: string;
  #fetch: typeof fetch;

  constructor(baseUrl: string, fetchFn: typeof fetch = fetch) {
    this.#base = baseUrl.replace(/\/+$/, "");
    this.#fetch = fetchFn;
  }

  /** One poll. 404 (bridge disabled in Casatron) → "disabled"; any other non-200, or a body that is not a feed, throws. */
  async poll(after: number, waitS: number, signal?: AbortSignal): Promise<Feed | "disabled"> {
    const timeout = AbortSignal.timeout(waitS * 1000 + POLL_GRACE_MS);
    const res = await this.#fetch(`${this.#base}/api/bridge/devices?after=${after}&wait=${waitS}`, {
      method: "GET",
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    });
    if (res.status === 404) {
      await res.body?.cancel();
      return "disabled";
    }
    if (res.status !== 200) {
      await res.body?.cancel();
      throw new Error(`feed: HTTP ${res.status}`);
    }
    const f = (await res.json()) as Partial<Feed> | null;
    if (f === null || typeof f !== "object" || !Number.isFinite(f.version) || !Array.isArray(f.devices) || !Array.isArray(f.events)) {
      throw new Error("feed: response is not a feed");
    }
    return f as Feed;
  }
}

export interface FeedHandlers {
  onFeed(f: Feed): Promise<void>;
  /** false once the last success is unreachableAfterMs old (or start, if none yet); true on the first success after that. */
  onReachable(ok: boolean): void;
  /** Casatron answered 404: fired once on entering the disabled state. */
  onDisabled(): void;
  /** A failed poll or a throwing onFeed (optional; for logging). */
  onError?(err: unknown): void;
}

export interface FeedLoopOpts {
  unreachableAfterMs?: number;
  retryMs?: number;
  disabledRetryMs?: number;
  waitS?: number;
}

export class FeedLoop {
  #client: FeedClient;
  #h: FeedHandlers;
  #timers: Timers;
  #unreachableAfterMs: number;
  #retryMs: number;
  #disabledRetryMs: number;
  #waitS: number;

  #after = 0;
  #reachable = true;
  #disabled = false;
  #gen = 0;
  #running = false;
  #abort: AbortController | null = null;
  #watchdog: unknown = null;
  #sleepTimer: unknown = null;
  #wake: (() => void) | null = null;

  constructor(client: FeedClient, handlers: FeedHandlers, timers: Timers, opts: FeedLoopOpts = {}) {
    this.#client = client;
    this.#h = handlers;
    this.#timers = timers;
    this.#unreachableAfterMs = opts.unreachableAfterMs ?? 30_000;
    this.#retryMs = opts.retryMs ?? 2_000;
    this.#disabledRetryMs = opts.disabledRetryMs ?? 30_000;
    this.#waitS = opts.waitS ?? 25;
  }

  start(): void {
    if (this.#running) return;
    this.#running = true;
    this.#abort = new AbortController();
    if (!this.#disabled && this.#watchdog === null) this.#armWatchdog();
    void this.#run(++this.#gen, this.#abort.signal);
  }

  stop(): void {
    if (!this.#running) return;
    this.#running = false;
    this.#gen++;
    this.#abort?.abort();
    this.#abort = null;
    this.#clearWatchdog();
    if (this.#sleepTimer !== null) this.#timers.clearTimeout(this.#sleepTimer);
    this.#sleepTimer = null;
    this.#wake?.();
    this.#wake = null;
  }

  async #run(gen: number, signal: AbortSignal): Promise<void> {
    const live = () => gen === this.#gen;
    while (live()) {
      let delay = 0;
      try {
        const r = await this.#client.poll(this.#after, this.#waitS, signal);
        if (!live()) return;
        if (r === "disabled") {
          this.#after = 0;
          this.#clearWatchdog(); // Casatron answers; it just has no bridge for us
          if (!this.#disabled) {
            this.#disabled = true;
            this.#h.onDisabled();
          }
          delay = this.#disabledRetryMs;
        } else {
          this.#disabled = false;
          this.#succeeded();
          this.#after = r.version;
          await this.#h.onFeed(r);
        }
      } catch (err) {
        if (!live()) return;
        this.#after = 0;
        this.#h.onError?.(err);
        delay = this.#retryMs;
      }
      if (delay > 0 && live()) await this.#sleep(delay);
    }
  }

  #succeeded(): void {
    this.#armWatchdog();
    if (!this.#reachable) {
      this.#reachable = true;
      this.#h.onReachable(true);
    }
  }

  #armWatchdog(): void {
    this.#clearWatchdog();
    this.#watchdog = this.#timers.setTimeout(() => {
      this.#watchdog = null;
      if (this.#reachable) {
        this.#reachable = false;
        this.#h.onReachable(false);
      }
    }, this.#unreachableAfterMs);
  }

  #clearWatchdog(): void {
    if (this.#watchdog !== null) this.#timers.clearTimeout(this.#watchdog);
    this.#watchdog = null;
  }

  #sleep(ms: number): Promise<void> {
    return new Promise((resolve) => {
      this.#wake = resolve;
      this.#sleepTimer = this.#timers.setTimeout(() => {
        this.#sleepTimer = null;
        this.#wake = null;
        resolve();
      }, ms);
    });
  }
}

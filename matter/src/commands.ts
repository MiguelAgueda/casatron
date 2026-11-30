// The only module that POSTs to Casatron (spec 9.2). Reached only from the
// controller (remote actor) paths through the intent router; the code that
// applies the feed never imports it. No queue, no retry, no replay (9.4).
// Every request gives up after 10 s, so a hung Casatron cannot pin an
// optimistic echo: that is a timeout, never a retry.
import { realTimers, type Timers } from "./timers.ts";
import type { AcBody, LightSetBody } from "./types.ts";

/** A Casatron call answered with a non-2xx status. `detail` is FastAPI's `detail`, or the body text. */
export class CommandError extends Error {
  status: number;
  detail: string;

  constructor(status: number, detail = "") {
    super(detail ? `Casatron ${status}: ${detail}` : `Casatron ${status}`);
    this.name = "CommandError";
    this.status = status;
    this.detail = detail;
  }
}

/** A Casatron call that got no answer within the request timeout. Not retried. */
export class CommandTimeoutError extends Error {
  ms: number;

  constructor(ms: number) {
    super(`Casatron did not answer within ${ms} ms`);
    this.name = "CommandTimeoutError";
    this.ms = ms;
  }
}

export interface CommandOpts {
  /** The clock for the request timeout (tests pass FakeTimers). */
  timers?: Timers;
  /** Default 10000. */
  timeoutMs?: number;
}

/** What `POST /api/bridge/units/{id}/command` decided (spec 8.2). */
export interface AcCommandResult {
  sent: boolean;
  /** "sent" | "stored" | "no change" */
  reason: string;
}

export interface CommandSink {
  lightSet(group: string, body: LightSetBody): Promise<void>;
  motionSettings(id: string, body: object): Promise<void>;
  sensorSettings(id: string, body: object): Promise<void>;
  acCommand(unit: string, body: AcBody): Promise<AcCommandResult>;
}

export class CasatronCommands implements CommandSink {
  #base: string;
  #fetch: typeof fetch;
  #timers: Timers;
  #timeoutMs: number;

  constructor(baseUrl: string, fetchFn: typeof fetch = fetch, opts: CommandOpts = {}) {
    this.#base = baseUrl.replace(/\/+$/, "");
    this.#fetch = fetchFn;
    this.#timers = opts.timers ?? realTimers;
    this.#timeoutMs = opts.timeoutMs ?? 10_000;
  }

  async lightSet(group: string, body: LightSetBody): Promise<void> {
    await this.#post(`/api/lights/${encodeURIComponent(group)}/set`, body);
  }

  async motionSettings(id: string, body: object): Promise<void> {
    await this.#post(`/api/motion/${encodeURIComponent(id)}/settings`, body);
  }

  async sensorSettings(id: string, body: object): Promise<void> {
    await this.#post(`/api/sensors/${encodeURIComponent(id)}/settings`, body);
  }

  async acCommand(unit: string, body: AcBody): Promise<AcCommandResult> {
    const data = await this.#post(`/api/bridge/units/${encodeURIComponent(unit)}/command`, body);
    const d = data as { sent?: unknown; reason?: unknown } | null;
    if (d === null || typeof d !== "object" || typeof d.sent !== "boolean" || typeof d.reason !== "string") {
      throw new CommandError(200, `unexpected AC command response: ${JSON.stringify(data)}`);
    }
    return { sent: d.sent, reason: d.reason };
  }

  // One request, once. A network error propagates unchanged; a non-2xx
  // status becomes a CommandError; no answer within the timeout aborts the
  // request and throws CommandTimeoutError. Returns the parsed JSON body (or null).
  async #post(path: string, body: object): Promise<unknown> {
    const abort = new AbortController();
    let handle: unknown;
    // Rejects only when the timer fires; the race below also covers a fetch
    // that ignores its signal.
    const timeout = new Promise<never>((_res, reject) => {
      handle = this.#timers.setTimeout(() => {
        const err = new CommandTimeoutError(this.#timeoutMs);
        abort.abort(err);
        reject(err);
      }, this.#timeoutMs);
    });
    try {
      return await Promise.race([this.#request(path, body, abort.signal), timeout]);
    } finally {
      this.#timers.clearTimeout(handle);
    }
  }

  async #request(path: string, body: object, signal: AbortSignal): Promise<unknown> {
    const res = await this.#fetch(this.#base + path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Casatron-Source": "matter" },
      body: JSON.stringify(body),
      signal,
    });
    const text = await res.text();
    let data: unknown = null;
    try {
      data = text ? JSON.parse(text) : null;
    } catch {
      data = null;
    }
    if (!res.ok) throw new CommandError(res.status, errorDetail(data, text, res.statusText));
    return data;
  }
}

function errorDetail(data: unknown, text: string, statusText: string): string {
  if (data !== null && typeof data === "object" && "detail" in data) {
    const d = (data as { detail: unknown }).detail;
    return typeof d === "string" ? d : JSON.stringify(d);
  }
  return text.trim() || statusText;
}

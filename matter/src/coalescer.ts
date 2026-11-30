// One frame per gesture (spec 6.5, 9.5): every AC field written within the
// window (700 ms from the first write) goes out as ONE command per unit.
// Same field: the last write wins. A mode in the window beats `power: "on"`,
// except mode "off" (a controller's Off): a later `power: "on"` (its On) drops
// it, so Off then On sends On and On then Off sends Off.
//
// Ruling P8: the caller sees each window's outcome. `add` returns the
// window's promise (the same object for every add in one window), which
// never rejects: it resolves to `{ok: true, result}` or `{ok: false, error}`,
// so an ignored add can never become an unhandled rejection. A window whose
// merged body is empty sends nothing and resolves `{ok: false, skipped: true}`.
// Nothing is queued or retried here.
import type { Timers } from "./timers.ts";
import type { AcBody } from "./types.ts";

export type AcOutcome<R = unknown> =
  | { ok: true; body: AcBody; result: R }
  /** `skipped`: the window's merged body was empty, so nothing was sent. */
  | { ok: false; body: AcBody; error: unknown; skipped?: true };

interface Window<R> {
  body: AcBody;
  done: Promise<AcOutcome<R>>;
  settle: (o: AcOutcome<R>) => void;
}

export class AcCoalescer<R = unknown> {
  #send: (unit: string, body: AcBody) => Promise<R>;
  #timers: Timers;
  #windowMs: number;
  #open = new Map<string, Window<R>>();

  constructor(send: (unit: string, body: AcBody) => Promise<R>, timers: Timers, windowMs = 700) {
    this.#send = send;
    this.#timers = timers;
    this.#windowMs = windowMs;
  }

  /** Merge `fields` into the unit's open window (opening one if none). Resolves with that window's outcome. */
  add(unit: string, fields: Partial<AcBody>): Promise<AcOutcome<R>> {
    let w = this.#open.get(unit);
    if (w === undefined) {
      let settle!: (o: AcOutcome<R>) => void;
      const done = new Promise<AcOutcome<R>>((res) => {
        settle = res;
      });
      w = { body: {}, done, settle };
      this.#open.set(unit, w);
      this.#timers.setTimeout(() => this.#flush(unit), this.#windowMs);
    }
    // Off then On within one window: the later gesture wins.
    if (fields.power === "on" && fields.mode === undefined && w.body.mode === "off") delete w.body.mode;
    for (const [k, v] of Object.entries(fields)) {
      if (v !== undefined) (w.body as Record<string, unknown>)[k] = v;
    }
    return w.done;
  }

  #flush(unit: string): void {
    const w = this.#open.get(unit);
    if (w === undefined) return;
    this.#open.delete(unit);
    const body: AcBody = { ...w.body };
    if (body.mode !== undefined) delete body.power;
    if (Object.keys(body).length === 0) {
      // Every write in the window was `undefined`: there is nothing to command.
      w.settle({ ok: false, body, error: new Error("empty AC window: nothing to send"), skipped: true });
      return;
    }
    let p: Promise<R>;
    try {
      p = this.#send(unit, body);
    } catch (error) {
      w.settle({ ok: false, body, error });
      return;
    }
    p.then(
      (result) => w.settle({ ok: true, body, result }),
      (error: unknown) => w.settle({ ok: false, body, error }),
    );
  }
}

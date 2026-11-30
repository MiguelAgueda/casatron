import type { Timers } from "../src/timers.ts";

interface Pending {
  id: number;
  at: number;
  fn: () => void;
}

// Manual clock: nothing fires until advance().
export class FakeTimers implements Timers {
  #now = 0;
  #next = 1;
  #pending: Pending[] = [];
  #waiters: (() => void)[] = [];

  now(): number {
    return this.#now;
  }

  setTimeout(fn: () => void, ms: number): unknown {
    const id = this.#next++;
    this.#pending.push({ id, at: this.#now + Math.max(0, ms), fn });
    const waiters = this.#waiters;
    this.#waiters = [];
    for (const w of waiters) w();
    return id;
  }

  /** Resolves when the next timer is scheduled. Ask before the code that
   *  schedules it runs, so an async step (a `set()` that commits through
   *  storage) is awaited for as long as it takes, not polled. */
  nextTimer(): Promise<void> {
    return new Promise((resolve) => this.#waiters.push(resolve));
  }

  clearTimeout(h: unknown): void {
    this.#pending = this.#pending.filter((p) => p.id !== h);
  }

  get pending(): number {
    return this.#pending.length;
  }

  // Run every timer due within `ms`, in time order (ties in creation order),
  // including timers scheduled by the callbacks themselves.
  advance(ms: number): void {
    const end = this.#now + ms;
    for (;;) {
      let due: Pending | undefined;
      for (const p of this.#pending) {
        if (p.at <= end && (due === undefined || p.at < due.at || (p.at === due.at && p.id < due.id))) due = p;
      }
      if (due === undefined) break;
      this.#pending = this.#pending.filter((p) => p !== due);
      this.#now = Math.max(this.#now, due.at);
      due.fn();
    }
    this.#now = end;
  }
}

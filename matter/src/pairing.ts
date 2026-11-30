// The bridge's commissioning credentials (spec 10): a random passcode and
// discriminator drawn at first start and stored in `pairing.json` (mode 0600)
// in the storage directory, so the manual code never changes. matter.js's
// example defaults are never used.
import { randomInt as cryptoRandomInt } from "node:crypto";
import { mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { join } from "node:path";

export interface Pairing {
  passcode: number;
  discriminator: number;
}

/** Passcodes the Matter core spec (5.1.7.1) forbids (all one digit, 12345678,
 *  87654321), plus 20202021, the matter.js example default (global constraint). */
const FORBIDDEN = new Set([
  0, 11111111, 22222222, 33333333, 44444444, 55555555, 66666666, 77777777, 88888888, 99999999, 12345678, 87654321,
  20202021,
]);

export const isValidPasscode = (p: number): boolean => Number.isInteger(p) && p >= 1 && p <= 99999998 && !FORBIDDEN.has(p);

const isValidDiscriminator = (d: number): boolean => Number.isInteger(d) && d >= 0 && d <= 4095;

/** `randomInt(min, max)` returns an integer in min..max-1 (node:crypto's contract). */
export type RandomInt = (min: number, max: number) => number;

/** The stored pairing, or a new one (written before it is returned). A
 *  `pairing.json` that is unreadable or invalid is an error, never silently
 *  replaced: the code printed on the owner's setup would stop working. */
export function loadOrCreatePairing(dir: string, randomInt: RandomInt = cryptoRandomInt): Pairing {
  const file = join(dir, "pairing.json");
  let text: string | null = null;
  try {
    text = readFileSync(file, "utf8");
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code !== "ENOENT") throw err;
  }
  if (text !== null) {
    let p: Partial<Pairing> | null = null;
    try {
      p = JSON.parse(text) as Partial<Pairing>;
    } catch {
      // reported below
    }
    if (p === null || typeof p !== "object" || !isValidPasscode(p.passcode as number) || !isValidDiscriminator(p.discriminator as number)) {
      throw new Error(`${file} is not a valid pairing; fix or remove it (removing it means pairing again)`);
    }
    return { passcode: p.passcode!, discriminator: p.discriminator! };
  }

  let passcode = randomInt(1, 99999999);
  while (!isValidPasscode(passcode)) passcode = randomInt(1, 99999999);
  const pairing = { passcode, discriminator: randomInt(0, 4096) };
  mkdirSync(dir, { recursive: true });
  const tmp = `${file}.tmp`;
  writeFileSync(tmp, JSON.stringify(pairing), { mode: 0o600 });
  renameSync(tmp, file);
  return pairing;
}

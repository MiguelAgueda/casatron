import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { isValidPasscode, loadOrCreatePairing } from "../src/pairing.ts";

const tmp = () => mkdtempSync(join(tmpdir(), "casatron-pairing-test-"));

/** A fake randomInt that returns `values` in order (min/max recorded). */
function fakeRandom(values: number[]) {
  const calls: [number, number][] = [];
  const fn = (min: number, max: number): number => {
    calls.push([min, max]);
    const v = values.shift();
    if (v === undefined) throw new Error("fake randomInt ran out of values");
    return v;
  };
  return { fn, calls };
}

test("test_pairing_generated_once_and_valid", () => {
  const dir = tmp();
  try {
    // 12345678 and 20202021 (the matter.js example) are forbidden: drawn again.
    const r = fakeRandom([12345678, 20202021, 24681357, 3840]);
    const p = loadOrCreatePairing(dir, r.fn);
    assert.deepEqual(p, { passcode: 24681357, discriminator: 3840 });
    assert.deepEqual(r.calls, [[1, 99999999], [1, 99999999], [1, 99999999], [0, 4096]]);

    const file = join(dir, "pairing.json");
    assert.equal(statSync(file).mode & 0o777, 0o600);
    assert.deepEqual(JSON.parse(readFileSync(file, "utf8")), { passcode: 24681357, discriminator: 3840 });

    // The second start reads the stored values and draws nothing.
    const again = fakeRandom([]);
    assert.deepEqual(loadOrCreatePairing(dir, again.fn), { passcode: 24681357, discriminator: 3840 });
    assert.equal(again.calls.length, 0);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("test_every_forbidden_passcode_is_redrawn", () => {
  const forbidden = [20202021, 11111111, 22222222, 33333333, 44444444, 55555555, 66666666, 77777777, 88888888, 12345678, 87654321];
  for (const bad of forbidden) assert.equal(isValidPasscode(bad), false, String(bad));
  for (const bad of [0, 99999999, 100000000, -1, 1.5]) assert.equal(isValidPasscode(bad), false, String(bad));
  for (const ok of [1, 99999998, 24681357, 20202022]) assert.equal(isValidPasscode(ok), true, String(ok));

  const dir = tmp();
  try {
    const r = fakeRandom([...forbidden, 5, 0]);
    assert.deepEqual(loadOrCreatePairing(dir, r.fn), { passcode: 5, discriminator: 0 });
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("test_default_random_pairing_is_in_range", () => {
  const dir = tmp();
  try {
    const p = loadOrCreatePairing(dir);
    assert.ok(isValidPasscode(p.passcode), String(p.passcode));
    assert.ok(Number.isInteger(p.discriminator) && p.discriminator >= 0 && p.discriminator <= 4095);
    assert.deepEqual(loadOrCreatePairing(dir), p);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("test_corrupt_pairing_file_is_an_error_not_a_new_code", () => {
  const dir = tmp();
  try {
    writeFileSync(join(dir, "pairing.json"), JSON.stringify({ passcode: 12345678, discriminator: 1 }));
    assert.throws(() => loadOrCreatePairing(dir, fakeRandom([24681357, 1]).fn), /pairing\.json/);
    writeFileSync(join(dir, "pairing.json"), "{not json");
    assert.throws(() => loadOrCreatePairing(dir, fakeRandom([24681357, 1]).fn), /pairing\.json/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

import assert from "node:assert/strict";
import { test } from "node:test";
import { startPage, type PageStatus } from "../src/page.ts";

const ENDPOINTS = [
  { id: "light-desk", number: 3, deviceId: "desk", clusters: ["onOff", "levelControl"] },
  { id: "light-<b>x</b>", number: 4, deviceId: "x&y", clusters: ["onOff"] },
];

function status(over: Partial<PageStatus> = {}): PageStatus {
  return {
    commissioned: false,
    manualCode: "34970112332",
    qrCode: "MT:Y.K9042C00KA0648G00",
    qrText: "██  ██\n  ██  ",
    fabrics: [],
    endpoints: ENDPOINTS,
    lastFeedAt: Date.parse("2026-11-30T12:00:00Z"),
    casatronReachable: true,
    ...over,
  };
}

async function withPage<T>(s: PageStatus, fn: (base: string) => Promise<T>): Promise<T> {
  const page = await startPage(0, () => s);
  try {
    return await fn(`http://127.0.0.1:${page.port}`);
  } finally {
    await page.close();
  }
}

test("test_page_shows_code_while_uncommissioned", async () => {
  await withPage(status(), async (base) => {
    const r = await fetch(`${base}/`);
    assert.equal(r.status, 200);
    assert.match(r.headers.get("content-type") ?? "", /text\/html/);
    const html = await r.text();
    assert.ok(html.includes("34970112332"));
    assert.ok(html.includes("MT:Y.K9042C00KA0648G00"));
    assert.match(html, /<pre[^>]*>██  ██/);
    assert.ok(html.includes("light-desk"));
    // read-only: nothing to press
    assert.doesNotMatch(html, /<form|<button|<input/i);
  });
});

test("test_page_hides_code_once_commissioned", async () => {
  const s = status({ commissioned: true, manualCode: null, qrCode: null, qrText: null, fabrics: [{ label: "<script>alert(1)</script>", vendorId: 0x1234 }] });
  await withPage(s, async (base) => {
    const html = await (await fetch(`${base}/`)).text();
    assert.ok(!html.includes("34970112332"));
    assert.ok(!html.includes("MT:"));
    assert.ok(html.includes("&lt;script&gt;alert(1)&lt;/script&gt;"));
    assert.ok(!html.includes("<script>"));
    assert.ok(html.includes("light-desk"));
    // Config text is escaped.
    assert.ok(html.includes("light-&lt;b&gt;x&lt;/b&gt;"));
    assert.ok(html.includes("x&amp;y"));
    assert.ok(!html.includes("<b>x</b>"));
  });
});

test("test_status_json", async () => {
  const s = status();
  await withPage(s, async (base) => {
    const r = await fetch(`${base}/status.json`);
    assert.equal(r.status, 200);
    assert.match(r.headers.get("content-type") ?? "", /application\/json/);
    assert.deepEqual(await r.json(), JSON.parse(JSON.stringify(s)));
  });
});

test("test_other_paths_404", async () => {
  await withPage(status(), async (base) => {
    assert.equal((await fetch(`${base}/nope`)).status, 404);
    assert.equal((await fetch(`${base}/status.json/x`)).status, 404);
    assert.equal((await fetch(`${base}/`, { method: "POST", body: "x" })).status, 404);
  });
});

test("test_status_json_hides_codes_once_commissioned", async () => {
  await withPage(status({ commissioned: true }), async (base) => {
    const r = await fetch(`${base}/status.json`);
    assert.equal(r.headers.get("x-content-type-options"), "nosniff");
    const j = await r.json() as PageStatus;
    assert.deepEqual([j.manualCode, j.qrCode, j.qrText], [null, null, null]);
    const text = JSON.stringify(j);
    assert.ok(!text.includes("34970112332") && !text.includes("MT:"));
    const html = await (await fetch(`${base}/`)).text();
    assert.ok(!html.includes("34970112332") && !html.includes("MT:"));
  });
});

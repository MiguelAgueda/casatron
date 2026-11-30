// The bridge's small read-only page (spec 10): pairing code and QR while
// uncommissioned, then fabrics, endpoints and the last feed time. No control, no
// call to Casatron. Config text (labels, ids) is escaped.
import { createServer } from "node:http";
import type { Bridge } from "./bridge.ts";

export interface PageStatus {
  commissioned: boolean;
  manualCode: string | null;
  qrCode: string | null;
  qrText: string | null;
  fabrics: { label: string; vendorId: number }[];
  endpoints: ReturnType<Bridge["summary"]>["endpoints"];
  lastFeedAt: number | null;
  casatronReachable: boolean;
}

function esc(s: string | number): string {
  const map: Record<string, string> = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  return String(s).replace(/[&<>"']/g, (c) => map[c]!);
}

export function renderPage(s: PageStatus): string {
  const out: string[] = [];
  if (!s.commissioned) {
    out.push("<h2>Pair with SmartThings</h2>");
    if (s.manualCode !== null) out.push(`<p class="code">${esc(s.manualCode)}</p>`);
    if (s.qrText !== null) out.push(`<pre class="qr">${esc(s.qrText)}</pre>`);
    if (s.qrCode !== null) out.push(`<p><code>${esc(s.qrCode)}</code></p>`);
  } else {
    out.push("<h2>Fabrics</h2>");
    out.push(s.fabrics.length === 0 ? "<p>none</p>" : `<ul>${s.fabrics.map((f) => `<li>${esc(f.label || "(no label)")} (vendor 0x${f.vendorId.toString(16)})</li>`).join("")}</ul>`);
  }
  const last = s.lastFeedAt === null ? "never" : new Date(s.lastFeedAt).toISOString();
  out.push(`<h2>Casatron feed</h2><p>Last update: ${esc(last)}. Casatron ${s.casatronReachable ? "reachable" : "unreachable"}.</p>`);
  const rows = s.endpoints.map((e) => `<tr><td>${esc(e.number)}</td><td>${esc(e.id)}</td><td>${esc(e.deviceId)}</td><td>${esc(e.clusters.join(", "))}</td></tr>`);
  out.push(`<h2>Endpoints</h2><table><tr><th>No.</th><th>Id</th><th>Casatron id</th><th>Clusters</th></tr>${rows.join("")}</table>`);
  return `<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Casatron Matter bridge</title>
<style>body{font:14px system-ui,sans-serif;margin:1rem auto;max-width:60rem;padding:0 1rem}.code{font-size:3rem;letter-spacing:.15em;font-family:monospace}.qr{line-height:1;font-family:monospace}table{border-collapse:collapse}td,th{border:1px solid #888;padding:.2rem .5rem;text-align:left}</style></head>
<body><h1>Casatron Matter bridge</h1>${out.join("")}</body></html>`;
}

export async function startPage(port: number, status: () => PageStatus): Promise<{ close(): Promise<void>; port: number }> {
  const server = createServer((req, res) => {
    const path = (req.url ?? "").split("?")[0];
    if (req.method === "GET" && (path === "/" || path === "/status.json")) {
      try {
        const raw = status();
        // Once commissioned the codes are never served, whatever the source says.
        const s: PageStatus = raw.commissioned ? { ...raw, manualCode: null, qrCode: null, qrText: null } : raw;
        const json = path === "/status.json";
        res.writeHead(200, { "content-type": json ? "application/json" : "text/html; charset=utf-8", "cache-control": "no-store", "x-content-type-options": "nosniff" });
        res.end(json ? JSON.stringify(s) : renderPage(s));
      } catch {
        res.writeHead(500).end("error");
      }
      return;
    }
    res.writeHead(404, { "content-type": "text/plain" }).end("not found");
  });
  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(port, "0.0.0.0", resolve);
  });
  const addr = server.address();
  return {
    port: typeof addr === "object" && addr !== null ? addr.port : port,
    close: () => new Promise<void>((resolve) => {
      server.close(() => resolve());
      server.closeAllConnections();
    }),
  };
}

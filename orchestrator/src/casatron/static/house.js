/* The dollhouse: draws the house layout (GET /api/house) plus a per-room
   status object into an inline SVG. Pure drawing: no fetches, no commands.

   CasatronHouse.render(svg, layout, rooms, onTap, opts)
     -> { anchor(roomId), roomAt(x, y), fixtureAt(x, y) -> {roomId, name} | null, recolor(rooms) }
     onTap(roomId, fixtureName | null)
     opts: { selected: roomId to light up, onPress(roomId|null) while a finger is down }
   Taps are resolved geometrically on the persistent <svg> (pointerdown/up), so
   a redraw between press and release never swallows a tap, and a tap anywhere
   in a room's box (floor or walls) counts. The topmost floor wins. A tap on a
   label opens its room; otherwise a tap within 16 screen px of a fixture's dot
   is a fixture tap.
     rooms: { [roomId]: RoomStatus }
     RoomStatus = { title, lines: [{text, rgb|null}], paused, offline,
                    ac: {state: "on"|"off"|"offline", rgb} | null,
                    lights: {on, kelvin, brightness_pct, rgb?: [r,g,b],
                             fixtures: {[name]: {state: "on"|"off"|"offline",
                                                 rgb: [r,g,b] | null, brightness_pct: number | null}}} | null }
   A fixture without rgb or brightness_pct uses the group's rgb (else kelvin) and
   brightness. A "motion" device (a motion-lit strip, no fixtures) glows like a
   light group with no fixture positions: one pool at the room center.
   A room with no status gets no label and its devices are drawn off.
   recolor(rooms) repaints fixture, wash and label colors in place with a 1 s
   fade; it is only valid when CasatronHouse.shape(rooms) is unchanged since
   the render (otherwise render again).

   Geometry and colors follow the approved mockup
   (docs/superpowers/specs/2026-11-06-dollhouse-ui/dollhouse-mockup.html). */
(function () {
  "use strict";
  const NS = "http://www.w3.org/2000/svg";
  /* camera: turn, tilt (plan squash) and height squash */
  const U = 20, A = 22 * Math.PI / 180, CA = Math.cos(A), SA = Math.sin(A), K = 0.68, ZF = 0.73;
  const SLAB = 0.32, WALL_BACK = 1.9, WALL_IN = 0.85, WALL_FRONT = 0.35;
  /* wall-mounted split AC: long, low, shallow; and its air */
  const ACL = 1.8, ACH = 0.5, ACD = 0.4, ACZ = 0.6, WAVE_TRAVEL = 4.4, WAVE_DUR = 2.8, WAVES = 4;
  const OFF = "#a3adba", WARN = "#ffc27a", PAUSED = "#ffb84f";
  const MODE_RGB = { off: [154, 164, 177], cool: [82, 169, 255], heat: [255, 153, 80],
    fan_only: [71, 207, 194], dry: [229, 193, 95], auto: [127, 214, 146] };
  const KSTOPS = [[2000, [255, 138, 48]], [2200, [255, 150, 62]], [2700, [255, 186, 112]],
                  [3200, [255, 213, 160]], [4000, [255, 239, 219]], [6500, [240, 244, 255]]];
  function kColor(k) {
    k = Math.max(2000, Math.min(6500, k));
    for (let i = 1; i < KSTOPS.length; i++) {
      const [k1, c1] = KSTOPS[i];
      if (k <= k1) {
        const [k0, c0] = KSTOPS[i - 1], t = (k - k0) / (k1 - k0);
        return c0.map((v, j) => Math.round(v + (c1[j] - v) * t));
      }
    }
    return KSTOPS[KSTOPS.length - 1][1];
  }
  const rgba = (c, a) => `rgba(${c[0]},${c[1]},${c[2]},${a})`;
  const mix = (a, b, t) => a.map((v, i) => Math.round(v + (b[i] - v) * t));
  const WARM = [255, 194, 122];
  const reducedMotion = () => window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;

  /* one fixture's look: state, color (its own, else the group's white) and strength 0..1 */
  function look(L, name) {
    const fx = L && L.fixtures ? L.fixtures[name] : null;
    const state = !L ? "off" : fx ? fx.state : L.on ? "on" : "off";
    const pct = fx && fx.brightness_pct != null ? fx.brightness_pct : L && L.brightness_pct != null ? L.brightness_pct : 60;
    return { state, rgb: (fx && fx.rgb) || (L && L.rgb) || kColor((L && L.kelvin) || 2700), b: Math.max(0, Math.min(1, pct / 100)) };
  }
  const poolFill = (lk) => rgba(lk.rgb, 0.18 + 0.30 * lk.b);
  const dotFill = (lk) => (lk.state === "on" ? rgba(mix(lk.rgb, [255, 255, 255], 0.35 + 0.3 * (1 - lk.b)), 1) : OFF);
  /* the room wash: the average of the fixtures that are on (null: none is) */
  function washRgb(d, L) {
    const names = Object.keys(d.fixtures || {});
    if (!names.length) return L.rgb || kColor(L.kelvin || 2700);
    const on = names.map((n) => look(L, n)).filter((lk) => lk.state === "on");
    return on.length ? [0, 1, 2].map((j) => Math.round(on.reduce((s, lk) => s + lk.rgb[j], 0) / on.length)) : null;
  }
  /* rooms minus what recolor() repaints in place: fixture colors and brightness, line colors */
  function shape(rooms) {
    const out = {};
    for (const id of Object.keys(rooms || {})) {
      const s = rooms[id], L = s && s.lights;
      out[id] = s && { ...s, lines: (s.lines || []).map((ln) => ({ text: ln.text, rgb: !!ln.rgb })),
        lights: L && { on: L.on, fixtures: Object.fromEntries(Object.entries(L.fixtures || {}).map(([n, f]) => [n, f.state])) } };
    }
    return out;
  }

  let bb;
  const P = (x, y, z) => {
    const p = [(x * CA - y * SA) * U, (x * SA + y * CA) * K * U - z * ZF * U];
    bb[0] = Math.min(bb[0], p[0]); bb[1] = Math.min(bb[1], p[1]);
    bb[2] = Math.max(bb[2], p[0]); bb[3] = Math.max(bb[3], p[1]);
    return p;
  };
  const W = (f, x, y, z) => P(f.dx + x, f.dy + y, z);
  const pts = (a) => a.map((p) => p[0].toFixed(1) + "," + p[1].toFixed(1)).join(" ");
  const el = (tag, at, parent) => {
    const e = document.createElementNS(NS, tag);
    for (const k in at) e.setAttribute(k, at[k]);
    if (parent) parent.appendChild(e);
    return e;
  };
  const quad = (f, r, z) => [W(f, r.x, r.y, z), W(f, r.x + r.w, r.y, z), W(f, r.x + r.w, r.y + r.h, z), W(f, r.x, r.y + r.h, z)];
  const safeId = (s) => String(s).replace(/[^A-Za-z0-9_-]/g, "_");

  function hull(p) {
    p = p.slice().sort((a, b) => a[0] - b[0] || a[1] - b[1]);
    const cr = (o, a, b) => (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0]);
    const lo = [], up = [];
    for (const q of p) { while (lo.length > 1 && cr(lo[lo.length - 2], lo[lo.length - 1], q) <= 0) lo.pop(); lo.push(q); }
    for (const q of p.reverse()) { while (up.length > 1 && cr(up[up.length - 2], up[up.length - 1], q) <= 0) up.pop(); up.push(q); }
    return lo.slice(0, -1).concat(up.slice(0, -1));
  }
  function inside(pt, poly) {
    let c = false;
    for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) {
      const [xi, yi] = poly[i], [xj, yj] = poly[j];
      if ((yi > pt[1]) !== (yj > pt[1]) && pt[0] < (xj - xi) * (pt[1] - yi) / (yj - yi) + xi) c = !c;
    }
    return c;
  }

  /* --- layout -> drawing model -------------------------------------------- */

  function model(layout) {
    const floors = (layout.floors || []).map((fl, i) => ({
      id: fl.id, index: i, w: fl.size[0], h: fl.size[1],
      dx: (fl.offset || [0, 0])[0], dy: (fl.offset || [0, 0])[1], z: fl.lift || 0,
      rooms: fl.rooms.map((r) => ({ id: r.id, name: r.name, x: r.rect[0], y: r.rect[1], w: r.rect[2], h: r.rect[3], label_at: r.label_at })),
      stairs: (fl.stairs || []).map((s) => ({ x: s.rect[0], y: s.rect[1], w: s.rect[2], h: s.rect[3], rises: s.rises, from: s.visible_from || 0, room: s.room || null, climb: s.climb || 0 })),
      open: (fl.openings || []).map((o) => [o.along, o.at, o.from, o.to]),
      decor: fl.decor || [],
    }));
    const roomIndex = {};
    for (const f of floors) for (const r of f.rooms) roomIndex[r.id] = { f, r };
    const devices = (layout.devices || []).filter((d) => roomIndex[d.room]);
    const planned = (layout.planned || []).filter((d) => roomIndex[d.room]);
    const live = new Set(devices.map((d) => d.room));
    const plannedOnly = new Set(planned.map((d) => d.room).filter((r) => !live.has(r)));
    return { floors, roomIndex, devices, planned, plannedOnly };
  }

  /* wall segments: union of room edges and the outline, minus openings */
  function walls(f) {
    const H = {}, V = {};
    const add = (m, k, a, b) => (m[k] = m[k] || []).push([a, b]);
    for (const r of [...f.rooms, { x: 0, y: 0, w: f.w, h: f.h }]) {
      add(H, r.y, r.x, r.x + r.w); add(H, r.y + r.h, r.x, r.x + r.w);
      add(V, r.x, r.y, r.y + r.h); add(V, r.x + r.w, r.y, r.y + r.h);
    }
    const merge = (iv) => {
      iv.sort((a, b) => a[0] - b[0]); const out = [];
      for (const s of iv) { const l = out[out.length - 1]; if (l && s[0] <= l[1] + 1e-6) l[1] = Math.max(l[1], s[1]); else out.push([...s]); }
      return out;
    };
    const cut = (iv, dir, c) => {
      let out = iv;
      for (const [d, cc, a, b] of f.open) {
        if (d === dir && Math.abs(cc - c) < 1e-6) out = out.flatMap(([p, q]) => [[p, Math.min(q, a)], [Math.max(p, b), q]].filter(([u, v]) => v - u > 1e-6));
      }
      return out;
    };
    const segs = [];
    for (const k in H) for (const [a, b] of cut(merge(H[k]), "x", +k)) segs.push({ dir: "x", c: +k, a, b });
    for (const k in V) for (const [a, b] of cut(merge(V[k]), "y", +k)) segs.push({ dir: "y", c: +k, a, b });
    return segs;
  }

  /* a stair's steps, bottom first: each step's footprint */
  function steps(s) {
    const alongX = s.rises === "+x" || s.rises === "-x";
    const n = Math.max(4, Math.round((alongX ? s.w : s.h) / 0.55)), out = [];
    for (let i = 0; i < n; i++) {
      const t0 = i / n, t1 = (i + 1) / n;
      if (s.rises === "+x") out.push({ x: s.x + s.w * t0, y: s.y, w: s.w / n, h: s.h });
      else if (s.rises === "-x") out.push({ x: s.x + s.w * (1 - t1), y: s.y, w: s.w / n, h: s.h });
      else if (s.rises === "+y") out.push({ x: s.x, y: s.y + s.h * t0, w: s.w, h: s.h / n });
      else out.push({ x: s.x, y: s.y + s.h * (1 - t1), w: s.w, h: s.h / n });
    }
    return out;
  }

  /* flat stairs: painted on the floor, darkening down into the stairwell */
  function drawStairs(g, f, z) {
    const LO = [11, 14, 18], HI = [34, 41, 51];
    for (const s of f.stairs) {
      if (s.climb > 0) continue;
      const st = steps(s), n = st.length;
      st.forEach((r, i) => {
        const col = mix(LO, HI, s.from + (1 - s.from) * (i + 0.5) / n);
        el("polygon", { points: pts(quad(f, r, z)), fill: `rgb(${col})`, stroke: "rgba(255,255,255,.05)", "stroke-width": 1 }, g);
      });
    }
  }

  /* a climbing flight: solid steps, each a block from the floor to its tread.
     The camera sees the +x and +y sides, so those and the treads are drawn,
     nearest step last. */
  function drawFlight(g, f, z, s) {
    const TREAD_LO = [46, 54, 65], TREAD_HI = [74, 85, 99];
    const st = steps(s), n = st.length;
    const order = st.map((r, i) => ({ r, h: s.climb * (i + 1) / n, t: (i + 0.5) / n }))
      .sort((a, b) => ((a.r.x + a.r.w / 2) * SA + (a.r.y + a.r.h / 2) * CA) - ((b.r.x + b.r.w / 2) * SA + (b.r.y + b.r.h / 2) * CA));
    for (const { r, h, t } of order) {
      const x1 = r.x + r.w, y1 = r.y + r.h, top = z + h;
      el("polygon", { points: pts([W(f, r.x, y1, z), W(f, x1, y1, z), W(f, x1, y1, top), W(f, r.x, y1, top)]), fill: "#1e252e" }, g);
      el("polygon", { points: pts([W(f, x1, r.y, z), W(f, x1, y1, z), W(f, x1, y1, top), W(f, x1, r.y, top)]), fill: "#252c36" }, g);
      el("polygon", { points: pts(quad(f, r, top)), fill: `rgb(${mix(TREAD_LO, TREAD_HI, t)})`, stroke: "rgba(255,255,255,.07)", "stroke-width": 1 }, g);
    }
  }

  /* a group drawn in the room's own horizontal plane at height h, clipped exactly to the room */
  function planeG(g, defs, f, r, h) {
    const id = `pc-${safeId(r.id)}-${Math.round(h * 100)}`;
    if (!defs.querySelector("#" + id)) el("rect", { x: r.x, y: r.y, width: r.w, height: r.h }, el("clipPath", { id }, defs));
    const o = W(f, 0, 0, f.z + h);
    const m = `matrix(${(CA * U).toFixed(4)} ${(SA * K * U).toFixed(4)} ${(-SA * U).toFixed(4)} ${(CA * K * U).toFixed(4)} ${o[0].toFixed(2)} ${o[1].toFixed(2)})`;
    return el("g", { "clip-path": `url(#${id})` }, el("g", { transform: m }, g));
  }
  /* a screen-space group clipped to the room's box from the floor up to height h */
  function hullG(g, defs, f, r, h) {
    const id = `hc-${safeId(r.id)}-${Math.round(h * 100)}`;
    if (!defs.querySelector("#" + id)) el("polygon", { points: pts(hull(quad(f, r, f.z).concat(quad(f, r, f.z + h)))) }, el("clipPath", { id }, defs));
    return el("g", { "clip-path": `url(#${id})` }, g);
  }

  /* --- AC units ------------------------------------------------------------ */

  const WALL_FRAME = {   /* outward normal n, along-wall axis t */
    right: { n: [1, 0], t: [0, 1] }, left: { n: [-1, 0], t: [0, 1] },
    top: { n: [0, -1], t: [1, 0] }, bottom: { n: [0, 1], t: [1, 0] },
  };
  function acFrame(r, d) {
    const { n, t } = WALL_FRAME[d.wall];
    const base = d.wall === "right" ? [r.x + r.w, r.y + d.at] : d.wall === "left" ? [r.x, r.y + d.at]
      : d.wall === "top" ? [r.x + d.at, r.y] : [r.x + d.at, r.y + r.h];
    const at = (depth, s) => [base[0] - n[0] * (0.03 + depth) + t[0] * s, base[1] - n[1] * (0.03 + depth) + t[1] * s];
    return { n, t, base, at };
  }

  function drawWaves(g, defs, f, r, d, rgb) {
    const fr = acFrame(r, d), pg = planeG(g, defs, f, r, ACZ), h = ACL / 2 * 0.85;
    const a = fr.at(ACD, -h), b = fr.at(ACD, h), c = fr.at(ACD + 0.4, 0);
    const path = `M${a[0]} ${a[1]} Q${c[0]} ${c[1]} ${b[0]} ${b[1]}`;
    const dx = -fr.n[0] * WAVE_TRAVEL, dy = -fr.n[1] * WAVE_TRAVEL;
    const col = rgba(rgb, 1);
    if (reducedMotion()) {
      [[0.25, 0.7], [0.5, 0.45], [0.75, 0.2]].forEach(([k, op]) =>
        el("path", { d: path, fill: "none", stroke: col, "stroke-width": 0.11, "stroke-linecap": "round", opacity: op,
          transform: `translate(${dx * k} ${dy * k})` }, pg));
      return;
    }
    for (let i = 0; i < WAVES; i++) {
      const w = el("g", { opacity: 0 }, pg);
      el("path", { d: path, fill: "none", stroke: col, "stroke-width": 0.11, "stroke-linecap": "round" }, w);
      const begin = `${(i * WAVE_DUR / WAVES).toFixed(2)}s`;
      el("animateTransform", { attributeName: "transform", type: "translate", values: `0 0;${dx} ${dy}`, dur: `${WAVE_DUR}s`, begin, repeatCount: "indefinite" }, w);
      el("animate", { attributeName: "opacity", values: "0;.95;0", keyTimes: "0;.1;1", dur: `${WAVE_DUR}s`, begin, repeatCount: "indefinite" }, w);
    }
  }

  function warnMark(g, x, y) {
    el("circle", { cx: x, cy: y, r: 4.5, fill: WARN, stroke: "#0e1116", "stroke-width": 1 }, g);
    const t = el("text", { x, y: y + 3, "text-anchor": "middle", "font-size": 7, "font-weight": 800, fill: "#0e1116", "pointer-events": "none" }, g);
    t.textContent = "!";
  }

  function drawAC(g, defs, f, r, d, mode, rgb) {
    const fr = acFrame(r, d), z0 = f.z + ACZ, z1 = z0 + ACH, L = ACL / 2;
    const C = (depth, s, z) => W(f, ...fr.at(depth, s), z);
    /* each side face: outward normal and its 4 corners */
    const faces = [
      { nrm: fr.n, q: [C(0, -L, z0), C(0, L, z0), C(0, L, z1), C(0, -L, z1)] },
      { nrm: [-fr.n[0], -fr.n[1]], q: [C(ACD, -L, z0), C(ACD, L, z0), C(ACD, L, z1), C(ACD, -L, z1)] },
      { nrm: fr.t, q: [C(0, L, z0), C(ACD, L, z0), C(ACD, L, z1), C(0, L, z1)] },
      { nrm: [-fr.t[0], -fr.t[1]], q: [C(0, -L, z0), C(ACD, -L, z0), C(ACD, -L, z1), C(0, -L, z1)] },
    ].map((x) => ({ ...x, vis: x.nrm[0] * SA + x.nrm[1] * CA })).filter((x) => x.vis > 1e-6).sort((a, b) => b.vis - a.vis);
    const top = [C(0, -L, z1), C(ACD, -L, z1), C(ACD, L, z1), C(0, L, z1)];
    const shown = faces.map((x) => x.q).concat([top]);
    const shape = hull(shown.flat());
    if (mode === "planned") {
      for (const q of shown) el("polygon", { points: pts(q), fill: "rgba(163,173,186,.10)" }, g);
      el("polygon", { points: pts(shape), fill: "none", stroke: OFF, "stroke-width": 1.1, "stroke-dasharray": "2.5 2", "stroke-linejoin": "round" }, g);
      return;
    }
    const on = mode === "on";
    const COL = on ? ["#dfe7f0", "#c2ccd7", "#f7fafd"] : ["#a3adba", "#8a94a1", "#bdc6d0"];
    if (on) el("polygon", { points: pts(shape), fill: rgba(rgb, 0.8), filter: "url(#glow)" }, hullG(g, defs, f, r, 1.3));
    faces.forEach((x, i) => el("polygon", { points: pts(x.q), fill: COL[Math.min(i, 1)], stroke: "#0e1116", "stroke-width": 0.7, "stroke-linejoin": "round" }, g));
    el("polygon", { points: pts(top), fill: COL[2], stroke: "#0e1116", "stroke-width": 0.7, "stroke-linejoin": "round" }, g);
    for (const k of [0.3, 0.55, 0.8]) {   /* intake grille on top */
      const p = C(ACD * k, -L + 0.12, z1), q = C(ACD * k, L - 0.12, z1);
      el("line", { x1: p[0], y1: p[1], x2: q[0], y2: q[1], stroke: "rgba(14,17,22,.28)", "stroke-width": 0.7 }, g);
    }
    if (on && faces.length) {   /* status light on the most visible face */
      const q = faces[0].q, cx = (q[0][0] + q[2][0]) / 2, cy = (q[0][1] + q[2][1]) / 2;
      el("circle", { cx, cy, r: 1.6, fill: rgba(rgb, 1) }, g);
    }
    if (mode === "offline") { const c = C(ACD / 2, 0, z1); warnMark(g, c[0] + 7, c[1] - 7); }
  }

  /* --- floors -------------------------------------------------------------- */

  function drawFloor(g, defs, M, f, rooms, cover, selected, hits, fixHits, paints) {
    const z = f.z;
    el("polygon", { points: pts([W(f, f.w, 0, z), W(f, f.w, f.h, z), W(f, f.w, f.h, z - SLAB), W(f, f.w, 0, z - SLAB)]), fill: "#1c232c" }, g);
    el("polygon", { points: pts([W(f, 0, f.h, z), W(f, f.w, f.h, z), W(f, f.w, f.h, z - SLAB), W(f, 0, f.h, z - SLAB)]), fill: "#161b22" }, g);
    const deck = [W(f, 0, 0, z), W(f, f.w, 0, z), W(f, f.w, f.h, z), W(f, 0, f.h, z)];
    el("polygon", { points: pts(deck), fill: "#141920" }, g);
    el("polygon", { points: pts(deck) }, el("clipPath", { id: "deck-" + safeId(f.id) }, defs));

    const devs = M.devices.filter((d) => M.roomIndex[d.room].f === f);
    const st = (id) => rooms[id] || null;
    const acOn = (d) => d.kind === "ac" && st(d.room) && st(d.room).ac && st(d.room).ac.state === "on";
    const lightsOn = (d) => (d.kind === "lights" || d.kind === "motion") && st(d.room) && st(d.room).lights && st(d.room).lights.on;

    for (const r of f.rooms) {
      const s = st(r.id), planned = M.plannedOnly.has(r.id);
      const ac = devs.find((d) => d.room === r.id && acOn(d)), li = devs.find((d) => d.room === r.id && lightsOn(d));
      let fill = planned ? "#161b22" : "#1a2028";
      const glow = ac ? s.ac.rgb : li ? washRgb(li, s.lights) : null;
      if (glow) {
        const gid = "wash-" + safeId(r.id);
        const gr = el("radialGradient", { id: gid, cx: "50%", cy: "50%", r: "60%" }, defs);
        const s0 = el("stop", { offset: "0", "stop-color": rgba(glow, ac ? 0.34 : 0.30), class: "fade" }, gr);
        const s1 = el("stop", { offset: "1", "stop-color": rgba(glow, 0.07), class: "fade" }, gr);
        fill = `url(#${gid})`;
        if (!ac) paints.push((rs) => {
          const w = washRgb(li, rs[r.id].lights);
          s0.setAttribute("stop-color", rgba(w, 0.30)); s1.setAttribute("stop-color", rgba(w, 0.07));
        });
      }
      el("polygon", { points: pts(quad(f, r, z)), fill, stroke: planned ? "#3a4350" : "none", "stroke-dasharray": "4 4", "stroke-width": 1, class: "floor", "data-room": r.id }, g);
      const c = W(f, r.x + r.w / 2, r.y + r.h / 2, z);
      if (r.name && !s && !(cover && inside(c, cover))) {
        const small = r.w < 1.2 || r.h < 1.2;
        const t = el("text", { transform: `matrix(${CA.toFixed(3)} ${(SA * K).toFixed(3)} ${(-SA).toFixed(3)} ${(CA * K).toFixed(3)} ${c[0].toFixed(1)} ${c[1].toFixed(1)})`,
          "text-anchor": "middle", "dominant-baseline": "middle", "font-size": small ? 12 : 17, "font-weight": 600,
          fill: planned ? "#3f4855" : "#454e5b", "letter-spacing": ".04em" }, g);
        t.textContent = r.name;
      }
    }
    drawStairs(g, f, z);

    /* floor-plane light: washes, pools, air; each clipped to its room */
    for (const d of devs) {
      const r = M.roomIndex[d.room].r, s = st(d.room);
      if (acOn(d)) {
        const pg = planeG(g, defs, f, r, 0), fr = acFrame(r, d), c = fr.at(1.6, 0);
        el("ellipse", { cx: c[0], cy: c[1], rx: 4.8, ry: 4.8, fill: rgba(s.ac.rgb, 0.26), filter: "url(#softp)" }, pg);
        drawWaves(g, defs, f, r, d, s.ac.rgb);
      }
      if (lightsOn(d)) {
        const pg = planeG(g, defs, f, r, 0);
        const fx = Object.entries(d.fixtures || {});
        const spots = fx.length ? fx.filter(([n]) => look(s.lights, n).state === "on") : [[null, [r.x + r.w / 2, r.y + r.h / 2]]];
        for (const [name, [x, y]] of spots) {
          const corner = Math.min(x - r.x, r.x + r.w - x) < 1 && Math.min(y - r.y, r.y + r.h - y) < 1;
          const rad = corner ? 3.4 : 2.8;
          const e = el("ellipse", { cx: x, cy: y, rx: rad, ry: rad, fill: poolFill(look(s.lights, name)), filter: "url(#softp)", class: "fade" }, pg);
          paints.push((rs) => e.setAttribute("fill", poolFill(look(rs[d.room].lights, name))));
        }
      }
    }

    /* the selected room lights up a little, under its walls */
    const sel = f.rooms.find((r) => r.id === selected);
    if (sel) {
      const q = pts(quad(f, sel, z));
      el("polygon", { points: q, fill: "none", stroke: "rgba(233,237,242,.55)", "stroke-width": 5, filter: "url(#glow)", "pointer-events": "none" }, g);
      el("polygon", { points: q, fill: "rgba(233,237,242,.16)", stroke: "rgba(240,244,250,.85)",
        "stroke-width": 1.8, "stroke-linejoin": "round", class: "selected", "data-room": sel.id, "pointer-events": "none" }, g);
    }

    /* walls and climbing flights, back to front */
    const segs = walls(f).map((s) => {
      const mx = s.dir === "x" ? (s.a + s.b) / 2 : s.c, my = s.dir === "x" ? s.c : (s.a + s.b) / 2;
      return { ...s, d: mx * SA + my * CA };
    }).concat(f.stairs.filter((s) => s.climb > 0).map((s) => ({ flight: s, d: (s.x + s.w / 2) * SA + (s.y + s.h / 2) * CA })))
      .sort((p, q) => p.d - q.d);
    for (const s of segs) {
      if (s.flight) { drawFlight(g, f, z, s.flight); continue; }
      const back = s.c === 0, front = (s.dir === "x" && s.c === f.h) || (s.dir === "y" && s.c === f.w);
      const hgt = back ? WALL_BACK : front ? WALL_FRONT : WALL_IN;
      const a = s.dir === "x" ? [s.a, s.c] : [s.c, s.a];
      const b = s.dir === "x" ? [s.b, s.c] : [s.c, s.b];
      const face = [W(f, a[0], a[1], z), W(f, b[0], b[1], z), W(f, b[0], b[1], z + hgt), W(f, a[0], a[1], z + hgt)];
      el("polygon", { points: pts(face), fill: s.dir === "x" ? "#29313b" : "#212831" }, g);
      el("line", { x1: face[3][0], y1: face[3][1], x2: face[2][0], y2: face[2][1], stroke: "#46515f", "stroke-width": 2.2, "stroke-linecap": "round" }, g);
    }

    for (const dc of f.decor) {
      const r = (M.roomIndex[dc.room] || {}).r;
      if (!r || dc.kind !== "tv") continue;
      const fixed = dc.wall === "top" ? r.y + 0.06 : dc.wall === "bottom" ? r.y + r.h - 0.06 : dc.wall === "left" ? r.x + 0.06 : r.x + r.w - 0.06;
      const xy = (v) => (dc.wall === "top" || dc.wall === "bottom" ? [v, fixed] : [fixed, v]);
      const tv = [W(f, ...xy(dc.from), z + 0.15), W(f, ...xy(dc.to), z + 0.15), W(f, ...xy(dc.to), z + 0.8), W(f, ...xy(dc.from), z + 0.8)];
      el("polygon", { points: pts(tv), fill: "#0b0e12", stroke: "#3a4350", "stroke-width": 1 }, g);
    }

    /* devices on top of the walls */
    for (const d of devs.concat(M.planned.filter((p) => M.roomIndex[p.room].f === f).map((p) => ({ ...p, planned: true })))) {
      const r = M.roomIndex[d.room].r, s = st(d.room);
      if (d.kind === "ac") {
        const mode = d.planned ? "planned" : s && s.ac ? s.ac.state : "off";
        drawAC(g, defs, f, r, d, mode, s && s.ac ? s.ac.rgb : MODE_RGB.cool);
      } else if (!d.planned && d.kind === "lights") {
        const L = s && s.lights, hg = hullG(g, defs, f, r, WALL_IN);
        for (const [name, [x0, y0]] of Object.entries(d.fixtures || {})) {
          const lk = look(L, name), on = lk.state === "on";
          const [x, y] = W(f, x0, y0, z + 0.25);
          if (on) {
            const e = el("circle", { cx: x, cy: y, r: 10, fill: rgba(lk.rgb, 0.85), filter: "url(#glow)", class: "fade" }, hg);
            paints.push((rs) => e.setAttribute("fill", rgba(look(rs[d.room].lights, name).rgb, 0.85)));
          }
          const dot = el("circle", { cx: x, cy: y, r: 4.5, fill: dotFill(lk), stroke: on ? "none" : "#0e1116", "stroke-width": 1, class: "fade" }, g);
          if (L) paints.push((rs) => dot.setAttribute("fill", dotFill(look(rs[d.room].lights, name))));
          if (lk.state === "offline") warnMark(g, x + 7, y - 7);
          if (s) fixHits.push({ roomId: d.room, name, at: [x, y] });
        }
      }
    }

    /* what a tap can land on: every room's floor, plus its walls (back walls are taller) */
    for (const r of f.rooms) {
      const hgt = r.x === 0 || r.y === 0 ? WALL_BACK : WALL_IN;
      hits.push({ id: r.id, live: !!st(r.id), floor: quad(f, r, z), box: hull(quad(f, r, z).concat(quad(f, r, z + hgt))) });
    }
    /* a stair that names a room (the upstairs half of a stairwell) opens it */
    for (const s of f.stairs) {
      if (s.room) hits.push({ id: s.room, live: !!st(s.room), floor: quad(f, s, z), box: quad(f, s, z) });
    }
  }

  /* --- labels -------------------------------------------------------------- */

  function fitText(t, maxW) {
    if (t.getComputedTextLength() <= maxW) return;
    let s = t.textContent;
    while (s.length > 1 && t.getComputedTextLength() > maxW) { s = s.slice(0, -1); t.textContent = s.trimEnd() + "…"; }
  }

  const accentOf = (lines) => { const ln = lines.find((x) => x.rgb); return ln ? ln.rgb : null; };
  const lineFill = (ln) => (ln.rgb ? rgba(ln.rgb, 1) : "#8792a0");

  function drawLabel(g, M, id, s, minX, maxX, anchors, paints) {
    const { f, r } = M.roomIndex[id];
    const [ax, ay] = r.label_at || [r.x + r.w / 2, r.y + r.h / 2];
    const [fx, fy] = W(f, ax, ay, f.z);
    const lines = (s.lines || []).slice(0, 2).map((ln) => ({ text: ln.text, rgb: ln.rgb }));
    const accent = accentOf(lines);
    const hgt = 26 + 18 * lines.length, y = fy - 50, top = y - 25;
    const lead = el("line", { x1: fx, y1: fy - 4, x2: fx, y2: top + hgt, stroke: accent ? rgba(accent, 0.6) : "#3a4350", "stroke-width": 1.2, "stroke-dasharray": "2 3", class: "fade" }, g);
    const dot = el("circle", { cx: fx, cy: fy, r: 4, fill: accent ? rgba(accent, 1) : "#3a4350", "data-room": id, class: "fade" }, g);
    const box = el("rect", { y: top, height: hgt, rx: 15, fill: "rgba(20,25,32,.94)", stroke: accent ? rgba(accent, 0.55) : "#2f3742", "stroke-width": 1.2, class: "hit fade", "data-room": id }, g);
    const maxW = Math.max(80, maxX - minX), texts = [];
    const t1 = el("text", { x: fx, y: top + 18, "text-anchor": "middle", "font-size": 15, "font-weight": 650, fill: "#e9edf2", "pointer-events": "none" }, g);
    t1.textContent = s.title; texts.push(t1);
    const lineEls = lines.map((ln, i) => {
      const t = el("text", { x: fx, y: top + 36 + 18 * i, "text-anchor": "middle", "font-size": 12.5, "font-weight": 550,
        fill: lineFill(ln), "pointer-events": "none", class: "fade" }, g);
      t.textContent = ln.text; texts.push(t);
      return t;
    });
    paints.push((rs) => {   /* shape() pins which lines have a color, so only the colors move */
      const ls = (rs[id].lines || []).slice(0, 2), a = accentOf(ls);
      if (!a) return;
      lead.setAttribute("stroke", rgba(a, 0.6)); dot.setAttribute("fill", rgba(a, 1)); box.setAttribute("stroke", rgba(a, 0.55));
      ls.forEach((ln, i) => lineEls[i] && lineEls[i].setAttribute("fill", lineFill(ln)));
    });
    texts.forEach((t) => fitText(t, maxW - 26));
    const w = Math.min(maxW, Math.max(...texts.map((t) => t.getComputedTextLength())) + 26);
    const cx = Math.min(maxX - w / 2, Math.max(minX + w / 2, fx));   /* keep the pill on screen */
    box.setAttribute("x", cx - w / 2); box.setAttribute("width", w);
    texts.forEach((t) => t.setAttribute("x", cx));
    if (s.paused) {   /* amber pause badge on the pill's corner */
      const bx = cx + w / 2 - 6, by = top + 2;
      el("circle", { cx: bx, cy: by, r: 8.5, fill: PAUSED, stroke: "#0e1116", "stroke-width": 1.5, class: "paused-badge", "pointer-events": "none" }, g);
      for (const dx of [-2.6, 1.2]) el("rect", { x: bx + dx, y: by - 4, width: 1.6 + 0.2, height: 8, rx: 0.8, fill: "#1a1206", "pointer-events": "none" }, g);
    }
    anchors[id] = { box, dot };
    return top;
  }

  /* --- entry point --------------------------------------------------------- */

  function toUser(svg, x, y) {
    const m = svg.getScreenCTM();
    if (!m) return null;
    const p = new DOMPoint(x, y).matrixTransform(m.inverse());
    return [p.x, p.y];
  }

  /* room under a screen point: labels first, then floors from the top down;
     a point over an upper floor never falls through to the floor below */
  function roomAt(svg, x, y, target) {
    const h = svg.__house;
    if (!h) return null;
    const lab = target && target.closest && target.closest(".labels [data-room]");
    if (lab) return lab.dataset.room;
    const p = toUser(svg, x, y);
    if (!p) return null;
    for (const fl of h.floors) {
      /* a room's own floor wins; an empty room's floor opens nothing */
      const onFloor = fl.rooms.find((r) => inside(p, r.floor));
      if (onFloor) return onFloor.live ? onFloor.id : null;
      const onWall = fl.rooms.find((r) => r.live && inside(p, r.box));
      if (onWall) return onWall.id;
      if (inside(p, fl.footprint)) return null;
    }
    return null;
  }

  /* fixture dot within 16 screen px of a point, floors from the top down;
     a point over an upper floor never reaches a fixture below it */
  function fixtureAt(svg, x, y) {
    const h = svg.__house, m = svg.getScreenCTM(), p = toUser(svg, x, y);
    if (!h || !m || !p) return null;
    for (const fl of h.floors) {
      let best = null, bestD = 16;
      for (const fx of fl.fixtures) {
        const s = new DOMPoint(fx.at[0], fx.at[1]).matrixTransform(m), d = Math.hypot(s.x - x, s.y - y);
        if (d <= bestD) { best = fx; bestD = d; }
      }
      if (best) return { roomId: best.roomId, name: best.name };
      if (inside(p, fl.footprint)) return null;
    }
    return null;
  }

  /* what a tap hits: a label opens its room, then a fixture dot, then the room */
  function tapAt(svg, x, y, target) {
    if (target && target.closest && target.closest(".labels [data-room]")) return { roomId: roomAt(svg, x, y, target), name: null };
    const fx = fixtureAt(svg, x, y);
    if (fx) return fx;
    const id = roomAt(svg, x, y, null);
    return id ? { roomId: id, name: null } : null;
  }

  function bind(svg) {
    if (svg.__houseBound) return;
    svg.__houseBound = true;
    let down = null;
    svg.addEventListener("pointerdown", (e) => {
      if (e.button > 0) return;
      const hit = tapAt(svg, e.clientX, e.clientY, e.target), id = hit && hit.roomId;
      down = { x: e.clientX, y: e.clientY, id: e.pointerId };
      /* Touch input is captured by the shape under the finger, and the press
         redraw removes that shape; capture on the persistent svg instead so
         the finger-up still arrives here. */
      try { svg.setPointerCapture(e.pointerId); } catch (err) { /* not capturable */ }
      if (id && svg.__house.onPress) svg.__house.onPress(id);
    });
    const finish = (e, tap) => {
      if (!down || e.pointerId !== down.id) return;
      const d = down;
      down = null;
      const still = Math.hypot(e.clientX - d.x, e.clientY - d.y) < 12;
      const hit = tap && still ? tapAt(svg, e.clientX, e.clientY, e.target) : null;
      if (svg.__house.onPress) svg.__house.onPress(null);
      if (hit) svg.__house.onTap(hit.roomId, hit.name);
    };
    svg.addEventListener("pointerup", (e) => finish(e, true));
    svg.addEventListener("pointercancel", (e) => finish(e, false));
  }

  function render(svg, layout, rooms, onTap, opts) {
    rooms = rooms || {}; onTap = onTap || (() => {}); opts = opts || {};
    const hitFloors = [];
    svg.__house = { onTap, onPress: opts.onPress || null, floors: hitFloors };
    bind(svg);
    bb = [Infinity, Infinity, -Infinity, -Infinity];
    svg.replaceChildren();
    const anchors = {};
    const M = model(layout || {});
    if (!M.floors.length) {
      svg.removeAttribute("viewBox");
      return { anchor: () => null, roomAt: () => null, fixtureAt: () => null, recolor: () => {} };
    }
    const paints = [];
    el("style", {}, svg).textContent = ".fade{transition:fill 1s ease,stroke 1s ease,stop-color 1s ease}"
      + "@media (prefers-reduced-motion:reduce){.fade{transition:none}}";
    const defs = el("defs", {}, svg);
    el("feGaussianBlur", { stdDeviation: 0.75 }, el("filter", { id: "softp", x: "-60%", y: "-60%", width: "220%", height: "220%" }, defs));
    el("feGaussianBlur", { stdDeviation: 5 }, el("filter", { id: "glow", x: "-200%", y: "-200%", width: "500%", height: "500%" }, defs));
    el("feGaussianBlur", { stdDeviation: 12 }, el("filter", { id: "shadow", x: "-30%", y: "-30%", width: "160%", height: "160%" }, defs));

    /* screen outline of every floor above floor i, for hiding covered floor names */
    const box = (f) => { const c = []; for (const [x, y] of [[0, 0], [f.w, 0], [f.w, f.h], [0, f.h]]) for (const zz of [f.z - SLAB, f.z + WALL_BACK]) c.push(W(f, x, y, zz)); return c; };
    M.floors.forEach((f, i) => {
      const above = M.floors.slice(i + 1);
      const cover = above.length ? hull(above.flatMap(box)) : null;
      const hits = [], fixtures = [];
      drawFloor(el("g", { "data-floor": f.id }, svg), defs, M, f, rooms, cover, opts.selected, hits, fixtures, paints);
      hitFloors.unshift({ footprint: hull(box(f)), rooms: hits, fixtures });   /* top floor first */
      const next = M.floors[i + 1];
      if (next) {   /* the next floor's shadow falls on this one */
        const sh = [W(next, 0.4, 0.6, f.z), W(next, next.w + 0.3, 0.6, f.z), W(next, next.w + 0.3, next.h + 0.4, f.z), W(next, 0.4, next.h + 0.4, f.z)];
        el("polygon", { points: pts(sh), fill: "rgba(0,0,0,.32)", filter: "url(#shadow)", "clip-path": `url(#deck-${safeId(f.id)})` }, svg);
      }
    });

    const lab = el("g", { class: "labels" }, svg);
    let minTop = bb[1];
    const minX = bb[0] + 8, maxX = bb[2] - 8;
    for (const id of Object.keys(rooms)) {
      if (!M.roomIndex[id] || !rooms[id]) continue;
      minTop = Math.min(minTop, drawLabel(lab, M, id, rooms[id], minX, maxX, anchors, paints));
    }
    /* tight fit: labels are already in minTop, so no extra headroom above the house */
    const pad = 12, x0 = bb[0] - pad, y0 = Math.min(bb[1], minTop) - pad;
    svg.setAttribute("viewBox", `${x0.toFixed(0)} ${y0.toFixed(0)} ${(bb[2] + pad - x0).toFixed(0)} ${(bb[3] + pad - y0).toFixed(0)}`);
    return {
      roomAt: (x, y) => roomAt(svg, x, y, null),
      fixtureAt: (x, y) => fixtureAt(svg, x, y),
      recolor(rs) { for (const p of paints) p(rs || {}); },
      anchor(id) {
        const a = anchors[id];
        return a ? { box: a.box.getBoundingClientRect(), dot: a.dot.getBoundingClientRect() } : null;
      },
    };
  }

  window.CasatronHouse = { render, shape, MODE_RGB, kColor };
})();

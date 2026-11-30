import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { planEndpoints } from "../src/layout.ts";
import type { EndpointSpec } from "../src/layout.ts";
import type { AcDevice, Feed, LightDevice } from "../src/types.ts";

const load = (): Feed => JSON.parse(readFileSync(new URL("./fixtures/feed.json", import.meta.url), "utf8"));
const byId = (plan: EndpointSpec[], id: string): EndpointSpec => {
  const found = plan.find((e) => e.id === id);
  assert.ok(found, `no endpoint ${id}`);
  return found;
};
const ac = (feed: Feed): AcDevice => feed.devices.find((d): d is AcDevice => d.kind === "ac")!;
const ids = (list: EndpointSpec[]) => list.map((e) => e.id);
const allIds = (list: EndpointSpec[]): string[] => list.flatMap((e) => [e.id, ...allIds(e.children)]);

test("ids are derived from casatron ids, not positions", () => {
  const feed = load();
  const before = planEndpoints(feed);
  const extra: LightDevice = { ...(feed.devices[0] as LightDevice), id: "living-room/new_lamp" };
  const shuffled: Feed = { ...feed, devices: [extra, ...[...feed.devices].reverse()] };
  const after = planEndpoints(shuffled);
  const pick = (plan: EndpointSpec[]) => new Map(plan.map((e) => [e.deviceId, allIds([e]).join(",")]));
  const was = pick(before);
  const now = pick(after);
  for (const [device, joined] of was) assert.equal(now.get(device), joined, device);
  assert.ok(now.has("living-room/new_lamp"));
  assert.equal(new Set(allIds(after)).size, allIds(after).length, "ids are unique");
});

test("top level ids and kinds", () => {
  const plan = planEndpoints(load());
  assert.deepEqual(
    plan.map((e) => [e.id, e.kind]),
    [
      ["light-living-room-play_left", "light"],
      ["light-living-room-play_right", "light"],
      ["light-living-room-floor_lamp", "light"],
      ["group-living-room", "light_group"],
      ["motion-stairs", "stairs_light"],
      ["sensor-stairs_motion_top", "sensor"],
      ["sensor-stairs_motion_bottom", "sensor"],
      ["remote-living_room_dimmer", "remote"],
      ["ac-casita-1", "ac"],
    ],
  );
});

test("composed tree shapes", () => {
  const plan = planEndpoints(load());
  assert.deepEqual(ids(byId(plan, "ac-casita-1").children), [
    "ac-casita-1-quiet",
    "ac-casita-1-off-timer",
    "ac-casita-1-on-timer",
    "ac-casita-1-off-in-120",
  ]);
  const remote = byId(plan, "remote-living_room_dimmer");
  assert.deepEqual(ids(remote.children), ["power", "brighter", "dimmer", "hue"].map((b) => `remote-living_room_dimmer-${b}`));
  assert.ok(remote.children.every((c) => c.kind === "button"));

  const floor = byId(plan, "light-living-room-floor_lamp");
  const stops = floor.children.filter((c) => c.kind === "gradient_stop");
  assert.deepEqual(ids(stops), [1, 2, 3, 4, 5].map((n) => `light-living-room-floor_lamp-gradient-${n}`));
  assert.deepEqual(stops.map((s) => s.index), [1, 2, 3, 4, 5]);
  assert.equal(floor.children.length, 10);
  assert.deepEqual(
    floor.children.filter((c) => c.kind !== "gradient_stop").map((c) => c.kind),
    ["effect_speed", "effect_color", "gradient_style", "gradient_scale", "gradient_offset"],
  );
  // not gradient capable: no stops, no style/scale/offset
  assert.deepEqual(ids(byId(plan, "light-living-room-play_left").children), [
    "light-living-room-play_left-effect-speed",
    "light-living-room-play_left-effect-color",
  ]);
  assert.deepEqual(byId(plan, "group-living-room").children, []);

  const stairs = byId(plan, "motion-stairs");
  assert.equal(stairs.children.filter((c) => c.kind === "gradient_stop").length, 5);
  assert.ok(ids(stairs.children).includes("motion-stairs-motion"));
  assert.equal(stairs.children.find((c) => c.id === "motion-stairs-motion")!.kind, "stairs_motion");
  assert.ok(ids(stairs.children).includes("motion-stairs-effect-speed"));
  assert.deepEqual(ids(byId(plan, "sensor-stairs_motion_top").children), ["sensor-stairs_motion_top-led"]);
  assert.ok(plan.every((e) => e.children.every((c) => c.children.length === 0)));
});

test("a device of an unknown kind is left out of the plan", () => {
  const feed = load();
  (feed.devices as unknown[]).push({ id: "garage_door", kind: "cover", name: "Garage Door", online: true });
  const plan = planEndpoints(feed);
  assert.equal(plan.length, planEndpoints(load()).length);
  assert.ok(plan.every((s) => s !== undefined && s.deviceId !== "garage_door"));
});

test("a sensor keeps its led child while the led setting is unknown", () => {
  // Z2M lists the LED on these sensors; a null (Casatron just restarted) must
  // not delete the child and lose its endpoint number.
  const feed = load();
  const sensor = feed.devices.find((d) => d.kind === "sensor") as { led_indication: boolean | null };
  sensor.led_indication = null;
  assert.deepEqual(ids(byId(planEndpoints(feed), "sensor-stairs_motion_top").children), ["sensor-stairs_motion_top-led"]);
});

test("gradient stops follow the feed's count, and none when not gradient capable", () => {
  const feed = load();
  const floor = feed.devices.find((d) => d.id === "living-room/floor_lamp") as LightDevice;
  floor.gradient_stops = 3;
  assert.equal(byId(planEndpoints(feed), "light-living-room-floor_lamp").children.filter((c) => c.kind === "gradient_stop").length, 3);
  floor.gradient_stops = null;
  const kids = byId(planEndpoints(feed), "light-living-room-floor_lamp").children;
  assert.equal(kids.some((c) => c.kind === "gradient_stop"), false);
});

test("flat lifts children with labels", () => {
  const feed = { ...load(), layout: "flat" };
  const plan = planEndpoints(feed);
  assert.ok(plan.every((e) => e.children.length === 0));
  const quiet = byId(plan, "ac-casita-1-quiet");
  assert.equal(quiet.label, "Bedroom quiet");
  assert.equal(quiet.deviceId, "casita-1");
  assert.equal(byId(plan, "light-living-room-floor_lamp-gradient-2").label, "Floor Lamp gradient 2");
  assert.equal(byId(plan, "remote-living_room_dimmer-hue").label, "Living Room Dimmer Hue");
  assert.equal(byId(plan, "ac-casita-1-off-in-120").label, "Bedroom off in 2 h");
  // same ids as composed, parent before its children
  const composed = planEndpoints(load());
  assert.deepEqual(ids(plan), allIds(composed));
});

test("features drive ac parts", () => {
  const feed = load();
  ac(feed).features = ["quiet", "powerful", "clean", "on_timer", "off_timer", "sleep", "turbo"];
  const kids = ids(byId(planEndpoints(feed), "ac-casita-1").children);
  assert.deepEqual(kids, [
    "ac-casita-1-quiet",
    "ac-casita-1-powerful",
    "ac-casita-1-clean",
    "ac-casita-1-off-timer",
    "ac-casita-1-on-timer",
    "ac-casita-1-off-in-120",
  ]);
  ac(feed).features = ["sleep", "turbo"];
  assert.deepEqual(byId(planEndpoints(feed), "ac-casita-1").children, []);
  ac(feed).features = ["quiet", "powerful", "econo", "breeze", "display", "ion"];
  assert.deepEqual(
    ids(byId(planEndpoints(feed), "ac-casita-1").children).map((i) => i.replace("ac-casita-1-", "")),
    ["quiet", "powerful", "econo", "breeze", "display", "ion"],
  );
});

test("ids are sanitised", () => {
  const feed = load();
  const sensor = feed.devices.find((d) => d.kind === "sensor")!;
  sensor.id = "my sensor.1/é";
  ac(feed).id = "unit one";
  const plan = planEndpoints(feed);
  assert.ok(plan.some((e) => e.id === "sensor-my-sensor-1--"));
  assert.ok(plan.some((e) => e.id === "ac-unit-one"));
  for (const id of allIds(plan)) assert.match(id, /^[A-Za-z0-9_-]+$/);
});

test("plain: one endpoint per device; the remote keeps its buttons; stairs motion is its own named device", () => {
  const plan = planEndpoints({ ...load(), layout: "plain" });
  assert.deepEqual(
    plan.map((e) => [e.id, e.kind]),
    [
      ["light-living-room-play_left", "light"],
      ["light-living-room-play_right", "light"],
      ["light-living-room-floor_lamp", "light"],
      ["group-living-room", "light_group"],
      ["motion-stairs", "stairs_light"],
      ["motion-stairs-motion", "stairs_motion"],
      ["sensor-stairs_motion_top", "sensor"],
      ["sensor-stairs_motion_bottom", "sensor"],
      ["remote-living_room_dimmer", "remote"],
      ["ac-casita-1", "ac"],
    ],
  );
  assert.equal(byId(plan, "motion-stairs-motion").label, `${byId(plan, "motion-stairs").label} motion`);
  assert.equal(byId(plan, "motion-stairs-motion").deviceId, "stairs");
  for (const e of plan) {
    if (e.kind === "remote") continue;
    assert.deepEqual(e.children, [], e.id);
  }
  assert.deepEqual(ids(byId(plan, "remote-living_room_dimmer").children), ["power", "brighter", "dimmer", "hue"].map((b) => `remote-living_room_dimmer-${b}`));
});

test("plain keeps the ids composed uses for what it shows", () => {
  const plain = allIds(planEndpoints({ ...load(), layout: "plain" }));
  const composed = new Set(allIds(planEndpoints(load())));
  assert.ok(plain.every((id) => composed.has(id)));
});

test("an unknown or missing layout plans plain", () => {
  const plain = JSON.stringify(planEndpoints({ ...load(), layout: "plain" }));
  assert.equal(JSON.stringify(planEndpoints({ ...load(), layout: null })), plain);
  assert.equal(JSON.stringify(planEndpoints({ ...load(), layout: "tiles" })), plain);
});

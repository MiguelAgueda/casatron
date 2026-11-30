// Motion sensor endpoints (spec 6.3): one endpoint per sensor that is an
// Occupancy, Light and Temperature Sensor at once, with battery, hold time,
// motion sensitivity (ModeSelect) and Identify; the indicator LED is an On/Off
// Plug-in Unit child (composed) or its own bridged node (flat).
//
// Loop safety (spec 9): `applySensor` only calls `endpoint.set()` and has no
// router. `wireSensor` reaches `router.sensor` only from listeners whose action
// context has a remote actor, which a local `set()` never has.
import { Endpoint } from "@matter/main";
import {
  BridgedDeviceBasicInformationServer,
  DescriptorServer,
  IlluminanceMeasurementServer,
  ModeSelectServer,
  OccupancySensingServer,
  PowerSourceServer,
  TemperatureMeasurementServer,
} from "@matter/main/behaviors";
import { LightSensorDevice, OccupancySensorDevice, TemperatureSensorDevice } from "@matter/main/devices";
import { luxToMeasured, MOTION_SENSITIVITIES, tempToMeasured } from "../convert.ts";
import type { IntentRouter } from "../intents.ts";
import type { EndpointSpec } from "../layout.ts";
import { CasatronIdentify, takeIdentifyEffect } from "../servers.ts";
import type { SensorDevice } from "../types.ts";
import {
  applyOnOffChild,
  batteryAttrs,
  batteryInit,
  bridgedInfo,
  buildOnOffChild,
  modeLabel,
  remote,
  wireOnOffChild,
} from "./common.ts";

// -- endpoint types ------------------------------------------------------------------

/** A motion sensor: occupancy, light level, temperature, battery, sensitivity, identify. */
export const MotionSensorDevice = OccupancySensorDevice.with(
  DescriptorServer,
  BridgedDeviceBasicInformationServer,
  OccupancySensingServer.with("PassiveInfrared"),
  IlluminanceMeasurementServer,
  TemperatureMeasurementServer,
  PowerSourceServer.with("Battery"),
  ModeSelectServer,
  CasatronIdentify,
);

type SensorEp = Endpoint<typeof MotionSensorDevice>;

// -- constants -----------------------------------------------------------------------

const OCCUPANCY_SENSOR_TYPE_PIR = 0;
const IDENTIFY_VISIBLE_INDICATOR = 2;
/** HoldTime 0 must not be used (strict refuses it): a timeout of 0 shows as 1 (plan decision 2). */
const HOLD_TIME_MIN = 1;
const HOLD_TIME_MAX = 65535;
const LED_TAG = 1;

const holdTimeOf = (timeout: number): number => Math.min(HOLD_TIME_MAX, Math.max(HOLD_TIME_MIN, Math.round(timeout)));

// -- the attributes a snapshot shows ---------------------------------------------------

/** Attributes for the parts of a snapshot that are known; an unknown value
 *  (null) leaves what is shown, except the light level and a stale temperature,
 *  which show null. */
function sensorAttrs(d: SensorDevice) {
  const sensitivity = d.motion_sensitivity === null ? -1 : MOTION_SENSITIVITIES.indexOf(d.motion_sensitivity);
  return {
    occupancySensing: {
      ...(d.occupancy === null ? {} : { occupancy: { occupied: d.occupancy } }),
      ...(d.occupancy_timeout === null ? {} : { holdTime: holdTimeOf(d.occupancy_timeout) }),
    },
    illuminanceMeasurement: { measuredValue: d.lux === null ? null : luxToMeasured(d.lux) },
    temperatureMeasurement: { measuredValue: tempToMeasured(d.temp_c) },
    powerSource: batteryAttrs(d.battery),
    modeSelect: sensitivity < 0 ? {} : { currentMode: sensitivity },
  };
}

// -- build ---------------------------------------------------------------------------------

/** The indicator LED: an On/Off child inside its sensor, or its own bridged node (flat). */
const buildLed = (spec: EndpointSpec, d: SensorDevice, flat: boolean): Endpoint =>
  buildOnOffChild(spec, { tag: LED_TAG, label: spec.label, online: d.online, on: d.led_indication === true, flat });

/** The LED inside its sensor, for an LED added to a sensor already in place. */
export const buildSensorPart = (spec: EndpointSpec, d: SensorDevice): Endpoint => buildLed(spec, d, false);

/** The endpoint for a sensor spec: the sensor with its LED (composed), or the
 *  LED on its own (flat layout). */
export function buildSensor(spec: EndpointSpec, d: SensorDevice): Endpoint {
  if (spec.kind === "sensor_led") return buildLed(spec, d, true);
  const a = sensorAttrs(d);
  return new Endpoint(MotionSensorDevice, {
    id: spec.id,
    descriptor: {
      deviceTypeList: [OccupancySensorDevice, LightSensorDevice, TemperatureSensorDevice].map((t) => ({
        deviceType: t.deviceType,
        revision: t.deviceRevision,
      })),
    },
    bridgedDeviceBasicInformation: bridgedInfo(spec, d.online, true),
    occupancySensing: {
      occupancy: { occupied: false },
      occupancySensorType: OCCUPANCY_SENSOR_TYPE_PIR,
      occupancySensorTypeBitmap: { pir: true },
      holdTime: HOLD_TIME_MIN,
      holdTimeLimits: { holdTimeMin: HOLD_TIME_MIN, holdTimeMax: HOLD_TIME_MAX, holdTimeDefault: HOLD_TIME_MIN },
      ...a.occupancySensing,
    },
    illuminanceMeasurement: { minMeasuredValue: 1, maxMeasuredValue: 0xfffe, ...a.illuminanceMeasurement },
    temperatureMeasurement: { minMeasuredValue: -4000, maxMeasuredValue: 8500, ...a.temperatureMeasurement },
    powerSource: batteryInit(d.battery),
    modeSelect: {
      description: "Motion sensitivity",
      standardNamespace: null,
      supportedModes: MOTION_SENSITIVITIES.map((s, mode) => ({ label: modeLabel(s), mode, semanticTags: [] })),
      currentMode: 0,
      ...a.modeSelect,
    },
    identify: { identifyType: IDENTIFY_VISIBLE_INDICATOR },
    parts: spec.children.filter((c) => c.kind === "sensor_led").map((c) => buildLed(c, d, false)),
  });
}

// -- apply (feed → attributes; local set() only) ----------------------------------------------

/** The LED shows off while its setting is unknown (null). */
const applyLed = (ep: Endpoint, spec: EndpointSpec, d: SensorDevice, flat: boolean): Promise<void> =>
  applyOnOffChild(ep, spec, d.online, d.led_indication ?? false, flat);

/** Show a sensor snapshot on its endpoint and LED. Local `set()` only: it
 *  never reaches the router (spec 9.2). */
export async function applySensor(ep: Endpoint, spec: EndpointSpec, d: SensorDevice): Promise<void> {
  if (spec.kind === "sensor_led") return applyLed(ep, spec, d, true);
  await (ep as SensorEp).set({ bridgedDeviceBasicInformation: bridgedInfo(spec, d.online, true), ...sensorAttrs(d) });
  for (const c of spec.children) {
    const led = ep.parts.get(c.id);
    if (led !== undefined && c.kind === "sensor_led") await applyLed(led, c, d, false);
  }
}

// -- wire (controller → router; remote actor only) ----------------------------------------------

const wireLed = (ep: Endpoint, spec: EndpointSpec, router: IntentRouter): void =>
  wireOnOffChild(ep, (led) => router.sensor(spec, { led }));

/** Wire a sensor endpoint (and its LED) to `router.sensor`: hold time,
 *  sensitivity, LED and identify. Every listener is behind `hasRemoteActor`. */
export function wireSensor(ep: Endpoint, spec: EndpointSpec, router: IntentRouter): void {
  if (spec.kind === "sensor_led") return wireLed(ep, spec, router);
  const ev = (ep as SensorEp).events;
  // HoldTime is optional in the cluster; every sensor endpoint sets it at build.
  ev.occupancySensing.holdTime$Changed!.on(remote((v: number | undefined) => {
    if (v !== undefined) router.sensor(spec, { holdTime: v });
  }));
  ev.modeSelect.currentMode$Changed.on(remote((v: number) => router.sensor(spec, { sensitivityMode: v })));
  ev.identify.identifyTime$Changed.on(remote((v: number) => {
    if (v > 0) router.sensor(spec, { identify: true });
  }));
  // TriggerEffect changes no attribute: CasatronIdentify notes a controller's
  // effect and the event carries it here. A sensor has one Identify: any effect
  // asks it to identify (spec 6.3).
  ev.identify.effectTriggered.on(() => {
    if (takeIdentifyEffect(spec.id) !== undefined) router.sensor(spec, { identify: true });
  });
  for (const c of spec.children) {
    const led = ep.parts.get(c.id);
    if (led !== undefined && c.kind === "sensor_led") wireLed(led, c, router);
  }
}

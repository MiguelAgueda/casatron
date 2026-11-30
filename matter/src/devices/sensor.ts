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
import { LightSensorDevice, OccupancySensorDevice, OnOffPlugInUnitDevice, TemperatureSensorDevice } from "@matter/main/devices";
import { batteryChargeLevel, batteryToPercent, luxToMeasured, MOTION_SENSITIVITIES, tempToMeasured } from "../convert.ts";
import type { IntentRouter } from "../intents.ts";
import type { EndpointSpec } from "../layout.ts";
import { CasatronIdentify } from "../servers.ts";
import type { SensorDevice } from "../types.ts";
import { bridgedInfo, numberTag, remote } from "./common.ts";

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
/** The indicator LED, inside its sensor. */
const LedDevice = OnOffPlugInUnitDevice.with(DescriptorServer.with("TagList"));
const FlatLedDevice = LedDevice.with(BridgedDeviceBasicInformationServer);

type SensorEp = Endpoint<typeof MotionSensorDevice>;
type LedEp = Endpoint<typeof FlatLedDevice>;

// -- constants -----------------------------------------------------------------------

const OCCUPANCY_SENSOR_TYPE_PIR = 0;
const IDENTIFY_VISIBLE_INDICATOR = 2;
const POWER_SOURCE_ACTIVE = 1;
const BAT_REPLACEABILITY_UNSPECIFIED = 0;
/** HoldTime 0 must not be used (strict refuses it): a timeout of 0 shows as 1 (plan decision 2). */
const HOLD_TIME_MIN = 1;
const HOLD_TIME_MAX = 65535;
const LED_TAG = 1;

const modeLabel = (s: string): string => {
  const t = s.replace(/_/g, " ");
  return t.charAt(0).toUpperCase() + t.slice(1);
};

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
    powerSource: d.battery === null
      ? {}
      : { batPercentRemaining: batteryToPercent(d.battery), batChargeLevel: batteryChargeLevel(d.battery) },
    modeSelect: sensitivity < 0 ? {} : { currentMode: sensitivity },
  };
}

// -- build ---------------------------------------------------------------------------------

function buildLed(spec: EndpointSpec, d: SensorDevice, flat: boolean): Endpoint {
  return new Endpoint(flat ? FlatLedDevice : LedDevice, {
    id: spec.id,
    descriptor: { tagList: numberTag(LED_TAG, spec.label) },
    ...(flat ? { bridgedDeviceBasicInformation: bridgedInfo(spec, d.online, false) } : {}),
    onOff: { onOff: d.led_indication === true },
  });
}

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
    powerSource: {
      status: POWER_SOURCE_ACTIVE,
      order: 0,
      description: "Battery",
      batReplaceability: BAT_REPLACEABILITY_UNSPECIFIED,
      batChargeLevel: 0,
      batReplacementNeeded: false,
      batPercentRemaining: null,
      ...a.powerSource,
    },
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

async function applyLed(ep: Endpoint, spec: EndpointSpec, d: SensorDevice, flat: boolean): Promise<void> {
  await (ep as LedEp).set({
    ...(flat ? { bridgedDeviceBasicInformation: bridgedInfo(spec, d.online, false) } : {}),
    onOff: d.led_indication === null ? {} : { onOff: d.led_indication },
  });
}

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

function wireLed(ep: Endpoint, spec: EndpointSpec, router: IntentRouter): void {
  (ep as LedEp).events.onOff.onOff$Changed.on(remote((v: boolean) => router.sensor(spec, { led: v })));
}

/** Wire a sensor endpoint (and its LED) to `router.sensor`: hold time,
 *  sensitivity, LED and identify. Every listener is behind `hasRemoteActor`. */
export function wireSensor(ep: Endpoint, spec: EndpointSpec, router: IntentRouter): void {
  if (spec.kind === "sensor_led") return wireLed(ep, spec, router);
  const ev = (ep as SensorEp).events;
  ev.occupancySensing.holdTime$Changed?.on(remote((v: number | undefined) => {
    if (v !== undefined) router.sensor(spec, { holdTime: v });
  }));
  ev.modeSelect.currentMode$Changed.on(remote((v: number) => router.sensor(spec, { sensitivityMode: v })));
  ev.identify.identifyTime$Changed.on(remote((v: number) => {
    if (v > 0) router.sensor(spec, { identify: true });
  }));
  for (const c of spec.children) {
    const led = ep.parts.get(c.id);
    if (led !== undefined && c.kind === "sensor_led") wireLed(led, c, router);
  }
}

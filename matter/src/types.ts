// The Casatron bridge feed (GET /api/bridge/devices) and the bodies the bridge
// POSTs. Mirrors orchestrator/src/casatron/bridge_feed.py and the spec, 8.1-8.3.
import type { AcMode, Fan, Swing } from "./convert.ts";

export type Hex = `#${string}`;
export type MotionMode = "auto" | "on" | "off";
export type PowerOnBehavior = "off" | "on" | "toggle" | "previous";
export type GradientStyle = "linear" | "scattered" | "mirrored";
export type IdentifyEffect = "blink" | "breathe" | "okay" | "channel_change" | "finish_effect" | "stop_effect";

/** A motion light look (config.py `Look.to_json`): white `kelvin`, colour
 *  `color`, effect `effect` or gradient `colors`, at `brightness_pct`. */
export interface Look {
  kind: "white" | "colour" | "color" | "effect" | "gradient";
  brightness_pct?: number;
  kelvin?: number;
  hex?: string;
  color?: string;
  effect?: string;
  colors?: string[];
  [key: string]: unknown;
}

interface LightFields {
  id: string;
  name: string;
  online: boolean | null;
  on: boolean | null;
  brightness_pct: number | null;
  hex: string | null;
  kelvin: number | null;
  effect: string;
  effects: string[];
  gradient: string[] | null;
  gradient_stops: number | null;
  gradient_capable: boolean;
  power_on_behavior: PowerOnBehavior | null;
  power_on_brightness_pct: number | null;
  power_on_kelvin: number | null;
  effect_speed: number | null;
  effect_color: string | null;
  gradient_style: GradientStyle | null;
  gradient_scale: number | null;
  gradient_offset: number | null;
  mired_min: number;
  mired_max: number;
}

export interface LightDevice extends LightFields {
  kind: "light";
  group: string;
}

export interface LightGroupDevice extends LightFields {
  kind: "light_group";
}

export interface StripSettings {
  effect_speed: number | null;
  effect_color: string | null;
  gradient_style: GradientStyle | null;
  gradient_scale: number | null;
  gradient_offset: number | null;
  power_on_behavior: PowerOnBehavior | null;
}

export interface MotionLightDevice {
  id: string;
  kind: "motion_light";
  name: string;
  online: boolean | null;
  mode: MotionMode;
  lit: boolean;
  effects: string[];
  lock_look: Look | null;
  motion_look: Look | null;
  shown: Look | null;
  gradient_capable: boolean;
  gradient_stops: number | null;
  mired_min: number;
  mired_max: number;
  strip: StripSettings;
}

export type MotionSensitivity = "low" | "medium" | "high" | "very_high" | "max";

export interface SensorDevice {
  id: string;
  kind: "sensor";
  name: string;
  online: boolean | null;
  occupancy: boolean | null;
  lux: number | null;
  temp_c: number | null;
  battery: number | null;
  occupancy_timeout: number | null;
  motion_sensitivity: MotionSensitivity | null;
  led_indication: boolean | null;
  motion_sensitivities: MotionSensitivity[];
}

export interface AcFields {
  mode: AcMode | null;
  target_c: number | null;
  fan: Fan | null;
  swing: Swing | null;
  quiet: boolean | null;
  sleep: boolean | null;
  powerful: boolean | null;
  econo: boolean | null;
  breeze: boolean | null;
  display: boolean | null;
  ion: boolean | null;
}

export interface AcTimer {
  at: string;
  minutes: number | null;
}

export interface AcDevice {
  id: string;
  kind: "ac";
  name: string;
  online: boolean;
  features: string[];
  /** Node-confirmed mirror; null for a field the node never reported. */
  state: AcFields;
  /** Casatron's full seeded desired state. */
  desired: AcFields;
  awaiting: boolean;
  last_active_mode: AcMode | null;
  temp_c: number | null;
  off_timer: AcTimer | null;
  on_timer: (AcTimer & { off_at: string | null }) | null;
  off_timer_presets_min: number[];
  extras_seen: boolean;
}

export interface RemoteDevice {
  id: string;
  kind: "remote";
  name: string;
  online: boolean | null;
  battery: number | null;
  buttons: string[];
}

export type FeedDevice = LightDevice | LightGroupDevice | MotionLightDevice | SensorDevice | AcDevice | RemoteDevice;

/** A raw Zigbee2MQTT action; seq rises and is wall-ms seeded. */
export interface RemoteEvent {
  seq: number;
  device: string;
  action: string;
  at: string;
}

export interface Feed {
  version: number;
  layout: unknown;
  devices: FeedDevice[];
  events: RemoteEvent[];
}

/** POST /api/bridge/units/{id}/command (spec 8.2). Every field optional. */
export interface AcBody {
  mode?: AcMode;
  power?: "on";
  target_c?: number;
  fan?: Fan;
  swing?: Swing;
  quiet?: boolean;
  sleep?: boolean;
  powerful?: boolean;
  econo?: boolean;
  breeze?: boolean;
  display?: boolean;
  ion?: boolean;
  clean_toggle?: boolean;
  off_timer_min?: number;
  on_timer_min?: number;
}

/** POST /api/lights/{group}/set, sent with header X-Casatron-Source: matter. */
export interface LightSetBody {
  lights?: string[];
  state?: "on" | "off";
  color?: { hex: string; name?: string } | { kelvin: number; name?: string };
  brightness_pct?: number;
  effect?: string;
  gradient?: string[];
  transition_s?: number;
  power_on_behavior?: PowerOnBehavior;
  power_on_brightness_pct?: number;
  power_on_kelvin?: number;
  identify?: true;
  identify_effect?: IdentifyEffect;
  effect_speed?: number;
  effect_color?: string;
  gradient_style?: GradientStyle;
  gradient_scale?: number;
  gradient_offset?: number;
}

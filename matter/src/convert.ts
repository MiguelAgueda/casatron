// Pure conversions between Matter units and Casatron units. No I/O, no matter.js
// imports: Matter enums are taken as their spec numbers or names, so these run
// (and are tested) without the stack.

const clamp = (v: number, lo: number, hi: number): number => Math.min(hi, Math.max(lo, v));

// -- level, colour temperature -------------------------------------------------

export const levelToPct = (level: number): number => Math.max(1, Math.round((level / 254) * 100));

export const pctToLevel = (pct: number): number => clamp(Math.round((pct * 254) / 100), 1, 254);

export const miredsToKelvin = (mireds: number): number => Math.round(1e6 / mireds);

export const kelvinToMireds = (kelvin: number, min: number, max: number): number =>
  clamp(Math.round(1e6 / kelvin), min, max);

// -- colour (formulas of orchestrator/src/casatron/color.py) -------------------

const round = (x: number): number => Math.floor(x + 0.5);

/** The display colour of a white (color.py `_kelvin_to_hex`, Tanner Helland's fit). */
export function kelvinToHex(kelvin: number): string {
  const t = clamp(kelvin, 1000, 40000) / 100;
  const r = t <= 66 ? 255 : 329.698727446 * (t - 60) ** -0.1332047592;
  const g = t <= 66 ? 99.4708025861 * Math.log(t) - 161.1195681661 : 288.1221695283 * (t - 60) ** -0.0755148492;
  const b = t >= 66 ? 255 : t <= 19 ? 0 : 138.5177312231 * Math.log(t - 10) - 305.0447927307;
  return "#" + [r, g, b].map((c) => clamp(round(c), 0, 255).toString(16).padStart(2, "0")).join("");
}

const byte = (v: number): number => clamp(Math.floor(v * 255 + 0.5), 0, 255);
const toHex = (r: number, g: number, b: number): string =>
  "#" + [r, g, b].map((c) => c.toString(16).padStart(2, "0")).join("");

function hsvToHex(hueDeg: number, sat: number): string {
  const h = (((hueDeg % 360) + 360) % 360) / 60;
  const i = Math.floor(h);
  const f = h - i;
  const p = 1 - sat;
  const q = 1 - sat * f;
  const t = 1 - sat * (1 - f);
  const [r, g, b] = [[1, t, p], [q, 1, p], [p, 1, t], [p, q, 1], [t, p, 1], [1, p, q]][i % 6] as [number, number, number];
  return toHex(byte(r), byte(g), byte(b));
}

/** Matter CurrentHue / CurrentSaturation, both 0..254, at full value. */
export const hsToHex = (hue254: number, sat254: number): string =>
  hsvToHex((hue254 / 254) * 360, clamp(sat254, 0, 254) / 254);

/** Matter EnhancedCurrentHue (0..65535 around the circle) with saturation 0..254. */
export const enhancedHsToHex = (hue65535: number, sat254: number): string =>
  hsvToHex((hue65535 / 65535) * 360, clamp(sat254, 0, 254) / 254);

const gamma = (c: number): number => (c <= 0.0031308 ? 12.92 * c : 1.055 * c ** (1 / 2.4) - 0.055);
const linear = (c: number): number => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);

/** Matter CurrentX / CurrentY (0..65279 = 0..0.996) at full brightness. */
export function xyToHex(x65536: number, y65536: number): string {
  const x = x65536 / 65536;
  const y = y65536 / 65536;
  if (y <= 0) return "#ffffff";
  const X = x / y;
  const Z = (1 - x - y) / y;
  const lin = [
    3.2406 * X - 1.5372 - 0.4986 * Z,
    -0.9689 * X + 1.8758 + 0.0415 * Z,
    0.0557 * X - 0.204 + 1.057 * Z,
  ].map((c) => Math.max(0, c));
  const m = Math.max(...lin);
  if (m <= 0) return "#ffffff";
  const [r, g, b] = lin.map((c) => byte(gamma(c / m))) as [number, number, number];
  return toHex(r, g, b);
}

function rgbOf(hex: string): [number, number, number] {
  if (!/^#[0-9a-fA-F]{6}$/.test(hex)) throw new Error(`expected #rrggbb, got ${hex}`);
  return [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255) as [number, number, number];
}

/** Hue and saturation on Matter's 0..254 scale (value is dropped). */
export function hexToHs(hex: string): { hue: number; saturation: number } {
  const [r, g, b] = rgbOf(hex);
  const max = Math.max(r, g, b);
  const d = max - Math.min(r, g, b);
  let h = 0;
  if (d > 0) {
    if (max === r) h = ((g - b) / d + 6) % 6;
    else if (max === g) h = (b - r) / d + 2;
    else h = (r - g) / d + 4;
  }
  const sat = max === 0 ? 0 : d / max;
  return { hue: clamp(Math.round((h / 6) * 254), 0, 254), saturation: clamp(Math.round(sat * 254), 0, 254) };
}

/** CIE xy on Matter's 0..65279 scale (the sRGB to XYZ inverse of xyToHex). */
export function hexToXy(hex: string): { x: number; y: number } {
  const [r, g, b] = rgbOf(hex).map(linear) as [number, number, number];
  const X = 0.4124 * r + 0.3576 * g + 0.1805 * b;
  const Y = 0.2126 * r + 0.7152 * g + 0.0722 * b;
  const Z = 0.0193 * r + 0.1192 * g + 0.9505 * b;
  const sum = X + Y + Z;
  const [x, y] = sum === 0 ? [0.3127, 0.329] : [X / sum, Y / sum]; // black: D65 white point
  return { x: clamp(Math.round(x * 65536), 0, 65279), y: clamp(Math.round(y * 65536), 0, 65279) };
}

// -- sensors ---------------------------------------------------------------------

export const luxToMeasured = (lux: number): number =>
  lux <= 0 ? 0 : Math.min(0xfffe, Math.round(10000 * Math.log10(lux)) + 1);

export const tempToMeasured = (c: number | null): number | null => (c == null ? null : Math.round(c * 100));

/** PowerSource BatPercentRemaining is in half percents. */
export const batteryToPercent = (pct: number): number => clamp(Math.round(pct * 2), 0, 200);

/** PowerSource BatChargeLevel: 0 Ok, 1 Warning, 2 Critical. */
export const batteryChargeLevel = (pct: number): 0 | 1 | 2 => (pct > 20 ? 0 : pct > 10 ? 1 : 2);

/** Motion sensitivity, in ModeSelect mode order (mode n is the n-th). */
export const MOTION_SENSITIVITIES = ["low", "medium", "high", "very_high", "max"] as const;

// -- AC fan, swing, mode, setpoint ----------------------------------------------

export type Fan = "auto" | "low" | "medium" | "high" | "turbo";
export type FanModeName = "Off" | "Low" | "Medium" | "High" | "On" | "Auto" | "Smart";
export type Swing = "off" | "vertical" | "horizontal" | "both";
export type AcMode = "off" | "auto" | "cool" | "heat" | "dry" | "fan_only";

export interface FanAttrs {
  fanMode: FanModeName;
  speedSetting: number | null;
  percentSetting: number | null;
}

const FAN_NAME: Record<Exclude<Fan, "auto" | "turbo">, FanModeName> = { low: "Low", medium: "Medium", high: "High" };
const FAN_STEPS = ["low", "medium", "high", "turbo"] as const;

/** speedMax 4 has turbo (25 per step); speedMax 3 has no turbo (33/66/100). */
export function fanToAttrs(fan: Fan, speedMax: 3 | 4): FanAttrs {
  if (fan === "auto") return { fanMode: "Auto", speedSetting: null, percentSetting: null };
  const speed = fan === "turbo" ? Math.min(4, speedMax) : FAN_STEPS.indexOf(fan) + 1;
  const percent = speedMax === 4 ? speed * 25 : Math.floor((speed * 100) / 3);
  return { fanMode: fan === "turbo" ? "High" : FAN_NAME[fan], speedSetting: speed, percentSetting: percent };
}

export function fanFromSpeed(n: number, speedMax: 3 | 4): Fan | null {
  if (n <= 0) return null;
  return FAN_STEPS[Math.min(n, speedMax) - 1] ?? null;
}

export function fanFromPercent(p: number, speedMax: 3 | 4): Fan | null {
  if (p <= 0) return null;
  const step = speedMax === 4 ? Math.ceil(p / 25) : p <= 33 ? 1 : p <= 66 ? 2 : 3;
  return FAN_STEPS[Math.min(step, speedMax) - 1] ?? null;
}

const FAN_MODE_NUMBER: FanModeName[] = ["Off", "Low", "Medium", "High", "On", "Auto", "Smart"];

/** Matter FanMode (name or enum number) to a Casatron fan; Off has no equivalent. */
export function fanFromFanMode(m: FanModeName | number): Fan | null {
  const name = typeof m === "number" ? FAN_MODE_NUMBER[m] : m;
  switch (name) {
    case "Low": return "low";
    case "Medium": return "medium";
    case "High":
    case "On": return "high";
    case "Auto":
    case "Smart": return "auto";
    default: return null;
  }
}

export interface Rock {
  rockUpDown: boolean;
  rockLeftRight: boolean;
}

export const swingToRock = (s: Swing): Rock => ({
  rockUpDown: s === "vertical" || s === "both",
  rockLeftRight: s === "horizontal" || s === "both",
});

export const rockToSwing = (r: Rock): Swing =>
  r.rockUpDown ? (r.rockLeftRight ? "both" : "vertical") : r.rockLeftRight ? "horizontal" : "off";

// Thermostat SystemMode numbers: Off 0, Auto 1, Cool 3, Heat 4, FanOnly 7, Dry 8.
const SYSTEM_MODES: [number, AcMode][] = [[0, "off"], [1, "auto"], [3, "cool"], [4, "heat"], [7, "fan_only"], [8, "dry"]];

export const systemModeToMode = (n: number): AcMode | null => SYSTEM_MODES.find(([v]) => v === n)?.[1] ?? null;

export const modeToSystemMode = (m: string): number | null => SYSTEM_MODES.find(([, v]) => v === m)?.[0] ?? null;

/** A setpoint in hundredths of a degree as whole degrees, 16..30. */
export const centiToWholeC = (v: number): number => clamp(Math.floor(v / 100 + 0.5), 16, 30);

// -- ModeSelect lists ------------------------------------------------------------

export interface ModeOption {
  label: string;
  mode: number;
}

function durationLabel(min: number): string {
  if (min < 60) return `${min} min`;
  const h = Math.floor(min / 60);
  const rest = min % 60;
  return rest === 0 ? `${h} h` : `${h} h ${rest} min`;
}

/** Mode 0 "Off", then one mode per 10 minutes up to 24 h (145 modes). */
export const timerModes = (): ModeOption[] =>
  Array.from({ length: 145 }, (_, n) => ({ label: n === 0 ? "Off" : durationLabel(n * 10), mode: n }));

export const minutesToTimerMode = (min: number): number => Math.round(min / 10);

export const timerModeToMinutes = (n: number): number => n * 10;

/** `count` modes, mode n standing for the value n*step. */
export const stepModes = (count: number, step: number, fmt: (value: number) => string): ModeOption[] =>
  Array.from({ length: count }, (_, n) => ({ label: fmt(n * step), mode: n }));

// -- stairs strip (spec 6.2) -----------------------------------------------------

export type StairsMode = "auto" | "on" | "off";

/** "Stairs motion" plug is on in auto; the "Stairs" light is on while locked on, or lit in auto. */
export const stairsAttrs = (mode: StairsMode, lit: boolean): { switchOn: boolean; lightOn: boolean } => ({
  switchOn: mode === "auto",
  lightOn: mode === "on" || (mode === "auto" && lit),
});

// -- Hue remote ------------------------------------------------------------------

export type SwitchKind = "press" | "hold" | "press_release" | "hold_release";

const BUTTONS: Record<string, 1 | 2 | 3 | 4> = { on: 1, up: 2, down: 3, off: 4 };

/** A raw Zigbee2MQTT action as a button (1 power, 2 brighter, 3 dimmer, 4 Hue) and kind. */
export function actionToSwitch(action: string): { button: 1 | 2 | 3 | 4; kind: SwitchKind } | null {
  const m = /^(on|up|down|off)_(press|hold|press_release|hold_release)$/.exec(action);
  if (m === null) return null;
  return { button: BUTTONS[m[1] as string] as 1 | 2 | 3 | 4, kind: m[2] as SwitchKind };
}

// The Hue remote (spec 6.4): a bridged node with its battery, and four Generic
// Switch children in the remote's physical order (power, brighter, dimmer, Hue),
// each named by a Switches TagList and a FixedLabel. In the flat layout each
// button is its own bridged node.
//
// Read-only: nothing a controller does here calls Casatron. Switch events come
// only from the feed's raw Zigbee2MQTT actions, through `SwitchEmitter`. The
// bridge drops events already seen or older than its start before they get here.
import { Endpoint, SwitchesTag } from "@matter/main";
import {
  BridgedDeviceBasicInformationServer,
  DescriptorServer,
  FixedLabelServer,
  PowerSourceServer,
  SwitchServer,
} from "@matter/main/behaviors";
import { GenericSwitchDevice } from "@matter/main/devices";
import { BridgedNodeEndpoint } from "@matter/main/endpoints";
import { actionToSwitch, batteryChargeLevel, batteryToPercent } from "../convert.ts";
import type { IntentRouter } from "../intents.ts";
import type { EndpointSpec } from "../layout.ts";
import type { RemoteDevice } from "../types.ts";
import { bridgedInfo } from "./common.ts";

// -- endpoint types ------------------------------------------------------------------

/** The remote itself: a bridged node with its battery; the buttons are its parts. */
export const RemoteDeviceType = BridgedNodeEndpoint.with(BridgedDeviceBasicInformationServer, PowerSourceServer.with("Battery"));
/** One button: momentary, with release, long press and multi-press. */
export const ButtonDevice = GenericSwitchDevice.with(
  DescriptorServer.with("TagList"),
  SwitchServer.with("MomentarySwitch", "MomentarySwitchRelease", "MomentarySwitchLongPress", "MomentarySwitchMultiPress"),
  FixedLabelServer,
);
const FlatButtonDevice = ButtonDevice.with(BridgedDeviceBasicInformationServer);

type RemoteEp = Endpoint<typeof RemoteDeviceType>;
type ButtonEp = Endpoint<typeof ButtonDevice>;
type FlatButtonEp = Endpoint<typeof FlatButtonDevice>;

// -- constants -----------------------------------------------------------------------

const POWER_SOURCE_ACTIVE = 1;
const BAT_REPLACEABILITY_UNSPECIFIED = 0;
/** The position a button is pressed to (0 is released). */
const PRESSED = 1;

/** Each button's Switches tag and name, by the layout's `field`. */
const BUTTONS = {
  power: { tag: SwitchesTag.Toggle, name: "Power" },
  brighter: { tag: SwitchesTag.Up, name: "Brighter" },
  dimmer: { tag: SwitchesTag.Down, name: "Dimmer" },
  hue: { tag: SwitchesTag.Custom, name: "Hue" },
} as const;

const batteryAttrs = (d: RemoteDevice) =>
  d.battery === null ? {} : { batPercentRemaining: batteryToPercent(d.battery), batChargeLevel: batteryChargeLevel(d.battery) };

// -- build ---------------------------------------------------------------------------------

function buildButton(spec: EndpointSpec, d: RemoteDevice, flat: boolean): Endpoint {
  const button = spec.field !== undefined && Object.hasOwn(BUTTONS, spec.field) ? BUTTONS[spec.field as keyof typeof BUTTONS] : undefined;
  if (button === undefined) throw new Error(`not a remote button: ${spec.id}`);
  return new Endpoint(flat ? FlatButtonDevice : ButtonDevice, {
    id: spec.id,
    descriptor: { tagList: [{ ...button.tag, label: button.name }] },
    ...(flat ? { bridgedDeviceBasicInformation: bridgedInfo(spec, d.online, false) } : {}),
    switch: { numberOfPositions: 2, currentPosition: 0, multiPressMax: 2 },
    fixedLabel: { labelList: [{ label: "Button", value: button.name }] },
  });
}

/** The endpoint for a remote spec: the remote with its buttons (composed), or
 *  one button on its own (flat layout). */
export function buildRemote(spec: EndpointSpec, d: RemoteDevice): Endpoint {
  if (spec.kind === "button") return buildButton(spec, d, true);
  return new Endpoint(RemoteDeviceType, {
    id: spec.id,
    bridgedDeviceBasicInformation: bridgedInfo(spec, d.online, true),
    powerSource: {
      status: POWER_SOURCE_ACTIVE,
      order: 0,
      description: "Battery",
      batReplaceability: BAT_REPLACEABILITY_UNSPECIFIED,
      batChargeLevel: 0,
      batReplacementNeeded: false,
      batPercentRemaining: null,
      ...batteryAttrs(d),
    },
    parts: spec.children.filter((c) => c.kind === "button").map((c) => buildButton(c, d, false)),
  });
}

// -- apply (feed → attributes; local set() only) ----------------------------------------------

/** Show a remote snapshot: reachable, name and battery. Local `set()` only. */
export async function applyRemote(ep: Endpoint, spec: EndpointSpec, d: RemoteDevice): Promise<void> {
  if (spec.kind === "button") {
    await (ep as FlatButtonEp).set({ bridgedDeviceBasicInformation: bridgedInfo(spec, d.online, false) });
    return;
  }
  await (ep as RemoteEp).set({ bridgedDeviceBasicInformation: bridgedInfo(spec, d.online, true), powerSource: batteryAttrs(d) });
}

// -- wire ---------------------------------------------------------------------------------------

/** The remote is read-only (spec 6.4): nothing a controller does on it calls
 *  Casatron, so no listener is added. Kept so every device kind wires alike. */
export function wireRemote(_ep: Endpoint, _spec: EndpointSpec, _router: IntentRouter): void {}

// -- events (feed → Matter Switch events) --------------------------------------------------------

/** Turns the remote's raw Zigbee2MQTT actions into Matter Switch events on its
 *  buttons (spec 6.4). `buttons` are in physical order: power, brighter, dimmer, Hue.
 *
 *  CurrentPosition is left at 0: matter.js derives events of its own (on its own
 *  timers) from a position change, so only the events are emitted. */
export class SwitchEmitter {
  #buttons: Endpoint[];
  #log: (msg: string) => void;
  /** Buttons (1-based) whose hold has been reported and not yet released. */
  #holding = new Set<number>();

  constructor(buttons: Endpoint[], log: (msg: string) => void = (msg) => console.warn(msg)) {
    this.#buttons = buttons;
    this.#log = log;
  }

  async onAction(action: string): Promise<void> {
    const sw = actionToSwitch(action);
    const ep = sw === null ? undefined : (this.#buttons[sw.button - 1] as ButtonEp | undefined);
    if (sw === null || ep === undefined) {
      this.#log(`remote: no Matter event for action ${JSON.stringify(action)}`);
      return;
    }
    const { button, kind } = sw;
    await ep.act((agent) => {
      const events = agent.switch.events;
      const ctx = agent.context;
      switch (kind) {
        case "press":
          this.#holding.delete(button);
          events.initialPress.emit({ newPosition: PRESSED }, ctx);
          break;
        case "hold":
          // Zigbee2MQTT repeats `hold` while the button is held; LongPress is once.
          if (this.#holding.has(button)) break;
          this.#holding.add(button);
          events.longPress.emit({ newPosition: PRESSED }, ctx);
          break;
        case "press_release":
          this.#holding.delete(button);
          events.shortRelease.emit({ previousPosition: PRESSED }, ctx);
          events.multiPressComplete.emit({ previousPosition: PRESSED, totalNumberOfPressesCounted: 1 }, ctx);
          break;
        case "hold_release":
          this.#holding.delete(button);
          events.longRelease.emit({ previousPosition: PRESSED }, ctx);
          break;
      }
    });
  }
}

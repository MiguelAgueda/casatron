// Matter servers specialised for the bridge. They change no behaviour; they only
// note what a controller's command carried that no attribute keeps: the
// TransitionTime of a level or colour command, whether a level command was a
// *WithOnOff variant, that a ColorLoopSet stopped the loop, and the effect id of
// Identify.TriggerEffect.
//
// Command notes belong to the command's transaction, which matter.js hands to
// every `$Changed` listener of that command as `context.transaction`. So a note
// reaches only the attribute changes its own command made: a command that
// changes nothing leaves nothing for a later change, and a command without a
// note (Step, Move, Off, ...) carries none (spec 9.1).
//
// CasatronFanControl is the exception that adds behaviour: matter.js leaves
// FanControl's Step command unimplemented (plan decision 4), so it is here.
import { ColorControlServer, FanControlServer, IdentifyServer, LevelControlServer } from "@matter/main/behaviors";
import { ColorControl, FanControl, type Identify, type LevelControl } from "@matter/main/clusters";
import { hasRemoteActor } from "@matter/main/protocol";
import { fanFromSpeed, fanToAttrs } from "./convert.ts";

interface CommandNote {
  transition?: number;
  withOnOff?: boolean;
  loopStopped?: boolean;
}

/** Per transaction (weakly held), per endpoint id. */
const notes = new WeakMap<object, Map<string, CommandNote>>();
const identifyEffects = new Map<string, number>();
/** Set while ColorControl follows the level (CoupleColorTempToLevel). */
let coupling = false;

const transactionOf = (context: unknown): object | undefined => {
  const tx = (context as { transaction?: unknown } | undefined)?.transaction;
  return typeof tx === "object" && tx !== null ? tx : undefined;
};

function note(context: unknown, endpointId: string, values: CommandNote): void {
  const tx = transactionOf(context);
  if (tx === undefined) return;
  let byEndpoint = notes.get(tx);
  if (byEndpoint === undefined) notes.set(tx, (byEndpoint = new Map()));
  byEndpoint.set(endpointId, { ...byEndpoint.get(endpointId), ...values });
}

const noteOf = (endpointId: string, context: unknown): CommandNote => {
  const tx = transactionOf(context);
  return (tx === undefined ? undefined : notes.get(tx)?.get(endpointId)) ?? {};
};

/** Note a command's TransitionTime (tenths of a second) in its transaction. */
export function noteTransition(context: unknown, endpointId: string, transitionTime: number | null | undefined): void {
  note(context, endpointId, { transition: typeof transitionTime === "number" ? transitionTime : undefined });
}

/** The TransitionTime of the command whose change a listener got `context` with. */
export function takeTransition(endpointId: string, context: unknown): number | undefined {
  return noteOf(endpointId, context).transition;
}

/** Whether the command whose change a listener got `context` with was a level *WithOnOff variant. */
export function takeWithOnOff(endpointId: string, context: unknown): boolean {
  return noteOf(endpointId, context).withOnOff === true;
}

/** Whether the command whose change a listener got `context` with stopped a colour loop. */
export function takeLoopStopped(endpointId: string, context: unknown): boolean {
  return noteOf(endpointId, context).loopStopped === true;
}

/** Note the effect id of a controller's Identify.TriggerEffect on `endpointId`. */
export function noteIdentifyEffect(endpointId: string, effectIdentifier: number): void {
  identifyEffects.set(endpointId, effectIdentifier);
}

/** The TriggerEffect effect id noted for `endpointId`, read once. */
export function takeIdentifyEffect(endpointId: string): number | undefined {
  const e = identifyEffects.get(endpointId);
  identifyEffects.delete(endpointId);
  return e;
}

/** LevelControl (OnOff + Lighting) that notes each command's TransitionTime and *WithOnOff. */
export class CasatronLevelControl extends LevelControlServer.with("OnOff", "Lighting") {
  override moveToLevelLogic(level: number, transitionTime: number | null, withOnOff: boolean, options?: LevelControl.Options) {
    noteTransition(this.context, this.endpoint.id, transitionTime);
    note(this.context, this.endpoint.id, { withOnOff });
    return super.moveToLevelLogic(level, transitionTime, withOnOff, options);
  }

  override moveLogic(moveMode: LevelControl.MoveMode, rate: number | null, withOnOff: boolean, options?: LevelControl.Options) {
    note(this.context, this.endpoint.id, { withOnOff });
    return super.moveLogic(moveMode, rate, withOnOff, options);
  }

  override stepLogic(
    stepMode: LevelControl.StepMode,
    stepSize: number,
    transitionTime: number | null,
    withOnOff: boolean,
    options?: LevelControl.Options,
  ) {
    noteTransition(this.context, this.endpoint.id, transitionTime);
    note(this.context, this.endpoint.id, { withOnOff });
    return super.stepLogic(stepMode, stepSize, transitionTime, withOnOff, options);
  }
}

/** ColorControl (hue/saturation, enhanced hue, XY, colour temperature, colour loop)
 *  that notes each MoveTo command's TransitionTime. */
export class CasatronColorControl extends ColorControlServer.with("HueSaturation", "EnhancedHue", "Xy", "ColorTemperature", "ColorLoop") {
  override moveToHueAndSaturationLogic(targetHue: number, targetSaturation: number, transitionTime: number) {
    noteTransition(this.context, this.endpoint.id, transitionTime);
    return super.moveToHueAndSaturationLogic(targetHue, targetSaturation, transitionTime);
  }

  override moveToEnhancedHueAndSaturationLogic(targetEnhancedHue: number, targetSaturation: number, transitionTime: number) {
    noteTransition(this.context, this.endpoint.id, transitionTime);
    return super.moveToEnhancedHueAndSaturationLogic(targetEnhancedHue, targetSaturation, transitionTime);
  }

  override moveToColorLogic(targetX: number, targetY: number, transitionTime: number) {
    noteTransition(this.context, this.endpoint.id, transitionTime);
    return super.moveToColorLogic(targetX, targetY, transitionTime);
  }

  override moveToColorTemperatureLogic(targetMireds: number, transitionTime: number) {
    // The level command's own transition stands for a colour temperature that follows the level.
    if (!coupling) noteTransition(this.context, this.endpoint.id, transitionTime);
    return super.moveToColorTemperatureLogic(targetMireds, transitionTime);
  }

  override moveToHueLogic(targetHue: number, direction: ColorControl.Direction, transitionTime: number, isEnhancedHue = false) {
    noteTransition(this.context, this.endpoint.id, transitionTime);
    return super.moveToHueLogic(targetHue, direction, transitionTime, isEnhancedHue);
  }

  override moveToSaturationLogic(targetSaturation: number, transitionTime: number) {
    noteTransition(this.context, this.endpoint.id, transitionTime);
    return super.moveToSaturationLogic(targetSaturation, transitionTime);
  }

  override syncColorTemperatureWithLevelLogic(level: number) {
    coupling = true;
    try {
      return super.syncColorTemperatureWithLevelLogic(level);
    } finally {
      coupling = false;
    }
  }

  /** On deactivate, matter.js puts the stored hue back in the same transaction;
   *  that is the loop ending, not a colour anyone chose. */
  override colorLoopSet(req: ColorControl.ColorLoopSetRequest) {
    if (req.updateFlags.updateAction && req.action === ColorControl.ColorLoopAction.Deactivate) {
      note(this.context, this.endpoint.id, { loopStopped: true });
    }
    return super.colorLoopSet(req);
  }
}

/** Identify that notes a controller's TriggerEffect, then emits `effectTriggered` as usual. */
export class CasatronIdentify extends IdentifyServer {
  override triggerEffect(req: Identify.TriggerEffectRequest) {
    if (!hasRemoteActor(this.context)) return super.triggerEffect(req);
    // `effectTriggered` is emitted synchronously; the note never outlives it.
    noteIdentifyEffect(this.endpoint.id, req.effectIdentifier);
    try {
      return super.triggerEffect(req);
    } finally {
      identifyEffects.delete(this.endpoint.id);
    }
  }
}

/** FanControl (MultiSpeed, Auto, Step, Rocking, Wind) with the Step command.
 *  Step moves SpeedSetting by one within 1..SpeedMax (wrapping when asked; from
 *  auto, which has no speed, it starts at 1) and sets FanMode and
 *  PercentSetting to match, since matter.js keeps none of them in sync (plan
 *  decision 5). LowestOff is ignored: the AC has no fan-off. The changes carry
 *  the invoke's context, so the AC's remote-actor listeners route them; they
 *  are emitted in attribute order (FanMode, PercentSetting, SpeedSetting), so
 *  in one coalescing window the speed is the fan value that wins. */
export class CasatronFanControl extends FanControlServer.with("MultiSpeed", "Auto", "Step", "Rocking", "Wind") {
  override step({ direction, wrap }: FanControl.StepRequest) {
    const max = this.state.speedMax >= 4 ? 4 : 3;
    const current = this.state.speedSetting;
    let next: number;
    if (current === null || current < 1) next = 1;
    else {
      next = current + (direction === FanControl.StepDirection.Increase ? 1 : -1);
      if (next > max) next = wrap === true ? 1 : max;
      if (next < 1) next = wrap === true ? max : 1;
    }
    const attrs = fanToAttrs(fanFromSpeed(next, max) ?? "low", max);
    this.state.fanMode = FanControl.FanMode[attrs.fanMode];
    this.state.percentSetting = attrs.percentSetting;
    this.state.speedSetting = attrs.speedSetting;
  }
}

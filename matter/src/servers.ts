// Matter servers specialised for the bridge. They change no behaviour; they only
// note, per endpoint, what a controller's command carried that no attribute
// keeps: the TransitionTime of a level or colour command, whether a level
// command was a *WithOnOff variant, and the effect id of Identify.TriggerEffect.
// The endpoint wiring (devices/*.ts) reads each note once, from the remote-actor
// path that the same command triggers (spec 9.1).
import { ColorControlServer, IdentifyServer, LevelControlServer } from "@matter/main/behaviors";
import type { ColorControl, Identify, LevelControl } from "@matter/main/clusters";
import { hasRemoteActor } from "@matter/main/protocol";

const transitions = new Map<string, number>();
const withOnOff = new Set<string>();
const identifyEffects = new Map<string, number>();

/** Note a command's TransitionTime (tenths of a second) for `endpointId`. Each
 *  command replaces the last note, so a null one clears it. */
export function noteTransition(endpointId: string, transitionTime: number | null | undefined): void {
  if (typeof transitionTime === "number") transitions.set(endpointId, transitionTime);
  else transitions.delete(endpointId);
}

/** The TransitionTime last noted for `endpointId`, read once. */
export function takeTransition(endpointId: string): number | undefined {
  const t = transitions.get(endpointId);
  transitions.delete(endpointId);
  return t;
}

/** Note whether the last level command on `endpointId` was a *WithOnOff variant. */
export function noteWithOnOff(endpointId: string, viaWithOnOff: boolean): void {
  if (viaWithOnOff) withOnOff.add(endpointId);
  else withOnOff.delete(endpointId);
}

/** Whether the last level command on `endpointId` was a *WithOnOff variant, read once. */
export function takeWithOnOff(endpointId: string): boolean {
  return withOnOff.delete(endpointId);
}

/** Note the effect id of a controller's Identify.TriggerEffect on `endpointId`. */
export function noteIdentifyEffect(endpointId: string, effectIdentifier: number): void {
  identifyEffects.set(endpointId, effectIdentifier);
}

/** The TriggerEffect effect id last noted for `endpointId`, read once. */
export function takeIdentifyEffect(endpointId: string): number | undefined {
  const e = identifyEffects.get(endpointId);
  identifyEffects.delete(endpointId);
  return e;
}

/** LevelControl (OnOff + Lighting) that notes each command's TransitionTime and *WithOnOff. */
export class CasatronLevelControl extends LevelControlServer.with("OnOff", "Lighting") {
  override moveToLevelLogic(level: number, transitionTime: number | null, withOnOff: boolean, options?: LevelControl.Options) {
    noteTransition(this.endpoint.id, transitionTime);
    noteWithOnOff(this.endpoint.id, withOnOff);
    return super.moveToLevelLogic(level, transitionTime, withOnOff, options);
  }

  override moveLogic(moveMode: LevelControl.MoveMode, rate: number | null, withOnOff: boolean, options?: LevelControl.Options) {
    noteWithOnOff(this.endpoint.id, withOnOff);
    return super.moveLogic(moveMode, rate, withOnOff, options);
  }

  override stepLogic(
    stepMode: LevelControl.StepMode,
    stepSize: number,
    transitionTime: number | null,
    withOnOff: boolean,
    options?: LevelControl.Options,
  ) {
    noteTransition(this.endpoint.id, transitionTime);
    noteWithOnOff(this.endpoint.id, withOnOff);
    return super.stepLogic(stepMode, stepSize, transitionTime, withOnOff, options);
  }
}

/** ColorControl (hue/saturation, enhanced hue, XY, colour temperature, colour loop)
 *  that notes each MoveTo command's TransitionTime. */
export class CasatronColorControl extends ColorControlServer.with("HueSaturation", "EnhancedHue", "Xy", "ColorTemperature", "ColorLoop") {
  override moveToHueAndSaturationLogic(targetHue: number, targetSaturation: number, transitionTime: number) {
    noteTransition(this.endpoint.id, transitionTime);
    return super.moveToHueAndSaturationLogic(targetHue, targetSaturation, transitionTime);
  }

  override moveToEnhancedHueAndSaturationLogic(targetEnhancedHue: number, targetSaturation: number, transitionTime: number) {
    noteTransition(this.endpoint.id, transitionTime);
    return super.moveToEnhancedHueAndSaturationLogic(targetEnhancedHue, targetSaturation, transitionTime);
  }

  override moveToColorLogic(targetX: number, targetY: number, transitionTime: number) {
    noteTransition(this.endpoint.id, transitionTime);
    return super.moveToColorLogic(targetX, targetY, transitionTime);
  }

  override moveToColorTemperatureLogic(targetMireds: number, transitionTime: number) {
    noteTransition(this.endpoint.id, transitionTime);
    return super.moveToColorTemperatureLogic(targetMireds, transitionTime);
  }

  override moveToHueLogic(targetHue: number, direction: ColorControl.Direction, transitionTime: number, isEnhancedHue = false) {
    noteTransition(this.endpoint.id, transitionTime);
    return super.moveToHueLogic(targetHue, direction, transitionTime, isEnhancedHue);
  }

  override moveToSaturationLogic(targetSaturation: number, transitionTime: number) {
    noteTransition(this.endpoint.id, transitionTime);
    return super.moveToSaturationLogic(targetSaturation, transitionTime);
  }
}

/** Identify that notes a controller's TriggerEffect, then emits `effectTriggered` as usual. */
export class CasatronIdentify extends IdentifyServer {
  override triggerEffect(req: Identify.TriggerEffectRequest) {
    if (hasRemoteActor(this.context)) noteIdentifyEffect(this.endpoint.id, req.effectIdentifier);
    return super.triggerEffect(req);
  }
}

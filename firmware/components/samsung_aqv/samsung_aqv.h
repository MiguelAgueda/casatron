#pragma once

#include "esphome/components/climate_ir/climate_ir.h"

#include "samsung_aqv_frame.h"

namespace esphome::samsung_aqv {

/* climate_ir subclass that encodes the Samsung AQV frame itself (see
 * samsung_aqv_frame.h for why heatpumpir was dropped).
 *
 * Behaviour that differs from heatpumpir, on purpose:
 *  - OFF frames carry the last active mode, never a hardcoded HEAT.
 *  - Frame shape is a pure function of the frame's own content, with no
 *    memory of what was sent before: OFF and anything carrying a timer go
 *    as the 21-byte extended frame, everything else (including power ON)
 *    as the 14-byte short frame. That is exactly what the OEM remote was
 *    captured doing on 2026-09-02, and it means a node reboot can never
 *    change what the next frame looks like.
 *  - set_off_timer_minutes() arms a one-shot off timer that rides on the
 *    next transmitted frame. 0 explicitly clears any timer the AC holds.
 *  - set_on_timer_minutes() + set_wake_mode() on an OFF frame arm the AC's
 *    on timer, so it starts itself later with no IR (the "wake plan").
 *  - Fan "turbo" is an ESPHome custom fan mode (fan code 7), published on
 *    the fan_mode state topic as `turbo`.
 *  - set_extras() holds the remote's on/off functions for every later frame;
 *    after every transmit the node publishes them, retained, on
 *    <device>/climate/ac/extras/state.
 */
class SamsungAQVClimate : public climate_ir::ClimateIR {
 public:
  SamsungAQVClimate()
      : climate_ir::ClimateIR(SAMSUNG_AQV_MIN_TEMP_C, SAMSUNG_AQV_MAX_TEMP_C, 1.0f, true, true,
                              {climate::CLIMATE_FAN_AUTO, climate::CLIMATE_FAN_LOW, climate::CLIMATE_FAN_MEDIUM,
                               climate::CLIMATE_FAN_HIGH},
                              {climate::CLIMATE_SWING_OFF, climate::CLIMATE_SWING_VERTICAL,
                               climate::CLIMATE_SWING_HORIZONTAL, climate::CLIMATE_SWING_BOTH}) {}

  void setup() override;
  void dump_config() override;

  /* Minutes from now until the AC turns itself off; 0 clears. Consumed by
   * the next transmit_state(), so call it right before ClimateCall::perform(). */
  void set_off_timer_minutes(uint16_t minutes) {
    this->off_timer_min_ = minutes;
    this->off_timer_pending_ = true;
  }
  /* Same, for the AC's on timer (turn on N minutes from now). Only an OFF
   * frame can carry it: the AC holds an on timer only while it is off. Sent
   * together with an off timer, both count from now (a "wake plan"). */
  void set_on_timer_minutes(uint16_t minutes) {
    this->on_timer_min_ = minutes;
    this->off_timer_pending_ = true;  // shares the "send extended, one-shot" flag
  }
  /* The mode an OFF frame carries, i.e. the mode the AC starts in when its
   * on timer fires. One-shot like the timers; ignored on a power-on frame,
   * whose own mode is the one that counts. */
  void set_wake_mode(climate::ClimateMode mode) {
    this->wake_mode_ = mode;
    this->wake_mode_pending_ = true;
  }

  /* The remote's on/off functions, kept in memory (all false after boot)
   * and sent on this and every later frame. powerful, breeze and econo
   * share one field on the wire, so if more than one is true the first of
   * powerful > breeze > econo wins (Casatron never sends more than one). */
  void set_extras(bool quiet, bool sleep, bool powerful, bool econo, bool breeze, bool display, bool ion);
  /* One-shot: the clean bits ride on the next transmit_state() only. The
   * unit treats them as a toggle, so they are never kept or echoed. */
  void trigger_clean_toggle() { this->clean_toggle_pending_ = true; }

  /* True while the AC is counting down an off timer that this node armed.
   * The AC will shut itself down when it elapses, so the dead-man's switch
   * must not transmit a redundant OFF (and chime) in the meantime. */
  bool off_timer_active() const { return this->off_timer_active_; }
  /* True while the AC is waiting on an on timer this node armed. */
  bool on_timer_active() const { return this->on_timer_active_; }

  /* IR self-check, receiver side. Every burst the node's receiver captures
   * (its own LED reflected off the AC, or the OEM remote) is decoded and
   * published to <device>/ir/rx as JSON, so the orchestrator's log holds
   * proof of what actually left the LED and what the remote was used for.
   * Never changes climate state; returns false so other listeners still run. */
  bool on_receive(remote_base::RemoteReceiveData data) override;

 protected:
  /* ClimateIR::control() copies only the enum fan mode, so a custom one
   * ("turbo") would be dropped and could never be left again. */
  void control(const climate::ClimateCall &call) override;
  void transmit_state() override;
  void send_frame_(const uint8_t *frame, size_t len);
  /* Publish {"bytes":..,"len":..[,extra]} on <device>/ir/<kind>. No-op without MQTT. */
  void publish_ir_(const char *kind, const uint8_t *frame, size_t len, const char *extra);
  /* Publish the extras JSON, retained, on <device>/climate/ac/extras/state. */
  void publish_extras_();
  /* Mirror an off timer the AC is now counting down: flip to OFF when it ends. */
  void arm_off_mirror_(uint16_t minutes);

  samsung_aqv_mode_t last_active_mode_{SAMSUNG_AQV_MODE_COOL};
  bool off_timer_pending_{false};
  bool off_timer_active_{false};
  bool on_timer_active_{false};
  bool wake_mode_pending_{false};
  climate::ClimateMode wake_mode_{climate::CLIMATE_MODE_COOL};
  uint16_t off_timer_min_{0};
  uint16_t on_timer_min_{0};
  bool quiet_{false};
  bool sleep_{false};
  bool display_{false};
  bool ion_{false};
  samsung_aqv_fan_special_t fan_special_{SAMSUNG_AQV_FAN_SPECIAL_OFF};
  bool clean_toggle_pending_{false};
};

}  // namespace esphome::samsung_aqv

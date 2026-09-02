#include "samsung_aqv.h"

#include <cmath>
#include <cstdio>

#include "esphome/core/log.h"

namespace esphome::samsung_aqv {

static const char *const TAG = "samsung_aqv.climate";

static samsung_aqv_fan_t fan_code(climate::ClimateFanMode fan) {
  switch (fan) {
    case climate::CLIMATE_FAN_LOW:
      return SAMSUNG_AQV_FAN_LOW;
    case climate::CLIMATE_FAN_MEDIUM:
      return SAMSUNG_AQV_FAN_MED;
    case climate::CLIMATE_FAN_HIGH:
      return SAMSUNG_AQV_FAN_HIGH;
    default:
      return SAMSUNG_AQV_FAN_AUTO;
  }
}

static samsung_aqv_swing_t swing_code(climate::ClimateSwingMode swing) {
  switch (swing) {
    case climate::CLIMATE_SWING_VERTICAL:
      return SAMSUNG_AQV_SWING_V;
    case climate::CLIMATE_SWING_HORIZONTAL:
      return SAMSUNG_AQV_SWING_H;
    case climate::CLIMATE_SWING_BOTH:
      return SAMSUNG_AQV_SWING_BOTH;
    default:
      return SAMSUNG_AQV_SWING_OFF;
  }
}

/* Returns false for OFF (and anything unknown), which leaves the caller's
 * last active mode untouched. */
static bool mode_code(climate::ClimateMode mode, samsung_aqv_mode_t *out) {
  switch (mode) {
    case climate::CLIMATE_MODE_COOL:
      *out = SAMSUNG_AQV_MODE_COOL;
      return true;
    case climate::CLIMATE_MODE_HEAT:
      *out = SAMSUNG_AQV_MODE_HEAT;
      return true;
    case climate::CLIMATE_MODE_DRY:
      *out = SAMSUNG_AQV_MODE_DRY;
      return true;
    case climate::CLIMATE_MODE_FAN_ONLY:
      *out = SAMSUNG_AQV_MODE_FAN;
      return true;
    case climate::CLIMATE_MODE_HEAT_COOL:
    case climate::CLIMATE_MODE_AUTO:
      *out = SAMSUNG_AQV_MODE_AUTO;
      return true;
    default:
      return false;
  }
}

void SamsungAQVClimate::setup() {
  climate_ir::ClimateIR::setup();  // restores mode/target/fan/swing from flash
  // Seed the mode that an OFF frame will carry from the restored state, so a
  // reboot mid-HEAT-season followed by an OFF does not tell the AC "cool".
  samsung_aqv_mode_t restored;
  if (this->mode != climate::CLIMATE_MODE_OFF && mode_code(this->mode, &restored)) {
    this->last_active_mode_ = restored;
  }
}

void SamsungAQVClimate::dump_config() {
  climate_ir::ClimateIR::dump_config();
  ESP_LOGCONFIG(TAG, "  Protocol: Samsung AQV (in-tree encoder, samsung_aqv_frame.h)");
}

void SamsungAQVClimate::transmit_state() {
  samsung_aqv_state_t st{};
  st.power = this->mode != climate::CLIMATE_MODE_OFF;
  samsung_aqv_mode_t requested;
  if (st.power && mode_code(this->mode, &requested)) {
    this->last_active_mode_ = requested;
  }
  st.mode = this->last_active_mode_;

  float target = this->target_temperature;
  if (std::isnan(target)) target = 24.0f;
  if (target < this->minimum_temperature_) target = this->minimum_temperature_;
  if (target > this->maximum_temperature_) target = this->maximum_temperature_;
  st.temp_c = (uint8_t) std::lround(target);

  st.fan = fan_code(this->fan_mode.value_or(climate::CLIMATE_FAN_AUTO));
  st.swing = swing_code(this->swing_mode);

  // Stateless: extended iff this frame is an OFF or carries a timer. An
  // extended frame with zero timer fields is the AC's "cancel timer" shape,
  // so it must never be sent for an ordinary settings change.
  const bool extended = !st.power || this->off_timer_pending_;

  uint8_t frame[SAMSUNG_AQV_EXT_LEN];
  size_t len;
  if (extended) {
    samsung_aqv_timers_t tm{};
    tm.off_min = this->off_timer_pending_ ? this->off_timer_min_ : 0;
    tm.on_min = this->off_timer_pending_ ? this->on_timer_min_ : 0;
    len = samsung_aqv_encode_extended(&st, &tm, frame);
  } else {
    len = samsung_aqv_encode_short(&st, frame);
  }

  char hex[SAMSUNG_AQV_EXT_LEN * 3 + 1];
  for (size_t i = 0; i < len; i++) {
    std::snprintf(hex + i * 3, 4, "%02X ", frame[i]);
  }
  hex[len ? len * 3 - 1 : 0] = '\0';  // drop the trailing space
  ESP_LOGI(TAG, "TX %s power=%d mode=%d temp=%dC fan=%d swing=%d off_timer=%umin on_timer=%umin: %s",
           extended ? "extended" : "short", (int) st.power, (int) st.mode, (int) st.temp_c, (int) st.fan,
           (int) st.swing, extended ? (unsigned) (this->off_timer_pending_ ? this->off_timer_min_ : 0) : 0u,
           extended ? (unsigned) (this->off_timer_pending_ ? this->on_timer_min_ : 0) : 0u, hex);

  this->send_frame_(frame, len);

  // Mirror the AC's own countdown locally so the climate entity (and every
  // state topic, the orchestrator's last-mode record, and the dead-man's
  // switch) flips to OFF when the AC shuts itself down. IR is one-way; this
  // is the only way the rest of the system learns the unit went off.
  if (extended && this->off_timer_pending_) {
    this->cancel_timeout("off_timer");
    this->off_timer_active_ = false;
    uint16_t armed = this->off_timer_min_;
    if (armed > SAMSUNG_AQV_MAX_TIMER_MIN) armed = SAMSUNG_AQV_MAX_TIMER_MIN;
    armed = (uint16_t) ((armed / 10) * 10);  // the AC floors to 10-minute steps
    if (armed > 0 && st.power) {
      this->off_timer_active_ = true;
      ESP_LOGI(TAG, "off timer armed for %u min: dead-man's switch suppressed until it elapses", (unsigned) armed);
      this->set_timeout("off_timer", (uint32_t) armed * 60000UL, [this]() {
        ESP_LOGI(TAG, "off timer elapsed: marking climate OFF (no IR sent)");
        this->off_timer_active_ = false;
        this->mode = climate::CLIMATE_MODE_OFF;
        this->publish_state();
      });
    }
  } else if (!st.power) {
    this->cancel_timeout("off_timer");  // an explicit OFF makes any countdown moot
    this->off_timer_active_ = false;
  }

  this->off_timer_pending_ = false;
  this->off_timer_min_ = 0;
  this->on_timer_min_ = 0;
}

void SamsungAQVClimate::send_frame_(const uint8_t *frame, size_t len) {
  auto call = this->transmitter_->transmit();
  auto *data = call.get_data();
  data->set_carrier_frequency(SAMSUNG_AQV_CARRIER_HZ);
  data->reserve(len * 16 + (len / SAMSUNG_AQV_SECTION_LEN) * 4);

  for (size_t sec = 0; sec < len; sec += SAMSUNG_AQV_SECTION_LEN) {
    data->mark(SAMSUNG_AQV_SECTION_MARK_US);
    data->space(SAMSUNG_AQV_SECTION_SPACE_US);
    for (size_t i = sec; i < sec + SAMSUNG_AQV_SECTION_LEN; i++) {
      uint8_t byte = frame[i];
      for (int bit = 0; bit < 8; bit++) {  // LSB first
        data->mark(SAMSUNG_AQV_BIT_MARK_US);
        data->space((byte & 0x01) ? SAMSUNG_AQV_ONE_SPACE_US : SAMSUNG_AQV_ZERO_SPACE_US);
        byte >>= 1;
      }
    }
    data->mark(SAMSUNG_AQV_BIT_MARK_US);
    if (sec + SAMSUNG_AQV_SECTION_LEN < len) {
      data->space(SAMSUNG_AQV_SECTION_GAP_US);
    }
  }
  call.perform();
}

}  // namespace esphome::samsung_aqv

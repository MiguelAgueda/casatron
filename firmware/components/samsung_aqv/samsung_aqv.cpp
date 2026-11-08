#include "samsung_aqv.h"

#include <cmath>
#include <cstdio>
#include <cstring>

#include "esphome/core/application.h"
#include "esphome/core/log.h"
#ifdef USE_MQTT
#include "esphome/components/mqtt/mqtt_client.h"
#endif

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

/* "02 92 0F ..." into `hex` (needs len*3 bytes, at least 1). */
static void frame_hex(const uint8_t *frame, size_t len, char *hex) {
  for (size_t i = 0; i < len; i++) {
    std::snprintf(hex + i * 3, 4, "%02X ", frame[i]);
  }
  hex[len ? len * 3 - 1 : 0] = '\0';  // drop the trailing space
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

/* The climate mode the AC will be in after starting in `m`. */
static climate::ClimateMode climate_mode_of(samsung_aqv_mode_t m) {
  switch (m) {
    case SAMSUNG_AQV_MODE_HEAT:
      return climate::CLIMATE_MODE_HEAT;
    case SAMSUNG_AQV_MODE_DRY:
      return climate::CLIMATE_MODE_DRY;
    case SAMSUNG_AQV_MODE_FAN:
      return climate::CLIMATE_MODE_FAN_ONLY;
    case SAMSUNG_AQV_MODE_AUTO:
      return climate::CLIMATE_MODE_HEAT_COOL;
    default:
      return climate::CLIMATE_MODE_COOL;
  }
}

static uint16_t timer_floor(uint16_t minutes) {
  if (minutes > SAMSUNG_AQV_MAX_TIMER_MIN) minutes = SAMSUNG_AQV_MAX_TIMER_MIN;
  return (uint16_t) ((minutes / 10) * 10);  // the AC floors to 10-minute steps
}

void SamsungAQVClimate::arm_off_mirror_(uint16_t minutes) {
  this->off_timer_active_ = true;
  ESP_LOGI(TAG, "off timer armed for %u min: dead-man's switch suppressed until it elapses", (unsigned) minutes);
  this->set_timeout("off_timer", (uint32_t) minutes * 60000UL, [this]() {
    ESP_LOGI(TAG, "off timer elapsed: marking climate OFF (no IR sent)");
    this->off_timer_active_ = false;
    this->mode = climate::CLIMATE_MODE_OFF;
    this->publish_state();
  });
}

void SamsungAQVClimate::transmit_state() {
  samsung_aqv_state_t st{};
  st.power = this->mode != climate::CLIMATE_MODE_OFF;
  samsung_aqv_mode_t requested;
  if (st.power && mode_code(this->mode, &requested)) {
    this->last_active_mode_ = requested;
  } else if (!st.power && this->wake_mode_pending_ && mode_code(this->wake_mode_, &requested)) {
    // An OFF frame's mode byte is the mode the AC starts in on its on timer.
    this->last_active_mode_ = requested;
  }
  this->wake_mode_pending_ = false;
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
  frame_hex(frame, len, hex);
  ESP_LOGI(TAG, "TX %s power=%d mode=%d temp=%dC fan=%d swing=%d off_timer=%umin on_timer=%umin: %s",
           extended ? "extended" : "short", (int) st.power, (int) st.mode, (int) st.temp_c, (int) st.fan,
           (int) st.swing, extended ? (unsigned) (this->off_timer_pending_ ? this->off_timer_min_ : 0) : 0u,
           extended ? (unsigned) (this->off_timer_pending_ ? this->on_timer_min_ : 0) : 0u, hex);

  this->send_frame_(frame, len);
  this->publish_ir_("tx", frame, len, nullptr);

  // Mirror the AC's own countdowns locally so the climate entity (and every
  // state topic, the orchestrator's last-mode record, and the dead-man's
  // switch) follows the AC when it starts or stops itself. IR is one-way;
  // this is the only way the rest of the system learns what the unit did.
  // Every frame is either extended (it replaces the AC's timers) or a short
  // power-on (the unit is running, so no on timer is left to fire), so any
  // frame ends a pending on-timer mirror before a new one is armed.
  this->cancel_timeout("on_timer");
  this->on_timer_active_ = false;
  if (extended && this->off_timer_pending_) {
    this->cancel_timeout("off_timer");
    this->off_timer_active_ = false;
    uint16_t off = timer_floor(this->off_timer_min_);
    uint16_t on = timer_floor(this->on_timer_min_);
    if (st.power && off > 0) {
      this->arm_off_mirror_(off);
    } else if (!st.power && on > 0) {
      climate::ClimateMode start = climate_mode_of(st.mode);
      uint16_t off_after = off > on ? (uint16_t) (off - on) : 0;
      this->on_timer_active_ = true;
      ESP_LOGI(TAG, "on timer armed for %u min, then off %u min later", (unsigned) on, (unsigned) off_after);
      this->set_timeout("on_timer", (uint32_t) on * 60000UL, [this, start, off_after]() {
        ESP_LOGI(TAG, "on timer elapsed: marking climate on (no IR sent)");
        this->on_timer_active_ = false;
        this->mode = start;
        this->publish_state();
        if (off_after > 0) this->arm_off_mirror_(off_after);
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
  int32_t durations[SAMSUNG_AQV_MAX_DURATIONS];
  size_t n = samsung_aqv_durations(frame, len, durations, SAMSUNG_AQV_MAX_DURATIONS);
  auto call = this->transmitter_->transmit();
  auto *data = call.get_data();
  data->set_carrier_frequency(SAMSUNG_AQV_CARRIER_HZ);
  data->reserve(n);
  for (size_t i = 0; i < n; i++) {
    if (durations[i] > 0) {
      data->mark((uint32_t) durations[i]);
    } else {
      data->space((uint32_t) -durations[i]);
    }
  }
  call.perform();
}

bool SamsungAQVClimate::on_receive(remote_base::RemoteReceiveData data) {
  const auto &raw = data.get_raw_data();
  // Anything shorter than one section (115 edges) is noise: the TSOP twitching
  // on ambient light, or the tail of a burst the receiver split. Not worth a
  // publish.
  if (raw.size() < SAMSUNG_AQV_MIN_RX_EDGES) return false;
  uint8_t frame[SAMSUNG_AQV_EXT_LEN];
  int checksum_ok = 0;
  size_t len = samsung_aqv_decode(raw.data(), raw.size(), frame, &checksum_ok);
  char extra[48];
  std::snprintf(extra, sizeof extra, ",\"ok\":%s,\"edges\":%u", checksum_ok ? "true" : "false",
                (unsigned) raw.size());
  char hex[SAMSUNG_AQV_EXT_LEN * 3 + 1];
  frame_hex(frame, len, hex);
  ESP_LOGI(TAG, "RX %u edges -> %u bytes checksum %s: %s", (unsigned) raw.size(), (unsigned) len,
           checksum_ok ? "ok" : "BAD", hex);
  this->publish_ir_("rx", frame, len, extra);
  return false;
}

void SamsungAQVClimate::publish_ir_(const char *kind, const uint8_t *frame, size_t len, const char *extra) {
#ifdef USE_MQTT
  if (mqtt::global_mqtt_client == nullptr) return;
  char hex[SAMSUNG_AQV_EXT_LEN * 3 + 1];
  frame_hex(frame, len, hex);
  char payload[128];
  std::snprintf(payload, sizeof payload, "{\"bytes\":\"%s\",\"len\":%u%s}", hex, (unsigned) len,
                extra ? extra : "");
  std::string topic = std::string(App.get_name().c_str()) + "/ir/" + kind;
  // (topic, payload, payload_length, qos): the (topic, const char*, int)
  // call would silently pick this overload with qos as the length.
  mqtt::global_mqtt_client->publish(topic, payload, std::strlen(payload), 1);
#else
  (void) kind; (void) frame; (void) len; (void) extra;
#endif
}

}  // namespace esphome::samsung_aqv

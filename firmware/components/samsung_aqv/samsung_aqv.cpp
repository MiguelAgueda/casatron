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
  // Before the base setup, so a restored "turbo" finds its custom fan mode.
  this->set_supported_custom_fan_modes({"turbo"});
  climate_ir::ClimateIR::setup();  // restores mode/target/fan/swing from flash
  // Seed the mode that an OFF frame will carry from the restored state, so a
  // reboot mid-HEAT-season followed by an OFF does not tell the AC "cool".
  samsung_aqv_mode_t restored;
  if (this->mode != climate::CLIMATE_MODE_OFF && mode_code(this->mode, &restored)) {
    this->last_active_mode_ = restored;
  }
}

void SamsungAQVClimate::control(const climate::ClimateCall &call) {
  // set_*_fan_mode_() keep the enum and the custom mode mutually exclusive;
  // the base then copies the same enum again (a no-op) and transmits.
  if (call.has_custom_fan_mode()) {
    this->set_custom_fan_mode_(call.get_custom_fan_mode());
  } else if (call.get_fan_mode().has_value()) {
    this->set_fan_mode_(*call.get_fan_mode());
  }
  climate_ir::ClimateIR::control(call);
}

void SamsungAQVClimate::set_extras(bool quiet, bool sleep, bool powerful, bool econo, bool breeze, bool display,
                                   bool ion) {
  this->quiet_ = quiet;
  this->sleep_ = sleep;
  this->display_ = display;
  this->ion_ = ion;
  if (powerful) {
    this->fan_special_ = SAMSUNG_AQV_FAN_SPECIAL_POWERFUL;
  } else if (breeze) {
    this->fan_special_ = SAMSUNG_AQV_FAN_SPECIAL_BREEZE;
  } else if (econo) {
    this->fan_special_ = SAMSUNG_AQV_FAN_SPECIAL_ECONO;
  } else {
    this->fan_special_ = SAMSUNG_AQV_FAN_SPECIAL_OFF;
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

  if (this->has_custom_fan_mode() && this->get_custom_fan_mode() == "turbo") {
    st.fan = SAMSUNG_AQV_FAN_TURBO;
  } else {
    st.fan = fan_code(this->fan_mode.value_or(climate::CLIMATE_FAN_AUTO));
  }
  st.swing = swing_code(this->swing_mode);
  st.quiet = this->quiet_;
  st.sleep = this->sleep_;
  st.display = this->display_;
  st.ion = this->ion_;
  st.fan_special = this->fan_special_;
  st.clean_toggle = this->clean_toggle_pending_;
  this->clean_toggle_pending_ = false;  // one-shot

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
  ESP_LOGI(TAG,
           "TX %s power=%d mode=%d temp=%dC fan=%d swing=%d quiet=%d sleep=%d special=%d display=%d ion=%d "
           "clean=%d off_timer=%umin on_timer=%umin: %s",
           extended ? "extended" : "short", (int) st.power, (int) st.mode, (int) st.temp_c, (int) st.fan,
           (int) st.swing, (int) st.quiet, (int) st.sleep, (int) st.fan_special, (int) st.display, (int) st.ion,
           (int) st.clean_toggle, extended ? (unsigned) (this->off_timer_pending_ ? this->off_timer_min_ : 0) : 0u,
           extended ? (unsigned) (this->off_timer_pending_ ? this->on_timer_min_ : 0) : 0u, hex);

  this->send_frame_(frame, len);
  this->publish_ir_("tx", frame, len, nullptr);
  this->publish_extras_();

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

void SamsungAQVClimate::publish_extras_() {
#ifdef USE_MQTT
  if (mqtt::global_mqtt_client == nullptr) return;
  auto json_bool = [](bool b) { return b ? "true" : "false"; };
  // What the frame just sent carries (fan special after precedence), so
  // Casatron's verifier confirms exactly what left the LED. clean_toggle is
  // a one-shot and is deliberately absent.
  char payload[160];
  std::snprintf(payload, sizeof payload,
                "{\"quiet\":%s,\"sleep\":%s,\"powerful\":%s,\"econo\":%s,\"breeze\":%s,\"display\":%s,"
                "\"ion\":%s}",
                json_bool(this->quiet_), json_bool(this->sleep_),
                json_bool(this->fan_special_ == SAMSUNG_AQV_FAN_SPECIAL_POWERFUL),
                json_bool(this->fan_special_ == SAMSUNG_AQV_FAN_SPECIAL_ECONO),
                json_bool(this->fan_special_ == SAMSUNG_AQV_FAN_SPECIAL_BREEZE), json_bool(this->display_),
                json_bool(this->ion_));
  // Object id `ac` comes from `name: "AC"` in packages/casita.yaml, the same
  // id as the climate/ac/set command topic there.
  std::string topic = std::string(App.get_name().c_str()) + "/climate/ac/extras/state";
  mqtt::global_mqtt_client->publish(topic, payload, std::strlen(payload), 1, true);  // retained
#endif
}

}  // namespace esphome::samsung_aqv

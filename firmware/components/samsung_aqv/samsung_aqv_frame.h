/* Samsung "AQV"-family wall AC IR frame encoder.
 *
 * Pure encoder: bytes in, bytes out, no ESPHome or Arduino dependencies, and
 * written as C so the host test (firmware/tests/test_samsung_aqv_frame.c)
 * compiles with a plain C compiler. The ESPHome component includes this
 * header and only adds the mark/space emission.
 *
 * Layout and checksum follow IRremoteESP8266's ir_Samsung (SamsungProtocol
 * union), which is built from real remote captures. Two frame shapes:
 *
 *   short    = header section + data section                      (14 bytes)
 *   extended = header section + timer section + data section      (21 bytes)
 *
 * A real remote sends the short frame for ordinary changes and the extended
 * frame when power changes or a timer is set, so this encoder does the same.
 *
 * Every section is 7 bytes with a bit-count checksum: count the set bits of
 * byte 0, the low nibble of byte 1, the high nibble of byte 2, and bytes 3-6;
 * invert; store the high nibble in byte 2's low nibble and the low nibble in
 * byte 1's high nibble.
 *
 * Why this exists: tonia/HeatpumpIR (ESPHome's heatpumpir platform) encodes
 * every power-OFF frame with mode=HEAT because it has no notion of the
 * current mode. The AC remembers that byte, so a Casatron OFF silently left
 * the unit primed to heat. See docs/wiring.md.
 */
#pragma once

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

enum {
  SAMSUNG_AQV_SECTION_LEN = 7,
  SAMSUNG_AQV_SHORT_LEN = 14,
  SAMSUNG_AQV_EXT_LEN = 21,
  SAMSUNG_AQV_MIN_TEMP_C = 16,
  SAMSUNG_AQV_MAX_TEMP_C = 30,
  SAMSUNG_AQV_MAX_TIMER_MIN = 24 * 60,
};

/* Mode, bits 4-6 of the data section's byte 5. */
typedef enum {
  SAMSUNG_AQV_MODE_AUTO = 0,
  SAMSUNG_AQV_MODE_COOL = 1,
  SAMSUNG_AQV_MODE_DRY = 2,
  SAMSUNG_AQV_MODE_FAN = 3,
  SAMSUNG_AQV_MODE_HEAT = 4,
} samsung_aqv_mode_t;

/* Fan, bits 1-3 of the data section's byte 5. AUTO2 is the only fan code
 * valid in AUTO mode, and it is invalid everywhere else. */
typedef enum {
  SAMSUNG_AQV_FAN_AUTO = 0,
  SAMSUNG_AQV_FAN_LOW = 2,
  SAMSUNG_AQV_FAN_MED = 4,
  SAMSUNG_AQV_FAN_HIGH = 5,
  SAMSUNG_AQV_FAN_AUTO2 = 6,
  SAMSUNG_AQV_FAN_TURBO = 7,
} samsung_aqv_fan_t;

/* Swing, bits 4-6 of the data section's byte 2. */
typedef enum {
  SAMSUNG_AQV_SWING_V = 2,
  SAMSUNG_AQV_SWING_H = 3,
  SAMSUNG_AQV_SWING_BOTH = 4,
  SAMSUNG_AQV_SWING_OFF = 7,
} samsung_aqv_swing_t;

typedef struct {
  uint8_t power; /* 0 = off, nonzero = on */
  samsung_aqv_mode_t mode;
  uint8_t temp_c; /* clamped to 16..30 */
  samsung_aqv_fan_t fan;
  samsung_aqv_swing_t swing;
} samsung_aqv_state_t;

/* Minutes from now. 0 = timer not set. Rounded down to 10-minute steps and
 * capped at 24h, matching the remote's resolution. */
typedef struct {
  uint16_t off_min;
  uint16_t on_min;
} samsung_aqv_timers_t;

/* Carrier and timings in microseconds. These are the tonia/HeatpumpIR values
 * that this exact wall unit was confirmed to accept on 2026-08-31, kept so the
 * only thing that changes between the old and new firmware is the bytes.
 * IRremoteESP8266's captured values (section mark 3086 / space 8864, bit 586,
 * one 1432, zero 436, gap 2886, plus a leading 690/17844 header) are the
 * alternative if reception ever proves flaky. */
enum {
  SAMSUNG_AQV_CARRIER_HZ = 38000,
  SAMSUNG_AQV_SECTION_MARK_US = 3000,
  SAMSUNG_AQV_SECTION_SPACE_US = 9000,
  SAMSUNG_AQV_BIT_MARK_US = 500,
  SAMSUNG_AQV_ONE_SPACE_US = 1500,
  SAMSUNG_AQV_ZERO_SPACE_US = 500,
  SAMSUNG_AQV_SECTION_GAP_US = 2000,
};

static inline uint8_t samsung_aqv_popcount8_(uint8_t v) {
  uint8_t n = 0;
  while (v) {
    n += v & 1u;
    v >>= 1;
  }
  return n;
}

/* Fill in the checksum nibbles of one 7-byte section in place. */
static inline void samsung_aqv_checksum_section_(uint8_t *s) {
  uint8_t sum = 0;
  sum += samsung_aqv_popcount8_(s[0]);
  sum += samsung_aqv_popcount8_(s[1] & 0x0F);
  sum += samsung_aqv_popcount8_(s[2] & 0xF0);
  for (int i = 3; i < 7; i++) sum += samsung_aqv_popcount8_(s[i]);
  sum = (uint8_t) ~sum;
  s[1] = (uint8_t) ((s[1] & 0x0F) | ((sum & 0x0F) << 4));
  s[2] = (uint8_t) ((s[2] & 0xF0) | (sum >> 4));
}

static inline uint8_t samsung_aqv_power_byte_(uint8_t power) { return power ? 0xF0 : 0xC0; }

static inline void samsung_aqv_header_section_(const samsung_aqv_state_t *st, uint8_t *s) {
  s[0] = 0x02;
  s[1] = 0x02;
  s[2] = 0x00;
  s[3] = 0x00;
  s[4] = 0x00;
  s[5] = 0x00; /* bit 4 = sleep, bit 5 = quiet; neither used */
  s[6] = samsung_aqv_power_byte_(st->power);
  samsung_aqv_checksum_section_(s);
}

static inline uint16_t samsung_aqv_timer_clamp_(uint16_t minutes) {
  if (minutes > SAMSUNG_AQV_MAX_TIMER_MIN) minutes = SAMSUNG_AQV_MAX_TIMER_MIN;
  return (uint16_t) ((minutes / 10) * 10);
}

static inline void samsung_aqv_timer_section_(const samsung_aqv_timers_t *tm, uint8_t *s) {
  uint16_t off = samsung_aqv_timer_clamp_(tm->off_min);
  uint16_t on = samsung_aqv_timer_clamp_(tm->on_min);
  uint8_t off_day = off >= SAMSUNG_AQV_MAX_TIMER_MIN;
  uint8_t on_day = on >= SAMSUNG_AQV_MAX_TIMER_MIN;
  uint8_t off_h = off_day ? 0 : (uint8_t) (off / 60);
  uint8_t off_m10 = off_day ? 0 : (uint8_t) ((off % 60) / 10);
  uint8_t on_h = on_day ? 0 : (uint8_t) (on / 60);
  uint8_t on_m10 = on_day ? 0 : (uint8_t) ((on % 60) / 10);
  uint8_t flags = 0;
  if (off_day) flags |= 0x01;
  if (on) flags |= 0x02;  /* OnTimerEnable */
  if (off) flags |= 0x04; /* OffTimerEnable */
  /* bit 3 = Sleep12, bit 4 = OnTimeDay */
  if (on_day) flags |= 0x10;

  s[0] = 0x01;
  s[1] = 0x02;
  s[2] = (uint8_t) ((off_m10 << 4) | ((off_h & 1u) << 7));
  s[3] = (uint8_t) ((off_h >> 1) | (on_m10 << 4) | ((on_h & 1u) << 7));
  s[4] = (uint8_t) (on_h >> 1);
  s[5] = flags;
  s[6] = 0x00;
  samsung_aqv_checksum_section_(s);
}

static inline void samsung_aqv_data_section_(const samsung_aqv_state_t *st, uint8_t *s) {
  uint8_t temp = st->temp_c;
  uint8_t fan = (uint8_t) st->fan;
  if (temp < SAMSUNG_AQV_MIN_TEMP_C) temp = SAMSUNG_AQV_MIN_TEMP_C;
  if (temp > SAMSUNG_AQV_MAX_TEMP_C) temp = SAMSUNG_AQV_MAX_TEMP_C;
  if (st->mode == SAMSUNG_AQV_MODE_AUTO) {
    fan = SAMSUNG_AQV_FAN_AUTO2;
  } else if (fan == SAMSUNG_AQV_FAN_AUTO2) {
    fan = SAMSUNG_AQV_FAN_AUTO;
  }
  s[0] = 0x01;
  s[1] = 0x02;
  s[2] = (uint8_t) (0x80 | (((uint8_t) st->swing & 0x07) << 4));
  /* IRremoteESP8266 captures from other units show 0x71 here (display bit
   * plus two undocumented bits). The OEM remote for THIS unit sends 0x01,
   * captured 2026-09-02 with the node's TSOP, and tonia/HeatpumpIR also sent
   * 0x01 when this unit was first proven. Match the unit's own remote. */
  s[3] = 0x01;
  s[4] = (uint8_t) ((temp - SAMSUNG_AQV_MIN_TEMP_C) << 4);
  /* Bit 0 is undocumented: set in third-party captures and by HeatpumpIR,
   * clear on this unit's own remote (same 2026-09-02 capture). Match the
   * remote. */
  s[5] = (uint8_t) (((fan & 0x07) << 1) | (((uint8_t) st->mode & 0x07) << 4));
  s[6] = samsung_aqv_power_byte_(st->power);
  samsung_aqv_checksum_section_(s);
}

/* Short frame (header + data). Returns bytes written (14). */
static inline size_t samsung_aqv_encode_short(const samsung_aqv_state_t *st, uint8_t *out) {
  samsung_aqv_header_section_(st, out);
  samsung_aqv_data_section_(st, out + SAMSUNG_AQV_SECTION_LEN);
  return SAMSUNG_AQV_SHORT_LEN;
}

/* Extended frame (header + timers + data). Returns bytes written (21). */
static inline size_t samsung_aqv_encode_extended(const samsung_aqv_state_t *st,
                                                 const samsung_aqv_timers_t *tm, uint8_t *out) {
  samsung_aqv_header_section_(st, out);
  samsung_aqv_timer_section_(tm, out + SAMSUNG_AQV_SECTION_LEN);
  samsung_aqv_data_section_(st, out + 2 * SAMSUNG_AQV_SECTION_LEN);
  return SAMSUNG_AQV_EXT_LEN;
}

#ifdef __cplusplus
} /* extern "C" */
#endif

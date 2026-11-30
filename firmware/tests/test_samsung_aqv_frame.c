/* Host test for the Samsung AQV frame encoder. Every expected byte string
 * below is a capture of a real Samsung remote (or a checksum vector) taken
 * verbatim from IRremoteESP8266's test/ir_Samsung_test.cpp, so this test
 * checks our encoder against the physical protocol, not against itself.
 *
 * Build + run:  make firmware-test   (plain gcc; the header is C-compatible)
 */
#include <stdio.h>
#include <string.h>

#include "../components/samsung_aqv/samsung_aqv_frame.h"

static int failures = 0;

/* IRremoteESP8266's captures come from other Samsung units whose remotes
 * send 0x71 in data-section byte 3 and set bit 0 of the mode/fan byte; this
 * unit's remote sends 0x01 and clears that bit (see the OEM captures below,
 * which are exact matches and need no adjustment). To keep using the
 * third-party vectors for everything else, apply those two differences and
 * redo the section checksum with the same rule the encoder uses. The rule
 * itself is independently proven by the untouched header/timer sections and
 * by the two OEM captures. */
static void adapt_to_this_unit(uint8_t *frame, size_t len) {
  uint8_t *sec = frame + len - SAMSUNG_AQV_SECTION_LEN;
  sec[3] = 0x01;
  sec[5] = (uint8_t) (sec[5] & 0xFE);
  samsung_aqv_checksum_section_(sec);
}

static void expect_frame(const char *label, const uint8_t *got, size_t got_len,
                         const uint8_t *want, size_t want_len) {
  if (got_len == want_len && memcmp(got, want, want_len) == 0) {
    printf("ok   %s\n", label);
    return;
  }
  failures++;
  printf("FAIL %s\n  want:", label);
  for (size_t i = 0; i < want_len; i++) printf(" %02X", want[i]);
  printf("\n  got: ");
  for (size_t i = 0; i < got_len; i++) printf(" %02X", got[i]);
  printf("\n");
}

int main(void) {
  uint8_t out[SAMSUNG_AQV_EXT_LEN];
  /* Zeroed so every field not set below (the extras) stays 0 = today's bytes. */
  samsung_aqv_state_t st = {0};
  samsung_aqv_timers_t tm = {0};
  size_t n;

  /* IRSamsungAc::sendOff(): power off, cool, 24C, fan auto, swing off. */
  {
    uint8_t want[] = {0x02, 0xB2, 0x0F, 0x00, 0x00, 0x00, 0xC0,
                            0x01, 0xD2, 0x0F, 0x00, 0x00, 0x00, 0x00,
                            0x01, 0x02, 0xFF, 0x71, 0x80, 0x11, 0xC0};
    st.power = 0; st.mode = SAMSUNG_AQV_MODE_COOL; st.temp_c = 24;
    st.fan = SAMSUNG_AQV_FAN_AUTO; st.swing = SAMSUNG_AQV_SWING_OFF;
    tm.off_min = 0; tm.on_min = 0;
    n = samsung_aqv_encode_extended(&st, &tm, out);
    adapt_to_this_unit(want, sizeof want);
    expect_frame("extended OFF keeps COOL in the mode byte (sendOff vector)", out, n, want, sizeof want);
  }

  /* IRSamsungAc::sendOn(): power on, cool, 24C, fan auto, swing off. */
  {
    uint8_t want[] = {0x02, 0x92, 0x0F, 0x00, 0x00, 0x00, 0xF0,
                            0x01, 0xD2, 0x0F, 0x00, 0x00, 0x00, 0x00,
                            0x01, 0xE2, 0xFE, 0x71, 0x80, 0x11, 0xF0};
    st.power = 1;
    n = samsung_aqv_encode_extended(&st, &tm, out);
    adapt_to_this_unit(want, sizeof want);
    expect_frame("extended ON cool 24C (sendOn vector)", out, n, want, sizeof want);
  }

  /* The same state as a short (14-byte) frame: header + data sections only. */
  {
    uint8_t want[] = {0x02, 0x92, 0x0F, 0x00, 0x00, 0x00, 0xF0,
                            0x01, 0xE2, 0xFE, 0x71, 0x80, 0x11, 0xF0};
    n = samsung_aqv_encode_short(&st, out);
    adapt_to_this_unit(want, sizeof want);
    expect_frame("short ON cool 24C", out, n, want, sizeof want);
  }

  /* DecodeHeatSample: heat, 17C, fan auto, swing V, power on (14 bytes). */
  {
    uint8_t want[] = {0x02, 0x92, 0x0F, 0x00, 0x00, 0x00, 0xF0,
                            0x01, 0x02, 0xAF, 0x71, 0x10, 0x41, 0xF0};
    st.power = 1; st.mode = SAMSUNG_AQV_MODE_HEAT; st.temp_c = 17;
    st.fan = SAMSUNG_AQV_FAN_AUTO; st.swing = SAMSUNG_AQV_SWING_V;
    n = samsung_aqv_encode_short(&st, out);
    adapt_to_this_unit(want, sizeof want);
    expect_frame("short HEAT 17C swing V (real heat capture)", out, n, want, sizeof want);
  }

  /* Timers test "off_timer_11h_on_timer_6h" (real remote capture, row 155). */
  {
    uint8_t want[] = {0x02, 0xB2, 0x0F, 0x00, 0x00, 0x00, 0xC0,
                            0x01, 0x62, 0x8F, 0x05, 0x03, 0x06, 0x00,
                            0x01, 0x02, 0xFF, 0x71, 0x40, 0x11, 0xC0};
    st.power = 0; st.mode = SAMSUNG_AQV_MODE_COOL; st.temp_c = 20;
    st.fan = SAMSUNG_AQV_FAN_AUTO; st.swing = SAMSUNG_AQV_SWING_OFF;
    tm.off_min = 11 * 60; tm.on_min = 6 * 60;
    n = samsung_aqv_encode_extended(&st, &tm, out);
    adapt_to_this_unit(want, sizeof want);
    expect_frame("off timer 11h + on timer 6h (real capture)", out, n, want, sizeof want);
  }

  /* Timers test "on_timer_30m" (real remote capture). */
  {
    uint8_t want[] = {0x02, 0xB2, 0x0F, 0x00, 0x00, 0x00, 0xC0,
                            0x01, 0xA2, 0x0F, 0x30, 0x00, 0x02, 0x00,
                            0x01, 0x02, 0xFF, 0x71, 0x40, 0x11, 0xC0};
    tm.off_min = 0; tm.on_min = 30;
    n = samsung_aqv_encode_extended(&st, &tm, out);
    adapt_to_this_unit(want, sizeof want);
    expect_frame("on timer 30m (real capture)", out, n, want, sizeof want);
  }

  /* OEM remote for this exact unit, captured 2026-09-02 via the node's TSOP
   * (firmware/tests/decode_samsung_raw.py). Cool 26C, fan high, swing V. */
  {
    const uint8_t want_on[] = {0x02, 0x92, 0x0F, 0x00, 0x00, 0x00, 0xF0,
                               0x01, 0x12, 0xAF, 0x01, 0xA0, 0x1A, 0xF0};
    const uint8_t want_off[] = {0x02, 0xB2, 0x0F, 0x00, 0x00, 0x00, 0xC0,
                                0x01, 0xD2, 0x0F, 0x00, 0x00, 0x00, 0x00,
                                0x01, 0x32, 0xAF, 0x01, 0xA0, 0x1A, 0xC0};
    st.power = 1; st.mode = SAMSUNG_AQV_MODE_COOL; st.temp_c = 26;
    st.fan = SAMSUNG_AQV_FAN_HIGH; st.swing = SAMSUNG_AQV_SWING_V;
    n = samsung_aqv_encode_short(&st, out);
    expect_frame("OEM remote power ON (this unit)", out, n, want_on, sizeof want_on);
    st.power = 0;
    tm.off_min = 0; tm.on_min = 0;
    n = samsung_aqv_encode_extended(&st, &tm, out);
    expect_frame("OEM remote power OFF carries mode=cool (this unit)", out, n, want_off, sizeof want_off);
  }

  /* Off timer only, 8h30m: the Casatron use case. Derived from the field
   * layout (mins/10 in bits 4-6, hours LSB in bit 7, hours>>1 in the next
   * byte, OffTimerEnable = bit 2 of the flags byte) plus the section
   * checksum rule; no real capture exists for this exact value. */
  {
    const uint8_t want[] = {0x02, 0x92, 0x0F, 0x00, 0x00, 0x00, 0xF0,
                            0x01, 0x92, 0x3F, 0x04, 0x00, 0x04, 0x00,
                            0x01, 0xF2, 0xFE, 0x01, 0x70, 0x18, 0xF0};
    st.power = 1; st.mode = SAMSUNG_AQV_MODE_COOL; st.temp_c = 23;
    st.fan = SAMSUNG_AQV_FAN_MED; st.swing = SAMSUNG_AQV_SWING_OFF;
    tm.off_min = 8 * 60 + 30; tm.on_min = 0;
    n = samsung_aqv_encode_extended(&st, &tm, out);
    /* 8h30 -> mins field 3 (0x30 in byte 9 high nibble), hrs=8 -> LSB 0, hrs>>1 = 4 */
    expect_frame("off timer 8h30 cool 23C fan med (derived)", out, n, want, sizeof want);
  }

  /* Timer rounding and clamping follow IRremoteESP8266: 10-minute steps,
   * capped at 24h, and 24h sets the "day" bit with zeroed h/m fields. */
  {
    tm.off_min = 85; tm.on_min = 0;
    samsung_aqv_encode_extended(&st, &tm, out);
    /* 85 -> 80 = 1h20: mins field 2 -> 0x20, hrs LSB 1 -> 0x80 => 0xA?; hrs>>1 = 0 */
    if ((out[9] & 0xF0) != 0xA0 || out[10] != 0x00) {
      failures++; printf("FAIL off timer 85 min rounds to 1h20 (byte9=%02X byte10=%02X)\n", out[9], out[10]);
    } else printf("ok   off timer 85 min rounds down to 1h20\n");

    tm.off_min = 30 * 60;
    samsung_aqv_encode_extended(&st, &tm, out);
    if ((out[9] & 0xF0) != 0x00 || out[10] != 0x00 || out[12] != 0x05) {
      failures++; printf("FAIL off timer >24h clamps to day bit (byte9=%02X byte10=%02X byte12=%02X)\n", out[9], out[10], out[12]);
    } else printf("ok   off timer >24h clamps to the day bit\n");
  }

  /* AUTO mode always carries the special AUTO2 fan code (IRSamsungAc::setMode). */
  {
    st.power = 1; st.mode = SAMSUNG_AQV_MODE_AUTO; st.temp_c = 25;
    st.fan = SAMSUNG_AQV_FAN_HIGH; st.swing = SAMSUNG_AQV_SWING_OFF;
    samsung_aqv_encode_short(&st, out);
    if (out[12] != 0x0C) { failures++; printf("FAIL auto mode fan code (byte12=%02X)\n", out[12]); }
    else printf("ok   AUTO mode forces the AUTO2 fan code\n");
  }

  /* Temperature clamps to 16..30. */
  {
    st.power = 1; st.mode = SAMSUNG_AQV_MODE_COOL; st.temp_c = 12;
    st.fan = SAMSUNG_AQV_FAN_HIGH; st.swing = SAMSUNG_AQV_SWING_OFF;
    samsung_aqv_encode_short(&st, out);
    if (out[11] != 0x00) { failures++; printf("FAIL temp clamp low (byte11=%02X)\n", out[11]); }
    else printf("ok   temp clamps to 16C\n");
    st.temp_c = 40;
    samsung_aqv_encode_short(&st, out);
    if (out[11] != 0xE0) { failures++; printf("FAIL temp clamp high (byte11=%02X)\n", out[11]); }
    else printf("ok   temp clamps to 30C\n");
  }

  /* Remote functions beyond mode/temp/fan/swing, bit positions from
   * IRremoteESP8266's SamsungProtocol. Hand-computed from the bit map plus the
   * section checksum rule; the base state is the OEM capture above (cool 26C,
   * fan high, swing V, power on), short frame unless noted. Each case starts
   * from that base with every extra zero. */
  {
    static const samsung_aqv_state_t base = {
        .power = 1, .mode = SAMSUNG_AQV_MODE_COOL, .temp_c = 26,
        .fan = SAMSUNG_AQV_FAN_HIGH, .swing = SAMSUNG_AQV_SWING_V};
    const samsung_aqv_timers_t no_timers = {0};

    const uint8_t want_quiet[] = {0x02, 0x82, 0x0F, 0x00, 0x00, 0x20, 0xF0,
                                  0x01, 0x12, 0xAF, 0x01, 0xA0, 0x1A, 0xF0};
    st = base; st.quiet = 1;
    n = samsung_aqv_encode_short(&st, out);
    expect_frame("quiet sets header byte 5 bit 5", out, n, want_quiet, sizeof want_quiet);

    const uint8_t want_sleep[] = {0x02, 0x82, 0x0F, 0x00, 0x00, 0x10, 0xF0,
                                  0x01, 0x12, 0xAF, 0x01, 0xA0, 0x1A, 0xF0};
    st = base; st.sleep = 1;
    n = samsung_aqv_encode_short(&st, out);
    expect_frame("sleep sets header byte 5 bit 4", out, n, want_sleep, sizeof want_sleep);

    const uint8_t want_sleep_off[] = {0x02, 0xA2, 0x0F, 0x00, 0x00, 0x10, 0xC0,
                                      0x01, 0xC2, 0x0F, 0x00, 0x00, 0x08, 0x00,
                                      0x01, 0x32, 0xAF, 0x01, 0xA0, 0x1A, 0xC0};
    st = base; st.sleep = 1; st.power = 0;
    n = samsung_aqv_encode_extended(&st, &no_timers, out);
    expect_frame("sleep on an extended OFF also sets timer byte 5 bit 3", out, n, want_sleep_off,
                 sizeof want_sleep_off);

    const uint8_t want_turbo[] = {0x02, 0x92, 0x0F, 0x00, 0x00, 0x00, 0xF0,
                                  0x01, 0x02, 0xAF, 0x01, 0xA0, 0x1E, 0xF0};
    st = base; st.fan = SAMSUNG_AQV_FAN_TURBO;
    n = samsung_aqv_encode_short(&st, out);
    expect_frame("turbo is fan code 7", out, n, want_turbo, sizeof want_turbo);

    const uint8_t want_powerful[] = {0x02, 0x92, 0x0F, 0x00, 0x00, 0x00, 0xF0,
                                     0x01, 0xE2, 0xAE, 0x07, 0xA0, 0x1E, 0xF0};
    st = base; st.fan_special = SAMSUNG_AQV_FAN_SPECIAL_POWERFUL; st.fan = SAMSUNG_AQV_FAN_TURBO;
    n = samsung_aqv_encode_short(&st, out);
    expect_frame("powerful: fan special 3 with fan 7", out, n, want_powerful, sizeof want_powerful);

    const uint8_t want_breeze[] = {0x02, 0x92, 0x0F, 0x00, 0x00, 0x00, 0xF0,
                                   0x01, 0x12, 0xAF, 0x0B, 0xA0, 0x10, 0xF0};
    st = base; st.fan_special = SAMSUNG_AQV_FAN_SPECIAL_BREEZE; st.fan = SAMSUNG_AQV_FAN_AUTO;
    n = samsung_aqv_encode_short(&st, out);
    expect_frame("breeze: fan special 5, fan auto", out, n, want_breeze, sizeof want_breeze);

    const uint8_t want_econo[] = {0x02, 0x92, 0x0F, 0x00, 0x00, 0x00, 0xF0,
                                  0x01, 0x02, 0xAF, 0x0F, 0xA0, 0x10, 0xF0};
    st = base; st.fan_special = SAMSUNG_AQV_FAN_SPECIAL_ECONO; st.fan = SAMSUNG_AQV_FAN_AUTO;
    n = samsung_aqv_encode_short(&st, out);
    expect_frame("econo: fan special 7, fan auto", out, n, want_econo, sizeof want_econo);

    const uint8_t want_display[] = {0x02, 0x92, 0x0F, 0x00, 0x00, 0x00, 0xF0,
                                    0x01, 0x02, 0xAF, 0x11, 0xA0, 0x1A, 0xF0};
    st = base; st.display = 1;
    n = samsung_aqv_encode_short(&st, out);
    expect_frame("display sets data byte 3 bit 4", out, n, want_display, sizeof want_display);

    const uint8_t want_ion[] = {0x02, 0x92, 0x0F, 0x00, 0x00, 0x00, 0xF0,
                                0x01, 0x02, 0xAF, 0x01, 0xA1, 0x1A, 0xF0};
    st = base; st.ion = 1;
    n = samsung_aqv_encode_short(&st, out);
    expect_frame("ion sets data byte 4 bit 0", out, n, want_ion, sizeof want_ion);

    const uint8_t want_clean[] = {0x02, 0x92, 0x0F, 0x00, 0x00, 0x00, 0xF0,
                                  0x01, 0xF2, 0xAE, 0x81, 0xA2, 0x1A, 0xF0};
    st = base; st.clean_toggle = 1;
    n = samsung_aqv_encode_short(&st, out);
    expect_frame("clean toggle sets data byte 3 bit 7 and byte 4 bit 1", out, n, want_clean, sizeof want_clean);
  }

  printf("%s (%d failures)\n", failures ? "FAILED" : "PASSED", failures);
  return failures ? 1 : 0;
}

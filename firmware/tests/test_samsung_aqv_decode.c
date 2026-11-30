/* Host test for the Samsung AQV frame DECODER (the receiver side of the
 * node's IR self-check). Inputs are real receiver dumps from
 * captures/2026-09-02-oem-remote-2.log (via gen_capture_vectors.py); expected
 * bytes are what decode_samsung_raw.py reads out of the same dumps.
 *
 * Build + run:  make firmware-test
 */
#include <stdio.h>
#include <string.h>

#include "../components/samsung_aqv/samsung_aqv_frame.h"
#include "capture_vectors.h"

static int failures = 0;

static void expect_decode(const char *label, const int32_t *d, size_t n,
                          const uint8_t *want, size_t want_len, int want_ok) {
  uint8_t got[SAMSUNG_AQV_EXT_LEN];
  int ok = -1;
  size_t got_len = samsung_aqv_decode(d, n, got, &ok);
  if (got_len == want_len && (want_len == 0 || memcmp(got, want, want_len) == 0) && ok == want_ok) {
    printf("ok   %s\n", label);
    return;
  }
  failures++;
  printf("FAIL %s (len %zu, checksum_ok %d)\n  want:", label, got_len, ok);
  for (size_t i = 0; i < want_len; i++) printf(" %02X", want[i]);
  printf("\n  got: ");
  for (size_t i = 0; i < got_len; i++) printf(" %02X", got[i]);
  printf("\n");
}

int main(void) {
  {
    const uint8_t want[] = {0x02, 0x92, 0x0F, 0x00, 0x00, 0x00, 0xF0,
                            0x01, 0x12, 0xAF, 0x01, 0xA0, 0x1A, 0xF0};
    expect_decode("OEM power ON short frame", oem_on_short, oem_on_short_len, want, sizeof want, 1);
  }
  {
    const uint8_t want[] = {0x02, 0xB2, 0x0F, 0x00, 0x00, 0x00, 0xC0,
                            0x01, 0xD2, 0x0F, 0x00, 0x00, 0x00, 0x00,
                            0x01, 0x32, 0xAF, 0x01, 0xA0, 0x45, 0xC0};
    expect_decode("OEM power OFF extended frame", oem_off_extended, oem_off_extended_len, want, sizeof want, 1);
  }
  {
    const uint8_t want[] = {0x02, 0x92, 0x0F, 0x00, 0x00, 0x00, 0xF0,
                            0x01, 0xB2, 0x0F, 0x80, 0x00, 0x02, 0x00,
                            0x01, 0x12, 0xAF, 0x01, 0xA0, 0x1A, 0xF0};
    expect_decode("OEM on-timer 1h extended frame", oem_on_timer_1h, oem_on_timer_1h_len, want, sizeof want, 1);
  }
  {
    const uint8_t want[] = {0x02, 0x92, 0x0F, 0x00, 0x00, 0x00, 0xF0,
                            0x01, 0xB2, 0x1F, 0x00, 0x00, 0x04, 0x00,
                            0x01, 0x12, 0xAF, 0x01, 0x70, 0x18, 0xF0};
    expect_decode("node's own off-timer frame seen by its receiver", node_off_timer_10m, node_off_timer_10m_len,
                  want, sizeof want, 1);
  }

  /* Encoder -> emitted durations -> decoder round-trips for every shape. */
  {
    samsung_aqv_state_t st = {.power = 1, .mode = SAMSUNG_AQV_MODE_COOL, .temp_c = 23,
                              .fan = SAMSUNG_AQV_FAN_MED, .swing = SAMSUNG_AQV_SWING_OFF};
    samsung_aqv_timers_t tm = {.off_min = 30, .on_min = 0};
    uint8_t frame[SAMSUNG_AQV_EXT_LEN];
    int32_t d[SAMSUNG_AQV_MAX_DURATIONS];
    size_t n = samsung_aqv_encode_extended(&st, &tm, frame);
    size_t nd = samsung_aqv_durations(frame, n, d, sizeof d / sizeof d[0]);
    expect_decode("encode -> durations -> decode (timer 30 min)", d, nd, frame, n, 1);
    st.power = 0;
    n = samsung_aqv_encode_extended(&st, &tm, frame);
    nd = samsung_aqv_durations(frame, n, d, sizeof d / sizeof d[0]);
    expect_decode("encode -> durations -> decode (OFF)", d, nd, frame, n, 1);
    n = samsung_aqv_encode_short(&st, frame);
    nd = samsung_aqv_durations(frame, n, d, sizeof d / sizeof d[0]);
    expect_decode("encode -> durations -> decode (short)", d, nd, frame, n, 1);
  }

  /* Noise fragments decode to nothing. */
  {
    const int32_t noise[] = {168, -222, 154, -53, 465, -88, 241};
    expect_decode("noise fragment is not a frame", noise, sizeof noise / sizeof noise[0], NULL, 0, 0);
    const int32_t stub[] = {673, -3388, 2750};
    expect_decode("lone header mark is not a frame", stub, sizeof stub / sizeof stub[0], NULL, 0, 0);
  }

  /* A flipped bit is reported as a checksum failure, not silently accepted. */
  {
    int32_t d[512];
    size_t n = oem_on_short_len;
    memcpy(d, oem_on_short, n * sizeof d[0]);
    d[3] = -1551; /* first data bit: zero space -> one space */
    const uint8_t want[] = {0x03, 0x92, 0x0F, 0x00, 0x00, 0x00, 0xF0,
                            0x01, 0x12, 0xAF, 0x01, 0xA0, 0x1A, 0xF0};
    expect_decode("corrupted bit fails the section checksum", d, n, want, sizeof want, 0);
  }

  /* A frame truncated mid-section keeps only the complete sections. */
  {
    const uint8_t want[] = {0x02, 0x92, 0x0F, 0x00, 0x00, 0x00, 0xF0};
    expect_decode("truncated frame yields its complete sections", oem_on_short, 115 + 60, want, sizeof want, 1);
  }

  printf("%s (%d failures)\n", failures ? "FAILED" : "PASSED", failures);
  return failures ? 1 : 0;
}

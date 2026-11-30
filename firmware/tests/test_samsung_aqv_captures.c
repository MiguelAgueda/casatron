/* Regression of the Samsung AQV frame encoder against every complete frame
 * the OEM remote was captured sending (the logs in captures/, turned into
 * capture_frames[] by gen_capture_vectors.py). Each frame's fields are read
 * out of its bytes; encoding those fields must give the remote's bytes back.
 *
 * KNOWN_DIFFERENCES are the frames today's encoder does not reproduce (plan,
 * "Decisions beyond the spec" item 1): the remote sets bit 0 of data byte 5
 * in fan-only low, heat low and auto, and sends fan code 0 rather than AUTO2
 * in auto. Those frames are asserted to differ only in data byte 5 and its
 * section's checksum nibbles. Settling them is a go-live capture item; the
 * encoder is not changed for them here.
 *
 * Build + run:  make firmware-test
 */
#include <stdio.h>
#include <string.h>

#include "../components/samsung_aqv/samsung_aqv_frame.h"
#include "capture_vectors.h"

static const char *const KNOWN_DIFFERENCES[] = {
    "2026-09-02-oem-remote-2#3", /* fan-only low:  ... 10 35 F0 */
    "2026-09-02-oem-remote-2#4", /* heat low:      ... A0 45 F0 (short) */
    "2026-09-02-oem-remote-2#5", /* heat low, OFF: ... A0 45 C0 (extended) */
    "2026-09-02-oem-remote-2#6", /* heat low:      ... A0 45 F0 (short) */
    "2026-09-02-oem-remote-2#7", /* heat low, OFF: ... A0 45 C0 (extended) */
    "2026-09-02-oem-remote-2#8", /* heat low:      ... A0 45 F0 (short) */
    "2026-09-02-oem-remote-2#9", /* auto:          ... 10 01 F0 */
};
enum { KNOWN_DIFFERENCES_LEN = sizeof KNOWN_DIFFERENCES / sizeof KNOWN_DIFFERENCES[0] };

static int failures = 0;

/* Index of `label` in KNOWN_DIFFERENCES, or -1. */
static int known_difference_index(const char *label) {
  for (int k = 0; k < KNOWN_DIFFERENCES_LEN; k++)
    if (strcmp(KNOWN_DIFFERENCES[k], label) == 0) return k;
  return -1;
}

static void print_bytes(const char *what, const uint8_t *b, size_t len) {
  printf("  %s", what);
  for (size_t i = 0; i < len; i++) printf(" %02X", b[i]);
  printf("\n");
}

/* Every byte equal except data byte 5 (len-2) and the data section's checksum
 * nibbles (high nibble of len-6, low nibble of len-5). */
static int equal_outside_data_byte_5(const uint8_t *a, const uint8_t *b, size_t len) {
  for (size_t i = 0; i < len; i++) {
    uint8_t mask = 0xFF;
    if (i == len - 2) mask = 0x00;
    else if (i == len - 6) mask = 0x0F;
    else if (i == len - 5) mask = 0xF0;
    if ((a[i] & mask) != (b[i] & mask)) return 0;
  }
  return 1;
}

int main(void) {
  size_t exact = 0, known = 0;
  int known_seen[KNOWN_DIFFERENCES_LEN] = {0};

  for (size_t i = 0; i < capture_frames_len; i++) {
    const struct capture_frame *cf = &capture_frames[i];
    const samsung_aqv_state_t st = {
        .power = cf->power,
        .mode = (samsung_aqv_mode_t) cf->mode,
        .temp_c = cf->temp_c,
        .fan = (samsung_aqv_fan_t) cf->fan,
        .swing = (samsung_aqv_swing_t) cf->swing,
    };
    const samsung_aqv_timers_t tm = {.off_min = cf->off_min, .on_min = cf->on_min};
    uint8_t out[SAMSUNG_AQV_EXT_LEN];
    size_t n = cf->len == SAMSUNG_AQV_SHORT_LEN ? samsung_aqv_encode_short(&st, out)
                                                 : samsung_aqv_encode_extended(&st, &tm, out);
    int same = n == cf->len && memcmp(out, cf->bytes, n) == 0;

    int k = known_difference_index(cf->label);
    if (k >= 0) {
      known_seen[k] = 1;
      if (n == cf->len && !same && equal_outside_data_byte_5(out, cf->bytes, n)) {
        known++;
        printf("known difference (data byte 5): %s\n", cf->label);
        continue;
      }
      failures++;
      printf("FAIL %s: listed as a known difference but %s\n", cf->label,
             same ? "now matches exactly (remove it from KNOWN_DIFFERENCES)"
                  : "differs outside data byte 5");
    } else if (same) {
      exact++;
      printf("ok   %s\n", cf->label);
      continue;
    } else {
      failures++;
      printf("FAIL %s\n", cf->label);
    }
    print_bytes("want:", cf->bytes, cf->len);
    print_bytes("got: ", out, n);
  }

  for (int k = 0; k < KNOWN_DIFFERENCES_LEN; k++) {
    if (!known_seen[k]) {
      failures++;
      printf("FAIL known difference %s is not among the capture frames\n", KNOWN_DIFFERENCES[k]);
    }
  }

  printf("%zu frames, %zu exact, %zu known differences\n", capture_frames_len, exact, known);
  printf("%s (%d failures)\n", failures ? "FAILED" : "PASSED", failures);
  return failures ? 1 : 0;
}

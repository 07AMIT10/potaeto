#include <cmath>
#include <cstdio>
#include <cstring>

#include "protocol.h"

namespace {

int failures = 0;

void fail(const char* file, int line, const char* expr) {
  std::printf("FAIL %s:%d: %s\n", file, line, expr);
  ++failures;
}

#define CHECK(expr) do { if (!(expr)) fail(__FILE__, __LINE__, #expr); } while (0)

void check_streq(const char* file, int line, const char* actual, const char* expected) {
  if (std::strcmp(actual, expected) != 0) {
    std::printf("FAIL %s:%d:\n  actual:   %s\n  expected: %s\n",
                file, line, actual, expected);
    ++failures;
  }
}
#define CHECK_STREQ(actual, expected) check_streq(__FILE__, __LINE__, (actual), (expected))

}  // namespace

int main() {
  using namespace potaeto;
  char out[384];

  // ACK shapes.
  CHECK(build_ping_ack("cmd_ab12cd34", out, sizeof(out)) == std::strlen(out));
  CHECK_STREQ(out, "{\"id\":\"cmd_ab12cd34\",\"v\":1,\"ok\":true,\"result\":\"pong\"}");

  LedState led;
  led.r = 0; led.g = 255; led.b = 255; led.pattern = Pattern::Solid;
  CHECK(build_led_ack("cmd_led01", led, out, sizeof(out)) == std::strlen(out));
  CHECK_STREQ(out, "{\"id\":\"cmd_led01\",\"v\":1,\"ok\":true,\"action\":\"led\",\"r\":0,\"g\":255,\"b\":255,\"pattern\":\"solid\"}");

  CHECK(build_error_ack("cmd_x", "Unknown command: nod", out, sizeof(out)) == std::strlen(out));
  CHECK_STREQ(out, "{\"id\":\"cmd_x\",\"v\":1,\"ok\":false,\"error\":\"Unknown command: nod\"}");

  // JSON escaping: quote and backslash.
  build_error_ack("a\"b\\c", "bad \"x\" \\ y", out, sizeof(out));
  CHECK_STREQ(out, "{\"id\":\"a\\\"b\\\\c\",\"v\":1,\"ok\":false,\"error\":\"bad \\\"x\\\" \\\\ y\"}");

  // JSON escaping: control character becomes \u00XX.
  char ctrl[] = {'a', 1, 'b', 0};
  build_error_ack("id", ctrl, out, sizeof(out));
  CHECK_STREQ(out, "{\"id\":\"id\",\"v\":1,\"ok\":false,\"error\":\"a\\u0001b\"}");

  // Long messages are truncated by the builder and still form complete JSON.
  char longmsg[200];
  std::memset(longmsg, 'x', sizeof(longmsg) - 1);
  longmsg[sizeof(longmsg) - 1] = '\0';
  size_t nlong = build_error_ack("id", longmsg, out, sizeof(out));
  CHECK(nlong > 0 && nlong < sizeof(out));
  CHECK(out[nlong - 1] == '}');

  // Full-or-nothing on a small buffer.
  out[0] = 'X';
  CHECK(build_ping_ack("cmd_ab12cd34", out, 8) == 0);
  CHECK(out[0] == '\0');
  out[0] = 'X';
  CHECK(build_led_ack("cmd_led01", led, out, 16) == 0);
  CHECK(out[0] == '\0');

  // Pattern names.
  Pattern p = Pattern::Solid;
  CHECK(parse_pattern("solid", &p) && p == Pattern::Solid);
  CHECK(parse_pattern("breathe", &p) && p == Pattern::Breathe);
  CHECK(parse_pattern("blink", &p) && p == Pattern::Blink);
  CHECK(!parse_pattern("pulse", &p));
  CHECK(std::strcmp(pattern_name(Pattern::Breathe), "breathe") == 0);

  // LineBuffer: CRLF yields one line; empty lines are ignored.
  LineBuffer lb;
  CHECK(!lb.feed('o'));
  CHECK(!lb.feed('k'));
  CHECK(lb.feed('\r'));
  CHECK_STREQ(lb.line(), "ok");
  CHECK(!lb.feed('\n'));
  CHECK(!lb.feed('\n'));
  CHECK(!lb.feed('z'));
  CHECK(lb.feed('\n'));
  CHECK_STREQ(lb.line(), "z");

  // 511-byte payload accepted.
  LineBuffer big;
  for (int i = 0; i < 511; ++i) CHECK(!big.feed('a'));
  CHECK(big.feed('\n'));
  CHECK(big.length() == 511);

  // 512-byte payload dropped until the next newline; next line is clean.
  LineBuffer over;
  bool ready = false;
  for (int i = 0; i < 512; ++i) ready = over.feed('a') || ready;
  ready = over.feed('\n') || ready;
  CHECK(!ready);
  CHECK(!over.feed('y'));
  CHECK(over.feed('\n'));
  CHECK_STREQ(over.line(), "y");

  // LedHold: only led starts/refreshes; ping never does.
  LedHold hold;
  CHECK(!hold.active(0));
  hold.note_serial_activity(0, false);
  CHECK(!hold.active(1));
  hold.note_serial_activity(1000, true);
  CHECK(hold.active(1000 + kManualLedHoldMs - 1));
  CHECK(!hold.active(1000 + kManualLedHoldMs));

  hold.note_serial_activity(0, true);
  hold.note_serial_activity(200000, false);
  CHECK(hold.active(kManualLedHoldMs - 1));
  CHECK(!hold.active(kManualLedHoldMs));

  hold.note_serial_activity(0, true);
  hold.note_serial_activity(200000, true);
  CHECK(hold.active(200000 + kManualLedHoldMs - 1));
  CHECK(!hold.active(200000 + kManualLedHoldMs));

  // millis() wrap.
  hold.note_serial_activity(0xFFFFFF00u, true);
  CHECK(hold.active(0x00000100u));

  // Solid ignores elapsed time.
  LedState base;
  base.r = 0; base.g = 255; base.b = 255; base.pattern = Pattern::Solid;
  int r = -1, g = -1, b = -1;
  led_frame(base, 12345, &r, &g, &b);
  CHECK(r == 0 && g == 255 && b == 255);

  // Blink: on [0,250), off [250,500), on again at 500.
  base.pattern = Pattern::Blink;
  led_frame(base, 0, &r, &g, &b);   CHECK(r == 0 && g == 255 && b == 255);
  led_frame(base, 249, &r, &g, &b); CHECK(r == 0);
  led_frame(base, 250, &r, &g, &b); CHECK(r == 255 && g == 255 && b == 255);
  led_frame(base, 499, &r, &g, &b); CHECK(r == 255);
  led_frame(base, 500, &r, &g, &b); CHECK(r == 0);

  // Breathe: factor 1.0 at 500 ms, ~0.3 at 1500 ms, ~0.65 at 0/2000 ms.
  base.pattern = Pattern::Breathe;
  led_frame(base, 500, &r, &g, &b);
  CHECK(r == 0 && g == 255 && b == 255);
  led_frame(base, 1500, &r, &g, &b);
  CHECK(r >= 178 && r <= 179);
  led_frame(base, 0, &r, &g, &b);
  CHECK(r >= 89 && r <= 90);
  led_frame(base, 2000, &r, &g, &b);
  CHECK(r >= 89 && r <= 90);

  // Defensive clamp.
  LedState wild;
  wild.r = 300; wild.g = -5; wild.b = 128; wild.pattern = Pattern::Solid;
  led_frame(wild, 0, &r, &g, &b);
  CHECK(r == 255 && g == 0 && b == 128);

  if (failures == 0) {
    std::printf("OK 0 failures\n");
    return 0;
  }
  std::printf("%d failure(s)\n", failures);
  return 1;
}

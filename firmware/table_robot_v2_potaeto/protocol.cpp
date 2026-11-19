#include "protocol.h"

#include <math.h>
#include <stdio.h>
#include <string.h>

namespace potaeto {
namespace {

// Worst case: id (47 bytes) and message (96 bytes) fully escaped as \u00XX.
constexpr size_t kScratchSize = 1024;
constexpr size_t kMaxErrorMessage = 96;
constexpr int kLedOff = 255;

int clamp_led(int value) {
  if (value < 0) return 0;
  if (value > 255) return 255;
  return value;
}

// Appends at most max_src bytes of src, JSON-escaped, to dst[pos...].
// Returns the new length, or 0 when dst is too small.
size_t append_escaped(char* dst, size_t cap, size_t pos, const char* src,
                      size_t max_src) {
  static const char kHex[] = "0123456789abcdef";
  size_t consumed = 0;
  for (const char* p = src; p != NULL && *p != '\0' && consumed < max_src;
       ++p, ++consumed) {
    const unsigned char c = static_cast<unsigned char>(*p);
    if (c == '"' || c == '\\') {
      if (pos + 2 >= cap) return 0;
      dst[pos++] = '\\';
      dst[pos++] = static_cast<char>(c);
    } else if (c < 0x20) {
      if (pos + 6 >= cap) return 0;
      dst[pos++] = '\\';
      dst[pos++] = 'u';
      dst[pos++] = '0';
      dst[pos++] = '0';
      dst[pos++] = kHex[(c >> 4) & 0x0F];
      dst[pos++] = kHex[c & 0x0F];
    } else {
      if (pos + 1 >= cap) return 0;
      dst[pos++] = static_cast<char>(c);
    }
  }
  return pos;
}

size_t append_literal(char* dst, size_t cap, size_t pos, const char* text) {
  const size_t n = strlen(text);
  if (pos + n >= cap) return 0;
  memcpy(dst + pos, text, n);
  return pos + n;
}

size_t append_int(char* dst, size_t cap, size_t pos, int value) {
  char digits[16];
  const int n = snprintf(digits, sizeof(digits), "%d", value);
  if (n <= 0 || static_cast<size_t>(n) >= sizeof(digits)) return 0;
  if (pos + static_cast<size_t>(n) >= cap) return 0;
  memcpy(dst + pos, digits, static_cast<size_t>(n));
  return pos + static_cast<size_t>(n);
}

size_t finish(const char* scratch, size_t len, char* out, size_t cap) {
  if (cap == 0) return 0;
  if (len == 0 || len + 1 > cap) {
    out[0] = '\0';
    return 0;
  }
  memcpy(out, scratch, len + 1);
  return len;
}

}  // namespace

// ---------------------------------------------------------------------------
// LineBuffer
// ---------------------------------------------------------------------------

bool LineBuffer::feed(char c) {
  if (c == '\n' || c == '\r') {
    if (pending_) {  // second byte of CRLF, or a blank line
      pending_ = false;
      len_ = 0;
      overflow_ = false;
      return false;
    }
    if (overflow_ || len_ == 0) {
      len_ = 0;
      overflow_ = false;
      return false;
    }
    buf_[len_] = '\0';
    pending_ = true;
    return true;
  }

  if (pending_) {  // start the next line
    pending_ = false;
    len_ = 0;
  }
  if (overflow_) return false;
  if (len_ >= kCapacity - 1) {
    overflow_ = true;
    len_ = 0;
    return false;
  }
  buf_[len_++] = c;
  return false;
}

// ---------------------------------------------------------------------------
// LedHold
// ---------------------------------------------------------------------------

void LedHold::note_serial_activity(uint32_t now_ms, bool manual_led) {
  if (!manual_led) return;
  set_ = true;
  start_ms_ = now_ms;
}

bool LedHold::active(uint32_t now_ms) const {
  return set_ && static_cast<uint32_t>(now_ms - start_ms_) < kManualLedHoldMs;
}

// ---------------------------------------------------------------------------
// Patterns
// ---------------------------------------------------------------------------

bool parse_pattern(const char* name, Pattern* out) {
  if (name == NULL || out == NULL) return false;
  if (strcmp(name, "solid") == 0) {
    *out = Pattern::Solid;
    return true;
  }
  if (strcmp(name, "breathe") == 0) {
    *out = Pattern::Breathe;
    return true;
  }
  if (strcmp(name, "blink") == 0) {
    *out = Pattern::Blink;
    return true;
  }
  return false;
}

const char* pattern_name(Pattern pattern) {
  switch (pattern) {
    case Pattern::Breathe: return "breathe";
    case Pattern::Blink: return "blink";
    case Pattern::Solid:
    default: return "solid";
  }
}

// ---------------------------------------------------------------------------
// ACK builders
// ---------------------------------------------------------------------------

size_t build_ping_ack(const char* id, char* out, size_t cap) {
  char scratch[kScratchSize];
  size_t pos = 0;

  pos = append_literal(scratch, sizeof(scratch), pos, "{\"id\":\"");
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_escaped(scratch, sizeof(scratch), pos, id, kMaxIdLen - 1);
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_literal(scratch, sizeof(scratch), pos, "\",\"v\":");
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_int(scratch, sizeof(scratch), pos, kProtocolVersion);
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_literal(scratch, sizeof(scratch), pos,
                       ",\"ok\":true,\"result\":\"pong\"}");
  if (pos == 0) return finish(scratch, 0, out, cap);

  scratch[pos] = '\0';
  return finish(scratch, pos, out, cap);
}

size_t build_led_ack(const char* id, const LedState& state, char* out,
                     size_t cap) {
  char scratch[kScratchSize];
  size_t pos = 0;

  pos = append_literal(scratch, sizeof(scratch), pos, "{\"id\":\"");
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_escaped(scratch, sizeof(scratch), pos, id, kMaxIdLen - 1);
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_literal(scratch, sizeof(scratch), pos, "\",\"v\":");
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_int(scratch, sizeof(scratch), pos, kProtocolVersion);
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_literal(scratch, sizeof(scratch), pos,
                       ",\"ok\":true,\"action\":\"led\",\"r\":");
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_int(scratch, sizeof(scratch), pos, clamp_led(state.r));
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_literal(scratch, sizeof(scratch), pos, ",\"g\":");
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_int(scratch, sizeof(scratch), pos, clamp_led(state.g));
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_literal(scratch, sizeof(scratch), pos, ",\"b\":");
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_int(scratch, sizeof(scratch), pos, clamp_led(state.b));
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_literal(scratch, sizeof(scratch), pos, ",\"pattern\":\"");
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_literal(scratch, sizeof(scratch), pos,
                       pattern_name(state.pattern));
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_literal(scratch, sizeof(scratch), pos, "\"}");
  if (pos == 0) return finish(scratch, 0, out, cap);

  scratch[pos] = '\0';
  return finish(scratch, pos, out, cap);
}

size_t build_error_ack(const char* id, const char* message, char* out,
                       size_t cap) {
  char scratch[kScratchSize];
  size_t pos = 0;

  pos = append_literal(scratch, sizeof(scratch), pos, "{\"id\":\"");
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_escaped(scratch, sizeof(scratch), pos, id, kMaxIdLen - 1);
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_literal(scratch, sizeof(scratch), pos, "\",\"v\":");
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_int(scratch, sizeof(scratch), pos, kProtocolVersion);
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_literal(scratch, sizeof(scratch), pos,
                       ",\"ok\":false,\"error\":\"");
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_escaped(scratch, sizeof(scratch), pos, message, kMaxErrorMessage);
  if (pos == 0) return finish(scratch, 0, out, cap);
  pos = append_literal(scratch, sizeof(scratch), pos, "\"}");
  if (pos == 0) return finish(scratch, 0, out, cap);

  scratch[pos] = '\0';
  return finish(scratch, pos, out, cap);
}

// ---------------------------------------------------------------------------
// Pattern frame math
// ---------------------------------------------------------------------------

void led_frame(const LedState& state, uint32_t elapsed_ms, int* r, int* g,
               int* b) {
  const int base_r = clamp_led(state.r);
  const int base_g = clamp_led(state.g);
  const int base_b = clamp_led(state.b);

  int out_r = base_r;
  int out_g = base_g;
  int out_b = base_b;

  if (state.pattern == Pattern::Blink) {
    if ((elapsed_ms / 250) % 2 != 0) {
      out_r = kLedOff;
      out_g = kLedOff;
      out_b = kLedOff;
    }
  } else if (state.pattern == Pattern::Breathe) {
    const double phase =
        static_cast<double>(elapsed_ms % 2000) * 3.14159265358979323846 / 1000.0;
    const double factor = 0.3 + 0.7 * (0.5 + 0.5 * sinf(phase));
    out_r = 255 - static_cast<int>((255 - base_r) * factor);
    out_g = 255 - static_cast<int>((255 - base_g) * factor);
    out_b = 255 - static_cast<int>((255 - base_b) * factor);
  }

  if (r != NULL) *r = out_r;
  if (g != NULL) *g = out_g;
  if (b != NULL) *b = out_b;
}

}  // namespace potaeto

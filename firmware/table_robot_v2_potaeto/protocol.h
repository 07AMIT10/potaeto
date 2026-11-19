#ifndef POTAETO_PROTOCOL_H
#define POTAETO_PROTOCOL_H

#include <stddef.h>
#include <stdint.h>

// Arduino-free protocol core for the Potaeto Protocol v1 compatibility layer.
// Everything here is host-testable with plain g++; the sketch only calls it.

namespace potaeto {

constexpr int kProtocolVersion = 1;

// Maximum command id length accepted from the core, including the NUL.
constexpr size_t kMaxIdLen = 48;

// A serial `led` keeps the commanded colour for five minutes.
constexpr uint32_t kManualLedHoldMs = 300000UL;

enum class Pattern : uint8_t { Solid, Breathe, Blink };

// Wire-level LED values: active-low, so 0 = full brightness and 255 = off.
struct LedState {
  int r = 255;
  int g = 255;
  int b = 255;
  Pattern pattern = Pattern::Solid;
};

// Newline-delimited, bounded line assembler.
// kCapacity counts the trailing NUL, so a line may carry up to 511 bytes.
// An overlong line is dropped until the next delimiter.
class LineBuffer {
 public:
  static constexpr size_t kCapacity = 512;

  // Consumes one byte. Returns true when a complete non-empty line is ready.
  bool feed(char c);
  const char* line() const { return buf_; }
  size_t length() const { return len_; }

 private:
  char buf_[kCapacity] = {0};
  size_t len_ = 0;
  bool pending_ = false;   // a line is ready; a following CR/LF is its pair
  bool overflow_ = false;  // current line was too long; drop until newline
};

// Tracks the manual LED hold. Only a successfully applied `led` starts or
// refreshes it; a `ping` is activity but never touches the hold.
class LedHold {
 public:
  void note_serial_activity(uint32_t now_ms, bool manual_led);
  bool active(uint32_t now_ms) const;

 private:
  bool set_ = false;
  uint32_t start_ms_ = 0;
};

bool parse_pattern(const char* name, Pattern* out);
const char* pattern_name(Pattern pattern);

// ACK builders. Return the number of bytes written, excluding the NUL.
// On failure (cap too small or escape overflow) they write '\0' to out[0]
// when cap > 0 and return 0. They never emit partial JSON.
size_t build_ping_ack(const char* id, char* out, size_t cap);
size_t build_led_ack(const char* id, const LedState& state, char* out, size_t cap);
size_t build_error_ack(const char* id, const char* message, char* out, size_t cap);

// Resolves the wire values to write for one pattern frame.
void led_frame(const LedState& state, uint32_t elapsed_ms, int* r, int* g, int* b);

}  // namespace potaeto

#endif  // POTAETO_PROTOCOL_H

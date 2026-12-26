# LED Compatibility Firmware Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a minimal Potaeto Protocol v1 layer (`ping`, `led`) to the deployed Legacy v2 sketch, built as a new sketch that preserves v2 telemetry, BLE, watchdog, sleep, PIR, display, and servo behavior.

**Architecture:** Copy the deployed v2 sketch verbatim into `firmware/table_robot_v2_potaeto/`, then add an additive layer: a host-tested, Arduino-free protocol core (`LineBuffer`, `LedHold`, ACK builders, LED frame math) linked into the sketch; `Arduino_JSON` used only to extract fields from one bounded serial line; a manual LED hold that keeps the board awake for 5 minutes and suppresses status/sleep LED writes. The build runs on the build workstation; the flash write is a separate, explicitly approved physical operation.

**Tech Stack:** Arduino C++ (`arduino:mbed_nano:nano33ble`, core 4.6.0), `Arduino_JSON` 0.2.2, `Arduino_HS300x` 1.0.1, host `g++` tests, Python/pytest static checks, bash build script, `bossac` 1.9.1-arduino2.

**Spec:** `docs/design/residual-hardening.md` (Track A, plus §7 tooling and LED-hold decisions)

---

## Global Constraints

- The base is the deployed `table_robot_v2` sketch, copied verbatim. All changes are additive; do not rewrite v2 sensor, actuator, BLE, watchdog, PIR, display, or servo code.
- Telemetry is byte-for-byte the v2 field set and order: `t, state, s, conf, imu, snd, prox, gest, r, g, b, a, ax, ay, az, gx, gy, gz, mx, my, mz, acc, tempC, hum, pressHpa, err`, at `TELEMETRY_INTERVAL_MS 250` (4 Hz). Do not add `evt`, `v`, or any field to telemetry.
- LED pins are `PIN_LED_R 22`, `PIN_LED_G 23`, `PIN_LED_B 24`, active-low **wire** values: `0` = full brightness, `255` = off. The firmware accepts raw wire values and must not invert a second time. The core performs the software→wire inversion.
- Protocol subset is exactly `ping` and `led`. Every ACK contains `id`, `v:1`, `ok`. Unknown commands return `ok:false` with `error:"Unknown command: <cmd>"`.
- Serial reader is line-buffered, newline-delimited, non-blocking, bounded to 512 bytes including NUL, and reads at most 256 bytes per main-loop iteration.
- A serial `ping` or `led` is activity: wake from `SLEEPING` and reset `lastActivityTime`. Only a successfully applied `led` starts/refreshes the manual hold. The core's connect/handshake `ping` must **not** refresh the hold.
- Manual hold is `300000 ms` (5 minutes). While active it suppresses `updateStatusLED()`, the LED-off write in `enterSleep()`, and error-state LED writes, and keeps the board awake by refreshing `lastActivityTime`. After expiry, normal status/sleep behavior resumes with no reboot.
- LED patterns are `solid`, `breathe`, `blink`, implemented in the main loop with no blocking delays.
- `Arduino_JSON` 0.2.2 is the chosen dependency (preferred option). It is installed on the build workstation only. The pure protocol core has no Arduino dependency and is tested natively.
- Build on the build workstation only. Do not install a toolchain on the core host. Copy the verified `bossac` binary and app image to the host.
- Readback is read-only and may run before the flash gate. **The flash write is a separate explicit approval.** Never write the `with_bootloader` image.
- App region is `0x10000–0xFFFFF`; the bootloader is `0x0–0xFFFF` and must survive. App size limit is `983040` bytes.
- Keep the repository publishable: no real names, personal emails, private hostnames, account IDs, or `/home/<user>` paths. Use `~`, `<arduino-cli.yaml>`, `<core-host>`, `<user>`, and `example.com` style placeholders.

## Review Focus

These are the conditions the spec implies but no single happy-path test covers. Each line names the behavior a reasonable user expects, and the task that pins it.

1. A `led` command arrives while telemetry reports `SLEEPING` — the board must wake, apply the colour, and ACK (not just ACK from a sleeping state). Owned by Task 4 (wake wiring + HIL check in Task 8).
2. The 5-minute hold expires — status/sleep must resume exactly once, the colour must survive at least 30 s of idle, and `t` must keep increasing (no watchdog reboot). Owned by Task 5 (hold gates) and Task 8 (timing checklist).
3. A malformed, overlong, or partial serial line arrives — memory stays bounded, no ACK is fabricated from a truncated id, and the watchdog does not fire. Owned by Task 2 (`LineBuffer` tests) and Task 3 (bounded reader).
4. The core sends inverted wire values — a red request (`0,255,255` on the wire) must produce red, not a second inversion or a blank. Owned by Task 2 (ACK/frame tests) and Task 8 (wire-value commands).
5. ACKs are written while telemetry streams — telemetry must remain valid newline JSON at 4 Hz with no interleaved line corruption. Owned by Task 3 (bounded writer) and Task 8 (10 s capture).

---

## File Map

| Path | Create/Modify | Responsibility |
|---|---|---|
| `firmware/table_robot_v2_potaeto/table_robot_v2_potaeto.ino` | Create (copy, then modify) | v2 firmware plus serial command reader, dispatch, wake, hold, LED output arbitration |
| `firmware/table_robot_v2_potaeto/protocol.h` | Create | Arduino-free protocol types and function contracts |
| `firmware/table_robot_v2_potaeto/protocol.cpp` | Create | `LineBuffer`, `LedHold`, JSON escaping, ACK builders, pattern math |
| `firmware/table_robot_v2_potaeto/test/test_protocol.cpp` | Create | Native host tests for the protocol core |
| `firmware/table_robot_v2_potaeto/test/test_sketch_static.py` | Create | Static checks that the sketch is wired correctly and v2 behavior is preserved |
| `firmware/table_robot_v2_potaeto/README.md` | Create | Provenance, dependencies, build/test commands, protocol and hold semantics, verified build record |
| `firmware/table_robot_v2_potaeto/.gitignore` | Create | Ignore `dist/` and `build/` |
| `firmware/table_robot_v2_potaeto/FLASH_RUNBOOK.md` | Create | Baseline, readback/backup, gated flash, rollback, abort conditions |
| `firmware/table_robot_v2_potaeto/VERIFICATION.md` | Create | Pre-flash and post-flash HIL commands and acceptance checks |
| `scripts/build-led-compat.sh` | Create | Reproducible build, size/hash record, artifact copy to `dist/` |
| `firmware/table_robot_v3/README.md` | Modify | One pointer line to the compat sketch; no behavior change |

`firmware/table_robot_v2_potaeto/test/` is not compiled by `arduino-cli` (only the sketch root and `src/` are). Do not put test sources in `src/`.

---

### Task 1: Vendor the deployed v2 sketch with provenance

**Files:**
- Create: `firmware/table_robot_v2_potaeto/table_robot_v2_potaeto.ino`
- Create: `firmware/table_robot_v2_potaeto/README.md`
- Create: `firmware/table_robot_v2_potaeto/.gitignore`

**Interfaces:**
- Consumes: `~/projects/robot-firmware/firmware/table_robot_v2/table_robot_v2.ino` on the build workstation (separate local repo, not this repository).
- Produces: a verbatim sketch at the new path, identified by SHA-256 `31a5288a30dc55eb117b5f8b61c55bd16bf09b631b3f192952c4955c9172db0c`.

- [ ] **Step 1: Prove the destination does not exist yet**

Run:
```bash
test -f firmware/table_robot_v2_potaeto/table_robot_v2_potaeto.ino
```
Expected: exit 1.

- [ ] **Step 2: Copy the sketch verbatim and prove identity**

Run:
```bash
mkdir -p firmware/table_robot_v2_potaeto
cp ~/projects/robot-firmware/firmware/table_robot_v2/table_robot_v2.ino \
   firmware/table_robot_v2_potaeto/table_robot_v2_potaeto.ino
sha256sum firmware/table_robot_v2_potaeto/table_robot_v2_potaeto.ino
diff -q ~/projects/robot-firmware/firmware/table_robot_v2/table_robot_v2.ino \
        firmware/table_robot_v2_potaeto/table_robot_v2_potaeto.ino
```
Expected: SHA-256 `31a5288a30dc55eb117b5f8b61c55bd16bf09b631b3f192952c4955c9172db0c`; `diff` prints nothing and exits 0.

- [ ] **Step 3: Write the provenance README**

Create `firmware/table_robot_v2_potaeto/README.md` with these exact facts:

```markdown
# Table Robot v2 + Potaeto Protocol v1 (compatibility sketch)

## Provenance
- Upstream: separate local repo `~/projects/robot-firmware` (not part of this repository).
- Vendored from working tree commit: `16a8ec8446bdccc3aaba242f70a5c8c7e559f21b`.
- Sketch last changed by commit: `27d1bcfb8e613783fafdb4415cb839c56180bea4`.
- Upstream source path: `firmware/table_robot_v2/table_robot_v2.ino`.
- Upstream source SHA-256: `31a5288a30dc55eb117b5f8b61c55bd16bf09b631b3f192952c4955c9172db0c`.
- Deployed/prebuilt app image (`table_robot_v2.ino.bin`): 367296 bytes,
  SHA-256 `dba42a664b3d52abe62677bbea5f71b666130a7456c038bbfc37080148739197`,
  linked at app offset `0x10000`.
- The `with_bootloader` image (432832 bytes,
  SHA-256 `0bbfdae3b82a36dd58783929d8d85ae93aff01bfff40881b5555c1888879e7ee`)
  is recorded for identification only. **Never flash it.**

The sketch is copied verbatim in the first commit. Later commits add only the
Protocol v1 layer, the serial activity/wake policy, and the manual LED hold.

## Scope
Deployed feature set preserved: BLE `TableRobot` service, watchdog, sleep/PIR,
TM1637 display, servo on D6, HS300x temperature/humidity, LPS22HB pressure,
APDS9960 colour/proximity/gesture, BMI270/BMM150 IMU, PDM sound, and 4 Hz
telemetry. Protocol subset: `ping`, `led`. This is not `table_robot_v3`.

## Licensing
Upstream licensing is not confirmed in this repository. Treat this sketch as
private/internal; do not publish it to the public mirror.
```

- [ ] **Step 4: Ignore build outputs**

Create `firmware/table_robot_v2_potaeto/.gitignore`:
```gitignore
dist/
build/
```

- [ ] **Step 5: Commit**

```bash
git add firmware/table_robot_v2_potaeto/table_robot_v2_potaeto.ino \
        firmware/table_robot_v2_potaeto/README.md \
        firmware/table_robot_v2_potaeto/.gitignore
git commit -m "feat(firmware): vendor deployed v2 sketch with provenance"
```

---

### Task 2: Add the host-tested, Arduino-free protocol core

**Files:**
- Create: `firmware/table_robot_v2_potaeto/protocol.h`
- Create: `firmware/table_robot_v2_potaeto/protocol.cpp`
- Test: `firmware/table_robot_v2_potaeto/test/test_protocol.cpp`

**Interfaces:**
- Consumes: nothing.
- Produces (exact API in `namespace potaeto`):
  - `constexpr int kProtocolVersion = 1;`
  - `constexpr size_t kMaxIdLen = 48;` (including NUL)
  - `constexpr uint32_t kManualLedHoldMs = 300000UL;`
  - `enum class Pattern : uint8_t { Solid, Breathe, Blink };`
  - `struct LedState { int r = 255; int g = 255; int b = 255; Pattern pattern = Pattern::Solid; };`
  - `class LineBuffer` with `static constexpr size_t kCapacity = 512;`, `bool feed(char c);`, `const char* line() const;`, `size_t length() const;`
  - `class LedHold` with `void note_serial_activity(uint32_t now_ms, bool manual_led);` and `bool active(uint32_t now_ms) const;`
  - `bool parse_pattern(const char* name, Pattern* out);`
  - `const char* pattern_name(Pattern pattern);`
  - `size_t build_ping_ack(const char* id, char* out, size_t cap);`
  - `size_t build_led_ack(const char* id, const LedState& state, char* out, size_t cap);`
  - `size_t build_error_ack(const char* id, const char* message, char* out, size_t cap);`
  - `void led_frame(const LedState& state, uint32_t elapsed_ms, int* r, int* g, int* b);`
  - Builder contract: return bytes written excluding NUL; on failure (cap too small, escape overflow) write `out[0] = '\0'` when `cap > 0` and return 0. Never emit partial JSON.

- [ ] **Step 1: Write the failing native test**

Create `firmware/table_robot_v2_potaeto/test/test_protocol.cpp`:

```cpp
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
```

- [ ] **Step 2: Run it to verify it fails**

Run:
```bash
g++ -std=c++17 -Wall -Wextra -Werror -I firmware/table_robot_v2_potaeto \
  firmware/table_robot_v2_potaeto/protocol.cpp \
  firmware/table_robot_v2_potaeto/test/test_protocol.cpp \
  -o /tmp/opencode/test_protocol -lm
```
Expected: FAIL because `protocol.h`/`protocol.cpp` do not exist.

- [ ] **Step 3: Implement `protocol.h` with the exact declarations above**

Use `#ifndef POTAETO_PROTOCOL_H` guards, include `<stddef.h>` and `<stdint.h>`, and declare everything in `namespace potaeto`. Keep `LedState` wire values documented as active-low.

- [ ] **Step 4: Implement `protocol.cpp`**

Non-obvious decisions pinned by the tests:

`LineBuffer::feed` state machine (512-byte capacity including NUL, drop-until-newline on overflow):
```cpp
bool LineBuffer::feed(char c) {
  if (c == '\n' || c == '\r') {
    if (pending_) {            // second byte of CRLF, or a blank line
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
  if (pending_) {              // start the next line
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
```

`LedHold` (wrap-safe subtraction; ping is a no-op):
```cpp
void LedHold::note_serial_activity(uint32_t now_ms, bool manual_led) {
  if (!manual_led) return;
  set_ = true;
  start_ms_ = now_ms;
}
bool LedHold::active(uint32_t now_ms) const {
  return set_ && static_cast<uint32_t>(now_ms - start_ms_) < kManualLedHoldMs;
}
```

ACK builders: escape the id and message (quote, backslash, bytes `< 0x20` as `\u00XX`) before formatting. Truncate the error message to 96 bytes. Format into a local buffer, then copy only if it fits `cap`; otherwise set `out[0] = '\0'` and return 0. Use `kProtocolVersion` for `v`.

`led_frame`: clamp inputs to `0..255`; `Solid` returns the base; `Blink` is on for `(elapsed_ms / 250) % 2 == 0`, off (`255,255,255`) otherwise; `Breathe` uses `phase = (elapsed_ms % 2000) * PI / 1000`, `factor = 0.3 + 0.7 * (0.5 + 0.5 * sinf(phase))`, and `out = 255 - (int)((255 - base) * factor)`.

- [ ] **Step 5: Run the native tests to verify they pass**

Run:
```bash
g++ -std=c++17 -Wall -Wextra -Werror -I firmware/table_robot_v2_potaeto \
  firmware/table_robot_v2_potaeto/protocol.cpp \
  firmware/table_robot_v2_potaeto/test/test_protocol.cpp \
  -o /tmp/opencode/test_protocol -lm
/tmp/opencode/test_protocol
```
Expected: `OK 0 failures`, exit 0.

- [ ] **Step 6: Commit**

```bash
git add firmware/table_robot_v2_potaeto/protocol.h \
        firmware/table_robot_v2_potaeto/protocol.cpp \
        firmware/table_robot_v2_potaeto/test/test_protocol.cpp
git commit -m "feat(firmware): add host-tested protocol core for v2 compat"
```

---

### Task 3: Add the bounded serial reader, ping, and unknown-command ACKs

**Files:**
- Modify: `firmware/table_robot_v2_potaeto/table_robot_v2_potaeto.ino`
- Create: `firmware/table_robot_v2_potaeto/test/test_sketch_static.py`

**Interfaces:**
- Consumes: `potaeto::LineBuffer`, `potaeto::kMaxIdLen`, `build_ping_ack`, `build_error_ack` from Task 2.
- Produces: `void pollSerialCommands();`, `void handleCommandLine(const char* line);`, `void sendLine(const char* line, size_t len);`, `char ack[384]` response buffer, `#define SERIAL_BYTES_PER_LOOP 256`, and `potaeto::LineBuffer serialLines;`.

- [ ] **Step 1: Install `Arduino_JSON` on the build workstation (approved tooling)**

Run:
```bash
export PATH="$HOME/.local/bin:$PATH"
arduino-cli lib install --config-file <arduino-cli.yaml> Arduino_JSON@0.2.2
arduino-cli lib list --config-file <arduino-cli.yaml> | grep '^Arduino_JSON'
```
Expected: `Arduino_JSON 0.2.2`. Record the version in the README's verified-build block later. Do not install anything on the core host.

- [ ] **Step 2: Write the failing static test**

Create `firmware/table_robot_v2_potaeto/test/test_sketch_static.py`. Include the brace-matching helper:

```python
import re
from pathlib import Path

SKETCH_DIR = Path(__file__).resolve().parents[1]
SKETCH = SKETCH_DIR / "table_robot_v2_potaeto.ino"
HEADER = SKETCH_DIR / "protocol.h"


def body(text: str, signature: str) -> str:
    start = text.index(signature)
    i = text.index("{", start)
    depth = 0
    for j in range(i, len(text)):
        if text[j] == "{":
            depth += 1
        elif text[j] == "}":
            depth -= 1
            if depth == 0:
                return text[i:j + 1]
    raise AssertionError(f"unbalanced braces after {signature}")
```

Add these tests (the first two fail before this task; the telemetry/hardware tests are regression guards that already pass on the verbatim copy):

```python
def test_protocol_layer_is_included():
    text = SKETCH.read_text()
    assert '#include <Arduino_JSON.h>' in text
    assert '#include "protocol.h"' in text
    assert "potaeto::LineBuffer serialLines;" in text
    assert "#define SERIAL_BYTES_PER_LOOP 256" in text


def test_loop_services_serial_before_sensing():
    text = SKETCH.read_text()
    loop = body(text, "void loop()")
    assert "pollSerialCommands();" in loop
    assert loop.index("kickWatchdog();") < loop.index("pollSerialCommands();")
    assert loop.index("pollSerialCommands();") < loop.index("updateIMU();")


def test_serial_reader_is_bounded_and_non_blocking():
    text = SKETCH.read_text()
    poll = body(text, "void pollSerialCommands()")
    assert "Serial.available()" in poll
    assert poll.count("Serial.read()") == 1
    assert "serialLines.feed(" in poll
    assert "handleCommandLine(serialLines.line())" in poll
    assert "SERIAL_BYTES_PER_LOOP" in poll
    assert "delay(" not in poll
    assert "String" not in poll


def test_dispatch_uses_protocol_builders():
    text = SKETCH.read_text()
    handler = body(text, "void handleCommandLine(const char* line)")
    assert "JSON.parse(line)" in handler
    assert 'JSON.typeof(doc) != "object"' in handler
    assert 'strcmp(cmd, "ping") == 0' in handler
    assert "potaeto::build_ping_ack" in handler
    assert "potaeto::build_error_ack" in handler
    assert "kMaxIdLen" in handler
    assert "JSON.stringify" not in text


def test_telemetry_is_unchanged_at_4hz():
    text = SKETCH.read_text()
    assert re.search(r"#define\s+TELEMETRY_INTERVAL_MS\s+250\b", text)
    loop = body(text, "void loop()")
    assert "updateTelemetry();" in loop
    keys = [
        r'\"t\":', r'\"state\":', r'\"s\":', r'\"conf\":', r'\"imu\":',
        r'\"snd\":', r'\"prox\":', r'\"gest\":', r'\"r\":', r'\"g\":',
        r'\"b\":', r'\"a\":', r'\"ax\":', r'\"ay\":', r'\"az\":',
        r'\"gx\":', r'\"gy\":', r'\"gz\":', r'\"mx\":', r'\"my\":',
        r'\"mz\":', r'\"acc\":', r'\"tempC\":', r'\"hum\":', r'\"pressHpa\":',
        r'\"err\":',
    ]
    pos = -1
    for key in keys:
        pos = text.find(key, pos + 1)
        assert pos != -1, key
    telemetry = body(text, "void updateTelemetry()")
    assert '"evt"' not in telemetry
    assert r'\"v\":' not in telemetry


def test_v2_hardware_paths_are_preserved():
    text = SKETCH.read_text()
    for needle in [
        "#define PIN_TM_CLK    2",
        "#define PIN_TM_DIO    3",
        "#define PIN_PIR       4",
        "#define PIN_SERVO     6",
        "#define PIN_LED_R     22",
        "#define PIN_LED_G     23",
        "#define PIN_LED_B     24",
        "#define ENABLE_WATCHDOG      1",
        "#define ENABLE_POWER_MGMT    1",
        "#define ENABLE_ENV_SENSORS   1",
    ]:
        assert needle in text, needle
    for call in [
        "initServo();", "initIMU();", "initPIR();", "initSound();",
        "initGesture();", "initBLE();", "initWatchdog();", "initEnvSensors();",
    ]:
        assert call in body(text, "void setup()"), call
    assert "HS300x.begin()" in text
    assert "commandChar.setEventHandler(BLEWritten, onBLECommand);" in text
```

- [ ] **Step 3: Run the static test to verify the new checks fail**

Run:
```bash
python3 -m pytest firmware/table_robot_v2_potaeto/test/test_sketch_static.py -q
```
Expected: FAIL on `test_protocol_layer_is_included` (missing include/members). The telemetry and hardware regression tests pass on the verbatim copy; that is intentional.

- [ ] **Step 4: Implement the serial reader and dispatch**

In the `.ino`:
1. Add after `#include <mbed.h>`:
```cpp
#include <Arduino_JSON.h>
#include "protocol.h"
```
2. Add constants/globals near the configuration block:
```cpp
#define SERIAL_BYTES_PER_LOOP 256

potaeto::LineBuffer serialLines;
```
3. Add forward declarations before the LED/power sections (the Arduino preprocessor also generates prototypes, but keep these explicit):
```cpp
void pollSerialCommands();
void handleCommandLine(const char* line);
void sendLine(const char* line, size_t len);
```
4. Add the reader and dispatch (place them after `updateTelemetry()` and before `setup()`):
```cpp
void sendLine(const char* line, size_t len) {
  if (len == 0) return;
  Serial.write(reinterpret_cast<const uint8_t*>(line), len);
  Serial.write('\n');
}

void handleCommandLine(const char* line) {
  JSONVar doc = JSON.parse(line);
  if (JSON.typeof(doc) != "object") return;
  if (JSON.typeof(doc["id"]) != "string" || JSON.typeof(doc["cmd"]) != "string") return;

  const char* id = (const char*)doc["id"];
  const char* cmd = (const char*)doc["cmd"];
  if (id == NULL || cmd == NULL) return;
  if (strlen(id) >= potaeto::kMaxIdLen) return;  // uncorrelatable, do not ACK

  char ack[384];
  size_t n = 0;
  if (strcmp(cmd, "ping") == 0) {
    n = potaeto::build_ping_ack(id, ack, sizeof(ack));
  } else {
    char msg[96];
    snprintf(msg, sizeof(msg), "Unknown command: %s", cmd);
    n = potaeto::build_error_ack(id, msg, ack, sizeof(ack));
  }
  sendLine(ack, n);
}

void pollSerialCommands() {
  for (uint16_t budget = 0;
       budget < SERIAL_BYTES_PER_LOOP && Serial.available() > 0;
       ++budget) {
    int raw = Serial.read();
    if (raw < 0) break;
    if (serialLines.feed((char)raw)) {
      handleCommandLine(serialLines.line());
    }
  }
}
```
5. In `loop()`, insert `pollSerialCommands();` immediately after `kickWatchdog();` and before `updateIMU();`.

Do not add a `led` branch yet; it will be handled as unknown until Task 5.

- [ ] **Step 5: Run the static test to verify it passes**

Run:
```bash
python3 -m pytest firmware/table_robot_v2_potaeto/test/test_sketch_static.py -q
```
Expected: all tests pass.

- [ ] **Step 6: Compile the sketch**

Run:
```bash
export PATH="$HOME/.local/bin:$PATH"
arduino-cli compile \
  --config-file <arduino-cli.yaml> \
  --fqbn arduino:mbed_nano:nano33ble \
  --build-path /tmp/opencode/fw-build-v2-potaeto-t3 \
  --warnings all --no-color \
  firmware/table_robot_v2_potaeto
```
Expected: exit 0; artifact `table_robot_v2_potaeto.ino.bin` produced.

- [ ] **Step 7: Commit**

```bash
git add firmware/table_robot_v2_potaeto/table_robot_v2_potaeto.ino \
        firmware/table_robot_v2_potaeto/test/test_sketch_static.py
git commit -m "feat(firmware): read newline JSON commands and ACK ping"
```

---

### Task 4: Wake from sleep on serial activity

**Files:**
- Modify: `firmware/table_robot_v2_potaeto/table_robot_v2_potaeto.ino`
- Modify: `firmware/table_robot_v2_potaeto/test/test_sketch_static.py`

**Interfaces:**
- Consumes: `potaeto::LedHold` from Task 2; `handleCommandLine` from Task 3; v2 globals `currentState`, `lastActivityTime`, `exitSleep()`.
- Produces: `void noteSerialActivity(bool manualLed);` and `potaeto::LedHold ledHold;`. `noteSerialActivity(false)` is activity-only (ping); `noteSerialActivity(true)` is activity plus a hold start/refresh (valid `led`).

- [ ] **Step 1: Add the failing static tests**

Append to `test_sketch_static.py`:
```python
def test_serial_activity_helper_wakes_and_resets_idle():
    text = SKETCH.read_text()
    helper = body(text, "void noteSerialActivity(bool manualLed)")
    assert "ledHold.note_serial_activity(now, manualLed)" in helper
    assert "lastActivityTime = now;" in helper
    assert "currentState == STATE_SLEEPING" in helper
    assert "exitSleep();" in helper
    assert "currentState = STATE_IDLE;" in helper


def test_ping_is_activity_and_does_not_hold():
    text = SKETCH.read_text()
    handler = body(text, "void handleCommandLine(const char* line)")
    ping_start = handler.index('strcmp(cmd, "ping") == 0')
    ping_end = handler.index("} else", ping_start)
    assert "noteSerialActivity(false);" in handler[ping_start:ping_end]
    assert "potaeto::LedHold ledHold;" in text
```

- [ ] **Step 2: Run to verify they fail**

Run:
```bash
python3 -m pytest firmware/table_robot_v2_potaeto/test/test_sketch_static.py -q
```
Expected: FAIL with `ValueError: substring not found` for `void noteSerialActivity`.

- [ ] **Step 3: Implement the activity helper**

Add near the v2 power-management globals:
```cpp
potaeto::LedHold ledHold;
```
Add `void noteSerialActivity(bool manualLed);` to the forward-declaration block from Task 3. Then add before `pollSerialCommands()`:
```cpp
void noteSerialActivity(bool manualLed) {
  uint32_t now = millis();
  ledHold.note_serial_activity(now, manualLed);
  lastActivityTime = now;
  if (currentState == STATE_SLEEPING) {
    exitSleep();
    currentState = STATE_IDLE;
  }
}
```
In the `ping` branch, call `noteSerialActivity(false);` immediately before building the ACK.

Do not change the BLE callback: it already sets `lastActivityTime`.

- [ ] **Step 4: Run the static tests to verify they pass**

Run:
```bash
python3 -m pytest firmware/table_robot_v2_potaeto/test/test_sketch_static.py -q
```
Expected: all pass.

- [ ] **Step 5: Compile**

Run the Task 3 compile command with a fresh `--build-path`. Expected: exit 0.

- [ ] **Step 6: Commit**

```bash
git add firmware/table_robot_v2_potaeto/table_robot_v2_potaeto.ino \
        firmware/table_robot_v2_potaeto/test/test_sketch_static.py
git commit -m "feat(firmware): wake on serial activity and reset idle timer"
```

---

### Task 5: Apply `led` commands with a 5-minute manual hold

**Files:**
- Modify: `firmware/table_robot_v2_potaeto/table_robot_v2_potaeto.ino`
- Modify: `firmware/table_robot_v2_potaeto/test/test_sketch_static.py`

**Interfaces:**
- Consumes: `potaeto::LedState`, `potaeto::Pattern`, `parse_pattern`, `led_frame`, `build_led_ack`, `LedHold`; `noteSerialActivity(bool)` from Task 4; v2 `PIN_LED_R/G/B`, `setRGB`, `updateStatusLED`, `enterSleep`, `checkIdleTimeout`, `handleEvent`.
- Produces: `potaeto::LedState manualLed;`, `uint32_t ledPatternStartMs;`, `void applyManualLedFrame(uint32_t now);`, and a `led` branch that ACKs after applying.

- [ ] **Step 1: Add the failing static tests**

Append to `test_sketch_static.py`:
```python
def test_led_branch_applies_then_acks_with_wire_values():
    text = SKETCH.read_text()
    handler = body(text, "void handleCommandLine(const char* line)")
    assert 'strcmp(cmd, "led") == 0' in handler
    assert "potaeto::parse_pattern" in handler
    assert "noteSerialActivity(true);" in handler
    assert "potaeto::build_led_ack" in handler
    assert handler.index("applyManualLedFrame(") < handler.index("build_led_ack")
    assert "manualLed.r = constrain(" in handler
    assert "manualLed.pattern = pattern;" in handler


def test_manual_led_frame_writes_raw_active_low_values():
    text = SKETCH.read_text()
    apply_frame = body(text, "void applyManualLedFrame(uint32_t now)")
    assert "potaeto::led_frame(manualLed" in apply_frame
    assert "analogWrite(PIN_LED_R, r);" in apply_frame
    assert "analogWrite(PIN_LED_G, g);" in apply_frame
    assert "analogWrite(PIN_LED_B, b);" in apply_frame
    # v2 status colours remain on the digital active-low path.
    assert "digitalWrite(PIN_LED_R, !r);" in text


def test_hold_is_five_minutes_and_refreshed_only_by_led():
    text = SKETCH.read_text()
    header = HEADER.read_text()
    assert re.search(r"kManualLedHoldMs\s*=\s*300000UL", header)
    handler = body(text, "void handleCommandLine(const char* line)")
    ping_start = handler.index('strcmp(cmd, "ping") == 0')
    ping_end = handler.index("} else", ping_start)
    assert "manualLed" not in handler[ping_start:ping_end]
    assert "noteSerialActivity(false);" in handler[ping_start:ping_end]


def test_hold_gates_status_and_sleep_writes():
    text = SKETCH.read_text()
    loop = body(text, "void loop()")
    assert "ledHold.active(now)" in loop
    assert "applyManualLedFrame(now);" in loop
    assert "updateStatusLED();" in loop

    idle = body(text, "void checkIdleTimeout()")
    assert "ledHold.active(now)" in idle
    assert "lastActivityTime = now;" in idle

    sleep = body(text, "void enterSleep()")
    assert "if (!ledHold.active(millis()))" in sleep
    assert "setRGB(0, 0, 0);" in sleep

    events = body(text, "void handleEvent(EventType evt)")
    timeout_block = events[events.index("EVT_IDLE_TIMEOUT"):]
    assert "ledHold.active" in timeout_block
```

- [ ] **Step 2: Run to verify they fail**

Run:
```bash
python3 -m pytest firmware/table_robot_v2_potaeto/test/test_sketch_static.py -q
```
Expected: FAIL on `test_led_branch_applies_then_acks_with_wire_values`.

- [ ] **Step 3: Implement the LED state, frame writer, and branch**

Add near the RGB LED section:
```cpp
potaeto::LedState manualLed;   // defaults: 255,255,255 = off, solid
uint32_t ledPatternStartMs = 0;

void applyManualLedFrame(uint32_t now) {
  int r = 255, g = 255, b = 255;
  potaeto::led_frame(manualLed, now - ledPatternStartMs, &r, &g, &b);
  analogWrite(PIN_LED_R, r);
  analogWrite(PIN_LED_G, g);
  analogWrite(PIN_LED_B, b);
}
```
Add `void applyManualLedFrame(uint32_t now);` to the forward-declaration block from Task 3.

Add the `led` branch in `handleCommandLine`, after `ping` and before the unknown-command `else`:
```cpp
  } else if (strcmp(cmd, "led") == 0) {
    potaeto::Pattern pattern = manualLed.pattern;
    if (doc.hasOwnProperty("pattern")) {
      const char* requested = (JSON.typeof(doc["pattern"]) == "string")
                                  ? (const char*)doc["pattern"] : "";
      if (!potaeto::parse_pattern(requested, &pattern)) {
        noteSerialActivity(false);  // a malformed led still counts as activity
        char msg[96];
        snprintf(msg, sizeof(msg), "Unknown pattern: %s", requested);
        n = potaeto::build_error_ack(id, msg, ack, sizeof(ack));
        sendLine(ack, n);
        return;
      }
    }

    int rr = manualLed.r, gg = manualLed.g, bb = manualLed.b;
    if (doc.hasOwnProperty("r") && JSON.typeof(doc["r"]) == "number") rr = (int)doc["r"];
    if (doc.hasOwnProperty("g") && JSON.typeof(doc["g"]) == "number") gg = (int)doc["g"];
    if (doc.hasOwnProperty("b") && JSON.typeof(doc["b"]) == "number") bb = (int)doc["b"];

    manualLed.r = constrain(rr, 0, 255);
    manualLed.g = constrain(gg, 0, 255);
    manualLed.b = constrain(bb, 0, 255);
    manualLed.pattern = pattern;

    noteSerialActivity(true);
    ledPatternStartMs = millis();
    applyManualLedFrame(ledPatternStartMs);   // apply before ACK
    n = potaeto::build_led_ack(id, manualLed, ack, sizeof(ack));
  } else {
```
Omitted numeric fields retain the previous applied value; the ACK always echoes the full applied state. Missing `pattern` retains the previous pattern. Unknown patterns error without changing state or starting a hold.

- [ ] **Step 4: Gate the status and sleep writes**

In `checkIdleTimeout()`, move the existing `uint32_t now = millis();` declaration to the top and add:
```cpp
  if (ledHold.active(now)) {
    lastActivityTime = now;
    return;
  }
```
Keep the existing `STATE_SLEEPING`/`STATE_ERROR` early returns and use the same `now` for the timeout comparison (do not declare a second `now`).

In `enterSleep()`, replace the unconditional LED-off with:
```cpp
  if (!ledHold.active(millis())) {
    setRGB(0, 0, 0);
  }
```

In `handleEvent()`, gate the IDLE timeout transition:
```cpp
      } else if (evt == EVT_IDLE_TIMEOUT) {
        if (!ledHold.active(millis())) {
          currentState = STATE_SLEEPING;
          enterSleep();
        }
      }
```

In `loop()`, replace the unconditional `updateStatusLED();` output step with:
```cpp
  uint32_t now = millis();
  if (ledHold.active(now)) {
    applyManualLedFrame(now);
  } else {
    updateStatusLED();
  }
```
Do not otherwise reorder the v2 output steps. `loop()` has no other `now` local, so this declaration is safe.

- [ ] **Step 5: Run all static tests**

Run:
```bash
python3 -m pytest firmware/table_robot_v2_potaeto/test/test_sketch_static.py -q
```
Expected: all pass.

- [ ] **Step 6: Run the native protocol tests again**

Run the Task 2 g++/test command. Expected: `OK 0 failures`.

- [ ] **Step 7: Compile**

Run the Task 3 compile command with a fresh `--build-path`. Expected: exit 0.

- [ ] **Step 8: Commit**

```bash
git add firmware/table_robot_v2_potaeto/table_robot_v2_potaeto.ino \
        firmware/table_robot_v2_potaeto/test/test_sketch_static.py
git commit -m "feat(firmware): apply LED commands with a five-minute manual hold"
```

---

### Task 6: Add a reproducible build script and record the artifact

**Files:**
- Create: `scripts/build-led-compat.sh`
- Modify: `firmware/table_robot_v2_potaeto/README.md`
- Test: the script's own assertions plus `bash -n`.

**Interfaces:**
- Consumes: the sketch directory and the build workstation toolchain.
- Produces: `firmware/table_robot_v2_potaeto/dist/table_robot_v2_potaeto.ino.bin`, `.elf`, and `manifest.txt`; prints `SIZE=`, `SHA256=`, `REPRODUCIBLE=`, `ARTIFACT=`.

- [ ] **Step 1: Prove the script does not exist**

Run:
```bash
test -x scripts/build-led-compat.sh
```
Expected: exit 1.

- [ ] **Step 2: Create `scripts/build-led-compat.sh` with this interface**

Environment (all optional except the config path):
```bash
ARDUINO_CLI_CONFIG   # required; path to the build workstation arduino-cli.yaml
ARDUINO_CLI          # default: $HOME/.local/bin/arduino-cli, fallback: arduino-cli
FQBN                 # default: arduino:mbed_nano:nano33ble
SKETCH               # default: firmware/table_robot_v2_potaeto
WORK                 # default: /tmp/opencode/fw-build-v2-potaeto
OUT                  # default: $SKETCH/dist
```

Behavior:
1. `set -euo pipefail`; fail with a clear message if the config, sketch, or CLI is missing.
2. Verify `Arduino_JSON 0.2.2` is installed via `arduino-cli lib list`.
3. Build twice with `SOURCE_DATE_EPOCH=1700000000` into `$WORK/a` and `$WORK/b` using:
```bash
"$ARDUINO_CLI" compile \
  --config-file "$ARDUINO_CLI_CONFIG" \
  --fqbn "$FQBN" \
  --build-path "$BUILD" \
  --warnings all --no-color \
  "$SKETCH"
```
4. Compare the two `.bin` SHA-256 values and print `REPRODUCIBLE=yes` or `REPRODUCIBLE=no`. Do not fail on `no`; the README must record it honestly.
5. Enforce `SIZE < 983040` and fail otherwise.
6. Copy `table_robot_v2_potaeto.ino.bin`, `table_robot_v2_potaeto.ino.elf`, and a `manifest.txt` to `$OUT` (create it). The manifest is one lowercase `key=value` per line: `sketch=`, `fqbn=`, `core=`, `arduino_cli=`, `gcc=`, `size=`, `sha256=`, `reproducible=`, `source_date_epoch=`, plus one `library=` line per library. It records the same values the script prints.
7. Print:
```text
SIZE=<bytes>
SHA256=<64 hex>
REPRODUCIBLE=yes|no
ARTIFACT=<absolute path to dist/table_robot_v2_potaeto.ino.bin>
```
8. Never copy or reference `with_bootloader`; explicitly refuse an input path whose name contains `with_bootloader`.

- [ ] **Step 3: Syntax-check and run the script**

Run:
```bash
bash -n scripts/build-led-compat.sh
ARDUINO_CLI_CONFIG=<arduino-cli.yaml> ./scripts/build-led-compat.sh
```
Expected: `bash -n` exits 0; the script prints the four lines above; `SIZE` is below 983040.

- [ ] **Step 4: Verify the recorded artifact**

Run:
```bash
sha256sum firmware/table_robot_v2_potaeto/dist/table_robot_v2_potaeto.ino.bin
grep -E '^(size|sha256|fqbn|core|arduino_cli|source_date_epoch)=' \
  firmware/table_robot_v2_potaeto/dist/manifest.txt
```
Expected: the hash matches the `SHA256=` line; the manifest contains every field.

- [ ] **Step 5: Document the build and append the verified build record**

In `firmware/table_robot_v2_potaeto/README.md`, add a `## Build` section with:
- Prerequisites: `arduino-cli` 1.5.1, `arduino:mbed_nano` 4.6.0, `arm-none-eabi-g++` 7-2017q4.
- Libraries: `ArduinoBLE 2.1.0`, `Arduino_HS300x 1.0.1`, `Arduino_LPS22HB 1.0.3`, `Arduino_APDS9960 1.0.4`, `Arduino_BMI270_BMM150 1.2.4`, `Servo 1.3.0`, `Arduino_JSON 0.2.2`.
- The exact install commands and compile command, using `<arduino-cli.yaml>` as the config placeholder.
- The test commands (native g++ and pytest).
- A `### Verified build` block with the actual `SIZE`, `SHA256`, `REPRODUCIBLE`, and tool/library versions from the manifest. If `REPRODUCIBLE=no`, state that the artifact hash is recorded but bit-identical rebuilds were not observed.

Add a `## Protocol v1` section with the command and ACK examples (wire values; this is an app-red request after the core's inversion):
```json
{"id":"cmd_ab12cd34","v":1,"cmd":"led","r":0,"g":255,"b":255,"pattern":"solid"}
{"id":"cmd_ab12cd34","v":1,"ok":true,"action":"led","r":0,"g":255,"b":255,"pattern":"solid"}
```
and this hold table:

| Input | Activity / wake | Starts or refreshes hold |
|---|---|---|
| `ping` | yes | no |
| `led`, valid fields | yes | yes, 5 minutes |
| `led`, unknown pattern | yes | no (returns `ok:false`) |
| unknown command | no | no |

- [ ] **Step 6: Commit**

```bash
git add scripts/build-led-compat.sh firmware/table_robot_v2_potaeto/README.md
git commit -m "build(firmware): reproducible v2-potaeto build and artifact record"
```
Do not commit `dist/` or the binaries.

---

### Task 7: Add the readback, backup, and gated flash runbook

**Files:**
- Create: `firmware/table_robot_v2_potaeto/FLASH_RUNBOOK.md`
- Test: grep-based section checks plus manual review.

**Interfaces:**
- Consumes: `dist/manifest.txt` (artifact hash/size) from Task 6; the known deployed artifact `dba42a66…`; the copied `bossac`.
- Produces: a runbook with a hard approval gate. It does not execute the flash.

- [ ] **Step 1: Prove the runbook does not exist**

Run:
```bash
test -f firmware/table_robot_v2_potaeto/FLASH_RUNBOOK.md
```
Expected: exit 1.

- [ ] **Step 2: Write the runbook with these exact sections and values**

**0. Preconditions**
- Build workstation has the Task 6 artifact; `dist/manifest.txt` has `SHA256`/`SIZE`.
- Core host: board enumerates as `2341:805a` (app) or `2341:005a` (bootloader); `/dev/ttyACM*` is `0666`; core service runs as a system or user unit.
- `bossac` 1.9.1-arduino2, 1114389 bytes, SHA-256
  `eacaa540abc78db5fc878987d2f8add2f4321fdd5b2d59662e9f696144814103`.
- Rollback image: `table_robot_v2.ino.bin`, 367296 bytes, SHA-256
  `dba42a664b3d52abe62677bbea5f71b666130a7456c038bbfc37080148739197`.
- App offset `0x10000`; bootloader `0x0–0xFFFF`; max app size `983040`.
- **Never** copy or write `table_robot_v2.ino.with_bootloader.bin`
  (`0bbfdae3…`, 432832 bytes).

**1. Copy the tool and images to the core host (approved tooling)**
```bash
# On the build workstation
BOSSRC="$HOME/.local/share/arduino/data/packages/arduino/tools/bossac/1.9.1-arduino2/bossac"
APP=firmware/table_robot_v2_potaeto/dist/table_robot_v2_potaeto.ino.bin
ROLLBACK=~/projects/robot-firmware/build/table_robot_v2/table_robot_v2.ino.bin
sha256sum "$BOSSRC" "$APP" "$ROLLBACK"
ssh <core-host> 'mkdir -p /tmp/opencode/led-compat'
scp "$BOSSRC" "$APP" "$ROLLBACK" <core-host>:/tmp/opencode/led-compat/
```
On the host:
```bash
mkdir -p /tmp/opencode/led-compat
cd /tmp/opencode/led-compat
sha256sum bossac table_robot_v2_potaeto.ino.bin table_robot_v2.ino.bin
chmod +x bossac
./bossac --help | grep -E -- '--read|--offset'
```
Expected: `bossac` hash `eacaa540…`; app hash equals the manifest; rollback hash `dba42a66…`; help lists `--read` and `--offset`.

**2. Capture the pre-flash baseline (read-only)**
```bash
curl -sS http://127.0.0.1:8010/v1/hardware/status | python3 -m json.tool
# Capture 20+ telemetry lines from the running core or raw serial; record the field set,
# `last_telemetry_at`, journal tail, and the current `protocol_version` (expected: null).
```

**3. Stop the core (required before touching the port)**
```bash
# Use the same scope that runs the unit.
systemctl --user stop potaeto-core        # or: sudo systemctl stop potaeto-core
systemctl --user is-active potaeto-core   # expect: inactive (or unknown for a system unit)
fuser -v /dev/ttyACM0                     # expect no output
```
If `fuser` shows a holder, do not continue.

**4. Read back the deployed app (read-only on the board)**
```bash
PORT=/dev/ttyACM0
stty -F "$PORT" 1200
for i in $(seq 1 15); do lsusb | grep -q '2341:005a' && break; sleep 1; done
lsusb | grep '2341:005a' || { echo "ABORT: bootloader not enumerated"; exit 1; }
PORT=$(ls -t /dev/ttyACM* | head -n1)

BOSSAC=/tmp/opencode/led-compat/bossac
OUT=/tmp/opencode/led-compat
"$BOSSAC" -d -U --port="$PORT" -i
"$BOSSAC" -d -U --port="$PORT" --read=16 --offset=0x0     "$OUT/probe-0x0.bin"
"$BOSSAC" -d -U --port="$PORT" --read=16 --offset=0x10000 "$OUT/probe-0x10000.bin"
xxd -g1 "$OUT/probe-0x0.bin"
xxd -g1 "$OUT/probe-0x10000.bin"
```
Expected for `probe-0x10000.bin`: first bytes `00 00 04 20 e1 64 05 00` (SP `0x20040000`, reset vector `0x000564e1`). The `0x0` probe must differ. **Abort** if the two probes are identical (offset ignored) or the app header is wrong.

Then:
```bash
"$BOSSAC" -d -U --port="$PORT" --read=367296 --offset=0x10000 "$OUT/v2-readback.bin"
sha256sum "$OUT/v2-readback.bin"
```
Expected: `dba42a664b3d52abe62677bbea5f71b666130a7456c038bbfc37080148739197`.
**Abort** on any other hash. Do not proceed with a best-effort restore.

Reset back to the app and restart the core for now:
```bash
"$BOSSAC" -d -U --port="$PORT" -R
systemctl --user start potaeto-core
```

**5. Hard approval gate — no write before this**

Send the owner exactly this evidence and wait for the reply:
```text
FLASH APPROVAL REQUEST — <date>
Artifact : table_robot_v2_potaeto.ino.bin
Size     : <SIZE> bytes (limit 983040)
SHA-256  : <SHA256 from manifest>
Toolchain: arduino-cli 1.5.1, arduino:mbed_nano 4.6.0, gcc 7-2017q4
Libraries: ArduinoBLE 2.1.0, Arduino_HS300x 1.0.1, Arduino_LPS22HB 1.0.3,
           Arduino_APDS9960 1.0.4, Arduino_BMI270_BMM150 1.2.4,
           Servo 1.3.0, Arduino_JSON 0.2.2
Readback : 367296 bytes @ 0x10000, SHA-256 <READBACK>
           [matches dba42a66… | MISMATCH — STOPPED]
Rollback : table_robot_v2.ino.bin, 367296 bytes, dba42a66…
Flash    : bossac 1.9.1-arduino2, app-only, bootloader untouched
Post     : ping v:1, LED red/green/off, 4 Hz telemetry, BLE/PIR/servo/display
Reply exactly: FLASH IT <first 12 hex of SHA256>
```
The flash step is authorized only by that reply. The same approval authorizes an automatic rollback in the same bootloader session if the post-write landing check fails (confirm this in the reply).

**6. Flash app-only and prove where it landed (authorized write)**

Use the exact `tools.bossac.upload.pattern` from
`~/.local/share/arduino/data/packages/arduino/hardware/mbed_nano/4.6.0/platform.txt`:
`"{path}/{cmd}" {upload.verbose} --port={serial.port.file} -U -i -e -w "{bin}" -R`.
Do **not** add `--offset` or `-b` to the write; this is the same operation a normal Arduino upload performs and preserves the bootloader. Do not reset yet.

```bash
# Core is stopped; board is in the bootloader (2341:005a).
PORT=$(ls -t /dev/ttyACM* | head -n1)
APP=/tmp/opencode/led-compat/table_robot_v2_potaeto.ino.bin
SIZE=$(stat -c %s "$APP")
[ "$SIZE" -lt 983040 ] || { echo "ABORT: size"; exit 1; }
"$BOSSAC" -d -U --port="$PORT" -i -e -w -v "$APP"
"$BOSSAC" -d -U --port="$PORT" --read="$SIZE" --offset=0x10000 /tmp/opencode/led-compat/post-write.bin
sha256sum /tmp/opencode/led-compat/post-write.bin
```
Expected: write/verify exits 0; the post-write readback hash equals the manifest `SHA256`. If the hash differs, do **not** reset into the app: immediately roll back in the same bootloader session:
```bash
"$BOSSAC" -d -U --port="$PORT" -i -e -w -v /tmp/opencode/led-compat/table_robot_v2.ino.bin
"$BOSSAC" -d -U --port="$PORT" --read=367296 --offset=0x10000 /tmp/opencode/led-compat/rollback-readback.bin
sha256sum /tmp/opencode/led-compat/rollback-readback.bin   # must be dba42a66…
"$BOSSAC" -d -U --port="$PORT" -R
```
Then stop and report.

If the landing check matches:
```bash
"$BOSSAC" -d -U --port="$PORT" -R
for i in $(seq 1 15); do lsusb | grep -q '2341:805a' && break; sleep 1; done
lsusb | grep '2341:805a' || { echo "ABORT: app did not enumerate"; exit 1; }
systemctl --user start potaeto-core
```
Expected: app enumerates as `2341:805a` within 15 s; the core starts.

**7. Abort and rollback conditions**
- Readback hash is not `dba42a66…`, or the offset probes are ambiguous → stop before the write.
- Artifact hash/size does not match the manifest, or the path contains `with_bootloader` → stop.
- `bossac` hash is not `eacaa540…` → stop.
- Bootloader does not enumerate within 15 s, or the port is held → stop.
- Write/verify is non-zero → stop; retry at most once, then roll back.
- Post-write readback does not match → roll back in the same session (above).
- App does not enumerate within 15 s after reset → roll back.
- No `ping` ACK within 10 s, or `protocol_version != 1` → roll back.
- LED ACK is true but there is no physical change after checking the enclosure → stop and decide with the owner.
- Missing `tempC`, `hum`, `mx/my/mz`, `acc`, `conf`, or `err`; telemetry outside 3.6–4.4 Hz; a >30 s gap; `t` resets (watchdog reboot); servo runaway; heat or smoke → roll back.
- Rollback uses the same app-only write with `table_robot_v2.ino.bin`, then verifies the readback hash `dba42a66…` and that telemetry returns. The v2 signature after rollback is `protocol_version:null` plus ping timeouts; that is expected.

- [ ] **Step 3: Check the runbook contains the required invariants**

Run:
```bash
RUNBOOK=firmware/table_robot_v2_potaeto/FLASH_RUNBOOK.md
grep -q 'dba42a664b3d52abe62677bbea5f71b666130a7456c038bbfc37080148739197' "$RUNBOOK"
grep -q 'eacaa540abc78db5fc878987d2f8add2f4321fdd5b2d59662e9f696144814103' "$RUNBOOK"
grep -q -- '--offset=0x10000' "$RUNBOOK"
grep -q 'with_bootloader' "$RUNBOOK"
grep -q 'FLASH IT' "$RUNBOOK"
grep -q 'Abort' "$RUNBOOK"
grep -q '983040' "$RUNBOOK"
```
Expected: all exit 0.

- [ ] **Step 4: Manual review — no write before the gate**

Read the runbook top to bottom and confirm:
- Every command before §6 is read-only on the board (`-r`, `-i`, `-R`) or host-local.
- §6 begins with "authorized write" and references the exact approval reply.
- The `with_bootloader` image is never an input.
- The post-write landing check compares the hash before any reset.

- [ ] **Step 5: Commit**

```bash
git add firmware/table_robot_v2_potaeto/FLASH_RUNBOOK.md
git commit -m "docs(firmware): add readback, backup, and gated flash runbook"
```

---

### Task 8: Add verification docs and point v3 to the compat sketch

**Files:**
- Create: `firmware/table_robot_v2_potaeto/VERIFICATION.md`
- Modify: `firmware/table_robot_v3/README.md`
- Test: doc checks plus the pre-flash commands that do not write flash.

**Interfaces:**
- Consumes: Tasks 1–7; the runbook's readback result; the core API at `127.0.0.1:8010`.
- Produces: pre-flash evidence and a post-flash acceptance checklist. Post-flash steps remain unchecked until the gate is passed.

- [ ] **Step 1: Write `VERIFICATION.md`**

Include these exact commands and expected results.

**A. Host-side, before any hardware**
```bash
g++ -std=c++17 -Wall -Wextra -Werror -I firmware/table_robot_v2_potaeto \
  firmware/table_robot_v2_potaeto/protocol.cpp \
  firmware/table_robot_v2_potaeto/test/test_protocol.cpp \
  -o /tmp/opencode/test_protocol -lm
/tmp/opencode/test_protocol
python3 -m pytest firmware/table_robot_v2_potaeto/test/test_sketch_static.py -q
```
Expected: `OK 0 failures`; all static tests pass.

**B. Build and artifact**
```bash
ARDUINO_CLI_CONFIG=<arduino-cli.yaml> ./scripts/build-led-compat.sh
```
Expected: `SIZE < 983040`, `SHA256` matches `dist/manifest.txt`.

**C. Pre-flash readback (read-only, allowed before the gate)**
Follow `FLASH_RUNBOOK.md` §3–§4. Expected: app header at `0x10000` is
`00 00 04 20 e1 64 05 00`; full readback SHA-256 is `dba42a66…`.
Record the port, `bossac -i` output, probe bytes, and readback hash in the maintenance log.

**D. Raw serial capture (core stopped, board in app mode)**

Use the core host's venv Python (pyserial is installed there):
```bash
PY=/opt/potaeto/apps/orchestrator/.venv/bin/python
PORT=/dev/ttyACM0
"$PY" - "$PORT" <<'PY'
import sys, time, json, serial
s = serial.Serial(sys.argv[1], 115200, timeout=1)
start = time.time()
frames = 0
keys = set()
last_t = None
while time.time() - start < 10.0:
    raw = s.readline()
    if not raw:
        continue
    line = raw.decode("utf-8", "replace").strip()
    if not line.startswith("{"):
        continue
    try:
        msg = json.loads(line)
    except ValueError:
        continue
    if "tempC" not in msg:
        continue
    frames += 1
    keys |= set(msg)
    if last_t is not None:
        assert msg["t"] > last_t, "t must increase"
    last_t = msg["t"]
s.close()
print(f"FRAMES={frames} KEYS={','.join(sorted(keys))}")
PY
```
Expected: `FRAMES` between 36 and 44 (4 Hz ±10 %); `KEYS` includes
`t,state,s,conf,imu,snd,prox,gest,r,g,b,a,ax,ay,az,gx,gy,gz,mx,my,mz,acc,tempC,hum,pressHpa,err`;
`t` strictly increases; `pressHpa` is below 200 (v2 prints kPa despite the name).

**E. Raw protocol ACKs (core stopped)**
```bash
"$PY" - "$PORT" <<'PY'
import sys, time, json, serial

port = sys.argv[1]
s = serial.Serial(port, 115200, timeout=0.2)

def send(payload, want, timeout=2.0):
    s.reset_input_buffer()
    s.write((json.dumps(payload, separators=(",", ":")) + "\n").encode())
    deadline = time.time() + timeout
    while time.time() < deadline:
        raw = s.readline().decode("utf-8", "replace").strip()
        if not raw.startswith("{"):
            continue
        print(raw)
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        if msg.get("id") == want:
            return msg
    raise SystemExit(f"no ACK for {want}")

try:
    send({"id":"cmd_hil_ping","v":1,"cmd":"ping"}, "cmd_hil_ping")
    send({"id":"cmd_hil_red","v":1,"cmd":"led","r":0,"g":255,"b":255,"pattern":"solid"}, "cmd_hil_red")
    send({"id":"cmd_hil_green","v":1,"cmd":"led","r":255,"g":0,"b":255,"pattern":"solid"}, "cmd_hil_green")
    send({"id":"cmd_hil_off","v":1,"cmd":"led","r":255,"g":255,"b":255,"pattern":"solid"}, "cmd_hil_off")
    send({"id":"cmd_hil_unknown","v":1,"cmd":"nod"}, "cmd_hil_unknown")
finally:
    s.close()
PY
```
Expected ACKs:
- ping: `{"id":"cmd_hil_ping","v":1,"ok":true,"result":"pong"}`
- red wire values: `r:0,g:255,b:255,pattern:"solid"`
- green wire values: `r:255,g:0,b:255`
- off: `r:255,g:255,b:255`
- unknown: `{"id":"cmd_hil_unknown","v":1,"ok":false,"error":"Unknown command: nod"}`

Then verify the LED is physically red → green → off. These wire values are already inverted; do not compare them to app values.

**F. Post-flash, core running**
```bash
systemctl --user start potaeto-core
curl -sS http://127.0.0.1:8010/v1/hardware/status | python3 -m json.tool
curl -sS -X POST http://127.0.0.1:8010/v1/hardware/led \
  -H 'content-type: application/json' \
  -d '{"r":255,"g":0,"b":0,"pattern":"solid"}' | python3 -m json.tool
```
Expected status: `connected:true`, `protocol_version:1`, `last_error:null`, `last_command_at` fresh,
`last_telemetry_at` fresh. Expected LED: `ok:true`, `acked:true`, `error:null`.
Send app red `(255,0,0)`, green `(0,255,0)`, off `(0,0,0)` and observe the physical LED each time.

Telemetry through the core (token from the paired device; never echo it):
```bash
curl -sS -H "Authorization: Bearer $POTAETO_DEVICE_TOKEN" \
  http://127.0.0.1:8010/v1/hardware/telemetry | python3 -m json.tool
```
Expected: `tempC`, `hum`, `raw.mx/my/mz`, `raw.acc`, `raw.conf`, `raw.err` present; `protocol_version:1`.

**G. Sleep/wake and hold timing**
1. Leave the board idle until telemetry reports `s":"SLEEPING"` (≥30 s). Send a raw `ping`; expect an ACK, `s":"IDLE"` within 1 s, and the status LED green. The ping does not hold, so it sleeps again ~30 s later.
2. Wait for `SLEEPING`, then send a raw red `led`. Expect wake + red + ACK. Record `t0`.
3. At `t0+30s`: LED still red; telemetry still 4 Hz.
4. At `t0+300s`: hold expires; status resumes (IDLE = green) within ~1 s.
5. At `t0+335s`: board is `SLEEPING` and the LED is off; `t` is still monotonic and greater than the pre-command value (no reboot).
6. Send a raw `ping` again; expect wake. This proves normal behavior resumed without a reboot.

**H. Regression checks**
- PIR: wave a hand; expect `prox`/`gest` and confidence changes, plus servo motion.
- Display: TM1637 digits change with state/confidence.
- BLE: `bluetoothctl scan on` shows `TableRobot`; the core's `ble_connected` remains `false` (custom service, unchanged from v2).
- Watchdog: 10 minutes with no `t` reset.
- No duplicate BLE rows: using `$POTAETO_DB_PATH`, `sqlite3 "$POTAETO_DB_PATH" "select count(*) from serial_events where event_type='ble_telemetry' and created_at > <flash_epoch>;"` returns 0.

**I. What cannot be tested before the flash**
- `Arduino_JSON` field extraction on real command lines (library code; covered by compile + static checks only).
- Wake-from-`SLEEPING`, hold expiry, and physical LED output.
- 4 Hz cadence, telemetry field presence, and `t` monotonicity on hardware.
- BLE/actuator/PIR/display/watchdog regressions.
- Bootloader enumeration, readback, and the flash itself.
- The core's end-to-end ACK correlation and `protocol_version:1`.

- [ ] **Step 2: Run the pre-flash checks that are possible now**

Run sections A and B exactly as written. Expected: native tests pass, static tests pass, build succeeds, artifact hash/size recorded. Do not run sections D–H until the board is available and the gate is passed.

- [ ] **Step 3: Add the v3 README pointer**

In `firmware/table_robot_v3/README.md`, immediately under the title, add:

```markdown
> **Deployed Legacy v2 robot:** do not flash this sketch on that robot. Use
> [`../../../firmware/table_robot_v2_potaeto/`](../../../firmware/table_robot_v2_potaeto/) for a v2-compatible
> image that ACKs `ping`/`led` and preserves the deployed telemetry.
```
Do not change any v3 code, protocol, or behavior.

- [ ] **Step 4: Check the docs exist and the pointer is present**

Run:
```bash
test -f firmware/table_robot_v2_potaeto/VERIFICATION.md
grep -q 'table_robot_v2_potaeto' firmware/table_robot_v3/README.md
grep -q 'What cannot be tested before the flash' firmware/table_robot_v2_potaeto/VERIFICATION.md
python3 -m pytest firmware/table_robot_v2_potaeto/test/test_sketch_static.py -q
```
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add firmware/table_robot_v2_potaeto/VERIFICATION.md \
        firmware/table_robot_v3/README.md
git commit -m "docs(firmware): add post-flash verification and point v3 to compat sketch"
```

- [ ] **Step 6: Stop at the physical gate**

Do not flash. Hand the owner the approval request from `FLASH_RUNBOOK.md` §5 with the real artifact hash, readback hash, and rollback hash. Post-flash sections D–H are executed only after the `FLASH IT …` reply.

---

## Self-Review Notes

- **Spec coverage:** new sketch/provenance (Task 1); bounded reader and protocol subset (Tasks 2–3); ping/led/wake (Tasks 3–4); hold and suppression (Task 5); reproducible build/artifact (Task 6); readback/backup/flash gate (Task 7); compile/static/readback/post-flash verification and v3 pointer (Task 8).
- **Deliberate decisions:** `Arduino_JSON` 0.2.2 is the dependency; unknown patterns are rejected with `ok:false` (not silently ACKed as in v3); a malformed `led` counts as activity but not as a hold; numeric fields omitted from `led` retain their previous applied value; ACKs are built with a bounded `snprintf`, not `JSON.stringify`, so the exact wire shape is host-tested.
- **Type consistency:** `LedState` wire values, `LedHold::note_serial_activity(uint32_t, bool)`, `LineBuffer::feed(char)`, and the builder return contract are identical across tasks.

## Open Questions (owner)

1. Confirm the board is a Nano 33 BLE Sense **Rev2** (HS3003/BMI270/BMM150) and whether the onboard RGB LED is visible in the enclosure. If it is hidden, the APDS `a/r/g/b` telemetry is indirect evidence only.
2. Confirm the flash window and who will send the `FLASH IT …` approval. No write occurs before it.
3. Confirm that installing `Arduino_JSON@0.2.2` on the **build workstation** only is approved now (the design approves this; confirm the workstation is the intended target).
4. If the pre-flash readback does not equal `dba42a66…`, the default is to stop. Confirm that an unverified restore is **not** authorized.
5. Confirm that the same flash approval authorizes an automatic rollback in the same bootloader session if the post-write landing hash does not match the new artifact.

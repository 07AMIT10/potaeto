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

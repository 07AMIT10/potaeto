/*
 * Potaeto (Anveshak) Table Robot Firmware v3
 * Hardware: Arduino Nano 33 BLE Sense Rev2
 * 
 * Features:
 * 1. Dual Wireless (BLE NUS) & Wired (USB Serial at 115200 baud) Comm.
 * 2. Nordic UART Service (NUS) UUIDs:
 *    - Service: 6E400001-B5A3-F393-E0A9-E50E24DCCA9E
 *    - RX (Write / WriteWithoutResponse): 6E400002-B5A3-F393-E0A9-E50E24DCCA9E
 *    - TX (Notify): 6E400003-B5A3-F393-E0A9-E50E24DCCA9E
 * 3. 3-DOF Cubic-Ease Servo Controller:
 *    - Pin D9: Head Pitch / Tilt (Nod)
 *    - Pin D10: Base Yaw / Pan
 *    - Pin D11: Expressive Arm (Wave)
 * 4. Passive Piezo Melody Driver (pin D12):
 *    - play_chime (startup, alert, curious, happy, success, ping)
 * 5. Active-Low RGB Affective Lighting:
 *    - LEDR, LEDG, LEDB (0 = full bright, 255 = off)
 *    - Cognitive States: listening, thinking, speaking, alert, curious, idle
 * 6. Telemetry Stream:
 *    - Emits JSON telemetry with s_pan, s_tilt, s_wave, robot_state
 */

#include <ArduinoBLE.h>
#include <Servo.h>
#include <Arduino_JSON.h>

// --- Pin Definitions ---
#define PIN_SERVO_PITCH 9   // Head Pitch / Tilt (Nod)
#define PIN_SERVO_YAW   10  // Base Yaw / Pan
#define PIN_SERVO_WAVE  11  // Expressive Arm (Wave)
#define PIN_BUZZER      12  // Passive Piezo Buzzer

#ifndef LEDR
#define LEDR 22
#endif
#ifndef LEDG
#define LEDG 23
#endif
#ifndef LEDB
#define LEDB 24
#endif

// --- Nordic UART Service (NUS) UUIDs ---
const char* BLE_SERVICE_NUS_UUID = "6E400001-B5A3-F393-E0A9-E50E24DCCA9E";
const char* BLE_CHAR_RX_UUID     = "6E400002-B5A3-F393-E0A9-E50E24DCCA9E";
const char* BLE_CHAR_TX_UUID     = "6E400003-B5A3-F393-E0A9-E50E24DCCA9E";

BLEService nusService(BLE_SERVICE_NUS_UUID);
BLECharacteristic nusRxChar(BLE_CHAR_RX_UUID, BLEWrite | BLEWriteWithoutResponse, 244);
BLECharacteristic nusTxChar(BLE_CHAR_TX_UUID, BLENotify, 244);

// --- Servos ---
Servo servoPitch;
Servo servoYaw;
Servo servoWave;

struct ServoEasing {
  int currentAngle;
  int startAngle;
  int targetAngle;
  unsigned long startTime;
  unsigned long duration;
  bool isMoving;
};

ServoEasing pitchState = {90, 90, 90, 0, 0, false};
ServoEasing yawState   = {90, 90, 90, 0, 0, false};
ServoEasing waveState  = {30, 30, 30, 0, 0, false};

// Gesture Sequence Tracking
enum GestureType { GESTURE_NONE, GESTURE_NOD, GESTURE_WAVE };
GestureType activeGesture = GESTURE_NONE;
int gestureStep = 0;
int gestureCount = 0;
int gestureTargetCount = 1;
int gestureAngleParam = 25;
unsigned long gestureDurationParam = 400;

// Cognitive Robot State & Affective Lighting
String currentRobotState = "idle";
int ledR = 255; // 255 = off (active low)
int ledG = 255;
int ledB = 255;
String ledPattern = "solid";
unsigned long patternStartTime = 0;

// Musical Notes (Hz)
#define NOTE_C4  262
#define NOTE_D4  294
#define NOTE_E4  330
#define NOTE_F4  349
#define NOTE_G4  392
#define NOTE_A4  440
#define NOTE_B4  494
#define NOTE_C5  523
#define NOTE_D5  587
#define NOTE_E5  659
#define NOTE_G5  784
#define NOTE_A5  880
#define NOTE_B5  988
#define NOTE_C6  1047
#define NOTE_D6  1175
#define NOTE_E6  1319

// Chime Playback State
struct NoteStep {
  int freq;
  int durationMs;
};
const int MAX_CHIME_NOTES = 8;
NoteStep activeMelody[MAX_CHIME_NOTES];
int melodyLength = 0;
int currentNoteIndex = 0;
unsigned long noteStartTime = 0;
bool isPlayingMelody = false;

// Serial & BLE Buffering
String serialInputBuffer = "";
String bleInputBuffer = "";
unsigned long lastTelemetryTime = 0;
const unsigned long TELEMETRY_INTERVAL_MS = 500;

// --- Cubic Easing-in-out Math ---
float cubicEaseInOut(float t) {
  if (t <= 0.0f) return 0.0f;
  if (t >= 1.0f) return 1.0f;
  return (t < 0.5f) ? (4.0f * t * t * t) : (1.0f - pow(-2.0f * t + 2.0f, 3.0f) / 2.0f);
}

void startServoMove(ServoEasing &s, int target, unsigned long durationMs) {
  target = constrain(target, 0, 180);
  s.startAngle = s.currentAngle;
  s.targetAngle = target;
  s.startTime = millis();
  s.duration = durationMs > 0 ? durationMs : 10;
  s.isMoving = true;
}

void updateServo(Servo &servo, ServoEasing &s) {
  if (!s.isMoving) return;
  unsigned long now = millis();
  float t = (float)(now - s.startTime) / (float)s.duration;
  if (t >= 1.0f) {
    s.currentAngle = s.targetAngle;
    s.isMoving = false;
  } else {
    float ease = cubicEaseInOut(t);
    s.currentAngle = s.startAngle + (int)round((s.targetAngle - s.startAngle) * ease);
  }
  servo.write(constrain(s.currentAngle, 0, 180));
}

// --- Active-Low RGB Affective Lighting ---
void setRgbRaw(int r, int g, int b) {
  // Active low: 0 is full brightness, 255 is off
  analogWrite(LEDR, constrain(r, 0, 255));
  analogWrite(LEDG, constrain(g, 0, 255));
  analogWrite(LEDB, constrain(b, 0, 255));
}

void applyCognitiveState(const String &st) {
  currentRobotState = st;
  patternStartTime = millis();
  if (st == "listening") {
    // Soft cyan / emerald
    ledR = 255;      // Inverted: 0 soft red
    ledG = 255 - 200; // Bright green
    ledB = 255 - 255; // Full blue
    ledPattern = "solid";
  } else if (st == "thinking") {
    // Deep indigo / violet breathe
    ledR = 255 - 120;
    ledG = 255;
    ledB = 255 - 255;
    ledPattern = "breathe";
  } else if (st == "speaking") {
    // Warm amber / gold pulse
    ledR = 255 - 255;
    ledG = 255 - 160;
    ledB = 255;
    ledPattern = "blink";
  } else if (st == "alert") {
    // Urgent red strobe
    ledR = 255 - 255;
    ledG = 255;
    ledB = 255;
    ledPattern = "blink";
  } else if (st == "curious") {
    // Playful magenta
    ledR = 255 - 220;
    ledG = 255 - 80;
    ledB = 255 - 200;
    ledPattern = "solid";
  } else { // idle
    // Soft amber/green breathe
    ledR = 255 - 40;
    ledG = 255 - 160;
    ledB = 255 - 60;
    ledPattern = "breathe";
  }
}

void updateLighting() {
  if (ledPattern == "solid") {
    setRgbRaw(ledR, ledG, ledB);
  } else if (ledPattern == "breathe") {
    float phase = (millis() - patternStartTime) / 1000.0f * 3.14159f;
    float factor = 0.3f + 0.7f * (0.5f + 0.5f * sin(phase));
    // Interpolate towards 255 (off)
    int r = 255 - (int)((255 - ledR) * factor);
    int g = 255 - (int)((255 - ledG) * factor);
    int b = 255 - (int)((255 - ledB) * factor);
    setRgbRaw(r, g, b);
  } else if (ledPattern == "blink") {
    bool on = ((millis() / 250) % 2) == 0;
    if (on) setRgbRaw(ledR, ledG, ledB);
    else setRgbRaw(255, 255, 255);
  }
}

// --- Piezo Tone Melody Driver ---
void playChime(const String &melody) {
  melodyLength = 0;
  currentNoteIndex = 0;
  if (melody == "startup") {
    activeMelody[0] = {NOTE_C5, 80};
    activeMelody[1] = {NOTE_E5, 80};
    activeMelody[2] = {NOTE_G5, 100};
    activeMelody[3] = {NOTE_C6, 200};
    melodyLength = 4;
  } else if (melody == "alert") {
    activeMelody[0] = {NOTE_A5, 100};
    activeMelody[1] = {NOTE_D6, 100};
    activeMelody[2] = {NOTE_A5, 100};
    activeMelody[3] = {NOTE_D6, 180};
    melodyLength = 4;
  } else if (melody == "curious") {
    activeMelody[0] = {NOTE_G4, 90};
    activeMelody[1] = {NOTE_C5, 90};
    activeMelody[2] = {NOTE_E5, 110};
    activeMelody[3] = {NOTE_B5, 220};
    melodyLength = 4;
  } else if (melody == "happy") {
    activeMelody[0] = {NOTE_E5, 70};
    activeMelody[1] = {NOTE_G5, 70};
    activeMelody[2] = {NOTE_A5, 90};
    activeMelody[3] = {NOTE_C6, 120};
    activeMelody[4] = {NOTE_G5, 180};
    melodyLength = 5;
  } else if (melody == "success") {
    activeMelody[0] = {NOTE_C5, 90};
    activeMelody[1] = {NOTE_G5, 90};
    activeMelody[2] = {NOTE_E6, 140};
    activeMelody[3] = {NOTE_C6, 240};
    melodyLength = 4;
  } else { // default "ping"
    activeMelody[0] = {NOTE_E6, 60};
    activeMelody[1] = {NOTE_B5, 140};
    melodyLength = 2;
  }
  isPlayingMelody = true;
  noteStartTime = millis();
  tone(PIN_BUZZER, activeMelody[0].freq, activeMelody[0].durationMs);
}

void updateMelody() {
  if (!isPlayingMelody || melodyLength == 0) return;
  unsigned long now = millis();
  if (now - noteStartTime >= (unsigned long)activeMelody[currentNoteIndex].durationMs + 20) {
    currentNoteIndex++;
    if (currentNoteIndex < melodyLength) {
      noteStartTime = now;
      tone(PIN_BUZZER, activeMelody[currentNoteIndex].freq, activeMelody[currentNoteIndex].durationMs);
    } else {
      isPlayingMelody = false;
      noTone(PIN_BUZZER);
    }
  }
}

// --- Gesture Sequencer ---
void triggerNod(int count, int angle, unsigned long durationMs) {
  activeGesture = GESTURE_NOD;
  gestureTargetCount = count > 0 ? count : 1;
  gestureCount = 0;
  gestureStep = 0;
  gestureAngleParam = angle > 0 ? angle : 25;
  gestureDurationParam = durationMs > 0 ? durationMs : 400;
  // Step 0: pitch down from neutral 90
  startServoMove(pitchState, 90 - gestureAngleParam, gestureDurationParam / 2);
}

void triggerWave(int count, unsigned long durationMs) {
  activeGesture = GESTURE_WAVE;
  gestureTargetCount = count > 0 ? count : 3;
  gestureCount = 0;
  gestureStep = 0;
  gestureDurationParam = durationMs > 0 ? durationMs : 800;
  // Step 0: arm moves up to 120 deg
  startServoMove(waveState, 120, gestureDurationParam / (gestureTargetCount * 2));
}

void updateGestures() {
  if (activeGesture == GESTURE_NOD) {
    if (!pitchState.isMoving) {
      if (gestureStep == 0) {
        // Step 1: pitch back to 90
        gestureStep = 1;
        startServoMove(pitchState, 90, gestureDurationParam / 2);
      } else {
        gestureCount++;
        if (gestureCount < gestureTargetCount) {
          gestureStep = 0;
          startServoMove(pitchState, 90 - gestureAngleParam, gestureDurationParam / 2);
        } else {
          activeGesture = GESTURE_NONE;
        }
      }
    }
  } else if (activeGesture == GESTURE_WAVE) {
    if (!waveState.isMoving) {
      unsigned long halfStepDuration = gestureDurationParam / (gestureTargetCount * 2);
      if (gestureStep == 0) {
        // Step 1: arm moves to 35 deg
        gestureStep = 1;
        startServoMove(waveState, 35, halfStepDuration);
      } else {
        gestureCount++;
        if (gestureCount < gestureTargetCount) {
          gestureStep = 0;
          startServoMove(waveState, 120, halfStepDuration);
        } else {
          // Return arm to rest 30 deg
          startServoMove(waveState, 30, 200);
          activeGesture = GESTURE_NONE;
        }
      }
    }
  }
}

// --- Message Transmission (USB Serial & BLE NUS) ---
void sendResponse(const String &jsonLine) {
  String out = jsonLine;
  if (!out.endsWith("\n")) out += "\n";
  
  // 1. USB Serial
  Serial.print(out);

  // 2. BLE NUS TX Notification (in MTU-safe chunks if needed)
  if (BLE.connected() && nusTxChar.subscribed()) {
    int len = out.length();
    int offset = 0;
    while (offset < len) {
      int chunk = min(len - offset, 240);
      nusTxChar.writeValue((const uint8_t*)(out.c_str() + offset), chunk);
      offset += chunk;
    }
  }
}

// --- Protocol v1 Command Handling ---
void handleCommand(const String &line) {
  JSONVar doc = JSON.parse(line);
  if (JSON.typeof(doc) == "undefined") return;

  String cmdId = "";
  if (doc.hasOwnProperty("id")) {
    cmdId = (const char*)doc["id"];
  }
  String cmd = "";
  if (doc.hasOwnProperty("cmd")) {
    cmd = (const char*)doc["cmd"];
  }

  JSONVar res;
  res["id"] = cmdId;
  res["v"] = 1;
  res["ok"] = true;

  if (cmd == "ping") {
    res["result"] = "pong";
  } else if (cmd == "nod") {
    int count = doc.hasOwnProperty("count") ? (int)doc["count"] : 1;
    int angle = doc.hasOwnProperty("angle") ? (int)doc["angle"] : 25;
    int duration = doc.hasOwnProperty("duration_ms") ? (int)doc["duration_ms"] : 400;
    triggerNod(count, angle, duration);
    res["action"] = "nod";
  } else if (cmd == "wave") {
    int count = doc.hasOwnProperty("count") ? (int)doc["count"] : 3;
    int duration = doc.hasOwnProperty("duration_ms") ? (int)doc["duration_ms"] : 800;
    triggerWave(count, duration);
    res["action"] = "wave";
  } else if (cmd == "look_at" || cmd == "pan") {
    int pan = doc.hasOwnProperty("pan") ? (int)doc["pan"] : yawState.currentAngle;
    int tilt = doc.hasOwnProperty("tilt") ? (int)doc["tilt"] : pitchState.currentAngle;
    int duration = doc.hasOwnProperty("duration_ms") ? (int)doc["duration_ms"] : 500;
    startServoMove(yawState, pan, duration);
    startServoMove(pitchState, tilt, duration);
    res["action"] = "look_at";
    res["pan"] = pan;
    res["tilt"] = tilt;
  } else if (cmd == "express") {
    String st = doc.hasOwnProperty("state") ? (const char*)doc["state"] : "idle";
    applyCognitiveState(st);
    if (st == "curious") {
      playChime("curious");
    } else if (st == "alert") {
      playChime("alert");
    }
    res["action"] = "express";
    res["state"] = st;
  } else if (cmd == "chime") {
    String melody = doc.hasOwnProperty("melody") ? (const char*)doc["melody"] : "ping";
    if (doc.hasOwnProperty("name")) melody = (const char*)doc["name"];
    playChime(melody);
    res["action"] = "chime";
    res["melody"] = melody;
  } else if (cmd == "led") {
    if (doc.hasOwnProperty("r")) ledR = (int)doc["r"];
    if (doc.hasOwnProperty("g")) ledG = (int)doc["g"];
    if (doc.hasOwnProperty("b")) ledB = (int)doc["b"];
    if (doc.hasOwnProperty("pattern")) ledPattern = (const char*)doc["pattern"];
    res["action"] = "led";
  } else {
    res["ok"] = false;
    res["error"] = "Unknown command: " + cmd;
  }

  sendResponse(JSON.stringify(res));
}

// --- Periodic Telemetry ---
void sendTelemetry() {
  JSONVar t;
  t["evt"] = "telemetry";
  t["v"] = 1;
  t["s_pan"] = yawState.currentAngle;
  t["s_tilt"] = pitchState.currentAngle;
  t["s_wave"] = waveState.currentAngle;
  t["is_waving"] = (activeGesture == GESTURE_WAVE);
  t["robot_state"] = currentRobotState;

  // Placeholder sensor readings (compatible with HTS221/LPS22HB/APDS-9960)
  t["tempC"] = 24.5;
  t["hum"] = 45.0;
  t["pressHpa"] = 1013.2;
  t["sound"] = 42;
  t["prox"] = 0;
  t["light"] = 120;

  sendResponse(JSON.stringify(t));
}

// --- Setup & Main Loop ---
void setup() {
  Serial.begin(115200);

  // Initialize Active-Low RGB LEDs (Off by default)
  pinMode(LEDR, OUTPUT);
  pinMode(LEDG, OUTPUT);
  pinMode(LEDB, OUTPUT);
  setRgbRaw(255, 255, 255);

  pinMode(PIN_BUZZER, OUTPUT);

  // Attach Servos and go to neutral positions
  servoPitch.attach(PIN_SERVO_PITCH);
  servoYaw.attach(PIN_SERVO_YAW);
  servoWave.attach(PIN_SERVO_WAVE);

  servoPitch.write(pitchState.currentAngle);
  servoYaw.write(yawState.currentAngle);
  servoWave.write(waveState.currentAngle);

  // Initialize BLE Nordic UART Service
  if (BLE.begin()) {
    BLE.setLocalName("Potaeto-Robot");
    BLE.setDeviceName("Potaeto-Robot");
    BLE.setAdvertisedService(nusService);
    nusService.addCharacteristic(nusRxChar);
    nusService.addCharacteristic(nusTxChar);
    BLE.addService(nusService);
    BLE.advertise();
  }

  // Startup Chime and Affective State
  applyCognitiveState("idle");
  playChime("startup");
}

void loop() {
  BLE.poll();

  // 1. Check incoming USB Serial characters
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\n' || c == '\r') {
      serialInputBuffer.trim();
      if (serialInputBuffer.length() > 0) {
        handleCommand(serialInputBuffer);
        serialInputBuffer = "";
      }
    } else {
      serialInputBuffer += c;
    }
  }

  // 2. Check incoming BLE NUS packets
  if (nusRxChar.written()) {
    int len = nusRxChar.valueLength();
    const uint8_t* val = nusRxChar.value();
    for (int i = 0; i < len; i++) {
      char c = (char)val[i];
      if (c == '\n' || c == '\r') {
        bleInputBuffer.trim();
        if (bleInputBuffer.length() > 0) {
          handleCommand(bleInputBuffer);
          bleInputBuffer = "";
        }
      } else {
        bleInputBuffer += c;
      }
    }
  }

  // 3. Update Actuators, Lighting & Sound
  updateServo(servoPitch, pitchState);
  updateServo(servoYaw, yawState);
  updateServo(servoWave, waveState);
  updateGestures();
  updateLighting();
  updateMelody();

  // 4. Send Periodic Telemetry
  unsigned long now = millis();
  if (now - lastTelemetryTime >= TELEMETRY_INTERVAL_MS) {
    lastTelemetryTime = now;
    sendTelemetry();
  }
}

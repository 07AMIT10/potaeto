/******************************************************************************
 * TABLE ROBOT FIRMWARE v2.0 - ENHANCED EDITION
 * ============================================================================
 * 
 * Platform: Arduino Nano 33 BLE Sense Rev2
 * 
 * NEW FEATURES IN V2:
 * - Sound detection via PDM microphone (clap/knock detection)
 * - BLE telemetry & remote control
 * - Interrupt-driven PIR (power efficient)
 * - Gesture detection via APDS9960
 * - Multi-sensor fusion with confidence scoring
 * - Power management (sleep modes)
 * - Watchdog timer for reliability
 * - Smooth servo motion (ease-in/ease-out)
 * - Fixed-point math optimization
 * - Multiple reaction modes
 * 
 * HARDWARE UTILIZATION:
 * - IMU (BMI270) - stability detection
 * - Microphone (PDM) - sound events
 * - Gesture sensor (APDS9960) - proximity & gestures
 * - BLE (nRF52840) - wireless control
 * - PIR sensor - motion detection
 * - Servo - physical reaction
 * - TM1637 - status display
 * 
 *****************************************************************************/

#include <Arduino_BMI270_BMM150.h>
#include <Arduino_APDS9960.h>
#include <Arduino_HS300x.h>
#include <Arduino_LPS22HB.h>
#include <PDM.h>
#include <ArduinoBLE.h>
#include <Servo.h>
#include <mbed.h>
#include <Arduino_JSON.h>
#include "protocol.h"

// =============================================================================
// PIN CONFIGURATION
// =============================================================================

#define PIN_TM_CLK    2
#define PIN_TM_DIO    3
#define PIN_PIR       4
#define PIN_SERVO     6
#define PIN_LED_R     22    // Built-in RGB LED
#define PIN_LED_G     23
#define PIN_LED_B     24

// =============================================================================
// COMPILE-TIME CONFIGURATION
// =============================================================================

#define ENABLE_BLE           1
#define ENABLE_SOUND         1
#define ENABLE_GESTURE       1
#define ENABLE_POWER_MGMT    1
#define ENABLE_WATCHDOG      1
#define ENABLE_TELEMETRY     1   // JSON telemetry over Serial
#define ENABLE_ENV_SENSORS   1   // HS300x temp/humidity + LPS22HB pressure
#define TELEMETRY_INTERVAL_MS 250 // 4 Hz

// =============================================================================
// POTAETO PROTOCOL v1 (ADDITIVE LAYER)
// =============================================================================

#define SERIAL_BYTES_PER_LOOP 256

potaeto::LineBuffer serialLines;

// =============================================================================
// TIMING CONSTANTS (OPTIMIZED)
// =============================================================================

#define IMU_WINDOW_SIZE       8     // Power of 2 for fast modulo
#define IMU_WINDOW_MASK       0x07  // Fast modulo: index & MASK
#define STABILITY_THRESHOLD_FP 30   // Fixed-point: 0.03 * 1000

#define PIR_DEBOUNCE_MS       500
#define COOLDOWN_MS           2000
#define DISPLAY_UPDATE_MS     250
#define SOUND_THRESHOLD       1000  // ADC units
#define SOUND_COOLDOWN_MS     300   // Prevent double-trigger
#define GESTURE_COOLDOWN_MS   500

#define SERVO_HOME            0
#define SERVO_REACT           90
#define SERVO_WAVE_MIN        45
#define SERVO_WAVE_MAX        135
#define SERVO_STEP_DELAY_MS   15    // For smooth motion

#define IDLE_TIMEOUT_MS       30000 // Sleep after 30s idle
#define WATCHDOG_TIMEOUT_MS   8000

// =============================================================================
// FIXED-POINT MATH MACROS (OPTIMIZATION)
// =============================================================================

#define FP_SCALE      1000
#define FLOAT_TO_FP(x) ((int32_t)((x) * FP_SCALE))
#define FP_TO_FLOAT(x) ((float)(x) / FP_SCALE)
#define FP_MUL(a, b)   (((a) * (b)) / FP_SCALE)

// =============================================================================
// BIT-PACKED EVENT SYSTEM (MEMORY OPTIMIZATION)
// =============================================================================

// Event types packed into 4 bits (0-15)
enum EventType : uint8_t {
  EVT_NONE = 0,
  EVT_BOOT_OK,
  EVT_BOOT_FAIL,
  EVT_PIR_MOTION,
  EVT_IMU_STABLE,
  EVT_IMU_MOVING,
  EVT_MOTION_CONFIRMED,
  EVT_MOTION_REJECTED,
  EVT_REACTION_DONE,
  EVT_COOLDOWN_DONE,
  EVT_SOUND_DETECTED,     // NEW: Sound event
  EVT_GESTURE_DETECTED,   // NEW: Gesture event
  EVT_BLE_COMMAND,        // NEW: BLE command
  EVT_IDLE_TIMEOUT,       // NEW: Power management
  EVT_SYSTEM_FAULT
};

// Bit-packed event: 4 bits type + 12 bits timestamp delta (saves RAM)
struct PackedEvent {
  uint16_t data;  // [15:12] = type, [11:0] = timestamp_delta
};

#define PACK_EVENT(type, delta) ((((uint16_t)(type) & 0x0F) << 12) | ((delta) & 0x0FFF))
#define UNPACK_TYPE(data)       ((EventType)(((data) >> 12) & 0x0F))
#define UNPACK_DELTA(data)      ((data) & 0x0FFF)

// Event queue with power-of-2 size for fast operations
#define EVENT_QUEUE_SIZE  8
#define EVENT_QUEUE_MASK  0x07

PackedEvent eventQueue[EVENT_QUEUE_SIZE];
volatile uint8_t evtHead = 0;
volatile uint8_t evtTail = 0;
uint32_t lastEventTime = 0;
uint8_t overflowCount = 0;

bool pushEvent(EventType type) {
  uint8_t next = (evtHead + 1) & EVENT_QUEUE_MASK;
  if (next == evtTail) {
    overflowCount++;
    return false;
  }
  uint32_t now = millis();
  uint16_t delta = min((uint32_t)0x0FFF, now - lastEventTime);
  eventQueue[evtHead].data = PACK_EVENT(type, delta);
  lastEventTime = now;
  evtHead = next;
  return true;
}

bool popEvent(EventType &type, uint16_t &delta) {
  if (evtHead == evtTail) return false;
  type = UNPACK_TYPE(eventQueue[evtTail].data);
  delta = UNPACK_DELTA(eventQueue[evtTail].data);
  evtTail = (evtTail + 1) & EVENT_QUEUE_MASK;
  return true;
}

// =============================================================================
// FSM WITH EXTENDED STATES
// =============================================================================

enum RobotState : uint8_t {
  STATE_BOOT = 0,
  STATE_IDLE,
  STATE_ALERT,      // Brief validation
  STATE_REACTING,
  STATE_COOLDOWN,
  STATE_WAVING,     // NEW: Gesture response
  STATE_LISTENING,  // NEW: Sound response
  STATE_SLEEPING,   // NEW: Power save
  STATE_ERROR
};

enum ReactionMode : uint8_t {
  MODE_NORMAL = 0,
  MODE_WAVE,
  MODE_NOD,
  MODE_ALERT_BEEP
};

RobotState currentState = STATE_BOOT;
RobotState previousState = STATE_BOOT;
EventType lastEvent = EVT_NONE;
ReactionMode reactionMode = MODE_NORMAL;
uint8_t errorCode = 0;
uint8_t motionConfidence = 0;  // 0-100

// =============================================================================
// SENSOR DATA STRUCTURES
// =============================================================================

// IMU using fixed-point
int32_t accWindowFP[IMU_WINDOW_SIZE];
uint8_t accIndex = 0;
uint8_t accFillCount = 0;
bool imuStable = true;

// Full-spectrum telemetry channels
float teleAx = 0.0f, teleAy = 0.0f, teleAz = 1.0f;
float teleGx = 0.0f, teleGy = 0.0f, teleGz = 0.0f;
float teleMx = 0.0f, teleMy = 0.0f, teleMz = 0.0f;
int teleColorR = -1, teleColorG = -1, teleColorB = -1, teleColorA = -1;
int teleProx = -1;

// Sound detection
volatile bool soundDetected = false;
volatile int16_t soundLevel = 0;
int16_t soundBuffer[256];
volatile int soundSampleCount = 0;
uint32_t lastSoundTrigger = 0;

// Gesture detection
int lastGesture = -1;
uint32_t lastGestureTrigger = 0;

// PIR with interrupt
volatile bool pirTriggered = false;
volatile uint32_t pirTriggerTime = 0;
uint32_t lastPIRProcess = 0;

// Power management
uint32_t lastActivityTime = 0;
potaeto::LedHold ledHold;

// =============================================================================
// BLE SERVICE DEFINITION
// =============================================================================

#if ENABLE_BLE
BLEService robotService("19B10000-E8F2-537E-4F6C-D104768A1214");

// Characteristics
BLEByteCharacteristic stateChar("19B10001-E8F2-537E-4F6C-D104768A1214", BLERead | BLENotify);
BLEByteCharacteristic commandChar("19B10002-E8F2-537E-4F6C-D104768A1214", BLEWrite);
BLEByteCharacteristic modeChar("19B10003-E8F2-537E-4F6C-D104768A1214", BLERead | BLEWrite);
BLEByteCharacteristic confidenceChar("19B10004-E8F2-537E-4F6C-D104768A1214", BLERead | BLENotify);

void onBLECommand(BLEDevice central, BLECharacteristic characteristic) {
  uint8_t cmd = commandChar.value();
  
  switch (cmd) {
    case 0x01:  // Force react
      pushEvent(EVT_MOTION_CONFIRMED);
      break;
    case 0x02:  // Reset to idle
      currentState = STATE_IDLE;
      break;
    case 0x03:  // Wave
      reactionMode = MODE_WAVE;
      pushEvent(EVT_MOTION_CONFIRMED);
      break;
    case 0x04:  // Sleep
      pushEvent(EVT_IDLE_TIMEOUT);
      break;
    case 0x05:  // Wake
      if (currentState == STATE_SLEEPING) {
        currentState = STATE_IDLE;
      }
      break;
  }
  
  lastActivityTime = millis();
}
#endif

// =============================================================================
// TM1637 OPTIMIZED DRIVER
// =============================================================================

const uint8_t PROGMEM digitToSegment[] = {
  0b00111111, 0b00000110, 0b01011011, 0b01001111,
  0b01100110, 0b01101101, 0b01111101, 0b00000111,
  0b01111111, 0b01101111
};

// Animation segments for display effects
const uint8_t PROGMEM animFrames[][4] = {
  {0x01, 0x01, 0x01, 0x01},  // Top
  {0x02, 0x02, 0x02, 0x02},  // Right top
  {0x04, 0x04, 0x04, 0x04},  // Right bottom
  {0x08, 0x08, 0x08, 0x08},  // Bottom
  {0x10, 0x10, 0x10, 0x10},  // Left bottom
  {0x20, 0x20, 0x20, 0x20},  // Left top
};

uint8_t lastDisplaySegs[4] = {0, 0, 0, 0};

inline void tmBitDelay() { delayMicroseconds(2); }

void tmStart() {
  digitalWrite(PIN_TM_DIO, HIGH); tmBitDelay();
  digitalWrite(PIN_TM_CLK, HIGH); tmBitDelay();
  digitalWrite(PIN_TM_DIO, LOW);  tmBitDelay();
  digitalWrite(PIN_TM_CLK, LOW);  tmBitDelay();
}

void tmStop() {
  digitalWrite(PIN_TM_CLK, LOW);  tmBitDelay();
  digitalWrite(PIN_TM_DIO, LOW);  tmBitDelay();
  digitalWrite(PIN_TM_CLK, HIGH); tmBitDelay();
  digitalWrite(PIN_TM_DIO, HIGH); tmBitDelay();
}

void tmWriteByte(uint8_t b) {
  for (uint8_t i = 0; i < 8; i++) {
    digitalWrite(PIN_TM_CLK, LOW);
    digitalWrite(PIN_TM_DIO, b & 0x01);
    tmBitDelay();
    digitalWrite(PIN_TM_CLK, HIGH);
    tmBitDelay();
    b >>= 1;
  }
  // ACK
  digitalWrite(PIN_TM_CLK, LOW);
  pinMode(PIN_TM_DIO, INPUT_PULLUP);
  tmBitDelay();
  digitalWrite(PIN_TM_CLK, HIGH);
  tmBitDelay();
  digitalWrite(PIN_TM_CLK, LOW);
  pinMode(PIN_TM_DIO, OUTPUT);
}

// Optimized: Only update changed segments
void tmDisplayUpdate(const uint8_t segs[4], bool force = false) {
  bool changed = force;
  for (uint8_t i = 0; i < 4; i++) {
    if (segs[i] != lastDisplaySegs[i]) {
      changed = true;
      lastDisplaySegs[i] = segs[i];
    }
  }
  
  if (!changed) return;
  
  tmStart();
  tmWriteByte(0x40);
  tmStop();
  
  tmStart();
  tmWriteByte(0xC0);
  for (uint8_t i = 0; i < 4; i++) {
    tmWriteByte(segs[i]);
  }
  tmStop();
  
  tmStart();
  tmWriteByte(0x88 | 0x07);
  tmStop();
}

void displayNumber(int num) {
  uint8_t segs[4];
  segs[0] = pgm_read_byte(&digitToSegment[(num / 1000) % 10]);
  segs[1] = pgm_read_byte(&digitToSegment[(num / 100) % 10]);
  segs[2] = pgm_read_byte(&digitToSegment[(num / 10) % 10]);
  segs[3] = pgm_read_byte(&digitToSegment[num % 10]);
  tmDisplayUpdate(segs);
}

void displayAnimation(uint8_t frame) {
  uint8_t segs[4];
  frame = frame % 6;
  for (uint8_t i = 0; i < 4; i++) {
    segs[i] = pgm_read_byte(&animFrames[frame][i]);
  }
  tmDisplayUpdate(segs, true);
}

// =============================================================================
// IMU WITH FIXED-POINT OPTIMIZATION
// =============================================================================

void initIMU() {
  for (uint8_t i = 0; i < IMU_WINDOW_SIZE; i++) {
    accWindowFP[i] = FP_SCALE;  // Initialize with 1.0g
  }
  accFillCount = 0;
  accIndex = 0;
}

// Fast integer square root approximation
uint32_t isqrt(uint32_t n) {
  uint32_t x = n;
  uint32_t y = (x + 1) >> 1;
  while (y < x) {
    x = y;
    y = (x + n / x) >> 1;
  }
  return x;
}

void updateIMU() {
  if (IMU.accelerationAvailable()) {
    IMU.readAcceleration(teleAx, teleAy, teleAz);
  }
  if (IMU.gyroscopeAvailable()) {
    IMU.readGyroscope(teleGx, teleGy, teleGz);
  }
  if (IMU.magneticFieldAvailable()) {
    IMU.readMagneticField(teleMx, teleMy, teleMz);
  }
  
  // Fixed-point magnitude calculation
  int32_t axFP = FLOAT_TO_FP(teleAx);
  int32_t ayFP = FLOAT_TO_FP(teleAy);
  int32_t azFP = FLOAT_TO_FP(teleAz);
  
  // Magnitude squared (avoid sqrt for comparison)
  int32_t magSqFP = FP_MUL(axFP, axFP) + FP_MUL(ayFP, ayFP) + FP_MUL(azFP, azFP);
  int64_t scaled = (int64_t)magSqFP * FP_SCALE;
  if (scaled < 0) scaled = 0;
  if (scaled > 0xFFFFFFFFULL) scaled = 0xFFFFFFFFULL;
  int32_t magFP = (int32_t)isqrt((uint32_t)scaled);
  
  accWindowFP[accIndex] = magFP;
  accIndex = (accIndex + 1) & IMU_WINDOW_MASK;
  
  if (accFillCount < IMU_WINDOW_SIZE) {
    accFillCount++;
    return;
  }
  
  // Find min/max using fixed-point
  int32_t minVal = accWindowFP[0];
  int32_t maxVal = accWindowFP[0];
  
  for (uint8_t i = 1; i < IMU_WINDOW_SIZE; i++) {
    if (accWindowFP[i] < minVal) minVal = accWindowFP[i];
    if (accWindowFP[i] > maxVal) maxVal = accWindowFP[i];
  }
  
  bool wasStable = imuStable;
  imuStable = (maxVal - minVal) < STABILITY_THRESHOLD_FP;
  
  if (imuStable != wasStable) {
    pushEvent(imuStable ? EVT_IMU_STABLE : EVT_IMU_MOVING);
  }
}

// =============================================================================
// SOUND DETECTION (PDM MICROPHONE)
// =============================================================================

#if ENABLE_SOUND
void onPDMdata() {
  int bytesAvailable = PDM.available();
  if (bytesAvailable > (int)sizeof(soundBuffer)) {
    bytesAvailable = sizeof(soundBuffer);
  }
  int bytesRead = PDM.read(soundBuffer, bytesAvailable);
  int samples = bytesRead / (int)sizeof(int16_t);
  if (samples <= 0) return;
  
  // Calculate true RMS for smooth intensity & peak for fast transient trigger
  int64_t sumSq = 0;
  int16_t maxAmp = 0;
  for (int i = 0; i < samples; i++) {
    int32_t val = soundBuffer[i];
    sumSq += (int64_t)val * val;
    int16_t sample = (val == -32768) ? 32767 : (val < 0 ? -val : val);
    if (sample > maxAmp) maxAmp = sample;
  }
  
  soundLevel = (int16_t)sqrtf((float)sumSq / (float)samples);
  
  if (maxAmp > SOUND_THRESHOLD) {
    soundDetected = true;
  }
}

void initSound() {
  PDM.onReceive(onPDMdata);
  PDM.setBufferSize(512);
  
  if (!PDM.begin(1, 16000)) {
    errorCode = 2;
  }
}

void checkSound() {
  if (!soundDetected) return;
  
  uint32_t now = millis();
  if (now - lastSoundTrigger < SOUND_COOLDOWN_MS) {
    soundDetected = false;
    return;
  }
  
  lastSoundTrigger = now;
  soundDetected = false;
  
  pushEvent(EVT_SOUND_DETECTED);
  lastActivityTime = now;
}
#else
void initSound() {}
void checkSound() {}
#endif

// =============================================================================
// GESTURE DETECTION (APDS9960)
// =============================================================================

#if ENABLE_GESTURE
void initGesture() {
  if (!APDS.begin()) {
    errorCode = 3;
    return;
  }
  APDS.setGestureSensitivity(80);
}

void checkGesture() {
  if (!APDS.gestureAvailable()) return;
  
  uint32_t now = millis();
  if (now - lastGestureTrigger < GESTURE_COOLDOWN_MS) {
    APDS.readGesture();  // Clear the gesture
    return;
  }
  
  int gesture = APDS.readGesture();
  
  if (gesture > 0) {
    lastGesture = gesture;
    lastGestureTrigger = now;
    pushEvent(EVT_GESTURE_DETECTED);
    lastActivityTime = now;
  }
}
#else
void initGesture() {}
void checkGesture() {}
#endif

// =============================================================================
// PIR WITH INTERRUPT (POWER EFFICIENT)
// =============================================================================

void pirISR() {
  if (!pirTriggered) {
    pirTriggered = true;
    pirTriggerTime = millis();
  }
}

void initPIR() {
  pinMode(PIN_PIR, INPUT);
  attachInterrupt(digitalPinToInterrupt(PIN_PIR), pirISR, RISING);
}

void checkPIR() {
  if (!pirTriggered) return;
  
  uint32_t now = millis();
  
  // Debounce
  if (now - lastPIRProcess < PIR_DEBOUNCE_MS) {
    pirTriggered = false;
    return;
  }
  
  lastPIRProcess = now;
  pirTriggered = false;
  lastActivityTime = now;
  
  pushEvent(EVT_PIR_MOTION);
  
  // Multi-sensor fusion with confidence
  motionConfidence = 50;  // Base confidence from PIR
  
  if (imuStable) {
    motionConfidence += 30;  // IMU confirms external motion
  }
  
  #if ENABLE_SOUND
  if (now - lastSoundTrigger < 500) {
    motionConfidence += 20;  // Sound corroborates
  }
  #endif
  
  if (motionConfidence >= 70) {
    pushEvent(EVT_MOTION_CONFIRMED);
  } else {
    pushEvent(EVT_MOTION_REJECTED);
  }
}

// =============================================================================
// SERVO WITH SMOOTH MOTION
// =============================================================================

Servo reactionServo;
int currentServoPos = 0;
int targetServoPos = 0;

void initServo() {
  reactionServo.attach(PIN_SERVO);
  reactionServo.write(SERVO_HOME);
  currentServoPos = SERVO_HOME;
  targetServoPos = SERVO_HOME;
}

// Smooth eased motion (non-blocking)
void updateServo() {
  if (currentServoPos == targetServoPos) return;
  
  static uint32_t lastServoUpdate = 0;
  uint32_t now = millis();
  
  if (now - lastServoUpdate < SERVO_STEP_DELAY_MS) return;
  lastServoUpdate = now;
  
  // Ease-in-ease-out approximation
  int diff = targetServoPos - currentServoPos;
  int step = constrain(diff / 4, -5, 5);
  
  if (step == 0) {
    step = (diff > 0) ? 1 : -1;
  }
  
  currentServoPos += step;
  reactionServo.write(currentServoPos);
}

void servoMoveTo(int angle) {
  targetServoPos = constrain(angle, 0, 180);
}

// Wave animation
void servoWave() {
  static uint8_t waveStep = 0;
  static uint32_t lastWaveUpdate = 0;
  
  uint32_t now = millis();
  if (now - lastWaveUpdate < 200) return;
  lastWaveUpdate = now;
  
  int positions[] = {90, 135, 90, 45, 90};
  targetServoPos = positions[waveStep % 5];
  waveStep++;
  
  if (waveStep >= 10) {  // 2 complete waves
    waveStep = 0;
    targetServoPos = SERVO_HOME;
    pushEvent(EVT_REACTION_DONE);
  }
}

// =============================================================================
// RGB LED STATUS INDICATOR
// =============================================================================

void setRGB(bool r, bool g, bool b) {
  digitalWrite(PIN_LED_R, !r);  // Active LOW
  digitalWrite(PIN_LED_G, !g);
  digitalWrite(PIN_LED_B, !b);
}

void updateStatusLED() {
  switch (currentState) {
    case STATE_IDLE:      setRGB(0, 1, 0); break;  // Green
    case STATE_ALERT:     setRGB(1, 1, 0); break;  // Yellow
    case STATE_REACTING:  setRGB(0, 0, 1); break;  // Blue
    case STATE_COOLDOWN:  setRGB(0, 1, 1); break;  // Cyan
    case STATE_WAVING:    setRGB(1, 0, 1); break;  // Magenta
    case STATE_LISTENING: setRGB(1, 1, 1); break;  // White
    case STATE_SLEEPING:  setRGB(0, 0, 0); break;  // Off
    case STATE_ERROR:     setRGB(1, 0, 0); break;  // Red
    default:              setRGB(0, 0, 0); break;
  }
}

// Manual LED hold: serial `led` commands own the RGB LED until the hold expires.
potaeto::LedState manualLed;   // defaults: 255,255,255 = off, solid
uint32_t ledPatternStartMs = 0;

void applyManualLedFrame(uint32_t now) {
  int r = 255, g = 255, b = 255;
  potaeto::led_frame(manualLed, now - ledPatternStartMs, &r, &g, &b);
  analogWrite(PIN_LED_R, r);
  analogWrite(PIN_LED_G, g);
  analogWrite(PIN_LED_B, b);
}

// =============================================================================
// POWER MANAGEMENT
// =============================================================================

#if ENABLE_POWER_MGMT
void enterSleep() {
  // Disable peripherals
  reactionServo.detach();
  
  // Clear display
  uint8_t off[4] = {0, 0, 0, 0};
  tmDisplayUpdate(off, true);
  
  // Turn off LED
  if (!ledHold.active(millis())) {
    setRGB(0, 0, 0);
  }
  
  // Enter low power mode (keeps BLE active for wake)
  // The nRF52840 will wake on BLE event or PIR interrupt
}

void exitSleep() {
  reactionServo.attach(PIN_SERVO);
  reactionServo.write(SERVO_HOME);
  currentServoPos = SERVO_HOME;
  
  // Re-initialize display
  displayNumber(1100);
}

void checkIdleTimeout() {
  uint32_t now = millis();

  // A manual LED hold keeps the board awake and suppresses the idle timeout.
  if (ledHold.active(now)) {
    lastActivityTime = now;
    return;
  }

  if (currentState == STATE_SLEEPING) return;
  if (currentState == STATE_ERROR) return;

  if (now - lastActivityTime > IDLE_TIMEOUT_MS) {
    pushEvent(EVT_IDLE_TIMEOUT);
  }
}
#else
void enterSleep() {}
void exitSleep() {}
void checkIdleTimeout() {}
#endif

// =============================================================================
// FSM EVENT HANDLER
// =============================================================================

uint32_t cooldownStart = 0;
bool cooldownEventSent = false;
bool reactionEventSent = false;
bool nodReachedPeak = false;

void resetActionFlags() {
  cooldownStart = 0;
  cooldownEventSent = false;
  reactionEventSent = false;
  nodReachedPeak = false;
  motionConfidence = 0;
}

void handleEvent(EventType evt) {
  lastEvent = evt;
  
  switch (currentState) {
    case STATE_BOOT:
      if (evt == EVT_BOOT_OK) {
        currentState = STATE_IDLE;
        lastActivityTime = millis();
      } else if (evt == EVT_BOOT_FAIL) {
        currentState = STATE_ERROR;
      }
      break;
      
    case STATE_IDLE:
      if (evt == EVT_MOTION_CONFIRMED) {
        currentState = STATE_REACTING;
        resetActionFlags();
      } else if (evt == EVT_SOUND_DETECTED) {
        currentState = STATE_LISTENING;
        resetActionFlags();
      } else if (evt == EVT_GESTURE_DETECTED) {
        reactionMode = MODE_WAVE;
        currentState = STATE_WAVING;
        resetActionFlags();
      } else if (evt == EVT_IDLE_TIMEOUT) {
        if (!ledHold.active(millis())) {
          currentState = STATE_SLEEPING;
          enterSleep();
        }
      } else if (evt == EVT_BLE_COMMAND) {
        // Handled in BLE callback
      }
      break;
      
    case STATE_REACTING:
      if (evt == EVT_REACTION_DONE) {
        currentState = STATE_COOLDOWN;
        resetActionFlags();
      }
      break;
      
    case STATE_WAVING:
      if (evt == EVT_REACTION_DONE) {
        reactionMode = MODE_NORMAL;
        currentState = STATE_COOLDOWN;
        resetActionFlags();
      }
      break;
      
    case STATE_LISTENING:
      if (evt == EVT_REACTION_DONE) {
        currentState = STATE_COOLDOWN;
        resetActionFlags();
      }
      break;
      
    case STATE_COOLDOWN:
      if (evt == EVT_COOLDOWN_DONE) {
        currentState = STATE_IDLE;
      }
      // Ignore motion during cooldown
      break;
      
    case STATE_SLEEPING:
      if (evt == EVT_PIR_MOTION || evt == EVT_SOUND_DETECTED || 
          evt == EVT_GESTURE_DETECTED || evt == EVT_BLE_COMMAND) {
        exitSleep();
        currentState = STATE_IDLE;
        lastActivityTime = millis();
      }
      break;
      
    case STATE_ERROR:
      // Requires hardware reset
      break;
  }
}

// =============================================================================
// STATE ACTIONS
// =============================================================================

void runActions() {
  switch (currentState) {
    case STATE_REACTING:
      if (!reactionEventSent) {
        servoMoveTo(SERVO_REACT);
        reactionEventSent = true;
      }
      if (currentServoPos == targetServoPos) {
        pushEvent(EVT_REACTION_DONE);
      }
      break;
      
    case STATE_WAVING:
      servoWave();
      break;
      
    case STATE_LISTENING:
      // Nod motion for sound acknowledgment (0 -> 45 -> 0)
      if (!reactionEventSent) {
        servoMoveTo(45);
        reactionEventSent = true;
        nodReachedPeak = false;
      }
      if (currentServoPos == 45) {
        nodReachedPeak = true;
        servoMoveTo(SERVO_HOME);
      }
      if (nodReachedPeak && currentServoPos == SERVO_HOME) {
        pushEvent(EVT_REACTION_DONE);
      }
      break;
      
    case STATE_COOLDOWN:
      if (cooldownStart == 0) {
        cooldownStart = millis();
        servoMoveTo(SERVO_HOME);
      }
      if (!cooldownEventSent && (millis() - cooldownStart >= COOLDOWN_MS)) {
        pushEvent(EVT_COOLDOWN_DONE);
        cooldownEventSent = true;
      }
      break;
      
    default:
      break;
  }
  
  // Always update servo (non-blocking)
  updateServo();
}

// =============================================================================
// DISPLAY UPDATE
// =============================================================================

uint32_t lastDisplayUpdate = 0;

void updateDisplay() {
  uint32_t now = millis();
  if (now - lastDisplayUpdate < DISPLAY_UPDATE_MS) return;
  lastDisplayUpdate = now;
  
  if (currentState == STATE_SLEEPING) {
    // Show animation in sleep mode
    static uint8_t sleepFrame = 0;
    displayAnimation(sleepFrame++);
    return;
  }
  
  // Normal display: STATE | STABLE | CONFIDENCE/10 | ERROR
  int displayValue = 
    (currentState % 10) * 1000 +
    (imuStable ? 1 : 0) * 100 +
    (motionConfidence / 10) * 10 +
    (overflowCount > 0 ? 9 : errorCode);
  
  displayNumber(displayValue);
}

// =============================================================================
// BLE UPDATE
// =============================================================================

#if ENABLE_BLE
void updateBLE() {
  BLE.poll();
  
  static uint32_t lastBLEUpdate = 0;
  uint32_t now = millis();
  
  if (now - lastBLEUpdate < 500) return;
  lastBLEUpdate = now;
  
  stateChar.writeValue((uint8_t)currentState);
  confidenceChar.writeValue(motionConfidence);
}

void initBLE() {
  if (!BLE.begin()) {
    errorCode = 4;
    return;
  }
  
  BLE.setLocalName("TableRobot");
  BLE.setAdvertisedService(robotService);
  
  robotService.addCharacteristic(stateChar);
  robotService.addCharacteristic(commandChar);
  robotService.addCharacteristic(modeChar);
  robotService.addCharacteristic(confidenceChar);
  
  BLE.addService(robotService);
  
  stateChar.writeValue(0);
  modeChar.writeValue(0);
  confidenceChar.writeValue(0);
  
  commandChar.setEventHandler(BLEWritten, onBLECommand);
  
  BLE.advertise();
}
#else
void initBLE() {}
void updateBLE() {}
#endif

// =============================================================================
// WATCHDOG
// =============================================================================

#if ENABLE_WATCHDOG
mbed::Watchdog &watchdog = mbed::Watchdog::get_instance();

void initWatchdog() {
  watchdog.start(WATCHDOG_TIMEOUT_MS);
}

void kickWatchdog() {
  watchdog.kick();
}
#else
void initWatchdog() {}
void kickWatchdog() {}
#endif

// =============================================================================
// TELEMETRY & ENVIRONMENTAL SENSORS
// =============================================================================

#if ENABLE_ENV_SENSORS
bool envOk = false;
bool baroOk = false;
float telemetryTempC = 0.0f;
float telemetryHum = 0.0f;
float telemetryPressHpa = 0.0f;
uint32_t lastEnvUpdateMs = 0;

void initEnvSensors() {
  envOk = HS300x.begin();
  baroOk = BARO.begin();
  if (!envOk || !baroOk) {
    errorCode = 3;
  }
}

void updateEnvSensors() {
  uint32_t now = millis();
  if (now - lastEnvUpdateMs < 1000) return;
  lastEnvUpdateMs = now;
  if (envOk) {
    telemetryTempC = HS300x.readTemperature();
    telemetryHum = HS300x.readHumidity();
  }
  if (baroOk) {
    telemetryPressHpa = BARO.readPressure();
  }
}
#else
void initEnvSensors() {}
void updateEnvSensors() {}
#endif

#if ENABLE_TELEMETRY
uint32_t lastTelemetryMs = 0;

const char* getStateName(uint8_t st) {
  switch (st) {
    case STATE_BOOT: return "BOOT";
    case STATE_IDLE: return "IDLE";
    case STATE_REACTING: return "REACTING";
    case STATE_WAVING: return "WAVING";
    case STATE_LISTENING: return "LISTENING";
    case STATE_COOLDOWN: return "COOLDOWN";
    case STATE_SLEEPING: return "SLEEPING";
    case STATE_ERROR: return "ERROR";
    default: return "UNKNOWN";
  }
}

void updateTelemetry() {
  uint32_t now = millis();
  if (now - lastTelemetryMs < TELEMETRY_INTERVAL_MS) return;
  lastTelemetryMs = now;
  
  int gest = -1;
#if ENABLE_GESTURE
  if (APDS.proximityAvailable()) teleProx = APDS.readProximity();
  if (APDS.gestureAvailable()) gest = APDS.readGesture();
  if (APDS.colorAvailable()) APDS.readColor(teleColorR, teleColorG, teleColorB, teleColorA);
#endif

  int32_t currentMag = (accFillCount > 0) ? accWindowFP[(accIndex - 1 + IMU_WINDOW_SIZE) & IMU_WINDOW_MASK] : FP_SCALE;

  Serial.print("{\"t\":");
  Serial.print(now);
  Serial.print(",\"state\":");
  Serial.print((int)currentState);
  Serial.print(",\"s\":\"");
  Serial.print(getStateName(currentState));
  Serial.print("\",\"conf\":");
  Serial.print(motionConfidence);
  Serial.print(",\"imu\":");
  Serial.print(imuStable ? 1 : 0);
  Serial.print(",\"snd\":");
  Serial.print(soundLevel);
  Serial.print(",\"prox\":");
  Serial.print(teleProx);
  Serial.print(",\"gest\":");
  Serial.print(gest);
  Serial.print(",\"r\":");
  Serial.print(teleColorR);
  Serial.print(",\"g\":");
  Serial.print(teleColorG);
  Serial.print(",\"b\":");
  Serial.print(teleColorB);
  Serial.print(",\"a\":");
  Serial.print(teleColorA);
  Serial.print(",\"ax\":");
  Serial.print(teleAx, 3);
  Serial.print(",\"ay\":");
  Serial.print(teleAy, 3);
  Serial.print(",\"az\":");
  Serial.print(teleAz, 3);
  Serial.print(",\"gx\":");
  Serial.print(teleGx, 2);
  Serial.print(",\"gy\":");
  Serial.print(teleGy, 2);
  Serial.print(",\"gz\":");
  Serial.print(teleGz, 2);
  Serial.print(",\"mx\":");
  Serial.print(teleMx, 2);
  Serial.print(",\"my\":");
  Serial.print(teleMy, 2);
  Serial.print(",\"mz\":");
  Serial.print(teleMz, 2);
  Serial.print(",\"acc\":");
  Serial.print(currentMag);
#if ENABLE_ENV_SENSORS
  Serial.print(",\"tempC\":");
  Serial.print(telemetryTempC, 1);
  Serial.print(",\"hum\":");
  Serial.print(telemetryHum, 1);
  Serial.print(",\"pressHpa\":");
  Serial.print(telemetryPressHpa, 1);
#else
  Serial.print(",\"tempC\":0,\"hum\":0,\"pressHpa\":0");
#endif
  Serial.print(",\"err\":");
  Serial.print(errorCode);
  Serial.println("}");
}
#else
void updateTelemetry() {}
#endif

// =============================================================================
// POTAETO PROTOCOL v1 — SERIAL READER AND DISPATCH
// =============================================================================

void sendLine(const char* line, size_t len) {
  if (len == 0) return;
  Serial.write(reinterpret_cast<const uint8_t*>(line), len);
  Serial.write('\n');
}

void noteSerialActivity(bool manualLed) {
  uint32_t now = millis();
  ledHold.note_serial_activity(now, manualLed);
  lastActivityTime = now;
  if (currentState == STATE_SLEEPING) {
    exitSleep();
    currentState = STATE_IDLE;
  }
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
    noteSerialActivity(false);
    n = potaeto::build_ping_ack(id, ack, sizeof(ack));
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

// =============================================================================
// SETUP
// =============================================================================

void setup() {
  lastEventTime = millis();
  Serial.begin(115200);
  
  // Pin setup
  pinMode(PIN_TM_CLK, OUTPUT);
  pinMode(PIN_TM_DIO, OUTPUT);
  pinMode(PIN_LED_R, OUTPUT);
  pinMode(PIN_LED_G, OUTPUT);
  pinMode(PIN_LED_B, OUTPUT);
  
  digitalWrite(PIN_TM_CLK, HIGH);
  digitalWrite(PIN_TM_DIO, HIGH);
  
  // Show boot animation
  for (uint8_t i = 0; i < 6; i++) {
    displayAnimation(i);
    delay(100);
  }
  
  // Initialize components
  initServo();
  initIMU();
  initPIR();
  
  if (!IMU.begin()) {
    errorCode = 1;
    pushEvent(EVT_BOOT_FAIL);
    return;
  }
  
  // Fill IMU buffer
  for (uint8_t i = 0; i < IMU_WINDOW_SIZE; i++) {
    while (!IMU.accelerationAvailable()) { delay(1); }
    updateIMU();
  }
  
  initSound();
  initGesture();
  initBLE();
  initWatchdog();
  initEnvSensors();
  
  lastActivityTime = millis();
  pushEvent(EVT_BOOT_OK);
}

// =============================================================================
// MAIN LOOP
// =============================================================================

void loop() {
  // 1. Kick watchdog
  kickWatchdog();

  // 1b. Service serial commands before sensing
  pollSerialCommands();

  // 2. Sense world
  updateIMU();
  checkPIR();
  checkSound();
  checkGesture();
  checkIdleTimeout();
  
  // 3. Dispatch events
  EventType evt;
  uint16_t delta;
  while (popEvent(evt, delta)) {
    handleEvent(evt);
  }
  
  // 4. Run state actions
  runActions();
  
  // 5. Update outputs
  uint32_t now = millis();
  if (ledHold.active(now)) {
    applyManualLedFrame(now);
  } else {
    updateStatusLED();
  }
  updateDisplay();
  updateBLE();
  updateEnvSensors();
  updateTelemetry();
}

# Wearable Edge Node — Inputs, Peripherals & Actuators

The watch app uses only standard Android input, audio, notification, and
vibration surfaces. Capabilities below are optional per device and should be
handled with runtime checks; no device-specific driver names or resolutions
are required by the public repo.

## Inputs

| Input | Standard API / event | Integration in `com.potaeto.wear` |
|---|---|---|
| Touchscreen | Normal Android touch / tap / swipe events | Touch controls across `MainActivity`, `PromptActivity`, `AudioActivity`, `SettingsActivity`, and watch-face tap-to-open |
| Rotating crown / rotary encoder | `MotionEvent.AXIS_SCROLL` (where present) | `RotaryScrollHelper` enables scrollable views across activities |
| Hardware stem keys | `KEYCODE_STEM_1`, `KEYCODE_STEM_2` (where present) | Start/stop capture and timestamped `event_marker` sample during an active session; triggers upload/poll when idle |
| Power key | `KEYCODE_POWER` | System-reserved (wake/home) |
| Microphone | `AudioRecord` / `MediaRecorder` (`RECORD_AUDIO`) | Opt-in bounded voice-note recording (16 kHz mono PCM WAV, 15 s cap), hash-verified upload to `/v1/wearables/audio` |

## Location and connectivity

- **Wi-Fi:** `WifiRequester` / `ConnectivityManager` handles private-LAN and
  HTTPS uploads; `WorkManager` retries pending chunks with backoff.
- **GNSS / location:** `LocationManager` registers `GPS_PROVIDER` and
  `NETWORK_PROVIDER` only when a session opts into location and
  `ACCESS_FINE_LOCATION` is granted; listeners unregister on `stop()`.
- **Bluetooth / BLE:** optional; not required for capture or upload.

## Haptics, prompts, and watch face

- **Haptics:** use `Vibrator.hasVibrator()` and
  `hasAmplitudeControl()` guards with a finite vocabulary of cooldown-guarded
  patterns (`ack_short`, `marker_added`, `attention`, `urgent`,
  `confirm_prompt`).
- **Interactive wrist prompts:** a downlink `show_prompt` command posts a
  high-priority notification and a full-screen `PromptActivity` with up to 4
  response buttons that post the choice back to
  `/v1/wearables/commands/{id}/ack`.
- **Custom watch face:** `PotaetoWatchFaceService` registers under
  `android.service.wallpaper.WallpaperService` and shows clock, battery %, live
  recording state, latest HR (when available), queued chunk count, and tap to
  open the main activity.

## Rules

- Request runtime permissions before using mic, body sensors, or location; keep
  refusal paths honest.
- Keep recordings bounded and release audio/sensor resources deterministically.
- Do not add device-specific identifiers or measurements to the repo; test on
  target hardware and document only generic capability requirements.

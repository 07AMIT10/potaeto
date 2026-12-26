# Hardware & Vision — Design

## Architecture

```
router/config (src/modules/hardware, shell VisionCompanionHUD)
        │ /v1/hardware/*, /v1/vision/analyze
        ▼
Core module (apps/orchestrator/app/modules/hardware)
  module.py      3 routers, tools, runtime configure/startup/shutdown
  api.py         /v1/hardware (telemetry, history, LED, alerts) + HistoryCache
  api_robot.py   /v1/hardware (nod, wave, look_at, express, chime, status)
  api_vision.py  /v1/vision/analyze (SAMP multimodal analysis)
  unified_bridge.py  USB/BLE failover + high-level gestures
  arduino.py     USB CDC serial Protocol v1 bridge
  ble_bridge.py  BLE Nordic UART Service Protocol v1 bridge
  alerts.py      EMA-smoothed environmental alerts (in-process)
  tools_*.py     Arduino / robot / vision agent tools
        │ imports public APIs only
        ▼
telemetry module (telemetry_writer, query_history, canonicalize_sample)
        │
Firmware sketches (firmware/table_robot_v2_potaeto, firmware/table_robot_v3)
```

`module.py` contributes all three tool families unconditionally (no feature flag),
mounts the three routers, `configure` attaches `app.state.telemetry_history_cache`,
and `startup` creates the unified bridge and its reconnect task. `shutdown`
cancels the task and disconnects both transports.

## Data model and storage

The module owns **no SQLite tables or migrations**. It writes telemetry through
the `telemetry` module's batched `TelemetryWriter` when configured (canonical
samples into the telemetry database) and otherwise falls back to the core DB's
legacy `serial_events` table (event types `telemetry` / `ble_telemetry`, pruned
after 7 days). History reads use `telemetry`'s public rollup APIs on a read-only
connection; alert state/history and the history query cache live in memory.

## Transport bridges

- **`ArduinoBridge` (USB serial):** port resolution is explicit argument →
  `POTAETO_ARDUINO_PORT` → discovery (canonical `/dev/potaeto-arduino` symlink,
  USB VID/description scan, `/dev/serial/by-id`, `/dev/ttyACM*`, `/dev/ttyUSB*`).
  Opens at 115200 baud and immediately sends a short-timeout `ping` handshake; a
  timeout records `last_error` but keeps the port open (telemetry-only firmware
  still streams). Reconnect loop polls cheaply when no node exists and backs off
  exponentially (3 s→60 s) when opens fail; logs failures once per down period.
  Tracks `last_telemetry_at`, `last_command_at`, `last_error`,
  `protocol_version`, latest telemetry cache. Parses newline JSON, correlates
  ACKs by `id` via futures, normalizes legacy telemetry aliases, records events,
  and prunes legacy events hourly. LED commands invert RGB (0..255 software
  brightness → 255..0 active-low wire) and add `pattern` default `solid`.
  `set_led` retries once only after an ACK timeout (idempotent write); firmware
  rejections/write errors return immediately.
- **`BleBridge` (BLE NUS):** connects to a robot advertising the Nordic UART
  Service (name/UUID discovery), subscribes to TX notifications, reassembles
  newline JSON across MTU chunks (180-byte writes), keepalive pings every 15 s,
  reconnect loop every 5 s, same ACK future/timeout/active-low semantics and
  health fields. Telemetry event types are prefixed `ble_` so the shared writer
  tags `source="ble"`; cross-source dedupe keys on the firmware timestamp and
  keeps the first accepted frame. Never raises on missing hardware/dependency.
- **`UnifiedRobotBridge`:** wraps one USB and one BLE bridge, prefers USB by
  default (`preferred_transport`), exposes `active_transport`
  (`usb`/`ble`/`none`), aggregates latest telemetry (adding transport/connected),
  forwards health fields from the active transport, and on command failure tries
  the connected backup transport once (`failover: true`). High-level methods:
  `nod(count, angle, duration_ms)`, `wave(count, duration_ms)`,
  `look_at(pan, tilt, duration_ms)`, `express(state, duration_ms)`,
  `play_chime(melody)`, and `set_led` (one timeout retry on USB/BLE path).
  `status` reports `port=None` when BLE is active so UI never claims an unused
  serial path.
- **Firmware honesty:** the deployed compatibility sketch implements only
  `ping` and `led`; unknown commands return `{"ok":false,"error":"Unknown command..."}`.
  Robot tools/API surface such rejections as `ok:false` with
  `firmware_supported_commands`/`firmware_limitation`; they never translate a
  rejection into success and UI/agents must not claim a nod/wave/chime happened.

## Protocol v1 and firmware surfaces

- Line protocol: newline-terminated JSON (`{"id","v":1,"cmd",...}`), bounded
  line buffers (compat firmware 512-byte capacity), ACK echoes id/v/ok; `ping`
  responds with pong. LED patterns: `solid`, `breathe`, `blink`.
- `firmware/table_robot_v2_potaeto/`: vendored compatibility sketch plus an
  Arduino-free host-testable `protocol.cpp/.h` core (line assembler, pattern
  parser, ACK builders, LED hold, LED frame generator) and static sketch test.
  Valid `led` commands start/refresh a 5-minute manual LED hold (suppressing
  status/sleep overwrites); `ping` is activity but does not refresh the hold;
  invalid patterns/unknown commands do not. Serial activity wakes the board.
  Build is reproducible via `scripts/build-led-compat.sh`; the flash runbook is
  gated and app-only (never flash with-bootloader artifacts).
- `firmware/table_robot_v3/`: full Protocol v1 sketch (`ping`, `nod`, `wave`,
  `look_at`, `express`, `chime`, `led`) with real sensor reads; failed sensor
  reads omit fields instead of emitting constants. Do not flash v3 onto a v2
  compatibility robot.

## Telemetry API, history, and alerts

- **Live telemetry (`GET /v1/hardware/telemetry`):** normalizes legacy/new
  fields (`temp/tempC/temperature`, `hum/humidity`, `press/pressHpa/pressure`,
  `light/a`, accelerometer vectors, color RGBA ratios, gyro/mag arrays, robot
  state/wave fields), rescales pressure values <200 from kPa→hPa, and returns
  connected/health metadata. `arduino_read` mirrors this shape.
- **History (`GET /v1/hardware/telemetry/history`):** accepts `since`/`until`
  (finite; inverted windows swapped), `fields` (aliases normalized to canonical
  `temp,hum,press,light,sound,prox`), and `bucket` seconds (min 5, max capped).
  Field names are mapped through a fixed server-side alias/SQL expression table
  and never interpolated. Pressure is unit-normalized per row before averaging.
  Default source is telemetry rollups (window up to ~5 years per hour-tier
  retention, bucket widened to keep ≤ `MAX_HISTORY_POINTS`); if no telemetry DB
  path, `POTAETO_TELEMETRY_SOURCE=legacy`, rollup read fails, or rollups are
  empty while legacy rows exist, it degrades to `serial_events` clamped to the
  7-day raw retention. Reads run on a dedicated read-only connection with a
  30 s progress-handler budget (in-memory DBs use the shared handle); a 60 s
  TTL cache (16 entries, 15 min stale grace) serves rolling/exact windows.
  `X-Telemetry-Source` reports `rollup`/`legacy`; timeout with no stale cache
  returns `503` + `Retry-After`.
- **Alerts (`alerts.py`):** process-wide `EnvironmentalAlertManager` updated on
  telemetry ingest and on alert polling. Applies EMA smoothing (alpha 0.25) and
  hysteresis: high temperature >29.5 °C (recover ≤29.0, critical ≥35 °C), low
  temperature <15.0 °C (recover ≥15.5), sound spike >78 dB (recover ≤75), host
  CPU temp >82 °C (recover ≤79, critical). History is in-memory, capped at 200
  entries, dedupes consecutive identical messages; history endpoint clamps
  `limit` to 1..200.

## Vision API and client utilities

- **`POST /v1/vision/analyze`:** requires device auth; accepts multipart
  (`file`/`image` + optional fields) or JSON (`image_base64`). Body is read with
  an 8 MiB streaming cap; images are checked against a 50 MP pixel cap before
  decode, verified, downsampled to `max_dimension` (64–1024,
  default 768) using JPEG draft decoding where possible, converted to RGB JPEG.
  Strict parsers reject invalid booleans/numbers with `400`.
- When `include_telemetry` is true, the active bridge's latest telemetry is
  formatted into a SAMP prompt block. The endpoint tries a registered
  OpenRouter-compatible provider first (`POTAETO_VISION_MODEL` or default), then
  an optional Gemini client, and only uses the canned mock when
  `POTAETO_VISION_MOCK` is explicitly enabled. With no provider/description it
  returns `503`; provider errors surface as `502`. Response includes
  description, telemetry (when included), provider, model, and original/processed
  dimensions.
- **Vision tools:** `camera_snapshot` returns the latest frame buffer (if any)
  base64 plus optional sensor telemetry; `screen_capture` is approval-gated and
  tries host capture tools (`grim`, `scrot`, `import`) with a companion-fallback
  status. Frontend vision libs provide WebRTC camera service, image upload
  bounds (8 MiB/24 MP preview limits), dHash static-scene skip (<8 Hamming),
  native/WebRTC screen capture, and a 10-minute upload-pending breadcrumb.

## Flags, environment, dependencies

- Env/features: `POTAETO_ARDUINO_PORT`, `POTAETO_TELEMETRY_DB_PATH`,
  `POTAETO_TELEMETRY_SOURCE` (`new` default / `legacy`), `POTAETO_VISION_MODEL`,
  `POTAETO_VISION_MOCK` (test only), provider credentials via normal provider
  configuration. No module kill switch; vision degrades with `503` when
  unconfigured and hardware degrades gracefully when absent.
- Backend dependency (`module.toml`): `telemetry` only, consumed via public
  package exports (`canonicalize_sample`, `query_history`, `resolve_bucket`,
  `connect_telemetry_readonly`, pressure helpers). Frontend has no module deps.
- Firmware lives under `firmware/`; host tests run without Arduino hardware.
- Auth note: only telemetry, telemetry history, alert history, and vision
  analyze declare `require_device`; LED/robot/status/live-alert routes are open
  on the local core. Keep the core on a trusted network or add auth deliberately.

## Privacy and invariants

- Never log image bytes/base64, tokens, serial device details, or private
  network addresses. Firmware/build docs use neutral placeholders; physical
  device identifiers, serials, MACs, and host paths stay untracked.
- Hardware actions are reported honestly: ACK means firmware acknowledged, not
  that physical motion/color was observed. Missing hardware returns clear errors
  and disabled controls, never fake success or fake flat sensor data.
- Body/telemetry history answers must remain bounded (point caps, bucket
  minimums, query budget, cache) so slow reads never block telemetry writes or
  `/v1/health`.

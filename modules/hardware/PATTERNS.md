# Hardware & Vision — Patterns

## Bridge patterns

- **Single control path:** every consumer (agent tools, vision SAMP, HTTP
  endpoints, UI) uses `get_unified_bridge()` / `get_bridge()`. Never open
  serial/BLE from the browser or a second bridge; tests inject explicit bridges
  instead of mutating globals.
- **Graceful degradation:** serial/BLE imports and device discovery must catch
  failures and log once per down period; never crash startup when hardware is
  absent. Explicit `POTAETO_ARDUINO_PORT` disables fallback discovery (so a
  missing explicit path doesn't silently bind another board).
- **Protocol honesty:** ACK futures correlate by command id with bounded
  timeouts; a timeout/disconnect returns `{"ok": false, "error": ...}`. Only
  the idempotent LED write is retried, once, and only after a timeout — never
  after firmware rejection/write error. Surface compat-firmware rejections as
  `ok:false` with supported commands; never claim physical motion/success.
- **Active-low at the boundary once:** callers send software brightness
  0=off..255=bright; `ArduinoBridge.map_led_payload` / `BleBridge` invert to
  wire values exactly once. Do not invert again in API/UI/firmware tests.
- **Keep USB/BLE health parallel:** both bridges expose the same fields
  (`last_telemetry_at`, `last_command_at`, `last_error`, `protocol_version`,
  cached telemetry). Status/UI distinguishes link open from firmware responding,
  and reports `port=None` on BLE.
- **Telemetry writer routing:** when a `TelemetryWriter` is present, telemetry
  frames go through `canonicalize_sample` into it (BLE tagged `ble_*` so
  `source="ble"`); non-telemetry events still go to `serial_events`. Never
  block/drop the reader on writer errors; alert updates stay best-effort.

## Telemetry history and alerts

- **Never interpolate request fields into SQL.** Canonicalize `fields` through
  `HISTORY_FIELD_ALIASES`/`HISTORY_FIELD_SOURCES`; unknown fields are echoed
  but ignored. Keep numeric-only JSON checks, pressure kPa→hPa normalization per
  row, and parameterized window/bucket/limit values.
- **Bounded, non-blocking reads:** open dedicated read-only connections for
  file DBs (`mode=ro`, progress-handler budget 30 s); never hold `WRITE_LOCK` for
  aggregations. Clamp windows (legacy 7 d, rollup ~5 y), bucket min 5 s and
  points ≤2000; swap inverted bounds; reject non-finite numbers with `400`.
- **Cache keys encode semantics:** rolling live windows share a key based on
  window length; exact historical windows key exact bounds; include source,
  bucket, and fields. Serve stale cache within grace on timeout, else `503` with
  `Retry-After`; set `X-Telemetry-Source` to the path that answered.
- **Fallback ladder is deliberate:** rollups first when configured, degrade to
  legacy on missing path/read error/empty-rollup-with-legacy-rows, and re-clamp
  to legacy retention. Keep response `bucket` as the effective widened bucket.
- **Alerts:** maintain EMA state through `EnvironmentalAlertManager` (alpha 0.25),
  map telemetry aliases via `_first_present`, and keep hysteresis/debounce.
  Alert history is in-memory capped (200) and dedupes identical consecutive
  messages; don't claim persistence across restarts.

## Vision security and frontend patterns

- **Bound everything:** streaming request body cap 8 MiB, 50 MP decoded pixel
  cap before decode, dims clamped 64–1024, downsample via JPEG draft when
  possible. Reject malformed/ambiguous types (`include_telemetry` strict bool,
  integer `max_dimension`); never treat a non-empty string as true. Only the
  explicit `POTAETO_VISION_MOCK` switches on the canned response.
- **Provider failures are explicit:** return `503` without a configured provider,
  `502` for provider HTTP/JSON failures, and never leak keys or raw provider
  bodies. `prompt` and SAMP telemetry are passed as message content; don't log
  image payloads or telemetry blocks.
- **Approval gating:** `screen_capture` carries `requires_approval=True` (on both
  function and `VisionTools` wrapper); camera snapshot does not. Keep the
  approval metadata intact and avoid introducing new ungated screenshot paths.
- **Frontend memory discipline:** never hold multi-MB data URLs in React state;
  apply image bounds (`MAX_UPLOAD_BYTES`, `MAX_UPLOAD_PIXELS`, preview pixel cap)
  before decode. `upload-breadcrumb` is best-effort `localStorage` with a TTL
  and must survive storage failures. Camera/screen errors are explicit
  rejections (`ScreenCaptureUnavailableError`), never blank placeholder frames.
- **Status UI honesty:** use `/v1/hardware/status` + fresh `last_telemetry_at`
  to decide Connected/Handshaking/Firmware-not-responding/Disconnected; disable
  Apply when disconnected; say "acknowledged by firmware (physical output not
  verified)" rather than claiming observed LED changes.
- **Auth caution:** several hardware/robot routes are unauthenticated on the
  current core (see `DESIGN.md`). Do not expose them through public ingress or
  add features that assume device auth there; if adding auth, update tests and
  docs together.

## Firmware and testing patterns

- Keep protocol logic Arduino-free in `protocol.cpp/.h` for host `g++` tests;
  keep sketch behavior covered by `test_sketch_static.py`. Firmware reads real
  sensors and omits failed fields instead of emitting constant placeholders.
- Compatibility sketch keeps the 5-minute LED hold only for valid applied `led`
  commands; invalid commands/patterns never refresh it. Builds are reproducible
  via `scripts/build-led-compat.sh`; never flash a `with_bootloader` image, and
  never automate flashing without explicit approval + HIL verification.
- Tests use fake bridges, mock responses, and fake clocks; cover ACK correlation,
  timeouts (led retry once), active-low inversion, MTU reassembly, failover
  directions, history aliases/buckets/fallbacks/cache/budget, alert hysteresis,
  vision caps/provider errors/SAMP formatting, tool approval flags, and
  firmware protocol unit tests.
- PII/OSS hygiene: no real serials, MACs, private IPs/hostnames, home paths, or
  device-specific identifiers in code/docs/tests; docs reference firmware paths
  and protocol behavior generically.

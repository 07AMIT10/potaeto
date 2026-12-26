# Hardware & Vision

Repository docs: [Architecture](../../docs/ARCHITECTURE.md) · [Patterns](../../docs/PATTERNS.md) · [Module guide](../../docs/MODULE_GUIDE.md) · [Module catalog](../../docs/MODULES.md).

Hardware owns the local robot/hardware layer: USB serial and BLE bridges with
hot failover, Protocol v1 actuation, telemetry normalization/history/alerts,
vision image analysis (SAMP), camera/screen capture utilities, agent robot/vision
tools, and the firmware sketches.

## Owned surfaces

- Backend: `apps/orchestrator/app/modules/hardware/`
- Backend tests: `apps/orchestrator/tests/` (`test_arduino.py`,
  `test_ble_bridge.py`, `test_hardware*.py`, `test_robot_tools.py`,
  `test_unified_robot_bridge.py`, `test_vision_api.py`, `test_vision_tools.py`)
- Frontend: `src/modules/hardware/`, `src/app/hardware/page.tsx`
- Native firmware: `firmware/` (`table_robot_v2_potaeto/` compatibility sketch,
  `table_robot_v3/` sketch)
- Tooling: `scripts/setup-arduino-udev.sh`, `scripts/build-led-compat.sh`,
  `scripts/verify-flash-image.py`
- Manifest: `modules/hardware/module.toml` (depends on `telemetry`; no frontend deps)

## Public API

Backend exports (`apps/orchestrator/app/modules/hardware/__init__.py`):

- Bridges: `ArduinoBridge`, `BleBridge`, `UnifiedRobotBridge`,
  `get_unified_bridge`, `set_unified_bridge`.
- Tools/helpers: `ArduinoTools`, `RobotTools`, `VisionTools`,
  `robot_nod`, `robot_wave`, `robot_look_at`, `robot_express`, `robot_chime`,
  `camera_snapshot`, `screen_capture`.
- History/alerts: `HistoryCache`, `EnvironmentalAlert`, `get_alert_manager`.

### HTTP endpoints

- `/v1/hardware/telemetry` (`require_device`) — latest normalized telemetry
  fields and connection/health metadata.
- `/v1/hardware/telemetry/history` (`require_device`) — bucketed chart series
  (`since`, `until`, `fields`, `bucket`); prefers telemetry rollups, falls back
  to `serial_events`.
- `/v1/hardware/led` — set RGB/pattern (active-low inversion applied in bridge).
- `/v1/hardware/status` — unified bridge status: connected/transport, USB/BLE
  flags, port, last telemetry/command times, last error, protocol version,
  normalized telemetry.
- `/v1/hardware/nod`, `/wave`, `/look_at`, `/express`, `/chime` — robot actuation
  endpoints returning ACK-based `ok`/`error`/`transport`.
- `/v1/hardware/sensors/alerts`, `/sensors/alerts/history` (`require_device` on
  history) — current environmental alerts and in-memory alert history.
- `/v1/vision/analyze` (`require_device`) — multipart/JSON image analysis with
  optional Sensor-Augmented Multimodal Prompting (SAMP) telemetry context.

Note: the LED, robot action, status, and live alerts routes do not declare
`require_device` in the current routers; treat the core as a trusted local
boundary and do not expose these routes publicly.

### Frontend API/UI

- `/hardware` route renders `ArduinoPanel`: polls telemetry/status/history,
  shows connection phases (`Connected`, `Handshaking`, `Firmware not responding`,
  `Disconnected`), sensor cards, LED controls (`ColorPicker` presets/custom
  colors, `solid`/`breathe`/`blink`), alerts, and `TelemetryChart` (SVG
  multi-field chart, windows 5 m/1 h/24 h/7 d, selected-field y-axis).
- `src/modules/hardware/lib/vision/`: `camera.ts` (`CameraService`,
  `listVideoDevices`, frame capture), `image.ts` (upload size/MIME/pixel bounds,
  preview/analysis preparation), `phash.ts` (64-bit dHash + static-scene skip),
  `screen.ts` (`captureScreen` native Tauri command or WebRTC fallback),
  `upload-breadcrumb.ts` (survives WebView kill for pending uploads).
- Vision HUD UI lives in the shell (`src/components/chat/VisionCompanionHUD.tsx`)
  and imports the module's vision utilities.

### Agent tools (`tools_*.py`, always contributed by the module)

- `arduino_led`, `arduino_read`, `arduino_pattern` — LED control, latest sensor
  readout, preset patterns (`alert`, `thinking`, `idle`, `success`).
- `robot_nod`, `robot_wave`, `robot_look_at`, `robot_express`, `robot_chime` —
  physical robot gestures/states; firmware rejections are surfaced honestly with
  the supported-command list.
- `camera_snapshot`, `screen_capture` — camera frame/sensor snapshot (no approval)
  and screen capture (approval-gated).

### Firmware surfaces

- Protocol v1: newline-delimited JSON commands `{"id","v":1,"cmd",...}` over USB
  serial CDC (115200 baud) or BLE Nordic UART Service; ACKs echo `id`/`v`/`ok`.
- `table_robot_v2_potaeto/`: compatibility firmware implements `ping` and `led`
  (with 5-minute manual LED hold and serial wake); host-testable `protocol.cpp`
  core plus static sketch tests.
- `table_robot_v3/`: sketch with Protocol v1 telemetry and full command set
  (`ping`, `nod`, `wave`, `look_at`, `express`, `chime`, `led`); reads real
  sensors and omits fields whose reads fail.

## Key concepts

- **One bridge for all consumers:** UI, tools, vision, and other modules go
  through `get_unified_bridge()`; the phone never opens serial/BLE directly.
- **Honest status:** "connected" means a transport is open; firmware
  responsiveness is separate (`last_command_at`, `protocol_version`,
  `last_error`, fresh `last_telemetry_at`). LED success is ACK-based; physical
  output is not observable.
- **Active-low LEDs:** the bridge converts software 0=off..255=bright to
  firmware wire values (0=bright..255=off) exactly once.
- **SAMP:** vision prompts can include a formatted telemetry block from the
  active bridge; disabled with `include_telemetry=false`.
- **Telemetry history:** canonical field aliases, unit normalization
  (kPa→hPa), read-only rollup/legacy reads, bounded budgets and TTL cache.

## Commands

```bash
python3 scripts/modules.py test hardware                 # backend + frontend
python3 scripts/modules.py test hardware --backend
(cd apps/orchestrator && uv run --extra dev pytest tests/test_hardware.py tests/test_vision_api.py -q)
npx vitest run src/modules/hardware
(cd src-tauri && cargo check)
# Firmware host checks (no board required)
g++ -std=c++17 -Wall -Wextra -Werror -I firmware/table_robot_v2_potaeto \
  firmware/table_robot_v2_potaeto/protocol.cpp \
  firmware/table_robot_v2_potaeto/test/test_protocol.cpp -o /tmp/opencode/test_protocol -lm
/tmp/opencode/test_protocol
apps/orchestrator/.venv/bin/python -m pytest firmware/table_robot_v2_potaeto/test/test_sketch_static.py -q
python3 scripts/check_boundaries.py
bash scripts/check-pii.sh
```

Flashing/build scripts (`scripts/build-led-compat.sh`,
`firmware/table_robot_v2_potaeto/FLASH_RUNBOOK.md`,
`firmware/table_robot_v3/README.md`) are operator actions requiring explicit
approval and hardware-in-the-loop verification; never flash automatically.

## Docs index

- [DESIGN.md](DESIGN.md) — architecture, protocol, flows, history/alerts/vision contract, flags.
- [PATTERNS.md](PATTERNS.md) — module-specific patterns and pitfalls.
- [AGENTS.md](AGENTS.md) — how an agent should work in this module.
- [docs/release-5-hardware-plan.md](docs/release-5-hardware-plan.md) — status handshake, unified bridge, history API/chart, real firmware plan.
- [docs/led-compat-firmware-plan.md](docs/led-compat-firmware-plan.md) — compatibility firmware protocol core, LED hold, safe build/flash plan.

> Files under `docs/` are dated historical designs/specs/plans for this module; many retain pre-module paths (for example `app/...` or `src/lib/...`). Treat the current code, this README, and `DESIGN.md` as authoritative; use dated files for rationale, invariants, and rollout history.

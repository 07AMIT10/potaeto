# Hardware & Vision — Agent Guide

## Read order

1. Repository root `AGENTS.md`, `docs/ARCHITECTURE.md`, `docs/PATTERNS.md`.
2. This file, then module `README.md`, `DESIGN.md`, `PATTERNS.md`.
3. Relevant code: `api.py`, `api_robot.py`, `api_vision.py`,
   `unified_bridge.py`, `arduino.py`, `ble_bridge.py`, `alerts.py`,
   `tools_*.py`; frontend under `src/modules/hardware/`; firmware under
   `firmware/`.
4. Relocated specs in `modules/hardware/docs/` (start with
   `release-5-hardware-plan.md`).

## Owned paths and boundaries

- Owned: `apps/orchestrator/app/modules/hardware/`,
  `apps/orchestrator/tests/test_arduino.py`, `test_ble_bridge.py`,
  `test_hardware*.py`, `test_robot_tools.py`, `test_unified_robot_bridge.py`,
  `test_vision_api.py`, `test_vision_tools.py`, `src/modules/hardware/`,
  `src/app/hardware/`, `firmware/`, `modules/hardware/`; firmware scripts under
  `scripts/` (`setup-arduino-udev.sh`, `build-led-compat.sh`,
  `verify-flash-image.py`).
- Declared dependency (`module.toml`): backend `telemetry` only; frontend
  `frontend_depends_on=[]`. Import telemetry only through its public package
  root; do not write telemetry tables directly.
- Do not edit kernel hubs (`app/main.py`, `agent/factory.py`, generated catalogs,
  `src/app/layout.tsx`), other modules, or frozen baseline migrations. This
  module owns no tables/migrations; register wiring in `module.py`.
- Do not expose hardware control routes to public ingress or assume device auth
  where the current router doesn't declare it.

## Commands

```bash
python3 scripts/modules.py test hardware
python3 scripts/modules.py test hardware --backend
(cd apps/orchestrator && uv run --extra dev pytest tests/test_hardware.py tests/test_hardware_history.py -q)
(cd apps/orchestrator && uv run --extra dev pytest tests/test_arduino.py tests/test_ble_bridge.py -q)
(cd apps/orchestrator && uv run --extra dev pytest tests/test_vision_api.py tests/test_vision_tools.py -q)
npx vitest run src/modules/hardware
(cd src-tauri && cargo check)
# Firmware host checks (no board required):
g++ -std=c++17 -Wall -Wextra -Werror -I firmware/table_robot_v2_potaeto \
  firmware/table_robot_v2_potaeto/protocol.cpp \
  firmware/table_robot_v2_potaeto/test/test_protocol.cpp -o /tmp/opencode/test_protocol -lm
/tmp/opencode/test_protocol
apps/orchestrator/.venv/bin/python -m pytest firmware/table_robot_v2_potaeto/test/test_sketch_static.py -q
python3 scripts/modules.py check
python3 scripts/check_boundaries.py
bash scripts/check-pii.sh
```

## Common recipes

- **Add a bridge command/gesture:** implement on `UnifiedRobotBridge` (and
  transport bridges if low-level), add/adjust API route(s) and tool wrapper,
  keep ACK correlation/timeout/error envelopes and firmware honesty metadata.
  Update `firmware/table_robot_v3/table_robot_v3.ino` (and protocol core/static
  tests if compatibility changes) and state HIL verification needs.
- **Change telemetry history:** update the fixed alias/source maps in `api.py`,
  keep SQL expressions server-controlled and parameterized, preserve read-only
  connection/query budget/cache/fallback behavior, and cover with
  `test_hardware_history*.py` and audit tests.
- **Add/change a vision endpoint or client flow:** enforce body/pixel/dimension
  caps and strict argument parsing, keep SAMP opt-in, return `503` without a
  provider (mock only via `POTAETO_VISION_MOCK`), approve-gate screen capture,
  and respect frontend image-memory bounds.
- **Change frontend hardware UI:** use `ArduinoPanel`/`ColorPicker`/
  `TelemetryChart` patterns; display connection phase and ACK status honestly,
  avoid fake chart lines/flat data, and add component tests with mocked client.
- **Firmware change:** keep protocol logic host-testable and sketch static tests
  green; preserve real-sensor-or-omit behavior and LED hold rules. Builds use
  `scripts/build-led-compat.sh` with a local `ARDUINO_CLI_CONFIG`; flashing is
  operator-only, explicitly approved, app-only, and documented in the flash
  runbook. Never flash `with_bootloader` images.

## Privacy and definition of done

- Never commit device serials/MACs, private hosts/IPs, home paths, tokens,
  captured images, raw telemetry dumps, or serial port logs containing
  identifiers. Docs/tests reference devices generically; use neutral
  placeholders.
- Done when: behavior matches `DESIGN.md`/`PATTERNS.md`, module backend +
  frontend tests pass, firmware host tests pass when firmware changed,
  `modules.py check`/`check_boundaries.py`/`check-pii.sh` pass, and `README.md`/
  `DESIGN.md`/`docs/` are updated for API, protocol, or config changes.

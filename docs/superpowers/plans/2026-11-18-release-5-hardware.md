# Hardware — LED Control and Telemetry History — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make LED control diagnosable and reliable, and turn the stored 2 Hz telemetry into a usable time-series graph with spike/anomaly visibility.

**Architecture:** Add real status/handshake/last-seen data, honor the configured port, make all hardware consumers use the unified USB/BLE bridge, add a bucketed history endpoint, and render it with a lightweight SVG chart. Replace the firmware’s placeholder sensor values with real reads.

**Tech Stack:** FastAPI, pyserial/BLE, SQLite, pytest; Next.js, React, SVG, Vitest; Arduino Nano 33 BLE Sense Rev2.

**Spec:** `docs/superpowers/specs/2026-11-18-release-5-mobile-recovery-design.md`

## Global Constraints

- The phone never opens serial/BLE directly; all control goes through the core.
- “Connected” must mean “port open + handshake/last-seen”, not just “port open”.
- LED success is ACK-based; the UI must distinguish sent, ACKed, and physically-unverified.
- History queries must be bucketed and capped; never return 1.2M raw rows.
- Firmware must emit real sensor values; a graph of constants is not acceptable.
- TDD for API/UI logic; hardware-in-the-loop checklist for the device.
- TDD steps and commits; no PII.

## Review Focus

- Phone on a remote/Tauri build reaches the core that owns the board.
- USB board on `/dev/ttyACM1` with `POTAETO_ARDUINO_PORT` set.
- Board absent: clear “not connected” state; Apply disabled.
- LED ACK timeout: visible error, no false success.
- Telemetry history: 5 min / 1 h / 24 h / 7 d windows, spikes visible.
- Graph empty when no history; no fake flat line.
- Firmware sensor read failure: field omitted or null, not a fake constant.

---

### Task 1: Real hardware status, handshake, and port config

**Files:**
- Modify: `apps/orchestrator/app/hardware/arduino.py:24-27,115-213,320-375`
- Modify: `apps/orchestrator/app/hardware/unified_bridge.py:53-77,239-253`
- Modify: `apps/orchestrator/app/api/robot.py:141-159`
- Modify: `apps/orchestrator/app/api/hardware.py:74-193`
- Modify: `deploy/potaeto-core.service:37-38`
- Test: `apps/orchestrator/tests/test_arduino.py`
- Test: `apps/orchestrator/tests/test_unified_robot_bridge.py`
- Test: `apps/orchestrator/tests/test_robot_tools.py`

**Interfaces:**
- `ArduinoBridge` adds:
  - `last_telemetry_at: float | None`
  - `last_command_at: float | None`
  - `last_error: str | None`
  - `protocol_version: int | None`
- `connect()` sends a `ping` command after opening the port; a timeout sets `last_error` but keeps the port open for retry.
- Port resolution: `POTAETO_ARDUINO_PORT` env overrides `/dev/potaeto-arduino`; discovery still falls back to VID scan.
- `GET /v1/hardware/status` returns:
  ```json
  {"connected": true, "transport": "usb|ble|none", "usb_connected": true,
   "ble_connected": false, "port": "/dev/ttyACM1", "last_telemetry_at": 176...,
   "last_command_at": 176..., "last_error": null, "protocol_version": 1}
  ```
- `GET /v1/hardware/telemetry` includes `last_telemetry_at`, `last_error`, `protocol_version`.

- [ ] **Step 1: Write the failing tests**

```python
def test_port_env_override(monkeypatch):
    monkeypatch.setenv("POTAETO_ARDUINO_PORT", "/dev/ttyACM1")
    bridge = ArduinoBridge()
    assert bridge.port == "/dev/ttyACM1"

def test_status_reports_last_seen_and_error(client, monkeypatch):
    ...
    body = client.get("/v1/hardware/status").json()
    assert "last_telemetry_at" in body
    assert "last_error" in body
```

- [ ] **Step 2: Run to verify they fail**
- [ ] **Step 3: Implement**

Read the env in `ArduinoBridge.__init__`/`get_default_bridge`; add the timestamps/error fields and update them on ACK/telemetry/timeout. Add the ping handshake with a short timeout. Extend the status/telemetry responses.

For systemd, document that `DeviceAllow` must match the actual device path; add `DeviceAllow=/dev/ttyACM1 rw` when using the override, or use a dedicated udev symlink. Do not claim a wildcard works.

- [ ] **Step 4: Run to verify they pass**
- [ ] **Step 5: Commit**

```bash
git commit -am "feat(hardware): add handshake, last-seen status, and port override"
```

---

### Task 2: One bridge for every hardware consumer

**Files:**
- Modify: `apps/orchestrator/app/tools/arduino.py:20-70`
- Modify: `apps/orchestrator/app/services/executive.py:67-70`
- Modify: `apps/orchestrator/app/api/workflows.py:323-330`
- Modify: `apps/orchestrator/app/tools/vision.py:63-64`
- Modify: `src/components/avatar/RobotRig.tsx:93`
- Modify: `src/components/avatar/Potato3DCanvas.tsx:281,493`
- Test: `apps/orchestrator/tests/test_robot_tools.py`
- Test: `apps/orchestrator/tests/test_acceptance_release_2.py`

**Interfaces:**
- All consumers use `app.api.hardware.get_bridge()` (or `get_unified_bridge()` directly) instead of `get_default_bridge()`.
- Avatar express calls use `CoreClient.robotExpress(state, durationMs)`; no relative `/v1/hardware/express` fetches.

- [ ] **Step 1: Write the failing tests**

```python
async def test_arduino_led_uses_unified_bridge(monkeypatch):
    # BLE-only unified bridge; assert arduino_led sends through it
    ...
```

```ts
it('uses the core client for avatar express', () => {
  // mock client.robotExpress; click poke; assert called
});
```

- [ ] **Step 2: Run to verify they fail**
- [ ] **Step 3: Implement the unified bridge and client calls**
- [ ] **Step 4: Run to verify they pass**
- [ ] **Step 5: Commit**

```bash
git commit -am "fix(hardware): use the unified bridge for agent, vision, and avatar paths"
```

---

### Task 3: Telemetry history API and continuous alerts

**Files:**
- Create: `apps/orchestrator/app/api/telemetry_history.py` (or add to `api/hardware.py`)
- Modify: `apps/orchestrator/app/hardware/arduino.py:395-441`
- Modify: `apps/orchestrator/app/hardware/alerts.py:58-193`
- Create: `apps/orchestrator/app/db/migrations/0010_serial_events_type_index.sql`
- Test: `apps/orchestrator/tests/test_arduino.py`
- Test: `apps/orchestrator/tests/test_executive_briefing.py`

**Interfaces:**
- `GET /v1/hardware/telemetry/history?since=<unix>&until=<unix>&fields=temp,hum,press,light,sound,prox&bucket=10` →
  ```json
  {"points": [{"t": 176..., "values": {"temp": 24.5, "hum": 45.0}}],
   "fields": ["temp","hum"], "bucket": 10, "since": 176..., "until": 176...}
  ```
- Points are bucketed (default 10 s), capped at 2,000, and use `created_at` as `t`.
- `record_event` feeds `EnvironmentalAlertManager.update()` on every telemetry frame (not only on API read); `/v1/hardware/sensors/alerts/history` returns the recent alert list.

- [ ] **Step 1: Write the failing tests**

```python
def test_history_buckets_and_caps(client, db):
    # insert 100 telemetry rows; request bucket=10; assert <= 2000 points and bucketed t
    ...
```

```python
def test_alert_manager_updates_on_ingest(db):
    # ingest a high-temp frame; assert the alert history has an entry without calling /alerts
    ...
```

- [ ] **Step 2: Run to verify they fail**
- [ ] **Step 3: Implement the history endpoint and alert feed**

Parse `payload_json`, normalize field aliases (`tempC`→`temp`, `pressHpa`→`press`, `a`→`light`), bucket by `(created_at // bucket) * bucket`, average numeric values, skip nulls, cap 2,000 points. Add an index on `serial_events(event_type, created_at)`.

- [ ] **Step 4: Run to verify they pass**
- [ ] **Step 5: Commit**

```bash
git commit -am "feat(hardware): add bucketed telemetry history and continuous alerts"
```

---

### Task 4: Client mapping and hardware status UI

**Files:**
- Modify: `src/lib/core/types.ts:210-233`
- Modify: `src/lib/core/client.ts:281-301`
- Modify: `src/components/hardware/ArduinoPanel.tsx:40-139`
- Modify: `src/components/hardware/ColorPicker.tsx:50-108`
- Test: `src/lib/core/arduino_ui.test.ts`
- Test: `src/components/hardware/ArduinoPanel.test.tsx`

**Interfaces:**
- `getTelemetry()` maps `color_rgb`, `color_hex`, `color_name`, `gyroscope`, `magnetometer`, `raw`, `last_telemetry_at`, `last_error`, `protocol_version`.
- `CoreClient.getHardwareStatus(): Promise<HardwareStatus>` → `GET /v1/hardware/status`.
- `ArduinoPanel` uses status for the badge (connected/handshaking/error), shows transport, port, last seen, and last error; disables Apply when disconnected.
- `ColorPicker` accepts `disabled` and `onSent` feedback; success copy distinguishes “sent” from “ACKed” if the API returns it.

- [ ] **Step 1: Write the failing tests**

```ts
it('maps color and last-seen telemetry', async () => {
  mockFetch.mockResolvedValue(jsonResponse({ connected: true, color_hex: '#ff0000', last_telemetry_at: 176 }));
  const data = await client.getTelemetry();
  expect(data.color_hex).toBe('#ff0000');
  expect(data.last_telemetry_at).toBe(176);
});
```

```tsx
it('disables LED apply when disconnected', () => {
  render(<ArduinoPanel client={disconnectedClient} />);
  expect(screen.getByRole('button', { name: /apply/i })).toBeDisabled();
});
```

- [ ] **Step 2: Run to verify they fail**
- [ ] **Step 3: Implement the mapping and UI states**
- [ ] **Step 4: Run to verify they pass**
- [ ] **Step 5: Commit**

```bash
git commit -am "feat(ui): show real hardware status and preserve telemetry fields"
```

---

### Task 5: Telemetry time-series chart

**Files:**
- Create: `src/components/hardware/TelemetryChart.tsx`
- Modify: `src/components/hardware/ArduinoPanel.tsx`
- Modify: `src/components/tasks/tabs/VitalsTab.tsx` (optional reuse)
- Test: `src/components/hardware/TelemetryChart.test.tsx`

**Interfaces:**
- `TelemetryChart` props:
  ```ts
  {
    points: Array<{ t: number; values: Record<string, number | null> }>;
    fields: string[];
    window: '5m' | '1h' | '24h' | '7d';
    onWindowChange: (w: '5m' | '1h' | '24h' | '7d') => void;
    alerts?: Array<{ field: string; t: number; message: string }>;
    loading?: boolean;
    error?: string | null;
  }
  ```
- Renders one SVG line per field, shared time x-axis, y-axis per selected field, hover/tap tooltip, anomaly markers. No chart library.
- Empty/loading/error states; point cap 2,000.

- [ ] **Step 1: Write the failing tests**

```tsx
it('renders a line and an empty state', () => {
  const { rerender } = render(<TelemetryChart points={[{ t: 1, values: { temp: 20 } }]} fields={['temp']} window="1h" onWindowChange={vi.fn()} />);
  expect(screen.getByTestId('telemetry-chart-line-temp')).toBeInTheDocument();
  rerender(<TelemetryChart points={[]} fields={['temp']} window="1h" onWindowChange={vi.fn()} />);
  expect(screen.getByText(/no telemetry/i)).toBeInTheDocument();
});
```

- [ ] **Step 2: Run to verify it fails**
- [ ] **Step 3: Implement the SVG chart and wire it into ArduinoPanel**

Use a 0–100% viewBox, map time to x and value to y, draw polylines, add a window selector, and a legend. Keep it lightweight and accessible; add `role="img"` and a text summary.

- [ ] **Step 4: Run to verify it passes**
- [ ] **Step 5: Commit**

```bash
git commit -am "feat(ui): add telemetry history chart with anomaly markers"
```

---

### Task 6: Real firmware sensors

**Files:**
- Modify: `firmware/table_robot_v3/table_robot_v3.ino:122,435-454`
- Test: `apps/orchestrator/tests/test_arduino.py` (normalization)
- Manual: flash + serial monitor

**Interfaces:**
- Telemetry line at 2 Hz includes:
  `{"evt":"telemetry","v":1,"t":<millis>,"tempC":..., "hum":..., "pressHpa":..., "light":..., "r":..., "g":..., "b":..., "a":..., "prox":..., "snd":..., "ax":..., "ay":..., "az":..., "gx":..., "gy":..., "gz":..., "state":...}`
- Read HTS221 (temp/hum), LPS22HB (pressure), APDS-9960 (light/color/proximity), BMI270 (accel/gyro), PDM (sound RMS). If a read fails, omit the field; never emit a placeholder.

- [ ] **Step 1: Replace the placeholder constants with sensor reads.**
- [ ] **Step 2: Flash the board and verify with a raw serial monitor.**
- [ ] **Step 3: Verify the core normalizes the new fields and the history chart shows changing values.**
- [ ] **Step 4: Run the backend tests.**
- [ ] **Step 5: Commit**

```bash
git commit -am "feat(firmware): emit real sensor telemetry"
```

---

### Task 7: Hardware-in-the-loop verification

- [ ] On the core host: `ls -l /dev/potaeto-arduino /dev/ttyACM*`, `systemctl show potaeto-core -p DeviceAllow`, `curl /v1/hardware/status`.
- [ ] From the phone: verify the status badge, transport, last seen, LED preset/apply, ACK success, and a timeout error with the board unplugged.
- [ ] Verify 5 min / 1 h / 24 h history windows and at least one visible spike.
- [ ] Run `cd apps/orchestrator && uv run --extra dev pytest -q`, `npx vitest run`, `npm run build`.
- [ ] Commit any test-only fixes.

## Self-Review

- **Spec coverage:** Tasks 1–2 fix the control path; Task 3 adds history/alerts; Tasks 4–5 surface status and graphs; Task 6 fixes the firmware; Task 7 verifies.
- **Type consistency:** `HardwareStatus`, `TelemetryHistoryPoint`, and `TelemetryChart` props are introduced once.
- **Review Focus:** Each risk has a test or a hardware checklist step.

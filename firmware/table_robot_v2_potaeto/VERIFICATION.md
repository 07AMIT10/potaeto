# Verification — v2 + Potaeto Protocol v1 compatibility image

Pre-flash sections A–C are read-only on the board and may run before the flash
gate. Sections D–H run only after the `FLASH IT …` approval from
`FLASH_RUNBOOK.md` §5. Nothing here writes flash.

## A. Host-side, before any hardware

```bash
g++ -std=c++17 -Wall -Wextra -Werror -I firmware/table_robot_v2_potaeto \
  firmware/table_robot_v2_potaeto/protocol.cpp \
  firmware/table_robot_v2_potaeto/test/test_protocol.cpp \
  -o /tmp/opencode/test_protocol -lm
/tmp/opencode/test_protocol
python3 -m pytest firmware/table_robot_v2_potaeto/test/test_sketch_static.py -q
python3 -m pytest firmware/table_robot_v2_potaeto/test/test_verify_flash_image.py -q
python3 -m py_compile scripts/verify-flash-image.py
```

Expected: `OK 0 failures`; all static tests pass; all scanner tests pass; the
scanner compiles on the host (no board needed).

## B. Build and artifact

```bash
ARDUINO_CLI_CONFIG=<arduino-cli.yaml> ./scripts/build-led-compat.sh
```

Expected: `SIZE < 983040`, `SHA256` matches `dist/manifest.txt`.

## C. Pre-flash identity attestation (read-only, allowed before the gate)

Follow `FLASH_RUNBOOK.md` §3–§4. Expected: a `Z` CRC-16 scan of
`table_robot_v2.ino.bin` reports every chunk `OK`, chunk 0 `exp=2141`, chunk 1
`exp=6572`, last chunk `exp=8695`, and:

```text
SUMMARY chunks=90 ok=90 mismatch=0 error=0 result=OK
```

Record the port, `bossac -i` output, and the scan summary in the maintenance
log. Also record the expected new-image anchors (393944 bytes, 97 chunks,
first `0x82d5`, last `0x8cb3`) for the post-write landing check.

**Verified limitation (2026-11-19):** the deployed Arduino SAM-BA extended 2.0
bootloader implements `Z` (CRC-16 over a flash range) but not `R` (byte read),
so every `bossac --read` fails with `SAM-BA operation failed`; `-i` and `-R`
work. The `Z` scan is used instead. A full match is an identity attestation at
4-KiB CRC-16 granularity — **not** a byte-for-byte backup and not a
cryptographic proof. Any mismatch or error means the restore is unverified: do
not flash. SWD is the only true byte-read path and is not available.

**Recorded result (2026-11-19):** the 90-chunk scan over USB returned
`SUMMARY chunks=90 ok=90 mismatch=0 error=0 result=OK` (chunk 0 `0x2141`,
chunk 1 `0x6572`, last `0x8695`). The deployed app matches the known v2 image at
4-KiB CRC-16 granularity, and the core restarted healthy afterwards.

## D. Raw serial capture (core stopped, board in app mode)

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

## E. Raw protocol ACKs (core stopped)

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

Then verify the LED is physically red → green → off. These wire values are
already inverted; do not compare them to app values.

## F. Post-flash, core running

```bash
systemctl --user start potaeto-core
curl -sS http://127.0.0.1:8010/v1/hardware/status | python3 -m json.tool
curl -sS -X POST http://127.0.0.1:8010/v1/hardware/led \
  -H 'content-type: application/json' \
  -d '{"r":255,"g":0,"b":0,"pattern":"solid"}' | python3 -m json.tool
```

Expected status: `connected:true`, `protocol_version:1`, `last_error:null`,
`last_command_at` fresh, `last_telemetry_at` fresh. Expected LED: `ok:true`,
`acked:true`, `error:null`.

Landing proof (runbook §6, before the reset): the `Z` scan of the new image
reports `SUMMARY chunks=97 ok=97 mismatch=0 error=0 result=OK`, chunk 0
`exp=82d5`, last chunk `exp=8cb3`. The rollback path is the same scan against
`table_robot_v2.ino.bin`, which must report `90/90 OK`.

Send app red `(255,0,0)`, green `(0,255,0)`, off `(0,0,0)` and observe the
physical LED each time.

Telemetry through the core (token from the paired device; never echo it):

```bash
curl -sS -H "Authorization: Bearer $POTAETO_DEVICE_TOKEN" \
  http://127.0.0.1:8010/v1/hardware/telemetry | python3 -m json.tool
```

Expected: `tempC`, `hum`, `raw.mx/my/mz`, `raw.acc`, `raw.conf`, `raw.err`
present; `protocol_version:1`.

## G. Sleep/wake and hold timing

1. Leave the board idle until telemetry reports `s":"SLEEPING"` (≥30 s). Send a
   raw `ping`; expect an ACK, `s":"IDLE"` within 1 s, and the status LED green.
   The ping does not hold, so it sleeps again ~30 s later.
2. Wait for `SLEEPING`, then send a raw red `led`. Expect wake + red + ACK.
   Record `t0`.
3. At `t0+30s`: LED still red; telemetry still 4 Hz.
4. At `t0+300s`: hold expires; status resumes (IDLE = green) within ~1 s.
5. At `t0+335s`: board is `SLEEPING` and the LED is off; `t` is still monotonic
   and greater than the pre-command value (no reboot).
6. Send a raw `ping` again; expect wake. This proves normal behavior resumed
   without a reboot.

## H. Regression checks

- PIR: wave a hand; expect `prox`/`gest` and confidence changes, plus servo
  motion.
- Display: TM1637 digits change with state/confidence.
- BLE: `bluetoothctl scan on` shows `TableRobot`; the core's `ble_connected`
  remains `false` (custom service, unchanged from v2).
- Watchdog: 10 minutes with no `t` reset.
- No duplicate BLE rows: using `$POTAETO_DB_PATH`,
  `sqlite3 "$POTAETO_DB_PATH" "select count(*) from serial_events where event_type='ble_telemetry' and created_at > <flash_epoch>;"` returns 0.

## I. What cannot be tested before the flash

- `Arduino_JSON` field extraction on real command lines (library code; covered
  by compile + static checks only).
- Wake-from-`SLEEPING`, hold expiry, and physical LED output.
- 4 Hz cadence, telemetry field presence, and `t` monotonicity on hardware.
- BLE/actuator/PIR/display/watchdog regressions.
- Bootloader enumeration, the `Z` identity scan, and the flash itself.
- The core's end-to-end ACK correlation and `protocol_version:1`.

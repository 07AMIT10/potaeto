# Flash runbook — v2 + Potaeto Protocol v1 compatibility image

Status: the **read-only** readback (§3–§4) is approved. The **flash write** is
**not** approved until the owner replies with the exact approval text in §5.
Nothing in this document is executed automatically. Never write the
`with_bootloader` image.

Every command before §6 is read-only on the board (`-i`, `--read`, `-R`) or
host-local. §6 is the only authorized write and it starts only after the §5
reply.

## 0. Preconditions

- Build workstation has the Task 6 artifact; `dist/manifest.txt` has `SHA256`
  and `SIZE`.
- Core host: the board enumerates as `2341:805a` (app) or `2341:005a`
  (bootloader); `/dev/ttyACM*` is `0666`; the core service runs as a system or
  user unit.
- `bossac` 1.9.1-arduino2, 1114389 bytes, SHA-256
  `eacaa540abc78db5fc878987d2f8add2f4321fdd5b2d59662e9f696144814103`.
- Rollback image: `table_robot_v2.ino.bin`, 367296 bytes, SHA-256
  `dba42a664b3d52abe62677bbea5f71b666130a7456c038bbfc37080148739197`.
- App offset `0x10000`; bootloader `0x0–0xFFFF`; max app size `983040`.
- **Never** copy or write the `table_robot_v2.ino.with_bootloader.bin` image
  (`0bbfdae3…`, 432832 bytes). It contains the bootloader and is recorded for
  identification only.

## 1. Copy the tool and images to the core host (approved tooling)

```bash
# On the build workstation
BOSSRC="$HOME/.local/share/arduino/data/packages/arduino/tools/bossac/1.9.1-arduino2/bossac"
APP=firmware/table_robot_v2_potaeto/dist/table_robot_v2_potaeto.ino.bin
ROLLBACK=~/projects/robot-firmware/build/table_robot_v2/table_robot_v2.ino.bin
sha256sum "$BOSSRC" "$APP" "$ROLLBACK"
ssh <core-host> 'mkdir -p /tmp/opencode/led-compat'
scp "$BOSSRC" "$APP" "$ROLLBACK" <core-host>:/tmp/opencode/led-compat/
```

On the host:

```bash
mkdir -p /tmp/opencode/led-compat
cd /tmp/opencode/led-compat
sha256sum bossac table_robot_v2_potaeto.ino.bin table_robot_v2.ino.bin
chmod +x bossac
./bossac --help | grep -E -- '--read|--offset'
```

Expected: `bossac` hash `eacaa540…`; app hash equals the manifest; rollback hash
`dba42a66…`; help lists `--read` and `--offset`.

## 2. Capture the pre-flash baseline (read-only)

```bash
curl -sS http://127.0.0.1:8010/v1/hardware/status | python3 -m json.tool
# Capture 20+ telemetry lines from the running core or raw serial; record the field set,
# `last_telemetry_at`, journal tail, and the current `protocol_version` (expected: null).
```

## 3. Stop the core (required before touching the port)

```bash
# Use the same scope that runs the unit.
systemctl --user stop potaeto-core        # or: sudo systemctl stop potaeto-core
systemctl --user is-active potaeto-core   # expect: inactive (or unknown for a system unit)
fuser -v /dev/ttyACM0                     # expect no output
```

If `fuser` shows a holder, do not continue.

## 4. Read back the deployed app (read-only on the board)

```bash
PORT=/dev/ttyACM0
stty -F "$PORT" 1200
for i in $(seq 1 15); do lsusb | grep -q '2341:005a' && break; sleep 1; done
lsusb | grep '2341:005a' || { echo "ABORT: bootloader not enumerated"; exit 1; }
PORT=$(ls -t /dev/ttyACM* | head -n1)

BOSSAC=/tmp/opencode/led-compat/bossac
OUT=/tmp/opencode/led-compat
"$BOSSAC" -d -U --port="$PORT" -i
"$BOSSAC" -d -U --port="$PORT" --read=16 --offset=0x0     "$OUT/probe-0x0.bin"
"$BOSSAC" -d -U --port="$PORT" --read=16 --offset=0x10000 "$OUT/probe-0x10000.bin"
xxd -g1 "$OUT/probe-0x0.bin"
xxd -g1 "$OUT/probe-0x10000.bin"
```

Expected for `probe-0x10000.bin`: first bytes `00 00 04 20 e1 64 05 00`
(SP `0x20040000`, reset vector `0x000564e1`). The `0x0` probe must differ.
**Abort** if the two probes are identical (offset ignored) or the app header is
wrong.

Then:

```bash
"$BOSSAC" -d -U --port="$PORT" --read=367296 --offset=0x10000 "$OUT/v2-readback.bin"
sha256sum "$OUT/v2-readback.bin"
```

Expected: `dba42a664b3d52abe62677bbea5f71b666130a7456c038bbfc37080148739197`.
**Abort** on any other hash. Do not proceed with a best-effort restore; an
unverified restore is not authorized.

### Readback capability (verified on the deployed board, 2026-11-19)

The deployed Arduino SAM-BA extended 2.0 bootloader rejects `--read` at both
`0x0` and `0x10000` with `SAM-BA operation failed`, for partial and page-sized
reads, with both `--read=`/`--offset=` and the legacy `-r`/`-o` syntax. `-i`
(device info) and `-R` (reset) work; nothing is written by any of these.

Consequently the readback above cannot be produced on this board.
**Stop at the flash gate.** Do not treat an unavailable readback as a matching
one, do not infer identity from telemetry alone, and do not flash. Establish
image identity another way (for example a physical SWD read) or take an explicit
owner decision before any write.

Reset back to the app and restart the core for now:

```bash
"$BOSSAC" -d -U --port="$PORT" -R
systemctl --user start potaeto-core
```

## 5. Hard approval gate — no write before this

Send the owner exactly this evidence and wait for the reply:

```text
FLASH APPROVAL REQUEST — <date>
Artifact : table_robot_v2_potaeto.ino.bin
Size     : <SIZE> bytes (limit 983040)
SHA-256  : <SHA256 from manifest>
Toolchain: arduino-cli 1.5.1, arduino:mbed_nano 4.6.0, gcc 7-2017q4
Libraries: ArduinoBLE 2.1.0, Arduino_HS300x 1.0.1, Arduino_LPS22HB 1.0.3,
           Arduino_APDS9960 1.0.4, Arduino_BMI270_BMM150 1.2.4,
           Servo 1.3.0, Arduino_JSON 0.2.2
Readback : 367296 bytes @ 0x10000, SHA-256 <READBACK>
           [matches dba42a66… | MISMATCH — STOPPED]
Rollback : table_robot_v2.ino.bin, 367296 bytes, dba42a66…
Flash    : bossac 1.9.1-arduino2, app-only, bootloader untouched
Post     : ping v:1, LED red/green/off, 4 Hz telemetry, BLE/PIR/servo/display
Reply exactly: FLASH IT <first 12 hex of SHA256>
```

The flash step is authorized only by that reply. The same approval authorizes an
automatic rollback in the same bootloader session if the post-write landing
check fails (confirm this in the reply).

## 6. Flash app-only and prove where it landed (authorized write)

Only after the §5 reply, and only with the exact reply text matching the
artifact hash prefix. Use the exact `tools.bossac.upload.pattern` from
`~/.local/share/arduino/data/packages/arduino/hardware/mbed_nano/4.6.0/platform.txt`:
`"{path}/{cmd}" {upload.verbose} --port={serial.port.file} -U -i -e -w "{bin}" -R`.
Do **not** add `--offset` or `-b` to the write; this is the same operation a
normal Arduino upload performs and preserves the bootloader. Do not reset yet.

```bash
# Core is stopped; board is in the bootloader (2341:005a).
PORT=$(ls -t /dev/ttyACM* | head -n1)
APP=/tmp/opencode/led-compat/table_robot_v2_potaeto.ino.bin
SIZE=$(stat -c %s "$APP")
[ "$SIZE" -lt 983040 ] || { echo "ABORT: size"; exit 1; }
case "$APP" in *with_bootloader*) echo "ABORT: bootloader image"; exit 1 ;; esac
"$BOSSAC" -d -U --port="$PORT" -i -e -w -v "$APP"
"$BOSSAC" -d -U --port="$PORT" --read="$SIZE" --offset=0x10000 /tmp/opencode/led-compat/post-write.bin
sha256sum /tmp/opencode/led-compat/post-write.bin
```

Expected: write/verify exits 0; the post-write readback hash equals the manifest
`SHA256`. If the hash differs, do **not** reset into the app: immediately roll
back in the same bootloader session:

```bash
"$BOSSAC" -d -U --port="$PORT" -i -e -w -v /tmp/opencode/led-compat/table_robot_v2.ino.bin
"$BOSSAC" -d -U --port="$PORT" --read=367296 --offset=0x10000 /tmp/opencode/led-compat/rollback-readback.bin
sha256sum /tmp/opencode/led-compat/rollback-readback.bin   # must be dba42a66…
"$BOSSAC" -d -U --port="$PORT" -R
```

Then stop and report.

If the landing check matches:

```bash
"$BOSSAC" -d -U --port="$PORT" -R
for i in $(seq 1 15); do lsusb | grep -q '2341:805a' && break; sleep 1; done
lsusb | grep '2341:805a' || { echo "ABORT: app did not enumerate"; exit 1; }
systemctl --user start potaeto-core
```

Expected: app enumerates as `2341:805a` within 15 s; the core starts.

## 7. Abort and rollback conditions

- Readback hash is not `dba42a66…`, or the offset probes are ambiguous → stop
  before the write.
- `--read` fails with `SAM-BA operation failed` (the deployed bootloader does
  not support readback) → stop. No readback hash means the restore is
  unverified; do not flash.
- Artifact hash/size does not match the manifest, or the path contains
  `with_bootloader` → stop.
- `bossac` hash is not `eacaa540…` → stop.
- Bootloader does not enumerate within 15 s, or the port is held → stop.
- Write/verify is non-zero → stop; retry at most once, then roll back.
- Post-write readback does not match → roll back in the same session (above).
- App does not enumerate within 15 s after reset → roll back.
- No `ping` ACK within 10 s, or `protocol_version != 1` → roll back.
- LED ACK is true but there is no physical change after checking the enclosure
  → stop and decide with the owner.
- Missing `tempC`, `hum`, `mx/my/mz`, `acc`, `conf`, or `err`; telemetry outside
  3.6–4.4 Hz; a >30 s gap; `t` resets (watchdog reboot); servo runaway; heat or
  smoke → roll back.
- Rollback uses the same app-only write with `table_robot_v2.ino.bin`, then
  verifies the readback hash `dba42a66…` and that telemetry returns. The v2
  signature after rollback is `protocol_version:null` plus ping timeouts; that
  is expected.

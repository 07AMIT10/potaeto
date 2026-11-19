# Flash runbook — v2 + Potaeto Protocol v1 compatibility image

Status: **flash performed and verified on 2026-11-19** under explicit owner
approval (“do it all” while physically present), with a clean retry after an
interrupted first write. See `VERIFICATION.md` §J for the 97/97 landing scan,
protocol v1 handshake, LED/PIR/telemetry results, and the rollback record.
This runbook remains the procedure for any future reflash: §5 still requires
explicit owner approval, and nothing is executed automatically. Never write the
`with_bootloader` image.

Every command before §6 is read-only on the board (`-i`, `Z` checksum scan,
`-R`) or host-local. §6 is the only authorized write and it starts only after
the §5 reply.

A `Z` CRC-16 match is an **identity attestation at 4-KiB granularity, not a
byte-for-byte backup**. The USB bootloader has no byte-read command.

## 0. Preconditions

- Build workstation has the Task 6 artifact; `dist/manifest.txt` has `SHA256`
  and `SIZE`.
- Core host: the board enumerates as `2341:805a` (app) or `2341:005a`
  (bootloader); `/dev/ttyACM*` is `0666`; the core service runs as a system or
  user unit.
- `bossac` 1.9.1-arduino2, 1114389 bytes, SHA-256
  `eacaa540abc78db5fc878987d2f8add2f4321fdd5b2d59662e9f696144814103`.
- `scripts/verify-flash-image.py` (this repo) and `pyserial` on the core host.
- Rollback image: `table_robot_v2.ino.bin`, 367296 bytes, SHA-256
  `dba42a664b3d52abe62677bbea5f71b666130a7456c038bbfc37080148739197`.
- App offset `0x10000`; bootloader `0x0–0xFFFF`; max app size `983040`.
  The `Z` command takes an **app-relative** offset and adds `0x10000` itself.
- v2 identity anchors (CRC-16 per 4-KiB chunk): chunk 0 `0x2141`, chunk 1
  `0x6572`, last (`0x59000`, 2752 B) `0x8695`.
- New-image anchors: 393944 bytes, 97 chunks, chunk 0 `0x82d5`, last
  (`0x60000`, 728 B) `0x8cb3`.
- **Never** copy or write the `table_robot_v2.ino.with_bootloader.bin` image
  (`0bbfdae3…`, 432832 bytes). It contains the bootloader and is recorded for
  identification only.

## 1. Copy the tool and images to the core host (approved tooling)

```bash
# On the build workstation
BOSSRC="$HOME/.local/share/arduino/data/packages/arduino/tools/bossac/1.9.1-arduino2/bossac"
APP=firmware/table_robot_v2_potaeto/dist/table_robot_v2_potaeto.ino.bin
ROLLBACK=~/projects/robot-firmware/build/table_robot_v2/table_robot_v2.ino.bin
SCANNER=scripts/verify-flash-image.py
sha256sum "$BOSSRC" "$APP" "$ROLLBACK" "$SCANNER"
ssh <core-host> 'mkdir -p /tmp/opencode/led-compat'
scp "$BOSSRC" "$APP" "$ROLLBACK" "$SCANNER" <core-host>:/tmp/opencode/led-compat/
```

On the host:

```bash
mkdir -p /tmp/opencode/led-compat
cd /tmp/opencode/led-compat
sha256sum bossac table_robot_v2_potaeto.ino.bin table_robot_v2.ino.bin verify-flash-image.py
chmod +x bossac
python3 verify-flash-image.py --help | head -5
```

Expected: `bossac` hash `eacaa540…`; app hash equals the manifest; rollback hash
`dba42a66…`; the scanner prints its usage.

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

A host-level health watchdog may restart the service within a minute. Stop it
again right after its restart, confirm `fuser` is empty, and only then touch the
port. The scan must run while no process holds `/dev/ttyACM0`; if the core
restarts mid-scan, discard that run and rescan.

## 4. Attest the deployed app (read-only CRC scan)

```bash
PORT=/dev/ttyACM0
stty -F "$PORT" 1200
for i in $(seq 1 30); do lsusb | grep -q '2341:005a' && break; sleep 0.5; done
lsusb | grep '2341:005a' || { echo "ABORT: bootloader not enumerated"; exit 1; }
PORT=$(ls -t /dev/ttyACM* | head -n1)

BOSSAC=/tmp/opencode/led-compat/bossac
OUT=/tmp/opencode/led-compat
"$BOSSAC" -d -U --port="$PORT" -i

python3 "$OUT/verify-flash-image.py" \
  --port "$PORT" \
  --image "$OUT/table_robot_v2.ino.bin"
```

Expected: one line per chunk, all `OK`, then:

```text
SUMMARY chunks=90 ok=90 mismatch=0 error=0 result=OK
```

The v2 anchors are chunk 0 `exp=2141`, chunk 1 `exp=6572`, and the last chunk
(`00059000  2752 exp=8695`). Exit code must be 0.

**Abort** on any `MISMATCH`, any `ERROR`, a short scan, or a nonzero exit. A
missing or partial attestation is not a match; do not flash.

### Why a CRC scan and not a byte backup

The deployed Arduino SAM-BA extended 2.0 bootloader implements `Z` (CRC-16 over
a flash range) but not `R` (byte read): every `bossac --read` fails with
`SAM-BA operation failed`. `-i` and `-R` work. The `Z` scan is therefore a
CRC-16 identity attestation at 4-KiB granularity, not a byte-for-byte backup and
not a cryptographic proof. If any chunk differs, stop; SWD is the only true
byte-read path and is not available.

Reset back to the app and restart the core for now:

```bash
"$BOSSAC" -d -U --port="$PORT" -R
for i in $(seq 1 30); do lsusb | grep -q '2341:805a' && break; sleep 0.5; done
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
Identity : Z CRC-16 scan, 367296 bytes @ app 0x0, 90/90 chunks OK
           (first 2141, second 6572, last 8695; v2 SHA-256 dba42a66…)
           CRC-16 attestation at 4-KiB granularity, not a byte backup
           [matches the known v2 image | MISMATCH — STOPPED]
Rollback : table_robot_v2.ino.bin, 367296 bytes, dba42a66…
Flash    : bossac 1.9.1-arduino2, app-only, bootloader untouched
Landing  : Z CRC-16 scan of the new image before reset, 97/97 chunks OK
           (first 82d5, last 8cb3)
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
OUT=/tmp/opencode/led-compat
BOSSAC=$OUT/bossac
APP=$OUT/table_robot_v2_potaeto.ino.bin
SIZE=$(stat -c %s "$APP")
[ "$SIZE" -lt 983040 ] || { echo "ABORT: size"; exit 1; }
case "$APP" in *with_bootloader*) echo "ABORT: bootloader image"; exit 1 ;; esac
"$BOSSAC" -d -U --port="$PORT" -i -e -w -v "$APP"

# Landing check before any reset: CRC-16 scan of the new image.
python3 "$OUT/verify-flash-image.py" \
  --port "$PORT" \
  --image "$APP"
```

Expected: write/verify exits 0; the scan reports 97 chunks and

```text
SUMMARY chunks=97 ok=97 mismatch=0 error=0 result=OK
```

with chunk 0 `exp=82d5` and the last chunk (`00060000  728 exp=8cb3`). If any
chunk reports `MISMATCH` or `ERROR`, do **not** reset into the app: immediately
roll back in the same bootloader session:

```bash
"$BOSSAC" -d -U --port="$PORT" -i -e -w -v "$OUT/table_robot_v2.ino.bin"
python3 "$OUT/verify-flash-image.py" \
  --port "$PORT" \
  --image "$OUT/table_robot_v2.ino.bin"
# must print SUMMARY chunks=90 ok=90 mismatch=0 error=0 result=OK
# only then reset:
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

- The §4 scan does not report `90/90 OK` (any `MISMATCH`, any `ERROR`, short
  scan, nonzero exit) → stop before the write.
- `Z` replies are malformed or time out (`ERROR`) → stop. An unavailable or
  partial attestation is not a match.
- Artifact hash/size does not match the manifest, or the path contains
  `with_bootloader` → stop.
- `bossac` hash is not `eacaa540…` → stop.
- Bootloader does not enumerate within 15 s, or the port is held → stop.
- Write/verify is non-zero → stop; retry at most once, then roll back.
- The §6 landing scan does not report `97/97 OK` → roll back in the same
  session (above), do not reset into the app.
- The rollback scan does not report `90/90 OK` → stop in the bootloader and
  report; do not reset.
- App does not enumerate within 15 s after reset → roll back.
- No `ping` ACK within 10 s, or `protocol_version != 1` → roll back.
- LED ACK is true but there is no physical change after checking the enclosure
  → stop and decide with the owner.
- Missing `tempC`, `hum`, `mx/my/mz`, `acc`, `conf`, or `err`; telemetry outside
  3.6–4.4 Hz; a >30 s gap; `t` resets (watchdog reboot); servo runaway; heat or
  smoke → roll back.
- Rollback uses the same app-only write with `table_robot_v2.ino.bin`, then the
  `Z` scan must report `90/90 OK` and telemetry must return. The v2 signature
  after rollback is `protocol_version:null` plus ping timeouts; that is
  expected.

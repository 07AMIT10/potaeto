# Table Robot v2 + Potaeto Protocol v1 (compatibility sketch)

## Provenance
- Upstream: separate local repo `~/projects/robot-firmware` (not part of this repository).
- Vendored from working tree commit: `16a8ec8446bdccc3aaba242f70a5c8c7e559f21b`.
- Sketch last changed by commit: `27d1bcfb8e613783fafdb4415cb839c56180bea4`.
- Upstream source path: `firmware/table_robot_v2/table_robot_v2.ino`.
- Upstream source SHA-256: `31a5288a30dc55eb117b5f8b61c55bd16bf09b631b3f192952c4955c9172db0c`.
- Deployed/prebuilt app image (`table_robot_v2.ino.bin`): 367296 bytes,
  SHA-256 `dba42a664b3d52abe62677bbea5f71b666130a7456c038bbfc37080148739197`,
  linked at app offset `0x10000`.
- The `with_bootloader` image (432832 bytes,
  SHA-256 `0bbfdae3b82a36dd58783929d8d85ae93aff01bfff40881b5555c1888879e7ee`)
  is recorded for identification only. **Never flash it.**

The sketch is copied verbatim in the first commit. Later commits add only the
Protocol v1 layer, the serial activity/wake policy, and the manual LED hold.

## Scope
Deployed feature set preserved: BLE `TableRobot` service, watchdog, sleep/PIR,
TM1637 display, servo on D6, HS300x temperature/humidity, LPS22HB pressure,
APDS9960 colour/proximity/gesture, BMI270/BMM150 IMU, PDM sound, and 4 Hz
telemetry. Protocol subset: `ping`, `led`. This is not `table_robot_v3`.

## Build

Prerequisites on the build workstation:

- `arduino-cli` 1.5.1
- `arduino:mbed_nano` core 4.6.0
- `arm-none-eabi-g++` 7-2017q4 (installed with the core)

Libraries:

- `ArduinoBLE 2.1.0`
- `Arduino_HS300x 1.0.1`
- `Arduino_LPS22HB 1.0.3`
- `Arduino_APDS9960 1.0.4`
- `Arduino_BMI270_BMM150 1.2.4`
- `Servo 1.3.0`
- `Arduino_JSON 0.2.2`

Install:

```bash
arduino-cli core install arduino:mbed_nano@4.6.0 --config-file <arduino-cli.yaml>
arduino-cli lib install ArduinoBLE@2.1.0 --config-file <arduino-cli.yaml>
arduino-cli lib install Arduino_HS300x@1.0.1 --config-file <arduino-cli.yaml>
arduino-cli lib install Arduino_LPS22HB@1.0.3 --config-file <arduino-cli.yaml>
arduino-cli lib install Arduino_APDS9960@1.0.4 --config-file <arduino-cli.yaml>
arduino-cli lib install Arduino_BMI270_BMM150@1.2.4 --config-file <arduino-cli.yaml>
arduino-cli lib install Servo@1.3.0 --config-file <arduino-cli.yaml>
arduino-cli lib install Arduino_JSON@0.2.2 --config-file <arduino-cli.yaml>
```

Compile:

```bash
arduino-cli compile \
  --config-file <arduino-cli.yaml> \
  --fqbn arduino:mbed_nano:nano33ble \
  --build-path /tmp/opencode/fw-build-v2-potaeto \
  --warnings all --no-color \
  firmware/table_robot_v2_potaeto
```

Reproducible build (two builds, size/hash check, manifest, `dist/` copy):

```bash
ARDUINO_CLI_CONFIG=<arduino-cli.yaml> ./scripts/build-led-compat.sh
```

Tests (host only, no board):

```bash
g++ -std=c++17 -Wall -Wextra -Werror -I firmware/table_robot_v2_potaeto \
  firmware/table_robot_v2_potaeto/protocol.cpp \
  firmware/table_robot_v2_potaeto/test/test_protocol.cpp \
  -o /tmp/opencode/test_protocol -lm
/tmp/opencode/test_protocol
python3 -m pytest firmware/table_robot_v2_potaeto/test/test_sketch_static.py -q
```

### Verified build

Recorded by `scripts/build-led-compat.sh` (`SOURCE_DATE_EPOCH=1700000000`):

```text
SIZE=393944
SHA256=2b705934bdc62dcc2d809399e02cb9014d2eb713f4d2423d85be6a79176fa404
REPRODUCIBLE=yes
```

- Toolchain: `arduino-cli` 1.5.1, `arduino:mbed_nano` 4.6.0, `arm-none-eabi-g++`
  (GNU Tools for Arm Embedded Processors 7-2017-q4-major) 7.2.1.
- Libraries: the seven versions listed above.
- Two consecutive builds with the same `SOURCE_DATE_EPOCH` produced
  bit-identical app images; the recorded hash covers that build.
- App size limit is `983040` bytes; the artifact is well below it.
- The build produces only the app image; the bootloader is never part of it.

`dist/` is ignored by git. The `manifest.txt` beside the image records the same
values plus one `library=` line per installed library.

## Protocol v1

Newline-terminated JSON over USB CDC at 115200 baud. Command:

```json
{"id":"cmd_ab12cd34","v":1,"cmd":"led","r":0,"g":255,"b":255,"pattern":"solid"}
```

ACK (echoes the applied wire values; this is an app-red request after the
core's inversion):

```json
{"id":"cmd_ab12cd34","v":1,"ok":true,"action":"led","r":0,"g":255,"b":255,"pattern":"solid"}
```

`ping` returns `{"id":...,"v":1,"ok":true,"result":"pong"}`. Unknown commands
return `{"id":...,"v":1,"ok":false,"error":"Unknown command: ..."}`. Patterns
are `solid`, `breathe`, and `blink`; an unknown pattern returns `ok:false` and
does not change the applied state.

Wire values are active-low: `0` is full brightness and `255` is off, exactly as
the core sends them. The firmware accepts them as-is.

| Input | Activity / wake | Starts or refreshes hold |
|---|---|---|
| `ping` | yes | no |
| `led`, valid fields | yes | yes, 5 minutes |
| `led`, unknown pattern | yes | no (returns `ok:false`) |
| unknown command | no | no |

While the hold is active the board stays awake and status/sleep LED writes are
suppressed, so the commanded colour is not overwritten. After the hold
expires, normal status and sleep behaviour resumes without a reboot.

## Licensing
Upstream licensing is not confirmed in this repository. Treat this sketch as
private/internal; do not publish it to the public mirror.

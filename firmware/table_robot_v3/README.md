# Table Robot Firmware v3 (Arduino Nano 33 BLE Sense Rev2)

> **Deployed Legacy v2 robot:** do not flash this sketch on that robot. Use
> [`../table_robot_v2_potaeto/`](../table_robot_v2_potaeto/) for a v2-compatible
> image that ACKs `ping`/`led` and preserves the deployed telemetry.

This sketch implements Potaeto's Protocol v1 command channel and the
Legacy-compatible telemetry stream. It is the firmware the core expects: a
board running only telemetry firmware accepts serial writes but never ACKs
`led`, so `POST /v1/hardware/led` reports `Command cmd_… timed out`.

## Root cause of the LED timeout

The board observed in the field was running an older/external Legacy sketch that
streams telemetry (`tempC`, `hum`, `pressHpa`, `snd`, `prox`, `ax/ay/az`, …) but
does not parse Potaeto's `{"id","v","cmd"}` commands or ACK them. The core
correctly reports that as a command timeout; it is not a colour-mapping bug.

Flashing this sketch replaces that telemetry-only firmware with one that:

- ACKs every command with `{"id":…, "v":1, "ok":true, …}`;
- echoes applied LED values in the `led` ACK;
- keeps the same Legacy field names so existing dashboards keep working;
- reads the real HTS221, LPS22HB, APDS-9960, BMI270, and PDM sensors and omits
  fields whose read fails instead of emitting placeholder constants.

## Build and flash (host, not the agent)

Prerequisites: `arduino-cli`, the `arduino:mbed_nano` core, and these libraries:

```bash
arduino-cli core install arduino:mbed_nano
arduino-cli lib install ArduinoBLE
arduino-cli lib install Arduino_JSON
arduino-cli lib install Arduino_HTS221
arduino-cli lib install Arduino_LPS22HB
arduino-cli lib install Arduino_APDS9960
arduino-cli lib install Arduino_BMI270_BMM150
```

Compile (no board required):

```bash
arduino-cli compile --fqbn arduino:mbed_nano:nano33ble firmware/table_robot_v3
```

Flash the board that the core owns (substitute the enumerated port):

```bash
arduino-cli upload -p /dev/ttyACM0 --fqbn arduino:mbed_nano:nano33ble firmware/table_robot_v3
```

If the board enumerates as `/dev/ttyACM1`, export
`POTAETO_ARDUINO_PORT=/dev/ttyACM1` for the core and make sure
`/etc/systemd/system/potaeto-core.service` has an exact
`DeviceAllow=/dev/ttyACM1 rw` line (systemd `DeviceAllow` does not accept globs
and does not reliably follow symlinks).

## Protocol v1

Command (newline-terminated JSON, USB 115200 baud or BLE NUS):

```json
{"id":"cmd_ab12cd34","v":1,"cmd":"led","r":0,"g":255,"b":0,"pattern":"solid"}
```

ACK:

```json
{"id":"cmd_ab12cd34","v":1,"ok":true,"action":"led","r":0,"g":255,"b":0,"pattern":"solid"}
```

Commands: `ping`, `nod`, `wave`, `look_at`, `express`, `chime`, `led`.
`ping` returns `result: "pong"`. The core sends `ping` immediately after opening
the port; a timeout sets `last_error` and the status UI shows
“Firmware not responding”, even while telemetry keeps arriving.

## Hardware-in-the-loop gate (not yet run)

1. Flash, then open a raw monitor: `arduino-cli monitor -p /dev/ttyACM0 -c baudrate=115200`.
2. Confirm telemetry lines at ~2 Hz contain changing `tempC`, `hum`,
   `pressHpa`, `light`, `snd`, `ax/ay/az`, `gx/gy/gz`; fields whose sensor is
   absent must be omitted, never constant.
3. Send `{"id":"cmd_ping","v":1,"cmd":"ping"}` and confirm a `pong` ACK.
4. Send an `led` command and confirm the ACK plus a visible colour change.
5. On the core host: `curl -s localhost:8010/v1/hardware/status` shows
   `protocol_version: 1`, a recent `last_command_at`, and `last_error: null`.
6. From the phone: the badge reads Connected, Apply is enabled, and a successful
   apply says “acknowledged by firmware (physical output not verified)”.
7. Unplug the board and confirm the badge flips to Disconnected, Apply is
   disabled, and no false success is shown.

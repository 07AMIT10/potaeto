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

## Licensing
Upstream licensing is not confirmed in this repository. Treat this sketch as
private/internal; do not publish it to the public mirror.

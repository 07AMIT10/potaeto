# Wearable Edge Node — Reference Hardware Profile

The watch app targets **Wear OS 2-class standalone devices** (`minSdk 26`,
`targetSdk 28`) with low RAM and no phone companion required. This document
describes the capabilities the code relies on — not a specific retail unit.

## Platform baseline

- Standalone Wear OS 2 / Android API 28-class device; no Wear Health Services
  or cloud relay dependency.
- Low-RAM class (≤512 MB envelope): keep collectors bounded, avoid large
  in-memory buffers, stream gzip-compressed NDJSON chunks to disk, and release
  sensor registrations deterministically.
- Standard Android `SensorManager` / `LocationManager` / `AudioRecord` APIs;
  no root, hidden framework APIs, or OEM SDKs.

## Sensor and radio capabilities

- **IMU:** accelerometer + gyroscope (optional uncalibrated/fused orientation
  sensors) for motion, cadence, and wrist context.
- **Optical / physiological:** heart-rate sensor
  (`android.sensor.heart_rate`, `BODY_SENSORS` permission) and, on devices that
  expose it, a vendor-private raw optical/PPG sensor discoverable through
  `SensorManager`; off-body/wrist detection is used when present.
- **Environmental / motion:** barometric pressure, ambient light, magnetometer,
  step counter, step detector, significant motion, wrist-tilt/gesture where
  available.
- **Connectivity / I/O:** Wi-Fi, Bluetooth/BLE, GNSS/location, microphone.
  NFC is optional and not required.

## Runtime constraints to design for

1. **Non-wakeup sensor variants** are preferred for continuous streaming;
   wakeup variants may stop delivering while the screen is off on some devices.
2. **Background capture needs a foreground service.** On API 28-class devices,
   ordinary activity listeners stop receiving events while asleep; the
   collection service owns the foreground notification and wake lock, and
   unregisters sensors cleanly on stop.
3. **Wireless development/upload paths** (Wi-Fi ADB, Wi-Fi upload) are the
   reliable workflow; do not assume USB ADB availability in the field.
4. **Capabilities vary by device/OEM.** Probe sensors and features at runtime
   and degrade honestly when a sensor or radio is absent; keep the config
   loader tolerant of unknown keys and device-specific limits.
5. **Never commit device identifiers** (model names, serials, MAC addresses,
   unit IDs, private network addresses, or measured personal health traces).
   Keep local inventories outside Git.

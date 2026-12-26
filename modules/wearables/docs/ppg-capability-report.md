# Optical PPG & Heart-Rate Integration Notes

On supported Wear OS 2-class hardware, optical pulse (PPG) samples and heart
rate can be acquired through standard Android `SensorManager` APIs from a
foreground service, without root or an OEM SDK. Sensor naming, batching
behavior, and even availability vary by device; the app must probe capabilities
at runtime and fail gracefully.

## Capabilities the module relies on

- **Heart rate:** standard `android.sensor.heart_rate` (requires `BODY_SENSORS`
  when the platform enforces it), delivered as beat-to-beat/bpm events after
  the sensor's own lock period.
- **Raw optical / PPG:** where a device exposes a vendor optical sensor through
  `SensorManager`, the watch app records its full values vector, preserving
  all channels. The raw sensor is kept separate from `heart_rate_bpm` so raw
  waveforms never masquerade as clinical measurements.
- **Off-body / wrist detection:** optional sensor or wrist-tilt/step fusion to
  suppress readings when the watch is not being worn.
- **Optical mode coordination:** avoid concurrent heart-rate and raw-optical
  registrations unless the target device is verified to handle them; shed or
  downgrade optical modes under low battery or thermal pressure.

## Integration rules

1. Always preserve every float of the sensor event values array; do not drop
   channels or silently rescale them.
2. Keep raw optical acquisition unbatched when FIFO batching produces delivery
   gaps on the target HAL; verify behavior by runtime probe rather than assuming
   the same batching rules as IMU sensors.
3. Prefer non-wakeup sensor variants for continuous streaming and always run
   acquisition inside a foreground service with deterministic unregister on
   stop.
4. Treat server-side DSP results (resting HR, HRV, SQI, motion flags) as
   estimates derived from noisy signals; enforce quality gates and never
   present raw optical values as a medical diagnosis.
5. Never commit measured personal PPG/HR traces, device sensor identifiers, or
   hardware inventory details to the repository; use synthetic fixtures and
   generic capability/config descriptions in docs and tests.

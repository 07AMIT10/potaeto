# Wearable Edge Node — Power & Performance Guidance

Low-RAM Wear OS 2 watches are battery-constrained and have aggressive OEM
background management. This page records the design guidance without
publishing measurements from any individual device.

## Power drivers to account for

1. **Display / ambient mode** and interactive screen time dominate idle drain.
2. **OEM watch faces and health services** may poll optical heart-rate sensors
   periodically in the background when idle.
3. **Background sync and app-store services** can wake the CPU and cause churn.
4. **Continuous radio use** (Wi-Fi/ADB/Bluetooth) adds steady drain; upload
   paths should batch and back off.
5. **High-rate sensors** (raw optical PPG, continuous GNSS) are expensive;
   reserve them for intentional bounded sessions.
6. **OEM battery management** can kill background services unless the watch app
   is exempted or uses a foreground service with the right wake-lock strategy.

## Design guidance for capture profiles

- Prefer FIFO-batched IMU sampling for long background motion logging; verify
  batching works on the target HAL before relying on it.
- Run raw optical PPG and GNSS only for bounded sessions (e.g., 10–30 minutes)
  and stop them deterministically when the session ends.
- In eco profiles, avoid a continuous wake lock: acquire short-lived wake
  locks around chunk flushes, PPG bursts, and sync/upload, and keep session
  rotation bounded.
- Keep a bounded queue; drop/summarize explicitly rather than growing memory or
  storage without limit.
- Verify battery and temperature behavior on real hardware; record local
  observations outside Git, never device identifiers or personal health traces.

## Reversible OEM bloat controls

`apps/wear/scripts/debloat-watch.sh` offers reversible per-user actions:

```bash
apps/wear/scripts/debloat-watch.sh --status
apps/wear/scripts/debloat-watch.sh --apply
apps/wear/scripts/debloat-watch.sh --ultra-low-power
apps/wear/scripts/debloat-watch.sh --restore
```

OEM-specific package lists vary by device and are supplied locally at runtime
via `POTAETO_WEAR_OEM_PACKAGES="pkg.one pkg.two"` rather than committed to the
repository. The script never uses `pm uninstall`; every action is reversible
with `--restore`.

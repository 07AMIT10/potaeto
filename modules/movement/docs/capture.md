# Movement capture: automatic walk detection and the on-device spike

Status of this phase:

- **Code: implemented and host-verified** (Vitest, `tsc`, Next build, `cargo check`,
  Android/Kotlin debug APK build).
- **On-device spike: PENDING / BLOCKED.** No phone was attached in the build
  environment (`adb devices` empty), so none of the battery, recall, Freecess,
  or Tauri-relaunch numbers below are measured. The exact procedure and the
  commands are in [Spike procedure](#spike-procedure); the missing evidence is
  listed in [Measured vs pending](#measured-vs-pending).

This document describes the Android capture engine, not the archive UI. The
archive, imports, and server pipeline are covered in their own docs.

## What runs on the phone

One foreground service, `com.potaeto.movement.WalkRecorderService`, with the
manifest type `health|location`. It has two phases:

| Phase | Foreground type | Sensors | GPS |
|---|---|---|---|
| Armed | `health` (API 34+; untyped below 34) | batched `TYPE_STEP_COUNTER`, one-shot re-armed `TYPE_SIGNIFICANT_MOTION`, `TYPE_STEP_DETECTOR` only after a trigger | off |
| Recording | `health\|location`, upgraded with a second `startForeground()` call | step detector stays on for cadence | 1 Hz fused, `LocationManager.GPS_PROVIDER` fallback |

`stopWithTask="false"` keeps the walk alive when the task is swiped away. Tauri
must not exit while armed: the host calls `prevent_exit()` on
`RunEvent::ExitRequested` only when the native armed flag is set.

### Why these sensor choices

- Step counters and step detectors on many Wear OS/Android devices are
  **non-wake-up** sensors. They do not wake the application processor, so a walk
  can go unnoticed until the next wake. `TYPE_SIGNIFICANT_MOTION` is the
  wake-up trigger.
- The step counter is the source of truth for totals (10 s latency, cumulative
  since boot). The step detector is the timing source for cadence (< 2 s
  latency). Cadence is never computed from counter deltas.
- The stop counter can reset on reboot (and on some builds at midnight). A
  decrease is treated as a reset, never as negative steps.
- `TYPE_SIGNIFICANT_MOTION` is one-shot and is re-armed after **every** trigger,
  including triggers that end in a rejected candidate.
- The watcher registers batching (`maxReportLatencyUs = 5 s`) but never assumes
  it: cadence comes from event timestamps.

### Watchdog and boot

`AlarmManager.setAndAllowWhileIdle` fires every 15 minutes while armed. It needs
no special permission and runs in Doze. `BootAndClockReceiver` handles:

- `BOOT_COMPLETED`, `MY_PACKAGE_REPLACED` — services and alarms are gone; the
  persisted preference re-arms the watcher.
- `TIME_SET`, `TIMEZONE_CHANGED` — same re-arm path; existing timestamps are
  never rewritten, so only display changes.
- The internal watchdog action — restarts the service if the process died.

`directBootAware="false"`: the phone must be unlocked once after a reboot before
the watcher can start.

On boot or process restart, an open session is **resumed only when
`ACCESS_BACKGROUND_LOCATION` is granted**. Otherwise it is finalised at the last
persisted point and uploaded; the server classifies the short/uncertain result
as a candidate. A force-stop cannot be recovered by any of this; the next launch
finalises the open row.

The detector's step total is persisted on every 30 s heartbeat
(`sessions.steps`, schema v3), so a resumed automatic walk continues from the
persisted count and does not lose or double-count the pre-restart steps.

### Degradation when location is missing

The watcher never silently fails:

- No activity recognition → the toggle cannot be armed (the `health` foreground
  service and both step sensors depend on it).
- No `ACCESS_BACKGROUND_LOCATION` → steps are still detected and recorded, but
  the service does **not** add the `location` type while backgrounded. It posts a
  dismissible notification that opens the setup panel, where the owner can grant
  “Allow all the time”. Tap-to-start keeps working.
- Location services off or fine/coarse denied → no GPS; the session is marked
  route-unavailable, never given a fabricated route.

### Tauri lifecycle

- The process is held alive only while the watcher is armed. Disarming lets the
  app exit normally.
- Tauri `#15671`: keeping the process alive across a swipe can leave the
  relaunched Activity without a WebView. On `RunEvent::Resumed`, if no webview
  window exists, the host recreates the `main` window.
- The WebView is never the recording engine. Sensors, GPS, SQLite, and alarms
  live in Kotlin; JS receives state events only while visible.
- While armed, `MainActivity` does not also start the 3-minute `KeepAliveService`
  (`shortService`), which would add a second notification and time out.

## Detection thresholds

Feature window = trailing detector timestamps. `cadence = 60·(n−1)/span`,
`cv = sd(inter-step intervals)/mean(interval)`, `longest_pause = max interval`.

| Stage | Rule | Rationale |
|---|---|---|
| Candidate trigger | significant motion, or a batched counter delta ≥ 6 steps | the only wake-up sources while armed |
| Candidate (30 s) | `n ≥ 28`, `cadence ≥ 54 spm`, `CV ≤ 0.55` | catches slow walking, rejects shuffles/gestures |
| Candidate timeout | 90 s without confirmation → back to armed | bounds detector-on time |
| Confirm (60 s) | `steps ≥ 60`, `60 ≤ cadence ≤ 150 spm`, `CV ≤ 0.45`, `longest_pause ≤ 5 s` | normal walking is 100–130 spm; household bursts are irregular |
| Provisional GPS | starts at confirmation; first 45 s never stop the session | cheap false-positive cost |
| Classify (180 s) | good fixes (`accuracy ≤ 30 m`) ≥ 70 %, median speed 0.6–2.5 m/s, displacement ≥ 150 m → **outdoor**; good fixes < 50 % or median accuracy > 50 m or displacement < 100 m → **indoor** (stop GPS, keep steps); median speed > 3 m/s → **vehicle** (end walk) | shopping and treadmill walking are real walks without a usable route |
| End | no detector event for 120 s **and** speed < 0.3 m/s → stationary end; speed > 3 m/s or 10 min without steps while moving → vehicle end | a two-minute stop is the end of a walk; slow movement without steps must not keep GPS on forever |

Every candidate/confirm/walking window is logged as
`POTAETO_MOVEMENT window stage=… n=… cadence=… cv=… longest_pause_ms=…` in
debuggable builds. These values are the tuning dataset for the spike; they are
not persisted per window.

Automatic sessions are written with `source=auto`, which lets the server's
dedupe precedence (`tap > import > auto`) prefer an explicit walk that overlaps.
Automatic rows use the allowed `auto_start` / `auto_end` events; the terminal
payload carries steps, cadence, CV, route status, duration, and fix count. It
never contains coordinates.

## OEM battery-management checklist (one time)

Sideloading avoids app-store review, not OEM sleep management. Menu names vary by OEM.

1. **Settings → Apps → Potaeto → Battery → Unrestricted.**
2. **Settings → Battery → Background usage limits:** remove Potaeto from
   *Sleeping apps* and *Deep sleeping apps*; add it to *Never sleeping apps* if
   offered; turn **off** automated unused-app sleep where available.
3. Disable daily auto-optimization or accept overnight closes.
4. Disable adaptive battery while testing (optional; re-enable afterwards).
5. **Settings → Apps → Potaeto → Permissions → Location → Allow all the time.**
6. Keep the app in Recents (*Keep open* if offered); do **not** swipe it away.
7. Re-check after a firmware update: an OEM update can re-add an app to a sleep list.

Read-only checks the app can perform: `isIgnoringBatteryOptimizations`,
`getAppStandbyBucket` (expect `active`/`working_set`), process importance
(expect `IMPORTANCE_FOREGROUND_SERVICE` while armed), notification enablement.
The sleeping-app lists have no public API and are not scraped.

## Spike procedure

`scripts/movement-spike.sh` runs the measurement protocol. It takes no device
serial and no host; it uses the only attached device (or `ANDROID_SERIAL`).

```bash
# 1. Build and install
npm run build
npx tauri android build --debug --target aarch64 --apk
adb install -r src-tauri/gen/android/app/build/outputs/apk/universal/debug/app-universal-debug.apk

# 2. Grant, in this order (setup panel): activity recognition →
#    notifications → while-using location → Allow all the time → Unrestricted,
#    then the OEM battery checklist above.

# 3. Scenarios (60 minutes each by default)
bash scripts/movement-spike.sh idle
bash scripts/movement-spike.sh walk     # walk for the full hour
bash scripts/movement-spike.sh reboot   # reboot mid-walk, then keep walking

# Quick smoke (not a measurement run)
DURATION_MIN=5 bash scripts/movement-spike.sh idle
```

Each run: resets `batterystats`, records the charge counter and battery level,
waits the scenario duration with the screen off, then prints:

- charge-counter delta (mAh) and `%/hour`;
- Freecess lines mentioning the package and their count;
- `dumpsys activity services` state for the service;
- app flush markers from logcat (a proxy for persisted fixes);
- standby bucket, Doze whitelist, and battery temperature.

Raw output goes to `${OUT_DIR:-${TMPDIR:-/tmp}/potaeto-movement-spike}/` and is
never committed. Three runs per scenario, same starting level (±2 %), same
route, same temperature; report the median.

Also collect during the walk:

```bash
adb logcat -b all -v threadtime | grep -E "POTAETO_MOVEMENT|Freecess|WalkWatcher|Gnss"
adb shell dumpsys activity services com.potaeto.app
adb shell dumpsys sensorservice | grep -iE "step|significant|active|wake"
```

Do not trust the rounded Settings percentage; the charge counter is the unit of
measurement. The first ten minutes after unplugging are not representative.

### Manual checks (Kotlin has no unit harness)

The detector is covered by the build plus these checks on the phone:

| Check | Expected |
|---|---|
| Arm from the setup toggle | notification “Watching for a walk”, `foreground types=256` (`health`) in logcat |
| Ride in a car / handle the phone | candidate windows logged, no confirmed walk, detector released within 90 s even when no further step events arrive (the timeout runnable, not a step callback, releases it) |
| Walk 10 minutes, screen off | confirm logged, `foreground types=264` (`health\|location`), fixes flushed, `source=auto` |
| Stop walking 2 minutes | `walk ended reason=stationary` using the persisted step total; row finalised, upload attempt, notification returns to watching |
| Indoor classification / GPS error | GPS stops, detector speed is cleared to unknown, and a subsequent 120 s no-step stretch ends as `stationary` instead of waiting for the 10-minute moving cap |
| Walk indoors without GPS | classify `indoor`, GPS stops, steps kept, route marked unavailable |
| Reboot while armed | service back within 2 minutes, notification present, no duplicate session |
| Reboot mid-walk with background location | same session resumed, `gps_gap` event, one session, `resumed walking steps=<persisted>` and the final `auto_end` step count includes both halves |
| Reboot mid-walk without background location | row finalised, uploaded, no resume |
| Turn the toggle off | notification gone; a tap session already recording continues, then stops |
| Swipe the app away and relaunch | UI renders (window recreated if needed), service still alive |
| Deny background location | detected walk posts the location prompt, no silent failure |

## Measured vs pending

| Metric | Pass threshold | Measured |
|---|---|---|
| Armed idle drain (screen off) | ≤ 1.0 %/hour | **PENDING** |
| Walk GPS drain (1 Hz) | ≤ 8 %/hour | **PENDING** |
| Walk recall (5 walks) | ≥ 4/5 | **PENDING** |
| Detection latency p95 | ≤ 60 s | **PENDING** |
| GPS start after confirmation | ≤ 20 s | **PENDING** |
| False sessions, 30 min household | 0 | **PENDING** |
| GPS minutes on false positives | ≤ 3 min | **PENDING** |
| Freecess freezes | 0 | **PENDING** |
| Service uptime during armed idle | 100 % of 15-min checks | **PENDING** |
| Reboot resume | ≤ 2 min | **PENDING** |
| Blank WebView after swipe/relaunch | 0 | **PENDING** |
| Crashes / ANRs | 0 | **PENDING** |

No on-device numbers have been claimed. Update this table only with output from
`scripts/movement-spike.sh` and the matching logcat/dumpsys evidence.

## Verification status

Already verified on the host (not on a phone):

- The full backend suite, the targeted Vitest suite, `npx tsc --noEmit`, the
  Next.js static export, and `scripts/check-pii.sh`.
- The API ↔ tool E2E: importing the GPX fixtures through
  `POST /v1/movement/import`, then comparing `GET /v1/movement/summary` with
  `MovementTools.movement_summary` for the same user produced exact equality of
  totals.

Still pending (none of these has been observed or measured; do not mark them
as passed):

1. **On-device spike (idle / walk / reboot).** No phone was attached in the
   build environment (`adb devices` empty). Install
   `src-tauri/gen/android/app/build/outputs/apk/universal/debug/app-universal-debug.apk`
   (`adb install -r …`), complete the permissions and OEM battery checklist, then
   run the three scenarios:

   ```bash
   bash scripts/movement-spike.sh idle
   bash scripts/movement-spike.sh walk
   bash scripts/movement-spike.sh reboot
   ```

2. **One live agent chat turn with a provider configured.** Ask “how far did I
   walk this week?” and confirm the reply matches the exact summary totals and
   includes a route card that opens the session detail. The fixture E2E did not
   call a model provider, so this remains unverified.

3. **One devtools network pass over `/movement`.** With devtools network
   logging open, confirm the only host contacted is the owner's core: no
   external tile, font, sprite, or analytics requests. The built-output grep is
   clean, but no browser session has been observed.

## Known limitations

- A user force-stop cancels alarms and broadcasts; the next launch finalises the
  interrupted session. No app can survive this.
- `TIME_SET`/`TIMEZONE_CHANGED` re-arm the watcher but cannot restore time that
  passed during a powered-off interval.
- Automatic detection requires the step counter. A phone without one keeps
  tap-to-start and imports; the toggle refuses to arm.
- Adding the `location` type to a running `health` service while backgrounded is
  the highest-risk platform behaviour in this design. It is guarded by the
  background-location grant and must be verified in the spike.
- Per-window features are logged, not stored; the detector dataset is logcat,
  not a table. A later task can add a `detector_window` table if tuning needs it.

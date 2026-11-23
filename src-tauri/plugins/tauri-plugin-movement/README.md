# tauri-plugin-movement

Local Tauri 2 plugin that owns native Android movement capture (GNSS) and the
background upload path. Capture is tap-to-start in this phase; the automatic
step watcher lands with the detector task.

## Layout

```
src/lib.rs        plugin builder, shared API, platform dispatch
src/models.rs     MovementState + MovementPermissions (camelCase wire format)
src/commands.rs   #[tauri::command] entry points (plugin:movement|...)
src/mobile.rs     JNI bridge to the Kotlin MovementPlugin
src/desktop.rs    compile-safe idle stub for desktop/iOS
android/          Android library project
  MovementPlugin.kt        @TauriPlugin, session anchor, config, permission flows
  MovementStore.kt         WAL SQLite: sessions / points / events
  LocationSource.kt        fused 1 Hz fixes with a GPS fallback
  WalkRecorderService.kt   health|location FGS, flush/heartbeat/upload
  Uploader.kt              envelope, chunks, events, complete, local delete
  MovementConfig.kt        EncryptedSharedPreferences (URL + token)
  MovementNotifications.kt persistent low-importance notification
  MovementPermissions.kt   check + foreground dialog + settings screens
permissions/      ACL: default.toml exposes every allow-* command
```

## Commands

| JS call | Kotlin method | Returns |
| --- | --- | --- |
| `plugin:movement\|configure { baseUrl, token }` | `configure` | `MovementState` |
| `plugin:movement\|arm` | `arm` | `MovementState` |
| `plugin:movement\|disarm` | `disarm` | `MovementState` |
| `plugin:movement\|start` | `start` | `MovementState` |
| `plugin:movement\|stop` | `stop` | `MovementState` |
| `plugin:movement\|pause` | `pause` | `MovementState` |
| `plugin:movement\|resume` | `resume` | `MovementState` |
| `plugin:movement\|get_state` | `getState` | `MovementState` |
| `plugin:movement\|request_permissions` | `getPermissionGrants` (read-only) | `MovementPermissions` |
| `plugin:movement\|request_foreground_permissions` | `requestForegroundPermissions` | `MovementPermissions` |
| `plugin:movement\|open_system_settings { target }` | `openSystemSettings` | `MovementPermissions` |
| `plugin:movement\|register_listener { event, handler }` | inherited | `void` |
| `plugin:movement\|remove_listener { event, channelId }` | inherited | `void` |

`getPermissionGrants` is deliberately not named `requestPermissions` or
`checkPermissions`: the Tauri `Plugin` base class already owns both names for
its own ACL flow.

Events: `addPluginListener('movement', 'state')` receives
`{armed, recording, sessionId, startedAt, points, error}`. `startedAt` is UTC
epoch milliseconds; `points` is read from SQLite, so a recreated WebView sees
the live walk.

## Flow

1. The JS bridge reads `potaeto_core_url` + `potaeto_device_token` from
   `localStorage` and calls `configure` before `arm`/`start`.
2. `configure` persists the pair in `EncryptedSharedPreferences`. HTTPS is
   required in release builds; plain HTTP is accepted only in a debuggable APK.
3. `start` writes the `sessions` row first, then starts the foreground service.
   The service gets 1 Hz fixes (fused, GPS fallback), writes them in one
   transaction every 5 s, and heartbeats every 30 s.
4. `stop` marks the session complete and uploads:
   `POST /v1/movement/sessions` → chunked
   `POST /v1/movement/sessions/{id}/points` (max 1000, no gzip) → `events` →
   `complete`. Local rows are deleted only after the completed session is
   acknowledged. Failures keep the rows and retry with backoff on the next
   service start or app launch.
5. A process death leaves the row `open`; the next launch resumes it at
   `last_seq + 1` with a `gps_gap` event. A session older than six hours is
   finalised and uploaded instead.

## Permissions

Manifest: `ACTIVITY_RECOGNITION`, `POST_NOTIFICATIONS`, fine/coarse/background
location, `FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_HEALTH`,
`FOREGROUND_SERVICE_LOCATION`, `RECEIVE_BOOT_COMPLETED`. The service is declared
`foregroundServiceType="health|location"` with `stopWithTask="false"`; on API
34+ it starts with both types when activity recognition is granted and with
`location` alone otherwise.

Foreground grants use the runtime dialog. Background location and Samsung
battery settings are separate system screens the app opens but cannot grant.

## Manual on-device checklist

No instrumentation suite exists in v1. After installing a debug APK on the
phone:

1. Open `/movement`, expand **Recording setup**, and walk the four steps.
   Verify each one; the badge must read **Ready** (or at least
   **Tap-to-start ready**).
2. Tap **Record a walk**, allow location if prompted, and lock the screen.
3. Leave it for five minutes with the phone in a pocket, then stop from the
   notification (the notification must stay visible and offer Pause/Stop).
4. `adb shell dumpsys activity services com.potaeto.app` shows the
   `WalkRecorderService` with `health|location`.
5. `adb logcat -s PotaetoMovementService PotaetoMovementLocation` shows
   `foreground types=…`, `recording session=act_…`, periodic
   `flushed points=…`, and finally
   `upload acked session=…` / `complete status=…`.
6. Kill the process mid-walk (`adb shell am force-stop com.potaeto.app`), reopen
   the app, and confirm recording resumes with a `gps_gap` event rather than a
   new session.
7. With the server reachable, confirm the session appears in the archive and
   the phone's local `movement.db` no longer contains it.
8. If the service is recreated without an attached session and Stop comes from
   the notification, it must finalise the open row instead of doing nothing:
   logcat shows `finalizing orphan from stop action session=act_…` followed by
   the normal upload markers. A 401/403 in the upload log means the device token
   is stale and the phone must be re-paired; a 400/422 means a version mismatch.
   Neither is retried.

Never paste real coordinates, tokens, or hostnames into a report.

## Building

Host check:

```sh
cd src-tauri && cargo check
```

Android (needs JDK 17 + Android SDK, run from the repo root):

```sh
npx tauri android build --debug --target aarch64 --apk
```

The Tauri CLI includes `android/` through `cargo:android_library_path`; do not
add the module to `src-tauri/gen/android` by hand.

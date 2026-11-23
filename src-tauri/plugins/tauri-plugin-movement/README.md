# tauri-plugin-movement

Local Tauri 2 plugin that will own native movement capture (GNSS + step
watcher) on Android. This crate is the skeleton: the Rust ↔ Kotlin ↔ JS wiring
is complete, but no service, sensor, database, or upload runs yet.

## Layout

```
src/lib.rs        plugin builder, shared API, platform dispatch
src/models.rs     MovementState + MovementPermissions (camelCase wire format)
src/commands.rs   #[tauri::command] entry points (plugin:movement|...)
src/mobile.rs     JNI bridge to the Kotlin MovementPlugin
src/desktop.rs    compile-safe idle stub for desktop/iOS
android/          Android library project
  .../MovementPlugin.kt   @TauriPlugin, in-memory stub state, permission checks
permissions/      default.toml exposes every allow-* command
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
| `plugin:movement\|request_permissions` | `requestPermissions` | `MovementPermissions` |
| `plugin:movement\|register_listener { event, handler }` | inherited | `void` |
| `plugin:movement\|remove_listener { event, channelId }` | inherited | `void` |

Every command is wrapped in the `movement:default` capability, registered in
`src-tauri/capabilities/mobile.json` only.

Events: `addPluginListener('movement', 'state')` receives
`{armed, recording, sessionId, startedAt, points, error}`. `startedAt` is UTC
epoch milliseconds.

## Skeleton limits

- `configure` validates `baseUrl`/`token` and persists nothing (Task 13 stores
  them in app-private storage).
- The Kotlin state is in memory: `armed`/`recording` flip, `sessionId` stays
  `null`, `points` stays `0`, and everything resets with the process.
- `requestPermissions` reports current grants; it never opens a dialog, because
  background location requires a separate settings-page grant.
- No foreground service is declared in the manifest yet; the permission
  declarations from the design are already present.

## Building

Host check:

```sh
cd src-tauri && cargo check
```

Android (needs JDK 17 + Android SDK, run from the repo root):

```sh
npx tauri android build --debug --apk
```

The Tauri CLI includes `android/` through `cargo:android_library_path`; do not
add the module to `src-tauri/gen/android` by hand.

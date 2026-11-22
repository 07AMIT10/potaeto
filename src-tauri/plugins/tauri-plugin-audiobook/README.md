# tauri-plugin-audiobook

Local Tauri 2 plugin that gives Potaeto a native audiobook player on Android.
The webview keeps using the `<audio>` engine on desktop/web; on Android this
plugin owns the single audio pipeline so playback survives screen-off and
webview reloads.

## Layout

```
src/lib.rs        plugin builder, shared API, platform dispatch
src/models.rs     AudioState + PlayRequest (camelCase wire format)
src/commands.rs   #[tauri::command] entry points (plugin:audiobook|...)
src/mobile.rs     JNI bridge to the Kotlin AudiobookPlugin
src/desktop.rs    compile-safe idle stub for desktop/iOS
android/          Android library project (Media3 1.11.1)
  .../AudiobookPlugin.kt   @TauriPlugin, parses args, starts service, events
  .../AudiobookPlayer.kt   process-wide ExoPlayer + MediaSession, sleep timer
  .../AudiobookService.kt  MediaSessionService, notification, ±30s buttons
  .../AudiobookModels.kt   @InvokeArg payloads and AudioState
permissions/      default.toml exposes every allow-* command
```

## Commands

| JS call | Kotlin method | Returns |
| --- | --- | --- |
| `plugin:audiobook\|initialize` | `initialize` | `AudioState` |
| `plugin:audiobook\|play { request }` | `play` | `AudioState` |
| `plugin:audiobook\|pause` | `pause` | `AudioState` |
| `plugin:audiobook\|resume` | `resume` | `AudioState` |
| `plugin:audiobook\|stop` | `stop` | `AudioState` |
| `plugin:audiobook\|seek_to { positionMs }` | `seekTo` | `AudioState` |
| `plugin:audiobook\|set_rate { rate }` | `setRate` | `AudioState` |
| `plugin:audiobook\|set_sleep_timer { durationMs }` | `setSleepTimer` | `void` |
| `plugin:audiobook\|get_state` | `getState` | `AudioState` |
| `plugin:audiobook\|dispose` | `dispose` | `void` |
| `plugin:audiobook\|register_listener { event, handler }` | inherited | `void` |
| `plugin:audiobook\|remove_listener { event, channelId }` | inherited | `void` |

`play` receives the request object already unwrapped by the Rust command, so
Kotlin parses `PlayRequest` directly. Every command is wrapped in the
`audiobook:default` capability (`src-tauri/capabilities/mobile.json`).

Events: `addPluginListener('audiobook', 'state')` receives an `AudioState`
snapshot on every ExoPlayer state change and once a second while playing.

## Playback behaviour

- One ExoPlayer + MediaSession per process (`AudiobookPlayer.getInstance`).
- Speech audio attributes (`C.USAGE_MEDIA` + `AUDIO_CONTENT_TYPE_SPEECH`) with
  audio focus; becoming-noisy pause; `WAKE_MODE_LOCAL`.
- HLS is selected explicitly with `MimeTypes.APPLICATION_M3U8` because ticket
  URLs have no extension; everything else is progressive.
- Metadata title/artist/artwork feeds the lock-screen notification; chapter
  markers are attached to `MediaItem` extras as `chapters` bundles.
- Speed is clamped to `0.5..3.0`, seek increments are 30 s.
- Sleep timer uses a main-looper `Handler`; the wall-clock deadline is stored
  in `SharedPreferences` so a service restart keeps the deadline.
- `AudiobookService` (foreground, type `mediaPlayback`) uses channel
  `audiobook_playback` and exposes -30s/+30s media button preferences.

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

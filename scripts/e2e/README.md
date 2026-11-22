# On-device E2E (Android)

Scripts for exercising the debug APK against a disposable local core. They
drive the real Next.js UI through the Tauri WebView's Chrome DevTools socket,
so they exercise React handlers, not just the HTTP API.

## Prerequisites

- Android device with USB debugging; `adb devices` shows it as `device`.
- Debug APK installed (`com.potaeto.app`), built from this worktree.
- Core reachable from the phone through `adb reverse tcp:8010 tcp:8010`.
- `ffmpeg`/`ffprobe` available. Either put them on `PATH` or set
  `POTAETO_E2E_FFMPEG_DIR` to the directory that contains both.
- `uv` for the Python dependencies in `apps/orchestrator`.
- The WebView must be debuggable (true for `--debug` APKs). The socket is
  `webview_devtools_remote_<pid>`; `connect-devtools.sh` forwards it to
  `127.0.0.1:9222`.

## Setup

```bash
export POTAETO_E2E_FFMPEG_DIR="<ffmpeg-dir>"
export POTAETO_LIBRARY_SCAN_ROOTS="<folder-with-audiobooks>"
export JAVA_HOME="<jdk-17>"
export ANDROID_HOME="<android-sdk>"
export NDK_HOME="$ANDROID_HOME/ndk/28.2.13676358"
NEXT_PUBLIC_CORE_URL=http://127.0.0.1:8010 \
  POTAETO_ALLOW_LOCAL_CORE_URL=1 npm run build -- --webpack
npx tauri android build --debug --target aarch64 --apk
adb reverse tcp:8010 tcp:8010
adb install -r src-tauri/gen/android/app/build/outputs/apk/universal/debug/app-universal-debug.apk
# Only when switching from another signing key (this clears app data):
# adb install -r ... || (adb uninstall com.potaeto.app && adb install ...)
adb shell pm clear com.potaeto.app
adb shell am start -n com.potaeto.app/.MainActivity
```

The build bakes `NEXT_PUBLIC_CORE_URL` into the client bundle. `127.0.0.1`
inside the phone reaches the host because of `adb reverse`; the production
build guard requires `POTAETO_ALLOW_LOCAL_CORE_URL=1` for this deliberate local
build.

## Run

```bash
# core (fresh DB + library), host token, seed book, phone pairing, all suites
POTAETO_E2E_FFMPEG_DIR="<ffmpeg-dir>" \
POTAETO_LIBRARY_SCAN_ROOTS="<folder>" \
  scripts/e2e/run-all.sh --reset

# or individually
scripts/e2e/start-core.sh --reset
scripts/e2e/pair.sh
uv run --project apps/orchestrator python scripts/e2e/test-notes.py
uv run --project apps/orchestrator python scripts/e2e/test-polestar.py
uv run --project apps/orchestrator python scripts/e2e/test-library.py
uv run --project apps/orchestrator python scripts/e2e/test-remote.py
```

Results and screenshots go to `/tmp/opencode/e2e-phone/`. Raw logcat is saved
there too; redact before sharing.

## What each script does

| Script | Coverage |
| --- | --- |
| `start-core.sh` | Fresh `data/e2e-phone.db`, library enabled, ffmpeg on PATH, ticket secret, insecure cookie opt-out for plain HTTP |
| `pair-code.py` | Opens a second SQLite connection and issues a single-use `u_local` code |
| `pair-device.py` | Home → real `/pair` form → device name → waits for `/chat` |
| `connect-devtools.sh` | Re-forwards the WebView DevTools socket after each relaunch |
| `seed-library.py` | 5-minute generated M4B with two chapters, work/recording/chapter/asset rows |
| `test-notes.py` | Overflow menu → Notes; create, confirm, search hit/miss; API check |
| `test-polestar.py` | Goal composer, milestone via authenticated API, progress composer, Plan/Journey tabs |
| `test-library.py` | Browse, play (native Media3), pause, seek, resume, chapter jump, +30 s, progress row, end-of-book replay |
| `test-remote.py` | Host-enqueued `play`/`pause`/`resume`/`seek` on `/chat` and `/library`; verifies applied acks and player state |

## Notes and limitations

- Pairing and UI actions use CDP `Runtime.evaluate` against the real DOM.
  `uiautomator dump` sees the WebView as one native node, so ADB text/tap
  automation cannot reach the form fields.
- The remote-control bridge is mounted on `/chat` and `/library`. On a
  book-less surface it now publishes the position/status after applying a
  command instead of only heartbeating.
- Screenshots use CDP `Page.captureScreenshot`; `adb exec-out screencap` is
  useful for status-bar/real-device evidence.
- Debug rebuilds preserve app data. A core DB reset invalidates the device
  token; `pair.sh` detects that via `/v1/auth/me` and re-pairs.

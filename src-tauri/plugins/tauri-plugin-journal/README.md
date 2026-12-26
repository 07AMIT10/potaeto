# tauri-plugin-journal

Local Tauri 2 plugin that owns the Android journal segment vault: crash-safe
sealing of 30-second segments into app-private storage with a WAL SQLite
manifest, the 1 GiB phone cap, recovery on load/boot, and the daily reminder
alarm. Modelled on `tauri-plugin-movement` (WAL store, boot re-arm receiver,
encrypted config hand-off).

## Layout

```
src/lib.rs        plugin builder, shared API, platform dispatch
src/models.rs     wire structs (camelCase): SealedSegmentResult, JournalSessionRecord, RecoverResult, ...
src/commands.rs   #[tauri::command] entry points (plugin:journal|...)
src/mobile.rs     JNI bridge to the Kotlin JournalPlugin
src/desktop.rs    compile-safe stub; vault commands reject as unavailable
android/          Android library project
  JournalPlugin.kt        @TauriPlugin commands; load() -> recover() + event
  JournalStore.kt         WAL SQLite sessions/segments; seal/recover/export; cap
  JournalBootReceiver.kt  reminder alarm + boot/time-change re-arm + recovery
  JournalConfig.kt        EncryptedSharedPreferences (URL + token)
  JournalPrefs.kt         persisted reminder choice
  src/test/.../JournalStoreTest.kt   Robolectric JVM tests (junit + robolectric)
permissions/      ACL: default.toml exposes every allow-* command
```

## Commands

| JS call | Kotlin method | Returns |
| --- | --- | --- |
| `plugin:journal\|configure { baseUrl, token }` | `configure` | `ConfigureResult` |
| `plugin:journal\|seal_segment { sessionId, seq, segmentId, fileName, mime, startedWallIso, bytes }` | `sealSegment` | `SealedSegmentResult {sha256, bytes, path}` |
| `plugin:journal\|list_sessions` | `listSessions` | `JournalSessionRecord[]` |
| `plugin:journal\|get_session { sessionId }` | `getSession` | `JournalSessionRecord` (rejects fixed `journal: session not found`) |
| `plugin:journal\|mark_acked { sessionId, seqs }` | `markAcked` | `AckResult` |
| `plugin:journal\|clear_backed_up { sessionId, seqs }` | `clearBackedUp` | `AckResult` (deletes files, keeps tombstone rows) |
| `plugin:journal\|delete_session { sessionId }` | `deleteSession` | `AckResult` |
| `plugin:journal\|recover` | `recover` | `RecoverResult {adopted, dropped, partial}` |
| `plugin:journal\|export_session { sessionId }` | `exportSession` | `ExportResult {path}` |
| `plugin:journal\|schedule_reminder { hour, minute, timezone }` | `scheduleReminder` | `AckResult` |
| `plugin:journal\|cancel_reminder` | `cancelReminder` | `AckResult` |
| `plugin:journal\|register_listener { event, handler }` | inherited | `void` |
| `plugin:journal\|remove_listener { event, channelId }` | inherited | `void` |

Events: `addPluginListener('journal', 'recover')` receives
`{adopted, dropped, partial, pendingSessions}` when the plugin loads.

## Durability rules (spec §6.1/§6.2)

`sealSegment` writes `seg-NNN.part`, flushes + `channel.force(true)`, streams
SHA-256, renames to `seg-NNN.seg`, then inserts the manifest row
(`CONFLICT_IGNORE` on `(session_id, seq)`; a duplicate seal returns the
existing row). The 1 GiB cap is checked before any byte is written; a refusal
rejects with `vault_full:<totalBytes>`. `recover()` deletes stale `.part`
files, adopts orphaned `.seg` files by hashing them, marks shrunk files
`recovered_partial` and vanished files `dropped`. Never log tokens, hosts, or
segment payloads — logs here are fixed strings plus counts.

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

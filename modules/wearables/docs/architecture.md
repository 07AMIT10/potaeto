# Potaeto Wearables Edge Node

Standalone Wear OS 2 acquisition-and-actuation client (`apps/wear`, `com.potaeto.wear`) paired with the Potaeto FastAPI backend (`/v1/wearables/*`).

## Architecture

- **Watch (`apps/wear`):** Pure-Kotlin Wear OS app (`minSdk 26`, `targetSdk 28`, `com.google.android.wearable.standalone=true`). Uses `SensorManager` directly (no Wear Health Services dependency, no Data Layer cloud relay, no phone companion required).
  - `CollectionService` owns sensor registration (`HandlerThread` callbacks + bounded `ArrayBlockingQueue` + dedicated writer `HandlerThread`), gzip-compressed NDJSON chunk rotation, and wake locks. Non-eco profiles hold a bounded (4 h) session `PARTIAL_WAKE_LOCK`; in `eco_continuous` the continuous lock is explicitly released and only short-lived transient locks are acquired around FIFO flushes (5 s), duty-cycled PPG bursts (25 s), and sync/upload (45 s).
  - Every sample preserves the full `SensorEvent.values` array (`x`), monotonic `SensorEvent.timestamp` nanoseconds (`t`), accuracy (`a`), sequence (`q`), and session-anchor-derived UTC milliseconds (`u`).
  - `TokenVault` stores the paired bearer token using Android Keystore AES/GCM (`EncryptedSharedPreferences`) and fails loudly if Keystore storage is unavailable.
  - `UploadWorker` (`WorkManager`) retries pending chunks with exponential backoff; `WifiRequester` explicitly acquires Wi-Fi for private LAN targets when Bluetooth-tethered.
- **Core (`apps/orchestrator`):**
  - Migration `0025_wearables.sql`: `wearable_sessions`, `wearable_chunks`, `wearable_inventories`, `wearable_commands`.
  - Migration `0026_wearables_analytics.sql`: `wearable_session_analytics` (cached DSP summary/series per session) and `wearable_audio_clips` (opt-in watch voice notes).
  - `WearablesStore`: verifies SHA-256, bounded gzip decompression, and NDJSON v1 schema before writing immutable mode `0600` files to `POTAETO_WEARABLES_DIR` (default `<db parent>/wearables`).
  - `WearableCommandRepo`: strictly allow-listed downlink actions (`haptic_pattern`, `show_prompt`, `dismiss_prompt`, `stop_session`, `set_config`) with monotonic sequence and TTL expiry.

## API Contract (`/v1/wearables`, authenticated via `require_device`)

Device-facing:

- `GET /health` — connectivity and device-identity check.
- `PUT /inventory` / `GET /inventory?device_id=` — store/retrieve app-level capability & sensor snapshot.
- `POST /sessions` — idempotent session manifest registration (`201` created, `200` duplicate, `409` mismatch).
- `PUT /sessions/{session_id}/chunks/{chunk_id}` — upload gzip NDJSON chunk (`X-Potaeto-SHA256`, `X-Potaeto-Stream`, `X-Potaeto-Sequence`, `X-Potaeto-Samples`).
- `POST /sessions/{session_id}/complete` — idempotent session completion (also computes and caches DSP analytics).
- `GET /sessions/{session_id}` — session metadata & acknowledged chunks.
- `GET /sessions?limit=` — list the authenticated user's sessions.
- `POST /commands` / `GET /commands?after=&limit=` / `POST /commands/{id}/ack` — allow-listed actuator/prompt/config queue, polling, and acknowledgement.
- `POST /pair-code` — mint a one-time watch pairing code (5-minute validity).
- `POST /audio?clip_id=&session_id=&duration_ms=&sample_rate=` (`X-Potaeto-SHA256`) / `GET /audio` / `GET /audio/{clip_id}.wav` — opt-in voice-note upload, listing, and download.

Dashboard:

- `GET /overview` — devices, inventories, sessions (with analytics), command history, and audio clips.
- `GET /sessions/{session_id}/analysis` — cached or freshly computed DSP metrics and downsampled series.
- `POST /sessions/{session_id}/analyze` — force recomputation after a periodic sync.
- `GET /commands/history?device_id=&limit=` — recent commands and watch replies.
- `GET /devices/{device_id}/config` — desired vs applied config envelope (plus `spec` bounds metadata and `unsupported_keys` for the device build).
- `PUT /devices/{device_id}/config` — merge partial `overrides` with optimistic `base_revision` (`409` when stale); older builds also receive the legacy `set_config` subset as a wake-hint (`legacy_wake_hint_enqueued`).
- `GET /devices/{device_id}/config/history?limit=` / `POST /devices/{device_id}/config/rollback` — revision history and rollback to a historical revision.
- `GET /config/spec` — server spec metadata (types, bounds, defaults, scopes) used for dashboard form hints.
- `GET /overview` additionally returns `device_configs` (desired/applied revision + ack status per device).

The dashboard Device Config panel edits the desired-state config (Capture, PPG & HR, wrist gating, sync/radio, battery, analysis flags) and shows Desired vN vs Applied vM with ack status; changes apply on the watch's next sync. One-click Eco 30m/60m and Manual sync presets are partial desired-config PUTs, not `set_config` commands.

Command delivery is pull-based: the watch polls on its own schedule, so in `eco_continuous` (30/60-minute sync) a command can expire before it is ever fetched. The dashboard marks `pending` commands past `expires_at` as `expired` rather than pretending they are still deliverable. `set_config` accepts `sync_interval_min` in `0..180`; `0` means manual sync only (no periodic upload).

## Building & Testing

```bash
# Backend contract & repository tests
cd apps/orchestrator
uv run pytest tests/test_wearables_repo.py tests/test_wearables_api.py -q

# Watch JVM tests + debug APK
cd apps/wear
./gradlew :app:testDebugUnitTest :app:assembleDebug
```

## Pairing & Diagnostics

1. Create a pairing code on the server host:
   ```bash
   cd apps/orchestrator
   python -m app.cli pair --user u_local
   ```
2. Pair via the watch UI (**Pair/Cfg**) or via ADB intent extras:
   ```bash
   adb shell am start -a com.potaeto.wear.ACTION_PAIR \
     --es base_url "https://potaeto.example.com" \
     --es device_name "wear-edge-01" \
     --es code "<pairing-code>" \
     --ez auto_pair true
   ```
3. Run the app-level sensor survey export:
   ```bash
   adb shell am start -a com.potaeto.wear.ACTION_EXPORT_INVENTORY --ez auto_export true
   ```

## Privacy & Data Governance

- High-rate streams (and optional experimental raw PPG) are opt-in and user-started; listeners unregister deterministically on stop.
- Wearable data is experimental personal sensing, not medical telemetry or clinical diagnosis.
- Never commit device serials, MAC addresses, private hostnames/IPs, tokens, or raw sensor payloads. Run `scripts/check-pii.sh` before committing.

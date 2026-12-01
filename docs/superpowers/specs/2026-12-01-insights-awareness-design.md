# Potaeto — Insights Awareness Layer & Telemetry Foundation

**Date:** 2026-12-01
**Status:** Approved — implementation in progress
**Owner:** maintainer
**Repo:** Anveshak
**Phase:** 1 — room + system awareness (personal behaviour is a later phase)

**Implementation plans:**
- `docs/superpowers/plans/2026-12-01-telemetry-foundation.md` (storage, rollups, host sampler)
- `docs/superpowers/plans/2026-12-01-insights-awareness.md` (patterns, API, chat notes, Patterns UI)

---

## 1. Intent

Potaeto gains an **ambient awareness layer** for the room it sits in and the host it runs on.

It watches minutely sensor and host telemetry, finds recurring shapes ("episodes"), lets the
user attach a plain-language cause ("the cleaner", "evening lights", "the backup window"), and
proactively mentions occurrences in chat. A **Patterns** section in the app lets the user see,
label, and correct what it has noticed. The same awareness is available to the agent as context,
so ordinary chat answers ("is the room good for sleep?") are grounded in what has actually been
happening.

The point is not charts. The point is: **the room and the machine acquire a vocabulary.** Once a
shape has a name, Potaeto can recognise it again, mention it, and use it as context.

This design also carries the storage work identified in the 2026-11-24 optimization audit. That
work is not a detour: minutely history is the substrate the awareness layer reads.

---

## 2. Why now

- The room sensor has produced continuous telemetry for 7+ days: ~2.2M rows, ~3.7 Hz.
- The host has no queryable history. It writes a plain-text health line every 5 minutes and
  nothing else (no battery, disk, lock state, wifi, or room correlation).
- The existing daily `Digest` job is a single `memory_search`; it has no awareness of the room.
- The user already asks Potaeto environmental questions manually (for example, whether the
  current room conditions are good for sleep). The answers are point-in-time and not grounded in
  history.
- The 2026-11-24 audit measured the cost of the current storage shape and produced a concrete
  plan: separate telemetry DB, typed raw samples, 1m/1h rollups, batched writes. This design
  turns that plan into a product layer.

---

## 3. Goals

1. **Isolate telemetry.** Separate telemetry SQLite database, typed raw samples, 1m/1h/1d rollups,
   batched writer, retention tiers. The app DB stays small and fast to back up.
2. **Log the host.** A 60-second host sampler covering CPU, memory, thermals, disk, battery/AC,
   lid, lock/idle, wifi, and uptime, stored in a small dedicated host DB.
3. **Detect episodes.** Change-point and multi-signal sequence detection over 1-minute data,
   producing bounded episodes with evidence.
4. **Cluster into patterns.** Recurring episodes become candidate patterns with a signature,
   usual time window, duration, and strength.
5. **Name and correct.** The user can name a pattern in chat or in the Patterns section, and can
   correct individual occurrences. No wizard, no threshold tuning.
6. **Notify in chat.** When a named pattern recurs, Potaeto posts a short note in the current
   conversation. Post-hoc, capped, hedged until confidence is earned.
7. **Give the agent context.** A compact awareness summary is available to every chat turn, plus
   a tool for detail.
8. **Show the Patterns section.** A small app surface to see candidates, named patterns, recent
   occurrences, and to label/correct them.
9. **Stay private.** Local-only, aggregate host metrics, no raw audio, no screenshots, no personal
   behaviour phase in v1.

---

## 4. Non-goals (v1)

- Personal behaviour insights (sleep, mood, productivity, focus). Later phase.
- Telegram delivery. Chat only in v1 (owner decision).
- Automatic causal inference. The system never declares "the cleaner came"; it matches a shape
  the user named and reports it.
- A charting dashboard. Sparklines and occurrence lists only.
- A threshold-tuning panel, rule editor, or naming wizard.
- New database engines (DuckDB, InfluxDB, TimescaleDB, QuestDB). SQLite is sufficient at this
  scale; revisit only at the documented thresholds.
- Firmware changes. The device's stuck `SLEEPING` state and saturated proximity are known
  limitations; v1 works from deltas and multi-signal evidence.
- Multi-user, multi-household, multi-device.
- Cloud sync of telemetry.

---

## 5. Anti-goals (failure modes)

- Potaeto confidently saying "the cleaner came" when it did not.
- A notification stream that becomes noise; the user mutes it.
- Patterns built from gaps, sentinel zeros, or stuck sensors.
- Telemetry writes or analytical reads adding latency to chat, health, or the serial loop.
- Unbounded raw/host retention, or backups that grow with telemetry.
- A surveillance feel: process names, screenshots, microphone audio, keystrokes, browsing.
- A pattern-management product with more UI than the awareness it delivers.
- A design that only works if the user remembers to open a page.

---

## 6. Constraints

- **Host:** single-user 8 GB-class laptop used as an always-on self-hosted host; memory is
  typically mostly used, the core runs in a ~512 MB cgroup, and free disk is ample for the
  retention targets in this document.
- **Data rate:** ~3.7 frames/s, ~317k rows/day, 2.2M rows/7d, 917 MB current DB.
- **SQLite runtime:** 3.45.1. The WAL-reset corruption window is 3.7.0–3.51.2; upgrade to
  >= 3.51.3 is a tracked risk and a prerequisite for long-running telemetry.
- **Existing infrastructure:** durable cron scheduler with SQLite leases, workflow steps
  (`tool`, `llm`, `condition`, `notify`, `memory_add`), `alerts.py` EMA/hysteresis, message
  store with `sync_changes`, device auth, approval gating.
- **No heavy analytics dependencies.** Use the Python standard library (`statistics`, `math`,
  `datetime`, `zoneinfo`). `numpy` exists transitively via the voice stack but must not become an
  undeclared application dependency.
- **Payload quirks:** aliases (`temp`/`tempC`, `press`/`pressHpa`, `light`/`a`, `sound`/`snd`,
  `prox`/`proximity`), pressure kPa vs hPa (scale values < 200 by 10), v2/v3 state codes differ,
  sound scale differs, `tempC: 0` is a disabled-sensor sentinel, `t` is device uptime millis (not
  wall clock), duplicate BLE frames exist.
- **Time:** store UTC epoch milliseconds. Display in the configured user timezone. Chat message
  timestamps are UTC text. Device `t` is not a wall clock; use server receive time.
- **Delivery:** in-app chat only. No Telegram in v1.

---

## 7. Measured baseline (2026-12-01, read-only)

| Measure | Value |
|---|---|
| `serial_events` rows / 7d | 2,226,813 |
| Frames / day | ~317,000 (~3.7 Hz) |
| DB size | 917 MB |
| `serial_events` table | 799 MB |
| Indexes | 107 MB (`type,created_at` 65.5 MB; `created_at` 41.5 MB) |
| Share of DB that is telemetry | ~99% |
| 24h history query | 2.87 s cold / 20.7 ms cached |
| 7d history query | 16.66 s cold / 3.9 ms cached |
| JSON share of history cost | ~93–94% |
| Write path | 1 INSERT + COMMIT per frame, `synchronous=FULL` |
| Commit fsyncs / day | ~317,000 |
| WAL amplification | ~40x; ~5.2–5.5 GiB WAL/day |
| Hourly prune | one unbounded DELETE (~13.2k rows) under the write lock |
| SQLite cache | 2 MB; `mmap_size=0`; `temp_store=FILE`; no `ANALYZE` |
| Device state (24h) | SLEEPING 315,829 / 317,235 frames (99.9%) |
| Temperature range (7d) | 26.3–29.7 °C |
| Humidity range (7d) | ~61–75% |
| Light > 5 | 11.7% of frames |
| Sound > 20 | 25.2% of frames |
| Proximity | 0–251, mostly 243 |
| Evening light onset (last 8 days) | 19:32–21:17 local; duration 40–170 min |
| Host health log | 5-minute text lines; no battery/disk/lock/wifi history |
| Cron jobs | 1 (`Digest`, 08:00) — a single `memory_search` |

**Interpretation.** The device is not a reliable presence or motion sensor today. Its usable
signals are environmental and acoustic, and they are best read as **deltas** and **multi-signal
sequences**, not absolute thresholds. The host is a laptop kept in a server role: its metrics are
system awareness, not proof of a person being present.

---

## 8. Architecture

```
Arduino / BLE ──► TelemetryWriter (bounded queue, batched commit) ──► telemetry.db
                                                                     ├── sensor_samples (typed raw, 7d)
                                                                     ├── telemetry_1m / _1h / _1d
                                                                     └── daily_features
Host systemd timer (60s) ────────────────────────────────────────────► host.db
                                                                     ├── host_samples (30d)
                                                                     └── host_1h / host_1d
                                                                     │
                          Episode detector (every 5 min) ◄───────────┘
                                       │
                          Pattern clustering + matcher
                                       │
                  ┌────────────────────┼─────────────────────┐
                  ▼                    ▼                     ▼
          chat message + sync     Patterns API/UI      agent context tool
          (proactive note)        (see/label/correct)  (recent episodes, vitals)
```

**Database split**

- `potaeto.db` — app data: chat, memory, vectors, tasks, goals, notes, **patterns and episodes**.
  Small (target 15–30 MB), backed up frequently.
- `telemetry.db` — sensor raw + rollups + daily features. Separate WAL, separate pragmas,
  separate retention, separate backup cadence.
- `host.db` — host samples + host rollups. Written only by the host timer, so each SQLite file
  has exactly one writer process. This keeps the 60-second sampler independent of the core and
  avoids the two-writer condition while the host SQLite runtime is still 3.45.1.

**Why patterns/episodes live in the app DB:** they are small, user-facing, backed up with chat,
and can be synced to clients later. Evidence is stored as compact JSON with timestamps; it does
not depend on the telemetry DB still holding the raw rows.

**Why rollups live in the telemetry DB:** they are derived from telemetry, rebuilt idempotently,
and can be dropped/regenerated without touching app state.

---

## 9. Data contracts

### 9.1 `sensor_samples` (telemetry.db)

```sql
CREATE TABLE IF NOT EXISTS sensor_samples (
    id           INTEGER PRIMARY KEY,       -- no AUTOINCREMENT
    ts_ms        INTEGER NOT NULL,          -- server receive time, UTC epoch ms
    source       TEXT    NOT NULL,          -- 'usb' | 'ble'
    device_ms    INTEGER,                   -- firmware uptime millis (diagnostic only)
    temp_c       REAL,
    hum_pct      REAL,
    press_hpa    REAL,                      -- normalized to hPa
    light        REAL,                      -- APDS clear channel, not lux
    sound        REAL,                      -- firmware level index, not calibrated dB
    prox         INTEGER,
    ax REAL, ay REAL, az REAL,
    gx REAL, gy REAL, gz REAL,
    mx REAL, my REAL, mz REAL,
    state        TEXT,                      -- canonical state name
    state_code   INTEGER,
    gesture      INTEGER,
    confidence   INTEGER,
    error_code   INTEGER,
    quality      INTEGER NOT NULL DEFAULT 0, -- bitmask: 1 gap-adjacent, 2 sentinel, 4 alias-only, 8 duplicate
    extra_json   TEXT NOT NULL DEFAULT '{}'  -- unknown/new firmware fields, verbatim
);

CREATE INDEX IF NOT EXISTS idx_sensor_samples_ts ON sensor_samples(ts_ms);
CREATE INDEX IF NOT EXISTS idx_sensor_samples_src_ts ON sensor_samples(source, ts_ms);
```

Rules:

- One row per accepted frame. Do not use a `UNIQUE` timestamp (3 ms collisions were measured).
- Normalize aliases at write time. Keep the canonical field and the verbatim payload in
  `extra_json` only when it adds information.
- Pressure: values below 200 are kPa and are multiplied by 10; values at or above 200 are hPa.
- `tempC: 0` with a disabled sensor flag is a sentinel, not a reading; persist as NULL with the
  sentinel quality bit, not zero.
- Duplicate BLE frames are dropped by `(source, device_ms, hash)` within a short window; count
  them in the quality bit.
- Measured size (2026-12-02, 7 days at 3.7 Hz / 2,237,760 frames): 115.6 B/row all-in,
  raw 7d ≈ 259 MB including both indexes. Those frames carried environment fields only
  (`extra_json` empty, no IMU), so real payloads will be larger.

**Transport duplication.** Both USB and BLE bridges can be connected at the same time; the
unified bridge maintains reconnect loops for both. Only the **active** transport persists
telemetry. Active means the connected transport with the freshest telemetry (preferred order
breaks ties), falling back to the preferred transport when both are fresh. The non-active
transport stays connected for commands and failover but its frames are not written. As a guard,
the writer drops a frame whose `device_ms` matches one accepted within the previous 2 seconds and
sets quality bit 8. This keeps one physical stream in the store, keeps the size math honest, and
keeps coverage from looking better than it is. A transport change leaves an explicit gap rather
than a silent duplicate.

### 9.2 Rollups (telemetry.db)

```sql
CREATE TABLE IF NOT EXISTS telemetry_1m (
    bucket_ms INTEGER PRIMARY KEY,          -- UTC epoch ms, floor to 60s
    n         INTEGER NOT NULL,
    temp_avg REAL, temp_min REAL, temp_max REAL,
    hum_avg REAL, hum_min REAL, hum_max REAL,
    press_avg REAL, press_min REAL, press_max REAL,
    light_avg REAL, light_max REAL,
    sound_avg REAL, sound_max REAL,
    prox_avg REAL, prox_min INTEGER,
    state_last TEXT
) WITHOUT ROWID;
```

`telemetry_1h` and `telemetry_1d` use the same shape with the appropriate bucket size.
Every rollup is idempotently upserted from the tier below; the last two closed buckets are
rebuilt on each run so late frames are included.

### 9.3 `host_samples` (host.db)

```sql
CREATE TABLE IF NOT EXISTS host_samples (
    ts_ms          INTEGER PRIMARY KEY,
    cpu_pct        REAL,          -- delta since previous sample
    load1          REAL,
    mem_used_pct   REAL,
    mem_avail_mb   REAL,
    swap_used_mb   REAL,
    cpu_temp_c     REAL,          -- preferred x86_pkg_temp, else first positive zone
    battery_pct    REAL,
    battery_state  TEXT,          -- charging | discharging | full | not-charging | unknown
    ac_online      INTEGER,       -- 0/1/NULL
    lid_open       INTEGER,       -- 0/1/NULL
    session_locked INTEGER,       -- 0/1/NULL (best effort, logind)
    idle_s         REAL,          -- best effort (logind IdleHint/IdleSinceHint)
    disk_used_pct  REAL,
    disk_free_gb   REAL,
    wifi_rssi_dbm  REAL,          -- /proc/net/wireless
    uptime_s       INTEGER,
    cgroup_mem_mb  REAL,
    extra_json     TEXT NOT NULL DEFAULT '{}'
);
```

`host_1h` and `host_1d` rollups mirror the 1m/1h rollup approach for the numeric fields.

Sampler rules:

- A systemd timer runs `scripts/host-sample.py` every 60 s. Install it in the same mode as the
  core (a user timer in the current user-service deployment, a system timer in the documented
  system install) and run it as the same service account. The sampler must not depend on the
  core process being healthy.
- The sampler creates `host_samples` with `CREATE TABLE IF NOT EXISTS` on first use, so a fresh
  boot before the core has started is safe. The core owns the full migration and may add tables
  idempotently.
- CPU percent is a delta from the previous sample; keep a tiny atomic state file under the data
  directory (`host-sample.state`) with the previous `/proc/stat` counters and timestamp.
- `loginctl` properties are best-effort. A locked screen is a system fact, not a claim about a
  person.
- No process names, window titles, keystrokes, screenshots, or audio. Aggregate metrics only.
- Retention: raw 30d; 1h 2y; 1d forever. Host data is dense but small.

### 9.4 `patterns` (app DB)

```sql
CREATE TABLE IF NOT EXISTS patterns (
    id              TEXT PRIMARY KEY,
    name            TEXT,                    -- NULL until named
    scope           TEXT NOT NULL,           -- 'room' | 'system'
    kind            TEXT NOT NULL,           -- light_step | sound_episode | thermal_peak | disk_window | ...
    status          TEXT NOT NULL DEFAULT 'candidate',
                                             -- candidate | named | ignored | paused | merged
    signature_json  TEXT NOT NULL,           -- see 9.6
    schedule_json   TEXT NOT NULL DEFAULT '{}',
    confidence      REAL NOT NULL DEFAULT 0.5,
    occurrence_count INTEGER NOT NULL DEFAULT 0,
    first_seen_ms   INTEGER NOT NULL,
    last_seen_ms    INTEGER NOT NULL,
    next_expected_ms INTEGER,
    created_by      TEXT NOT NULL DEFAULT 'system', -- system | user
    notes           TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_patterns_status ON patterns(status, scope);
CREATE INDEX IF NOT EXISTS idx_patterns_last_seen ON patterns(last_seen_ms DESC);
```

### 9.5 `episodes` (app DB)

```sql
CREATE TABLE IF NOT EXISTS episodes (
    id           TEXT PRIMARY KEY,
    pattern_id   TEXT REFERENCES patterns(id) ON DELETE SET NULL,
    scope        TEXT NOT NULL,              -- room | system
    kind         TEXT NOT NULL,
    start_ms     INTEGER NOT NULL,
    end_ms       INTEGER NOT NULL,
    score        REAL NOT NULL DEFAULT 0.0,  -- 0..1 match/strength
    quality      REAL NOT NULL DEFAULT 1.0,  -- 0..1 coverage/trust
    signals_json TEXT NOT NULL,              -- before/during/after per signal
    evidence_json TEXT NOT NULL,             -- baselines, deltas, coverage, gaps
    status       TEXT NOT NULL DEFAULT 'detected',
                                             -- detected | confirmed | rejected
    notified_at  TEXT,
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_episodes_time ON episodes(start_ms DESC);
CREATE INDEX IF NOT EXISTS idx_episodes_pattern ON episodes(pattern_id, start_ms DESC);
```

### 9.6 Signature and schedule contracts

`signature_json`:

```json
{
  "version": 1,
  "variants": [
    {
      "signals": [
        {"metric": "light", "direction": "up", "baseline": "30m_median", "delta": 20,
         "min_duration_s": 300, "required": true},
        {"metric": "sound", "direction": "up", "baseline": "30m_median", "delta": 4,
         "within_s": 900, "required": false}
      ],
      "order": ["light", "sound"],
      "preconditions": {"light_before": {"max": 5}},
      "duration": {"median_s": 5400, "p25_s": 2400, "p75_s": 10200},
      "time_of_day": {"median_local": "19:40", "mad_min": 35},
      "weekdays": [0, 1, 2, 3, 4]
    }
  ]
}
```

A single-signature pattern has one variant. Merging appends variants to the array and recomputes
the schedule from all linked episodes. The matcher scores every variant and uses the best one.

`schedule_json`:

```json
{
  "timezone": "configured-user-tz",
  "expected_window": {"start": "18:30", "end": "21:30"},
  "days": "weekdays",
  "jitter_min": 45,
  "typical_duration_min": 90,
  "coverage": 0.82
}
```

All times stored as UTC epoch ms; the schedule is local-time interpretation.

---

## 10. Ingest and storage

### 10.1 Writer

`TelemetryWriter` is a dedicated thread with its own SQLite connection:

- bounded queue (4096); producers never block; on overflow drop the oldest frame and increment a
  counter exposed at `/v1/health/deep` or a metrics endpoint;
- batch flush at 500 rows or 1 second, whichever comes first; one commit per batch;
- `synchronous=NORMAL`, WAL, `busy_timeout=5000`, `journal_size_limit=64MB`,
  `secure_delete=OFF`, `temp_store=MEMORY`, `cache_size=-64000` (64 MB), `mmap_size=134217728`
  (128 MB);
- explicit `PRAGMA wal_checkpoint(PASSIVE)` every 5 minutes, never in the request path;
- graceful shutdown flush and join;
- the producer side keeps `latest_telemetry` and alert checks where they are today; only the
  persistence path moves;
- the writer accepts only active-transport frames; the cross-transport duplicate guard from
  §9.1 runs before enqueue.

### 10.2 Legacy `serial_events`

- Telemetry (`telemetry`, `ble_telemetry`) is written to `telemetry.db` from day one.
- Non-telemetry serial events (acks, boot, errors) remain in `serial_events` in the app DB.
- Backfill the last 7 days from `serial_events` into `sensor_samples` in 50k-row id batches,
  canonicalizing aliases in Python. Verify counts, averages, min/max, pressure normalization, and
  state distribution against the source before cutover.
- A feature flag (`POTAETO_TELEMETRY_SOURCE=legacy|new|dual`) controls reads and writes during the
  migration. Rollback is a flag flip.
- Keep the legacy table for 7 days after cutover, then delete only telemetry rows and stop
  writing telemetry to it. Do **not** drop `serial_events`: it remains the store for
  non-telemetry serial events (acks, boot, errors). Update `scripts/backup.sh` and
  `scripts/restore.sh` to handle both databases, and verify the restore before removing any
  rows.

### 10.3 Rollups and retention

- 1m rollup rebuilt every 60 s for the last 2 closed minutes; 1h every 5 min for the last 2
  closed hours; 1d daily for the last 2 closed days.
- Retention: raw 7d; 1m 180d; 1h 5y; 1d forever; host raw 30d; host 1h 2y; host 1d forever.
- Prune in batches of 5,000 rows with a short pause; never a single unbounded DELETE.
- `PRAGMA optimize` after maintenance; `ANALYZE` after the first backfill and monthly.

### 10.4 Backup and restore

- `potaeto.db` daily + weekly, as today.
- `telemetry.db` weekly via `VACUUM INTO` + gzip; raw samples are optional in the backup
  (rollups + daily features are the valuable part).
- `host.db` weekly via `VACUUM INTO` + gzip; it is small.
- `restore.sh` restores all three and verifies schema versions.
- Backups remain mode 0600; telemetry and host data can reveal occupancy and routine, so they
  are treated as private data.

---

## 11. Episode detection

### 11.1 Inputs

- Room: `telemetry_1m` (avg/min/max), 1-minute resolution, last 28 days.
- Host: `host_1h` for daily/trend work; `host_samples` for recent change points.
- Daily features for longer-horizon patterns.

### 11.2 Change points

For each metric, compute a robust baseline from the previous 30 minutes, excluding the last 5
minutes: median and MAD. A step is a run of at least 3 consecutive minutes where the value is
beyond `max(abs_delta, k * MAD)` from baseline. End the step when the value returns within 50% of
the delta for 5 consecutive minutes (hysteresis).

Starting thresholds (configurable, validated against the last 28 days):

| Metric | Direction | Delta | Min duration |
|---|---|---|---|
| light | up/down | 20 units | 3 min |
| sound | up | 4 units on 5m median | 5 min |
| temp | up/down | 0.5 °C | 10 min |
| humidity | up/down | 3% | 10 min |
| pressure | up/down | 1 hPa | 30 min |
| CPU | up | 30 percentage points | 5 min |
| CPU temp | up | 8 °C | 5 min |
| disk used | up | 2 GB/day | daily |
| wifi RSSI | down | 10 dBm | 5 min |
| telemetry gap | — | > 2× expected interval | 1 bucket |

### 11.3 Episodes

- Merge overlapping signal runs within a 15-minute window into one multi-signal episode.
- Record, per signal: baseline, during value, delta, start/end, coverage.
- `quality` is based on bucket coverage, gap adjacency, sentinel presence, and stuck-sensor
  detection.
- Episode kinds: `step`, `episode`, `cycle`, `outlier`, `gap`, `stuck`, `host`.
- One-off outliers are stored but are not candidates unless they recur.

### 11.4 Pattern clustering

- Group episodes by scope, kind, signal set, and local time-of-day (circular median).
- A cluster becomes a candidate when it has:
  - at least 5 occurrences in 14 days (or 4 in 14 for weekly patterns);
  - onset MAD ≤ 60 minutes (or ≤ 90 for weekly);
  - coverage ≥ 0.8;
  - a stable duration (IQR not more than 2× the median, or a clear bimodal split handled as
    variants later).
- Rank candidates by recurrence × effect size × quality. Cap at 5 new candidates per week.
- Candidate signature is extracted from the cluster: signal set, deltas, order, duration stats,
  time-of-day stats, preconditions, weekday distribution.
- A named pattern keeps the same signature and adds the user's name and notes.

### 11.5 Pattern catalogue (v1)

| Scope | Kind | Example |
|---|---|---|
| room | light_step | evening lights on/off |
| room | sound_episode | fan / cleaning / unusually loud period |
| room | comfort_step | humidity or temperature jump |
| room | pressure_change | weather-related pressure shift |
| room | recurring_outlier | sound spike on several nights |
| room | gap / stuck | sensor offline or proximity stuck |
| system | thermal_peak | CPU temperature peak / sustained heat |
| system | load_window | recurring high-load period |
| system | disk_growth | backup or media ingestion window |
| system | wifi_drop | recurring RSSI drop |
| system | boot/restart | host or core restart pattern |

### 11.6 Data-quality gates

- Coverage below 0.8 in the window → suppress the candidate and show "insufficient data".
- A gap adjacent to the episode → mark quality low; do not notify.
- A sensor whose variance is ~0 for 24 h → `stuck` episode; do not derive room patterns from it.
- Sentinel values are excluded, not treated as zero.
- Device `SLEEPING` state is not used as presence evidence.

---

## 12. Learning a pattern

### 12.1 Chat teaching

The agent gets a `pattern_name` tool:

```json
{"name": "cleaner", "window": "today 19:00-21:00", "notes": "mops and turns on the fan"}
```

Behaviour:

1. Find the best episode in the window (or the most recent high-quality episode if no window).
2. If found: create or update a named pattern from that episode's signature; link the episode;
   return a one-line confirmation.
3. If not found: store a lightweight note (no pattern) and say it will watch next time.
4. Never invent a signature from an episode with low quality.

The agent is instructed to call this tool when the user explains a recurring event with a time or
place ("the cleaner comes around 7", "that's the fan"). This is a prompt/tool behaviour, tested
with fixtures.

### 12.2 Patterns section teaching

The Patterns section shows candidates with an inline name field. Saving a name calls the same
service and creates the same pattern. No wizard, no category picker required; an optional note is
allowed.

### 12.3 Corrections

- **Rename** — updates `name`.
- **Not this occurrence** — sets the episode to `rejected`, unlinks it, lowers pattern confidence
  (e.g., −0.1), and records the negative example.
- **Not a pattern** — sets the candidate to `ignored` for 30 days; similar candidates are
  suppressed.
- **Merge** — combines two patterns; both signatures are kept as variants.
- **Pause** — stops notifications but keeps the pattern visible.
- **Delete** — removes the pattern and its episodes (with confirmation).
- Chat corrections ("that wasn't the cleaner") resolve to the most recent notified occurrence and
  apply the same negative feedback.

Confidence is a simple, auditable score: start 0.5 on naming; +0.1 per confirmed occurrence, −0.2
per rejected one, clamped 0–1; below 0.4 the pattern is paused and shown in the Patterns section
as "needs attention". No hidden ML.

---

## 13. Matching and proactive notification

### 13.1 Matcher

- Runs every 5 minutes over the last 30 minutes of 1-minute data.
- For each named pattern, compute a match score:
  - signal set overlap (Jaccard) — 30%
  - order match — 10%
  - magnitude ratio vs signature (clamped) — 20%
  - duration similarity — 15%
  - time-of-day proximity (MAD) — 20%
  - weekday match — 5%
- High match ≥ 0.75; partial 0.6–0.75.
- On episode end, if high and quality ≥ 0.8: create/link an episode, notify.
- Partial matches are stored but not notified in v1. They appear in the Patterns section as
  "possible" occurrences, so the user can correct them.

### 13.2 Message

High confidence, first few occurrences (hedged):

> Looks like the cleaner pattern happened today around 19:42 — lights on for 92 min, fan noise up.
> (Matched your “cleaner” pattern.)

After 3 confirmed occurrences, natural phrasing:

> Cleaner came today around 19:42 — lights on 92 min, fan noise up.

Rules:

- Post-hoc only; do not announce at the start.
- One note per pattern per local day; max 3 notes/day overall.
- Quiet hours (default 22:00–08:00 local) suppress; the occurrence is still visible in Patterns.
- Never notify if quality < 0.8 or coverage < 0.8.
- If two patterns match, pick the highest score; break ties by the more specific signature.
- The message is appended as an assistant message to the most recent conversation and a
  `sync_changes` row is written, so every client sees it on the next pull. The agent loop must
  not treat its own proactive message as a user turn.

### 13.3 Feedback

- A confirmation or correction in chat is routed to the matcher's feedback function.
- The Patterns section exposes the same actions.
- Corrections never delete raw telemetry; they only change episode/pattern state.

---

## 14. Agent context

A compact awareness summary is injected into the system prompt for every chat turn, and a
`awareness_context` tool provides detail.

Summary (2–3 lines, cheap to build from the latest cache and today's episodes):

```
Room: 27.1°C, 74% RH, light off, sound quiet, last episode 21:00-22:30 (evening lights).
Host: 63°C, 6.1/7.5GB used, disk 25%, AC on, screen locked.
Known patterns: evening lights (last night), cleaner (2 days ago), backup window (daily 03:00).
```

Tool parameters: `window` (`1h`, `24h`, `7d`), `include` (`room`, `system`, `all`). Returns:

- current room state with age and quality;
- current host vitals with age;
- recent episodes, named and unnamed, with scores;
- named patterns and last occurrence;
- active alerts;
- data-quality summary (coverage, gaps, stuck sensors).

The summary is refreshed per turn; the tool is available for detail. No raw scans on the request
path: read the latest cached state and the 1m/episode tables.

---

## 15. API

All routes require a paired device. Debug/run-now routes also require the admin secret.

| Method | Path | Purpose |
|---|---|---|
| GET | `/v1/patterns?status=&scope=` | List patterns (candidates by default + named) |
| GET | `/v1/patterns/{id}` | Pattern detail + recent occurrences |
| POST | `/v1/patterns/{id}/name` | Name a candidate |
| PATCH | `/v1/patterns/{id}` | Rename, pause, ignore, notes |
| POST | `/v1/patterns/{id}/merge` | Merge two patterns |
| DELETE | `/v1/patterns/{id}` | Delete pattern + occurrences |
| POST | `/v1/patterns/{id}/occurrences/{episode_id}/feedback` | Confirm/reject an occurrence |
| GET | `/v1/patterns/candidates` | Candidates needing a name |
| GET | `/v1/episodes?since=&limit=` | Recent episodes (debug/awareness) |
| GET | `/v1/awareness/context?window=24h` | Agent/debug context |
| POST | `/v1/awareness/run` | Trigger detect/match now (admin) |
| GET | `/v1/telemetry/host/history?since=&bucket=` | Host history (debug chart) |

Response shapes are Pydantic models; no raw telemetry rows are returned by pattern endpoints.
Evidence is a compact JSON object with numbers and timestamps, not a query.

---

## 16. Patterns section (UI)

**Route:** `/patterns` — a new top-level page, linked from the home nav, the hardware page, and
the chat drawer. Mobile-first, static-export compatible.

**Purpose:** see, label, and correct. It is a list, not a dashboard.

**Layout:**

1. **Header** — “Patterns” + “What Potaeto has noticed in the room and on this machine.”
2. **Needs a name** — candidate cards at the top. Each card:
   - scope chip (Room / System);
   - one-line summary: “Light rises around 19:40 on 11 of 14 days, stays on ~90 min”;
   - sparkline of the last 14 days with episode markers;
   - strength/confidence label (Strong / Moderate / Weak);
   - inline name input + Save; “Not a pattern” action.
3. **Known patterns** — named cards. Each card:
   - name, scope, last seen, occurrence count, next expected, confidence;
   - sparkline and a one-line signature;
   - actions: rename, pause, merge, delete.
4. **Recent occurrences** — a timeline grouped by day. Each row:
   - time, duration, signals that moved, score/quality;
   - “Was this right?” confirm/reject;
   - for an episode linked to a **candidate**, a “Name candidate” action; one-off
     episodes have no name action (naming is for patterns, not single occurrences).
5. **Empty / low-data states** — “No patterns yet. Potaeto is watching; this usually takes a few
   days.” and “Insufficient data for the last 24 hours.”
6. **Offline** — show the last cached list and a “reconnecting” state; corrections queue locally
   and flush when online (reuse the existing client sync pattern where practical).

**Detail view:** a drawer or a `/patterns/{id}` page with:

- 14-day chart of the primary metric with episode spans;
- “What moved” — signal deltas, order, duration, time-of-day;
- “What else changed” — co-occurring metrics in the same window (temperature, humidity, host CPU);
- occurrence history with confirm/reject;
- notes.

**Explicitly not in v1:** threshold sliders, rule editors, a category taxonomy, bulk editing,
pattern scripting, or a chart builder.

---

## 17. Scheduling

| Task | Cadence | Mechanism |
|---|---|---|
| Sensor ingest | continuous | `TelemetryWriter` thread |
| 1m rollup | every 60 s | writer/maintenance task |
| 1h/1d rollup | every 5 min / daily | maintenance job |
| Host sample | every 60 s | systemd timer in the core's install mode (`scripts/host-sample.py`); the sampler also maintains host 1h/1d rollups and prunes in batches, so `host.db` keeps one writer |
| Episode detection | every 5 min | scheduler job `patterns.detect` |
| Matcher + notify | every 5 min | same job |
| Daily features | 00:15 local | scheduler job `patterns.daily` |
| Retention/prune | every 15 min, batched | scheduler job `telemetry.maintain` |
| Weekly retrospective | not in v1 | — |

Jobs are seeded idempotently on startup when `POTAETO_AWARENESS_ENABLED=1`; they appear in the
Crons tab and can be run manually. If seeding fails, the core logs and continues; awareness is
optional, not a startup dependency.

---

## 18. Configuration

| Variable | Default | Purpose |
|---|---|---|
| `POTAETO_TELEMETRY_DB_PATH` | `<db parent>/telemetry.db` | Sensor telemetry database |
| `POTAETO_HOST_DB_PATH` | `<db parent>/host.db` | Host metrics database |
| `POTAETO_TELEMETRY_SOURCE` | `new` | `legacy`, `new`, `dual` during migration |
| `POTAETO_AWARENESS_ENABLED` | `0` (code) / `1` on the host | Feature flag |
| `POTAETO_AWARENESS_NOTIFY` | `chat` | Delivery surface |
| `POTAETO_AWARENESS_MAX_NOTES_PER_DAY` | `3` | Global cap |
| `POTAETO_AWARENESS_QUIET_HOURS` | `22:00-08:00` | Suppress notifications |
| `POTAETO_AWARENESS_CANDIDATES_PER_WEEK` | `5` | Candidate cap |
| `POTAETO_USER_TZ` | system local | Local day/time interpretation |
| `POTAETO_RAW_RETENTION_DAYS` | `7` | Raw sensor samples |
| `POTAETO_1M_RETENTION_DAYS` | `180` | 1-minute rollups |
| `POTAETO_1H_RETENTION_DAYS` | `1825` | 1-hour rollups |
| `POTAETO_HOST_RETENTION_DAYS` | `30` | Raw host samples |

---

## 19. Privacy and security

- All telemetry and patterns stay on the host. No external calls are made for detection or
  matching.
- Host metrics are aggregate: no process names, window titles, keystrokes, screenshots, or audio.
- The microphone is used only as an on-device sound level already emitted by the firmware; no
  audio samples are stored.
- Patterns reveal occupancy and routine. The DB and backups are private (0600); the Patterns API
  requires a paired device; debug/run-now requires the admin secret.
- The user can pause, ignore, or delete any pattern; deleting a pattern deletes its episodes.
- Retention is enforced; raw telemetry is not kept indefinitely.
- A kill switch (`POTAETO_AWARENESS_ENABLED=0`) stops detection and notification without touching
  the data.

---

## 20. Performance targets

| Operation | Target |
|---|---|
| 24h chart from 1m rollups | < 50 ms |
| 7d chart from 1h/1m | < 100 ms |
| 30d chart from 1h | < 150 ms |
| Episode detection (5 min run) | < 2 s |
| Matcher (per pattern) | < 50 ms |
| Chat proactive append | < 100 ms |
| Ingest | no event-loop stalls; ≤ 1 commit/s |
| telemetry.db size after 7d | ≤ 300 MB for the measured 7d shape (3.7 Hz, 2.24M frames); 259 MB measured on synthetic, compact payloads, so real rows will be larger |
| App DB size | 15–30 MB |

---

## 21. Testing

- **Unit:** alias normalization, pressure scaling, sentinel/gap handling, rollup math, change-point
  detection, episode merge, signature extraction, cluster thresholds, match scoring, confidence
  updates, notification caps, quiet hours.
- **Integration:** writer batching and shutdown flush; backfill counts/averages; history endpoint
  reads rollups; host sampler script; chat `pattern_name` tool; proactive message + sync change;
  Patterns API/UI flows; correction feedback.
- **Performance:** replay the live 7-day DB copy; assert 24h/7d chart timings, DB size, and no
  event-loop stalls.
- **Data quality:** synthetic gaps, stuck sensors, sentinel zeros, duplicate frames, timezone/DST
  boundaries, clock jumps.
- **Shadow run:** enable detection without notifications for 7 days; compare candidates against
  manual labels; target ≤ 1 false candidate per week after tuning.
- **Restore drill:** restore app + telemetry DBs from backup and verify charts/patterns.

---

## 22. Rollout

**Phase 0 — foundation (no user-visible patterns).**
Sensor telemetry DB, typed raw, rollups, writer, host DB + sampler, backfill, backup/restore.
Each SQLite file has exactly one writer process; the host SQLite upgrade stays a separate ops
task. Keep the existing chart working from rollups. Success: chart latency targets, no ingest
stalls, DB size target, restore drill.

**Phase 1 — shadow detection.**
Episode detector + clustering + Patterns API, no notifications. Run for 7 days. Success: the
evening-light pattern is found; candidate quality is reviewed; false candidates ≤ 1/week.

**Phase 2 — name, correct, notify.**
Patterns section + chat teaching + chat notifications. Test with “evening lights” and “cleaner”.
Success: naming from chat and UI works; a named pattern produces a correct note on the next
occurrence; corrections adjust confidence.

**Phase 3 — polish.**
Tune thresholds from real labels, add host patterns (thermal/disk), improve “what else changed”,
document the pattern vocabulary. Personal-behaviour phase is explicitly out of scope.

Rollback: feature flag off; `POTAETO_TELEMETRY_SOURCE=legacy` during migration; delete jobs.

---

## 23. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Device state stuck on `SLEEPING`; prox saturated | Do not use state/presence as evidence; rely on deltas and multi-signal episodes; document the limitation; firmware fix is separate |
| Light is an APDS clear channel, not lux; sound is an index | Use relative deltas and per-home baselines; label units honestly in UI |
| False positives annoy the user | Conservative clustering, quality gates, hedged language, caps, confidence decay, easy correction |
| Host is a server, not a person | Treat host patterns as system awareness; do not infer personal activity in v1 |
| SQLite 3.45.1 WAL-reset bug | One writer process per DB file (app, telemetry, host); keep the runtime upgrade to ≥ 3.51.3 as a separate ops task with a backup-before-maintenance rule and existing tests |
| Timezone/DST and UTC chat timestamps | Store UTC; interpret with configured TZ; test DST boundaries |
| Migration/backfill breaks history | Dual-write/flag, verify counts/aggregates, keep legacy 7d, restore drill |
| Backup/restore assumes one DB | Update scripts and tests before cutover |
| Complexity creep into a pattern product | Patterns section is a list + inline name + corrections; no tuning panel |

---

## 24. Decisions made (owner can override)

1. **Chat only** for proactive notes; Telegram is out of v1.
2. **Patterns is a top-level `/patterns` page**, linked from home, hardware, and the chat drawer.
3. **No wizard.** Naming is one inline field or one chat sentence. Corrections are one action.
4. **No automatic cause inference.** The user names the cause; the system matches shapes.
5. **No LLM in detection or naming.** Deterministic detection; the LLM only writes chat replies
   from grounded context. (A later phase may suggest a name, but the user confirms.)
6. **Raw 7d, 1m 180d, 1h 5y, 1d forever.** Host raw 30d.
7. **Max 5 new candidates/week; max 3 proactive notes/day; quiet hours 22:00–08:00.**
8. **Patterns/episodes live in the app DB; sensor rollups live in `telemetry.db`; host samples
   live in `host.db`.** One writer process per DB file.
9. **Post-hoc notifications only** — after the episode ends.
10. **Keep the existing chart contract** (`/v1/hardware/telemetry/history`) and change its
    implementation to read rollups.
11. **Only the active transport persists telemetry**; cross-transport duplicates are dropped.
12. **`serial_events` stays** as the store for non-telemetry serial events; only telemetry rows
    are removed after cutover.
13. **Merged patterns keep variants in one `signature_json`**; the matcher takes the best variant.
14. **Silence is not confirmation.** Naming starts at 0.5; confirm +0.1; reject −0.1; pause below
    0.35; natural phrasing after 3 confirmed occurrences.
15. **Host sampler runs in the core's install mode** (user or system unit), as the same account;
    it creates its own `host.db` schema idempotently.
16. **No host SQLite upgrade in this project.** Keep 3.45.1 with one writer per file; schedule the
    ≥3.51.3 upgrade as a separate ops task with a backup-before-maintenance rule.

---

## 25. Acceptance criteria

- [ ] Sensor telemetry is isolated in `telemetry.db`; app DB is ≤ 30 MB.
- [ ] Host metrics are isolated in `host.db`; each DB file has one writer process.
- [ ] 24h chart < 50 ms and 7d chart < 100 ms from rollups.
- [ ] Ingest does not block the event loop; commits are batched; prune is batched.
- [ ] Host samples exist every 60 s for 7 consecutive days.
- [ ] The detector finds the evening-light pattern in the last 14 days.
- [ ] A candidate can be named from chat and from the Patterns page.
- [ ] The next matching occurrence produces a chat note with evidence.
- [ ] A correction from chat or the Patterns page updates confidence and occurrence state.
- [ ] The agent can answer “what has been happening in the room?” using recent episodes.
- [ ] Backup and restore work for all three databases.
- [ ] Only the active transport persists telemetry; coverage matches the physical stream.
- [ ] Shadow week produces ≤ 1 false candidate after tuning.
- [ ] `POTAETO_AWARENESS_ENABLED=0` stops detection/notification cleanly.

---

## 26. Open questions for the builder

- Exact cluster algorithm (simple rule-based vs DBSCAN-like) — settle during implementation with
  the 28-day replay; the contract is the candidate thresholds, not the algorithm.
- Exact host CPU delta state file format — implementation detail.
- Exact host DB schema-creation script and unit file — implementation detail; the sampler must
  create its schema idempotently and run independently of the core.
- Whether to show unnamed one-off outliers in the Patterns page or only significant ones — default
  is significant only, with a debug toggle.
- Whether the chat summary injection is a system-prompt block or a tool-only design — default is a
  short block plus the tool; measure token cost.
- Exact wording of the “possible occurrence” state — product copy, settle in implementation.

---

## 27. References

- `docs/superpowers/specs/2026-11-11-potaeto-sentient-agent-design.md`
- `docs/superpowers/plans/2026-11-18-release-5-crons.md`
- Agent memory: `telemetry-store-decision-stay-on-sqlite-typed-table-1m-1h-ro`
- Agent memory: `telemetry-query-design-93-94-json-cost-rollups-first-24h-5ms`
- Agent memory: `telemetry-write-path-audit-per-frame-fsync-40x-wal-amplifica`
- Agent memory: `potaeto-5s-page-24h-telemetry-aggregate-held-sqlite-write-lo`

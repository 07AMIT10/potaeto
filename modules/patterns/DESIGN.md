# Insights & Awareness — Design

## Architecture

```
telemetry.db (telemetry_1m) ─┐
                             ├─► detect.py ─► EpisodeDraft ─► repo.upsert
host.db (host_samples) ──────┘        │
                                      ├─► cluster.py ─► PatternDraft ─► repo.upsert_candidate
                                      └─► match.py ──► score/link named patterns
                                                          │
                          notify.py (claim + message) ◄──┘
potaeto.db (patterns, episodes, messages, sync_changes)
```

`detect.py`, `cluster.py`, and `match.py` are pure/read-only algorithms;
`repo.py` owns `PatternRepo`/`EpisodeRepo` persistence and dedupe-key upserts;
`service.py` sequences catalogue actions, detection, matching, notification
claims, named-history refresh, and `what_else_changed`; `context.py` builds the
read-only awareness snapshot + prompt summary; `notify.py` writes the
transactional proactive message + sync row; `tools.py` exposes the four
awareness tools; `jobs.py`/`runtime.py` handle job seeding/disable and episode
pruning; `api.py` mounts `/v1/patterns`, `/v1/episodes`, `/v1/awareness`.

## Data model and migrations

Both tables live in the app database (`potaeto.db`); raw telemetry stays in
`telemetry.db`/`host.db` and is read through read-only connections.

- `0022_patterns.sql`:
  - `patterns`: `id` PK, `name` nullable, `scope` (`room`|`system`), `kind`,
    `status` (default `candidate`; `candidate|named|ignored|paused|merged`),
    `signature_json`, `schedule_json`, `confidence`, `occurrence_count`,
    `first_seen_ms`, `last_seen_ms`, `next_expected_ms`, `created_by`
    (`system|user`), `notes`, `dedupe_key UNIQUE`, `created_at`, `updated_at`;
    indexes on `(status, scope)` and `last_seen_ms DESC`.
  - `episodes`: `id` PK, `pattern_id` (FK `patterns(id) ON DELETE SET NULL`),
    `scope`, `kind`, `start_ms`, `end_ms`, `score`, `quality`, `signals_json`,
    `evidence_json`, `status` (default `detected`;
    `detected|confirmed|rejected`), `notified_at` (UTC ISO-8601),
    `dedupe_key UNIQUE`, `created_at`; indexes on `start_ms DESC`,
    `(pattern_id, start_ms DESC)`, and `notified_at`.
- `0024_episode_state.sql` adds `episodes.ended INTEGER NOT NULL DEFAULT 1`
  and `episodes.truncated INTEGER NOT NULL DEFAULT 0`.
- `0023_jobs_idempotency.sql` adds the partial unique index on
  `jobs.idempotency_key` used by idempotent pattern-job seeding.

Repositories enforce enum whitelists and JSON encoding; `None` is rejected for
JSON columns; `MAX_LIST_LIMIT` is 100. `mark_notified`/`count_notified_since`
normalize ISO timestamps to UTC second precision for lexicographic comparison.

## Detection, clustering, matching

**Detection** (`DETECTION_WINDOW_DAYS = 14`, reads with a 35-minute lead-in):
per metric, baseline = median/MAD of the previous 30 minutes excluding the last
5; trigger above `max(delta, 3*MAD)` for 3 consecutive minutes; end after 5
consecutive minutes back within 50% of delta. Missing buckets are never
zero-filled; coverage is density-weighted by `n / median(n)`; gaps/stuck
sensors apply quality penalties. Runs overlapping or within 15 minutes merge
into multi-signal episodes (same-metric runs merge only in matching direction),
with caps: light 8h, sound 2h, climate 4h, host 2h. Default specs/kinds:

- Room (`telemetry_1m`): light up 20/180s (`light_step`), sound up 4/300s
  (`sound_episode`), temp up/down 0.5/600s and humidity up/down 3/600s
  (`comfort_step`), pressure up/down 1/1800s (`pressure_change`).
- System (raw `host_samples` aggregated to 1-minute buckets): CPU up 30/300s
  (`load_window`), CPU temp up 8/300s (`thermal_peak`), WiFi RSSI down 10/300s
  (`wifi_drop`).

Drafts carry dedupe key `scope:kind:start_ms`, `ended` (primary run returned to
baseline before `until_ms`), and `truncated` (hit duration cap).

**Clustering** (`cluster_episodes`): drops quality < 0.8 and out-of-window
episodes; groups by `(scope, kind, sorted (metric, direction) pairs)`; requires
≥5 unique episodes, ≥2 distinct local dates, circular MAD ≤60 min (≤90 for
weekly groups with median date gap ≥5 days, reachable only with a longer
caller window). Signature variant: `signals` (`metric`, `direction`, `delta`
magnitude, `min_duration_s`, `required: true`), `order`, `duration`
(`median_s`, `p25_s`, `p75_s`), `time_of_day` (`median_local`, `mad_min`),
`weekdays`, optional `preconditions`. Schedule: `timezone`, `expected_window`,
`days` (`daily|weekdays|weekends|mixed`), `jitter_min`,
`typical_duration_min`, `coverage`. Candidate dedupe key:
`scope:kind:sorted(metric.direction):round(median_minute/30) % 48`; confidence
`max(0.5, mean(score)*mean(quality))`; ranked by
`occurrence_count * mean(score) * mean(quality)` (max 5 per run).
`PatternService` caps *new* candidates at 5 per rolling 7 days; existing
candidates keep refreshing and link their episodes.

**Matching and notification**: only `named` patterns in the same scope are
scored. Weights: signal overlap 0.30, order 0.10, magnitude 0.20 (symmetric
ratio), duration 0.15, time-of-day 0.20 (circular Gaussian, 30-min width
floor), weekday 0.05; missing/wrong-direction required signals fail closed.
Episodes scoring ≥0.6 are linked (partial matches shown, not notified);
rejected episodes are never relinked. Notifications require `ended` and not
`truncated`, not rejected, ended within 15 minutes of the analysis `now_ms`,
`score >= 0.75`, `quality >= 0.8`, `confidence >= 0.5`, outside quiet hours
(default 22:00–08:00 local), at most one note per pattern per local day, and at
most `max_notes_per_day` (default 3) notes per local day. The service claims
`notified_at` with a conditional `UPDATE ... WHERE notified_at IS NULL` before
calling `ProactiveNotifier` (re-reads rows, hedged phrasing until 3 confirmed
occurrences, appends the assistant message with `channel="proactive"` and meta
`{source:"patterns", kind:"pattern_note", pattern_id, episode_id}`, writes
`sync_changes`, records `notified_at` in one transaction); a declined/failed
send releases the claim.

**User actions**: naming a candidate sets `status='named'`,
`created_by='user'`, resets confidence to 0.5, and links eligible orphaned
episodes (`link_unlinked_episodes`: unlinked, ended, not truncated, not
rejected, same scope/kind, start in range). Feedback adjusts confidence ±0.1
(4 decimals); named/paused patterns below 0.35 pause and a later confirmation
above it resumes; candidates keep `candidate`; ignored/merged stay unchanged.
Merge rejects self/already-merged, appends variants, sums counts, unions seen
range, marks the other `merged`, and relinks episodes. Delete removes the
pattern and its episodes in one transaction. After each run every named
pattern's `occurrence_count`/`last_seen_ms` are recomputed from linked, ended,
untruncated, non-rejected episodes, and `next_expected_ms` from the first
variant's `median_local` (time-of-day only, ignores weekdays).

## Awareness context, tools, runtime

`build_awareness_context` (window clamped 1–720h) reads latest `telemetry_1m`
room state, latest `host_samples` host state, coverage/gap counts, recent
episodes (≤100), named patterns, and active hardware alerts; failures degrade
to `None`/empty. `build_prompt_summary` renders Room, Host, and up to 5 known
patterns with recency; `agent/context.py` injects it only when
`awareness_enabled` is true.

`PatternTools.pattern_name` finds the best episode in a natural-language window
(`2h`, `3d`, `today`, `today 19:00-21:00`, `19:00-21:00`, default 6h) with
quality ≥0.5; it reuses a matching candidate (score ≥0.6) or creates a named
pattern from the episode signature and links the episode, returning `ok:false`
when nothing fits. `patterns_detect`/`patterns_daily` run
`run_detection(notify=True)` in a worker thread. `what_else_changed` compares
first/last aggregated rollup values in the latest occurrence window, excludes
the pattern's own metrics, and returns the top 5 by absolute delta.

`runtime.startup` seeds jobs only when `awareness_enabled` and
`scheduler_enabled`: `patterns.detect.v1` (`*/5 * * * *` → `patterns_detect`)
and `patterns.daily.v1` (`15 0 * * *` → `patterns_daily`), both with
`misfire_policy="run_once"` and user timezone. Disabling awareness disables
only these owned jobs (leaving `job_runs`). When telemetry is active it starts
a 60s loop deleting episodes older than 90 days at most once per day (persisted
in the app DB `settings` row `last_episode_prune_ms`), in 5000-row batches.

## API, flags, dependencies

Routes/auth are in `README.md`; errors map `LookupError`→404, `ValueError`→400,
`DetectionBusy`→409, `DetectionUnavailable`/SQLite errors→503. Catalogue routes
work without telemetry paths; only detection requires both
`app.state.telemetry_db_path` and `host_db_path`.

Flags: `POTAETO_AWARENESS_ENABLED` (default off; gates prompt summary, tool
advertisement, job seeding, `/v1/awareness/config.enabled`),
`POTAETO_SCHEDULER_ENABLED`, `POTAETO_USER_TZ`,
`POTAETO_AWARENESS_MAX_NOTES_PER_DAY` (default 3),
`POTAETO_AWARENESS_QUIET_HOURS` (default `22:00-08:00`; equal endpoints
disable). Kill switch disables jobs/tools/context without deleting data;
catalogue/admin-run routes remain available.

Declared `depends_on = ["hardware", "telemetry"]`: reads `telemetry.db`
(`telemetry_1m`) and `host.db` (`host_samples`) via
`connect_telemetry_readonly`/`connect_host_readonly`, active alerts from
`app.modules.hardware.get_alert_manager`, and app DB repos for messages,
conversations, sync, and jobs. No frontend dependency, network, or LLM calls;
no raw telemetry is persisted in the app DB.

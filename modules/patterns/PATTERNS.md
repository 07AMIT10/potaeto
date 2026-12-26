# Insights & Awareness — Patterns

Module invariants, privacy/security rules, testing patterns, and pitfalls.
Cross-cutting patterns live in `docs/PATTERNS.md`.

## Invariants

- **One writer per store.** Patterns/episodes live in the app DB; telemetry and
  host stores are opened read-only (`connect_*_readonly`). Never write to
  `telemetry.db`/`host.db` from this module.
- **Detection is idempotent and per-row.** Episodes and candidates upsert by
  `dedupe_key`; persistence is not wrapped in one run-level transaction so a
  14-day scan does not hold the app write lock. Mid-run failures must leave the
  store consistent and converge on the next run.
- **User-owned columns are never clobbered.** Candidate refresh only touches
  rows still in `candidate` status; named/paused/ignored/merged patterns keep
  name, status, confidence, notes, and history. Episode upsert preserves
  `status`, `notified_at`, and an existing `pattern_id`.
- **Only completed occurrences count.** Open (`ended=0`) and duration-capped
  (`truncated=1`) runs are stored for visibility but never linked, clustered,
  counted in history, or notified. Rejected episodes are never relinked.
- **Only named patterns match or notify.** Naming a candidate resets
  confidence to 0.5 and links eligible orphaned episodes; feedback moves ±0.1
  and pauses below 0.35 (resumes above); merged patterns are one-shot.
- **Fail-closed matching.** Missing required signals, wrong direction, or a
  malformed variant with no required signals score 0. Link floor 0.6; notify
  gates are score ≥0.75, quality ≥0.8, confidence ≥0.5, recency (ended ≤15 min
  before analysis `now_ms`), quiet hours, one note per pattern/local day, and
  the global daily cap.
- **Claim before send.** `notified_at` is set with a conditional update so
  overlapping runs cannot double-send; declined/failed sends release the claim.
  Message, `sync_changes` row, and `notified_at` commit together.
- **One detection run at a time per process.** `_DETECTION_LOCK` is
  non-blocking; concurrent runs raise `DetectionBusy` (API 409). Missing
  telemetry/host paths raise `DetectionUnavailable` (API 503); catalogue routes
  keep working without telemetry stores.
- **No invented signatures.** `pattern_name` refuses low-quality episodes
  (<0.5) or empty windows and creates signatures only from observed episodes;
  `what_else_changed` reads aggregated rollups, never raw rows.

## Security and privacy

- Every route requires `require_device`; `/v1/awareness/run` also requires the
  fail-closed admin guard. `/v1/awareness/config` exposes only non-sensitive
  capabilities (no filesystem paths, credentials, or model config).
- Pattern endpoints return compact Pydantic wire models; never raw telemetry
  rows, file paths, or unrelated host state. Corrections never delete raw
  telemetry; deleting a pattern deletes its linked episodes in one transaction.
- Episodes older than 90 days are pruned daily (persisted watermark).
- Room/host awareness reveals occupancy/routine: keep notes hedged, respect
  quiet hours/caps, and keep only aggregate, synthetic data in tests and docs.
  No real names, private hostnames, paths, or real-home telemetry.

## Testing patterns

- Pure algorithm tests (`test_patterns_detect.py`, `_cluster.py`, `_match.py`)
  use fixed epoch-ms timestamps and UTC; never depend on machine timezone or
  wall-clock hour.
- API/service tests seed the app DB (`api_db`/`db`) and temp `telemetry.db`/
  `host.db` files via `connect_*` + `ensure_*_schema`; use recording notifier
  fakes for delivery gates.
- `test_patterns_e2e.py` seeds 14 continuous days of `telemetry_1m` to catch the
  continuous-data failure mode and proves detect → name → notify → feedback at
  a fixed clock.
- Job tests cover idempotent seeding, kill-switch disable (history preserved),
  and not overwriting operator edits. Timezone tests use non-UTC user zones and
  assert service/API consistency.
- Frontend component tests mock `CoreClient`; `PatternsPage.test.tsx` covers
  offline cache, malformed entries, disabled/unavailable states, and failed
  corrections.

## Pitfalls

- **Time metadata:** `next_expected_ms` is the next local occurrence of the
  median time-of-day and ignores weekdays; never treat it as a scheduled
  instant.
- **Clustering:** the weekly branch (90-minute MAD) needs ≥5 occurrences with
  ≥5-day median gaps; with the 14-day window and default `min_occurrences=5` it
  cannot trigger unless callers pass a longer window.
- In continuous data, lights-off returns right behind lights-on; light is
  deliberately up-only, same-metric runs merge only in matching direction, and
  runs have duration caps. Do not allow opposite-direction merging.
- A flat plateau looks like a stuck sensor and gets the 0.85 quality discount
  (still above the 0.8 notify gate); coverage stays multiplicative.
- `days` semantics: absent `weekdays` key means no weekday claim; explicit empty
  list means never; `mixed` routines earn partial weekday credit. All candidate
  signals are `required: true`, so variants match the exact signal set.
- Detection gates use the analysis `now_ms`, not wall-clock time; preserve this
  so explicit-clock tests stay deterministic. The awareness kill switch affects
  tools, prompt summary, and seeded jobs, not the catalogue API or stored data.

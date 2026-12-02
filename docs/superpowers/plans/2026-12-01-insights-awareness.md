# Insights Awareness Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add the Insights awareness layer: detect recurring room/system episodes, cluster them into candidate patterns, let the user name and correct them in chat or a Patterns page, and proactively mention named patterns when they recur.

**Architecture:** Read 1-minute sensor rollups and host samples, detect change-point episodes, cluster recurring episodes into candidate patterns, match named patterns against new episodes, and append a proactive assistant message with a `sync_changes` row. Patterns and episodes live in the app DB; telemetry stays in `telemetry.db`/`host.db`. The agent gets a compact awareness summary plus a tool for detail.

**Tech Stack:** Python 3.11+, SQLite, FastAPI, pytest; Next.js 16 static export, React 19, TypeScript, Vitest, Testing Library; existing `CoreClient`/`CoreProvider`.

**Spec:** `docs/superpowers/specs/2026-12-01-insights-awareness-design.md`

## Global Constraints

- No automatic cause inference. The user names the cause; the system matches shapes.
- No LLM in detection, clustering, naming, or matching. Deterministic Python only. The LLM only writes normal chat replies from grounded context.
- One writer per DB file. Patterns/episodes are written by the core to `potaeto.db`; telemetry/host DBs are read-only in this plan.
- All timestamps are UTC epoch milliseconds. Local time is used only for schedule interpretation and display.
- Silence is not confirmation. Naming starts confidence at 0.5; confirmed occurrence +0.1; rejected occurrence −0.1; pause below 0.35; natural phrasing after 3 confirmed occurrences.
- High match ≥ 0.75; partial 0.60–0.75. Partial matches are stored but never notified in v1.
- Max 5 new candidates/week; max 3 proactive notes/day; quiet hours 22:00–08:00 local.
- Post-hoc notifications only. Never notify from a gap, a stuck sensor, or coverage < 0.8.
- Proactive notes are in-app chat only. No Telegram.
- The Patterns UI is a list + inline name + correction actions. No wizard, no threshold sliders, no rule editor.
- Every route requires a paired device. `/v1/awareness/run` also requires the admin secret.
- The agent must not treat its own proactive message as a user turn.
- Do not edit `src/lib/voice/*` or the unrelated uncommitted voice work.
- Commit after every task.

## Review Focus

- **A candidate is built from a gap or a stuck sensor.** The episode quality gate must suppress it; the UI must say “insufficient data,” not invent a pattern.
- **A named pattern is corrected once and dies.** Rejection is −0.1 and pauses below 0.35; a single correction must not silently delete a pattern.
- **The same physical episode is stored twice.** Episode dedupe by `kind/start_ms/end_ms` must be idempotent across reruns.
- **The chat note is sent twice.** Dedupe by pattern + local day and enforce the daily cap; the sync row must be written in the same transaction as the message.
- **The agent answers “what’s happening?” from stale or invented context.** The summary is built from the latest room state and recent episodes, with ages; the tool result is the authority.
- **A merged pattern becomes unmatchable.** Variants are scored independently; the best variant wins.
- **Quiet hours and timezones.** A 23:30 local episode must be suppressed even though it is 18:00 UTC; DST boundaries must not duplicate a day.
- **The Patterns page is opened offline.** It shows the last cached list and a clear offline state; corrections queue instead of silently failing.

---

### Task 1: Pattern and episode schema + repositories

**Files:**
- Create: `apps/orchestrator/app/db/migrations/0022_patterns.sql`
- Create: `apps/orchestrator/app/db/repositories/patterns.py`
- Test: `apps/orchestrator/tests/test_patterns_repo.py`

**Interfaces:**
- Produces: `Pattern` dataclass: `id`, `name: str | None`, `scope: str`, `kind: str`, `status: str`, `signature_json: dict`, `schedule_json: dict`, `confidence: float`, `occurrence_count: int`, `first_seen_ms: int`, `last_seen_ms: int`, `next_expected_ms: int | None`, `created_by: str`, `notes: str`, `dedupe_key: str`, `created_at: str`, `updated_at: str`.
- Produces: `Episode` dataclass: `id`, `pattern_id: str | None`, `scope`, `kind`, `start_ms`, `end_ms`, `score`, `quality`, `signals_json: dict`, `evidence_json: dict`, `status`, `notified_at: str | None`, `dedupe_key: str`, `created_at`.
- Produces: `PatternRepo(BaseRepo)` with `create(...) -> Pattern`, `get(id) -> Pattern | None`, `list(status: str | None = None, scope: str | None = None) -> list[Pattern]`, `update(id, **fields) -> Pattern`, `delete(id) -> None`, `upsert_candidate(dedupe_key, **fields) -> Pattern`, `count_candidates_since(ts_ms) -> int`.
- Produces: `EpisodeRepo(BaseRepo)` with `create(...) -> Episode`, `get(id)`, `list_recent(limit=100, since_ms=None) -> list[Episode]`, `list_for_pattern(pattern_id, limit=50) -> list[Episode]`, `upsert(dedupe_key, **fields) -> Episode`, `set_status(id, status) -> Episode`, `mark_notified(id, at: str) -> None`, `count_notified_since(iso_ts) -> int`.
- Migration adds `patterns.dedupe_key TEXT NOT NULL UNIQUE`, `episodes.dedupe_key TEXT NOT NULL UNIQUE`, and indexes: `idx_patterns_status_scope`, `idx_patterns_last_seen`, `idx_episodes_time`, `idx_episodes_pattern_time`, `idx_episodes_notified`.

- [ ] **Step 1: Write the failing test**

```python
# apps/orchestrator/tests/test_patterns_repo.py
from app.db.repositories.patterns import EpisodeRepo, PatternRepo


def test_create_and_list_pattern(db):
    repo = PatternRepo(db)
    pattern = repo.create(
        scope="room", kind="light_step", status="candidate",
        signature_json={"version": 1, "variants": []},
        schedule_json={"timezone": "UTC"},
        confidence=0.5, occurrence_count=6,
        first_seen_ms=1, last_seen_ms=2, dedupe_key="room:light_step:evening",
    )
    assert pattern.name is None
    assert repo.get(pattern.id).occurrence_count == 6
    assert [p.id for p in repo.list(status="candidate", scope="room")] == [pattern.id]


def test_upsert_candidate_is_idempotent(db):
    repo = PatternRepo(db)
    first = repo.upsert_candidate(
        "room:light_step:evening", scope="room", kind="light_step",
        signature_json={"version": 1, "variants": []}, schedule_json={},
        confidence=0.5, occurrence_count=5, first_seen_ms=1, last_seen_ms=2,
    )
    second = repo.upsert_candidate(
        "room:light_step:evening", scope="room", kind="light_step",
        signature_json={"version": 1, "variants": []}, schedule_json={},
        confidence=0.5, occurrence_count=6, first_seen_ms=1, last_seen_ms=3,
    )
    assert first.id == second.id
    assert second.occurrence_count == 6


def test_episode_upsert_and_status(db):
    patterns = PatternRepo(db)
    episodes = EpisodeRepo(db)
    pattern = patterns.create(
        scope="room", kind="light_step", status="named", name="evening lights",
        signature_json={"version": 1, "variants": []}, schedule_json={},
        confidence=0.6, occurrence_count=1, first_seen_ms=1, last_seen_ms=2,
        dedupe_key="p1",
    )
    episode = episodes.upsert(
        "room:light_step:1800000000000:1800000030000",
        pattern_id=pattern.id, scope="room", kind="light_step",
        start_ms=1_800_000_000_000, end_ms=1_800_000_030_000,
        score=0.9, quality=0.95, signals_json={}, evidence_json={},
    )
    assert episodes.upsert(
        "room:light_step:1800000000000:1800000030000",
        pattern_id=pattern.id, scope="room", kind="light_step",
        start_ms=1_800_000_000_000, end_ms=1_800_000_030_000,
        score=0.9, quality=0.95, signals_json={}, evidence_json={},
    ).id == episode.id
    assert episodes.set_status(episode.id, "confirmed").status == "confirmed"
    assert episodes.list_for_pattern(pattern.id)[0].id == episode.id
    assert episodes.list_recent(limit=10)[0].id == episode.id
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_patterns_repo.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.db.repositories.patterns'`.

- [ ] **Step 3: Implement the migration and repositories**

- Follow the DDL in spec §9.4 and §9.5 exactly, adding `dedupe_key TEXT NOT NULL UNIQUE` to both tables.
- Use `BaseRepo` and `transaction` conventions from `app/db/repositories/base.py`.
- `upsert_candidate` and `EpisodeRepo.upsert` use `INSERT ... ON CONFLICT(dedupe_key) DO UPDATE` and return the row.
- `list` orders by `last_seen_ms DESC`; `list_for_pattern` orders by `start_ms DESC`; `list_recent` orders by `start_ms DESC`.
- `delete` deletes the pattern; `episodes.pattern_id` is `ON DELETE SET NULL`.
- `count_candidates_since(ts_ms)` counts `status='candidate'` and `first_seen_ms >= ts_ms`.
- `count_notified_since(iso_ts)` counts episodes with `notified_at >= ?`.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_patterns_repo.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/db/migrations/0022_patterns.sql apps/orchestrator/app/db/repositories/patterns.py apps/orchestrator/tests/test_patterns_repo.py
git commit -m "feat(patterns): add pattern and episode schema and repositories"
```

---

### Task 2: Episode detection over 1-minute rollups

**Files:**
- Create: `apps/orchestrator/app/patterns/__init__.py`
- Create: `apps/orchestrator/app/patterns/detect.py`
- Test: `apps/orchestrator/tests/test_patterns_detect.py`

**Interfaces:**
- Produces: `SignalSpec` dataclass: `metric: str`, `direction: str` (`up`/`down`), `delta: float`, `min_duration_s: int`.
- Produces: `EpisodeDraft` dataclass: `scope`, `kind`, `start_ms`, `end_ms`, `signals: dict[str, dict[str, float]]`, `evidence: dict[str, Any]`, `score: float`, `quality: float`, `dedupe_key: str`.
- Produces: `DEFAULT_ROOM_SPECS: tuple[SignalSpec, ...]` and `DEFAULT_HOST_SPECS: tuple[SignalSpec, ...]`.
- Produces: `detect_episodes(conn, *, since_ms: int, until_ms: int, specs: Sequence[SignalSpec] | None = None, scope: str = "room") -> list[EpisodeDraft]`.
- Produces: `detect_host_episodes(conn, *, since_ms: int, until_ms: int) -> list[EpisodeDraft]`.

- [ ] **Step 1: Write the failing test**

```python
# apps/orchestrator/tests/test_patterns_detect.py
from app.patterns.detect import SignalSpec, detect_episodes
from app.telemetry.connection import connect_telemetry_db
from app.telemetry.schema import ensure_telemetry_schema


def _insert_1m(conn, bucket_ms, light, sound, n=60):
    conn.execute(
        "INSERT INTO telemetry_1m (bucket_ms, n, light_avg, light_max, sound_avg, sound_max, n_light, n_sound) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (bucket_ms, n, light, light, sound, sound, n, n),
    )


def test_detects_a_light_step(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    base = 1_800_000_000_000
    for minute in range(120):
        _insert_1m(conn, base + minute * 60_000, 0 if minute < 60 else 80, 12)
    conn.commit()
    episodes = detect_episodes(
        conn, since_ms=base, until_ms=base + 120 * 60_000,
        specs=[SignalSpec("light", "up", 20, 180)],
    )
    assert len(episodes) == 1
    assert episodes[0].start_ms == base + 60 * 60_000
    assert episodes[0].quality > 0.8
    conn.close()


def test_gap_produces_low_quality_and_no_notification(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    base = 1_800_000_000_000
    for minute in range(0, 30):
        _insert_1m(conn, base + minute * 60_000, 0, 12)
    for minute in range(50, 80):
        _insert_1m(conn, base + minute * 60_000, 80, 12)
    conn.commit()
    episodes = detect_episodes(
        conn, since_ms=base, until_ms=base + 80 * 60_000,
        specs=[SignalSpec("light", "up", 20, 180)],
    )
    assert episodes == [] or all(e.quality < 0.8 for e in episodes)
    conn.close()


def test_noise_does_not_create_an_episode(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    base = 1_800_000_000_000
    for minute in range(120):
        _insert_1m(conn, base + minute * 60_000, 0 if minute % 2 else 5, 12)
    conn.commit()
    assert detect_episodes(
        conn, since_ms=base, until_ms=base + 120 * 60_000,
        specs=[SignalSpec("light", "up", 20, 180)],
    ) == []
    conn.close()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_patterns_detect.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement detection**

- Read the requested tier: room from `telemetry_1m`, host from `host_samples` aggregated to 1-minute buckets.
- Compute a rolling 30-minute baseline median and MAD per metric, excluding the last 5 minutes. A step starts when the value is beyond `max(abs_delta, 3 * MAD)` for at least 3 consecutive minutes.
- End the step when the value returns within 50% of the delta for 5 consecutive minutes. Minimum duration from the spec (light 3 min, sound 5 min, temp/humidity 10 min, pressure 30 min; host CPU 5 min, CPU temp 5 min, wifi 5 min).
- Merge overlapping signal runs within 15 minutes into one episode; `kind` is the primary signal's kind (`light_step`, `sound_episode`, `comfort_step`, `pressure_change`, `thermal_peak`, `load_window`, `wifi_drop`).
- `signals` records `before`, `during`, `delta`, `start_ms`, `end_ms` per metric. `evidence` records baseline, MAD, coverage, and gap count.
- `quality` = coverage × gap penalty × stuck penalty, clamped 0–1. Coverage is `n` divided by the expected samples in the window. A gap adjacent to the episode drops quality below 0.8.
- `score` is the normalized effect size (delta / max(abs_delta, MAD)); clamp 0–1.
- `dedupe_key = f"{scope}:{kind}:{start_ms}:{end_ms}"`.
- `detect_host_episodes` reads `host_samples` and applies the host specs; group by minute for CPU temperature and CPU percent.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_patterns_detect.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/patterns/__init__.py apps/orchestrator/app/patterns/detect.py apps/orchestrator/tests/test_patterns_detect.py
git commit -m "feat(patterns): detect room and host episodes from rollups"
```

---

### Task 3: Candidate clustering

**Files:**
- Create: `apps/orchestrator/app/patterns/cluster.py`
- Test: `apps/orchestrator/tests/test_patterns_cluster.py`

**Interfaces:**
- Consumes: `EpisodeDraft`.
- Produces: `PatternDraft` dataclass: `scope`, `kind`, `dedupe_key`, `signature: dict`, `schedule: dict`, `confidence: float`, `occurrence_count: int`, `first_seen_ms: int`, `last_seen_ms: int`, `next_expected_ms: int | None`, `episodes: list[EpisodeDraft]`.
- Produces: `cluster_episodes(episodes: Sequence[EpisodeDraft], *, now_ms: int, min_occurrences: int = 5, window_days: int = 14, max_candidates: int = 5) -> list[PatternDraft]`.

- [ ] **Step 1: Write the failing test**

```python
# apps/orchestrator/tests/test_patterns_cluster.py
from app.patterns.cluster import cluster_episodes
from app.patterns.detect import EpisodeDraft


def _episode(day, minute, kind="light_step", scope="room", quality=0.95):
    base = 1_800_000_000_000 + day * 86_400_000 + minute * 60_000
    return EpisodeDraft(
        scope=scope, kind=kind, start_ms=base, end_ms=base + 90 * 60_000,
        signals={"light": {"delta": 80, "before": 0, "during": 80}},
        evidence={"coverage": 0.98}, score=0.9, quality=quality,
        dedupe_key=f"{scope}:{kind}:{base}:{base + 90 * 60_000}",
    )


def test_clusters_six_evening_episodes():
    episodes = [_episode(day, 19 * 60 + 40) for day in range(6)]
    drafts = cluster_episodes(episodes, now_ms=1_800_000_000_000 + 10 * 86_400_000)
    assert len(drafts) == 1
    assert drafts[0].occurrence_count == 6
    assert drafts[0].signature["variants"][0]["time_of_day"]["median_local"] == "19:40"


def test_scattered_episodes_do_not_cluster():
    episodes = [_episode(day, hour * 60) for day, hour in enumerate([1, 5, 9, 13, 17, 21])]
    assert cluster_episodes(episodes, now_ms=1_800_000_000_000 + 10 * 86_400_000) == []


def test_low_quality_episodes_are_excluded():
    episodes = [_episode(day, 19 * 60 + 40, quality=0.5) for day in range(6)]
    assert cluster_episodes(episodes, now_ms=1_800_000_000_000 + 10 * 86_400_000) == []


def test_candidate_cap_is_respected():
    episodes = []
    for hour in range(6):
        episodes.extend(_episode(day, hour * 60 + 30, kind=f"kind_{hour}") for day in range(6))
    drafts = cluster_episodes(episodes, now_ms=1_800_000_000_000 + 10 * 86_400_000, max_candidates=2)
    assert len(drafts) == 2
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_patterns_cluster.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement clustering**

- Filter episodes with `quality >= 0.8` and `start_ms >= now_ms - window_days * 86400000`.
- Group by `scope`, `kind`, and signal set (sorted metric names).
- For each group, compute the circular median of local start minutes-of-day (using the configured user timezone) and the circular MAD.
- A group is a candidate when `len(group) >= min_occurrences` and `mad_min <= 60` (or `<= 90` for weekly groups).
- Signature variants: one variant per group with `signals` (metric, direction, delta, min_duration), `order`, `duration` (median/p25/p75 seconds), `time_of_day` (`median_local`, `mad_min`), `weekdays` (list of weekday indexes present), and `preconditions` when the signal has a clean before-state.
- Schedule: `timezone`, `expected_window` (median ± 2×MAD, clamped to 0–24h), `days` (`daily`/`weekdays`/`weekends`/`mixed`), `jitter_min`, `typical_duration_min`, `coverage`.
- `dedupe_key = f"{scope}:{kind}:{sorted(metrics)}:{round(median_minute/30)}"` — a 30-minute bucket.
- Rank by `occurrence_count × mean(score) × mean(quality)`; keep `max_candidates`.
- `next_expected_ms` is the next local occurrence of the median time after `now_ms`.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_patterns_cluster.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/patterns/cluster.py apps/orchestrator/tests/test_patterns_cluster.py
git commit -m "feat(patterns): cluster recurring episodes into candidates"
```

---

### Task 4: Matching and confidence

**Files:**
- Create: `apps/orchestrator/app/patterns/match.py`
- Test: `apps/orchestrator/tests/test_patterns_match.py`

**Interfaces:**
- Consumes: `Pattern`, `EpisodeDraft`.
- Produces: `score_episode(pattern: Pattern, episode: EpisodeDraft, *, timezone: str) -> float` in 0–1.
- Produces: `best_variant_score(pattern: Pattern, episode: EpisodeDraft, *, timezone: str) -> float`.
- Produces: `apply_feedback(confidence: float, verdict: str) -> float` (`confirmed` +0.1, `rejected` −0.1, clamp 0–1).
- Produces: `pattern_status_after(confidence: float) -> str` (`paused` below 0.35, otherwise `named`).
- Produces: `should_notify(score: float, quality: float, confidence: float) -> bool` (`score >= 0.75`, `quality >= 0.8`, `confidence >= 0.5`).

- [ ] **Step 1: Write the failing test**

```python
# apps/orchestrator/tests/test_patterns_match.py
from types import SimpleNamespace

from app.patterns.detect import EpisodeDraft
from app.patterns.match import (
    apply_feedback,
    best_variant_score,
    pattern_status_after,
    score_episode,
    should_notify,
)

SIGNATURE = {
    "version": 1,
    "variants": [{
        "signals": [{"metric": "light", "direction": "up", "delta": 20, "required": True}],
        "order": ["light"],
        "duration": {"median_s": 5400, "p25_s": 2400, "p75_s": 10200},
        "time_of_day": {"median_local": "19:40", "mad_min": 35},
        "weekdays": [0, 1, 2, 3, 4],
    }],
}


def _pattern(**over):
    base = dict(id="p1", name="evening lights", status="named", confidence=0.6,
                signature_json=SIGNATURE, schedule_json={"timezone": "UTC"})
    base.update(over)
    return SimpleNamespace(**base)


def _episode(**over):
    base = dict(scope="room", kind="light_step", start_ms=1_800_000_000_000,
                end_ms=1_800_000_000_000 + 90 * 60_000,
                signals={"light": {"delta": 80}},
                evidence={"coverage": 0.98}, score=0.9, quality=0.95)
    base.update(over)
    return EpisodeDraft(**base, dedupe_key="e1")


def test_exact_match_is_high():
    assert best_variant_score(_pattern(), _episode(), timezone="UTC") >= 0.75


def test_missing_required_signal_lowers_score():
    episode = _episode(signals={"sound": {"delta": 6}})
    assert score_episode(_pattern(), episode, timezone="UTC") < 0.5


def test_feedback_rules():
    assert apply_feedback(0.5, "confirmed") == 0.6
    assert apply_feedback(0.5, "rejected") == 0.4
    assert apply_feedback(0.1, "rejected") == 0.0
    assert pattern_status_after(0.34) == "paused"
    assert pattern_status_after(0.35) == "named"


def test_notify_thresholds():
    assert should_notify(0.8, 0.9, 0.6) is True
    assert should_notify(0.74, 0.9, 0.6) is False
    assert should_notify(0.8, 0.79, 0.6) is False
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_patterns_match.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement scoring**

Weights: signal overlap 0.30, order 0.10, magnitude ratio 0.20, duration 0.15, time-of-day proximity 0.20, weekday 0.05. Missing a required signal zeroes signal overlap and order. Magnitude ratio is `min(observed/signature, signature/observed)` clamped 0–1. Duration ratio uses the signature median. Time-of-day proximity is a triangular/Gaussian score with width `max(mad_min, 30)`. Weekday score is 1 if the local weekday is in the variant, else 0.5 for `mixed` patterns.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_patterns_match.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/patterns/match.py apps/orchestrator/tests/test_patterns_match.py
git commit -m "feat(patterns): add matching and confidence rules"
```

---

### Task 5: Pattern service and API

**Files:**
- Create: `apps/orchestrator/app/patterns/service.py`
- Create: `apps/orchestrator/app/api/patterns.py`
- Test: `apps/orchestrator/tests/test_patterns_api.py`

**Interfaces:**
- Produces: `PatternService(db, *, telemetry_db_path: str | Path | None = None, host_db_path: str | Path | None = None, timezone: str | None = None)`.
- Methods: `run_detection(now_ms: int | None = None, *, notify: bool = False) -> dict[str, int]`, `list_patterns(status=None, scope=None)`, `get_pattern(id)`, `name_pattern(id, name, notes="")`, `update_pattern(id, **fields)`, `merge_patterns(primary_id, other_id)`, `delete_pattern(id)`, `record_feedback(episode_id, verdict)`, `candidates()`.
- The router is included in `create_app` (`app/main.py`). A dependency builds `PatternService` from `request.app.state.telemetry_db_path` and `host_db_path` (set by Plan 1 Task 9). Non-detection routes (list/name/feedback) must work when those paths are `None`; only `run_detection` requires them and returns a clear 503 if they are missing.
- The API router `patterns_router` exposes:
  - `GET /v1/patterns?status=&scope=`
  - `GET /v1/patterns/candidates`
  - `GET /v1/patterns/{id}`
  - `POST /v1/patterns/{id}/name` body `{"name": str, "notes": str}`
  - `PATCH /v1/patterns/{id}` body `{"name"?, "status"?, "notes"?}`
  - `POST /v1/patterns/{id}/merge` body `{"other_id": str}`
  - `DELETE /v1/patterns/{id}`
  - `POST /v1/patterns/{id}/occurrences/{episode_id}/feedback` body `{"verdict": "confirmed"|"rejected"}`
  - `GET /v1/episodes?since=&limit=`
  - `GET /v1/awareness/context?window=24h`
  - `POST /v1/awareness/run` (admin secret, runs detection + notify).

- [ ] **Step 1: Write the failing test**

```python
# apps/orchestrator/tests/test_patterns_api.py
from app.db.repositories.patterns import PatternRepo


def test_list_and_name_candidate(client, auth_headers, api_db, tmp_path, monkeypatch):
    repo = PatternRepo(api_db)
    pattern = repo.create(
        scope="room", kind="light_step", status="candidate",
        signature_json={"version": 1, "variants": []}, schedule_json={},
        confidence=0.5, occurrence_count=6, first_seen_ms=1, last_seen_ms=2,
        dedupe_key="room:light_step:evening",
    )
    listed = client.get("/v1/patterns", headers=auth_headers)
    assert listed.status_code == 200
    assert listed.json()["patterns"][0]["id"] == pattern.id
    named = client.post(
        f"/v1/patterns/{pattern.id}/name",
        json={"name": "evening lights", "notes": "desk lamp"},
        headers=auth_headers,
    )
    assert named.status_code == 200
    assert named.json()["name"] == "evening lights"
    assert named.json()["status"] == "named"


def test_unknown_pattern_is_404(client, auth_headers):
    assert client.get("/v1/patterns/p_missing", headers=auth_headers).status_code == 404


def test_feedback_requires_known_episode(client, auth_headers):
    response = client.post(
        "/v1/patterns/p1/occurrences/e_missing/feedback",
        json={"verdict": "confirmed"},
        headers=auth_headers,
    )
    assert response.status_code == 404
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_patterns_api.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement the service and router**

- `run_detection`: open read-only telemetry/host connections; detect episodes for the last 14 days; upsert episodes by `dedupe_key`; cluster; upsert candidates by `dedupe_key`; for named patterns, score new episodes and link them; if `notify`, call the notifier (Task 6) and mark `notified_at`. Return counts `{"episodes": n, "candidates": n, "matched": n, "notified": n}`.
- Only named patterns are matched; candidate patterns are not notified.
- `name_pattern`: set `name`, `status='named'`, `created_by='user'`, `confidence=0.5` if it was a candidate; extract the signature from the candidate (already present). Return the pattern.
- `merge_patterns`: append the other pattern's variants to the primary, sum occurrence counts, recompute `first/last_seen`, set the other `status='merged'`, relink its episodes to the primary.
- `record_feedback`: find the episode; set `status`; apply confidence to its pattern; if confidence < 0.35, set pattern `status='paused'`.
- Auth: `require_device` on all routes; `/v1/awareness/run` checks `POTAETO_ADMIN_SECRET` via the existing admin dependency or a header. Return 404 for foreign/missing ids.
- Pydantic response models: `PatternInfo`, `PatternDetail` (pattern + occurrences), `EpisodeInfo`, `CandidateList`, `AwarenessContextResponse`. No raw telemetry rows.

**Wire contract (the frontend task codes against this):**

```
GET  /v1/patterns?status=&scope=   -> {"patterns": [PatternInfo]}
GET  /v1/patterns/candidates       -> {"candidates": [PatternInfo]}
GET  /v1/patterns/{id}             -> {"pattern": PatternInfo,
                                       "occurrences": [EpisodeInfo],
                                       "what_else_changed": [{"metric": str, "delta": float, "window": str}]}
POST /v1/patterns/{id}/name        -> PatternInfo
PATCH /v1/patterns/{id}            -> PatternInfo
POST /v1/patterns/{id}/merge       -> PatternInfo
DELETE /v1/patterns/{id}           -> {"ok": true}
POST /v1/patterns/{id}/occurrences/{episode_id}/feedback -> EpisodeInfo
GET  /v1/episodes?since=&limit=    -> {"episodes": [EpisodeInfo]}
GET  /v1/awareness/context?window= -> AwarenessContext
POST /v1/awareness/run             -> {"episodes": int, "candidates": int,
                                       "matched": int, "notified": int}
```

`PatternInfo` wire fields: `id`, `name`, `scope`, `kind`, `status`, `confidence`,
`occurrence_count`, `first_seen_ms`, `last_seen_ms`, `next_expected_ms`, `summary`,
`signature`, `schedule`, `created_by`, `notes`, `updated_at`.

`EpisodeInfo` wire fields: `id`, `pattern_id`, `scope`, `kind`, `start_ms`, `end_ms`, `score`,
`quality`, `signals`, `evidence`, `status`, `notified_at`.

`AwarenessContext` wire fields: `room`, `host`, `episodes`, `patterns`, `alerts`,
`data_quality`, `generated_at`.

The client converts these to camelCase as the file header requires. `PatternCandidate` is a
`PatternInfo` plus `strength: "strong" | "moderate" | "weak"` and `summary`.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_patterns_api.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/patterns/service.py apps/orchestrator/app/api/patterns.py apps/orchestrator/tests/test_patterns_api.py
git commit -m "feat(patterns): add pattern service and API"
```

---

### Task 6: Agent context, tools, proactive chat, and jobs

**Files:**
- Create: `apps/orchestrator/app/patterns/context.py`
- Create: `apps/orchestrator/app/patterns/notify.py`
- Create: `apps/orchestrator/app/tools/patterns.py`
- Create: `apps/orchestrator/app/patterns/jobs.py`
- Modify: `apps/orchestrator/app/agent/factory.py`
- Modify: `apps/orchestrator/app/agent/context.py`
- Modify: `apps/orchestrator/app/agent/prompts.py`
- Modify: `apps/orchestrator/app/main.py`
- Test: `apps/orchestrator/tests/test_patterns_context.py`, `apps/orchestrator/tests/test_patterns_notify.py`

**Interfaces:**
- Produces: `build_awareness_context(db, *, telemetry_db_path, host_db_path, window_hours=24, timezone="UTC") -> dict`.
- Produces: `build_prompt_summary(context: dict) -> str` — 2–3 compact lines.
- Produces: `ProactiveNotifier(db, *, user_id, timezone="UTC", max_per_day=3, quiet_hours=("22:00", "08:00"))` with `notify(pattern, episode, *, now: datetime | None = None) -> Message | None`.
- Produces: `PatternTools(db, service).as_tool_map()` returning `pattern_name`, `awareness_context`, `patterns_detect`, and `patterns_daily` (the last two are used by the scheduled job workflows; they call `PatternService.run_detection(notify=True)` and return a small JSON summary).
- Produces: `ensure_pattern_jobs(db, *, timezone) -> list[str]` creating two jobs idempotently:
  - `Patterns detect`, `*/5 * * * *`, workflow `{"steps":[{"type":"tool","tool":"patterns_detect","arguments":{}}]}`, idempotency key `patterns.detect.v1`.
  - `Patterns daily`, `15 0 * * *`, workflow `{"steps":[{"type":"tool","tool":"patterns_daily","arguments":{}}]}`, idempotency key `patterns.daily.v1`.
- `build_system_prompt` gains `awareness_summary: str = ""`; `AgentContext` passes it when non-empty.
- `build_tool_registry` gains optional `telemetry_db_path`/`host_db_path`; `main.py` passes the app state paths.

- [ ] **Step 1: Write the failing tests**

```python
# apps/orchestrator/tests/test_patterns_context.py
from app.patterns.context import build_awareness_context, build_prompt_summary


def test_context_shape(db, tmp_path):
    context = build_awareness_context(
        db, telemetry_db_path=tmp_path / "telemetry.db",
        host_db_path=tmp_path / "host.db", window_hours=24,
    )
    assert set(context) >= {"room", "host", "episodes", "patterns", "alerts", "generated_at"}
    summary = build_prompt_summary(context)
    assert "Room:" in summary
    assert "Host:" in summary
```

```python
# apps/orchestrator/tests/test_patterns_notify.py
from app.db.repositories.messages import MessageRepo
from app.db.repositories.patterns import EpisodeRepo, PatternRepo
from app.patterns.notify import ProactiveNotifier


def test_notify_appends_message_and_sync_change(db):
    pattern = PatternRepo(db).create(
        scope="room", kind="light_step", status="named", name="evening lights",
        signature_json={"version": 1, "variants": []}, schedule_json={},
        confidence=0.6, occurrence_count=1, first_seen_ms=1, last_seen_ms=2,
        dedupe_key="p1",
    )
    episode = EpisodeRepo(db).create(
        pattern_id=pattern.id, scope="room", kind="light_step",
        start_ms=1_800_000_000_000, end_ms=1_800_000_003_000,
        score=0.9, quality=0.95, signals_json={}, evidence_json={},
        dedupe_key="e1",
    )
    notifier = ProactiveNotifier(db, user_id="u1", timezone="UTC")
    message = notifier.notify(pattern, episode)
    assert message is not None and message.role == "assistant"
    assert "evening lights" in message.content.lower()
    assert db.execute("SELECT COUNT(*) FROM sync_changes WHERE entity_type='message'").fetchone()[0] == 1


def test_daily_cap_and_quiet_hours(db):
    from datetime import UTC, datetime

    pattern = PatternRepo(db).create(
        scope="room", kind="light_step", status="named", name="evening lights",
        signature_json={"version": 1, "variants": []}, schedule_json={},
        confidence=0.7, occurrence_count=1, first_seen_ms=1, last_seen_ms=2,
        dedupe_key="p1",
    )
    notifier = ProactiveNotifier(db, user_id="u1", timezone="UTC")
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    for i in range(3):
        episode = EpisodeRepo(db).create(
            pattern_id=pattern.id, scope="room", kind="light_step",
            start_ms=1_800_000_000_000 + i * 3_600_000,
            end_ms=1_800_000_003_000 + i * 3_600_000,
            score=0.9, quality=0.95, signals_json={}, evidence_json={},
            dedupe_key=f"e{i}",
        )
        assert notifier.notify(pattern, episode, now=now) is not None
    fourth = EpisodeRepo(db).create(
        pattern_id=pattern.id, scope="room", kind="light_step",
        start_ms=1_800_000_000_000 + 4 * 3_600_000,
        end_ms=1_800_000_003_000 + 4 * 3_600_000,
        score=0.9, quality=0.95, signals_json={}, evidence_json={},
        dedupe_key="e3",
    )
    assert notifier.notify(pattern, fourth, now=now) is None
    quiet = datetime(2026, 12, 1, 23, 30, tzinfo=UTC)
    fifth = EpisodeRepo(db).create(
        pattern_id=pattern.id, scope="room", kind="light_step",
        start_ms=1_800_000_000_000 + 5 * 3_600_000,
        end_ms=1_800_000_003_000 + 5 * 3_600_000,
        score=0.9, quality=0.95, signals_json={}, evidence_json={},
        dedupe_key="e4",
    )
    assert notifier.notify(pattern, fifth, now=quiet) is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_patterns_context.py tests/test_patterns_notify.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement context, tools, notifier, and jobs**

- `build_awareness_context`: latest room state from `telemetry_1m` (last 2 buckets; compute age), host vitals from `host_samples` (last row; age), recent episodes from `EpisodeRepo.list_recent(since_ms)`, named patterns from `PatternRepo.list(status="named")`, active alerts from `get_alert_manager()`, and a `data_quality` block with coverage/gaps. Never write; use read-only telemetry/host connections.
- `build_prompt_summary`: 2–3 lines exactly as the spec §14 example. Omit a line when there is no data.
- `ProactiveNotifier.notify`: check quiet hours (local), daily cap (`EpisodeRepo.count_notified_since`), and `should_notify`; ensure the primary conversation for `user_id`; append an assistant message via `MessageRepo.append` and `SyncRepo.record_change` in one transaction; mark the episode notified; return the message. Phrase: `"Cleaner came today around 19:42 — lights on 92 min, fan noise up."`; if fewer than 3 confirmed occurrences, prefix `"Looks like "` and `" (matched your 'name' pattern)."`.
- `PatternTools.pattern_name(name, window=None, notes="")`: find the best recent episode in the window (default last 6h); if none, return `{"ok": False, "reason": "no episode"}`; otherwise create/name a pattern from the episode signature; return a one-line confirmation.
- `PatternTools.awareness_context(window="24h")`: return `build_awareness_context`.
- `ensure_pattern_jobs`: list jobs, skip if `idempotency_key` exists, else create with `next_run` computed by `preview_next_runs` or the scheduler. Log and continue on failure.
- `build_system_prompt`: append `awareness_summary` under a `Current situation:` block and add a tool instruction: "When the user explains a recurring event with a time or place, call `pattern_name`; never invent a pattern name."
- `ContextBuilder.build`: when `get_settings().awareness_enabled` is true, build the summary with `build_awareness_context`/`build_prompt_summary` using `resolve_telemetry_paths(get_settings().db_path, ...)`; pass it to `build_system_prompt`. Wrap the whole block in `try/except Exception` and log at debug: awareness must never break a chat turn.
- `main.py`: after app state is initialized, call `ensure_pattern_jobs` when awareness is enabled; include the patterns router; pass telemetry/host paths to `build_tool_registry` for the job runner and the chat factory.
- Jobs call `PatternService.run_detection(notify=True)`; the tool wrapper returns a small JSON summary.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_patterns_context.py tests/test_patterns_notify.py tests/test_job_runs.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/patterns/context.py apps/orchestrator/app/patterns/notify.py apps/orchestrator/app/tools/patterns.py apps/orchestrator/app/patterns/jobs.py apps/orchestrator/app/agent/factory.py apps/orchestrator/app/agent/context.py apps/orchestrator/app/agent/prompts.py apps/orchestrator/app/main.py apps/orchestrator/tests/test_patterns_context.py apps/orchestrator/tests/test_patterns_notify.py
git commit -m "feat(patterns): add awareness context, chat tools, proactive notes, and jobs"
```

---

### Task 7: Frontend client and types

**Files:**
- Modify: `src/lib/core/types.ts`
- Modify: `src/lib/core/client.ts`
- Test: `src/lib/core/patterns.test.ts`

**Interfaces:**
- Produces types: `PatternInfo`, `PatternDetail`, `EpisodeInfo`, `PatternCandidate`, `AwarenessContext`.
- Produces `CoreClient` methods:
  - `listPatterns(params?: { status?: string; scope?: string }): Promise<PatternInfo[]>`
  - `getCandidates(): Promise<PatternCandidate[]>`
  - `getPattern(id: string): Promise<PatternDetail>`
  - `namePattern(id, input: { name: string; notes?: string }): Promise<PatternInfo>`
  - `updatePattern(id, patch: { name?: string; status?: string; notes?: string }): Promise<PatternInfo>`
  - `mergePatterns(id, otherId): Promise<PatternInfo>`
  - `deletePattern(id): Promise<void>`
  - `recordPatternFeedback(patternId, episodeId, verdict: 'confirmed' | 'rejected'): Promise<EpisodeInfo>`
  - `getEpisodes(params?: { since?: number; limit?: number }): Promise<EpisodeInfo[]>`
  - `getAwarenessContext(window?: string): Promise<AwarenessContext>`

- [ ] **Step 1: Write the failing test**

```ts
// src/lib/core/patterns.test.ts
import { describe, expect, it, vi } from 'vitest';
import { CoreClient } from './client';

function mockFetch(body: unknown) {
  return vi.fn().mockResolvedValue({
    ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body),
  });
}

describe('CoreClient patterns', () => {
  it('lists patterns with filters', async () => {
    const fetch = mockFetch({ patterns: [] });
    vi.stubGlobal('fetch', fetch);
    const client = new CoreClient({ baseUrl: '' });
    await client.listPatterns({ scope: 'room', status: 'candidate' });
    expect(fetch.mock.calls[0][0]).toContain('/v1/patterns?scope=room&status=candidate');
  });

  it('names a pattern', async () => {
    const fetch = mockFetch({ id: 'p1', name: 'evening lights' });
    vi.stubGlobal('fetch', fetch);
    const client = new CoreClient({ baseUrl: '' });
    const result = await client.namePattern('p1', { name: 'evening lights' });
    expect(result.name).toBe('evening lights');
    expect(fetch.mock.calls[0][1].method).toBe('POST');
  });
});
```

- [ ] **Step 2: Run test to verify it fails**

Run: `npm test -- src/lib/core/patterns.test.ts`
Expected: FAIL with `client.listPatterns is not a function`.

- [ ] **Step 3: Implement the client methods**

Follow the existing `requestJson` pattern in `src/lib/core/client.ts`. Convert snake_case wire fields to camelCase domain fields in the client, as the file header requires. Use `encodeURIComponent` for ids. For `deletePattern`, use `requestJson` with `method: 'DELETE'` and tolerate an empty body. Keep the types in `types.ts` next to the other core types.

- [ ] **Step 4: Run test to verify it passes**

Run: `npm test -- src/lib/core/patterns.test.ts`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/lib/core/types.ts src/lib/core/client.ts src/lib/core/patterns.test.ts
git commit -m "feat(client): add patterns and awareness API methods"
```

---

### Task 8: Patterns page and components

**Files:**
- Create: `src/app/patterns/page.tsx`
- Create: `src/components/patterns/PatternCard.tsx`
- Create: `src/components/patterns/CandidateCard.tsx`
- Create: `src/components/patterns/EpisodeRow.tsx`
- Create: `src/components/patterns/PatternDetail.tsx`
- Create: `src/components/patterns/PatternSparkline.tsx`
- Test: `src/components/patterns/*.test.tsx`

**Interfaces:**
- Presentational components take props and callbacks; the page owns data fetching via `useCore()`.
- `CandidateCard` props: `pattern: PatternCandidate`, `onName(id, name)`, `onIgnore(id)`.
- `PatternCard` props: `pattern: PatternInfo`, `onRename`, `onPause`, `onMerge`, `onDelete`, `onOpen`.
- `EpisodeRow` props: `episode: EpisodeInfo`, `onFeedback(id, verdict)`, `onName?`.
- `PatternDetail` props: `detail: PatternDetail`, callbacks.
- The page uses `CoreProvider` (wrap in `src/app/patterns/page.tsx` like the hardware page does) or assumes the app layout provides it. Check `src/app/layout.tsx`; follow the hardware page's `CoreProvider` wrapper if the root does not provide one.

- [ ] **Step 1: Write the failing test**

```tsx
// src/components/patterns/CandidateCard.test.tsx
import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { PatternCandidate } from '@/lib/core/types';
import { CandidateCard } from './CandidateCard';

const candidate: PatternCandidate = {
  id: 'p1', name: null, scope: 'room', kind: 'light_step', status: 'candidate',
  confidence: 0.7, occurrenceCount: 6,
  firstSeenMs: 1_800_000_000_000, lastSeenMs: 1_800_000_000_000,
  nextExpectedMs: null,
  summary: 'Light rises around 19:40 on 11 of 14 days, stays on ~90 min',
  signature: { version: 1, variants: [] },
  schedule: { timezone: 'UTC' },
  createdBy: 'system', notes: null, updatedAt: null, strength: 'strong',
};

describe('CandidateCard', () => {
  it('shows the evidence and saves a name', () => {
    const onName = vi.fn();
    render(<CandidateCard pattern={candidate} onName={onName} onIgnore={vi.fn()} />);
    expect(screen.getByText(/19:40/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/name this pattern/i), { target: { value: 'evening lights' } });
    fireEvent.click(screen.getByRole('button', { name: /save/i }));
    expect(onName).toHaveBeenCalledWith('p1', 'evening lights');
  });
});
```

- [ ] **Step 2: Run test to verify it fails**

Run: `npm test -- src/components/patterns/CandidateCard.test.tsx`
Expected: FAIL with `Cannot find module './CandidateCard'`.

- [ ] **Step 3: Implement the page and components**

- Match the existing visual language (`btn-primary`, `btn-secondary`, `card`, CSS variables). Mobile-first, max-width like the hardware page.
- Header: “Patterns” + subtitle.
- Filters: All / Room / System / Unnamed / Ignored.
- “Needs a name” section with `CandidateCard` cards. Inline input + Save; “Not a pattern” ignore.
- “Known patterns” section with `PatternCard` cards: name, scope chip, last seen, occurrence count, next expected, confidence, actions.
- “Recent occurrences” with `EpisodeRow`: time, duration, signals, “Was this right?” confirm/reject, and a “Name candidate” action only when the episode links to a candidate. One-off episodes have no name action; naming is for patterns, not single occurrences.
- Detail drawer: 14-day sparkline, signature summary, “What else changed”, occurrence history.
- Empty state: “No patterns yet. Potaeto is watching; this usually takes a few days.”
- Error state with retry; offline state with cached data and a note.
- No threshold sliders, no rule editor, no wizard.

- [ ] **Step 4: Run test to verify it passes**

Run: `npm test -- src/components/patterns`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/app/patterns/page.tsx src/components/patterns src/components/patterns/*.test.tsx
git commit -m "feat(ui): add patterns page for seeing, naming, and correcting patterns"
```

---

### Task 9: Navigation and chat awareness link

**Files:**
- Modify: `src/app/page.tsx`
- Modify: `src/app/hardware/page.tsx`
- Modify: `src/components/tasks/tabs/VitalsTab.tsx` (or the drawer's header)
- Test: the page tests or a small render test.

**Interfaces:**
- Adds a `Patterns` link to `/patterns` in the home nav and hardware nav.
- Adds a small “Patterns” link/button in the chat drawer's Vitals tab, without changing the voice files.

- [ ] **Step 1: Write the failing test**

```tsx
// src/app/patterns/nav.test.tsx
import { render, screen } from '@testing-library/react';
import HomePage from '@/app/page';
import { describe, expect, it } from 'vitest';

describe('Patterns navigation', () => {
  it('links to patterns from the home page', () => {
    render(<HomePage />);
    expect(screen.getByRole('link', { name: /patterns/i })).toHaveAttribute('href', '/patterns');
  });
});
```

- [ ] **Step 2: Run test to verify it fails**

Run: `npm test -- src/app/patterns/nav.test.tsx`
Expected: FAIL (no link).

- [ ] **Step 3: Add the links**

- Home nav: add a `Link` next to Hardware.
- Hardware nav: add a `Link` next to Chat/Home.
- Chat drawer: add a link to `/patterns` in the Vitals tab header or the tab list; keep it visually consistent.
- Do not touch `src/lib/voice/*` or `ChatUI.tsx` unless the drawer link requires it; prefer `VitalsTab.tsx`.

- [ ] **Step 4: Run test to verify it passes**

Run: `npm test -- src/app/patterns/nav.test.tsx`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/app/page.tsx src/app/hardware/page.tsx src/components/tasks/tabs/VitalsTab.tsx src/app/patterns/nav.test.tsx
git commit -m "feat(ui): link the patterns page from home, hardware, and the drawer"
```

---

### Task 10: End-to-end awareness flow

**Files:**
- Create: `apps/orchestrator/tests/test_patterns_e2e.py`
- Create: `scripts/qa/patterns-e2e.sh` (optional, for the live-copy run)
- Modify: `docs/superpowers/specs/2026-12-01-insights-awareness-design.md` only for measured corrections.

**Interfaces:**
- Uses `PatternService`, `ProactiveNotifier`, `build_awareness_context`, and the API.

- [ ] **Step 1: Write the failing E2E test**

```python
# apps/orchestrator/tests/test_patterns_e2e.py
def test_evening_light_pattern_end_to_end(db, tmp_path):
    # 1. Seed 14 days of 1m telemetry: light 0 until 19:40, then 80 for 90 min.
    # 2. Run PatternService.run_detection(notify=False).
    # 3. Assert one candidate with occurrence_count >= 5.
    # 4. Name it "evening lights".
    # 5. Seed today's episode and run run_detection(notify=True).
    # 6. Assert one proactive assistant message and one sync_change.
    # 7. Assert the message contains "evening lights" and the evidence.
    ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_patterns_e2e.py -q`
Expected: FAIL until the wiring is complete.

- [ ] **Step 3: Implement the test harness**

- Build a temporary telemetry DB with 1m rows; use the schema from Plan 1.
- Use a fixed `now_ms` and timezone to make the schedule deterministic.
- Seed the app DB with a user and conversation; use the `db` fixture.
- Assert the candidate, the named pattern, the occurrence link, the proactive message, the sync change, and the feedback path.
- Add a second test for a rejected occurrence lowering confidence.
- Add a test for quiet hours suppressing the note.

- [ ] **Step 4: Run the full suites**

Run:
```bash
cd apps/orchestrator && uv run --extra dev pytest -q
cd <repo-root> && npm test
npm run build
npm run lint
npx tsc --noEmit
```
Expected: all pass.

- [ ] **Step 5: Shadow run on a copy**

Copy the live `potaeto.db` and the telemetry DB to a scratch directory; run detection with notifications disabled; inspect the candidate list against the last 14 days. Do not write to the live host. Record counts and false candidates in the task report.

- [ ] **Step 6: Commit**

```bash
git add apps/orchestrator/tests/test_patterns_e2e.py scripts/qa/patterns-e2e.sh
git commit -m "test(patterns): add end-to-end awareness flow"
```

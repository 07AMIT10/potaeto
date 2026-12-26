"""Task 5 tests: burst/daily rollups, pooled HRV, async analyze, endpoints."""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import threading
import time
from datetime import UTC, datetime

import pytest

from app.cli import wearables_backfill
from app.db.connection import connect_db, run_migrations
from app.db.repositories.devices import DeviceRepo
from app.db.repositories.users import UserRepo
from app.modules.wearables.repo import (
    WearableAnalyticsRepo,
    WearableBurstRollupRepo,
    WearableChunkRepo,
    WearableDailyRollupRepo,
    WearableSessionRepo,
)
from app.modules.wearables.jobs import (
    DAILY_JOB_KEY,
    disable_wearables_daily_jobs,
    ensure_wearables_daily_job,
    run_wearables_daily_rollups,
)
from app.modules.wearables.rollups import (
    _pending_is_fresh,
    analyze_and_persist,
    is_analysis_pending,
    pooled_hrv,
    recompute_daily,
)
from app.modules.wearables.store import WearablesStore

PREFIX = "/v1/wearables"


# -- helpers (mirroring test_wearables_processing fixtures) ------------------


def _gzip_samples(samples):
    return gzip.compress(("\n".join(json.dumps(s) for s in samples) + "\n").encode(), mtime=0)


def _sample(stream, t_s, x, anchor_ns, anchor_utc):
    return {
        "v": 1,
        "s": stream,
        "t": anchor_ns + int(t_s * 1e9),
        "u": anchor_utc + round(t_s * 1000),
        "a": 3,
        "x": x,
        "q": 0,
    }


def _pulse_train(anchor_ns, anchor_utc, *, t0, ibis_ms, fs=100.0):
    """PPG samples whose peaks sit exactly on the injected IBI sequence."""
    peaks = []
    t = t0 + 0.5
    for ibi in ibis_ms:
        peaks.append(t)
        t += ibi / 1000.0
    duration = t - t0 + 0.5
    n = int(duration * fs)
    samples = []
    for i in range(n):
        ts = t0 + i / fs
        val = 520_000.0
        for p in peaks:
            d = ts - p
            val += 3500.0 * math.exp(-((d / 0.07) ** 2))
        samples.append(_sample("ppg_raw", ts, [round(val, 2)], anchor_ns, anchor_utc))
    return samples, peaks


def _make_repo_session(db, tmp_path, session_id, *, anchor_utc, tz_offset_min, chunks, started_at):
    UserRepo(db).create("u1", user_id="u1")
    DeviceRepo(db).create("u1", "hash", device_id="dev1")
    anchor_ns = 5_000_000_000
    WearableSessionRepo(db).create(
        session_id=session_id,
        user_id="u1",
        device_id="dev1",
        device_pseudonym="pseudo",
        schema_version=1,
        app_version="1",
        firmware_fingerprint="fp",
        os_sdk=28,
        profile="eco_continuous",
        started_at=started_at,
        tz_offset_min=tz_offset_min,
        anchor_utc_ms=anchor_utc,
        anchor_elapsed_ns=anchor_ns,
        streams=[],
        manifest={},
    )
    store_root = tmp_path / "store"
    for stream, chunk_id, seq, payload, n in chunks:
        rel = f"{stream}/{chunk_id}.ndjson.gz"
        path = store_root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        WearableChunkRepo(db).add(
            session_id=session_id,
            chunk_id=chunk_id,
            user_id="u1",
            stream=stream,
            sequence=seq,
            sample_count=n,
            byte_size=len(payload),
            uncompressed_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
            first_elapsed_ns=None,
            last_elapsed_ns=None,
            first_utc_ms=None,
            last_utc_ms=None,
            rel_path=rel,
        )
    db.commit()
    return store_root, anchor_ns


def _api_session(client, headers, session_id, *, started_at="2026-12-08T20:00:00Z", anchor_utc=1765224000000, tz_offset_min=330):
    payload = {
        "id": session_id,
        "device_pseudonym": "wear-edge-01",
        "schema_version": 1,
        "app_version": "0.4.0",
        "firmware_fingerprint": "fp",
        "os_sdk": 28,
        "profile": "eco_continuous",
        "started_at": started_at,
        "tz_offset_min": tz_offset_min,
        "anchor_utc_ms": anchor_utc,
        "anchor_elapsed_ns": 5_000_000_000,
        "streams": ["ppg_raw", "accelerometer", "heart_rate_bpm", "offbody_detect", "step_counter"],
        "manifest": {},
        "battery_start": 90,
    }
    res = client.post(f"{PREFIX}/sessions", json=payload, headers=headers)
    assert res.status_code == 201, res.text
    return payload


def _put_api_chunk(client, headers, session_id, chunk_id, seq, samples):
    gz, sha = _gzip_samples(samples), None
    sha = hashlib.sha256(gz).hexdigest()
    res = client.put(
        f"{PREFIX}/sessions/{session_id}/chunks/{chunk_id}",
        content=gz,
        headers={
            **headers,
            "X-Potaeto-SHA256": sha,
            "X-Potaeto-Stream": samples[0]["s"],
            "X-Potaeto-Sequence": str(seq),
            "X-Potaeto-Samples": str(len(samples)),
        },
    )
    assert res.status_code == 201, res.text
    return res


def _poll_analysis(client, headers, session_id, *, timeout=10.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        res = client.get(f"{PREFIX}/sessions/{session_id}/analysis", headers=headers)
        assert res.status_code == 200, res.text
        last = res.json()
        if not last.get("pending"):
            return last
        time.sleep(0.05)
    raise AssertionError(f"analysis still pending: {last}")


def _sine_ppg(anchor_ns, anchor_utc, *, n=800, t0=0.0, bpm=75.0):
    out = []
    for i in range(n):
        ts = t0 + i * 0.01
        val = 520_000.0 + 3500.0 * math.sin(2 * math.pi * (bpm / 60.0) * (ts - t0))
        out.append(_sample("ppg_raw", ts, [round(val, 2)], anchor_ns, anchor_utc))
    return out


# -- migration ----------------------------------------------------------------


def test_migration_0029_tables_and_pending_columns(db):
    version = db.execute("SELECT COUNT(*) FROM schema_version WHERE version = 29").fetchone()[0]
    assert version == 1
    for table in ("wearable_burst_rollups", "wearable_daily_rollups"):
        assert db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
    assert db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wearable_analysis_pending'"
    ).fetchone()
    burst_cols = {r[1] for r in db.execute("PRAGMA table_info(wearable_burst_rollups)")}
    assert {"merge_json", "pipeline_ver", "source", "fs_hz", "n_samples"} <= burst_cols


# -- pooling math ---------------------------------------------------------------


def test_pooled_hrv_from_two_bursts_not_averaged(db, tmp_path):
    anchor_utc = int(datetime(2026, 12, 8, 12, 0, tzinfo=UTC).timestamp() * 1000)
    anchor_ns = 5_000_000_000
    # RMSSD ~120 ms within burst, cycle 800/920/800/680. (The original
    # alternating 700/900 pattern is FFT/autocorrelation-discordant --
    # 75.0 vs 83.7 bpm -- so it tiers 'low' and, under pass-only gating,
    # no longer pools; this pattern keeps both bursts tier-pass while
    # preserving the high-vs-zero RMSSD pooling contrast.)
    ibis_a = [800.0 + 120.0 * math.sin(2 * math.pi * i / 4) for i in range(28)]
    ibis_b = [800.0] * 28  # RMSSD ~0 within burst
    burst_a, _ = _pulse_train(anchor_ns, anchor_utc, t0=0.0, ibis_ms=ibis_a)
    burst_b, _ = _pulse_train(anchor_ns, anchor_utc, t0=100.0, ibis_ms=ibis_b)
    chunks = [
        ("ppg_raw", "pa", 0, _gzip_samples(burst_a), len(burst_a)),
        ("ppg_raw", "pb", 1, _gzip_samples(burst_b), len(burst_b)),
    ]
    store_root, _ = _make_repo_session(
        db, tmp_path, "ws_pool", anchor_utc=anchor_utc, tz_offset_min=0,
        chunks=chunks, started_at="2026-12-08T12:00:00+00:00",
    )
    summary = analyze_and_persist(db, WearablesStore(store_root), session_id="ws_pool", user_id="u1")
    assert summary["burst_rollup_count"] == 2

    bursts = WearableBurstRollupRepo(db).list_for_session("ws_pool", "u1")
    assert len(bursts) == 2
    assert all(b["source"] == "ppg" for b in bursts)
    # Both fixture bursts must tier-pass so both legitimately pool.
    assert all(b["merge_json"]["quality_tier"] == "pass" for b in bursts)
    merges = [b["merge_json"] for b in bursts]
    pooled_rmssd, pooled_sdnn = pooled_hrv(merges)

    # Direct computation from (within-burst) successive differences.
    succ2 = sum(m["sum_succ_diff2"] for m in merges)
    succ_n = sum(m["succ_n"] for m in merges)
    assert pooled_rmssd == round(math.sqrt(succ2 / succ_n), 2) if False else abs(
        pooled_rmssd - math.sqrt(succ2 / succ_n)
    ) < 0.011
    # Injected-sequence expectation (detected IBIs track the injected peaks).
    def _succ(ibis):
        return sum((ibis[i] - ibis[i - 1]) ** 2 for i in range(1, len(ibis))), len(ibis) - 1

    s2a, na = _succ(ibis_a)
    s2b, nb = _succ(ibis_b)
    expected = math.sqrt((s2a + s2b) / (na + nb))
    assert abs(pooled_rmssd - expected) < 15.0
    # The naive mean of the two burst RMSSDs is materially different.
    burst_rmssds = [b["hrv_rmssd_ms"] for b in bursts if b["hrv_rmssd_ms"] is not None]
    naive_mean = sum(burst_rmssds) / len(burst_rmssds)
    assert abs(pooled_rmssd - naive_mean) > 20.0
    assert pooled_sdnn is not None

    daily = WearableDailyRollupRepo(db).get("u1", "2026-12-08", "UTC+00:00")
    assert daily is not None
    assert abs(daily["hrv_rmssd_ms"] - pooled_rmssd) < 0.011
    assert daily["ppg_burst_n"] == 2


def test_burst_upsert_idempotent(db, tmp_path):
    anchor_utc = int(datetime(2026, 12, 8, 12, 0, tzinfo=UTC).timestamp() * 1000)
    anchor_ns = 5_000_000_000
    samples = _sine_ppg(anchor_ns, anchor_utc, n=800)
    chunks = [("ppg_raw", "p1", 0, _gzip_samples(samples), len(samples))]
    store_root, _ = _make_repo_session(
        db, tmp_path, "ws_idem", anchor_utc=anchor_utc, tz_offset_min=0,
        chunks=chunks, started_at="2026-12-08T12:00:00+00:00",
    )
    s1 = analyze_and_persist(db, WearablesStore(store_root), session_id="ws_idem", user_id="u1")
    n1 = db.execute("SELECT COUNT(*) FROM wearable_burst_rollups WHERE session_id='ws_idem'").fetchone()[0]
    s2 = analyze_and_persist(db, WearablesStore(store_root), session_id="ws_idem", user_id="u1")
    n2 = db.execute("SELECT COUNT(*) FROM wearable_burst_rollups WHERE session_id='ws_idem'").fetchone()[0]
    assert n1 == n2 == 1
    assert s1["burst_rollup_count"] == s2["burst_rollup_count"] == 1
    # Repo-level upsert replay is also a no-op in row count.
    row = WearableBurstRollupRepo(db).list_for_session("ws_idem", "u1")[0]
    WearableBurstRollupRepo(db).upsert_many([row], user_id="u1", device_id="dev1")
    WearableBurstRollupRepo(db).upsert_many([row], user_id="u1", device_id="dev1")
    assert db.execute("SELECT COUNT(*) FROM wearable_burst_rollups WHERE session_id='ws_idem'").fetchone()[0] == 1


# -- tz bucketing ---------------------------------------------------------------


def test_daily_tz_bucketing_near_midnight_plus330(db, tmp_path):
    # 2026-12-08T20:00Z is 2026-12-09T01:30 at +330.
    anchor_utc = int(datetime(2026, 12, 8, 20, 0, tzinfo=UTC).timestamp() * 1000)
    anchor_ns = 5_000_000_000
    samples = _sine_ppg(anchor_ns, anchor_utc, n=800)
    chunks = [("ppg_raw", "p1", 0, _gzip_samples(samples), len(samples))]
    store_root, _ = _make_repo_session(
        db, tmp_path, "ws_tz", anchor_utc=anchor_utc, tz_offset_min=330,
        chunks=chunks, started_at="2026-12-08T20:00:00+00:00",
    )
    analyze_and_persist(db, WearablesStore(store_root), session_id="ws_tz", user_id="u1")
    daily9 = WearableDailyRollupRepo(db).get("u1", "2026-12-09", "UTC+05:30")
    daily8 = WearableDailyRollupRepo(db).get("u1", "2026-12-08", "UTC+05:30")
    assert daily9 is not None and daily9["ppg_burst_n"] == 1
    assert daily8 is None


def test_worn_and_active_minutes(db, tmp_path):
    anchor_utc = int(datetime(2026, 12, 8, 12, 0, tzinfo=UTC).timestamp() * 1000)
    anchor_ns = 5_000_000_000
    acc = []
    for i in range(1200):  # 120 s at 10 Hz: minute 0 violent, minute 1 still
        ts = i * 0.1
        vec = [0.0, 0.0, 19.6133] if ts < 60 else [0.0, 0.0, 9.80665]
        acc.append(_sample("accelerometer", ts, vec, anchor_ns, anchor_utc))
    offbody = [
        _sample("offbody_detect", 0.0, [1.0], anchor_ns, anchor_utc),
        _sample("offbody_detect", 60.0, [1.0], anchor_ns, anchor_utc),
        _sample("offbody_detect", 120.0, [0.0], anchor_ns, anchor_utc),
    ]
    chunks = [
        ("accelerometer", "a1", 0, _gzip_samples(acc), len(acc)),
        ("offbody_detect", "o1", 0, _gzip_samples(offbody), len(offbody)),
    ]
    store_root, _ = _make_repo_session(
        db, tmp_path, "ws_worn", anchor_utc=anchor_utc, tz_offset_min=0,
        chunks=chunks, started_at="2026-12-08T12:00:00+00:00",
    )
    summary = analyze_and_persist(db, WearablesStore(store_root), session_id="ws_worn", user_id="u1")
    assert summary["active_min"] == 1
    assert summary["worn_min"] is not None and abs(summary["worn_min"] - 2.0) < 0.01
    daily = WearableDailyRollupRepo(db).get("u1", "2026-12-08", "UTC+00:00")
    assert daily is not None
    assert daily["active_min"] == 1
    assert abs(daily["worn_min"] - 2.0) < 0.01


# -- async analyze / stale / rate limit ----------------------------------------


def test_analyze_202_then_fresh_and_stale_on_new_chunk(client, auth_headers):
    anchor_utc = int(datetime(2026, 12, 8, 20, 0, tzinfo=UTC).timestamp() * 1000)
    payload = _api_session(client, auth_headers, "ws_async_1", anchor_utc=anchor_utc)
    anchor_ns = payload["anchor_elapsed_ns"]
    _put_api_chunk(client, auth_headers, "ws_async_1", "c0", 0,
                   _sine_ppg(anchor_ns, anchor_utc, n=800))

    res = client.post(f"{PREFIX}/sessions/ws_async_1/analyze", headers=auth_headers)
    assert res.status_code == 202, res.text
    assert res.json()["status"] == "pending"

    fresh = _poll_analysis(client, auth_headers, "ws_async_1")
    assert fresh["chunk_count"] == 1
    assert not fresh.get("stale", False)
    assert fresh["burst_rollup_count"] == 1

    _put_api_chunk(client, auth_headers, "ws_async_1", "c1", 1,
                   _sine_ppg(anchor_ns, anchor_utc, n=800, t0=20.0))
    stale_res = client.get(f"{PREFIX}/sessions/ws_async_1/analysis", headers=auth_headers)
    assert stale_res.status_code == 200
    stale = stale_res.json()
    assert stale.get("stale") is True and stale.get("pending") is True
    assert stale["chunk_count"] == 1

    refreshed = _poll_analysis(client, auth_headers, "ws_async_1")
    assert refreshed["chunk_count"] == 2
    assert not refreshed.get("stale", False)


def test_async_single_flight_one_compute(client, auth_headers, monkeypatch):
    # HTTP note: under TestClient a BackgroundTask runs before the response
    # is returned, so the concurrent-schedule coalescing is exercised here at
    # the guarded-runner level (the exact function the endpoint schedules).
    import app.modules.wearables.rollups as rollups_mod

    anchor_utc = int(datetime(2026, 12, 8, 20, 0, tzinfo=UTC).timestamp() * 1000)
    payload = _api_session(client, auth_headers, "ws_single", anchor_utc=anchor_utc)
    _put_api_chunk(client, auth_headers, "ws_single", "c0", 0,
                   _sine_ppg(payload["anchor_elapsed_ns"], anchor_utc, n=800))

    started = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def blocking_stub(db, store, *, session_id, user_id):
        calls["n"] += 1
        started.set()
        release.wait(timeout=10)
        return {"session_id": session_id, "chunk_count": 1}

    monkeypatch.setattr(rollups_mod, "analyze_and_persist", blocking_stub)
    db = client.app.state.db
    store = client.app.state.wearables_store
    user_id = client.get(f"{PREFIX}/health", headers=auth_headers).json()["user_id"]

    results: dict[str, bool] = {}

    def run(name):
        results[name] = rollups_mod.run_background_analysis(
            db, store, session_id="ws_single", user_id=user_id
        )

    t1 = threading.Thread(target=run, args=("first",))
    t1.start()
    assert started.wait(timeout=5)
    # Second concurrent schedule coalesces: no second compute.
    assert rollups_mod.run_background_analysis(
        db, store, session_id="ws_single", user_id=user_id
    ) is False
    assert calls["n"] == 1

    # And through HTTP: POST returns 202 pending (coalesced onto the runner).
    release.set()
    t1.join(timeout=5)
    assert results["first"] is True
    row = db.execute(
        "SELECT COUNT(*) FROM wearable_analysis_pending WHERE session_id='ws_single'"
    ).fetchone()
    assert row is not None and row[0] == 0


def test_analyze_complete_analysis_rate_limit_429(client, auth_headers):
    anchor_utc = int(datetime(2026, 12, 8, 20, 0, tzinfo=UTC).timestamp() * 1000)
    payload = _api_session(client, auth_headers, "ws_rl", anchor_utc=anchor_utc)
    _put_api_chunk(client, auth_headers, "ws_rl", "c0", 0,
                   _sine_ppg(payload["anchor_elapsed_ns"], anchor_utc, n=200))
    object.__setattr__(client.app.state.settings, "rate_limit_wearables_analyze_per_min", 2)
    assert client.post(f"{PREFIX}/sessions/ws_rl/analyze", headers=auth_headers).status_code in (200, 202)
    assert client.post(f"{PREFIX}/sessions/ws_rl/analyze", headers=auth_headers).status_code in (200, 202)
    third = client.post(f"{PREFIX}/sessions/ws_rl/analyze", headers=auth_headers)
    assert third.status_code == 429
    assert third.headers.get("Retry-After")


def test_series_rate_limited_on_analysis_bucket(client, auth_headers):
    object.__setattr__(
        client.app.state.settings, "rate_limit_wearables_analysis_per_min", 2
    )
    url = (
        f"{PREFIX}/series?stream=hr_bpm"
        "&from=2026-12-08T20:00:00Z&to=2026-12-08T20:00:20Z"
    )
    assert client.get(url, headers=auth_headers).status_code == 200
    assert client.get(url, headers=auth_headers).status_code == 200
    third = client.get(url, headers=auth_headers)
    assert third.status_code == 429
    assert third.headers.get("Retry-After")


def test_series_absurd_epoch_is_400_not_500(client, auth_headers):
    res = client.get(
        f"{PREFIX}/series?stream=hr_bpm&from=999999999999999999999"
        "&to=2026-12-08T20:00:20Z",
        headers=auth_headers,
    )
    assert res.status_code == 400, res.text
    res_inf = client.get(
        f"{PREFIX}/series?stream=hr_bpm&from=1e999&to=2026-12-08T20:00:20Z",
        headers=auth_headers,
    )
    assert res_inf.status_code == 400, res_inf.text


def test_pending_marker_corrupt_timestamp_is_stale(db, tmp_path):
    """Unparseable pending timestamps are reclaimable, never fresh."""
    assert _pending_is_fresh("not-a-timestamp") is False
    assert _pending_is_fresh("") is False
    assert _pending_is_fresh(None) is False
    assert _pending_is_fresh("2999-01-01T00:00:00+00:00") is True

    anchor_utc = int(datetime(2026, 12, 8, 12, 0, tzinfo=UTC).timestamp() * 1000)
    _make_repo_session(
        db, tmp_path, "ws_pend_corrupt", anchor_utc=anchor_utc, tz_offset_min=0,
        chunks=[], started_at="2026-12-08T12:00:00+00:00",
    )
    db.execute(
        "INSERT INTO wearable_analysis_pending (session_id, user_id, pending_at) "
        "VALUES (?, ?, ?)",
        ("ws_pend_corrupt", "u1", "garbage"),
    )
    db.commit()
    assert is_analysis_pending(
        db, session_id="ws_pend_corrupt", user_id="u1"
    ) is False


# -- daily / trends / series / pagination --------------------------------------


def test_daily_trends_series_shapes(client, auth_headers):
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    tzinfo = ZoneInfo("America/New_York")
    target_day = datetime.now(tzinfo).date() - timedelta(days=2)
    target_iso = target_day.isoformat()
    anchor_dt = datetime(target_day.year, target_day.month, target_day.day, 1, 30, tzinfo=tzinfo)
    anchor_utc = int(anchor_dt.timestamp() * 1000)
    payload = _api_session(client, auth_headers, "ws_shapes", anchor_utc=anchor_utc, tz_offset_min=-300)
    anchor_ns = payload["anchor_elapsed_ns"]
    _put_api_chunk(client, auth_headers, "ws_shapes", "p0", 0,
                   _sine_ppg(anchor_ns, anchor_utc, n=800))
    hr = [_sample("heart_rate_bpm", float(i), [70.0 + i], anchor_ns, anchor_utc) for i in range(10)]
    _put_api_chunk(client, auth_headers, "ws_shapes", "h0", 0, hr)
    steps = [_sample("step_counter", float(i), [1000 + i * 10], anchor_ns, anchor_utc) for i in range(11)]
    _put_api_chunk(client, auth_headers, "ws_shapes", "s0", 0, steps)
    acc = [_sample("accelerometer", i * 0.1, [0.0, 0.0, 9.80665], anchor_ns, anchor_utc) for i in range(100)]
    _put_api_chunk(client, auth_headers, "ws_shapes", "a0", 0, acc)

    fresh = _poll_analysis(client, auth_headers, "ws_shapes")
    assert fresh["burst_rollup_count"] == 1

    daily = client.get(
        f"{PREFIX}/daily?from={target_iso}&to={target_iso}&tz=America/New_York", headers=auth_headers
    )
    assert daily.status_code == 200, daily.text
    body = daily.json()
    assert body["from_date"] == target_iso and body["to_date"] == target_iso
    assert len(body["days"]) == 1
    day = body["days"][0]
    assert day["date"] == target_iso and day["local_date"] == target_iso
    assert day["session_count"] == 1
    assert day["steps_delta"] == 100
    assert day["ppg_burst_n"] == 1
    # Raw duplicate columns are stripped at the API layer; parsed forms remain.
    assert "device_ids_json" not in day
    assert "body_json" not in day
    assert isinstance(day["device_ids"], list) and day["device_ids"]
    assert isinstance(day["body"], dict)

    trends = client.get(
        f"{PREFIX}/trends?metric=steps_delta&weeks=1&tz=America/New_York", headers=auth_headers
    )
    assert trends.status_code == 200, trends.text
    tb = trends.json()
    assert tb["metric"] == "steps_delta"
    assert len(tb["days"]) == 7
    by_date = {d["date"]: d["value"] for d in tb["days"]}
    assert by_date.get(target_iso) == 100

    # Columnar daily metrics beyond the original enum are accepted;
    # nightly RMSSD (body_json only, not a column) is not.
    for metric in (
        "sleep_efficiency",
        "sedentary_min",
        "light_min",
        "worn_min",
        "coverage_pct",
        "hrv_sdnn_ms",
    ):
        trend_res = client.get(
            f"{PREFIX}/trends?metric={metric}&weeks=1&tz=America/New_York",
            headers=auth_headers,
        )
        assert trend_res.status_code == 200, (metric, trend_res.text)
        trend_body = trend_res.json()
        assert trend_body["metric"] == metric
        assert len(trend_body["days"]) == 7
    assert (
        client.get(
            f"{PREFIX}/trends?metric=nightly_rmssd_ms", headers=auth_headers
        ).status_code
        == 422
    )

    anchor_utc_dt = anchor_dt.astimezone(UTC)
    series_from = anchor_utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    series_to = (anchor_utc_dt + timedelta(seconds=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    series = client.get(
        f"{PREFIX}/series?stream=hr_bpm&from={series_from}&to={series_to}&bucket_s=5&max_points=2000",
        headers=auth_headers,
    )
    assert series.status_code == 200, series.text
    sb = series.json()
    assert sb["stream"] == "hr_bpm"
    assert len(sb["points"]) <= 2000
    assert sb["points"] and 65.0 < sb["points"][0]["value"] < 80.0

    day_start = anchor_utc_dt.strftime("%Y-%m-%dT00:00:00Z")
    day_end = (anchor_utc_dt + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z")
    widened = client.get(
        f"{PREFIX}/series?stream=hr_bpm&from={day_start}&to={day_end}&bucket_s=1&max_points=10",
        headers=auth_headers,
    )
    assert widened.status_code == 200
    wb = widened.json()
    assert wb["bucket_s"] >= 8640
    assert len(wb["points"]) <= 10

    ppg_series = client.get(
        f"{PREFIX}/series?stream=ppg_filtered&from={series_from}&to={series_to}&bucket_s=5",
        headers=auth_headers,
    )
    assert ppg_series.status_code == 200, ppg_series.text
    assert ppg_series.json()["points"]

    acc_series = client.get(
        f"{PREFIX}/series?stream=acc_mag&from={anchor_utc // 1000}&to={anchor_utc // 1000 + 20}&bucket_s=5",
        headers=auth_headers,
    )
    assert acc_series.status_code == 200, acc_series.text
    acc_points = acc_series.json()["points"]
    assert acc_points and abs(acc_points[0]["value"] - 9.80665) < 0.01

    assert client.get(f"{PREFIX}/trends?metric=bogus", headers=auth_headers).status_code == 422
    assert client.get(f"{PREFIX}/daily?tz=Not/AZone", headers=auth_headers).status_code == 400
    assert client.get(
        f"{PREFIX}/series?stream=hr_bpm&from=2026-12-09T00:00:00Z&to=2026-12-08T00:00:00Z",
        headers=auth_headers,
    ).status_code == 400


def test_daily_range_over_366_days_rejected(client, auth_headers):
    over = client.get(
        f"{PREFIX}/daily?from=2024-01-01&to=2026-01-01", headers=auth_headers
    )
    assert over.status_code == 400, over.text
    # Computed-default end (today UTC) with a far-past ``from`` is also capped.
    over_default = client.get(f"{PREFIX}/daily?from=2020-01-01", headers=auth_headers)
    assert over_default.status_code == 400, over_default.text
    # Within-cap ranges (and the 30-day computed default) still succeed.
    within = client.get(
        f"{PREFIX}/daily?from=2026-01-01&to=2026-12-31", headers=auth_headers
    )
    assert within.status_code == 200, within.text
    default = client.get(f"{PREFIX}/daily", headers=auth_headers)
    assert default.status_code == 200, default.text


def test_sessions_pagination_backward_compat(client, auth_headers):
    for sid, started in (
        ("ws_page_a", "2026-12-01T00:00:00Z"),
        ("ws_page_b", "2026-12-08T00:00:00Z"),
        ("ws_page_c", "2026-12-09T00:00:00Z"),
    ):
        p = _api_session(client, auth_headers, sid, started_at=started,
                         anchor_utc=1767050000000)
        del p

    all_res = client.get(f"{PREFIX}/sessions", headers=auth_headers)
    assert all_res.status_code == 200
    assert len(all_res.json()["sessions"]) == 3  # old shape still works

    page = client.get(f"{PREFIX}/sessions?limit=2&offset=2", headers=auth_headers)
    assert page.status_code == 200
    assert len(page.json()["sessions"]) == 1
    assert page.json()["total"] == 3

    filtered = client.get(f"{PREFIX}/sessions?from=2026-12-05T00:00:00Z&status=recording",
                          headers=auth_headers)
    ids = {s["id"] for s in filtered.json()["sessions"]}
    assert ids == {"ws_page_b", "ws_page_c"}
    empty = client.get(f"{PREFIX}/sessions?status=completed", headers=auth_headers)
    assert empty.json()["sessions"] == []


# -- nightly job + backfill ------------------------------------------------------


def test_nightly_job_seed_dirty_recompute(db, tmp_path):
    created = ensure_wearables_daily_job(db, timezone="UTC")
    assert len(created) == 1
    assert ensure_wearables_daily_job(db, timezone="UTC") == []
    job = [j for j in db.execute("SELECT * FROM jobs").fetchall()
           if j["idempotency_key"] == DAILY_JOB_KEY]
    assert len(job) == 1 and job[0]["enabled"] == 1

    # A dirty day (daily row deleted) is recomputed by the job handler.
    anchor_utc = int(datetime(2026, 12, 8, 12, 0, tzinfo=UTC).timestamp() * 1000)
    anchor_ns = 5_000_000_000
    samples = _sine_ppg(anchor_ns, anchor_utc, n=800)
    chunks = [("ppg_raw", "p1", 0, _gzip_samples(samples), len(samples))]
    store_root, _ = _make_repo_session(
        db, tmp_path, "ws_nightly", anchor_utc=anchor_utc, tz_offset_min=0,
        chunks=chunks, started_at="2026-12-08T12:00:00+00:00",
    )
    analyze_and_persist(db, WearablesStore(store_root), session_id="ws_nightly", user_id="u1")
    db.execute("DELETE FROM wearable_daily_rollups")
    db.commit()
    result = run_wearables_daily_rollups(db)
    assert result["days_recomputed"] >= 1
    assert WearableDailyRollupRepo(db).get("u1", "2026-12-08", "UTC+00:00") is not None
    # Second run is a no-op for already-fresh days.
    assert run_wearables_daily_rollups(db)["days_recomputed"] == 0

    disabled = disable_wearables_daily_jobs(db)
    assert len(disabled) == 1
    assert disable_wearables_daily_jobs(db) == []


def test_backfill_cli_idempotent(tmp_path):
    db_path = tmp_path / "test.db"
    conn = connect_db(db_path)
    run_migrations(conn)
    try:
        anchor_utc = int(datetime(2026, 12, 8, 12, 0, tzinfo=UTC).timestamp() * 1000)
        anchor_ns = 5_000_000_000
        samples = _sine_ppg(anchor_ns, anchor_utc, n=800)
        store_root, _ = _make_repo_session(
            conn, tmp_path, "ws_backfill", anchor_utc=anchor_utc, tz_offset_min=0,
            chunks=[("ppg_raw", "p1", 0, _gzip_samples(samples), len(samples))],
            started_at="2026-12-08T12:00:00+00:00",
        )
    finally:
        conn.close()

    out1 = wearables_backfill(db_path=str(db_path), user_id="u1", wearables_dir=str(store_root))
    assert out1["sessions"] == 1 and out1["bursts"] == 1
    conn = connect_db(db_path)
    try:
        assert WearableDailyRollupRepo(conn).get("u1", "2026-12-08", "UTC+00:00") is not None
        n = conn.execute("SELECT COUNT(*) FROM wearable_burst_rollups").fetchone()[0]
    finally:
        conn.close()
    out2 = wearables_backfill(db_path=str(db_path), user_id="u1", wearables_dir=str(store_root),
                              since="2026-12-01")
    assert out2["sessions"] == 1
    conn = connect_db(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM wearable_burst_rollups").fetchone()[0] == n
    finally:
        conn.close()


# -- fragmented-night stitching at the daily rollup ---------------------------
#
# A night split across sessions (process death / reboot) scores as one sleep
# fragment per session summary. recompute_daily must stitch contiguous,
# non-overlapping fragments for the wake date into one daily sleep entry
# instead of keeping only the winning fragment.


def _stitch_ms(day, hour, minute=0):
    return int(datetime(2026, 12, day, hour, minute, tzinfo=UTC).timestamp() * 1000)


def _stitch_local(ms):
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _sleep_fragment(
    *,
    onset_ms,
    wake_ms,
    tst_min,
    spt_min,
    waso_min,
    awakenings,
    validity="ok",
    reason="ok",
    wear_fraction=0.95,
    acc_coverage=0.96,
):
    midpoint_ms = onset_ms + (wake_ms - onset_ms) // 2
    return {
        "sleep_tst_min": tst_min,
        "sleep_spt_min": spt_min,
        "sleep_efficiency": round(100.0 * tst_min / spt_min, 4),
        "waso_min": waso_min,
        "awakenings": awakenings,
        "sleep_onset_local": _stitch_local(onset_ms),
        "sleep_wake_local": _stitch_local(wake_ms),
        "sleep_midpoint_local": _stitch_local(midpoint_ms),
        "sleep_validity": validity,
        "sleep_reason": reason,
        "sleep_onset_utc_ms": onset_ms,
        "sleep_wake_utc_ms": wake_ms,
        "sleep_wear_fraction": wear_fraction,
        "sleep_acc_coverage": acc_coverage,
    }


def _seed_sleep_entries(db, tmp_path, specs):
    """One session + stored summary per (session_id, started_at, entry) spec.

    ``specs`` order/id/started_at need not follow sleep onset order: the
    daily recompute must sort fragments itself.
    """
    for idx, (session_id, started_at, entry) in enumerate(specs):
        anchor_utc = int(entry.get("sleep_onset_utc_ms") or _stitch_ms(8, 22))
        if idx == 0:
            _make_repo_session(
                db, tmp_path, session_id, anchor_utc=anchor_utc, tz_offset_min=0,
                chunks=[], started_at=started_at,
            )
        else:
            WearableSessionRepo(db).create(
                session_id=session_id,
                user_id="u1",
                device_id="dev1",
                device_pseudonym="pseudo",
                schema_version=1,
                app_version="1",
                firmware_fingerprint="fp",
                os_sdk=28,
                profile="eco_continuous",
                started_at=started_at,
                tz_offset_min=0,
                anchor_utc_ms=anchor_utc,
                anchor_elapsed_ns=5_000_000_000,
                streams=[],
                manifest={},
            )
            db.commit()
        summary = {
            "session_id": session_id,
            "computed_at": "2026-12-09T12:00:00+00:00",
            "chunk_count": 0,
            "body_by_date": {"2026-12-09": entry},
        }
        assert WearableAnalyticsRepo(db).upsert(user_id="u1", analysis=summary)
        db.commit()


def _recompute_wake_day(db):
    daily = recompute_daily(
        db, user_id="u1", local_date="2026-12-09", tz_name="UTC+00:00"
    )
    assert daily is not None
    return daily


def test_stitch_max_gap_constant_is_30_min():
    from app.modules.wearables.rollups import STITCH_MAX_GAP_MIN

    assert STITCH_MAX_GAP_MIN == 30.0


def test_stitched_two_contiguous_fragments_merge_at_daily_rollup(db, tmp_path):
    frag1 = _sleep_fragment(
        onset_ms=_stitch_ms(8, 23), wake_ms=_stitch_ms(9, 1),
        tst_min=110.0, spt_min=120.0, waso_min=10.0, awakenings=1,
        wear_fraction=0.95, acc_coverage=0.96,
    )
    # 10 min capture gap after frag1 ends (reboot/downtime), then frag2.
    frag2 = _sleep_fragment(
        onset_ms=_stitch_ms(9, 1, 10), wake_ms=_stitch_ms(9, 6),
        tst_min=280.0, spt_min=290.0, waso_min=10.0, awakenings=2,
        wear_fraction=0.99, acc_coverage=0.98,
    )
    # Same started_at + ids chosen so contributor order is frag2, then frag1:
    # stitching must sort by onset, not trust collection order.
    _seed_sleep_entries(db, tmp_path, [
        ("ws_stitch_a", "2026-12-08T22:00:00+00:00", frag2),
        ("ws_stitch_b", "2026-12-08T22:00:00+00:00", frag1),
    ])

    daily = _recompute_wake_day(db)
    assert daily["sleep_tst_min"] == 390.0  # sum of fragment TSTs
    # SPT spans first onset..last wake, including the 10 min stitch gap.
    assert daily["sleep_spt_min"] == 420.0
    # WASO is the sum of fragment WASOs: the gap is excluded from WASO too
    # (SPT - TST would be 30 here; the honest merged WASO is 20).
    assert daily["waso_min"] == 20.0
    assert daily["awakenings"] == 3  # sum; the stitch gap is not an awakening
    assert daily["sleep_efficiency"] == round(100.0 * 390.0 / 420.0, 4)
    assert daily["sleep_onset_local"] == frag1["sleep_onset_local"]
    assert daily["sleep_wake_local"] == frag2["sleep_wake_local"]
    # Midpoint recomputed over the merged span: 23:00 + 210 min = 02:30.
    assert daily["sleep_midpoint_local"].startswith("2026-12-09T02:30:00")
    # Stitched nights are never 'ok': continuity across the gap is unknown.
    assert daily["sleep_validity"] == "partial"
    assert "stitched_fragments" in daily["body"]["sleep_reason"]
    # SPT-weighted wear/coverage over the fragments.
    assert daily["body"]["sleep_wear_fraction"] == round(
        (0.95 * 120.0 + 0.99 * 290.0) / 410.0, 4
    )
    assert daily["body"]["sleep_acc_coverage"] == round(
        (0.96 * 120.0 + 0.98 * 290.0) / 410.0, 4
    )


def test_stitched_sleep_merges_light_evidence_across_fragments(db, tmp_path):
    frag1 = _sleep_fragment(
        onset_ms=_stitch_ms(8, 23), wake_ms=_stitch_ms(9, 1),
        tst_min=110.0, spt_min=120.0, waso_min=10.0, awakenings=1,
    )
    frag1.update(
        {
            "light_confirmed_sleep": True,
            "lights_out_utc_ms": _stitch_ms(8, 22, 50),
            "lights_on_utc_ms": _stitch_ms(9, 1, 0),
        }
    )
    frag2 = _sleep_fragment(
        onset_ms=_stitch_ms(9, 1, 10), wake_ms=_stitch_ms(9, 6),
        tst_min=280.0, spt_min=290.0, waso_min=10.0, awakenings=2,
    )
    frag2.update(
        {
            "light_confirmed_sleep": True,
            "lights_out_utc_ms": _stitch_ms(9, 1, 10),
            "lights_on_utc_ms": _stitch_ms(9, 6, 0),
        }
    )
    _seed_sleep_entries(db, tmp_path, [
        ("ws_light_1", "2026-12-08T23:00:00+00:00", frag1),
        ("ws_light_2", "2026-12-09T01:10:00+00:00", frag2),
    ])

    daily = _recompute_wake_day(db)
    assert daily["sleep_validity"] == "partial"
    body = daily["body"]
    assert body["light_confirmed_sleep"] is True
    assert body["lights_out_utc_ms"] == _stitch_ms(8, 22, 50)
    assert body["lights_on_utc_ms"] == _stitch_ms(9, 6, 0)


def test_stitched_sleep_light_evidence_from_later_fragment_only(db, tmp_path):
    frag1 = _sleep_fragment(
        onset_ms=_stitch_ms(8, 23), wake_ms=_stitch_ms(9, 1),
        tst_min=110.0, spt_min=120.0, waso_min=10.0, awakenings=1,
    )
    frag1.update(
        {
            "light_confirmed_sleep": None,
            "lights_out_utc_ms": None,
            "lights_on_utc_ms": None,
        }
    )
    frag2 = _sleep_fragment(
        onset_ms=_stitch_ms(9, 1, 10), wake_ms=_stitch_ms(9, 6),
        tst_min=280.0, spt_min=290.0, waso_min=10.0, awakenings=2,
    )
    frag2.update(
        {
            "light_confirmed_sleep": True,
            "lights_out_utc_ms": _stitch_ms(9, 1, 10),
            "lights_on_utc_ms": _stitch_ms(9, 6, 0),
        }
    )
    _seed_sleep_entries(db, tmp_path, [
        ("ws_light_later_1", "2026-12-08T23:00:00+00:00", frag1),
        ("ws_light_later_2", "2026-12-09T01:10:00+00:00", frag2),
    ])

    daily = _recompute_wake_day(db)
    body = daily["body"]
    assert body["light_confirmed_sleep"] is True
    assert body["lights_out_utc_ms"] == _stitch_ms(9, 1, 10)
    assert body["lights_on_utc_ms"] == _stitch_ms(9, 6, 0)


def test_daily_body_rollup_aggregates_body_v5_fields(db, tmp_path):
    tag_base = _stitch_ms(8, 22)
    entry1 = _sleep_fragment(
        onset_ms=_stitch_ms(8, 23), wake_ms=_stitch_ms(9, 1),
        tst_min=110.0, spt_min=120.0, waso_min=10.0, awakenings=1,
    )
    entry1.update(
        {
            "daylight_min": 30.0,
            "dark_windows": [
                {
                    "start_utc_ms": _stitch_ms(8, 23),
                    "end_utc_ms": _stitch_ms(9, 0),
                    "duration_min": 60.0,
                }
            ],
            "floors_est": 2,
            "elevation_gain_m": 5.5,
            "elevation_loss_m": 1.0,
            "pressure_hpa_median": 1013.0,
            "solo_hr_bpm_median": 70.0,
            "solo_hr_sample_count": 10,
            "solo_hr_bpm_min": 65.0,
            "solo_hr_bpm_max": 78.0,
            "ppg_vs_pah_hr_mae_bpm": 4.0,
            "light_confirmed_sleep": True,
            "lights_out_utc_ms": _stitch_ms(8, 22, 55),
            "lights_on_utc_ms": _stitch_ms(9, 0, 55),
            "tags": {
                "meal": {
                    "count": 1,
                    "timestamps_utc_ms": [tag_base + 600_000],
                },
                "sleep_start": {
                    "count": 1,
                    "timestamps_utc_ms": [tag_base],
                },
            },
        }
    )
    entry2 = _sleep_fragment(
        onset_ms=_stitch_ms(9, 1, 10), wake_ms=_stitch_ms(9, 6),
        tst_min=280.0, spt_min=290.0, waso_min=10.0, awakenings=2,
    )
    entry2.update(
        {
            "daylight_min": 45.0,
            "dark_windows": [
                {
                    "start_utc_ms": _stitch_ms(9, 0),
                    "end_utc_ms": _stitch_ms(9, 6),
                    "duration_min": 360.0,
                }
            ],
            "floors_est": 1,
            "elevation_gain_m": 3.0,
            "elevation_loss_m": 2.5,
            "pressure_hpa_median": 1015.0,
            "solo_hr_bpm_median": 80.0,
            "solo_hr_sample_count": 30,
            "solo_hr_bpm_min": 72.0,
            "solo_hr_bpm_max": 90.0,
            "ppg_vs_pah_hr_mae_bpm": 6.0,
            "light_confirmed_sleep": True,
            "lights_out_utc_ms": _stitch_ms(9, 1, 10),
            "lights_on_utc_ms": _stitch_ms(9, 6, 0),
            "tags": {
                "meal": {
                    "count": 2,
                    "timestamps_utc_ms": [
                        tag_base + 5_000,
                        tag_base + 700_000,
                    ],
                },
                "caffeine": {
                    "count": 1,
                    "timestamps_utc_ms": [tag_base + 100_000],
                },
            },
        }
    )
    _seed_sleep_entries(db, tmp_path, [
        ("ws_v5_1", "2026-12-08T23:00:00+00:00", entry1),
        ("ws_v5_2", "2026-12-09T01:10:00+00:00", entry2),
    ])

    daily = _recompute_wake_day(db)
    body = daily["body"]
    assert body["algorithm_version"] == "body-v5"
    assert body["daylight_min"] == pytest.approx(75.0)
    assert body["floors_est"] == 3
    assert body["elevation_gain_m"] == pytest.approx(8.5)
    assert body["elevation_loss_m"] == pytest.approx(3.5)
    assert body["pressure_hpa_median"] == pytest.approx(1014.0)
    assert body["solo_hr_bpm_median"] == pytest.approx(80.0)
    assert body["solo_hr_sample_count"] == 40
    assert body["solo_hr_bpm_min"] == pytest.approx(65.0)
    assert body["solo_hr_bpm_max"] == pytest.approx(90.0)
    assert body["ppg_vs_pah_hr_mae_bpm"] == pytest.approx(5.5)
    assert body["light_confirmed_sleep"] is True
    assert body["lights_out_utc_ms"] == _stitch_ms(8, 22, 55)
    assert body["lights_on_utc_ms"] == _stitch_ms(9, 6, 0)
    assert len(body["dark_windows"]) == 2
    assert body["dark_windows"][0]["start_utc_ms"] <= body["dark_windows"][1]["start_utc_ms"]
    assert body["tags"]["meal"]["count"] == 3
    assert body["tags"]["meal"]["timestamps_utc_ms"] == sorted(
        [
            tag_base + 5_000,
            tag_base + 600_000,
            tag_base + 700_000,
        ]
    )
    assert body["tags"]["caffeine"]["count"] == 1
    assert body["tags"]["sleep_start"]["count"] == 1


def test_stitched_three_fragment_chain_zero_and_30min_gaps(db, tmp_path):
    frag1 = _sleep_fragment(
        onset_ms=_stitch_ms(8, 23), wake_ms=_stitch_ms(9, 0, 30),
        tst_min=85.0, spt_min=90.0, waso_min=5.0, awakenings=0,
    )
    # onset == frag1 wake (0 min gap): contiguous, non-overlapping.
    frag2 = _sleep_fragment(
        onset_ms=_stitch_ms(9, 0, 30), wake_ms=_stitch_ms(9, 3),
        tst_min=140.0, spt_min=150.0, waso_min=10.0, awakenings=1,
    )
    # Exactly STITCH_MAX_GAP_MIN (30 min) after frag2: still stitchable.
    frag3 = _sleep_fragment(
        onset_ms=_stitch_ms(9, 3, 30), wake_ms=_stitch_ms(9, 6),
        tst_min=145.0, spt_min=150.0, waso_min=5.0, awakenings=1,
    )
    _seed_sleep_entries(db, tmp_path, [
        ("ws_chain_1", "2026-12-08T23:00:00+00:00", frag1),
        ("ws_chain_2", "2026-12-09T00:30:00+00:00", frag2),
        ("ws_chain_3", "2026-12-09T03:30:00+00:00", frag3),
    ])

    daily = _recompute_wake_day(db)
    assert daily["sleep_tst_min"] == 370.0
    assert daily["sleep_spt_min"] == 420.0  # 23:00..06:00 merged span
    assert daily["waso_min"] == 20.0
    assert daily["awakenings"] == 2
    assert daily["sleep_validity"] == "partial"
    assert "stitched_fragments" in daily["body"]["sleep_reason"]


def test_overlapping_fragments_fall_back_to_winner(db, tmp_path):
    # Same period scored twice (overlapping windows): never stitched. The
    # pre-existing winner rule applies (validity rank first, then SPT), so
    # the shorter 'ok' entry beats the longer 'partial' one, unchanged.
    partial_long = _sleep_fragment(
        onset_ms=_stitch_ms(8, 23), wake_ms=_stitch_ms(9, 7, 20),
        tst_min=450.0, spt_min=500.0, waso_min=50.0, awakenings=4,
        validity="partial", reason="tst_below_30min",
    )
    ok_short = _sleep_fragment(
        onset_ms=_stitch_ms(9, 1), wake_ms=_stitch_ms(9, 6),
        tst_min=290.0, spt_min=300.0, waso_min=10.0, awakenings=1,
    )
    _seed_sleep_entries(db, tmp_path, [
        ("ws_overlap_1", "2026-12-08T23:00:00+00:00", partial_long),
        ("ws_overlap_2", "2026-12-09T01:00:00+00:00", ok_short),
    ])

    daily = _recompute_wake_day(db)
    assert daily["sleep_tst_min"] == 290.0
    assert daily["sleep_spt_min"] == 300.0
    assert daily["sleep_validity"] == "ok"
    assert daily["body"]["sleep_reason"] == "ok"
    assert daily["sleep_onset_local"] == ok_short["sleep_onset_local"]
    assert daily["sleep_wake_local"] == ok_short["sleep_wake_local"]


def test_gap_over_30min_not_stitched_winner_preserved(db, tmp_path):
    frag1 = _sleep_fragment(
        onset_ms=_stitch_ms(8, 23), wake_ms=_stitch_ms(9, 1),
        tst_min=110.0, spt_min=120.0, waso_min=10.0, awakenings=1,
    )
    # 31 min gap: not contiguous, so no stitch. Both 'ok' -> longest SPT
    # (frag2) wins exactly as before stitching existed.
    frag2 = _sleep_fragment(
        onset_ms=_stitch_ms(9, 1, 31), wake_ms=_stitch_ms(9, 6, 21),
        tst_min=280.0, spt_min=290.0, waso_min=10.0, awakenings=2,
    )
    _seed_sleep_entries(db, tmp_path, [
        ("ws_gap_1", "2026-12-08T23:00:00+00:00", frag1),
        ("ws_gap_2", "2026-12-09T01:31:00+00:00", frag2),
    ])

    daily = _recompute_wake_day(db)
    assert daily["sleep_tst_min"] == 280.0
    assert daily["sleep_spt_min"] == 290.0
    assert daily["sleep_validity"] == "ok"
    assert daily["body"]["sleep_reason"] == "ok"


def test_single_sleep_fragment_preserved_exactly(db, tmp_path):
    frag = _sleep_fragment(
        onset_ms=_stitch_ms(8, 23), wake_ms=_stitch_ms(9, 6),
        tst_min=400.0, spt_min=420.0, waso_min=20.0, awakenings=2,
    )
    _seed_sleep_entries(db, tmp_path, [
        ("ws_single_sleep", "2026-12-08T23:00:00+00:00", frag),
    ])

    daily = _recompute_wake_day(db)
    assert daily["sleep_validity"] == "ok"  # no stitched downgrade
    assert daily["body"]["sleep_reason"] == "ok"
    assert daily["sleep_tst_min"] == frag["sleep_tst_min"]
    assert daily["sleep_spt_min"] == frag["sleep_spt_min"]
    assert daily["sleep_efficiency"] == frag["sleep_efficiency"]
    assert daily["waso_min"] == frag["waso_min"]
    assert daily["awakenings"] == frag["awakenings"]
    assert daily["sleep_onset_local"] == frag["sleep_onset_local"]
    assert daily["sleep_wake_local"] == frag["sleep_wake_local"]
    assert daily["sleep_midpoint_local"] == frag["sleep_midpoint_local"]
    assert daily["body"]["sleep_wear_fraction"] == frag["sleep_wear_fraction"]


def test_stitch_ignores_none_sleep_entries(db, tmp_path):
    # A contributor whose entry for the wake date carries no sleep window
    # (validity 'none', null metrics) is not a fragment and must not block
    # stitching the real fragments.
    frag1 = _sleep_fragment(
        onset_ms=_stitch_ms(8, 23), wake_ms=_stitch_ms(9, 1),
        tst_min=110.0, spt_min=120.0, waso_min=10.0, awakenings=1,
    )
    frag2 = _sleep_fragment(
        onset_ms=_stitch_ms(9, 1, 10), wake_ms=_stitch_ms(9, 6),
        tst_min=280.0, spt_min=290.0, waso_min=10.0, awakenings=2,
    )
    none_entry = {
        "sleep_tst_min": None,
        "sleep_spt_min": None,
        "sleep_efficiency": None,
        "waso_min": None,
        "awakenings": None,
        "sleep_onset_local": None,
        "sleep_wake_local": None,
        "sleep_midpoint_local": None,
        "sleep_validity": "none",
        "sleep_reason": "no_sustained_inactivity",
        "sleep_onset_utc_ms": None,
        "sleep_wake_utc_ms": None,
        "sleep_wear_fraction": None,
        "sleep_acc_coverage": None,
    }
    _seed_sleep_entries(db, tmp_path, [
        ("ws_none_1", "2026-12-08T23:00:00+00:00", frag1),
        ("ws_none_2", "2026-12-09T01:10:00+00:00", frag2),
        ("ws_none_3", "2026-12-09T08:00:00+00:00", none_entry),
    ])

    daily = _recompute_wake_day(db)
    assert daily["sleep_tst_min"] == 390.0
    assert daily["sleep_spt_min"] == 420.0
    assert daily["sleep_validity"] == "partial"
    assert "stitched_fragments" in daily["body"]["sleep_reason"]


def test_stitched_window_feeds_nightly_rmssd(db, tmp_path):
    # Nightly RMSSD recomputes from burst rows inside the sleep window.
    # Neither fragment alone holds >= 3 passing bursts in-window; pooled
    # over the merged window the night reaches 3, so a nightly value exists.
    frag1 = _sleep_fragment(
        onset_ms=_stitch_ms(8, 23), wake_ms=_stitch_ms(9, 1),
        tst_min=110.0, spt_min=120.0, waso_min=10.0, awakenings=1,
    )
    frag2 = _sleep_fragment(
        onset_ms=_stitch_ms(9, 1, 10), wake_ms=_stitch_ms(9, 6),
        tst_min=280.0, spt_min=290.0, waso_min=10.0, awakenings=2,
    )
    _seed_sleep_entries(db, tmp_path, [
        ("ws_night_1", "2026-12-08T23:00:00+00:00", frag1),
        ("ws_night_2", "2026-12-09T01:10:00+00:00", frag2),
    ])

    def _burst_row(session_id, start_ms):
        return {
            "session_id": session_id,
            "start_utc_ms": start_ms,
            "end_utc_ms": start_ms + 20_000,
            "hr_bpm": 60.0,
            "hrv_rmssd_ms": 50.0,
            "hrv_sdnn_ms": 20.0,
            "ibi_count": 30,
            "ibi_count_raw": 30,
            "ppg_sqi": 0.9,
            "fs_hz": 100.0,
            "n_samples": 2000,
            "source": "ppg",
            "merge_json": {
                "quality_tier": "pass",
                "quality_reasons": [],
                "hr_bpm_raw": 60.0,
                "hr_bpm_gated": 60.0,
                "hrv_rmssd_ms_gated": 50.0,
                "acc_rms_g": 0.02,
                "acc_enmo_mg": 20.0,
            },
            "pipeline_ver": "rollup-v1",
        }

    WearableBurstRollupRepo(db).upsert_many(
        [
            _burst_row("ws_night_1", _stitch_ms(8, 23, 10)),
            _burst_row("ws_night_1", _stitch_ms(8, 23, 20)),
            _burst_row("ws_night_2", _stitch_ms(9, 2)),
        ],
        user_id="u1",
        device_id="dev1",
    )
    db.commit()

    daily = _recompute_wake_day(db)
    assert daily["sleep_validity"] == "partial"  # stitched, sanity
    assert daily["body"]["nightly_n"] == 3
    assert daily["body"]["nightly_rmssd_ms"] is not None
    assert abs(daily["body"]["nightly_rmssd_ms"] - 50.0) < 0.011


def test_stitch_minimal_fragment_entries_without_optional_fields(db, tmp_path):
    # Stored entries carrying only validity/SPT/TST/onset/wake (no local
    # strings, WASO, awakenings or wear fractions) still stitch: WASO is
    # derived per fragment as SPT - TST, awakenings sum the recorded
    # counts (none), and local onset/wake/midpoint are recomputed.
    frag1 = {
        "sleep_validity": "ok",
        "sleep_spt_min": 120.0,
        "sleep_tst_min": 110.0,
        "sleep_onset_utc_ms": _stitch_ms(8, 23),
        "sleep_wake_utc_ms": _stitch_ms(9, 1),
    }
    frag2 = {
        "sleep_validity": "ok",
        "sleep_spt_min": 290.0,
        "sleep_tst_min": 280.0,
        "sleep_onset_utc_ms": _stitch_ms(9, 1, 10),
        "sleep_wake_utc_ms": _stitch_ms(9, 6),
    }
    _seed_sleep_entries(db, tmp_path, [
        ("ws_min_1", "2026-12-08T23:00:00+00:00", frag1),
        ("ws_min_2", "2026-12-09T01:10:00+00:00", frag2),
    ])

    daily = _recompute_wake_day(db)
    assert daily["sleep_tst_min"] == 390.0
    assert daily["sleep_spt_min"] == 420.0
    assert daily["waso_min"] == 20.0  # (120-110) + (290-280)
    assert daily["awakenings"] == 0
    assert daily["sleep_validity"] == "partial"
    assert daily["sleep_onset_local"].startswith("2026-12-08T23:00:00")
    assert daily["sleep_wake_local"].startswith("2026-12-09T06:00:00")
    assert daily["sleep_midpoint_local"].startswith("2026-12-09T02:30:00")


def test_body_v4_daily_rollup_walk_cadence_sleep_sedentary_and_hrv_gating(db, tmp_path):
    # Combined end-to-end daily rollup regression:
    # - 14 zero-step sitting min + 10 walking min (~104 spm, 1039 steps)
    # - Walking PPG burst rejected -> session & daily HRV stay None
    # - Sleep night does not leak into sedentary_min / sedentary_bout_min
    anchor_utc = _stitch_ms(22, 23, 0)  # 2026-12-22T23:00Z
    anchor_ns = 5_000_000_000
    # 7h still sleep (23:00 -> 06:00 on 2026-12-23) + 14m still sitting
    # (06:00..06:14) + 10m walking (06:14..06:24)
    acc = []
    # 7h sleep at 1 Hz (30 samples / 30s epoch)
    for t in range(7 * 3600):
        acc.append(_sample("accelerometer", float(t), [0.0, 0.0, 9.80665], anchor_ns, anchor_utc))
    # 14m sitting awake (alternating +/-0.4 g x-tilt so dba_rms > 80, enmo ~30 mg < 50)
    tilt = 0.4 * 9.80665
    z_sit = math.sqrt((1.03 * 9.80665) ** 2 - tilt**2)
    base_sit = 7 * 3600
    for i in range(14 * 60):
        x = tilt if i % 2 == 0 else -tilt
        acc.append(_sample("accelerometer", float(base_sit + i), [x, 0.0, z_sit], anchor_ns, anchor_utc))
    # 10m walking at 20 Hz with strong 0.88 Hz arm swing + high ENMO (> 110 mg)
    base_walk = base_sit + 14 * 60
    for i in range(10 * 60 * 20):
        ts = base_walk + i * 0.05
        swing = 4.5 * math.sin(2 * math.pi * 0.88 * (ts - base_walk))
        acc.append(_sample("accelerometer", ts, [swing, 0.0, 12.5 + swing], anchor_ns, anchor_utc))

    # Walking PPG burst (20 s inside walk) dominated by 0.88 Hz arm swing + 135 bpm HR
    ppg = []
    for i in range(2000):
        ts = base_walk + i * 0.01
        val = (
            520_000.0
            + 9000.0 * math.sin(2 * math.pi * 0.88 * (ts - base_walk))
            + 3000.0 * math.sin(2 * math.pi * 2.25 * (ts - base_walk))
        )
        ppg.append(_sample("ppg_raw", ts, [round(val, 2)], anchor_ns, anchor_utc))

    # Step counter: 0 through sleep + sitting, then 1,039 steps over 10 walk minutes
    steps = [_sample("step_counter", 0.0, [0], anchor_ns, anchor_utc)]
    per_min = [100, 104, 105, 104, 106, 103, 104, 105, 104, 104]
    cum = 0
    for idx_m, inc in enumerate(per_min):
        cum += inc
        steps.append(_sample("step_counter", float(base_walk + idx_m * 60 + 30), [cum], anchor_ns, anchor_utc))

    offbody = [
        _sample("offbody_detect", float(t), [1.0], anchor_ns, anchor_utc)
        for t in range(0, base_walk + 10 * 60 + 1, 600)
    ]
    chunks = [
        ("accelerometer", "a1", 0, _gzip_samples(acc), len(acc)),
        ("ppg_raw", "p1", 0, _gzip_samples(ppg), len(ppg)),
        ("step_counter", "s1", 0, _gzip_samples(steps), len(steps)),
        ("offbody_detect", "o1", 0, _gzip_samples(offbody), len(offbody)),
    ]
    store_root, _ = _make_repo_session(
        db,
        tmp_path,
        "ws_v4_daily",
        anchor_utc=anchor_utc,
        tz_offset_min=0,
        chunks=chunks,
        started_at="2026-12-22T23:00:00+00:00",
    )
    summary = analyze_and_persist(
        db, WearablesStore(store_root), session_id="ws_v4_daily", user_id="u1"
    )
    assert summary["body_algorithm_version"] == "body-v5"
    assert summary["hr_bpm_est"] is None
    assert summary["hrv_rmssd_ms"] is None
    assert summary["ibi_count"] == 0
    assert summary["hrv_rmssd_ms_ppg_raw"] is not None

    daily23 = WearableDailyRollupRepo(db).get("u1", "2026-12-23", "UTC+00:00")
    assert daily23 is not None
    assert daily23["algorithm_version"] == "body-v5"
    assert daily23["sleep_validity"] == "ok"
    assert daily23["sleep_tst_min"] == pytest.approx(420.0, abs=5.0)
    # Only the 14 sitting minutes count as sedentary; the 6h on Dec 23 sleep is excluded.
    assert daily23["sedentary_min"] == pytest.approx(14.0, abs=1.0)
    assert daily23["body"]["sedentary_bout_min"] == 0
    assert daily23["steps_delta"] == 1039
    assert daily23["body"]["cadence_steps_min"] == pytest.approx(104.0, abs=1.0)
    assert daily23["hrv_rmssd_ms"] is None
    assert daily23["hrv_sdnn_ms"] is None

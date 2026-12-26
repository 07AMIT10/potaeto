"""Unit regression tests for wearable DSP processing and analytics cache keys."""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import math
import os
import random
import subprocess
import sys
from types import SimpleNamespace

import pytest

import app.modules.wearables.processing as processing_module
from app.db.repositories.devices import DeviceRepo
from app.db.repositories.users import UserRepo
from app.modules.wearables.repo import WearableChunkRepo, WearableSessionRepo
from app.modules.wearables.processing import (
    MAX_PPG_FS_HZ,
    MIN_PPG_FS_HZ,
    OFFBODY_STATE_HOLD_MAX_SEC,
    _analyze_ppg_burst,
    _burst_metrics,
    _burst_segments,
    _clean_ibis,
    _compute_summary_legacy,
    _gated_session_hrv_fields,
    _read_chunk,
    analyze_ppg_signal,
    chunk_fingerprint,
    compute_session_analysis,
    compute_session_analysis_with_rollups,
    estimate_sample_rate,
    local_date_str,
    merge_sums_from_ibis,
    motion_cancel_ppg_spectral_notch,
)
from app.modules.wearables.store import WearablesStore


def _ppg_wave(
    n: int,
    *,
    fs: float = 100.0,
    bpm: float = 75.0,
    t0: float = 0.0,
    dc: float = 500_000.0,
    amp: float = 3000.0,
) -> tuple[list[float], list[float]]:
    times = [t0 + i / fs for i in range(n)]
    vals = [dc + amp * math.sin(2 * math.pi * (bpm / 60.0) * (t - t0)) for t in times]
    return times, vals


def test_sample_rate_uses_median_delta_and_is_clamped():
    # 100 regular intervals plus 20 tightly clustered samples: the span-based
    # estimate is ~118 Hz, the median-delta estimate stays at the true 100 Hz.
    clustered = [i * 0.01 for i in range(100)] + [
        0.99 + (i + 1) * 0.001 for i in range(20)
    ]
    assert estimate_sample_rate(clustered) == pytest.approx(100.0)

    # Duplicate timestamps contribute no delta at all.
    assert estimate_sample_rate([0.0, 0.0, 0.01, 0.01, 0.02]) == pytest.approx(100.0)

    assert estimate_sample_rate([i * 0.0001 for i in range(100)]) == MAX_PPG_FS_HZ
    assert estimate_sample_rate([i * 5.0 for i in range(100)]) == MIN_PPG_FS_HZ
    assert estimate_sample_rate([1.0, 1.0, 1.0]) == MIN_PPG_FS_HZ

    times, vals = _ppg_wave(100)
    times += [times[-1] + (i + 1) * 0.001 for i in range(20)]
    vals += vals[:20]
    assert _analyze_ppg_burst(times, vals)["fs_hz"] == pytest.approx(100.0)


def test_short_burst_leaves_no_zero_filled_tail():
    times1, vals1 = _ppg_wave(200)
    times2 = [5.0 + i * 0.01 for i in range(10)]
    vals2 = [500_000.0 for _ in times2]

    res = analyze_ppg_signal(times1 + times2, vals1 + vals2)

    assert res["ppg_bursts"] == 2
    assert res["ppg_bursts_analyzed"] == 1
    assert len(res["filtered"]) == 200
    assert len(res["filtered_times_s"]) == 200
    assert max(res["filtered_times_s"]) < 5.0


def test_nonfinite_samples_are_dropped_and_counted():
    times, vals = _ppg_wave(400)
    bad_times = [float("nan"), float("inf"), 5.0]
    bad_vals = [float("-inf"), float("nan"), float("inf")]
    mixed_times = times[:150] + bad_times + times[150:]
    mixed_vals = vals[:150] + bad_vals + vals[150:]

    res = analyze_ppg_signal(mixed_times, mixed_vals)

    assert res["nonfinite_samples"] == 3
    assert len(res["filtered_times_s"]) == 400
    assert all(math.isfinite(value) for value in res["filtered"])
    assert res["hr_bpm_est"] is not None


def test_burst_segmentation_sorts_and_ignores_non_positive_deltas():
    # Equal timestamps never start a new burst; a real gap does.
    assert _burst_segments([0.0, 0.01, 0.01, 0.02, 5.0, 5.01]) == [(0, 4), (4, 6)]

    times1, vals1 = _ppg_wave(200)
    times2 = [100.0 + i * 0.01 for i in range(200)]
    vals2 = [
        500_000.0 + 3000.0 * math.sin(2 * math.pi * 1.25 * (t - 100.0)) for t in times2
    ]
    pairs = list(zip(times1 + times2, vals1 + vals2, strict=True))
    random.Random(7).shuffle(pairs)

    res = analyze_ppg_signal([p[0] for p in pairs], [p[1] for p in pairs])

    assert res["ppg_bursts"] == 2
    assert res["ppg_bursts_analyzed"] == 2
    assert res["filtered_times_s"] == sorted(res["filtered_times_s"])
    assert res["hr_bpm_est"] is not None
    assert 70.0 <= res["hr_bpm_est"] <= 80.0


def test_ppg_bursts_counts_detected_bursts_and_reports_analyzed():
    times1, vals1 = _ppg_wave(120)
    times2 = [10.0 + i * 0.01 for i in range(30)]
    vals2 = [500_000.0 for _ in times2]

    res = analyze_ppg_signal(times1 + times2, vals1 + vals2)

    assert res["ppg_bursts"] == 2
    assert res["ppg_bursts_analyzed"] == 1
    # A single short fragment is still one detected burst, zero analyzed.
    short = analyze_ppg_signal(times2, vals2)
    assert short["ppg_bursts"] == 1
    assert short["ppg_bursts_analyzed"] == 0


def test_ibi_count_uses_one_cleaned_set_on_every_path():
    assert _clean_ibis([]) == []
    assert _clean_ibis([800.0, 810.0, 790.0, 2000.0, 805.0]) == [
        800.0,
        810.0,
        790.0,
        805.0,
    ]
    # Too few intervals to judge: the raw set is kept.
    assert _clean_ibis([800.0, 2000.0]) == [800.0, 2000.0]

    times, vals = _ppg_wave(1200)
    clean = analyze_ppg_signal(times, vals)
    assert clean["ibi_count"] == clean["ibi_count_raw"]

    # A delayed beat creates an ectopic IBI that the shared cleanup rejects.
    t_a, v_a = _ppg_wave(400)
    t_b, v_b = _ppg_wave(400, t0=t_a[-1] + 0.4)
    t_c, v_c = _ppg_wave(400, t0=t_b[-1] + 0.01)
    ectopic = analyze_ppg_signal(t_a + t_b + t_c, v_a + v_b + v_c)
    assert ectopic["ibi_count_raw"] > ectopic["ibi_count"]
    assert 70.0 <= ectopic["hr_bpm_est"] <= 80.0


def test_chunk_fingerprint_tracks_receipts_and_files(tmp_path):
    path = tmp_path / "chunk.ndjson.gz"
    path.write_bytes(b"one")
    chunk = SimpleNamespace(
        stream="ppg_raw",
        sequence=0,
        chunk_id="chk_0",
        sha256="a" * 64,
        rel_path=path.name,
    )
    first = chunk_fingerprint(tmp_path, [chunk])
    assert chunk_fingerprint(tmp_path, [chunk]) == first

    path.write_bytes(b"two-two")  # replaced file, identical DB receipt
    second = chunk_fingerprint(tmp_path, [chunk])
    assert second != first

    path.unlink()  # missing file
    third = chunk_fingerprint(tmp_path, [chunk])
    assert third not in (first, second)

    other = SimpleNamespace(**{**chunk.__dict__, "chunk_id": "chk_1"})
    assert chunk_fingerprint(tmp_path, [chunk, other]) != third


# ---------------------------------------------------------------------------
# Streaming session processing: equivalence with the legacy computation,
# corrupt-chunk isolation, ignored streams, and a bounded-memory RSS check.
# ---------------------------------------------------------------------------

_ANCHOR_NS = 5_000_000_000
_ANCHOR_UTC = 1_765_195_200_000


def _sample(stream: str, t_s: float, x) -> dict[str, object]:
    return {
        "v": 1,
        "s": stream,
        "t": _ANCHOR_NS + int(t_s * 1e9),
        "u": _ANCHOR_UTC + int(t_s * 1000),
        "a": 3,
        "x": x,
        "q": 0,
    }


def _gzip_lines(lines: list[str]) -> bytes:
    return gzip.compress(("\n".join(lines) + "\n").encode("utf-8"))


def _gzip_samples(samples: list[dict[str, object]]) -> bytes:
    return _gzip_lines([json.dumps(s) for s in samples])


def _make_session(db, tmp_path, session_id: str, chunks):
    """Create a file-backed session; chunks are (stream, id, seq, payload, n)."""
    if UserRepo(db).get("u1") is None:
        UserRepo(db).create("u1", user_id="u1")
    if DeviceRepo(db).get("dev1") is None:
        DeviceRepo(db).create("u1", "hash", device_id="dev1")
    WearableSessionRepo(db).create(
        session_id=session_id,
        user_id="u1",
        device_id="dev1",
        device_pseudonym="pseudo",
        schema_version=1,
        app_version="1",
        firmware_fingerprint="fp",
        os_sdk=28,
        profile="profile",
        started_at="2026-12-08T12:00:00Z",
        tz_offset_min=0,
        anchor_utc_ms=_ANCHOR_UTC,
        anchor_elapsed_ns=_ANCHOR_NS,
        streams=[],
        manifest={},
    )
    store_root = tmp_path / "store"
    paths = {}
    for stream, chunk_id, sequence, payload, n in chunks:
        rel_path = f"{stream}/{chunk_id}.ndjson.gz"
        path = store_root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        paths[chunk_id] = path
        WearableChunkRepo(db).add(
            session_id=session_id,
            chunk_id=chunk_id,
            user_id="u1",
            stream=stream,
            sequence=sequence,
            sample_count=n,
            byte_size=len(payload),
            uncompressed_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
            first_elapsed_ns=None,
            last_elapsed_ns=None,
            first_utc_ms=None,
            last_utc_ms=None,
            rel_path=rel_path,
        )
    db.commit()
    return store_root, paths


def _assert_matches_legacy(db, store_root, session_id: str):
    """Streaming summary must equal the legacy summary (modulo timestamp)."""
    store = WearablesStore(store_root)
    new = compute_session_analysis(db, store, session_id=session_id, user_id="u1")
    rows = WearableChunkRepo(db).list(session_id, "u1")
    old = _compute_summary_legacy(
        store_root, rows, session_id=session_id, anchor_ns=_ANCHOR_NS
    )
    new.pop("computed_at")
    old.pop("computed_at")
    assert new == old
    return new


def test_streaming_summary_matches_legacy_on_mixed_session(db, tmp_path):
    rng = random.Random(42)
    # PPG burst A spans two contiguous chunks; burst B has nonfinite samples;
    # a short fragment is detected but not analyzed.
    ppg_a = [
        _sample("ppg_raw", i * 0.01, [520_000 + 3500 * math.sin(2 * math.pi * 1.25 * i * 0.01)])
        for i in range(1200)
    ]
    ppg_b = [
        _sample("ppg_raw", 200 + i * 0.01, [520_000 + 3500 * math.sin(2 * math.pi * 1.25 * i * 0.01)])
        for i in range(800)
    ]
    ppg_b[10] = _sample("ppg_raw", 200.1, [float("inf")])
    ppg_b[20] = _sample("ppg_raw", 200.2, [float("nan")])
    ppg_short = [_sample("ppg_raw", 500 + i * 0.01, [520_000.0]) for i in range(30)]
    acc = [
        _sample(
            "accelerometer",
            i * 0.02,
            [rng.uniform(-2, 2), rng.uniform(-2, 2), 9.8 + rng.uniform(-1, 1)],
        )
        for i in range(900)
    ]
    acc[5] = _sample("accelerometer", 0.1, [1.0, 2.0])  # too short for magnitude
    hr = [_sample("heart_rate_bpm", i * 0.5, [60 + rng.uniform(0, 40)]) for i in range(300)]
    hr[3] = _sample("heart_rate_bpm", 1.5, [0])
    hr[4] = _sample("heart_rate_bpm", 2.0, [-5])
    steps = [_sample("step_counter", float(i), [1000 + i * 3]) for i in range(50)]
    loc = [_sample("location", float(i), [10.0 + i * 0.0001, 20.0 + i * 0.0001]) for i in range(250)]
    pres = [_sample("pressure", i * 0.1, [1000 + rng.uniform(-5, 5)]) for i in range(300)]
    marker_no_x = {
        "v": 1,
        "s": "event_marker",
        "t": _ANCHOR_NS + 4_000_000_000,
        "u": _ANCHOR_UTC + 4000,
        "a": 3,
        "q": 2,
    }
    gyro = [_sample("gyroscope", i * 0.01, [1.0, 2.0, 3.0]) for i in range(100)]
    chunks = [
        ("ppg_raw", "ppg1", 0, _gzip_samples(ppg_a[:600]), 600),
        ("ppg_raw", "ppg2", 1, _gzip_samples(ppg_a[600:]), 600),
        ("ppg_raw", "ppg3", 2, _gzip_samples(ppg_b), 800),
        ("ppg_raw", "ppg4", 3, _gzip_samples(ppg_short), 30),
        ("accelerometer", "acc1", 0, _gzip_samples(acc[:500]), 500),
        ("accelerometer", "acc2", 1, _gzip_samples(acc[500:]), 400),
        ("heart_rate_bpm", "hr1", 0, _gzip_samples(hr), 300),
        ("step_counter", "st1", 0, _gzip_samples(steps), 50),
        ("location", "loc1", 0, _gzip_samples(loc), 250),
        ("pressure", "pr1", 0, _gzip_samples(pres), 300),
        (
            "event_marker",
            "mk1",
            0,
            _gzip_samples(
                [
                    _sample("event_marker", 2.0, [7, 42]),
                    _sample("event_marker", 3.0, [9]),
                    marker_no_x,
                ]
            ),
            3,
        ),
        ("gyroscope", "gy1", 0, _gzip_samples(gyro), 100),
    ]
    store_root, _paths = _make_session(db, tmp_path, "ws_stream_eq", chunks)
    summary = _assert_matches_legacy(db, store_root, "ws_stream_eq")
    assert summary["stream_counts"]["gyroscope"] == 100
    assert summary["ppg_bursts"] == 3
    assert summary["ppg_bursts_analyzed"] == 2
    assert summary["ppg_nonfinite_samples"] == 2
    # Every capped series sits exactly at its old cap (stride picks identical).
    assert len(summary["series"]["ppg_filtered"]) == 400
    assert len(summary["series"]["hr_bpm"]) == 200
    assert len(summary["series"]["acc_mag"]) == 360
    assert len(summary["series"]["pressure"]) == 200
    assert len(summary["series"]["location"]) == 200


def test_streaming_corrupt_chunks_are_isolated(db, tmp_path):
    good = [
        _sample("ppg_raw", i * 0.01, [520_000 + 3500 * math.sin(2 * math.pi * 1.25 * i * 0.01)])
        for i in range(800)
    ]
    bad_json_lines = [
        json.dumps(_sample("ppg_raw", 100.0, [1.0])),
        "{not json",
        json.dumps(_sample("ppg_raw", 100.02, [2.0])),
    ]
    trunc = _gzip_samples(
        [_sample("accelerometer", i * 0.02, [0, 0, 9.8]) for i in range(100)]
    )[:20]
    chunks = [
        ("ppg_raw", "good", 0, _gzip_samples(good), 800),
        ("ppg_raw", "badgz", 1, b"not gzip", 0),
        ("ppg_raw", "badutf", 2, gzip.compress(b'{"t": 1, "x": [1]}\n\xff\xfe\n'), 0),
        ("ppg_raw", "badjson", 3, _gzip_lines(bad_json_lines), 3),
        ("accelerometer", "nondict", 0, gzip.compress(b"[1, 2, 3]\n"), 1),
        ("accelerometer", "notime", 1, gzip.compress(b'{"x": [1, 2, 3]}\n'), 1),
        ("accelerometer", "trunc", 2, trunc, 100),
        ("pressure", "gone", 0, _gzip_samples([_sample("pressure", 0.0, [1000.0])]), 1),
        ("gyroscope", "empty", 0, gzip.compress(b"\n\n"), 0),
    ]
    store_root, paths = _make_session(db, tmp_path, "ws_stream_corrupt", chunks)
    paths["gone"].unlink()
    summary = _assert_matches_legacy(db, store_root, "ws_stream_corrupt")
    assert summary["chunks_used"] == 2  # good + empty
    assert summary["chunks_missing"] == 1
    assert summary["chunks_failed"] == 6
    assert summary["stream_counts"] == {"ppg_raw": 800}
    # The lone 8 s burst has <15 IBIs (tier low for RMSSD), so there is no
    # tier-pass burst: gated hr_bpm_est is null, raw PPG value preserved.
    assert summary["hr_bpm_est"] is None
    assert summary["hr_bpm_est_ppg_raw"] == 75.0


def test_streaming_ignored_streams_counted_not_retained(db, tmp_path):
    chunks = []
    for idx, stream in enumerate(["battery_level", "custom_sensor"]):
        samples = [_sample(stream, i * 0.01, [1.0, 2.0, 3.0]) for i in range(25)]
        chunks.append((stream, f"ig{idx}", 0, _gzip_samples(samples), 25))
    store_root, paths = _make_session(db, tmp_path, "ws_stream_ignored", chunks)
    summary = _assert_matches_legacy(db, store_root, "ws_stream_ignored")
    assert summary["stream_counts"] == {
        "battery_level": 25,
        "custom_sensor": 25,
    }
    # Structurally not retained: the per-chunk buffer for an ignored stream
    # is empty while its validated sample count is still reported.
    row = next(
        r
        for r in WearableChunkRepo(db).list("ws_stream_ignored", "u1")
        if r.stream == "battery_level"
    )
    status, buffer, count = _read_chunk(store_root, row)
    assert status == "used"
    assert buffer == []
    assert count == 25
    assert paths["ig0"].is_file()


def test_streaming_raw_ppg_fallback_and_hw_median_preserved(db, tmp_path):
    ppg = [_sample("ppg_raw", i * 0.01, [500_000.0 + i]) for i in range(30)]
    ppg.append(_sample("ppg_raw", 0.31, [float("inf")]))
    hr = [_sample("heart_rate_bpm", float(i), [70.0 + i]) for i in range(10)]
    chunks = [
        ("ppg_raw", "p1", 0, _gzip_samples(ppg), len(ppg)),
        ("heart_rate_bpm", "h1", 0, _gzip_samples(hr), len(hr)),
    ]
    store_root, _paths = _make_session(db, tmp_path, "ws_stream_rawfb", chunks)
    summary = _assert_matches_legacy(db, store_root, "ws_stream_rawfb")
    assert summary["ppg_bursts"] == 1
    assert summary["ppg_bursts_analyzed"] == 0
    assert summary["ppg_nonfinite_samples"] == 1
    assert len(summary["series"]["ppg_filtered"]) == 31
    # No tier-pass burst (PPG has no HR at all): the hardware median no
    # longer leaks into hr_bpm_est; it remains in its clearly-named field.
    assert summary["hr_bpm_est"] is None
    assert summary["hr_bpm_est_ppg_raw"] is None
    assert summary["hw_hr_median_bpm"] == 74.5  # median of 70..79


def test_streaming_out_of_order_small_session_matches_legacy(db, tmp_path):
    steps_late = [
        _sample("step_counter", 100.0, [2000]),
        _sample("step_counter", 101.0, [2100]),
    ]
    steps_early = [
        _sample("step_counter", 0.0, [1000]),
        _sample("step_counter", 1.0, [1100]),
    ]
    loc_late = [_sample("location", 101.0, [10.001, 20.0])]
    loc_early = [
        _sample("location", 0.0, [10.0, 20.0]),
        _sample("location", 1.0, [10.0005, 20.0]),
    ]
    chunks = [
        ("step_counter", "s_late", 0, _gzip_samples(steps_late), 2),
        ("step_counter", "s_early", 1, _gzip_samples(steps_early), 2),
        ("location", "l_late", 0, _gzip_samples(loc_late), 1),
        ("location", "l_early", 1, _gzip_samples(loc_early), 2),
    ]
    store_root, _paths = _make_session(db, tmp_path, "ws_stream_ooo", chunks)
    summary = _assert_matches_legacy(db, store_root, "ws_stream_ooo")
    assert summary["steps_delta"] == 1100
    assert summary["gps_distance_m"] is not None


def test_offbody_state_hold_capped_at_30min_streaming_and_legacy(db, tmp_path):
    # One on-body reading held across a 1 h gap (and a 1 h tail to the
    # session end) accrues only the 30 min cap each time: 2 x 1800 s worn.
    assert OFFBODY_STATE_HOLD_MAX_SEC == 1800.0
    offbody = [
        _sample("offbody_detect", 0.0, [1.0]),
        _sample("offbody_detect", 3600.0, [1.0]),
    ]
    acc = [
        _sample("accelerometer", float(t), [0.0, 0.0, 9.80665])
        for t in range(0, 7201, 60)
    ]
    chunks = [
        ("offbody_detect", "o1", 0, _gzip_samples(offbody), len(offbody)),
        ("accelerometer", "a1", 0, _gzip_samples(acc), len(acc)),
    ]
    store_root, _paths = _make_session(db, tmp_path, "ws_offbody_cap", chunks)
    summary = _assert_matches_legacy(db, store_root, "ws_offbody_cap")
    assert summary["worn_min"] == pytest.approx(60.0)


def test_session_steps_delta_reboot_aware_mid_session_reset(db, tmp_path):
    # Counter: 1000 -> 1100 -> 50 (reboot: increment is the 50 reading
    # itself) -> 150. Reboot-aware sum = 100 + 50 + 100 = 250, whereas the
    # old naive last-first clamped at 0. Session total must equal the sum
    # of per-date increments.
    steps = [
        _sample("step_counter", 0.0, [1000]),
        _sample("step_counter", 1.0, [1100]),
        _sample("step_counter", 2.0, [50]),
        _sample("step_counter", 3.0, [150]),
    ]
    chunks = [("step_counter", "s1", 0, _gzip_samples(steps), len(steps))]
    store_root, _paths = _make_session(db, tmp_path, "ws_steps_reboot", chunks)
    summary = _assert_matches_legacy(db, store_root, "ws_steps_reboot")
    assert summary["steps_delta"] == 250
    per_date_total = sum(
        v["steps_delta"] or 0 for v in summary["activity_by_date"].values()
    )
    assert per_date_total == 250


def test_fusion_markers_feed_body_wear_streaming_matches_legacy(db, tmp_path):
    # Codes 4 (pause) / 5 (resume) bracket a known-OFF stretch; code 1
    # (user tag) and unknown 42 are ignored for wear. Streaming and legacy
    # must feed EpochAccumulator identically (full-summary equivalence).
    acc = [
        _sample("accelerometer", float(t), [0.0, 0.0, 9.80665])
        for t in range(0, 121, 10)
    ]
    offbody = [
        _sample("offbody_detect", 0.0, [1.0]),
        _sample("offbody_detect", 120.0, [1.0]),
    ]
    markers = [
        _sample("event_marker", 10.0, [1, 4.0]),
        _sample("event_marker", 50.0, [2, 5.0]),
        _sample("event_marker", 60.0, [3, 1.0]),
        _sample("event_marker", 70.0, [4, 42.0]),
    ]
    chunks = [
        ("accelerometer", "a1", 0, _gzip_samples(acc), len(acc)),
        ("offbody_detect", "o1", 0, _gzip_samples(offbody), len(offbody)),
        ("event_marker", "m1", 0, _gzip_samples(markers), len(markers)),
    ]
    store_root, _paths = _make_session(db, tmp_path, "ws_fusion_eq", chunks)
    summary = _assert_matches_legacy(db, store_root, "ws_fusion_eq")
    assert summary["marker_count"] == 4
    assert [m["code"] for m in summary["series"]["markers"]] == [4.0, 5.0, 1.0, 42.0]
    # Offbody held 1.0 across 0..120s, but fusion pause 4.0 -> resume 5.0
    # overrides 10..50s as OFF -> worn_min = 80s / 60 = 1.3333 min.
    assert summary["worn_min"] == pytest.approx(80.0 / 60.0, abs=1e-3)


def test_gated_session_hr_from_tier_pass_burst_only(db, tmp_path):
    # A clean still 75 bpm burst (2400 samples, >=15 IBIs) tiers pass, so
    # session hr_bpm_est is its gated HR; raw PPG field agrees here.
    ppg = [
        _sample(
            "ppg_raw",
            i * 0.01,
            [520_000 + 3500 * math.sin(2 * math.pi * 1.25 * i * 0.01)],
        )
        for i in range(2400)
    ]
    acc = [
        _sample("accelerometer", i * 0.1, [0.0, 0.0, 9.80665]) for i in range(241)
    ]
    chunks = [
        ("ppg_raw", "p1", 0, _gzip_samples(ppg), len(ppg)),
        ("accelerometer", "a1", 0, _gzip_samples(acc), len(acc)),
    ]
    store_root, _paths = _make_session(db, tmp_path, "ws_gated_hr", chunks)
    summary = _assert_matches_legacy(db, store_root, "ws_gated_hr")
    assert summary["burst_rollup_count"] == 1
    assert summary["hr_bpm_est"] == pytest.approx(75.0, abs=3.0)
    assert summary["hr_bpm_est_ppg_raw"] == pytest.approx(75.0, abs=3.0)


def test_out_of_order_over_legacy_fallback_limit_logs_warning(
    db, tmp_path, monkeypatch, caplog
):
    """Skipping the legacy reorder fallback logs session id + sample count."""
    chunks = [
        (
            "step_counter",
            "s_late",
            0,
            _gzip_samples([_sample("step_counter", 100.0, [2000])]),
            1,
        ),
        (
            "step_counter",
            "s_early",
            1,
            _gzip_samples(
                [
                    _sample("step_counter", 0.0, [1000]),
                    _sample("step_counter", 1.0, [1100]),
                ]
            ),
            2,
        ),
    ]
    store_root, _paths = _make_session(db, tmp_path, "ws_ooo_warn", chunks)
    # Shrink the fallback ceiling so the 3-sample session counts as oversized.
    monkeypatch.setattr(
        processing_module, "_LEGACY_REORDER_FALLBACK_MAX_SAMPLES", 1
    )
    with caplog.at_level(logging.WARNING, logger="app.modules.wearables.processing"):
        result = compute_session_analysis_with_rollups(
            db,
            WearablesStore(store_root),
            session_id="ws_ooo_warn",
            user_id="u1",
        )
    assert result is not None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings
    message = warnings[0].getMessage()
    assert "ws_ooo_warn" in message
    assert "3" in message  # sample count


@pytest.mark.skipif(
    os.environ.get("SKIP_WEARABLES_RSS_TEST") == "1",
    reason="SKIP_WEARABLES_RSS_TEST=1",
)
@pytest.mark.skipif(sys.platform != "linux", reason="ru_maxrss is Linux-specific")
def test_streaming_600_chunk_session_rss_bounded(db, tmp_path):
    """600 chunks / ~1.3M samples must analyze within a 250 MB RSS delta."""
    store_root = tmp_path / "store"
    UserRepo(db).create("u1", user_id="u1")
    DeviceRepo(db).create("u1", "hash", device_id="dev1")
    WearableSessionRepo(db).create(
        session_id="ws_rss",
        user_id="u1",
        device_id="dev1",
        device_pseudonym="pseudo",
        schema_version=1,
        app_version="1",
        firmware_fingerprint="fp",
        os_sdk=28,
        profile="profile",
        started_at="2026-12-08T12:00:00Z",
        tz_offset_min=0,
        anchor_utc_ms=_ANCHOR_UTC,
        anchor_elapsed_ns=_ANCHOR_NS,
        streams=[],
        manifest={},
    )

    def write_chunk(stream: str, chunk_id: str, seq: int, gen) -> None:
        rel_path = f"{stream}/{chunk_id}.ndjson.gz"
        path = store_root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        n = 0
        with gzip.open(path, "wt", encoding="utf-8", compresslevel=1) as fh:
            for sample in gen:
                fh.write(json.dumps(sample))
                fh.write("\n")
                n += 1
        payload = path.read_bytes()
        WearableChunkRepo(db).add(
            session_id="ws_rss",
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
            rel_path=rel_path,
        )

    def ppg_gen(chunk_idx: int):
        base = chunk_idx * 30.0  # 24 s burst, 6 s gap -> one burst per chunk
        for i in range(2400):
            t_s = base + i * 0.01
            val = 520_000 + 3500 * math.sin(2 * math.pi * 1.25 * i * 0.01)
            yield _sample("ppg_raw", t_s, [round(val, 2)])

    def acc_gen(chunk_idx: int):
        base = chunk_idx * 30.0
        for i in range(2400):
            t_s = base + i * 0.01
            yield _sample(
                "accelerometer",
                t_s,
                [math.sin(i * 0.01), 0.5 * math.cos(i * 0.01), 9.8],
            )

    def gyro_gen(chunk_idx: int):
        base = chunk_idx * 30.0
        for i in range(1000):
            yield _sample("gyroscope", base + i * 0.01, [1.0, 2.0, 3.0])

    for idx in range(250):
        write_chunk("ppg_raw", f"ppg{idx:03d}", idx, ppg_gen(idx))
    for idx in range(250):
        write_chunk("accelerometer", f"acc{idx:03d}", idx, acc_gen(idx))
    for idx in range(100):
        write_chunk("gyroscope", f"gyr{idx:03d}", idx, gyro_gen(idx))
    db.commit()

    orch_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = tmp_path / "rss_probe.py"
    script.write_text(
        "import json, resource, sys\n"
        f"sys.path.insert(0, {orch_dir!r})\n"
        "from app.db.connection import connect_db\n"
        "from app.modules.wearables.processing import compute_session_analysis\n"
        "from app.modules.wearables.store import WearablesStore\n"
        "db_path, store_root = sys.argv[1], sys.argv[2]\n"
        "conn = connect_db(db_path)\n"
        "before_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss\n"
        "summary = compute_session_analysis(conn, WearablesStore(store_root),"
        " session_id='ws_rss', user_id='u1')\n"
        "after_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss\n"
        "print(json.dumps({'before_kb': before_kb, 'after_kb': after_kb,"
        " 'chunk_count': summary['chunk_count'],"
        " 'chunks_used': summary['chunks_used'],"
        " 'stream_counts': summary['stream_counts']}))\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, str(script), str(tmp_path / "test.db"), str(store_root)],
        check=False,
        cwd=orch_dir,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["chunk_count"] == 600
    assert result["chunks_used"] == 600
    assert result["stream_counts"] == {
        "accelerometer": 600_000,
        "gyroscope": 100_000,
        "ppg_raw": 600_000,
    }
    delta_mb = (result["after_kb"] - result["before_kb"]) / 1024.0
    print(
        f"wearables RSS: before={result['before_kb']} KB "
        f"after={result['after_kb']} KB delta={delta_mb:.1f} MB"
    )
    assert delta_mb < 250.0, f"RSS delta {delta_mb:.1f} MB exceeds 250 MB"


def test_gated_session_hrv_fields_and_rejected_walk_session(db, tmp_path):
    # Direct unit test: pools ONLY quality_tier == "pass" merge_json sums.
    assert _gated_session_hrv_fields([]) == (None, None, 0)
    rejected_only = [
        {
            "quality_tier": "reject",
            "ibi_count": 30,
            "merge_json": merge_sums_from_ibis([700.0, 950.0] * 15),
        },
        {
            "quality_tier": "low",
            "ibi_count": 20,
            "merge_json": merge_sums_from_ibis([600.0, 800.0] * 10),
        },
    ]
    assert _gated_session_hrv_fields(rejected_only) == (None, None, 0)

    pass_ibis = [800.0 + 40.0 * math.sin(2 * math.pi * i / 4) for i in range(28)]
    pass_row = {
        "quality_tier": "pass",
        "ibi_count": len(pass_ibis),
        "merge_json": {
            **merge_sums_from_ibis(pass_ibis),
            "ibi_count": len(pass_ibis),
        },
    }
    rmssd, sdnn, ibi_n = _gated_session_hrv_fields([*rejected_only, pass_row])
    assert ibi_n == len(pass_ibis)
    assert rmssd is not None and rmssd > 0
    assert sdnn is not None and sdnn > 0

    # End-to-end rejected walking session (105.6 spm arm swing at 0.88 Hz):
    # hr_bpm_est, hrv_rmssd_ms, hrv_sdnn_ms are None and ibi_count is 0, while
    # raw PPG estimates stay preserved under *_ppg_raw.
    ppg_walk = [
        _sample(
            "ppg_raw",
            i * 0.01,
            [
                520_000.0
                + 9000.0 * math.sin(2 * math.pi * 0.88 * (i * 0.01))
                + 2500.0 * math.sin(2 * math.pi * 2.15 * (i * 0.01))
            ],
        )
        for i in range(2400)
    ]
    acc_walk = [
        _sample(
            "accelerometer",
            i * 0.04,
            [
                4.0 * math.sin(2 * math.pi * 0.88 * (i * 0.04)),
                0.0,
                9.80665 + 4.0 * math.sin(2 * math.pi * 0.88 * (i * 0.04)),
            ],
        )
        for i in range(600)
    ]
    chunks = [
        ("ppg_raw", "p1", 0, _gzip_samples(ppg_walk), len(ppg_walk)),
        ("accelerometer", "a1", 0, _gzip_samples(acc_walk), len(acc_walk)),
    ]
    store_root, _ = _make_session(db, tmp_path, "ws_walk_reject", chunks)
    summary = _assert_matches_legacy(db, store_root, "ws_walk_reject")
    assert summary["hr_bpm_est"] is None
    assert summary["hrv_rmssd_ms"] is None
    assert summary["hrv_sdnn_ms"] is None
    assert summary["ibi_count"] == 0
    assert summary["hr_bpm_est_ppg_raw"] is not None
    assert summary["hrv_rmssd_ms_ppg_raw"] is not None
    assert summary["ibi_count_ppg_raw"] > 0


def test_fusion_markers_only_feed_worn_min_streaming_matches_legacy(db, tmp_path):
    # Fusion markers alone (resume 5.0 at 0s, pause 4.0 at 1800s) feed
    # worn_min cleanly without needing offbody_detect.
    acc = [
        _sample("accelerometer", float(t), [0.0, 0.0, 9.80665])
        for t in range(0, 3601, 60)
    ]
    markers = [
        _sample("event_marker", 0.0, [1, 5.0]),
        _sample("event_marker", 1800.0, [2, 4.0]),
    ]
    chunks = [
        ("accelerometer", "a1", 0, _gzip_samples(acc), len(acc)),
        ("event_marker", "m1", 0, _gzip_samples(markers), len(markers)),
    ]
    store_root, _ = _make_session(db, tmp_path, "ws_fusion_worn", chunks)
    summary = _assert_matches_legacy(db, store_root, "ws_fusion_worn")
    assert summary["worn_min"] == pytest.approx(30.0)


def test_motion_cancel_ppg_spectral_notch_recovers_hr_under_arm_swing(
    db, tmp_path
):
    # Pure helper: 20 s PPG @ 100 Hz with strong 0.90 Hz (54 cycles/min)
    # arm-swing artifact + true 135 bpm (2.25 Hz) cardiac signal, aligned
    # with 25 Hz accelerometer oscillating at 0.90 Hz.
    fs_ppg = 100.0
    fs_acc = 25.0
    f_motion = 0.90
    f_hr = 2.25  # 135 bpm
    ppg_vals = [
        520_000.0
        + 12_000.0 * math.sin(2 * math.pi * f_motion * (i / fs_ppg))
        + 4_000.0 * math.sin(2 * math.pi * (2.0 * f_motion) * (i / fs_ppg))
        + 3_200.0 * math.sin(2 * math.pi * f_hr * (i / fs_ppg))
        for i in range(2000)
    ]
    acc_vecs = [
        [
            4.5 * math.sin(2 * math.pi * f_motion * (i / fs_acc)),
            0.0,
            9.80665 + 4.5 * math.sin(2 * math.pi * f_motion * (i / fs_acc)),
        ]
        for i in range(500)
    ]
    mc = motion_cancel_ppg_spectral_notch(ppg_vals, fs_ppg, acc_vecs, fs_acc)
    assert mc["motion_cancelled"] is True
    assert mc["motion_freq_hz"] == pytest.approx(f_motion, abs=0.05)
    assert mc["mc_fft_hr_bpm"] == pytest.approx(135.0, abs=3.0)
    assert mc["mc_autocorr_hr_bpm"] == pytest.approx(135.0, abs=3.0)
    assert mc["mc_ppg_sqi"] >= 0.7

    # _burst_metrics guards: must NOT run when acc_rms_g <= ACC_RMS_REJECT_G,
    # when burst < 10 s, or when acc_fs_hz < 15 Hz.
    times_20 = [i / fs_ppg for i in range(2000)]
    res_20 = _analyze_ppg_burst(times_20, ppg_vals)
    low_rms = _burst_metrics(
        0.0,
        times_20[-1],
        res_20,
        len(times_20),
        times_20,
        acc_rms_g=0.10,
        acc_samples=acc_vecs,
        acc_fs_hz=fs_acc,
    )
    assert low_rms["merge_json"]["motion_cancelled"] is False
    low_fs = _burst_metrics(
        0.0,
        times_20[-1],
        res_20,
        len(times_20),
        times_20,
        acc_rms_g=0.35,
        acc_samples=acc_vecs[:200],
        acc_fs_hz=10.0,
    )
    assert low_fs["merge_json"]["motion_cancelled"] is False

    # End-to-end streaming + legacy equivalence: burst stays tier 'reject'
    # (never auto-promoted), while merge_json surfaces mc_* diagnostics.
    ppg_samples = [_sample("ppg_raw", i / fs_ppg, [round(v, 2)]) for i, v in enumerate(ppg_vals)]
    acc_samples = [_sample("accelerometer", i / fs_acc, v) for i, v in enumerate(acc_vecs)]
    chunks = [
        ("ppg_raw", "p1", 0, _gzip_samples(ppg_samples), len(ppg_samples)),
        ("accelerometer", "a1", 0, _gzip_samples(acc_samples), len(acc_samples)),
    ]
    store_root, _ = _make_session(db, tmp_path, "ws_walk_mc", chunks)
    _assert_matches_legacy(db, store_root, "ws_walk_mc")
    store = WearablesStore(store_root)
    summary, bursts = compute_session_analysis_with_rollups(
        db, store, session_id="ws_walk_mc", user_id="u1"
    )
    assert summary["hr_bpm_est"] is None
    assert summary["hrv_rmssd_ms"] is None
    assert len(bursts) == 1
    b = bursts[0]
    assert b["quality_tier"] == "reject"
    assert "accel_rms_high" in b["merge_json"]["quality_reasons"]
    assert b["merge_json"]["motion_cancelled"] is True
    assert b["merge_json"]["motion_freq_hz"] == pytest.approx(f_motion, abs=0.05)
    assert b["merge_json"]["mc_fft_hr_bpm"] == pytest.approx(135.0, abs=3.0)
    assert b["merge_json"]["mc_autocorr_hr_bpm"] == pytest.approx(135.0, abs=3.0)
    assert b["merge_json"]["mc_ppg_sqi"] >= 0.7


def test_motion_cancel_ppg_spectral_notch_removes_stride_half_harmonic():
    # Real walk geometry: accelerometer magnitude peaks at step rate ~1.77 Hz
    # (106 spm), while green PPG arm-swing artifact peaks at f_motion / 2
    # (~0.885 Hz, 53 cycles/min stride cycle) masking a 118 bpm (1.967 Hz) HR.
    fs_ppg = 100.0
    fs_acc = 25.0
    f_step = 1.77
    f_stride = 0.5 * f_step
    f_hr = 118.0 / 60.0
    ppg_vals = [
        480_000.0
        + 14_000.0 * math.sin(2 * math.pi * f_stride * (i / fs_ppg))
        + 5_000.0 * math.sin(2 * math.pi * f_step * (i / fs_ppg))
        + 3_500.0 * math.sin(2 * math.pi * f_hr * (i / fs_ppg))
        for i in range(2400)
    ]
    acc_vecs = [
        [
            0.0,
            0.0,
            9.80665 + 4.0 * math.sin(2 * math.pi * f_step * (i / fs_acc)),
        ]
        for i in range(600)
    ]
    mc = motion_cancel_ppg_spectral_notch(ppg_vals, fs_ppg, acc_vecs, fs_acc)
    assert mc["motion_cancelled"] is True
    assert mc["motion_freq_hz"] == pytest.approx(f_step, abs=0.05)
    assert mc["mc_fft_hr_bpm"] == pytest.approx(118.0, abs=3.0)
    assert mc["mc_autocorr_hr_bpm"] == pytest.approx(118.0, abs=3.0)
    assert mc["mc_ppg_sqi"] >= 0.7


# ---------------------------------------------------------------------------
# body-v5: solo HR cross-check, ambient light, pressure, markers, Tier B IMU
# ---------------------------------------------------------------------------


def test_solo_hr_summary_ppg_crosscheck_and_daily_body_task(db, tmp_path):
    ppg = [
        _sample(
            "ppg_raw",
            i * 0.01,
            [520_000 + 3500 * math.sin(2 * math.pi * 1.25 * i * 0.01)],
        )
        for i in range(2400)
    ]
    acc = [
        _sample("accelerometer", i * 0.1, [0.0, 0.0, 9.80665])
        for i in range(241)
    ]
    hr = [
        _sample("heart_rate_bpm", 3.0 + i, [val])
        for i, val in enumerate([77.0, 78.0, 77.0, 78.0, 78.0])
    ]
    hr.extend(
        [
            _sample("heart_rate_bpm", 30.0, [10.0]),   # implausible low
            _sample("heart_rate_bpm", 31.0, [250.0]),  # implausible high
        ]
    )
    chunks = [
        ("ppg_raw", "p1", 0, _gzip_samples(ppg), len(ppg)),
        ("accelerometer", "a1", 0, _gzip_samples(acc), len(acc)),
        ("heart_rate_bpm", "h1", 0, _gzip_samples(hr), len(hr)),
    ]
    store_root, _ = _make_session(db, tmp_path, "ws_solo_hr", chunks)
    summary = _assert_matches_legacy(db, store_root, "ws_solo_hr")
    assert summary["solo_hr_count"] == 5
    assert summary["solo_hr_bpm_median"] == 78.0
    assert summary["solo_hr_bpm_min"] == 77.0
    assert summary["solo_hr_bpm_max"] == 78.0
    assert len(summary["solo_hr"]) == 1
    burst = summary["solo_hr"][0]
    assert burst["count"] == 5
    assert burst["median_bpm"] == 78.0
    assert burst["start_utc_ms"] == _ANCHOR_UTC + 3000
    assert burst["end_utc_ms"] == _ANCHOR_UTC + 7000
    mae = summary["ppg_vs_pah_hr_mae_bpm"]
    assert mae is not None
    assert mae == pytest.approx(
        abs(78.0 - summary["hr_bpm_est"]), abs=0.05
    )
    # Daily body-v5 exposes solo HR median/count and the PPG cross-check MAE.
    day = summary["body_by_date"][local_date_str(_ANCHOR_UTC, 0)]
    assert day["solo_hr_bpm_median"] == 78.0
    assert day["solo_hr_sample_count"] == 5
    assert day["ppg_vs_pah_hr_mae_bpm"] == pytest.approx(mae)


def test_ambient_light_session_stats_dark_windows_and_legacy_alias(db, tmp_path):
    # On-change bright samples over 0..110 s then dark at 200 s: the bright
    # state holds through 200 s (200 s daylight, not a 60 s cap).
    light = [
        _sample("ambient_light", i * 10.0, [1500.0]) for i in range(12)
    ]
    light.extend(
        _sample("ambient_light", 200.0 + i * 60.0, [2.0]) for i in range(11)
    )
    light.append(_sample("ambient_light", 860.0, [1200.0]))
    chunks = [
        ("ambient_light", "l1", 0, _gzip_samples(light), len(light)),
    ]
    store_root, _ = _make_session(db, tmp_path, "ws_light", chunks)
    summary = _assert_matches_legacy(db, store_root, "ws_light")
    stats = summary["ambient_light"]
    assert stats["sample_count"] == len(light)
    assert stats["min"] == 2.0
    assert stats["max"] == 1500.0
    assert stats["daylight_min"] == pytest.approx(200.0 / 60.0, abs=0.02)
    assert summary["daylight_min"] == stats["daylight_min"]
    assert stats["dark_fraction"] == pytest.approx(11 / len(light), abs=1e-3)
    assert len(stats["dark_windows"]) == 1
    window = stats["dark_windows"][0]
    assert window["start_utc_ms"] == _ANCHOR_UTC + 200_000
    assert window["end_utc_ms"] == _ANCHOR_UTC + 860_000
    assert window["duration_min"] == pytest.approx(11.0, abs=0.01)
    day = summary["body_by_date"][local_date_str(_ANCHOR_UTC, 0)]
    assert day["daylight_min"] == pytest.approx(summary["daylight_min"])
    assert len(day["dark_windows"]) == 1

    # Legacy "light" stream alias is accepted.
    alias = [_sample("light", i * 10.0, [1200.0]) for i in range(7)]
    chunks_alias = [("light", "la1", 0, _gzip_samples(alias), len(alias))]
    store_alias, _ = _make_session(db, tmp_path, "ws_light_alias", chunks_alias)
    alias_summary = _assert_matches_legacy(db, store_alias, "ws_light_alias")
    assert alias_summary["ambient_light"]["sample_count"] == 7
    assert alias_summary["ambient_light"]["daylight_min"] == pytest.approx(1.0)


def test_malformed_pressure_samples_do_not_crash_streaming_or_legacy(db, tmp_path):
    ordered = [
        _sample("pressure", 0.0, [1013.25]),
        _sample("pressure", 1.0, ["not-a-number"]),
        _sample("pressure", 2.0, [None]),
        _sample("pressure", 3.0, []),
        _sample("pressure", 4.0, [1013.25]),
    ]
    chunks = [("pressure", "ps1", 0, _gzip_samples(ordered), len(ordered))]
    store_root, _ = _make_session(db, tmp_path, "ws_pressure_malformed", chunks)
    summary = _assert_matches_legacy(db, store_root, "ws_pressure_malformed")
    assert summary["pressure_hpa_median"] == pytest.approx(1013.25)
    assert summary["floors_est"] == 0
    assert len(summary["series"]["pressure"]) == 2

    # Out-of-order small session goes through the legacy reorder fallback.
    late = [
        _sample("pressure", 5.0, [1013.25]),
        _sample("pressure", 6.0, ["bad"]),
    ]
    early = [
        _sample("pressure", 0.0, [1013.25]),
        _sample("pressure", 1.0, [None]),
        _sample("pressure", 2.0, [1013.25]),
    ]
    ooo_chunks = [
        ("pressure", "ps_late", 0, _gzip_samples(late), len(late)),
        ("pressure", "ps_early", 1, _gzip_samples(early), len(early)),
    ]
    ooo_root, _ = _make_session(db, tmp_path, "ws_pressure_ooo_bad", ooo_chunks)
    ooo_summary = compute_session_analysis(
        db,
        WearablesStore(ooo_root),
        session_id="ws_pressure_ooo_bad",
        user_id="u1",
    )
    assert ooo_summary is not None
    assert ooo_summary["pressure_hpa_median"] == pytest.approx(1013.25)
    assert ooo_summary["floors_est"] == 0


def test_pressure_session_summary_and_daily_body_v5(db, tmp_path):
    press_samples = [
        _sample("pressure", float(i), [1013.25]) for i in range(5)
    ]
    for i in range(1, 41):
        press_samples.append(
            _sample(
                "pressure",
                float(4 + i),
                [1013.25 - 1.2 * i / 40.0],
            )
        )
    chunks = [
        ("pressure", "pr1", 0, _gzip_samples(press_samples), len(press_samples)),
    ]
    store_root, _ = _make_session(db, tmp_path, "ws_pressure_v5", chunks)
    summary = _assert_matches_legacy(db, store_root, "ws_pressure_v5")
    assert summary["floors_est"] == 3
    assert summary["elevation_gain_m"] == pytest.approx(10.0, abs=1.0)
    assert summary["elevation_loss_m"] == 0.0
    assert summary["pressure_hpa_median"] == pytest.approx(1012.7, abs=0.5)
    day = summary["body_by_date"][local_date_str(_ANCHOR_UTC, 0)]
    assert day["floors_est"] == summary["floors_est"]
    assert day["elevation_gain_m"] == pytest.approx(summary["elevation_gain_m"])
    assert day["elevation_loss_m"] == summary["elevation_loss_m"]
    assert day["pressure_hpa_median"] == summary["pressure_hpa_median"]


def test_lifestyle_markers_labels_tags_and_fusion_wear_isolation(db, tmp_path):
    acc = [
        _sample("accelerometer", float(t), [0.0, 0.0, 9.80665])
        for t in range(0, 121, 10)
    ]
    offbody = [
        _sample("offbody_detect", 0.0, [1.0]),
        _sample("offbody_detect", 120.0, [1.0]),
    ]
    markers = [
        _sample("event_marker", 10.0, [1, 4.0]),   # fusion pause
        _sample("event_marker", 20.0, [2, 10.0]),  # meal
        _sample("event_marker", 30.0, [3, 12.0]),  # sleep_start
        _sample("event_marker", 40.0, [4, 19.0]),  # voice_note
        _sample("event_marker", 50.0, [5, 90.0]),  # calibration tag
        _sample("event_marker", 60.0, [6, 42.0]),  # unknown
        _sample("event_marker", 70.0, [7, 5.0]),   # fusion resume
    ]
    chunks = [
        ("accelerometer", "a1", 0, _gzip_samples(acc), len(acc)),
        ("offbody_detect", "o1", 0, _gzip_samples(offbody), len(offbody)),
        ("event_marker", "m1", 0, _gzip_samples(markers), len(markers)),
    ]
    store_root, _ = _make_session(db, tmp_path, "ws_markers_v5", chunks)
    summary = _assert_matches_legacy(db, store_root, "ws_markers_v5")
    codes = [m["code"] for m in summary["series"]["markers"]]
    labels = {m["code"]: m["label"] for m in summary["series"]["markers"]}
    assert labels[10.0] == "meal"
    assert labels[12.0] == "sleep_start"
    assert labels[19.0] == "voice_note"
    assert labels[90.0] == "calib_tight_wrist"
    assert labels[42.0] == "unknown_42"
    assert summary["markers"] == summary["series"]["markers"]
    # Lifestyle/calibration codes never open/close wear intervals: only
    # pause 4.0 (10 s) -> resume 5.0 (70 s) marks OFF, so worn = 60 s.
    assert summary["worn_min"] == pytest.approx(1.0, abs=1e-3)
    day = summary["body_by_date"][local_date_str(_ANCHOR_UTC, 0)]
    assert day["tags"]["meal"]["count"] == 1
    assert day["tags"]["meal"]["timestamps_utc_ms"] == [_ANCHOR_UTC + 20_000]
    assert day["tags"]["sleep_start"]["count"] == 1
    assert day["tags"]["voice_note"]["count"] == 1
    assert day["tags"]["calib_tight_wrist"]["count"] == 1
    assert "wrist_off_still" not in day["tags"]
    assert "unknown_42" not in day["tags"]
    assert codes == [4.0, 10.0, 12.0, 19.0, 90.0, 42.0, 5.0]


def test_tier_b_imu_stats_present_and_absent(db, tmp_path):
    gyro = [_sample("gyroscope", i * 0.04, [1.0, 0.0, 0.0]) for i in range(100)]
    mag = [
        _sample("magnetometer", i * 0.1, [20.0 if i % 2 == 0 else 40.0, 0.0, 0.0])
        for i in range(100)
    ]
    rot = []
    for i in range(50):
        theta = i * 0.05
        rot.append(
            _sample(
                "game_rotation_vector",
                i * 0.1,
                [0.0, 0.0, math.sin(theta / 2.0), math.cos(theta / 2.0)],
            )
        )
    chunks = [
        ("gyroscope", "g1", 0, _gzip_samples(gyro), len(gyro)),
        ("magnetometer", "m1", 0, _gzip_samples(mag), len(mag)),
        ("game_rotation_vector", "r1", 0, _gzip_samples(rot), len(rot)),
    ]
    store_root, _ = _make_session(db, tmp_path, "ws_tier_b", chunks)
    summary = _assert_matches_legacy(db, store_root, "ws_tier_b")
    assert summary["gyro_sample_count"] == 100
    assert summary["gyro_rms_rad_s"] == pytest.approx(1.0)
    assert summary["gyro_p95_rad_s"] == pytest.approx(1.0)
    assert summary["gyro_duration_s"] == pytest.approx(3.96, abs=0.02)
    assert summary["mag_sample_count"] == 100
    assert summary["mag_ut_median"] == pytest.approx(30.0)
    assert summary["mag_ut_std"] == pytest.approx(10.0)
    assert summary["rot_sample_count"] == 50
    assert summary["rot_active_min"] is not None
    assert summary["rot_active_min"] == pytest.approx(4.9 / 60.0, abs=0.01)

    # Absent Tier B streams degrade gracefully with zero cost / null stats.
    plain = [_sample("step_counter", 0.0, [100]), _sample("step_counter", 1.0, [120])]
    chunks_plain = [("step_counter", "s1", 0, _gzip_samples(plain), len(plain))]
    store_plain, _ = _make_session(db, tmp_path, "ws_tier_b_absent", chunks_plain)
    plain_summary = _assert_matches_legacy(db, store_root=store_plain, session_id="ws_tier_b_absent")
    assert plain_summary["gyro_sample_count"] == 0
    assert plain_summary["gyro_rms_rad_s"] is None
    assert plain_summary["gyro_p95_rad_s"] is None
    assert plain_summary["mag_sample_count"] == 0
    assert plain_summary["mag_ut_median"] is None
    assert plain_summary["mag_ut_std"] is None
    assert plain_summary["rot_active_min"] is None

"""Tests for Watch <-> Phone movement session fusion."""

from __future__ import annotations

import gzip
import hashlib
import json
from datetime import UTC, datetime, timedelta

from geographiclib.geodesic import Geodesic

from app.modules.movement.repo import SessionRepo
from app.modules.movement.types import Derived
from app.modules.movement.wearable_fusion import enrich_movement_session_from_wearables

BASE = datetime(2026, 2, 10, 17, 40, 37, tzinfo=UTC)
BASE_MS = int(BASE.timestamp() * 1000)
WGS84 = Geodesic.WGS84


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def _ensure_user_device(
    db, *, user_id: str = "auth-user", device_id: str = "auth-device"
) -> None:
    now = _iso(BASE)
    db.execute(
        "INSERT OR IGNORE INTO users (id, name, created_at) VALUES (?, ?, ?)",
        (user_id, user_id, now),
    )
    db.execute(
        "INSERT OR IGNORE INTO devices (id, user_id, name, token_hash, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (device_id, user_id, device_id, f"hash-{device_id}", now),
    )
    db.commit()


def _insert_wearable_session(
    db,
    session_id: str,
    *,
    user_id: str = "auth-user",
    device_id: str = "auth-device",
    started_at: datetime = BASE,
    ended_at: datetime | None = None,
    anchor_utc_ms: int = BASE_MS,
    anchor_elapsed_ns: int = 1_000_000_000_000,
) -> None:
    _ensure_user_device(db, user_id=user_id, device_id=device_id)
    now = _iso(started_at)
    db.execute(
        """
        INSERT INTO wearable_sessions (
            id, user_id, device_id, status, started_at, ended_at,
            tz_offset_min, anchor_utc_ms, anchor_elapsed_ns,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
        """,
        (
            session_id,
            user_id,
            device_id,
            "completed" if ended_at is not None else "recording",
            _iso(started_at),
            None if ended_at is None else _iso(ended_at),
            anchor_utc_ms,
            anchor_elapsed_ns,
            now,
            now,
        ),
    )
    db.commit()


def _write_step_chunk(
    db,
    store,
    *,
    session_id: str,
    chunk_id: str,
    sequence: int,
    samples: list[tuple[int, float]],
    anchor_utc_ms: int = BASE_MS,
    anchor_elapsed_ns: int = 1_000_000_000_000,
    user_id: str = "auth-user",
) -> None:
    lines = [
        json.dumps(
            {
                "v": 1,
                "s": "step_counter",
                "t": anchor_elapsed_ns + offset_ms * 1_000_000,
                "u": anchor_utc_ms + offset_ms,
                "a": 3,
                "x": [val],
                "q": idx,
            }
        )
        for idx, (offset_ms, val) in enumerate(samples)
    ]
    raw = ("\n".join(lines) + "\n").encode("utf-8")
    gz = gzip.compress(raw)
    sha = hashlib.sha256(gz).hexdigest()
    receipt = store.write_chunk(
        user_id=user_id,
        session_id=session_id,
        stream="step_counter",
        chunk_id=chunk_id,
        expected_sha256=sha,
        expected_samples=len(samples),
        body=gz,
    )
    first_utc = anchor_utc_ms + samples[0][0]
    last_utc = anchor_utc_ms + samples[-1][0]
    db.execute(
        """
        INSERT INTO wearable_chunks (
            session_id, chunk_id, user_id, stream, sequence, sample_count,
            byte_size, uncompressed_bytes, sha256,
            first_elapsed_ns, last_elapsed_ns, first_utc_ms, last_utc_ms,
            rel_path, received_at
        ) VALUES (?, ?, ?, 'step_counter', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            session_id,
            chunk_id,
            user_id,
            sequence,
            receipt.sample_count,
            receipt.compressed_bytes,
            receipt.uncompressed_bytes,
            receipt.sha256,
            receipt.first_elapsed_ns,
            receipt.last_elapsed_ns,
            first_utc,
            last_utc,
            receipt.rel_path,
            _iso(BASE),
        ),
    )
    db.commit()


def _insert_burst_rollup(
    db,
    *,
    session_id: str,
    start_utc_ms: int,
    end_utc_ms: int,
    hr_bpm: float | None,
    quality_tier: str = "pass",
    user_id: str = "auth-user",
    device_id: str = "auth-device",
) -> None:
    db.execute(
        """
        INSERT INTO wearable_burst_rollups (
            session_id, user_id, device_id, start_utc_ms, end_utc_ms,
            hr_bpm, merge_json, pipeline_ver, computed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, '1', ?)
        """,
        (
            session_id,
            user_id,
            device_id,
            start_utc_ms,
            end_utc_ms,
            hr_bpm,
            json.dumps({"quality_tier": quality_tier}),
            _iso(BASE),
        ),
    )
    db.commit()


def _write_hr_chunk(
    db,
    store,
    *,
    session_id: str,
    chunk_id: str,
    sequence: int,
    samples: list[tuple[int, float]],
    anchor_utc_ms: int = BASE_MS,
    anchor_elapsed_ns: int = 1_000_000_000_000,
    user_id: str = "auth-user",
) -> None:
    lines = [
        json.dumps(
            {
                "v": 1,
                "s": "heart_rate_bpm",
                "t": anchor_elapsed_ns + offset_ms * 1_000_000,
                "u": anchor_utc_ms + offset_ms,
                "a": 3,
                "x": [val],
                "q": idx,
            }
        )
        for idx, (offset_ms, val) in enumerate(samples)
    ]
    raw = ("\n".join(lines) + "\n").encode("utf-8")
    gz = gzip.compress(raw)
    sha = hashlib.sha256(gz).hexdigest()
    receipt = store.write_chunk(
        user_id=user_id,
        session_id=session_id,
        stream="heart_rate_bpm",
        chunk_id=chunk_id,
        expected_sha256=sha,
        expected_samples=len(samples),
        body=gz,
    )
    first_utc = anchor_utc_ms + samples[0][0]
    last_utc = anchor_utc_ms + samples[-1][0]
    db.execute(
        """
        INSERT INTO wearable_chunks (
            session_id, chunk_id, user_id, stream, sequence, sample_count,
            byte_size, uncompressed_bytes, sha256,
            first_elapsed_ns, last_elapsed_ns, first_utc_ms, last_utc_ms,
            rel_path, received_at
        ) VALUES (?, ?, ?, 'heart_rate_bpm', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            session_id,
            chunk_id,
            user_id,
            sequence,
            receipt.sample_count,
            receipt.compressed_bytes,
            receipt.uncompressed_bytes,
            receipt.sha256,
            receipt.first_elapsed_ns,
            receipt.last_elapsed_ns,
            first_utc,
            last_utc,
            receipt.rel_path,
            _iso(BASE),
        ),
    )
    db.commit()


def _insert_wearable_analytics(
    db,
    session_id: str,
    summary: dict,
    *,
    user_id: str = "auth-user",
) -> None:
    db.execute(
        "INSERT OR REPLACE INTO wearable_session_analytics "
        "(session_id, user_id, computed_at, summary_json) VALUES (?, ?, ?, ?)",
        (session_id, user_id, _iso(BASE), json.dumps(summary)),
    )
    db.commit()


def test_exact_steps_and_cadence_from_gzipped_chunks(db, client):
    store = client.app.state.wearables_store
    end_dt = BASE + timedelta(seconds=3522)  # 58m42s moving
    _insert_wearable_session(db, "ws_exact", ended_at=end_dt)

    # Samples before, inside, and after the movement window.
    _write_step_chunk(
        db,
        store,
        session_id="ws_exact",
        chunk_id="chk_0",
        sequence=0,
        samples=[
            (-30_000, 900.0),       # outside (before)
            (0, 1000.0),            # inside start
            (1_500_000, 4100.0),    # inside mid
            (3_522_000, 7198.0),    # inside end -> 6198 steps
            (3_600_000, 7500.0),    # outside (after)
        ],
    )

    sess = SessionRepo(db).create(
        "auth-user",
        kind="walk",
        source="tap",
        started_at=_iso(BASE),
        ended_at=_iso(end_dt),
        tz_offset_min=0,
        status="recorded",
        session_id="act_exact",
    )
    sess = SessionRepo(db).set_derived(
        "auth-user",
        sess.id,
        Derived(duration_s=3722, moving_s=3522, distance_m=5090.0, point_count=100, status="recorded"),
    )

    fills = enrich_movement_session_from_wearables(db, "auth-user", sess, store=store)
    assert fills["steps"] == 6198
    assert fills["cadence_spm"] == 105.6


def test_step_counter_reset_handling(db, client):
    store = client.app.state.wearables_store
    end_dt = BASE + timedelta(minutes=20)
    _insert_wearable_session(db, "ws_reset", ended_at=end_dt)

    # Counter goes 500 -> 1200 (+700), resets to 0 (ignored), then 0 -> 300 (+300).
    _write_step_chunk(
        db,
        store,
        session_id="ws_reset",
        chunk_id="chk_0",
        sequence=0,
        samples=[
            (1_000, 500.0),
            (300_000, 1200.0),
            (600_000, 0.0),
            (900_000, 300.0),
        ],
    )

    sess = SessionRepo(db).create(
        "auth-user",
        kind="walk",
        source="tap",
        started_at=_iso(BASE),
        ended_at=_iso(end_dt),
        tz_offset_min=0,
        status="recorded",
        session_id="act_reset",
    )
    sess = SessionRepo(db).set_derived(
        "auth-user",
        sess.id,
        Derived(duration_s=1200, moving_s=0, distance_m=800.0, point_count=20, status="recorded"),
    )

    fills = enrich_movement_session_from_wearables(db, "auth-user", sess, store=store)
    assert fills["steps"] == 1000
    # moving_s == 0 -> falls back to duration_s / 60.0 = 20 min -> 50.0 spm
    assert fills["cadence_spm"] == 50.0


def test_steps_delta_fallback_strict_window_gating(db):
    _ensure_user_device(db)
    end_dt = BASE + timedelta(minutes=30)
    sess = SessionRepo(db).create(
        "auth-user",
        kind="walk",
        source="tap",
        started_at=_iso(BASE),
        ended_at=_iso(end_dt),
        tz_offset_min=0,
        status="recorded",
        session_id="act_fb",
    )
    sess = SessionRepo(db).set_derived(
        "auth-user",
        sess.id,
        Derived(duration_s=1800, moving_s=1800, distance_m=2400.0, point_count=30, status="recorded"),
    )

    # Too short (< 80% coverage): 20m out of 30m -> ignored
    _insert_wearable_session(db, "ws_short", ended_at=BASE + timedelta(minutes=20))
    db.execute(
        "INSERT INTO wearable_session_analytics (session_id, user_id, computed_at, steps_delta) VALUES (?, ?, ?, ?)",
        ("ws_short", "auth-user", _iso(BASE), 2000),
    )
    # Too long (> 1.5x movement duration): 50m vs 30m -> ignored
    _insert_wearable_session(db, "ws_long", ended_at=BASE + timedelta(minutes=50))
    db.execute(
        "INSERT INTO wearable_session_analytics (session_id, user_id, computed_at, steps_delta) VALUES (?, ?, ?, ?)",
        ("ws_long", "auth-user", _iso(BASE), 5000),
    )
    db.commit()
    assert enrich_movement_session_from_wearables(db, "auth-user", sess, store=None) == {}

    # Single closely spanning session (27m = 90% coverage, 0.9x duration) -> used
    _insert_wearable_session(db, "ws_good", ended_at=BASE + timedelta(minutes=27))
    db.execute(
        "INSERT INTO wearable_session_analytics (session_id, user_id, computed_at, steps_delta) VALUES (?, ?, ?, ?)",
        ("ws_good", "auth-user", _iso(BASE), 3300),
    )
    db.commit()
    fills = enrich_movement_session_from_wearables(db, "auth-user", sess, store=None)
    assert fills == {"steps": 3300, "cadence_spm": 110.0}

    # Ambiguous second closely spanning session -> rejected
    _insert_wearable_session(db, "ws_good_2", ended_at=BASE + timedelta(minutes=28))
    db.execute(
        "INSERT INTO wearable_session_analytics (session_id, user_id, computed_at, steps_delta) VALUES (?, ?, ?, ?)",
        ("ws_good_2", "auth-user", _iso(BASE), 3400),
    )
    db.commit()
    assert enrich_movement_session_from_wearables(db, "auth-user", sess, store=None) == {}


def test_pass_tier_hr_and_never_overwrites_non_none(db):
    end_dt = BASE + timedelta(minutes=30)
    _insert_wearable_session(db, "ws_hr", ended_at=end_dt)

    # Overlapping pass bursts: 110 and 130 -> avg 120, max 130.
    # Low/reject bursts (180, 40) and out-of-window pass burst (160) must be excluded.
    _insert_burst_rollup(
        db, session_id="ws_hr", start_utc_ms=BASE_MS + 60_000, end_utc_ms=BASE_MS + 90_000, hr_bpm=110.0, quality_tier="pass"
    )
    _insert_burst_rollup(
        db, session_id="ws_hr", start_utc_ms=BASE_MS + 120_000, end_utc_ms=BASE_MS + 150_000, hr_bpm=130.0, quality_tier="pass"
    )
    _insert_burst_rollup(
        db, session_id="ws_hr", start_utc_ms=BASE_MS + 180_000, end_utc_ms=BASE_MS + 210_000, hr_bpm=180.0, quality_tier="low"
    )
    _insert_burst_rollup(
        db, session_id="ws_hr", start_utc_ms=BASE_MS + 240_000, end_utc_ms=BASE_MS + 270_000, hr_bpm=40.0, quality_tier="reject"
    )
    _insert_burst_rollup(
        db, session_id="ws_hr", start_utc_ms=BASE_MS + 2_400_000, end_utc_ms=BASE_MS + 2_430_000, hr_bpm=160.0, quality_tier="pass"
    )

    sess = SessionRepo(db).create(
        "auth-user",
        kind="walk",
        source="tap",
        started_at=_iso(BASE),
        ended_at=_iso(end_dt),
        tz_offset_min=0,
        status="recorded",
        session_id="act_hr",
    )
    # Phone already set avg_hr=115 and steps=2000; only max_hr and cadence_spm are None.
    sess = SessionRepo(db).set_derived(
        "auth-user",
        sess.id,
        Derived(
            duration_s=1800,
            moving_s=1800,
            distance_m=2000.0,
            steps=2000,
            avg_hr=115,
            point_count=30,
            status="recorded",
        ),
    )

    fills = enrich_movement_session_from_wearables(db, "auth-user", sess, store=None)
    assert "avg_hr" not in fills
    assert "steps" not in fills
    assert fills["max_hr"] == 130
    assert fills["cadence_spm"] == 66.7


def test_solo_hr_preferred_over_pass_tier_ppg_when_both_present(db, client):
    store = client.app.state.wearables_store
    end_dt = BASE + timedelta(minutes=30)
    _insert_wearable_session(db, "ws_solo_pref", ended_at=end_dt)
    _write_hr_chunk(
        db,
        store,
        session_id="ws_solo_pref",
        chunk_id="hr_1",
        sequence=0,
        samples=[(60_000, 90.0), (61_000, 92.0), (62_000, 94.0)],
    )
    _insert_burst_rollup(
        db,
        session_id="ws_solo_pref",
        start_utc_ms=BASE_MS + 60_000,
        end_utc_ms=BASE_MS + 80_000,
        hr_bpm=150.0,
        quality_tier="pass",
    )
    sess = SessionRepo(db).create(
        "auth-user",
        kind="walk",
        source="tap",
        started_at=_iso(BASE),
        ended_at=_iso(end_dt),
        tz_offset_min=0,
        status="recorded",
        session_id="act_solo_pref",
    )
    sess = SessionRepo(db).set_derived(
        "auth-user",
        sess.id,
        Derived(
            duration_s=1800,
            moving_s=1800,
            distance_m=2000.0,
            ascent_m=1.0,
            steps=1800,
            cadence_spm=60.0,
            point_count=30,
            status="recorded",
        ),
    )

    fills = enrich_movement_session_from_wearables(
        db, "auth-user", sess, store=store
    )
    assert fills["avg_hr"] == 92
    assert fills["max_hr"] == 94


def test_wearable_elevation_enrichment_only_fully_contained(db):
    end_dt = BASE + timedelta(minutes=30)
    # Fully contained wearable session contributes its gain/loss.
    _insert_wearable_session(
        db,
        "ws_elev_inside",
        started_at=BASE + timedelta(minutes=5),
        ended_at=BASE + timedelta(minutes=25),
    )
    _insert_wearable_analytics(
        db,
        "ws_elev_inside",
        {"elevation_gain_m": 12.5, "elevation_loss_m": 4.0},
    )
    # Partially overlapping session must NOT be attributed (over-attribution).
    _insert_wearable_session(
        db,
        "ws_elev_partial",
        started_at=BASE - timedelta(minutes=10),
        ended_at=BASE + timedelta(minutes=20),
    )
    _insert_wearable_analytics(
        db,
        "ws_elev_partial",
        {"elevation_gain_m": 99.0, "elevation_loss_m": 99.0},
    )
    sess = SessionRepo(db).create(
        "auth-user",
        kind="walk",
        source="tap",
        started_at=_iso(BASE),
        ended_at=_iso(end_dt),
        tz_offset_min=0,
        status="recorded",
        session_id="act_elev",
    )
    sess = SessionRepo(db).set_derived(
        "auth-user",
        sess.id,
        Derived(
            duration_s=1800,
            moving_s=1800,
            distance_m=2000.0,
            steps=1800,
            cadence_spm=60.0,
            avg_hr=90,
            max_hr=120,
            point_count=30,
            status="recorded",
        ),
    )

    fills = enrich_movement_session_from_wearables(db, "auth-user", sess, store=None)
    assert fills == {"ascent_m": 12.5, "descent_m": 4.0}


def test_wearable_elevation_requires_both_phone_ascent_and_descent_zero(db):
    end_dt = BASE + timedelta(minutes=30)
    _insert_wearable_session(db, "ws_elev_keep", ended_at=end_dt)
    _insert_wearable_analytics(
        db,
        "ws_elev_keep",
        {"elevation_gain_m": 12.5, "elevation_loss_m": 4.0},
    )
    for idx, (ascent_m, descent_m) in enumerate(
        ((5.0, 0.0), (0.0, 2.0), (5.0, 2.0))
    ):
        sess = SessionRepo(db).create(
            "auth-user",
            kind="walk",
            source="tap",
            started_at=_iso(BASE),
            ended_at=_iso(end_dt),
            tz_offset_min=0,
            status="recorded",
            session_id=f"act_elev_keep_{idx}",
        )
        sess = SessionRepo(db).set_derived(
            "auth-user",
            sess.id,
            Derived(
                duration_s=1800,
                moving_s=1800,
                distance_m=2000.0,
                ascent_m=ascent_m,
                descent_m=descent_m,
                steps=1800,
                cadence_spm=60.0,
                avg_hr=90,
                max_hr=120,
                point_count=30,
                status="recorded",
            ),
        )
        fills = enrich_movement_session_from_wearables(
            db, "auth-user", sess, store=None
        )
        assert "ascent_m" not in fills
        assert "descent_m" not in fills
        assert "elevation_gain_m" not in fills


def test_http_get_enriches_wearable_elevation_when_phone_flat(
    client, auth_headers, api_db
):
    duration_s = 600
    end_dt = BASE + timedelta(seconds=duration_s)
    res = client.post(
        "/v1/movement/sessions",
        json={
            "started_at": _iso(BASE),
            "kind": "walk",
            "source": "tap",
            "tz_offset_min": 0,
        },
        headers=auth_headers,
    )
    assert res.status_code == 201
    act_id = res.json()["id"]
    points = []
    for idx in range(duration_s + 1):
        pos = WGS84.Direct(0.0, 0.0, 0.0, idx * 1.4)
        points.append(
            {
                "t_ms": BASE_MS + idx * 1000,
                "lat": pos["lat2"],
                "lon": pos["lon2"],
                "ele_m": 10.0,
                "accuracy_m": 4.0,
            }
        )
    up = client.post(
        f"/v1/movement/sessions/{act_id}/points",
        json={"from_seq": 0, "points": points},
        headers=auth_headers,
    )
    assert up.status_code == 200
    comp = client.post(
        f"/v1/movement/sessions/{act_id}/complete",
        json={"ended_at": _iso(end_dt), "point_count": len(points)},
        headers=auth_headers,
    )
    assert comp.status_code == 200
    assert comp.json()["session"]["ascent_m"] == 0.0
    assert comp.json()["session"]["descent_m"] == 0.0

    # Late watch upload with barometric gain/loss fully inside the walk.
    _insert_wearable_session(api_db, "ws_late_elev", ended_at=end_dt)
    _insert_wearable_analytics(
        api_db,
        "ws_late_elev",
        {"elevation_gain_m": 7.5, "elevation_loss_m": 2.0},
    )

    got = client.get(f"/v1/movement/sessions/{act_id}", headers=auth_headers)
    assert got.status_code == 200
    body = got.json()
    assert body["ascent_m"] == 7.5
    assert body["descent_m"] == 2.0
    stored = SessionRepo(api_db).get("auth-user", act_id)
    assert stored.ascent_m == 7.5
    assert stored.descent_m == 2.0


def test_complete_keeps_phone_elevation_over_wearable_summary(
    client, auth_headers, api_db
):
    duration_s = 600
    end_dt = BASE + timedelta(seconds=duration_s)
    res = client.post(
        "/v1/movement/sessions",
        json={
            "started_at": _iso(BASE),
            "kind": "walk",
            "source": "tap",
            "tz_offset_min": 0,
        },
        headers=auth_headers,
    )
    assert res.status_code == 201
    act_id = res.json()["id"]
    points = []
    for idx in range(duration_s + 1):
        pos = WGS84.Direct(0.0, 0.0, 0.0, idx * 1.4)
        points.append(
            {
                "t_ms": BASE_MS + idx * 1000,
                "lat": pos["lat2"],
                "lon": pos["lon2"],
                "ele_m": 10.0 + idx * 0.1,
                "accuracy_m": 4.0,
            }
        )
    up = client.post(
        f"/v1/movement/sessions/{act_id}/points",
        json={"from_seq": 0, "points": points},
        headers=auth_headers,
    )
    assert up.status_code == 200
    # Watch uploads first with a large barometric gain inside the walk.
    _insert_wearable_session(api_db, "ws_elev_phone", ended_at=end_dt)
    _insert_wearable_analytics(
        api_db,
        "ws_elev_phone",
        {"elevation_gain_m": 999.0, "elevation_loss_m": 555.0},
    )
    comp = client.post(
        f"/v1/movement/sessions/{act_id}/complete",
        json={"ended_at": _iso(end_dt), "point_count": len(points)},
        headers=auth_headers,
    )
    assert comp.status_code == 200
    session = comp.json()["session"]
    assert session["ascent_m"] > 10.0
    assert session["ascent_m"] != 999.0
    assert session["descent_m"] != 555.0


def test_http_complete_and_late_sync_get_session(client, auth_headers, api_db):
    store = client.app.state.wearables_store
    duration_s = 600
    end_dt = BASE + timedelta(seconds=duration_s)

    # 1) Create & upload a 10-minute phone movement session (no HR, no steps).
    res = client.post(
        "/v1/movement/sessions",
        json={"started_at": _iso(BASE), "kind": "walk", "source": "tap", "tz_offset_min": 0},
        headers=auth_headers,
    )
    assert res.status_code == 201
    act_id = res.json()["id"]

    points = []
    for idx in range(duration_s + 1):
        pos = WGS84.Direct(0.0, 0.0, 0.0, idx * 1.4)
        points.append(
            {
                "t_ms": BASE_MS + idx * 1000,
                "lat": pos["lat2"],
                "lon": pos["lon2"],
                "ele_m": 10.0,
                "accuracy_m": 4.0,
            }
        )
    up = client.post(
        f"/v1/movement/sessions/{act_id}/points",
        json={"from_seq": 0, "points": points},
        headers=auth_headers,
    )
    assert up.status_code == 200

    # Complete BEFORE watch uploads -> steps/hr are None.
    comp = client.post(
        f"/v1/movement/sessions/{act_id}/complete",
        json={"ended_at": _iso(end_dt), "point_count": len(points)},
        headers=auth_headers,
    )
    assert comp.status_code == 200
    assert comp.json()["session"]["steps"] is None
    assert comp.json()["session"]["avg_hr"] is None

    # 2) Watch uploads late!
    _insert_wearable_session(api_db, "ws_late", ended_at=end_dt)
    _write_step_chunk(
        api_db,
        store,
        session_id="ws_late",
        chunk_id="chk_0",
        sequence=0,
        samples=[(0, 100.0), (duration_s * 1000, 1300.0)],
    )
    _insert_burst_rollup(
        api_db,
        session_id="ws_late",
        start_utc_ms=BASE_MS + 60_000,
        end_utc_ms=BASE_MS + 90_000,
        hr_bpm=124.0,
        quality_tier="pass",
    )

    # 3) GET /v1/movement/sessions/{id} enriches at read-time and persists!
    got = client.get(f"/v1/movement/sessions/{act_id}", headers=auth_headers)
    assert got.status_code == 200
    body = got.json()
    assert body["steps"] == 1200
    assert body["cadence_spm"] == 120.0
    assert body["avg_hr"] == 124
    assert body["max_hr"] == 124

    stored = SessionRepo(api_db).get("auth-user", act_id)
    assert stored.steps == 1200
    assert stored.avg_hr == 124


def test_missing_wearables_tables_degrades_gracefully(db):
    _ensure_user_device(db)
    end_dt = BASE + timedelta(minutes=10)
    sess = SessionRepo(db).create(
        "auth-user",
        kind="walk",
        source="tap",
        started_at=_iso(BASE),
        ended_at=_iso(end_dt),
        tz_offset_min=0,
        status="recorded",
        session_id="act_missing_tables",
    )
    db.execute("DROP TABLE wearable_burst_rollups")
    db.execute("DROP TABLE wearable_chunks")
    db.execute("DROP TABLE wearable_session_analytics")
    db.commit()

    assert enrich_movement_session_from_wearables(db, "auth-user", sess, store=None) == {}


def test_elevation_enriched_from_pressure_chunks_on_continuous_session(db, tmp_path):
    """Active eco_continuous sessions (ended_at IS NULL, partial overlap) enrich ascent/descent."""
    from app.modules.wearables.store import WearablesStore

    _ensure_user_device(db)
    store = WearablesStore(tmp_path / "wear")
    store.ensure()
    walk_start = BASE
    walk_end = BASE + timedelta(minutes=10)
    ws_anchor = BASE - timedelta(hours=1)
    ws_anchor_ms = int(ws_anchor.timestamp() * 1000)
    anchor_ns = 1_000_000_000_000
    _insert_wearable_session(db, "ws_cont_p", started_at=ws_anchor, ended_at=None)
    db.execute(
        "UPDATE wearable_sessions SET anchor_utc_ms = ?, anchor_elapsed_ns = ? WHERE id = 'ws_cont_p'",
        (ws_anchor_ms, anchor_ns),
    )

    samples: list[tuple[int, float]] = []
    for sec in range(120):
        offset_ms = (3600 + sec) * 1000
        if sec < 30:
            p = 1013.25
        elif sec < 70:
            p = 1013.25 - 1.2 * ((sec - 30) / 40.0)
        else:
            p = 1012.05
        samples.append((offset_ms, p))
    lines = [
        json.dumps(
            {
                "v": 1,
                "s": "pressure",
                "t": anchor_ns + offset_ms * 1_000_000,
                "u": ws_anchor_ms + offset_ms,
                "a": 3,
                "x": [p],
                "q": idx,
            }
        )
        for idx, (offset_ms, p) in enumerate(samples)
    ]
    gz = gzip.compress(("\n".join(lines) + "\n").encode("utf-8"))
    receipt = store.write_chunk(
        user_id="auth-user",
        session_id="ws_cont_p",
        stream="pressure",
        chunk_id="chk_p0",
        expected_sha256=hashlib.sha256(gz).hexdigest(),
        expected_samples=len(samples),
        body=gz,
    )
    db.execute(
        """
        INSERT INTO wearable_chunks (
            session_id, chunk_id, user_id, stream, sequence, sample_count,
            byte_size, uncompressed_bytes, sha256,
            first_elapsed_ns, last_elapsed_ns, first_utc_ms, last_utc_ms,
            rel_path, received_at
        ) VALUES ('ws_cont_p', 'chk_p0', 'auth-user', 'pressure', 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            len(samples),
            receipt.compressed_bytes,
            receipt.uncompressed_bytes,
            receipt.sha256,
            anchor_ns + samples[0][0] * 1_000_000,
            anchor_ns + samples[-1][0] * 1_000_000,
            ws_anchor_ms + samples[0][0],
            ws_anchor_ms + samples[-1][0],
            receipt.rel_path,
            _iso(BASE),
        ),
    )
    db.commit()

    sess = SessionRepo(db).create(
        "auth-user",
        kind="walk",
        source="tap",
        started_at=_iso(walk_start),
        ended_at=_iso(walk_end),
        tz_offset_min=0,
        status="recorded",
        session_id="act_cont_p",
    )
    sess = SessionRepo(db).set_derived(
        "auth-user",
        sess.id,
        Derived(duration_s=600, moving_s=600, distance_m=800.0, point_count=10, status="recorded"),
    )

    fills = enrich_movement_session_from_wearables(db, "auth-user", sess, store=store)
    assert "ascent_m" in fills
    assert 8.0 <= fills["ascent_m"] <= 12.0

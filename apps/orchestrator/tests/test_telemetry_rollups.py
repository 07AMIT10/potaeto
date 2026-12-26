import sqlite3

import pytest

from app.modules.telemetry.connection import connect_telemetry_db
from app.modules.telemetry.rollups import (
    ROLLUP_WATERMARK_KEY,
    catch_up_rollups,
    maintain_rollups,
    needs_catch_up,
    prune_table,
    prune_telemetry,
    rebuild_rollup,
    reclaim_free_pages,
)
from app.modules.telemetry.schema import ensure_telemetry_schema


def _insert(conn, ts_ms, temp, hum):
    conn.execute(
        "INSERT INTO sensor_samples (ts_ms, source, temp_c, hum_pct, quality, extra_json) "
        "VALUES (?, 'usb', ?, ?, 0, '{}')",
        (ts_ms, temp, hum),
    )


def _seed_minutes(conn, base_ms: int, minutes: int) -> None:
    """Seed one full minute of 1 Hz frames per bucket."""
    conn.executemany(
        "INSERT INTO sensor_samples (ts_ms, source, temp_c, hum_pct, quality, extra_json) "
        "VALUES (?, 'usb', ?, 50.0, 0, '{}')",
        [
            (base_ms + minute * 60_000 + second * 1000, 20.0 + minute)
            for minute in range(minutes)
            for second in range(60)
        ],
    )


def test_1m_rollup_math(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    base = 1_800_000_000_000
    for i in range(120):
        _insert(conn, base + i * 1000, 20.0 + i, 50.0)
    conn.commit()
    rebuild_rollup(conn, "1m", since_ms=base, until_ms=base + 120_000)
    rows = conn.execute("SELECT * FROM telemetry_1m ORDER BY bucket_ms").fetchall()
    assert len(rows) == 2
    assert rows[0]["n"] == 60
    assert rows[0]["temp_avg"] == 49.5
    assert rows[0]["temp_min"] == 20.0
    assert rows[0]["temp_max"] == 79.0
    assert rows[1]["n"] == 60
    assert rows[1]["temp_avg"] == 109.5
    assert rows[1]["temp_min"] == 80.0
    assert rows[1]["temp_max"] == 139.0
    assert rows[1]["hum_avg"] == 50.0
    conn.close()


def test_rollup_is_idempotent(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    base = 1_800_000_000_000
    for i in range(60):
        _insert(conn, base + i * 1000, 20.0, 50.0)
    conn.commit()
    rebuild_rollup(conn, "1m", since_ms=base, until_ms=base + 60_000)
    rebuild_rollup(conn, "1m", since_ms=base, until_ms=base + 60_000)
    assert conn.execute("SELECT COUNT(*) FROM telemetry_1m").fetchone()[0] == 1
    conn.close()


def test_late_frame_rebuilds_the_closed_bucket(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    base = 1_800_000_000_000
    _insert(conn, base + 1_000, 20.0, 50.0)
    conn.commit()
    rebuild_rollup(conn, "1m", since_ms=base, until_ms=base + 60_000)
    _insert(conn, base + 2_000, 30.0, 60.0)  # late frame in the same bucket
    conn.commit()
    maintain_rollups(conn, now_ms=base + 120_000)
    row = conn.execute("SELECT n, temp_avg FROM telemetry_1m").fetchone()
    assert row["n"] == 2
    assert row["temp_avg"] == 25.0
    conn.close()


def test_catch_up_rebuilds_every_bucket_after_rollups_are_deleted(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    base = 1_800_000_000_000
    _seed_minutes(conn, base, 10)
    conn.commit()
    rebuild_rollup(conn, "1m", since_ms=base, until_ms=base + 10 * 60_000)
    conn.execute("DELETE FROM telemetry_1m")
    conn.commit()

    written = catch_up_rollups(conn, now_ms=base + 10 * 60_000)

    rows = conn.execute(
        "SELECT bucket_ms, n FROM telemetry_1m ORDER BY bucket_ms"
    ).fetchall()
    assert [row["bucket_ms"] for row in rows] == [
        base + minute * 60_000 for minute in range(10)
    ]
    assert [row["n"] for row in rows] == [60] * 10
    assert written >= 10
    watermark = conn.execute(
        "SELECT value FROM telemetry_meta WHERE key = ?", (ROLLUP_WATERMARK_KEY,)
    ).fetchone()
    assert int(watermark["value"]) == base + 10 * 60_000

    # A second pass over the same instant has no new raw range to cover.
    assert catch_up_rollups(conn, now_ms=base + 10 * 60_000) == 0
    assert conn.execute("SELECT COUNT(*) FROM telemetry_1m").fetchone()[0] == 10
    conn.close()


def test_catch_up_bridges_a_restart_gap_after_two_minutes(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    base = 1_800_000_000_000
    _seed_minutes(conn, base, 10)
    conn.commit()

    # First boot rolls up the two closed minutes it can see.
    assert catch_up_rollups(conn, now_ms=base + 2 * 60_000) == 2
    # Steady state keeps the watermark moving while the process is up.
    maintain_rollups(conn, now_ms=base + 3 * 60_000)
    # Restart seven minutes later: the watermark lag is visible and catch-up
    # only fills the missing 3..9 range.
    assert needs_catch_up(conn, now_ms=base + 10 * 60_000)
    assert catch_up_rollups(conn, now_ms=base + 10 * 60_000) == 7

    rows = conn.execute(
        "SELECT bucket_ms, n FROM telemetry_1m ORDER BY bucket_ms"
    ).fetchall()
    assert [row["bucket_ms"] for row in rows] == [
        base + minute * 60_000 for minute in range(10)
    ]
    assert [row["n"] for row in rows] == [60] * 10
    conn.close()


def test_recent_deleted_buckets_are_repaired_without_a_restart(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    base = 1_800_000_000_000
    now = base + 15 * 60_000
    _seed_minutes(conn, base, 15)
    conn.commit()
    assert catch_up_rollups(conn, now_ms=now) == 15

    # A current, intact watermark is not a reason to rebuild anything.
    assert not needs_catch_up(conn, now_ms=now)
    assert catch_up_rollups(conn, now_ms=now) == 0

    # Lose the last five finished buckets while the process keeps running.
    conn.execute(
        "DELETE FROM telemetry_1m WHERE bucket_ms >= ?",
        (base + 10 * 60_000,),
    )
    conn.commit()
    # The steady-state pass refills only its usual two buckets; the older three
    # remain missing until the self-healing branch sees the damaged tail.
    maintain_rollups(conn, now_ms=now)
    assert conn.execute("SELECT COUNT(*) FROM telemetry_1m").fetchone()[0] == 12
    assert needs_catch_up(conn, now_ms=now)
    assert catch_up_rollups(conn, now_ms=now) == 5

    rows = conn.execute(
        "SELECT bucket_ms, n FROM telemetry_1m ORDER BY bucket_ms"
    ).fetchall()
    assert [row["bucket_ms"] for row in rows] == [
        base + minute * 60_000 for minute in range(15)
    ]
    assert [row["n"] for row in rows] == [60] * 15
    assert not needs_catch_up(conn, now_ms=now)
    conn.close()


def test_prune_table_is_batched(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    for i in range(10):
        _insert(conn, i, 20.0, 50.0)
    conn.commit()
    deleted = prune_table(conn, "sensor_samples", "ts_ms", 5, batch_size=3)
    assert deleted == 5
    assert conn.execute("SELECT COUNT(*) FROM sensor_samples").fetchone()[0] == 5
    conn.close()


def test_1h_weighted_average_uses_per_field_counts(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    base = 1_800_000_000_000  # aligned to both a minute and an hour
    # ``n`` deliberately exceeds ``n_temp`` so frame-count weighting would give
    # (40*20 + 40*30) / 80 = 25.0 instead of the per-field 26.67.
    conn.execute(
        "INSERT INTO telemetry_1m (bucket_ms, n, n_temp, temp_avg, temp_min, temp_max)"
        " VALUES (?, 40, 10, 20.0, 18.0, 22.0)",
        (base,),
    )
    conn.execute(
        "INSERT INTO telemetry_1m (bucket_ms, n, n_temp, temp_avg, temp_min, temp_max)"
        " VALUES (?, 40, 20, 30.0, 25.0, 35.0)",
        (base + 60_000,),
    )
    conn.commit()
    rebuild_rollup(conn, "1h", since_ms=base, until_ms=base + 3_600_000)
    row = conn.execute("SELECT * FROM telemetry_1h").fetchone()
    assert row["n"] == 80
    assert row["n_temp"] == 30
    assert row["temp_avg"] == pytest.approx(26.67, abs=0.01)
    assert row["temp_min"] == 18.0
    assert row["temp_max"] == 35.0
    conn.close()


def test_1h_state_last_comes_from_the_latest_1m_bucket(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    base = 1_800_000_000_000
    # Inserted out of order: ordering must come from bucket_ms, not row order.
    conn.execute(
        "INSERT INTO telemetry_1m (bucket_ms, n, state_last) VALUES (?, 1, 'active')",
        (base + 60_000,),
    )
    conn.execute(
        "INSERT INTO telemetry_1m (bucket_ms, n, state_last) VALUES (?, 1, 'idle')",
        (base,),
    )
    conn.commit()
    rebuild_rollup(conn, "1h", since_ms=base, until_ms=base + 3_600_000)
    row = conn.execute("SELECT state_last FROM telemetry_1h").fetchone()
    assert row["state_last"] == "active"
    conn.close()


def test_prune_telemetry_keeps_the_configured_windows(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    day = 86_400_000
    now = 2_000 * day
    _insert(conn, now - 8 * day, 20.0, 50.0)  # older than the 7d raw window
    _insert(conn, now - 6 * day, 20.0, 50.0)  # inside it
    conn.execute(
        "INSERT INTO telemetry_1m (bucket_ms, n) VALUES (?, 1)", (now - 181 * day,)
    )
    conn.execute(
        "INSERT INTO telemetry_1m (bucket_ms, n) VALUES (?, 1)", (now - 179 * day,)
    )
    conn.execute(
        "INSERT INTO telemetry_1h (bucket_ms, n) VALUES (?, 1)", (now - 1_826 * day,)
    )
    conn.execute(
        "INSERT INTO telemetry_1h (bucket_ms, n) VALUES (?, 1)", (now - 1_824 * day,)
    )
    conn.execute(
        "INSERT INTO telemetry_1d (bucket_ms, n) VALUES (?, 1)", (now - 10_000 * day,)
    )
    conn.commit()

    deleted = prune_telemetry(conn, now_ms=now)

    assert deleted == {"sensor_samples": 1, "telemetry_1m": 1, "telemetry_1h": 1}
    assert [r[0] for r in conn.execute("SELECT ts_ms FROM sensor_samples")] == [
        now - 6 * day
    ]
    assert [r[0] for r in conn.execute("SELECT bucket_ms FROM telemetry_1m")] == [
        now - 179 * day
    ]
    assert [r[0] for r in conn.execute("SELECT bucket_ms FROM telemetry_1h")] == [
        now - 1_824 * day
    ]
    # Day rollups are small enough to keep forever.
    assert conn.execute("SELECT COUNT(*) FROM telemetry_1d").fetchone()[0] == 1
    conn.close()


@pytest.mark.parametrize(
    ("table", "ts_column"),
    [
        ("sensor_samples_archive", "ts_ms"),
        ("sensor_samples", "device_ms"),
    ],
)
def test_prune_table_rejects_targets_outside_the_allowlist(tmp_path, table, ts_column):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    with pytest.raises(ValueError):
        prune_table(conn, table, ts_column, 0)
    conn.close()


def _insert_padded(conn, ts_ms: int, count: int) -> None:
    conn.executemany(
        "INSERT INTO sensor_samples (ts_ms, source, temp_c, hum_pct, quality, extra_json) "
        "VALUES (?, 'usb', 20.0, 50.0, 0, ?)",
        [(ts_ms, "x" * 300) for _ in range(count)],
    )


def test_prune_telemetry_reclaims_free_pages(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    day = 86_400_000
    now = 2_000 * day
    _insert_padded(conn, now - 8 * day, 800)
    _insert(conn, now - day, 20.0, 50.0)
    conn.commit()
    pages_before = conn.execute("PRAGMA page_count").fetchone()[0]
    assert pages_before > 20

    deleted = prune_telemetry(conn, now_ms=now)

    assert deleted == {
        "sensor_samples": 800,
        "telemetry_1m": 0,
        "telemetry_1h": 0,
    }
    assert conn.execute("SELECT COUNT(*) FROM sensor_samples").fetchone()[0] == 1
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] == 0
    assert conn.execute("PRAGMA page_count").fetchone()[0] < pages_before
    # Running retention again is a no-op and stays compact.
    assert prune_telemetry(conn, now_ms=now) == {
        "sensor_samples": 0,
        "telemetry_1m": 0,
        "telemetry_1h": 0,
    }
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] == 0
    conn.close()


def test_reclaim_free_pages_respects_budget(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    _insert_padded(conn, 1_000, 1_000)
    _insert_padded(conn, 2_000, 1)
    conn.execute("DELETE FROM sensor_samples WHERE ts_ms < ?", (2_000,))
    conn.commit()
    free_before = conn.execute("PRAGMA freelist_count").fetchone()[0]
    assert free_before > 5

    reclaimed = reclaim_free_pages(conn, max_pages=2)

    assert 0 < reclaimed <= 2
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] == free_before - reclaimed
    with pytest.raises(ValueError):
        reclaim_free_pages(conn, max_pages=0)
    with pytest.raises(ValueError):
        prune_telemetry(conn, now_ms=2_000, vacuum_pages=0)
    assert conn.execute("SELECT COUNT(*) FROM sensor_samples").fetchone()[0] == 1
    conn.close()


def test_reclaim_free_pages_is_noop_without_incremental_auto_vacuum(tmp_path):
    conn = sqlite3.connect(tmp_path / "legacy.db")
    conn.execute("PRAGMA auto_vacuum=NONE")
    conn.execute("CREATE TABLE t (value TEXT)")
    conn.executemany("INSERT INTO t VALUES (?)", [("x" * 300,) for _ in range(500)])
    conn.execute("DELETE FROM t WHERE rowid > 1")
    conn.commit()
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] > 0

    assert reclaim_free_pages(conn, max_pages=100) == 0
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] > 0
    conn.close()

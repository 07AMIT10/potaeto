from app.telemetry.connection import connect_telemetry_db
from app.telemetry.rollups import maintain_rollups, prune_table, rebuild_rollup
from app.telemetry.schema import ensure_telemetry_schema


def _insert(conn, ts_ms, temp, hum):
    conn.execute(
        "INSERT INTO sensor_samples (ts_ms, source, temp_c, hum_pct, quality, extra_json) "
        "VALUES (?, 'usb', ?, ?, 0, '{}')",
        (ts_ms, temp, hum),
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

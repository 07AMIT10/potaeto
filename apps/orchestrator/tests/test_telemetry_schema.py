"""Tests for the telemetry database schema and connection helpers."""

import sqlite3

import pytest

from app.modules.telemetry.connection import (
    connect_host_db,
    connect_host_readonly,
    connect_telemetry_db,
    connect_telemetry_readonly,
)
from app.modules.telemetry.schema import (
    SENSOR_SAMPLE_COLUMNS,
    TELEMETRY_SCHEMA_VERSION,
    ensure_telemetry_schema,
)


def test_schema_creates_tables_and_is_idempotent(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    ensure_telemetry_schema(conn)
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    assert {"sensor_samples", "telemetry_1m", "telemetry_1h", "telemetry_1d",
            "telemetry_meta"} <= tables
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
    assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2  # INCREMENTAL
    conn.close()


def test_schema_converts_legacy_auto_vacuum_database_once(tmp_path):
    path = tmp_path / "legacy.db"
    legacy = sqlite3.connect(path)
    legacy.execute("PRAGMA journal_mode=WAL")
    legacy.execute("PRAGMA auto_vacuum=NONE")
    legacy.execute("CREATE TABLE legacy_marker (value TEXT)")
    legacy.execute("INSERT INTO legacy_marker VALUES ('preserved')")
    legacy.commit()
    assert legacy.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
    legacy.close()

    conn = connect_telemetry_db(path)
    ensure_telemetry_schema(conn)
    try:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT value FROM legacy_marker").fetchone()[0] == (
            "preserved"
        )
        # A second startup must be a no-op and keep the converted mode.
        ensure_telemetry_schema(conn)
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
    finally:
        conn.close()


def test_schema_version_is_recorded(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    row = conn.execute(
        "SELECT value FROM telemetry_meta WHERE key='schema_version'"
    ).fetchone()
    assert row is not None and int(row[0]) == TELEMETRY_SCHEMA_VERSION
    conn.close()


def test_readonly_connection_rejects_writes(tmp_path):
    path = tmp_path / "telemetry.db"
    conn = connect_telemetry_db(path)
    ensure_telemetry_schema(conn)
    conn.close()

    ro = connect_telemetry_readonly(path)
    assert ro.execute("PRAGMA query_only").fetchone()[0] == 1
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("INSERT INTO sensor_samples (ts_ms, source) VALUES (1, 'usb')")
    ro.close()


def test_writer_connection_creates_parent_directory(tmp_path):
    path = tmp_path / "nested" / "telemetry.db"
    conn = connect_telemetry_db(path)
    ensure_telemetry_schema(conn)
    assert path.exists()
    conn.close()


def test_sensor_sample_columns_match_insert_order(tmp_path):
    assert SENSOR_SAMPLE_COLUMNS == (
        "ts_ms", "source", "device_ms", "temp_c", "hum_pct", "press_hpa",
        "light", "sound", "prox", "ax", "ay", "az", "gx", "gy", "gz",
        "mx", "my", "mz", "state", "state_code", "gesture", "confidence",
        "error_code", "quality", "extra_json",
    )

    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    placeholders = ", ".join("?" for _ in SENSOR_SAMPLE_COLUMNS)
    columns = ", ".join(SENSOR_SAMPLE_COLUMNS)
    row = {
        "ts_ms": 1_700_000_000_000,
        "source": "usb",
        "device_ms": 1234,
        "temp_c": 21.5,
        "hum_pct": 48.0,
        "press_hpa": 1013.2,
        "light": 12.0,
        "sound": 3.0,
        "prox": 1,
        "ax": 0.1,
        "ay": 0.2,
        "az": 0.3,
        "gx": 0.0,
        "gy": 0.0,
        "gz": 0.0,
        "mx": 1.0,
        "my": 2.0,
        "mz": 3.0,
        "state": "idle",
        "state_code": 0,
        "gesture": 0,
        "confidence": 90,
        "error_code": None,
        "quality": 0,
        "extra_json": "{}",
    }
    values = [row[name] for name in SENSOR_SAMPLE_COLUMNS]
    conn.execute(
        f"INSERT INTO sensor_samples ({columns}) VALUES ({placeholders})", values
    )
    assert conn.execute("SELECT COUNT(*) FROM sensor_samples").fetchone()[0] == 1
    conn.close()


def test_rollup_tables_carry_per_field_counts(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    expected = {"n_temp", "n_hum", "n_press", "n_light", "n_sound", "n_prox"}
    for table in ("telemetry_1m", "telemetry_1h", "telemetry_1d"):
        columns = {
            row[1] for row in conn.execute(f"PRAGMA table_info({table})")
        }
        assert "n" in columns
        assert expected <= columns
    conn.close()


def test_host_connections_use_smaller_caches_and_create_parent(tmp_path):
    path = tmp_path / "nested" / "host.db"
    conn = connect_host_db(path)
    assert path.exists()
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
    assert conn.execute("PRAGMA cache_size").fetchone()[0] == -8000  # 8 MB
    assert conn.execute("PRAGMA mmap_size").fetchone()[0] == 33_554_432  # 32 MB
    conn.execute("CREATE TABLE IF NOT EXISTS host_samples (ts_ms INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO host_samples (ts_ms) VALUES (1)")
    conn.commit()
    conn.close()

    ro = connect_host_readonly(path)
    assert ro.execute("PRAGMA query_only").fetchone()[0] == 1
    assert ro.execute("SELECT COUNT(*) FROM host_samples").fetchone()[0] == 1
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("INSERT INTO host_samples (ts_ms) VALUES (2)")
    ro.close()

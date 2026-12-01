"""Tests for the host sampler and host.db schema (Task 5)."""

from app.telemetry import host_sample as host_sample_module
from app.telemetry.connection import connect_host_db
from app.telemetry.host_sample import (
    HostSampleState,
    collect_host_sample,
    compute_cpu_pct,
    load_state,
    main,
    save_state,
    write_host_sample,
)
from app.telemetry.host_schema import HOST_SAMPLE_COLUMNS, ensure_host_schema


def test_cpu_percent_from_deltas():
    prev = HostSampleState(ts_ms=1_000, cpu_total=1000, cpu_idle=800)
    assert compute_cpu_pct(prev, cpu_total=1300, cpu_idle=900) == 66.67
    assert compute_cpu_pct(prev, cpu_total=1000, cpu_idle=800) is None


def test_missing_sysfs_is_none_not_zero(monkeypatch):
    monkeypatch.setattr("pathlib.Path.read_text", lambda self, **kw: None)
    sample = collect_host_sample(now_ms=1, state=None)
    assert sample["battery_pct"] is None
    assert sample["cpu_temp_c"] is None
    assert sample["wifi_rssi_dbm"] is None


def test_host_state_round_trips(tmp_path):
    path = tmp_path / "host-sample.state"
    state = HostSampleState(ts_ms=123, cpu_total=456, cpu_idle=789)
    save_state(path, state)
    assert load_state(path) == state


def test_host_schema_is_idempotent(tmp_path):
    conn = connect_host_db(tmp_path / "host.db")
    ensure_host_schema(conn)
    ensure_host_schema(conn)
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"host_samples", "host_1h", "host_1d", "host_meta"} <= tables
    conn.close()


def test_sample_has_exact_host_columns():
    sample = collect_host_sample(now_ms=42, state=None)
    assert tuple(sample) == HOST_SAMPLE_COLUMNS
    assert sample["ts_ms"] == 42
    assert sample["extra_json"] == "{}"


def test_write_host_sample_inserts_one_row_with_nulls(tmp_path):
    conn = connect_host_db(tmp_path / "host.db")
    ensure_host_schema(conn)
    write_host_sample(conn, {"ts_ms": 5})
    rows = conn.execute("SELECT * FROM host_samples").fetchall()
    assert len(rows) == 1
    assert rows[0]["ts_ms"] == 5
    assert rows[0]["battery_pct"] is None
    assert rows[0]["extra_json"] == "{}"
    conn.close()


def test_main_writes_row_and_state(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    core_db = data_dir / "potaeto.db"
    monkeypatch.setenv("POTAETO_DB_PATH", str(core_db))
    monkeypatch.delenv("POTAETO_HOST_DB_PATH", raising=False)
    monkeypatch.setattr(host_sample_module, "_read_cpu_counters", lambda: (1000, 800))

    assert main([]) == 0

    conn = connect_host_db(data_dir / "host.db")
    try:
        rows = conn.execute("SELECT ts_ms FROM host_samples").fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    state = load_state(data_dir / "host-sample.state")
    assert state is not None
    assert (state.cpu_total, state.cpu_idle) == (1000, 800)

"""Tests for the host sampler and host.db schema (Task 5)."""

import subprocess
import time

import pytest

from app.modules.telemetry import host_sample as host_sample_module
from app.modules.telemetry.connection import connect_host_db
from app.modules.telemetry.host_sample import (
    HostSampleState,
    collect_host_sample,
    compute_cpu_pct,
    load_state,
    main,
    maintain_host_rollups,
    prune_host,
    save_state,
    write_host_sample,
)
from app.modules.telemetry.host_schema import HOST_SAMPLE_COLUMNS, ensure_host_schema

ONE_HOUR_MS = 3_600_000
ONE_DAY_MS = 86_400_000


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
    conn = connect_host_db(data_dir / "host.db")
    try:
        meta = conn.execute(
            "SELECT value FROM host_meta WHERE key = 'last_prune_ms'"
        ).fetchone()
    finally:
        conn.close()
    assert meta is not None


def _logind_result(stdout: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["loginctl"], returncode=0, stdout=stdout, stderr=""
    )


def _fake_loginctl(monkeypatch, stdout: str) -> None:
    monkeypatch.setattr(
        host_sample_module.shutil, "which", lambda name: "/usr/bin/loginctl"
    )
    monkeypatch.setattr(host_sample_module, "_active_session_id", lambda: "1")
    monkeypatch.setattr(
        host_sample_module, "_run", lambda argv: _logind_result(stdout)
    )


def test_logind_idle_hint_no_is_zero(monkeypatch):
    # IdleHint=no means active now; a stale IdleSinceHint must not win.
    _fake_loginctl(
        monkeypatch,
        "LockedHint=no\nIdleHint=no\nIdleSinceHintMonotonic=123456789\n",
    )
    locked, idle_s = host_sample_module._read_logind()
    assert locked == 0
    assert idle_s == 0.0


def test_logind_idle_hint_yes_uses_monotonic_since(monkeypatch):
    since_us = int((time.monotonic() - 12.5) * 1_000_000)
    _fake_loginctl(
        monkeypatch,
        "LockedHint=yes\nIdleHint=yes"
        f"\nIdleSinceHintMonotonic={since_us}\n",
    )
    locked, idle_s = host_sample_module._read_logind()
    assert locked == 1
    assert idle_s == pytest.approx(12.5, abs=0.5)


def test_maintain_host_rollups_weighted_and_late_samples(tmp_path):
    conn = connect_host_db(tmp_path / "host.db")
    ensure_host_schema(conn)
    now = 10 * ONE_HOUR_MS + 5 * 60_000
    bucket = 9 * ONE_HOUR_MS
    write_host_sample(
        conn,
        {
            "ts_ms": bucket + 60_000,
            "cpu_pct": 10.0,
            "load1": 1.0,
            "idle_s": 0.0,
            "battery_state": "charging",
            "ac_online": 1,
        },
    )
    write_host_sample(
        conn,
        {
            "ts_ms": bucket + 120_000,
            "cpu_pct": 30.0,
            "load1": 3.0,
            "idle_s": 10.0,
            "battery_state": "discharging",
            "ac_online": 0,
        },
    )

    counts = maintain_host_rollups(conn, now_ms=now)
    assert counts == {"host_1h": 1, "host_1d": 0}
    row = conn.execute(
        "SELECT * FROM host_1h WHERE bucket_ms = ?", (bucket,)
    ).fetchone()
    assert row["n"] == 2
    assert row["n_cpu_pct"] == 2
    assert row["cpu_pct_avg"] == pytest.approx(20.0)
    assert (row["cpu_pct_min"], row["cpu_pct_max"]) == (10.0, 30.0)
    assert row["n_idle_s"] == 2
    assert row["idle_s_avg"] == pytest.approx(5.0)
    assert row["battery_state_last"] == "discharging"
    assert row["ac_online_last"] == 0

    # A late sample in the same closed bucket is folded in on the next run.
    write_host_sample(conn, {"ts_ms": bucket + 180_000, "cpu_pct": 60.0})
    maintain_host_rollups(conn, now_ms=now)
    row = conn.execute(
        "SELECT * FROM host_1h WHERE bucket_ms = ?", (bucket,)
    ).fetchone()
    assert row["n"] == 3
    assert row["n_cpu_pct"] == 3
    assert row["cpu_pct_avg"] == pytest.approx(100.0 / 3.0)
    assert row["cpu_pct_max"] == 60.0
    # A field absent from the late sample keeps its earlier count/maximum.
    assert row["n_load1"] == 2
    assert row["load1_avg"] == pytest.approx(2.0)
    conn.close()


def test_maintain_host_daily_is_weighted_from_hourly(tmp_path):
    conn = connect_host_db(tmp_path / "host.db")
    ensure_host_schema(conn)
    now = 100 * ONE_DAY_MS + 3 * ONE_HOUR_MS
    day = 99 * ONE_DAY_MS
    conn.execute(
        "INSERT INTO host_1h (bucket_ms, n, n_cpu_pct, cpu_pct_avg,"
        " cpu_pct_min, cpu_pct_max) VALUES (?, ?, ?, ?, ?, ?)",
        (day + ONE_HOUR_MS, 2, 2, 10.0, 5.0, 15.0),
    )
    conn.execute(
        "INSERT INTO host_1h (bucket_ms, n, n_cpu_pct, cpu_pct_avg,"
        " cpu_pct_min, cpu_pct_max) VALUES (?, ?, ?, ?, ?, ?)",
        (day + 2 * ONE_HOUR_MS, 1, 1, 40.0, 40.0, 40.0),
    )
    conn.commit()

    counts = maintain_host_rollups(conn, now_ms=now)
    assert counts["host_1d"] == 1
    row = conn.execute(
        "SELECT * FROM host_1d WHERE bucket_ms = ?", (day,)
    ).fetchone()
    assert row["n"] == 3
    assert row["n_cpu_pct"] == 3
    assert row["cpu_pct_avg"] == pytest.approx(20.0)  # (10*2 + 40*1) / 3
    assert (row["cpu_pct_min"], row["cpu_pct_max"]) == (5.0, 40.0)
    conn.close()


def test_prune_host_respects_cutoffs_and_keeps_daily(tmp_path):
    conn = connect_host_db(tmp_path / "host.db")
    ensure_host_schema(conn)
    now = 400 * ONE_DAY_MS
    write_host_sample(conn, {"ts_ms": now - 31 * ONE_DAY_MS})
    write_host_sample(conn, {"ts_ms": now - 29 * ONE_DAY_MS})
    conn.execute(
        "INSERT INTO host_1h (bucket_ms, n) VALUES (?, ?)",
        (now - 731 * ONE_DAY_MS, 1),
    )
    conn.execute(
        "INSERT INTO host_1h (bucket_ms, n) VALUES (?, ?)",
        (now - 729 * ONE_DAY_MS, 1),
    )
    old_day = now - 5000 * ONE_DAY_MS
    conn.execute(
        "INSERT INTO host_1d (bucket_ms, n) VALUES (?, ?)", (old_day, 1)
    )
    conn.commit()

    counts = prune_host(conn, now_ms=now)
    assert counts == {"host_samples": 1, "host_1h": 1}
    raw_timestamps = [
        row[0] for row in conn.execute("SELECT ts_ms FROM host_samples")
    ]
    assert raw_timestamps == [now - 29 * ONE_DAY_MS]
    hourly = [
        row[0] for row in conn.execute("SELECT bucket_ms FROM host_1h")
    ]
    assert hourly == [now - 729 * ONE_DAY_MS]
    assert conn.execute(
        "SELECT COUNT(*) FROM host_1d WHERE bucket_ms = ?", (old_day,)
    ).fetchone()[0] == 1
    conn.close()


def test_hourly_prune_gate(tmp_path):
    conn = connect_host_db(tmp_path / "host.db")
    ensure_host_schema(conn)
    now = 500 * ONE_DAY_MS
    write_host_sample(conn, {"ts_ms": now - 31 * ONE_DAY_MS})

    first = host_sample_module._maybe_prune_host(conn, now_ms=now)
    assert first == {"host_samples": 1, "host_1h": 0}
    meta = conn.execute(
        "SELECT value FROM host_meta WHERE key = 'last_prune_ms'"
    ).fetchone()
    assert meta is not None and int(meta[0]) == now

    # A second eligible row waits for the next hourly window.
    write_host_sample(conn, {"ts_ms": now - 31 * ONE_DAY_MS + 1000})
    assert (
        host_sample_module._maybe_prune_host(
            conn, now_ms=now + 30 * 60_000
        )
        is None
    )
    assert conn.execute("SELECT COUNT(*) FROM host_samples").fetchone()[0] == 1

    second = host_sample_module._maybe_prune_host(
        conn, now_ms=now + 61 * 60_000
    )
    assert second == {"host_samples": 1, "host_1h": 0}
    assert conn.execute("SELECT COUNT(*) FROM host_samples").fetchone()[0] == 0
    conn.close()


def test_wifi_rssi_parses_wlp_line(monkeypatch):
    wireless = (
        "Inter-| sta-|   Quality        |     Discarded packets\n"
        " face | tus | link level noise |  nwid  crypt   frag  retry\n"
        "wlan0: 0000   70.  -40.  -256        0      0      0      0\n"
        "wlp2s0: 0000   65.  -57.  -256        0      0      0      0\n"
    )
    monkeypatch.setattr(
        host_sample_module,
        "_read_text",
        lambda path: (
            wireless if path == host_sample_module._PROC_WIRELESS else None
        ),
    )
    assert host_sample_module._read_wifi_rssi_dbm() == -57.0


def test_thermal_prefers_x86_pkg_temp(tmp_path, monkeypatch):
    root = tmp_path / "thermal"
    acpi = root / "thermal_zone0"
    acpi.mkdir(parents=True)
    (acpi / "type").write_text("acpitz\n", encoding="utf-8")
    (acpi / "temp").write_text("45000\n", encoding="utf-8")
    package = root / "thermal_zone1"
    package.mkdir()
    (package / "type").write_text("x86_pkg_temp\n", encoding="utf-8")
    (package / "temp").write_text("52000\n", encoding="utf-8")
    monkeypatch.setattr(host_sample_module, "_THERMAL_ROOT", root)
    assert host_sample_module._read_cpu_temp_c() == 52.0


def test_thermal_falls_back_to_first_positive_zone(tmp_path, monkeypatch):
    root = tmp_path / "thermal"
    cold = root / "thermal_zone0"
    cold.mkdir(parents=True)
    (cold / "type").write_text("acpitz\n", encoding="utf-8")
    (cold / "temp").write_text("0\n", encoding="utf-8")
    warm = root / "thermal_zone1"
    warm.mkdir()
    (warm / "type").write_text("acpitz\n", encoding="utf-8")
    (warm / "temp").write_text("41000\n", encoding="utf-8")
    monkeypatch.setattr(host_sample_module, "_THERMAL_ROOT", root)
    assert host_sample_module._read_cpu_temp_c() == 41.0


def test_meminfo_parsing(monkeypatch):
    meminfo = (
        "MemTotal:        8000000 kB\n"
        "MemAvailable:    2000000 kB\n"
        "SwapTotal:       1048576 kB\n"
        "SwapFree:         524288 kB\n"
    )
    monkeypatch.setattr(
        host_sample_module,
        "_read_text",
        lambda path: (
            meminfo if path == host_sample_module._PROC_MEMINFO else None
        ),
    )
    used_pct, avail_mb, swap_used_mb = host_sample_module._read_meminfo()
    assert used_pct == pytest.approx(75.0)
    assert avail_mb == pytest.approx(1953.1)
    assert swap_used_mb == pytest.approx(512.0)


def test_read_int_ignores_nan(tmp_path):
    path = tmp_path / "value"
    path.write_text("nan", encoding="utf-8")
    assert host_sample_module._read_int(path) is None


def test_write_host_sample_rejects_bad_ts(tmp_path):
    conn = connect_host_db(tmp_path / "host.db")
    ensure_host_schema(conn)
    with pytest.raises(ValueError):
        write_host_sample(conn, {})
    with pytest.raises(ValueError):
        write_host_sample(conn, {"ts_ms": "1"})
    with pytest.raises(ValueError):
        write_host_sample(conn, {"ts_ms": 1.5})
    conn.close()


def test_schema_adds_new_rollup_columns_to_old_db(tmp_path):
    conn = connect_host_db(tmp_path / "host.db")
    conn.execute(
        "CREATE TABLE host_1h (bucket_ms INTEGER PRIMARY KEY,"
        " n INTEGER NOT NULL, battery_state_last TEXT) WITHOUT ROWID"
    )
    conn.commit()
    ensure_host_schema(conn)
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(host_1h)")
    }
    assert {"n_idle_s", "idle_s_avg", "idle_s_min", "idle_s_max"} <= columns
    conn.close()

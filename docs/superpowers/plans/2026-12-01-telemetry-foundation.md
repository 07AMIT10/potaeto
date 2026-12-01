# Telemetry Foundation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Move sensor and host telemetry out of the app database into dedicated SQLite databases with typed samples, 1m/1h/1d rollups, batched writes, and a 60-second host sampler, while preserving the existing hardware history API contract.

**Architecture:** `potaeto.db` remains the app database. A new `telemetry.db` holds typed sensor samples and their rollups; a new `host.db` holds host samples and host rollups. A dedicated writer thread batches sensor frames at ~1 commit/second. The history endpoint reads rollups through a read-only connection. Each SQLite file has exactly one writer process.

**Tech Stack:** Python 3.11+, `sqlite3`, `queue`, `threading`, `dataclasses`, FastAPI, pytest; systemd timer for host sampling; no new runtime dependencies.

**Spec:** `docs/superpowers/specs/2026-12-01-insights-awareness-design.md`

## Global Constraints

- Sensor rate: ~3.7 frames/s, ~317k rows/day, 2.2M rows/7d. Current DB 917 MB; `serial_events` 799 MB + 107 MB indexes.
- SQLite runtime is 3.45.1. Do not upgrade it in this plan. Enforce **one writer process per DB file**.
- `telemetry.db` and `host.db` are new files next to `potaeto.db` by default. Paths are configurable.
- Store all times as UTC epoch milliseconds. No local-time arithmetic in storage.
- Raw sensor retention 7 days; 1m rollups 180 days; 1h rollups 5 years; 1d rollups forever. Host raw 30 days; host 1h 2 years; host 1d forever.
- No `AUTOINCREMENT`. No `UNIQUE` timestamp on raw samples (3 ms collisions were measured).
- Pressure: values below 200 are kPa and are multiplied by 10; values at or above 200 are hPa.
- Aliases: `temp`/`tempC`/`temperature`, `hum`/`humidity`, `press`/`pressHpa`/`pressure`, `light`/`a`, `sound`/`snd`, `prox`/`proximity`.
- Firmware `t` is device uptime millis, not a wall clock. Use server receive time as `ts_ms`; keep `t` as `device_ms`.
- A disabled environmental sensor reports `tempC:0`, `hum:0`, `pressHpa:0`. All three zero together means sentinel, not a reading.
- Writer: bounded queue 4096, batch 500 rows or 1.0 s, `synchronous=NORMAL`, WAL, `busy_timeout=5000`, `cache_size=64 MB`, `mmap_size=128 MB`, `temp_store=MEMORY`, `journal_size_limit=64 MB`, `secure_delete=OFF`.
- Cross-transport duplicate guard: drop a frame whose `device_ms` matches one accepted within the previous 2 seconds; count it.
- The existing `/v1/hardware/telemetry/history` response contract must not change: `points`, `fields`, `bucket`, `since`, `until`, `ok`.
- 24h chart < 50 ms; 7d chart < 100 ms. Cap the response at 2,000 points by increasing the effective bucket rather than silently truncating.
- No new runtime dependencies (no pandas, duckdb, numpy).
- Every route stays behind the existing device auth. Debug paths use the admin secret.
- Commit after every task. Use `git add` on the exact files named by the task.

## Review Focus

- **Late frames land in an already-closed bucket.** A frame arriving after the 60-second boundary must be included by rebuilding the last two closed buckets, not only the newest open one.
- **Pressure arrives in kPa and hPa in the same week.** Both must normalize to the same hPa series; a frame with `press:92` and `pressHpa:92` must not be scaled twice.
- **The device is offline for an hour.** Coverage must show missing buckets, not zeros. Detection and charts must distinguish `NULL` from `0`.
- **USB and BLE are connected at the same time.** The same physical frame must not be stored twice; the duplicate guard must count what it dropped.
- **The core shuts down mid-batch.** The writer must flush queued frames and close cleanly; the next start must not duplicate them.
- **The history endpoint reads while the writer commits.** The read must use `mode=ro`/`query_only` and never take the app `WRITE_LOCK`.
- **A backfill is interrupted.** Re-running it must resume from the watermark and must not duplicate the rows already copied.

---

### Task 1: Telemetry connection and schema

**Files:**
- Create: `apps/orchestrator/app/telemetry/__init__.py`
- Create: `apps/orchestrator/app/telemetry/schema.py`
- Create: `apps/orchestrator/app/telemetry/connection.py`
- Test: `apps/orchestrator/tests/test_telemetry_schema.py`

**Interfaces:**
- Produces: `TELEMETRY_SCHEMA_VERSION: int`
- Produces: `ensure_telemetry_schema(conn: sqlite3.Connection) -> None`
- Produces: `connect_telemetry_db(path: str | Path) -> sqlite3.Connection`
- Produces: `connect_telemetry_readonly(path: str | Path, *, busy_timeout_ms: int = 5000) -> sqlite3.Connection`
- Produces: `connect_host_db(path: str | Path) -> sqlite3.Connection` and `connect_host_readonly(path: str | Path, *, busy_timeout_ms: int = 5000) -> sqlite3.Connection` (same pragmas as telemetry, `cache_size=8 MB`, `mmap_size=32 MB`).
- Produces: `SENSOR_SAMPLE_COLUMNS: tuple[str, ...]` — the exact insert column order used by Task 3.
- The rollup DDL includes `n` plus per-field counts `n_temp`, `n_hum`, `n_press`, `n_light`, `n_sound`, `n_prox`; Task 4 uses them for weighted averages and coverage.

- [ ] **Step 1: Write the failing test**

```python
# apps/orchestrator/tests/test_telemetry_schema.py
import sqlite3

import pytest

from app.telemetry.connection import connect_telemetry_db, connect_telemetry_readonly
from app.telemetry.schema import TELEMETRY_SCHEMA_VERSION, ensure_telemetry_schema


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
    assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_telemetry_schema.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.telemetry'`.

- [ ] **Step 3: Implement the schema and connection**

`app/telemetry/schema.py` defines the DDL exactly as the spec's §9.1 and §9.2, plus a `telemetry_meta` table:

```sql
CREATE TABLE IF NOT EXISTS telemetry_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
```

`SENSOR_SAMPLE_COLUMNS` is the ordered tuple:

```python
("ts_ms", "source", "device_ms", "temp_c", "hum_pct", "press_hpa", "light",
 "sound", "prox", "ax", "ay", "az", "gx", "gy", "gz", "mx", "my", "mz",
 "state", "state_code", "gesture", "confidence", "error_code", "quality",
 "extra_json")
```

`app/telemetry/connection.py`:

```python
def connect_telemetry_db(path: str | Path) -> sqlite3.Connection:
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("PRAGMA cache_size=-64000")
    conn.execute("PRAGMA mmap_size=134217728")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA journal_size_limit=67108864")
    conn.execute("PRAGMA secure_delete=OFF")
    return conn


def connect_telemetry_readonly(path: str | Path, *, busy_timeout_ms: int = 5000) -> sqlite3.Connection:
    uri = f"{Path(path).expanduser().resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
    return conn
```

`ensure_telemetry_schema` runs the DDL inside one transaction and upserts `schema_version` with `ON CONFLICT(key) DO UPDATE`.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_telemetry_schema.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/telemetry/__init__.py apps/orchestrator/app/telemetry/schema.py apps/orchestrator/app/telemetry/connection.py apps/orchestrator/tests/test_telemetry_schema.py
git commit -m "feat(telemetry): add telemetry database schema and connections"
```

---

### Task 2: Sensor normalization

**Files:**
- Create: `apps/orchestrator/app/telemetry/normalize.py`
- Test: `apps/orchestrator/tests/test_telemetry_normalize.py`

**Interfaces:**
- Consumes: nothing from Task 1 except the column names are aligned by hand.
- Produces: `SensorSample` frozen dataclass with fields listed in `SENSOR_SAMPLE_COLUMNS`, plus `extra: dict[str, Any]`.
- Produces: `QUALITY_GAP_ADJACENT = 1`, `QUALITY_SENTINEL = 2`, `QUALITY_ALIAS_ONLY = 4`, `QUALITY_DUPLICATE = 8`.
- Produces: `canonicalize_sample(event_type: str, payload: Mapping[str, Any], *, ts_ms: int, source: str | None = None) -> SensorSample`.

- [ ] **Step 1: Write the failing test**

```python
# apps/orchestrator/tests/test_telemetry_normalize.py
from app.telemetry.normalize import (
    QUALITY_SENTINEL,
    canonicalize_sample,
)


def test_canonicalizes_a_real_frame():
    payload = {
        "a": 85, "ax": -0.015, "ay": -0.154, "az": 0.98,
        "conf": 0, "err": 0, "gest": -1, "hum": 70.2,
        "light": 85, "mx": 26.0, "my": 37.0, "mz": -52.0,
        "press": 92.0, "pressHpa": 92.0, "prox": 244,
        "s": "SLEEPING", "snd": 45, "state": 7,
        "t": 862619792, "temp": 27.7, "tempC": 27.7,
    }
    sample = canonicalize_sample("telemetry", payload, ts_ms=1_800_000_000_000)
    assert sample.source == "usb"
    assert sample.device_ms == 862619792
    assert sample.temp_c == 27.7
    assert sample.hum_pct == 70.2
    assert sample.press_hpa == 920.0  # 92 kPa -> 920 hPa, once
    assert sample.light == 85
    assert sample.sound == 45
    assert sample.prox == 244
    assert sample.state == "SLEEPING"
    assert sample.state_code == 7
    assert sample.quality == 0


def test_hpa_passthrough_is_not_scaled_twice():
    sample = canonicalize_sample(
        "telemetry", {"pressHpa": 917.0, "temp": 20.0}, ts_ms=1
    )
    assert sample.press_hpa == 917.0


def test_all_zero_environment_is_a_sentinel():
    sample = canonicalize_sample(
        "telemetry",
        {"tempC": 0, "hum": 0, "pressHpa": 0, "temp": 0, "press": 0},
        ts_ms=1,
    )
    assert sample.temp_c is None
    assert sample.hum_pct is None
    assert sample.press_hpa is None
    assert sample.quality & QUALITY_SENTINEL


def test_ble_event_uses_ble_source():
    sample = canonicalize_sample("ble_telemetry", {"temp": 20.0}, ts_ms=1)
    assert sample.source == "ble"


def test_list_aliases_and_unknown_fields():
    payload = {
        "accelerometer": [-0.1, 0.2, 0.98],
        "gyroscope": [0.1, 0.2, 0.3],
        "magnetometer": [1.0, 2.0, 3.0],
        "custom_new_field": "keep me",
    }
    sample = canonicalize_sample("telemetry", payload, ts_ms=1)
    assert (sample.ax, sample.ay, sample.az) == (-0.1, 0.2, 0.98)
    assert (sample.gx, sample.gy, sample.gz) == (0.1, 0.2, 0.3)
    assert (sample.mx, sample.my, sample.mz) == (1.0, 2.0, 3.0)
    assert sample.extra == {"custom_new_field": "keep me"}


def test_missing_fields_are_none_not_zero():
    sample = canonicalize_sample("telemetry", {}, ts_ms=1)
    assert sample.temp_c is None
    assert sample.sound is None
    assert sample.prox is None
    assert sample.extra == {}
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_telemetry_normalize.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement `canonicalize_sample`**

Rules:

- `source`: explicit `source=` wins; otherwise `ble` for `ble_telemetry`, `usb` otherwise. Strip a leading `ble_` from event types.
- `ts_ms`: required keyword; caller supplies `int(time.time() * 1000)`.
- `device_ms`: payload `t` if it is an integer.
- `temp_c`: first present of `temp`, `tempC`, `temperature`; keep `0.0` unless the all-zero sentinel rule fires.
- `hum_pct`: `hum` or `humidity`.
- `press_hpa`: collect candidates from `pressHpa`, `press`, `pressure`; for each numeric candidate, if it is `< 200`, multiply by 10; take the first present. A value of `92` from both `press` and `pressHpa` normalizes to `920.0` once.
- `light`: `light` or `a`; `sound`: `sound` or `snd`; `prox`: `prox` or `proximity`.
- `state`: `s` if it is a string; otherwise map a numeric `state` to a canonical name using `{0: "BOOT", 1: "IDLE", 2: "ALERT", 3: "REACTING", 4: "COOLDOWN", 5: "WAVING", 6: "LISTENING", 7: "SLEEPING", 8: "ERROR"}`. `state_code` is the numeric `state` when present.
- IMU: scalar `ax/ay/az`, `gx/gy/gz`, `mx/my/mz` win; otherwise the first element of the corresponding list alias (`accelerometer`, `gyroscope`, `magnetometer`).
- `gesture`: `gest`; `confidence`: `conf`; `error_code`: `err`.
- All-zero environment sentinel: if `temp_c == 0` and `hum_pct == 0` and `press_hpa == 0`, set those three to `None` and add `QUALITY_SENTINEL`.
- `extra`: every payload key not in the known-key set, verbatim. The known-key set includes all aliases above plus `t`, `state`, `s`, `conf`, `err`, `gest`, `imu`, `r`, `g`, `b`, `acc`.
- Booleans are not numbers for sensor fields; treat them as missing.
- Strings that parse as floats are accepted; other strings are missing.

Use `dataclasses.dataclass(frozen=True, slots=True)`.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_telemetry_normalize.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/telemetry/normalize.py apps/orchestrator/tests/test_telemetry_normalize.py
git commit -m "feat(telemetry): normalize firmware frames into typed samples"
```

---

### Task 3: Batched telemetry writer

**Files:**
- Create: `apps/orchestrator/app/telemetry/writer.py`
- Test: `apps/orchestrator/tests/test_telemetry_writer.py`

**Interfaces:**
- Consumes: `SensorSample`, `SENSOR_SAMPLE_COLUMNS`, `connect_telemetry_db`, `ensure_telemetry_schema`.
- Produces: `TelemetryWriter(db_path, *, queue_size=4096, batch_size=500, flush_interval_s=1.0, dedupe_window_ms=2000)`.
- Produces: `start() -> None`, `stop(timeout: float = 5.0) -> None`, `submit(sample: SensorSample) -> bool`, `submit_payload(event_type: str, payload: Mapping[str, Any], *, ts_ms: int | None = None) -> bool`, `flush() -> int`, `stats() -> dict[str, int | float]`.
- Produces stats keys: `received`, `written`, `dropped`, `duplicates`, `batches`, `last_flush_ms`, `queue_depth`.

- [ ] **Step 1: Write the failing test**

```python
# apps/orchestrator/tests/test_telemetry_writer.py
import time

from app.telemetry.normalize import canonicalize_sample
from app.telemetry.writer import TelemetryWriter


def _sample(i: int, *, device_ms: int | None = None):
    return canonicalize_sample(
        "telemetry",
        {"temp": 20.0 + i / 100, "snd": 10, "t": device_ms if device_ms is not None else i},
        ts_ms=1_800_000_000_000 + i * 10,
    )


def test_writer_batches_and_flushes(tmp_path):
    writer = TelemetryWriter(tmp_path / "telemetry.db", batch_size=10, flush_interval_s=0.05)
    writer.start()
    for i in range(25):
        assert writer.submit(_sample(i))
    time.sleep(0.3)
    writer.stop()
    assert writer.stats()["written"] == 25
    conn = __import__("sqlite3").connect(tmp_path / "telemetry.db")
    assert conn.execute("SELECT COUNT(*) FROM sensor_samples").fetchone()[0] == 25
    conn.close()


def test_writer_flushes_on_stop(tmp_path):
    writer = TelemetryWriter(tmp_path / "telemetry.db", batch_size=100, flush_interval_s=60)
    writer.start()
    for i in range(5):
        writer.submit(_sample(i))
    writer.stop()
    assert writer.stats()["written"] == 5


def test_writer_drops_oldest_when_queue_is_full(tmp_path):
    writer = TelemetryWriter(tmp_path / "telemetry.db", queue_size=2, batch_size=100, flush_interval_s=60)
    for i in range(3):
        writer.submit(_sample(i))
    writer.start()
    writer.stop()
    stats = writer.stats()
    assert stats["dropped"] == 1
    assert stats["written"] == 2


def test_writer_dedupes_same_device_ms_within_two_seconds(tmp_path):
    writer = TelemetryWriter(tmp_path / "telemetry.db", flush_interval_s=0.05)
    writer.start()
    writer.submit(_sample(1, device_ms=500))
    writer.submit(_sample(2, device_ms=500))
    time.sleep(0.2)
    writer.stop()
    assert writer.stats()["duplicates"] == 1
    assert writer.stats()["written"] == 1
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_telemetry_writer.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement the writer**

Use `queue.Queue(maxsize=queue_size)`, a `threading.Event` stop flag, and a daemon thread. The thread opens its own connection and calls `ensure_telemetry_schema` once. `submit` uses `put_nowait`; on `queue.Full`, `get_nowait()` the oldest item, increment `dropped`, then put the new item. The dedupe guard runs on the producer side: keep **one** dict of `device_ms -> ts_ms` accepted in the last `dedupe_window_ms` across **all sources** (USB and BLE are two transports of the same physical frame); prune on each submit. A duplicate returns `False` and increments `duplicates`.

The flush loop drains up to `batch_size` items, waits up to `flush_interval_s` for the first item, then commits once with `executemany`:

```sql
INSERT INTO sensor_samples (
  ts_ms, source, device_ms, temp_c, hum_pct, press_hpa, light, sound, prox,
  ax, ay, az, gx, gy, gz, mx, my, mz, state, state_code, gesture,
  confidence, error_code, quality, extra_json
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
```

`extra` is serialized with `json.dumps(..., separators=(",", ":"), sort_keys=True)`. `stop` sets the event, puts a sentinel, joins with the timeout, then flushes any remaining rows on the calling thread if the thread is still alive. `stats` returns a copy under a lock.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_telemetry_writer.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/telemetry/writer.py apps/orchestrator/tests/test_telemetry_writer.py
git commit -m "feat(telemetry): add batched writer with dedupe and backpressure"
```

---

### Task 4: Rollups and retention

**Files:**
- Create: `apps/orchestrator/app/telemetry/rollups.py`
- Test: `apps/orchestrator/tests/test_telemetry_rollups.py`

**Interfaces:**
- Consumes: `connect_telemetry_db`, `ensure_telemetry_schema`, `SENSOR_SAMPLE_COLUMNS`.
- Produces: `rebuild_rollup(conn, tier: str, *, since_ms: int, until_ms: int) -> int` where `tier` is `"1m"`, `"1h"`, or `"1d"`.
- Produces: `maintain_rollups(conn, *, now_ms: int | None = None) -> dict[str, int]` — rebuilds the last two closed buckets of each tier and returns row counts.
- Produces: `prune_table(conn, table: str, ts_column: str, cutoff_ms: int, *, batch_size: int = 5000) -> int`.
- Produces: `prune_telemetry(conn, *, now_ms: int | None = None, raw_days: int = 7, one_m_days: int = 180, one_h_days: int = 1825) -> dict[str, int]`.

- [ ] **Step 1: Write the failing test**

```python
# apps/orchestrator/tests/test_telemetry_rollups.py
from app.telemetry.connection import connect_telemetry_db
from app.telemetry.rollups import maintain_rollups, prune_table, rebuild_rollup
from app.telemetry.schema import ensure_telemetry_schema
from app.telemetry.writer import TelemetryWriter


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
        _insert(conn, base + i * 500, 20.0 + i, 50.0)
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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_telemetry_rollups.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement rollups**

- `1m`: `bucket_ms = (ts_ms / 60000) * 60000`; aggregate `COUNT(*) AS n`, `AVG/MIN/MAX` per field, plus per-field counts `n_temp`, `n_hum`, `n_press`, `n_light`, `n_sound`, `n_prox`. Upsert on `bucket_ms`.
- `1h`: source is `telemetry_1m`; group by `(bucket_ms / 3600000) * 3600000`; weighted average `SUM(avg * n) / SUM(n)`; min/max from the lower tier; counts are sums.
- `1d`: source is `telemetry_1h`; same math with 86400000.
- `maintain_rollups`: compute the last two closed bucket boundaries for each tier (exclusive of the current open bucket) and rebuild. Return `{"1m": n, "1h": n, "1d": n}`.
- `prune_table`: loop `DELETE FROM {table} WHERE {ts_column} < ? LIMIT ?` until `rowcount == 0`; commit after each batch. Table and column names come from a fixed allowlist, never caller input.
- `prune_telemetry`: raw 7d, 1m 180d, 1h 5y; return counts.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_telemetry_rollups.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/telemetry/rollups.py apps/orchestrator/tests/test_telemetry_rollups.py
git commit -m "feat(telemetry): add rollups and batched retention"
```

---

### Task 5: Host sampler and host database

**Files:**
- Create: `apps/orchestrator/app/telemetry/host_schema.py`
- Create: `apps/orchestrator/app/telemetry/host_sample.py`
- Create: `scripts/host-sample.py` (thin wrapper at the repo root)
- Create: `deploy/potaeto-host.service`
- Create: `deploy/potaeto-host.timer`
- Test: `apps/orchestrator/tests/test_host_sample.py`

**Interfaces:**
- Produces: `ensure_host_schema(conn: sqlite3.Connection) -> None`
- Produces: `collect_host_sample(*, now_ms: int | None = None, state: HostSampleState | None = None) -> dict[str, Any]`
- Produces: `HostSampleState` dataclass with `ts_ms: int`, `cpu_total: int`, `cpu_idle: int`.
- Produces: `compute_cpu_pct(prev: HostSampleState, *, cpu_total: int, cpu_idle: int) -> float | None`.
- Produces: `load_state(path: Path) -> HostSampleState | None`, `save_state(path: Path, state: HostSampleState) -> None`.
- Produces: `write_host_sample(conn, sample: Mapping[str, Any]) -> None`.
- Produces: `maintain_host_rollups(conn, *, now_ms: int | None = None) -> dict[str, int]` — rebuilds the last two closed `host_1h`/`host_1d` buckets from `host_samples`/`host_1h`.
- Produces: `prune_host(conn, *, now_ms: int | None = None, raw_days: int = 30, one_h_days: int = 730) -> dict[str, int]` — batched; 1d is never pruned.
- Produces: `main(argv: list[str] | None = None) -> int` — after writing the sample, runs `maintain_host_rollups` and (at most hourly, tracked in `host_meta`) `prune_host`. The sampler is the only writer of `host.db`; no separate maintenance process.
- `idle_s` semantics: emit `0.0` when `IdleHint=no` (the session is active), and compute `now - IdleSinceHintMonotonic` only when `IdleHint=yes`; otherwise the value becomes a “time since idle state last changed” counter that overstates idleness.

- [ ] **Step 1: Write the failing test**

```python
# apps/orchestrator/tests/test_host_sample.py
from app.telemetry.connection import connect_host_db
from app.telemetry.host_sample import (
    HostSampleState,
    collect_host_sample,
    compute_cpu_pct,
    load_state,
    save_state,
)
from app.telemetry.host_schema import ensure_host_schema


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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_host_sample.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement the sampler**

- `collect_host_sample` reads:
  - `/proc/stat` first `cpu` line: total = sum of the numeric fields; idle = idle + iowait. `cpu_pct = round(100 * (1 - delta_idle/delta_total), 2)`; `None` when there is no prior state or delta_total is 0.
  - `/proc/loadavg` first field.
  - `/proc/meminfo`: `MemTotal`, `MemAvailable`, `SwapTotal`, `SwapFree`; compute used percent and MB.
  - Thermal zones: prefer `x86_pkg_temp`, else the first positive zone.
  - Battery: `/sys/class/power_supply/BAT0/capacity` and `status`; AC: `/sys/class/power_supply/AC/online`; lid: `/proc/acpi/button/lid/*/state`.
  - `loginctl show-session <id> -p LockedHint -p IdleHint -p IdleSinceHintMonotonic` for the active session; parse best-effort with `subprocess.run(..., timeout=1)`.
  - Disk: `shutil.disk_usage("/")`.
  - Wifi: `/proc/net/wireless` line for `wlp*`; parse the link-quality and signal columns; signal is dBm.
  - Uptime: `/proc/uptime` first field.
  - `extra_json`: `{}`; cgroup memory is `None` unless a readable path is found.
- Every read is wrapped so a missing file yields `None`, never an exception.
- `write_host_sample` inserts one row with the exact host schema columns and commits.
- `main` resolves the DB path from `POTAETO_HOST_DB_PATH` or `<db parent>/host.db`, loads/saves the state file next to it, ensures schema, collects, writes, and returns 0. Errors print to stderr and return 1.
- `scripts/host-sample.py` executes `app.telemetry.host_sample.main()`.
- `deploy/potaeto-host.service` runs the wrapper as the core's service account, with `WorkingDirectory` set to the orchestrator app and `Environment=POTAETO_DB_PATH=...`. `deploy/potaeto-host.timer` runs every 60 seconds, `OnBootSec=2min`, `Persistent=true`.
- Add `apps/orchestrator/app/telemetry/host_schema.py` with the host DDL from spec §9.3 and the host rollup tables.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_host_sample.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/telemetry/host_schema.py apps/orchestrator/app/telemetry/host_sample.py apps/orchestrator/scripts/host-sample.py apps/orchestrator/deploy/potaeto-host.service apps/orchestrator/deploy/potaeto-host.timer apps/orchestrator/tests/test_host_sample.py
git commit -m "feat(telemetry): add host sampler and host database"
```

---

### Task 6: Bridge ingest wiring

**Files:**
- Modify: `apps/orchestrator/app/hardware/arduino.py`
- Modify: `apps/orchestrator/app/hardware/ble_bridge.py`
- Test: `apps/orchestrator/tests/test_hardware_telemetry_ingest.py`

**Interfaces:**
- Consumes: `TelemetryWriter`, `canonicalize_sample`.
- Produces: `ArduinoBridge(..., telemetry_writer: TelemetryWriter | None = None)` and `BleBridge(..., telemetry_writer: TelemetryWriter | None = None)`.
- Behavior: when `telemetry_writer` is set, telemetry events are submitted to it and are **not** written to `serial_events`. Non-telemetry events still write to `serial_events` with the existing `db` connection. When it is `None`, the legacy `serial_events` behavior is unchanged.

- [ ] **Step 1: Write the failing test**

```python
# apps/orchestrator/tests/test_hardware_telemetry_ingest.py
from app.hardware.arduino import ArduinoBridge


class _FakeWriter:
    def __init__(self):
        self.samples = []

    def submit(self, sample):
        self.samples.append(sample)
        return True


def test_telemetry_goes_to_writer(db):
    writer = _FakeWriter()
    bridge = ArduinoBridge(db=db, telemetry_writer=writer)
    bridge.record_event("telemetry", {"temp": 21.5, "t": 123})
    assert len(writer.samples) == 1
    assert writer.samples[0].temp_c == 21.5
    assert db.execute("SELECT COUNT(*) FROM serial_events").fetchone()[0] == 0


def test_non_telemetry_still_uses_serial_events(db):
    writer = _FakeWriter()
    bridge = ArduinoBridge(db=db, telemetry_writer=writer)
    bridge.record_event("ack", {"id": "c1"})
    assert writer.samples == []
    assert db.execute("SELECT COUNT(*) FROM serial_events").fetchone()[0] == 1


def test_without_writer_legacy_path_is_unchanged(db):
    bridge = ArduinoBridge(db=db)
    bridge.record_event("telemetry", {"temp": 21.5})
    assert db.execute("SELECT COUNT(*) FROM serial_events").fetchone()[0] == 1
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_hardware_telemetry_ingest.py -q`
Expected: FAIL with `TypeError: __init__() got an unexpected keyword argument 'telemetry_writer'`.

- [ ] **Step 3: Implement the split**

- Add the optional constructor argument to both bridges.
- In `record_event`, keep the existing alert-manager check for telemetry. Then:
  - if the event is telemetry and `self.telemetry_writer is not None`, call `submit_payload(event_type, payload)` and return; do not write `serial_events`;
  - if the event is telemetry and no writer is set, keep the legacy insert;
  - otherwise keep the legacy insert.
- `TelemetryWriter.submit_payload` already canonicalizes and stamps `ts_ms`; it accepts the raw event type.
- Do not change the alert manager behavior or the `latest_telemetry` cache.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_hardware_telemetry_ingest.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/hardware/arduino.py apps/orchestrator/app/hardware/ble_bridge.py apps/orchestrator/tests/test_hardware_telemetry_ingest.py
git commit -m "feat(hardware): route telemetry frames through the batched writer"
```

---

### Task 7: History query from rollups

**Files:**
- Create: `apps/orchestrator/app/telemetry/query.py`
- Modify: `apps/orchestrator/app/api/hardware.py`
- Test: `apps/orchestrator/tests/test_telemetry_history_rollup.py`

**Interfaces:**
- Consumes: `connect_telemetry_readonly`, `connect_telemetry_db`, `ensure_telemetry_schema`.
- Produces: `choose_tier(window_s: float, bucket_s: int) -> str` returning `"raw"`, `"1m"`, or `"1h"`.
- Produces: `query_history(conn, *, since_s: float, until_s: float, bucket_s: int, fields: list[str]) -> list[dict[str, Any]]` with rows shaped `{"t": int, "values": dict[str, float]}`.
- Modifies: `get_telemetry_history` to read `telemetry.db` when `POTAETO_TELEMETRY_SOURCE` is `new` or `dual`, and fall back to the legacy `serial_events` path when it is `legacy`.

- [ ] **Step 1: Write the failing test**

```python
# apps/orchestrator/tests/test_telemetry_history_rollup.py
from app.telemetry.connection import connect_telemetry_db
from app.telemetry.query import choose_tier, query_history
from app.telemetry.rollups import rebuild_rollup
from app.telemetry.schema import ensure_telemetry_schema


def test_tier_selection():
    assert choose_tier(3600, 60) == "raw"
    assert choose_tier(86400, 60) == "1m"
    assert choose_tier(7 * 86400, 300) == "1m"
    assert choose_tier(30 * 86400, 1800) == "1h"


def test_query_history_returns_bucketed_points(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    base = 1_800_000_000_000
    for i in range(120):
        conn.execute(
            "INSERT INTO sensor_samples (ts_ms, source, temp_c, quality, extra_json) "
            "VALUES (?, 'usb', ?, 0, '{}')",
            (base + i * 500, 20.0 + i),
        )
    conn.commit()
    rebuild_rollup(conn, "1m", since_ms=base, until_ms=base + 120_000)
    points = query_history(
        conn, since_s=base / 1000, until_s=(base + 120_000) / 1000,
        bucket_s=60, fields=["temp"],
    )
    assert len(points) == 2
    assert points[0]["values"]["temp"] == 49.5
    conn.close()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_telemetry_history_rollup.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement the query and endpoint switch**

- `choose_tier`: use `raw` when `window_s <= 6 * 3600` and `bucket_s <= 60`; use `1h` when `window_s > 90 * 86400` or `bucket_s >= 3600`; otherwise `1m`.
- `query_history`: choose the tier, clamp the effective bucket so `window_s / bucket_s <= 2000` (increase the bucket if needed), aggregate the chosen tier into the requested bucket with weighted averages and min/max, and return points in chronological order. Map canonical fields to the tier columns; unknown fields are omitted.
- The endpoint uses `connect_telemetry_readonly(settings.telemetry_db_path)`, keeps the existing 60-second cache and 30-second budget, and falls back to the legacy implementation on `sqlite3.Error` or when `POTAETO_TELEMETRY_SOURCE=legacy`.
- The response's `bucket` is the effective bucket, not the requested one. This fixes the silent 2,000-point truncation.
- Do not import the write connection in the request path.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_telemetry_history_rollup.py tests/test_hardware_history_perf.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/telemetry/query.py apps/orchestrator/app/api/hardware.py apps/orchestrator/tests/test_telemetry_history_rollup.py
git commit -m "feat(hardware): serve history from telemetry rollups"
```

---

### Task 8: Backfill and backup/restore

**Files:**
- Create: `apps/orchestrator/app/telemetry/backfill.py`
- Create: `scripts/backfill-telemetry.py`
- Modify: `scripts/backup.sh`
- Modify: `scripts/restore.sh`
- Test: `apps/orchestrator/tests/test_telemetry_backfill.py`

**Interfaces:**
- Produces: `backfill_sensor_events(app_db: sqlite3.Connection, telemetry_db: sqlite3.Connection, *, batch_size: int = 50000, limit: int | None = None) -> dict[str, int]`.
- Produces: `verify_backfill(app_db: sqlite3.Connection, telemetry_db: sqlite3.Connection) -> dict[str, Any]`.
- The backfill stores its id watermark in `telemetry_meta['backfill_last_id']` and commits samples + watermark in one transaction per batch.

- [ ] **Step 1: Write the failing test**

```python
# apps/orchestrator/tests/test_telemetry_backfill.py
from app.telemetry.backfill import backfill_sensor_events, verify_backfill
from app.telemetry.connection import connect_telemetry_db
from app.telemetry.schema import ensure_telemetry_schema


def test_backfill_copies_and_is_resumable(db, tmp_path):
    for i in range(100):
        db.execute(
            "INSERT INTO serial_events (event_type, payload_json, created_at) "
            "VALUES ('telemetry', ?, ?)",
            ('{"temp": 20.0, "hum": 50.0, "t": %d}' % i, 1_800_000_000.0 + i),
        )
    db.commit()
    telemetry = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(telemetry)

    first = backfill_sensor_events(db, telemetry, batch_size=30)
    assert first["copied"] == 100
    again = backfill_sensor_events(db, telemetry, batch_size=30)
    assert again["copied"] == 0  # watermark prevents duplicates
    assert telemetry.execute("SELECT COUNT(*) FROM sensor_samples").fetchone()[0] == 100
    report = verify_backfill(db, telemetry)
    assert report["counts_match"] is True
    telemetry.close()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_telemetry_backfill.py -q`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement backfill and scripts**

- Read `SELECT id, event_type, payload_json, created_at FROM serial_events WHERE id > ? AND event_type IN ('telemetry','ble_telemetry') ORDER BY id LIMIT ?`.
- For each row, `canonicalize_sample(event_type, json.loads(payload_json), ts_ms=int(created_at * 1000))`; insert with `executemany`.
- Update `backfill_last_id` in the same transaction as the batch insert.
- `limit` caps the number of rows for tests.
- `verify_backfill` compares count and per-field averages over the overlapping window; pressure is compared after normalization.
- `scripts/backfill-telemetry.py` (repo root) opens the app DB path and telemetry DB path from env, runs backfill, prints JSON.
- `scripts/backup.sh` backs up `potaeto.db`, `telemetry.db`, and `host.db` with `VACUUM INTO`/online backup and gzip; it keeps the existing retention and mode 0600. `scripts/restore.sh` restores all three and verifies the schema version keys.
- The backup script must skip a missing telemetry/host DB without failing.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_telemetry_backfill.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/telemetry/backfill.py scripts/backfill-telemetry.py scripts/backup.sh scripts/restore.sh apps/orchestrator/tests/test_telemetry_backfill.py
git commit -m "feat(telemetry): backfill legacy events and back up all databases"
```

---

### Task 9: Settings, app wiring, and health

**Files:**
- Create: `apps/orchestrator/app/telemetry/config.py`
- Modify: `apps/orchestrator/app/config.py`
- Modify: `apps/orchestrator/app/main.py`
- Modify: `apps/orchestrator/app/api/health.py`
- Test: `apps/orchestrator/tests/test_telemetry_wiring.py`

**Interfaces:**
- Produces: `Settings.telemetry_db_path: str | Path`, `Settings.host_db_path: str | Path`, `Settings.telemetry_source: str`.
- Produces: `resolve_telemetry_paths(db_path, telemetry_db_path=None, host_db_path=None) -> tuple[Path, Path]` in `app/telemetry/config.py`.
- Produces app state: `app.state.telemetry_writer`, `app.state.telemetry_db_path`, `app.state.host_db_path`.
- Health deep response gains `telemetry: {queue_depth, dropped, written, db_path, db_size_mb}` and `host_db_path`.

- [ ] **Step 1: Write the failing test**

```python
# apps/orchestrator/tests/test_telemetry_wiring.py
from pathlib import Path

from app.config import Settings
from app.main import create_app
from app.telemetry.config import resolve_telemetry_paths


def test_resolve_paths_defaults_to_db_parent(tmp_path):
    telemetry, host = resolve_telemetry_paths(tmp_path / "potaeto.db")
    assert telemetry == tmp_path / "telemetry.db"
    assert host == tmp_path / "host.db"


def test_app_starts_writer_and_stops_cleanly(tmp_path):
    app = create_app(Settings(
        db_path=tmp_path / "potaeto.db",
        telemetry_db_path=tmp_path / "telemetry.db",
        host_db_path=tmp_path / "host.db",
        cookie_secure=False,
    ))
    with app.router.lifespan_context(app):
        assert app.state.telemetry_writer is not None
        assert app.state.telemetry_writer.stats()["written"] == 0
    assert not app.state.telemetry_writer._thread.is_alive()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_telemetry_wiring.py -q`
Expected: FAIL with `TypeError: Settings.__init__() got an unexpected keyword argument 'telemetry_db_path'`.

- [ ] **Step 3: Implement settings and wiring**

- Add the three settings fields with env readers: `POTAETO_TELEMETRY_DB_PATH`, `POTAETO_HOST_DB_PATH`, `POTAETO_TELEMETRY_SOURCE` (default `new`).
- `resolve_telemetry_paths` defaults to the app DB's parent for both files.
- In `create_app`: resolve paths, open the telemetry connection, ensure schema, and create `TelemetryWriter`, storing it on `app.state`. Start the writer in the lifespan startup (not at `create_app` time, so tests that never enter the lifespan do not leak a thread). Stop it and close the telemetry connection in the lifespan shutdown.
- Start a maintenance task in the lifespan when `settings.scheduler_enabled` is true: every 60 seconds, `await asyncio.to_thread(maintain_rollups, conn)`; every 15 minutes, `prune_telemetry(conn)`. Log failures; never crash the core.
- `_start_robot_bridge` passes `telemetry_writer=app.state.telemetry_writer` to `ArduinoBridge` and `BleBridge`.
- The health deep endpoint reads writer stats and the DB sizes; it never opens the write connection.
- Existing tests that create `Settings` without the new fields must keep working because the fields have defaults.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_telemetry_wiring.py tests/test_db.py tests/test_hardware_history_perf.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/telemetry/config.py apps/orchestrator/app/config.py apps/orchestrator/app/main.py apps/orchestrator/app/api/health.py apps/orchestrator/tests/test_telemetry_wiring.py
git commit -m "feat(core): wire telemetry writer, host DB, and health stats"
```

---

### Task 10: Phase 0 acceptance and performance check

**Files:**
- Create: `apps/orchestrator/tests/test_telemetry_acceptance.py`
- Modify: `docs/superpowers/specs/2026-12-01-insights-awareness-design.md` only if a measured value needs correcting.
- Test: the new file.

**Interfaces:**
- Consumes: everything above.

- [ ] **Step 1: Write the acceptance test**

```python
# apps/orchestrator/tests/test_telemetry_acceptance.py
import time

from app.telemetry.connection import connect_telemetry_db
from app.telemetry.query import query_history
from app.telemetry.rollups import rebuild_rollup
from app.telemetry.schema import ensure_telemetry_schema


def test_24h_query_is_under_50ms_with_rollups(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    base = 1_800_000_000_000
    rows = []
    for minute in range(24 * 60):
        for sample in range(60):
            rows.append((base + minute * 60_000 + sample * 1000, "usb", 20.0, 0, "{}"))
    conn.executemany(
        "INSERT INTO sensor_samples (ts_ms, source, temp_c, quality, extra_json) VALUES (?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    rebuild_rollup(conn, "1m", since_ms=base, until_ms=base + 24 * 3600 * 1000)
    started = time.perf_counter()
    points = query_history(
        conn, since_s=base / 1000, until_s=(base + 24 * 3600 * 1000) / 1000,
        bucket_s=60, fields=["temp"],
    )
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert len(points) == 24 * 60
    assert elapsed_ms < 50
    conn.close()
```

- [ ] **Step 2: Run the full backend suite**

Run: `cd apps/orchestrator && uv run --extra dev pytest -q`
Expected: PASS (all tests).

- [ ] **Step 3: Run the acceptance test**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_telemetry_acceptance.py -q`
Expected: PASS.

- [ ] **Step 4: Measure the live copy**

Copy the live `potaeto.db` to a scratch path, run the backfill, and record:
- telemetry DB size after 7d,
- 24h/7d query latency,
- writer queue drops during a 10-minute replay,
- restore drill result.
Put the numbers in the task report. Do not modify the live host.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/tests/test_telemetry_acceptance.py
git commit -m "test(telemetry): add phase 0 acceptance and performance checks"
```

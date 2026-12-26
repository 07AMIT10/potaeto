"""Phase 0 acceptance: a full day of frames answers the 24 h chart fast.

The insights design promises a 24 h chart in under 50 ms from the minute
rollup tier. That only holds if a day of raw frames collapses to 1,440 minute
rows, so this test seeds one full day at 1 Hz, rebuilds the tier exactly as
the maintenance job does, and times the read the history endpoint performs.

Wall-clock assertions are machine-dependent; the budget is ~20x the measured
cost on a laptop-class host (see the task 10 report), so the margin absorbs a
loaded CI box while still failing a regression to raw aggregation (seconds).
"""

from __future__ import annotations

import time

from app.modules.telemetry.connection import connect_telemetry_db
from app.modules.telemetry.query import query_history
from app.modules.telemetry.rollups import rebuild_rollup
from app.modules.telemetry.schema import ensure_telemetry_schema

#: 2027-01-15T08:00:00Z, an arbitrary but exact minute boundary.
BASE_MS = 1_800_000_000_000
DAY_MS = 24 * 3600 * 1000
MINUTE_MS = 60_000


def test_24h_query_is_under_50ms_with_rollups(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    rows = []
    for minute in range(24 * 60):
        for sample in range(60):
            rows.append(
                (
                    BASE_MS + minute * MINUTE_MS + sample * 1000,
                    "usb",
                    20.0,
                    0,
                    "{}",
                )
            )
    conn.executemany(
        "INSERT INTO sensor_samples (ts_ms, source, temp_c, quality, extra_json)"
        " VALUES (?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    written = rebuild_rollup(conn, "1m", since_ms=BASE_MS, until_ms=BASE_MS + DAY_MS)
    assert written == 24 * 60

    started = time.perf_counter()
    points = query_history(
        conn,
        since_s=BASE_MS / 1000,
        until_s=(BASE_MS + DAY_MS) / 1000,
        bucket_s=60,
        fields=["temp"],
    )
    elapsed_ms = (time.perf_counter() - started) * 1000

    assert len(points) == 24 * 60
    assert elapsed_ms < 50, f"24h history query took {elapsed_ms:.1f} ms"
    conn.close()

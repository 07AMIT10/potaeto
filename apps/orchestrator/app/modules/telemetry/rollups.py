"""Idempotent rollups and batched retention for the telemetry database.

Rollups are derived data. Every run recomputes whole buckets from the tier
below and replaces the stored rows for that range, so a late frame, a
corrected row, or a pruned source window can never leave a stale aggregate
behind. ``1m`` buckets aggregate raw ``sensor_samples``; ``1h`` buckets
aggregate ``telemetry_1m`` and ``1d`` buckets aggregate ``telemetry_1h``.

Averages above the raw tier are weighted by the per-field counts
(``n_temp`` … ``n_prox``) rather than by the frame count, so a bucket where
only half the frames carried a pressure reading does not skew the hour.

All bucket boundaries are UTC epoch milliseconds floored to the bucket width;
no timezone or calendar arithmetic is involved.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress

from app.modules.telemetry.schema import SENSOR_SAMPLE_COLUMNS

#: Raw columns the 1m aggregation reads. Kept explicit so schema drift is a
#: loud failure instead of a silently wrong rollup.
_REQUIRED_SENSOR_COLUMNS: tuple[str, ...] = (
    "ts_ms",
    "temp_c",
    "hum_pct",
    "press_hpa",
    "light",
    "sound",
    "prox",
    "state",
)

_missing_columns = set(_REQUIRED_SENSOR_COLUMNS) - set(SENSOR_SAMPLE_COLUMNS)
if _missing_columns:  # pragma: no cover - import-time contract check
    raise RuntimeError(
        "telemetry schema is missing rollup source columns: "
        + ", ".join(sorted(_missing_columns))
    )

_DAY_MS = 86_400_000

#: Retention policy shared by catch-up and pruning. Raw frames are only read
#: directly for short (<= 6 h) history windows, while minute rollups cover the
#: dashboard's 7 d range and 28 d pattern detection; keeping raw for 7 d leaves
#: a full week for catch-up/debugging and matches the legacy serial_events
#: window. Minute rollups stay 180 d (> API's 90 d routed range), hourly 5 y
#: (the widest history contract), and daily rollups forever.
RAW_RETENTION_DAYS = 7
ONE_M_RETENTION_DAYS = 180
ONE_H_RETENTION_DAYS = 1825

#: Maximum free pages returned to the OS per prune pass (4 KiB pages, so 16 MiB
#: at the default page size). Bounded so maintenance keeps the write lock short
#: while comfortably outrunning steady-state retention (~40 MiB/day at 3.7 Hz).
INCREMENTAL_VACUUM_PAGES = 4096

#: ``telemetry_meta`` key holding the end of the last contiguous rollup range.
#: The value is the start of the first bucket that may still be incomplete, so
#: a restart resumes at the previous open bucket rather than rescanning the
#: whole retention window.
ROLLUP_WATERMARK_KEY = "last_rollup_ms"

#: Catch-up runs in day-sized slices. One day is a whole number of minutes,
#: hours, and days, so chunk boundaries never split a bucket in any tier.
_CATCH_UP_CHUNK_MS = _DAY_MS

#: Width of the recent window checked for deleted ``1m`` buckets. A missing
#: watermark is handled separately, so this only has to cover a tail loss that
#: arrived while the process was running. Six hours keeps the per-tick check
#: bounded without scanning the whole retention window.
_RECENT_ROLLUP_CHECK_BUCKETS = 6 * 60

#: Bucket width in milliseconds per tier.
_TIER_WIDTH_MS: dict[str, int] = {
    "1m": 60_000,
    "1h": 3_600_000,
    "1d": _DAY_MS,
}

#: Destination table per tier.
_TIER_TABLE: dict[str, str] = {
    "1m": "telemetry_1m",
    "1h": "telemetry_1h",
    "1d": "telemetry_1d",
}

#: Source table per tier. ``1m`` reads the raw samples table.
_TIER_SOURCE: dict[str, str] = {
    "1m": "sensor_samples",
    "1h": "telemetry_1m",
    "1d": "telemetry_1h",
}

#: Column order of a rollup row, matching ``schema._rollup_ddl``.
_ROLLUP_COLUMNS: tuple[str, ...] = (
    "bucket_ms",
    "n",
    "n_temp",
    "n_hum",
    "n_press",
    "n_light",
    "n_sound",
    "n_prox",
    "temp_avg",
    "temp_min",
    "temp_max",
    "hum_avg",
    "hum_min",
    "hum_max",
    "press_avg",
    "press_min",
    "press_max",
    "light_avg",
    "light_max",
    "sound_avg",
    "sound_max",
    "prox_avg",
    "prox_min",
    "state_last",
)

#: ``(field, has_min, has_max)`` for the tier-above weighted aggregation.
#: ``light`` and ``sound`` store only a maximum; ``prox`` only a minimum.
_WEIGHTED_FIELDS: tuple[tuple[str, bool, bool], ...] = (
    ("temp", True, True),
    ("hum", True, True),
    ("press", True, True),
    ("light", False, True),
    ("sound", False, True),
    ("prox", True, False),
)

_RAW_ROLLUP_SQL = """
WITH src AS (
    SELECT
        (source.ts_ms / :width) * :width AS bucket_ms,
        source.id     AS source_id,
        source.ts_ms  AS source_ts_ms,
        source.state  AS state,
        source.temp_c    AS temp_c,
        source.hum_pct   AS hum_pct,
        source.press_hpa AS press_hpa,
        source.light     AS light,
        source.sound     AS sound,
        source.prox      AS prox
    FROM sensor_samples AS source
    WHERE source.ts_ms >= :start_ms AND source.ts_ms < :end_ms
),
grouped AS (
    SELECT
        bucket_ms,
        COUNT(*)         AS n,
        COUNT(temp_c)    AS n_temp,
        COUNT(hum_pct)   AS n_hum,
        COUNT(press_hpa) AS n_press,
        COUNT(light)     AS n_light,
        COUNT(sound)     AS n_sound,
        COUNT(prox)      AS n_prox,
        AVG(temp_c)      AS temp_avg,
        MIN(temp_c)      AS temp_min,
        MAX(temp_c)      AS temp_max,
        AVG(hum_pct)     AS hum_avg,
        MIN(hum_pct)     AS hum_min,
        MAX(hum_pct)     AS hum_max,
        AVG(press_hpa)   AS press_avg,
        MIN(press_hpa)   AS press_min,
        MAX(press_hpa)   AS press_max,
        AVG(light)       AS light_avg,
        MAX(light)       AS light_max,
        AVG(sound)       AS sound_avg,
        MAX(sound)       AS sound_max,
        AVG(prox)        AS prox_avg,
        MIN(prox)        AS prox_min
    FROM src
    GROUP BY bucket_ms
),
-- One pass over ``src`` instead of a per-bucket correlated subquery: without
-- this, a 7-day rebuild scans the whole window once per minute bucket
-- (measured at ~185 s for 604800 frames) instead of once total.
last_state AS (
    SELECT bucket_ms, state
    FROM (
        SELECT
            bucket_ms,
            state,
            ROW_NUMBER() OVER (
                PARTITION BY bucket_ms
                ORDER BY source_ts_ms DESC, source_id DESC
            ) AS rn
        FROM src
        WHERE state IS NOT NULL
    ) AS ranked
    WHERE rn = 1
)
SELECT
    g.*,
    ls.state AS state_last
FROM grouped AS g
LEFT JOIN last_state AS ls ON ls.bucket_ms = g.bucket_ms
ORDER BY g.bucket_ms
"""


def _build_tier_rollup_sql(source: str) -> str:
    """Build the aggregation that folds one rollup tier into the tier above.

    ``source`` is always taken from :data:`_TIER_SOURCE`, never from caller
    input.
    """
    field_expressions = []
    for name, has_min, has_max in _WEIGHTED_FIELDS:
        count_column = f"n_{name}"
        # Fields with no readings in any lower bucket sum to zero; SQLite
        # yields NULL for division by zero, which is the honest "no data".
        field_expressions.append(
            f"        SUM({name}_avg * {count_column})"
            f" / SUM({count_column}) AS {name}_avg,"
        )
        if has_min:
            field_expressions.append(f"        MIN({name}_min) AS {name}_min,")
        if has_max:
            field_expressions.append(f"        MAX({name}_max) AS {name}_max,")

    aggregates = [
        "        SUM(n) AS n,",
        *(f"        SUM(n_{name}) AS n_{name}," for name, _, _ in _WEIGHTED_FIELDS),
        *field_expressions,
    ]
    # Drop the trailing comma left by the last generated expression.
    aggregates[-1] = aggregates[-1].removesuffix(",")

    return f"""
WITH src AS (
    SELECT
        (source.bucket_ms / :width) * :width AS bucket_ms,
        source.bucket_ms AS source_bucket_ms,
        source.n AS n,
        source.n_temp AS n_temp,
        source.n_hum AS n_hum,
        source.n_press AS n_press,
        source.n_light AS n_light,
        source.n_sound AS n_sound,
        source.n_prox AS n_prox,
        source.temp_avg AS temp_avg,
        source.temp_min AS temp_min,
        source.temp_max AS temp_max,
        source.hum_avg AS hum_avg,
        source.hum_min AS hum_min,
        source.hum_max AS hum_max,
        source.press_avg AS press_avg,
        source.press_min AS press_min,
        source.press_max AS press_max,
        source.light_avg AS light_avg,
        source.light_max AS light_max,
        source.sound_avg AS sound_avg,
        source.sound_max AS sound_max,
        source.prox_avg AS prox_avg,
        source.prox_min AS prox_min,
        source.state_last AS state_last
    FROM {source} AS source
    WHERE source.bucket_ms >= :start_ms AND source.bucket_ms < :end_ms
),
grouped AS (
    SELECT
        bucket_ms,
{chr(10).join(aggregates)}
    FROM src
    GROUP BY bucket_ms
),
-- Same single-pass last-state trick as the raw tier: a correlated subquery
-- here would rescan the lower tier once per upper bucket, which is quadratic
-- for a multi-month 1d rebuild.
last_state AS (
    SELECT bucket_ms, state_last
    FROM (
        SELECT
            bucket_ms,
            state_last,
            ROW_NUMBER() OVER (
                PARTITION BY bucket_ms
                ORDER BY source_bucket_ms DESC
            ) AS rn
        FROM src
        WHERE state_last IS NOT NULL
    ) AS ranked
    WHERE rn = 1
)
SELECT
    g.*,
    ls.state_last
FROM grouped AS g
LEFT JOIN last_state AS ls ON ls.bucket_ms = g.bucket_ms
ORDER BY g.bucket_ms
"""


_TIER_ROLLUP_SQL: dict[str, str] = {
    tier: _build_tier_rollup_sql(_TIER_SOURCE[tier]) for tier in ("1h", "1d")
}


def _upsert_sql(table: str) -> str:
    columns = ", ".join(_ROLLUP_COLUMNS)
    values = ", ".join(f":{column}" for column in _ROLLUP_COLUMNS)
    assignments = ", ".join(
        f"{column} = excluded.{column}"
        for column in _ROLLUP_COLUMNS
        if column != "bucket_ms"
    )
    return (
        f"INSERT INTO {table} ({columns}) VALUES ({values}) "
        f"ON CONFLICT(bucket_ms) DO UPDATE SET {assignments}"
    )


_UPSERT_SQL: dict[str, str] = {
    tier: _upsert_sql(table) for tier, table in _TIER_TABLE.items()
}

#: Fixed allowlist of prunable targets: ``(table, timestamp column) -> unique
#: key column``. The key must be unique so a batched ``IN`` delete removes at
#: most ``batch_size`` rows; ``sensor_samples`` has duplicate timestamps but a
#: unique ``id``. Nothing here is ever interpolated from caller input.
_PRUNE_TARGETS: dict[tuple[str, str], str] = {
    ("sensor_samples", "ts_ms"): "id",
    ("telemetry_1m", "bucket_ms"): "bucket_ms",
    ("telemetry_1h", "bucket_ms"): "bucket_ms",
    ("telemetry_1d", "bucket_ms"): "bucket_ms",
}


def _now_ms(now_ms: int | None) -> int:
    return int(time.time() * 1000) if now_ms is None else int(now_ms)


def _floor_ms(timestamp_ms: int, width_ms: int) -> int:
    """Floor to a bucket boundary, rounding down for pre-epoch values too."""
    return (timestamp_ms // width_ms) * width_ms


def _ceil_ms(timestamp_ms: int, width_ms: int) -> int:
    return -((-timestamp_ms) // width_ms) * width_ms


@contextmanager
def _atomic(conn: sqlite3.Connection) -> Iterator[None]:
    """Run a rebuild atomically, joining a caller's transaction if present."""
    if conn.in_transaction:
        conn.execute("SAVEPOINT telemetry_rollup")
        try:
            yield
        except BaseException:
            conn.execute("ROLLBACK TO telemetry_rollup")
            conn.execute("RELEASE telemetry_rollup")
            raise
        conn.execute("RELEASE telemetry_rollup")
        return

    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def _read_rollup_watermark(conn: sqlite3.Connection) -> int | None:
    """Return the stored catch-up watermark, or ``None`` when never set.

    A corrupt value is a hard error, like the backfill watermark: silently
    treating it as zero would rescan (and rewrite) the whole retention window.
    """
    row = conn.execute(
        "SELECT value FROM telemetry_meta WHERE key = ?",
        (ROLLUP_WATERMARK_KEY,),
    ).fetchone()
    if row is None:
        return None
    try:
        watermark = int(row[0])
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"invalid {ROLLUP_WATERMARK_KEY} watermark in telemetry_meta: {row[0]!r}"
        ) from exc
    if watermark < 0:
        raise ValueError(
            f"invalid {ROLLUP_WATERMARK_KEY} watermark in telemetry_meta: {watermark}"
        )
    return watermark


def _write_rollup_watermark(conn: sqlite3.Connection, watermark_ms: int) -> None:
    """Persist a watermark, never moving it backwards."""
    existing = _read_rollup_watermark(conn)
    if existing is not None and existing >= watermark_ms:
        return
    with _atomic(conn):
        conn.execute(
            "INSERT INTO telemetry_meta (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (ROLLUP_WATERMARK_KEY, str(watermark_ms)),
        )


def _greatest_1m_bucket(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT MAX(bucket_ms) FROM telemetry_1m").fetchone()
    return None if row is None or row[0] is None else int(row[0])


def _earliest_raw_sample(conn: sqlite3.Connection, since_ms: int) -> int | None:
    row = conn.execute(
        "SELECT MIN(ts_ms) FROM sensor_samples WHERE ts_ms >= ?",
        (since_ms,),
    ).fetchone()
    return None if row is None or row[0] is None else int(row[0])


def _has_raw_sample(conn: sqlite3.Connection, start_ms: int, end_ms: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sensor_samples WHERE ts_ms >= ? AND ts_ms < ? LIMIT 1",
        (start_ms, end_ms),
    ).fetchone()
    return row is not None


def _recent_rollup_gap_start(
    conn: sqlite3.Connection,
    *,
    current_bucket_ms: int,
    retention_floor_ms: int,
) -> int | None:
    """Return the oldest missing recent bucket that has raw frames to rebuild.

    A watermark only proves the range it covers was rolled up *at the time* it
    was written. If the last buckets are deleted (or lost) while the process
    keeps running, the watermark still looks current. Checking the recent tail
    closes that hole without treating a deliberate no-data period as a gap:
    a missing bucket only counts when raw samples exist for it.
    """
    minute_ms = _TIER_WIDTH_MS["1m"]
    start_ms = max(
        current_bucket_ms - _RECENT_ROLLUP_CHECK_BUCKETS * minute_ms,
        retention_floor_ms,
    )
    if start_ms >= current_bucket_ms:
        return None

    present = {
        int(row[0])
        for row in conn.execute(
            "SELECT bucket_ms FROM telemetry_1m WHERE bucket_ms >= ? AND bucket_ms < ?",
            (start_ms, current_bucket_ms),
        )
    }
    bucket_ms = start_ms
    while bucket_ms < current_bucket_ms:
        if bucket_ms not in present and _has_raw_sample(
            conn, bucket_ms, bucket_ms + minute_ms
        ):
            return bucket_ms
        bucket_ms += minute_ms
    return None


def _catch_up_start_ms(
    conn: sqlite3.Connection,
    *,
    current_bucket_ms: int,
    retention_floor_ms: int,
) -> int | None:
    """Resolve the first bucket a catch-up pass must rebuild."""
    minute_ms = _TIER_WIDTH_MS["1m"]
    watermark = _read_rollup_watermark(conn)
    latest = _greatest_1m_bucket(conn)
    if watermark is None:
        if latest is not None:
            watermark = latest
        else:
            earliest = _earliest_raw_sample(conn, retention_floor_ms)
            if earliest is None:
                return None
            watermark = _floor_ms(earliest, minute_ms)

    if latest is None:
        # A current watermark with no minute rows at all is only repairable
        # from the raw frames still in retention.
        earliest = _earliest_raw_sample(conn, retention_floor_ms)
        if earliest is not None:
            watermark = min(watermark, _floor_ms(earliest, minute_ms))

    recent_gap = _recent_rollup_gap_start(
        conn,
        current_bucket_ms=current_bucket_ms,
        retention_floor_ms=retention_floor_ms,
    )
    if recent_gap is not None:
        watermark = min(watermark, recent_gap)
    return max(watermark, retention_floor_ms)


def rebuild_rollup(
    conn: sqlite3.Connection,
    tier: str,
    *,
    since_ms: int,
    until_ms: int,
) -> int:
    """Recompute every bucket overlapping ``[since_ms, until_ms)``.

    The range is widened outward to whole buckets, so partial input can never
    produce a half-aggregated row. Existing rows in the range are deleted and
    rewritten, which is what makes late frames and pruned sources converge.
    Returns the number of rollup rows written.
    """
    if tier not in _TIER_WIDTH_MS:
        raise ValueError(f"unknown rollup tier: {tier!r}")
    if until_ms <= since_ms:
        return 0

    width_ms = _TIER_WIDTH_MS[tier]
    start_ms = _floor_ms(since_ms, width_ms)
    end_ms = _ceil_ms(until_ms, width_ms)
    table = _TIER_TABLE[tier]
    sql = _RAW_ROLLUP_SQL if tier == "1m" else _TIER_ROLLUP_SQL[tier]
    parameters = {"width": width_ms, "start_ms": start_ms, "end_ms": end_ms}

    with _atomic(conn):
        conn.execute(
            f"DELETE FROM {table} WHERE bucket_ms >= ? AND bucket_ms < ?",
            (start_ms, end_ms),
        )
        rows = [dict(row) for row in conn.execute(sql, parameters)]
        if rows:
            conn.executemany(_UPSERT_SQL[tier], rows)

    return len(rows)


def maintain_rollups(
    conn: sqlite3.Connection,
    *,
    now_ms: int | None = None,
) -> dict[str, int]:
    """Rebuild the last two closed buckets of every tier.

    The bucket containing ``now_ms`` is still filling and is left alone. Tiers
    run lowest-first so the 1h rollup reads fresh 1m rows and the 1d rollup
    reads fresh 1h rows. Returns the rows written per tier.
    """
    now = _now_ms(now_ms)
    written: dict[str, int] = {}
    # Dict insertion order is 1m -> 1h -> 1d, and each tier reads the one
    # below, so the freshest lower-tier rows are always used.
    for tier, width_ms in _TIER_WIDTH_MS.items():
        current_bucket = _floor_ms(now, width_ms)
        count = 0
        for start_ms in (current_bucket - 2 * width_ms, current_bucket - width_ms):
            count += rebuild_rollup(
                conn,
                tier,
                since_ms=start_ms,
                until_ms=start_ms + width_ms,
            )
        written[tier] = count
    _advance_rollup_watermark(conn, _floor_ms(now, _TIER_WIDTH_MS["1m"]))
    return written


def _advance_rollup_watermark(conn: sqlite3.Connection, current_bucket_ms: int) -> None:
    """Move the watermark forward only when the steady-state pass kept up.

    ``maintain_rollups`` rebuilds just the last two closed minute buckets. If
    the watermark is older than that window a restart gap is still open, so it
    is left alone for :func:`catch_up_rollups` to close. Once catch-up has run,
    each minute advances the watermark by one bucket and restart catch-up only
    has to cover the downtime.
    """
    existing = _read_rollup_watermark(conn)
    if existing is None:
        return
    if current_bucket_ms - existing <= 2 * _TIER_WIDTH_MS["1m"]:
        _write_rollup_watermark(conn, current_bucket_ms)


def catch_up_rollups(
    conn: sqlite3.Connection,
    *,
    now_ms: int | None = None,
    raw_retention_days: int = RAW_RETENTION_DAYS,
) -> int:
    """Rebuild every missed closed bucket from the watermark to ``now_ms``.

    The start is the last stored watermark (or the greatest existing ``1m``
    bucket, or the oldest retained raw sample on a store that has never been
    rolled up), clamped to the raw retention window. Work proceeds in
    day-sized chunks per tier, lowest tier first, and the watermark advances
    only after the whole range is written. A crash mid-catch-up therefore
    repeats the range on the next start instead of skipping it.

    Returns the number of rollup rows written.
    """
    if raw_retention_days < 0:
        raise ValueError("raw_retention_days must not be negative")

    now = _now_ms(now_ms)
    minute_ms = _TIER_WIDTH_MS["1m"]
    current_bucket = _floor_ms(now, minute_ms)
    retention_floor = _floor_ms(now - raw_retention_days * _DAY_MS, minute_ms)

    start_ms = _catch_up_start_ms(
        conn,
        current_bucket_ms=current_bucket,
        retention_floor_ms=retention_floor,
    )
    if start_ms is None or start_ms >= current_bucket:
        return 0

    written = 0
    # Dict insertion order is 1m -> 1h -> 1d, so a chunk of the upper tiers
    # always reads rollups that this same pass just rebuilt.
    for tier, width_ms in _TIER_WIDTH_MS.items():
        tier_start = _floor_ms(start_ms, width_ms)
        tier_end = _floor_ms(current_bucket, width_ms)
        chunk_start = tier_start
        while chunk_start < tier_end:
            chunk_end = min(chunk_start + _CATCH_UP_CHUNK_MS, tier_end)
            written += rebuild_rollup(
                conn,
                tier,
                since_ms=chunk_start,
                until_ms=chunk_end,
            )
            chunk_start = chunk_end

    _write_rollup_watermark(conn, current_bucket)
    return written


def needs_catch_up(
    conn: sqlite3.Connection,
    *,
    now_ms: int | None = None,
    lag_buckets: int = 2,
    raw_retention_days: int = RAW_RETENTION_DAYS,
) -> bool:
    """Whether the steady-state pass has fallen behind the current minute.

    True when the watermark lags by more than ``lag_buckets`` closed minute
    buckets, when a store with data has no watermark yet, or when the recent
    ``1m`` tail is missing buckets that raw frames can rebuild. A current,
    intact watermark returns ``False`` so the maintenance loop does not rebuild
    the retention window on every tick.
    """
    if lag_buckets < 0:
        raise ValueError("lag_buckets must not be negative")
    if raw_retention_days < 0:
        raise ValueError("raw_retention_days must not be negative")

    now = _now_ms(now_ms)
    minute_ms = _TIER_WIDTH_MS["1m"]
    current_bucket = _floor_ms(now, minute_ms)
    retention_floor = _floor_ms(now - raw_retention_days * _DAY_MS, minute_ms)

    watermark = _read_rollup_watermark(conn)
    if watermark is not None and current_bucket - watermark > lag_buckets * minute_ms:
        return True

    start_ms = _catch_up_start_ms(
        conn,
        current_bucket_ms=current_bucket,
        retention_floor_ms=retention_floor,
    )
    return start_ms is not None and start_ms < current_bucket


def prune_table(
    conn: sqlite3.Connection,
    table: str,
    ts_column: str,
    cutoff_ms: int,
    *,
    batch_size: int = 5000,
) -> int:
    """Delete rows older than ``cutoff_ms`` in bounded batches.

    Each batch commits, so a long retention pass releases the write lock
    between batches instead of blocking the writer for the whole delete. The
    table and column pair must be on the fixed allowlist. Returns the deleted
    row count.
    """
    key_column = _PRUNE_TARGETS.get((table, ts_column))
    if key_column is None:
        raise ValueError(f"refusing to prune unexpected target: {table}.{ts_column}")
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")

    # ``DELETE ... LIMIT`` is not available in every SQLite build, so batch by
    # a unique key selected through a limited subquery instead.
    sql = (
        f"DELETE FROM {table} WHERE {key_column} IN ("
        f"SELECT {key_column} FROM {table} WHERE {ts_column} < ? "
        f"ORDER BY {ts_column}, {key_column} LIMIT ?)"
    )
    total = 0
    while True:
        cursor = conn.execute(sql, (cutoff_ms, batch_size))
        deleted = cursor.rowcount
        conn.commit()
        if deleted <= 0:
            return total
        total += deleted


def reclaim_free_pages(
    conn: sqlite3.Connection,
    max_pages: int = INCREMENTAL_VACUUM_PAGES,
) -> int:
    """Return up to ``max_pages`` free pages to the filesystem.

    Requires ``auto_vacuum=INCREMENTAL`` (see
    :func:`app.modules.telemetry.schema.ensure_telemetry_schema`); legacy stores return
    zero until converted. The per-call budget keeps the write lock short, and a
    passive WAL checkpoint lets the main database file shrink promptly when no
    reader pins an old snapshot. Returns the number of pages reclaimed.
    """
    if max_pages <= 0:
        raise ValueError("max_pages must be positive")
    row = conn.execute("PRAGMA auto_vacuum").fetchone()
    if row is None or int(row[0]) != 2:
        return 0
    if conn.in_transaction:
        # incremental_vacuum must run outside an explicit transaction; prune
        # commits after every batch, so this only flushes an unexpected pending
        # write before maintenance.
        conn.commit()

    before = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    if before <= 0:
        return 0
    # ``execute`` steps a row-returning PRAGMA only once; SQLite emits one row
    # per reclaimed page, so drain the cursor to process the full budget.
    conn.execute(f"PRAGMA incremental_vacuum({int(max_pages)})").fetchall()
    conn.commit()
    after = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    journal_mode = conn.execute("PRAGMA journal_mode").fetchone()
    if journal_mode is not None and str(journal_mode[0]).lower() == "wal":
        # Best-effort: an active reader can defer the checkpoint; reclaimed
        # pages stay free and the next pass/checkpoint finishes the work.
        with suppress(sqlite3.OperationalError):
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
    return max(0, before - after)


def prune_telemetry(
    conn: sqlite3.Connection,
    *,
    now_ms: int | None = None,
    raw_days: int = RAW_RETENTION_DAYS,
    one_m_days: int = ONE_M_RETENTION_DAYS,
    one_h_days: int = ONE_H_RETENTION_DAYS,
    vacuum_pages: int = INCREMENTAL_VACUUM_PAGES,
) -> dict[str, int]:
    """Apply the default retention windows to the telemetry database.

    Raw frames are kept for a week, minute rollups for six months, and hour
    rollups for five years. Day rollups are small enough to keep forever.
    After deleting expired rows, a bounded incremental vacuum returns free
    pages to the filesystem so retention does not leave the database bloated.
    Returns the deleted row count per table.
    """
    if min(raw_days, one_m_days, one_h_days) < 0:
        raise ValueError("retention windows must not be negative")
    if vacuum_pages <= 0:
        raise ValueError("vacuum_pages must be positive")

    now = _now_ms(now_ms)
    deleted = {
        "sensor_samples": prune_table(
            conn, "sensor_samples", "ts_ms", now - raw_days * _DAY_MS
        ),
        "telemetry_1m": prune_table(
            conn, "telemetry_1m", "bucket_ms", now - one_m_days * _DAY_MS
        ),
        "telemetry_1h": prune_table(
            conn, "telemetry_1h", "bucket_ms", now - one_h_days * _DAY_MS
        ),
    }
    reclaim_free_pages(conn, max_pages=vacuum_pages)
    return deleted

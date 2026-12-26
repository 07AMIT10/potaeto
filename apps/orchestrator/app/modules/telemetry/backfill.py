"""One-shot backfill of legacy ``serial_events`` into ``telemetry.db``.

Before the telemetry foundation, sensor frames were stored as raw JSON rows in
the app database. :func:`backfill_sensor_events` replays those rows through the
same canonicalizer the live writer uses and inserts typed ``sensor_samples``.

The replay is resumable: the id of the last processed ``serial_events`` row is
stored in ``telemetry_meta['backfill_last_id']`` and committed in the *same*
transaction as that batch's samples. A process killed mid-backfill therefore
resumes at the last committed batch and never duplicates an already-copied row.

:func:`verify_backfill` compares the app-side and telemetry-side row count and
per-field averages over the overlapping time window, so a partially applied or
mis-canonicalized backfill is visible instead of silent.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from app.modules.telemetry.normalize import SensorSample, canonicalize_sample
from app.modules.telemetry.schema import SENSOR_SAMPLE_COLUMNS, ensure_telemetry_schema

#: ``telemetry_meta`` key holding the highest copied ``serial_events.id``.
BACKFILL_WATERMARK_KEY = "backfill_last_id"

#: Event types that carry a sensor frame. Everything else is not telemetry.
_SOURCE_EVENT_TYPES: tuple[str, ...] = ("telemetry", "ble_telemetry")

#: One placeholder per source event type, so the query and the tuple stay in
#: step if the transport list ever grows.
_EVENT_PLACEHOLDERS = ", ".join("?" for _ in _SOURCE_EVENT_TYPES)

_SELECT_SQL = (
    "SELECT id, event_type, payload_json, created_at FROM serial_events"
    f" WHERE id > ? AND event_type IN ({_EVENT_PLACEHOLDERS})"
    " ORDER BY id LIMIT ?"
)

_INSERT_SQL = (
    f"INSERT INTO sensor_samples ({', '.join(SENSOR_SAMPLE_COLUMNS)})"
    f" VALUES ({', '.join('?' for _ in SENSOR_SAMPLE_COLUMNS)})"
)

_UPSERT_WATERMARK_SQL = (
    "INSERT INTO telemetry_meta (key, value) VALUES (?, ?)"
    " ON CONFLICT(key) DO UPDATE SET value = excluded.value"
)

#: Columns compared by :func:`verify_backfill`, after canonicalization. The
#: same names exist on ``sensor_samples`` so the telemetry side is one query.
_VERIFY_FIELDS: tuple[str, ...] = (
    "temp_c",
    "hum_pct",
    "press_hpa",
    "light",
    "sound",
    "prox",
)

_TELEMETRY_AVERAGES_SQL = (
    "SELECT COUNT(*), "
    + ", ".join(f"AVG({field})" for field in _VERIFY_FIELDS)
    + ", "
    + ", ".join(f"COUNT({field})" for field in _VERIFY_FIELDS)
    + " FROM sensor_samples"
)

#: Relative/absolute tolerance for the average comparison. Both sides sum the
#: same doubles in different order, so exact equality is not meaningful.
_AVERAGE_ABS_TOL = 1e-6
_AVERAGE_REL_TOL = 1e-9


def _read_watermark(conn: sqlite3.Connection) -> int:
    """Return the stored watermark, or ``0`` for a store with no watermark.

    A present-but-unreadable watermark is a hard error: silently restarting
    from zero would re-copy rows into a table with no unique timestamp, so a
    corrupted watermark must be fixed (or the samples reconciled) deliberately.
    """
    row = conn.execute(
        "SELECT value FROM telemetry_meta WHERE key = ?",
        (BACKFILL_WATERMARK_KEY,),
    ).fetchone()
    if row is None:
        return 0
    try:
        watermark = int(row[0])
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"invalid {BACKFILL_WATERMARK_KEY} watermark in telemetry_meta: {row[0]!r}"
        ) from exc
    if watermark < 0:
        raise ValueError(
            f"invalid {BACKFILL_WATERMARK_KEY} watermark in telemetry_meta: {watermark}"
        )
    return watermark


def _sample_row(sample: SensorSample) -> tuple[Any, ...]:
    """Flatten a sample to the frozen insert column order.

    ``extra_json`` is the one column held as a decoded mapping on the sample,
    so it is mapped explicitly rather than relying on column position.
    """
    values: list[Any] = []
    for column in SENSOR_SAMPLE_COLUMNS:
        if column == "extra_json":
            values.append(json.dumps(sample.extra, sort_keys=True))
        else:
            values.append(getattr(sample, column))
    return tuple(values)


def _write_batch(
    conn: sqlite3.Connection,
    rows: list[tuple[Any, ...]],
    watermark: int,
) -> None:
    """Insert one batch and advance the watermark atomically."""
    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        if rows:
            conn.executemany(_INSERT_SQL, rows)
        conn.execute(_UPSERT_WATERMARK_SQL, (BACKFILL_WATERMARK_KEY, str(watermark)))
    except BaseException:
        if owns_transaction:
            conn.rollback()
        raise
    if owns_transaction:
        conn.commit()


def backfill_sensor_events(
    app_db: sqlite3.Connection,
    telemetry_db: sqlite3.Connection,
    *,
    batch_size: int = 50000,
    limit: int | None = None,
) -> dict[str, int]:
    """Copy legacy telemetry rows into ``sensor_samples`` in id batches.

    Returns counters (``copied``, ``scanned``, ``skipped``, ``batches``,
    ``resumed_from``, ``last_id``). ``limit`` caps the number of source rows
    scanned, which keeps tests small; a negative limit is rejected. Rows whose
    payload is not a JSON object are skipped and counted, but still advance the
    watermark so a re-run does not retry them forever.
    """
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    if limit is not None and limit < 0:
        raise ValueError("limit must not be negative")

    ensure_telemetry_schema(telemetry_db)
    last_id = _read_watermark(telemetry_db)
    resumed_from = last_id
    scanned = copied = skipped = batches = 0

    while True:
        remaining = None if limit is None else limit - scanned
        if remaining is not None and remaining <= 0:
            break
        fetch_size = batch_size if remaining is None else min(batch_size, remaining)
        rows = app_db.execute(
            _SELECT_SQL,
            (last_id, *_SOURCE_EVENT_TYPES, fetch_size),
        ).fetchall()
        if not rows:
            break

        samples: list[tuple[Any, ...]] = []
        for event_id, event_type, payload_json, created_at in rows:
            scanned += 1
            last_id = int(event_id)
            try:
                payload = json.loads(payload_json)
            except (TypeError, ValueError):
                skipped += 1
                continue
            if not isinstance(payload, dict):
                skipped += 1
                continue
            sample = canonicalize_sample(
                event_type,
                payload,
                ts_ms=int(created_at * 1000),
            )
            samples.append(_sample_row(sample))

        _write_batch(telemetry_db, samples, last_id)
        copied += len(samples)
        batches += 1

    return {
        "copied": copied,
        "scanned": scanned,
        "skipped": skipped,
        "batches": batches,
        "resumed_from": resumed_from,
        "last_id": last_id,
    }


def _mean(total: float, count: int) -> float | None:
    return None if count == 0 else total / count


def _close(left: float | None, right: float | None) -> bool:
    """Compare two averages with a tolerance, treating ``None`` specially."""
    if left is None or right is None:
        return left is None and right is None
    scale = max(1.0, abs(left), abs(right))
    return abs(left - right) <= _AVERAGE_ABS_TOL + _AVERAGE_REL_TOL * scale


def verify_backfill(
    app_db: sqlite3.Connection,
    telemetry_db: sqlite3.Connection,
) -> dict[str, Any]:
    """Compare counts and per-field averages across the overlapping window.

    The window is the timestamp span of the app rows the watermark covers. The
    telemetry side is aggregated over the same span, so samples written by the
    live writer outside the legacy window do not count as backfill drift.
    Pressure is compared after canonicalization, which is where kPa readings
    are scaled to hPa.

    This is a migration check, not a routine API: it decodes every covered app
    row and is intentionally a single sequential pass.
    """
    watermark = _read_watermark(telemetry_db)

    sums = {field: 0.0 for field in _VERIFY_FIELDS}
    counts = {field: 0 for field in _VERIFY_FIELDS}
    app_count = 0
    since_ms: int | None = None
    until_ms: int | None = None

    app_sql = (
        "SELECT event_type, payload_json, created_at FROM serial_events"
        f" WHERE id <= ? AND event_type IN ({_EVENT_PLACEHOLDERS}) ORDER BY id"
    )
    for event_type, payload_json, created_at in app_db.execute(
        app_sql, (watermark, *_SOURCE_EVENT_TYPES)
    ):
        try:
            payload = json.loads(payload_json)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        ts_ms = int(created_at * 1000)
        sample = canonicalize_sample(event_type, payload, ts_ms=ts_ms)
        app_count += 1
        since_ms = ts_ms if since_ms is None else min(since_ms, ts_ms)
        until_ms = ts_ms if until_ms is None else max(until_ms, ts_ms)
        for field in _VERIFY_FIELDS:
            value = getattr(sample, field)
            if value is None:
                continue
            sums[field] += float(value)
            counts[field] += 1

    if since_ms is None:
        telemetry_row = telemetry_db.execute(_TELEMETRY_AVERAGES_SQL).fetchone()
    else:
        window_sql = _TELEMETRY_AVERAGES_SQL + " WHERE ts_ms >= ? AND ts_ms <= ?"
        telemetry_row = telemetry_db.execute(
            window_sql, (since_ms, until_ms)
        ).fetchone()

    if telemetry_row is None:  # pragma: no cover - aggregate always returns a row
        raise RuntimeError("telemetry aggregate returned no row")
    telemetry_count = int(telemetry_row[0])
    telemetry_averages = telemetry_row[1 : 1 + len(_VERIFY_FIELDS)]

    averages: dict[str, dict[str, Any]] = {}
    for index, field in enumerate(_VERIFY_FIELDS):
        app_average = _mean(sums[field], counts[field])
        telemetry_average = telemetry_averages[index]
        if telemetry_average is not None:
            telemetry_average = float(telemetry_average)
        averages[field] = {
            "app": app_average,
            "telemetry": telemetry_average,
            "match": _close(app_average, telemetry_average),
        }

    counts_match = app_count == telemetry_count
    averages_match = all(entry["match"] for entry in averages.values())
    return {
        "ok": counts_match and averages_match,
        "counts_match": counts_match,
        "averages_match": averages_match,
        "app_count": app_count,
        "telemetry_count": telemetry_count,
        "watermark": watermark,
        "since_ms": since_ms,
        "until_ms": until_ms,
        "averages": averages,
    }

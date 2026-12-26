"""Read history points from the telemetry rollup tiers.

The history endpoint renders at most :data:`MAX_HISTORY_POINTS` buckets, but
the old ``serial_events`` aggregation could only honour that by discarding the
oldest points: a seven-day window at five-minute buckets is 2,016 buckets, so
two hours of chart silently vanished. Reading the pre-aggregated tiers makes
the opposite trade-off possible — widen the bucket instead of dropping data —
and lets the chart reach back far past the seven-day raw retention window.

Only the read-only connection is used here; nothing in this module writes.
"""

from __future__ import annotations

import math
import sqlite3
from typing import Any

#: Hard cap on points in one history response.
MAX_HISTORY_POINTS = 2000
#: Widest bucket the history contract allows, in seconds. The endpoint clamps
#: requested buckets to this, and widening never exceeds it for any window the
#: endpoint admits (five years at 2,000 points needs 79,200 s).
MAX_HISTORY_BUCKET_S = 86_400

#: A window this short is cheap enough to aggregate raw frames, and raw data is
#: the only tier that preserves sub-minute detail.
_RAW_MAX_WINDOW_S = 6 * 3600
_RAW_MAX_BUCKET_S = 60
#: Longest window routed to the minute tier. Minute rollups are retained for
#: six months; 90 days keeps a wide margin below that cutoff.
_MINUTE_TIER_MAX_WINDOW_S = 90 * 86_400
#: A bucket at or above half an hour is coarser than the minute tier's own
#: width, so there is nothing to gain from reading minutes.
_HOUR_TIER_MIN_BUCKET_S = 1800

#: Width of a rollup row's bucket, in seconds.
_TIER_WIDTH_S: dict[str, int] = {"1m": 60, "1h": 3600}

#: Canonical chart field -> raw ``sensor_samples`` column.
_RAW_COLUMNS: dict[str, str] = {
    "temp": "temp_c",
    "hum": "hum_pct",
    "press": "press_hpa",
    "light": "light",
    "sound": "sound",
    "prox": "prox",
}

#: Rollup table per tier. The tier above raw stores ``<field>_avg`` and the
#: per-field count ``n_<field>`` for weighted aggregation.
_ROLLUP_TABLES: dict[str, str] = {"1m": "telemetry_1m", "1h": "telemetry_1h"}


def choose_tier(window_s: float, bucket_s: int) -> str:
    """Pick the rollup tier that can answer a window without losing detail.

    ``raw`` is reserved for short windows at fine buckets; ``1h`` takes over
    once the window outgrows the minute tier's retention or the requested
    bucket is coarse enough that minute rows would only be re-summed. Everything
    in between reads ``1m``.
    """
    if window_s <= _RAW_MAX_WINDOW_S and bucket_s <= _RAW_MAX_BUCKET_S:
        return "raw"
    if window_s > _MINUTE_TIER_MAX_WINDOW_S or bucket_s >= _HOUR_TIER_MIN_BUCKET_S:
        return "1h"
    return "1m"


def _snap_width_s(width_s: int, tier: str) -> int:
    """Round a bucket width up to a whole number of the tier's rows."""
    tier_width_s = _TIER_WIDTH_S.get(tier)
    if tier_width_s is None:
        return width_s
    return -(-width_s // tier_width_s) * tier_width_s


def resolve_bucket(window_s: float, bucket_s: int) -> tuple[str, int]:
    """Return the tier to read and the bucket width the response will use.

    The requested bucket is widened when the window would otherwise exceed
    :data:`MAX_HISTORY_POINTS`; widths above the raw tier are rounded up to a
    whole tier row so the SQL never splits one rollup bucket across two points,
    and the result never exceeds :data:`MAX_HISTORY_BUCKET_S` (one day).
    Callers echo the returned width as the response's ``bucket``.
    """
    window_s = window_s if math.isfinite(window_s) else 0.0
    tier = choose_tier(window_s, bucket_s)
    width_s = max(int(bucket_s), 1)
    if tier != "raw":
        width_s = _snap_width_s(max(width_s, _TIER_WIDTH_S[tier]), tier)

    needed_s = math.ceil(max(window_s, 0.0) / MAX_HISTORY_POINTS)
    if needed_s > width_s:
        width_s = _snap_width_s(needed_s, tier)
    return tier, min(width_s, MAX_HISTORY_BUCKET_S)


def _select_expressions(tier: str, fields: list[str]) -> list[str]:
    """Build the aggregation expression for each field from the fixed maps.

    ``fields`` is intersected with the module's maps before this runs, so no
    caller-controlled text ever reaches the SQL.
    """
    if tier == "raw":
        return [f"AVG({_RAW_COLUMNS[name]})" for name in fields]
    return [f"SUM({name}_avg * n_{name}) / NULLIF(SUM(n_{name}), 0)" for name in fields]


def _plan(
    since_s: float,
    until_s: float,
    bucket_s: int,
    fields: list[str],
) -> tuple[str, int, list[str], int, int]:
    """Resolve tier, width (ms), known fields, and the half-open ms range."""
    tier, width_s = resolve_bucket(until_s - since_s, bucket_s)
    known = list(dict.fromkeys(name for name in fields if name in _RAW_COLUMNS))
    width_ms = width_s * 1000
    since_ms = math.floor(since_s * 1000.0)
    until_ms = math.ceil(until_s * 1000.0)
    start_ms = (since_ms // width_ms) * width_ms
    end_ms = -((-until_ms) // width_ms) * width_ms
    return tier, width_ms, known, start_ms, end_ms


def query_history(
    conn: sqlite3.Connection,
    *,
    since_s: float,
    until_s: float,
    bucket_s: int,
    fields: list[str],
) -> list[dict[str, Any]]:
    """Aggregate the chosen tier into ``bucket_s``-wide UTC epoch-ms buckets.

    Returns chronological ``{"t": epoch_seconds, "values": {field: avg}}``
    points. Above the raw tier, averages are weighted by each field's own count
    so a bucket where only some frames carried a reading is not skewed toward
    the frames that did. Unknown fields are omitted and values are rounded to
    three decimals. The effective bucket may be wider than requested; use
    :func:`resolve_bucket` to learn which width was used.
    """
    if not (math.isfinite(since_s) and math.isfinite(until_s)):
        return []
    tier, width_ms, known, start_ms, end_ms = _plan(since_s, until_s, bucket_s, fields)
    if not known or end_ms <= start_ms:
        return []

    table = "sensor_samples" if tier == "raw" else _ROLLUP_TABLES[tier]
    timestamp_column = "ts_ms" if tier == "raw" else "bucket_ms"
    expressions = _select_expressions(tier, known)
    inner_columns = ", ".join(
        f'{expression} AS "{name}"'
        for name, expression in zip(known, expressions, strict=True)
    )
    outer_columns = ", ".join(f'"{name}"' for name in known)
    # Widen the bucket rather than truncating: the inner DESC/LIMIT keeps the
    # newest points for a pathological window, the outer ORDER BY restores the
    # chronological order the chart expects. The computed bucket is aliased to
    # something other than ``bucket_ms``: rollup tables expose a column with
    # that name, and SQLite would then group by the tier row (one point per
    # minute) instead of by the requested bucket.
    sql = (
        f"SELECT bucket_start_ms, {outer_columns} FROM ("
        f"SELECT ({timestamp_column} / :width_ms) * :width_ms AS bucket_start_ms, "
        f"{inner_columns} "
        f"FROM {table} "
        f"WHERE {timestamp_column} >= :start_ms "
        f"AND {timestamp_column} < :end_ms "
        "GROUP BY bucket_start_ms ORDER BY bucket_start_ms DESC LIMIT :limit"
        ") ORDER BY bucket_start_ms ASC"
    )
    params = {
        "width_ms": width_ms,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "limit": MAX_HISTORY_POINTS,
    }

    points: list[dict[str, Any]] = []
    for row in conn.execute(sql, params):
        values = {
            name: round(float(row[name]), 3) for name in known if row[name] is not None
        }
        points.append(
            {
                "t": int(row["bucket_start_ms"]) // 1000,
                "values": dict(sorted(values.items())),
            }
        )
    return points

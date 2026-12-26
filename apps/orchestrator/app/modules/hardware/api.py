"""Hardware API endpoints for Arduino telemetry and LED control."""

from __future__ import annotations

import logging
import math
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.auth.dependencies import AuthContext, require_device
from app.db.connection import connect_readonly_db
from app.db.repositories.base import fetch_all
from app.modules.hardware.alerts import EnvironmentalAlert, get_alert_manager
from app.modules.hardware.unified_bridge import get_unified_bridge
from app.modules.telemetry import connect_telemetry_readonly
from app.modules.telemetry import (
    MAX_HISTORY_BUCKET_S,
    MAX_HISTORY_POINTS,
    query_history,
    resolve_bucket,
)
from app.tools.monitor import _cpu_temp_c

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/hardware", tags=["hardware"])


class TelemetryResponse(BaseModel):
    connected: bool
    temperature: float | None = None
    humidity: float | None = None
    pressure: float | None = None
    light: float | int | None = None
    accelerometer: list[float] | None = None
    sound: int | float | None = None
    proximity: int | None = None
    gesture: int | str | None = None
    gyroscope: list[float] | None = None
    magnetometer: list[float] | None = None
    color_rgb: list[int] | None = None
    color_hex: str | None = None
    color_name: str | None = None
    robot_state: str | None = None
    s_pan: int | float | None = None
    s_tilt: int | float | None = None
    s_wave: int | float | None = None
    is_waving: bool | None = None
    transport: str | None = None
    raw: dict[str, Any] | None = None
    last_telemetry_at: float | None = None
    last_error: str | None = None
    protocol_version: int | None = None
    ok: bool = True


class LedControlRequest(BaseModel):
    r: int = Field(ge=0, le=255, description="Red channel (0-255)")
    g: int = Field(ge=0, le=255, description="Green channel (0-255)")
    b: int = Field(ge=0, le=255, description="Blue channel (0-255)")
    pattern: str | None = Field(default="solid", description="LED pattern: solid, breathe, blink")


class LedControlResponse(BaseModel):
    ok: bool
    error: str | None = None
    #: True when the firmware acknowledged the command (physical output is
    #: unverifiable from the core, so the UI must not claim more than this).
    acked: bool = False
    transport: str | None = None


class AlertsResponse(BaseModel):
    alerts: list[EnvironmentalAlert]
    active_count: int
    smoothed_values: dict[str, float]
    ok: bool = True


class AlertsHistoryResponse(BaseModel):
    alerts: list[EnvironmentalAlert]
    count: int
    ok: bool = True


class TelemetryHistoryPoint(BaseModel):
    t: int
    values: dict[str, float]


class TelemetryHistoryResponse(BaseModel):
    points: list[TelemetryHistoryPoint]
    fields: list[str]
    bucket: int
    since: float
    until: float
    ok: bool = True


#: Event types that carry sensor frames (USB writes "telemetry", BLE "ble_telemetry").
TELEMETRY_EVENT_TYPES = ("telemetry", "ble_telemetry")
#: Firmware/legacy aliases normalized to the chart-facing field names.
HISTORY_FIELD_ALIASES = {
    "tempC": "temp",
    "temperature": "temp",
    "humidity": "hum",
    "pressHpa": "press",
    "pressure": "press",
    "a": "light",
    "snd": "sound",
    "proximity": "prox",
}
#: Canonical chart field -> payload keys, in priority order. This map is the
#: only source of SQL expressions for the history query: requested field names
#: are normalized through it but never interpolated into SQL text.
HISTORY_FIELD_SOURCES: dict[str, tuple[str, ...]] = {
    "temp": ("temp", "tempC", "temperature"),
    "hum": ("hum", "humidity"),
    "press": ("press", "pressHpa", "pressure"),
    "light": ("light", "a"),
    "sound": ("sound", "snd"),
    "prox": ("prox", "proximity"),
}
DEFAULT_HISTORY_FIELDS = ("temp", "hum", "press", "light", "sound", "prox")
DEFAULT_HISTORY_BUCKET = 10
#: Serial events are pruned after 7 days, and the UI's widest chart window is
#: 7 days, so an unbounded `since` can never add data. Clamping keeps the
#: bucket count (and the SQLite scan) bounded.
MAX_HISTORY_WINDOW_SEC = 7 * 24 * 60 * 60.0
#: Rollup history reaches the hour tier's five-year retention (see
#: ``rollups.prune_telemetry``), and the bucket widens to fit the point cap, so
#: the window may be far longer than the raw retention without growing the
#: response.
TELEMETRY_MAX_HISTORY_WINDOW_SEC = 5 * 365 * 24 * 60 * 60.0
#: Sub-five-second buckets add no visible detail at 2 Hz telemetry and make a
#: long window (hundreds of thousands of buckets) expensive to group in SQL.
MIN_HISTORY_BUCKET = 5
#: Legacy firmware emits pressure in kPa (for example 91.8); table_robot_v3
#: emits hPa (918). `/telemetry` rescales any value below 200 by 10, so the
#: history aggregation must use the same rule or the chart shows a value
#: one decimal place off from the live card (and a step after a flash).
PRESSURE_KPA_THRESHOLD = 200.0
PRESSURE_KPA_SCALE = 10.0
#: The PWA polls every 30 s with a new ``until`` but the same window length,
#: bucket, and fields. Caching on that key lets two polls share one
#: aggregation while keeping chart data at most one TTL behind real time.
HISTORY_CACHE_TTL_SEC = 60.0
#: An expired entry may still answer while a refresh fails, so a transient
#: timeout does not blank a chart that was working a minute ago.
HISTORY_CACHE_STALE_GRACE_SEC = 15 * 60.0
HISTORY_CACHE_MAX_ENTRIES = 16
#: Hard cap on one aggregation. A cold 7-day scan measured ~15 s on the
#: production host; this leaves headroom without letting a wedged read pin a
#: threadpool worker (and the client) forever.
HISTORY_QUERY_BUDGET_SEC = 30.0
#: Telemetry history is read from the rollup tiers unless an operator pins the
#: legacy ``serial_events`` path. ``new`` is the default and uses rollups
#: whenever the app exposes a telemetry database path.
TELEMETRY_SOURCE_ENV = "POTAETO_TELEMETRY_SOURCE"
TELEMETRY_SOURCE_LEGACY = "legacy"
#: Names the source that answered a chart request (``rollup`` or ``legacy``) so
#: operators can see a degraded read without changing the JSON contract.
HISTORY_SOURCE_HEADER = "X-Telemetry-Source"


@dataclass(frozen=True)
class _HistoryCacheEntry:
    points: tuple[TelemetryHistoryPoint, ...]
    stored_at: float
    #: Effective bucket width when the entry came from the rollup path; ``None``
    #: for legacy entries, which always echo the requested bucket.
    bucket: int | None = None


class HistoryCache:
    """Small thread-safe TTL cache for bucketed telemetry history.

    Sync endpoints run in FastAPI's threadpool, so two polls can enter at once.
    The lock only guards the mapping; the aggregation itself never holds it.
    """

    def __init__(
        self,
        ttl_sec: float = HISTORY_CACHE_TTL_SEC,
        stale_grace_sec: float = HISTORY_CACHE_STALE_GRACE_SEC,
        max_entries: int = HISTORY_CACHE_MAX_ENTRIES,
    ) -> None:
        self.ttl_sec = ttl_sec
        self.stale_grace_sec = stale_grace_sec
        self.max_entries = max_entries
        self._entries: OrderedDict[tuple[Any, ...], _HistoryCacheEntry] = OrderedDict()
        self._lock = threading.Lock()

    def get(
        self, key: tuple[Any, ...], *, fresh: bool = True
    ) -> _HistoryCacheEntry | None:
        """Return ``key`` while it is fresh (or within the stale grace)."""
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            age = now - entry.stored_at
            if age > self.stale_grace_sec:
                del self._entries[key]
                return None
            if fresh and age > self.ttl_sec:
                return None
            self._entries.move_to_end(key)
            return entry

    def put(
        self,
        key: tuple[Any, ...],
        points: Sequence[TelemetryHistoryPoint],
        *,
        bucket: int | None = None,
    ) -> None:
        with self._lock:
            self._entries[key] = _HistoryCacheEntry(
                tuple(points), time.monotonic(), bucket
            )
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)


def get_history_cache(request: Request) -> HistoryCache:
    """Return the app's history cache (created by ``create_app``)."""
    cache = getattr(request.app.state, "telemetry_history_cache", None)
    if cache is None:
        cache = HistoryCache()
        request.app.state.telemetry_history_cache = cache
    return cache


def _history_cache_key(
    since: float,
    until: float,
    bucket: int,
    fields: Sequence[str],
    source: str,
) -> tuple[Any, ...]:
    """Build the cache key for one chart window.

    Live windows (the chart's rolling "now") key on the window *length* so the
    PWA's 30 s poll reuses the entry after advancing ``until``; historical
    windows key on their exact bounds so one period's points are never served
    for another. ``source`` keeps rollup and legacy entries from ever crossing.
    """
    window = round(until - since, 3)
    if until >= time.time() - HISTORY_CACHE_TTL_SEC:
        return ("live", source, window, bucket, tuple(fields))
    return ("exact", source, round(since, 3), round(until, 3), bucket, tuple(fields))


def _history_source(request: Request) -> tuple[str | None, bool]:
    """Return the telemetry database path and whether rollups should be read.

    Rollups need a configured path (Task 9 wires ``Settings.telemetry_db_path``
    onto ``app.state``) and are disabled when the app is configured for the
    legacy ``serial_events`` reader. The app's settings win when present, so a
    test or one-off run that builds a ``Settings`` object describes the source
    truthfully; the environment variable is the fallback for a request whose
    app carries no settings (and matches what ``get_settings`` reads).
    """
    path = getattr(request.app.state, "telemetry_db_path", None)
    settings = getattr(request.app.state, "settings", None)
    mode = getattr(settings, "telemetry_source", "") or os.environ.get(
        TELEMETRY_SOURCE_ENV, "new"
    )
    mode = str(mode).strip().lower()
    return (
        str(path) if path is not None else None,
        path is not None and mode != TELEMETRY_SOURCE_LEGACY,
    )


def _history_fetch_rows(
    db_path: str | Path,
    shared_conn: sqlite3.Connection,
    sql: str,
    params: Sequence[Any],
) -> list[sqlite3.Row]:
    """Run the aggregation on a dedicated read-only connection.

    The shared connection's helpers hold ``WRITE_LOCK`` for execute+fetchall, so
    a multi-second scan would serialize every telemetry INSERT and every
    ``/v1/health`` probe behind it. WAL readers do not need that lock: this
    opens a second ``mode=ro`` handle and lets SQLite's progress handler abort
    the statement once the budget is spent.

    ``:memory:`` databases (tests) cannot be opened by a second connection, so
    they fall back to the shared handle. A file database never does.
    """
    if str(db_path) == ":memory:":
        return fetch_all(shared_conn, sql, params)

    deadline = time.monotonic() + HISTORY_QUERY_BUDGET_SEC
    conn = connect_readonly_db(db_path)
    try:

        def check_budget() -> int:
            return 1 if time.monotonic() > deadline else 0

        # Check the clock every ~10k VM instructions: cheap relative to the
        # json_extract work, and precise enough for a thirty-second budget.
        conn.set_progress_handler(check_budget, 10_000)
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _history_fetch_rollup_points(
    db_path: str | Path,
    *,
    since_s: float,
    until_s: float,
    bucket_s: int,
    fields: Sequence[str],
) -> list[dict[str, Any]]:
    """Aggregate the telemetry rollups on a dedicated read-only handle.

    Same budget discipline as the legacy read: the progress handler aborts the
    statement once :data:`HISTORY_QUERY_BUDGET_SEC` is spent, and the handle is
    opened ``mode=ro`` so chart reads never contend with the telemetry writer.
    """
    deadline = time.monotonic() + HISTORY_QUERY_BUDGET_SEC
    conn = connect_telemetry_readonly(db_path)
    try:

        def check_budget() -> int:
            return 1 if time.monotonic() > deadline else 0

        conn.set_progress_handler(check_budget, 10_000)
        return query_history(
            conn,
            since_s=since_s,
            until_s=until_s,
            bucket_s=bucket_s,
            fields=list(fields),
        )
    finally:
        conn.close()


def _legacy_history_has_rows(
    db_path: str | Path,
    shared_conn: sqlite3.Connection,
    *,
    since: float,
    until: float,
    aggregations: Sequence[tuple[str, str]],
) -> bool:
    """Return whether ``serial_events`` can populate this window.

    An upgraded host boots with an empty ``telemetry.db`` while
    ``serial_events`` still holds the last week, so an empty rollup result is
    only a legitimate empty chart when the legacy store has nothing either.
    The probe mirrors the history aggregation's row filters (telemetry event
    types, object payload, a numeric value for at least one requested field)
    and runs on the same dedicated read-only connection as that query.
    """
    keys = [
        key for name, _ in aggregations for key in HISTORY_FIELD_SOURCES.get(name, ())
    ]
    if not keys:
        return False
    field_matches = " OR ".join(
        f"json_type(payload_json, '$.{key}') IN ('integer', 'real')" for key in keys
    )
    placeholders = ", ".join("?" for _ in TELEMETRY_EVENT_TYPES)
    sql = (
        "SELECT 1 FROM serial_events "
        f"WHERE event_type IN ({placeholders}) "
        "AND json_valid(payload_json) "
        "AND json_type(payload_json) = 'object' "
        f"AND ({field_matches}) "
        "AND created_at >= ? AND created_at <= ? LIMIT 1"
    )
    params: list[Any] = [*TELEMETRY_EVENT_TYPES, since, until]
    try:
        rows = _history_fetch_rows(db_path, shared_conn, sql, params)
    except (sqlite3.Error, OSError) as exc:
        # The rollup read already succeeded and returned an empty window; an
        # unreadable legacy store only means this request stays empty.
        logger.warning("legacy telemetry history probe failed: %s", exc)
        return False
    return bool(rows)


def _build_history_points(
    rows: Sequence[sqlite3.Row],
    aggregations: Sequence[tuple[str, str]],
) -> list[TelemetryHistoryPoint]:
    """Convert aggregation rows to chart points, dropping null averages."""
    points: list[TelemetryHistoryPoint] = []
    for row in rows:
        values = {
            name: round(float(row[name]), 3)
            for name, _ in aggregations
            if row[name] is not None
        }
        points.append(
            TelemetryHistoryPoint(
                t=int(row["bucket_start"]),
                values=dict(sorted(values.items())),
            )
        )
    return points


def _history_numeric_sql(key: str) -> str:
    """Return the numeric JSON node for ``key``, skipping strings/booleans."""
    return (
        f"CASE WHEN json_type(payload_json, '$.{key}') IN ('integer', 'real') "
        f"THEN json_extract(payload_json, '$.{key}') END"
    )


def _history_pressure_sql(key: str) -> str:
    """Return a pressure reading normalized to hPa row by row.

    The scaling happens before ``AVG`` so a bucket that mixes kPa and hPa
    frames averages comparable values instead of mixing units.
    """
    value = f"json_extract(payload_json, '$.{key}')"
    return (
        f"CASE WHEN json_type(payload_json, '$.{key}') IN ('integer', 'real') "
        f"THEN (CASE WHEN {value} < {PRESSURE_KPA_THRESHOLD} "
        f"THEN {value} * {PRESSURE_KPA_SCALE} ELSE {value} END) END"
    )


def _history_aggregate_sql(name: str) -> str | None:
    """Return the ``AVG(json_extract(...))`` expression for a canonical field.

    Unknown fields return ``None`` so callers can echo them in the response
    without ever placing caller-controlled text in the query.
    """
    sources = HISTORY_FIELD_SOURCES.get(name)
    if not sources:
        return None
    # Only numeric JSON nodes are averaged; strings and booleans are skipped so
    # the result matches the previous Python-side normalization. Pressure is
    # unit-normalized per row (kPa -> hPa) to match the live telemetry endpoint.
    builder = _history_pressure_sql if name == "press" else _history_numeric_sql
    candidates = ", ".join(builder(key) for key in sources)
    return f"AVG(COALESCE({candidates}))"


def _parse_history_fields(raw: str | None) -> list[str]:
    requested = [
        part.strip()
        for part in (raw or "").split(",")
        if part.strip()
    ]
    if not requested:
        return list(DEFAULT_HISTORY_FIELDS)
    seen: list[str] = []
    for name in requested:
        canonical = HISTORY_FIELD_ALIASES.get(name, name)
        if canonical not in seen:
            seen.append(canonical)
    return seen


def get_bridge() -> Any:
    """Return the active unified robot bridge (USB preferred, BLE fallback)."""
    return get_unified_bridge()


@router.get("/telemetry", response_model=TelemetryResponse)
def get_telemetry(
    _ctx: Annotated[AuthContext, Depends(require_device)],
) -> TelemetryResponse:
    """Return latest sensor data (temperature, humidity, pressure, light, accelerometer, connected)."""
    bridge = get_bridge()
    connected = bridge.is_connected
    latest = bridge.latest_telemetry

    temp = (
        latest.get("temp")
        if latest.get("temp") is not None
        else latest.get("tempC", latest.get("temperature"))
    )
    hum = latest.get("hum") if latest.get("hum") is not None else latest.get("humidity")
    press = (
        latest.get("press")
        if latest.get("press") is not None
        else latest.get("pressHpa", latest.get("pressure"))
    )
    light = latest.get("light") if latest.get("light") is not None else latest.get("a")
    acc = latest.get("accelerometer")
    if acc is None:
        if "ax" in latest and "ay" in latest and "az" in latest:
            acc = [float(latest["ax"]), float(latest["ay"]), float(latest["az"])]
        elif "acc" in latest:
            acc = (
                latest["acc"]
                if isinstance(latest["acc"], list)
                else [float(latest["acc"]), 0.0, 0.0]
            )

    press_val = float(press) if press is not None else None
    # If pressure is in kPa (~90-110 kPa), convert to standard hPa (~900-1100 hPa)
    if press_val is not None and press_val < 200.0:
        press_val = round(press_val * 10.0, 1)

    # Color processing from APDS-9960 RGBA channels
    r_raw = latest.get("r")
    g_raw = latest.get("g")
    b_raw = latest.get("b")
    a_raw = latest.get("a") if latest.get("a") is not None else light

    color_rgb: list[int] | None = None
    color_hex: str | None = None
    color_name: str | None = None
    if (
        r_raw is not None
        and g_raw is not None
        and b_raw is not None
        and a_raw is not None
        and float(a_raw) > 0
    ):
        a_f = float(a_raw)
        nr = min(255, max(0, int(round((float(r_raw) / a_f) * 255))))
        ng = min(255, max(0, int(round((float(g_raw) / a_f) * 255))))
        nb = min(255, max(0, int(round((float(b_raw) / a_f) * 255))))
        color_rgb = [nr, ng, nb]
        color_hex = f"#{nr:02x}{ng:02x}{nb:02x}"
        max_c, min_c = max(nr, ng, nb), min(nr, ng, nb)
        if max_c - min_c < 20:
            color_name = "Neutral / Ambient White"
        elif nr == max_c and nr > ng + 15 and nr > nb + 15:
            color_name = "Warm / Reddish"
        elif ng == max_c and ng > nr + 15 and ng > nb + 15:
            color_name = "Greenish"
        elif nb == max_c and nb > nr + 15 and nb > ng + 15:
            color_name = "Bluish"
        else:
            color_name = "Ambient Mixed"

    # Gyroscope [gx, gy, gz]
    gyro = latest.get("gyroscope")
    if gyro is None and "gx" in latest and "gy" in latest and "gz" in latest:
        gyro = [float(latest["gx"]), float(latest["gy"]), float(latest["gz"])]

    # Magnetometer [mx, my, mz]
    mag = latest.get("magnetometer")
    if mag is None and "mx" in latest and "my" in latest and "mz" in latest:
        mag = [float(latest["mx"]), float(latest["my"]), float(latest["mz"])]

    snd = latest.get("snd") if latest.get("snd") is not None else latest.get("sound")
    prox = latest.get("prox") if latest.get("prox") is not None else latest.get("proximity")
    gest = latest.get("gest") if latest.get("gest") is not None else latest.get("gesture")
    robot_st = latest.get("s") or latest.get("robot_state")

    return TelemetryResponse(
        connected=connected,
        temperature=float(temp) if temp is not None else None,
        humidity=float(hum) if hum is not None else None,
        pressure=press_val,
        light=light,
        accelerometer=acc if isinstance(acc, list) else None,
        sound=snd,
        proximity=prox,
        gesture=gest,
        gyroscope=gyro if isinstance(gyro, list) else None,
        magnetometer=mag if isinstance(mag, list) else None,
        color_rgb=color_rgb,
        color_hex=color_hex,
        color_name=color_name,
        robot_state=str(robot_st) if robot_st is not None else None,
        s_pan=latest.get("s_pan"),
        s_tilt=latest.get("s_tilt"),
        s_wave=latest.get("s_wave"),
        is_waving=latest.get("is_waving"),
        transport=latest.get("transport"),
        raw=latest if latest else None,
        last_telemetry_at=getattr(bridge, "last_telemetry_at", None),
        last_error=getattr(bridge, "last_error", None),
        protocol_version=getattr(bridge, "protocol_version", None),
        ok=True,
    )


@router.post("/led", response_model=LedControlResponse)
async def set_led(request: LedControlRequest) -> LedControlResponse:
    """Accept RGB and optional pattern, call bridge to set LED color."""
    bridge = get_bridge()
    pattern = request.pattern or "solid"
    result = await bridge.set_led(r=request.r, g=request.g, b=request.b, pattern=pattern)
    ok = bool(result.get("ok", False))
    return LedControlResponse(
        ok=ok,
        error=result.get("error"),
        acked=ok,
        transport=result.get("transport") or getattr(bridge, "active_transport", None),
    )


@router.get("/telemetry/history", response_model=TelemetryHistoryResponse)
def get_telemetry_history(
    request: Request,
    response: Response,
    _ctx: Annotated[AuthContext, Depends(require_device)],
    since: float | None = None,
    until: float | None = None,
    fields: str | None = None,
    bucket: int = DEFAULT_HISTORY_BUCKET,
) -> TelemetryHistoryResponse:
    """Return time-bucketed telemetry points for the history chart.

    The default source is the telemetry database's rollup tiers (``raw`` /
    ``1m`` / ``1h``), which reach far past the seven-day raw retention and let
    the effective bucket widen instead of dropping the oldest points. Values are
    weighted per field inside the tier chain, so partial-coverage buckets stay
    honest. When no telemetry path is configured, or the app is configured for
    ``legacy``, rows come from ``serial_events`` exactly as before; a failing
    rollup read degrades to that path too, with the window re-clamped to the
    seven days that table actually retains. An empty rollup result does the same
    when ``serial_events`` still has rows for the (re-clamped) window, so an
    upgraded host shows its retained history before the backfill runs; a truly
    empty rollup tier stays an empty chart. The ``X-Telemetry-Source`` response
    header names the source that answered.

    The window is clamped to :data:`MAX_HISTORY_WINDOW_SEC` for the legacy path
    (raw events are pruned after a week) and to
    :data:`TELEMETRY_MAX_HISTORY_WINDOW_SEC` for rollups; the bucket is clamped
    to :data:`MIN_HISTORY_BUCKET` so ``since=0&bucket=1`` cannot ask SQLite to
    group millions of buckets. The response's ``bucket`` is the effective
    width: the rollup path widens it so the response never exceeds
    :data:`MAX_HISTORY_POINTS` points. Non-finite bounds are rejected with a
    400 because the JSON encoder cannot serialize them.

    The scan runs on its own read-only connection so it never holds
    ``WRITE_LOCK`` (telemetry writes and ``/v1/health`` stay responsive), and
    identical/rolling windows are served from a 60 s cache so the PWA's 30 s
    poll does not re-aggregate every time. Points may therefore trail real time
    by up to one TTL; ``since``/``until`` still echo the request.
    """
    resolved_until = float(until) if until is not None else time.time()
    resolved_since = float(since) if since is not None else resolved_until - 3600.0
    if resolved_since > resolved_until:
        resolved_since, resolved_until = resolved_until, resolved_since
    if not (math.isfinite(resolved_since) and math.isfinite(resolved_until)):
        raise HTTPException(
            status_code=400, detail="since and until must be finite timestamps"
        )
    db = getattr(request.app.state, "db", None)
    telemetry_path, use_rollups = _history_source(request)
    max_window = (
        TELEMETRY_MAX_HISTORY_WINDOW_SEC if use_rollups else MAX_HISTORY_WINDOW_SEC
    )
    resolved_since = max(resolved_since, resolved_until - max_window)

    resolved_bucket = (
        DEFAULT_HISTORY_BUCKET
        if bucket <= 0
        else max(MIN_HISTORY_BUCKET, min(bucket, MAX_HISTORY_BUCKET_S))
    )
    resolved_fields = _parse_history_fields(fields)

    points: list[TelemetryHistoryPoint] = []
    response_bucket = resolved_bucket
    source = "rollup" if use_rollups else "legacy"
    response.headers[HISTORY_SOURCE_HEADER] = source
    aggregations = [
        (name, expression)
        for name in resolved_fields
        if (expression := _history_aggregate_sql(name)) is not None
    ]
    if db is not None and aggregations:
        cache = get_history_cache(request)
        cache_key = _history_cache_key(
            resolved_since,
            resolved_until,
            resolved_bucket,
            resolved_fields,
            source,
        )
        entry = cache.get(cache_key)
        if entry is not None:
            points = list(entry.points)
            if entry.bucket is not None:
                response_bucket = entry.bucket
        else:
            rollup_points: list[dict[str, Any]] | None = None
            if use_rollups and telemetry_path is not None:
                _, effective_bucket = resolve_bucket(
                    resolved_until - resolved_since, resolved_bucket
                )
                try:
                    rollup_points = _history_fetch_rollup_points(
                        telemetry_path,
                        since_s=resolved_since,
                        until_s=resolved_until,
                        bucket_s=resolved_bucket,
                        fields=[name for name, _ in aggregations],
                    )
                except (sqlite3.Error, OSError) as exc:
                    # A missing/unreadable telemetry.db is expected on a fresh
                    # install; serial_events still has the recent window.
                    logger.warning(
                        "telemetry history rollup query failed, falling back to "
                        "serial_events: %s",
                        exc,
                    )
                else:
                    # A fresh install creates an empty telemetry.db, but an
                    # upgraded host still has up to a week of serial_events.
                    # Keep an empty rollup answer only when the legacy store
                    # cannot fill this window either.
                    legacy_since = max(
                        resolved_since, resolved_until - MAX_HISTORY_WINDOW_SEC
                    )
                    if not rollup_points and _legacy_history_has_rows(
                        request.app.state.settings.db_path,
                        db,
                        since=legacy_since,
                        until=resolved_until,
                        aggregations=aggregations,
                    ):
                        logger.info(
                            "telemetry rollups are empty for a window serial_events "
                            "can still serve; reading legacy history"
                        )
                        rollup_points = None
                    else:
                        response_bucket = effective_bucket

            if rollup_points is not None:
                points = [
                    TelemetryHistoryPoint(t=int(point["t"]), values=point["values"])
                    for point in rollup_points
                ]
                cache.put(cache_key, points, bucket=response_bucket)
            else:
                if use_rollups:
                    # ``serial_events`` retains one week: re-clamp the degraded
                    # read so it cannot claim a five-year window, and cache it
                    # under the legacy key so the rollup key stays clean for a
                    # retry once the telemetry store recovers.
                    resolved_since = max(
                        resolved_since, resolved_until - MAX_HISTORY_WINDOW_SEC
                    )
                    response.headers[HISTORY_SOURCE_HEADER] = "legacy"
                    cache_key = _history_cache_key(
                        resolved_since,
                        resolved_until,
                        resolved_bucket,
                        resolved_fields,
                        "legacy",
                    )
                    cached_legacy = cache.get(cache_key)
                    if cached_legacy is not None:
                        points = list(cached_legacy.points)
                        if cached_legacy.bucket is not None:
                            response_bucket = cached_legacy.bucket
                if not points:
                    selected = ", ".join(f'"{name}"' for name, _ in aggregations)
                    grouped = ", ".join(
                        expression + ' AS "' + name + '"'
                        for name, expression in aggregations
                    )
                    placeholders = ", ".join("?" for _ in TELEMETRY_EVENT_TYPES)
                    # Group in SQLite and keep only the newest MAX_HISTORY_POINTS
                    # buckets; the outer ORDER BY restores chronological order.
                    sql = (
                        f"SELECT bucket_start, {selected} FROM ("
                        "SELECT CAST(created_at / ? AS INTEGER) * ? AS bucket_start, "
                        f"{grouped} FROM serial_events "
                        f"WHERE event_type IN ({placeholders}) "
                        "AND json_valid(payload_json) "
                        "AND json_type(payload_json) = 'object' "
                        "AND created_at >= ? AND created_at <= ? "
                        "GROUP BY bucket_start ORDER BY bucket_start DESC LIMIT ?"
                        ") ORDER BY bucket_start ASC"
                    )
                    params: list[Any] = [
                        resolved_bucket,
                        resolved_bucket,
                        *TELEMETRY_EVENT_TYPES,
                        resolved_since,
                        resolved_until,
                        MAX_HISTORY_POINTS,
                    ]
                    try:
                        rows = _history_fetch_rows(
                            request.app.state.settings.db_path, db, sql, params
                        )
                    except (sqlite3.Error, OSError) as exc:
                        # A wedged or interrupted read must not hang the request.
                        # Serve the last window if it is still trustworthy, else
                        # fail with the API's standard envelope and ask the
                        # client to retry.
                        logger.warning("telemetry history query failed: %s", exc)
                        stale = cache.get(cache_key, fresh=False)
                        if stale is None:
                            raise HTTPException(
                                status_code=503,
                                detail="telemetry history temporarily unavailable",
                                headers={"Retry-After": "5"},
                            ) from exc
                        points = list(stale.points)
                        if stale.bucket is not None:
                            response_bucket = stale.bucket
                    else:
                        points = _build_history_points(rows, aggregations)
                        cache.put(cache_key, points)

    return TelemetryHistoryResponse(
        points=points,
        fields=resolved_fields,
        bucket=response_bucket,
        since=resolved_since,
        until=resolved_until,
        ok=True,
    )


@router.get("/sensors/alerts", response_model=AlertsResponse)
def get_sensor_alerts() -> AlertsResponse:
    """Return active environmental alerts and smoothed metrics."""
    manager = get_alert_manager()
    bridge = get_bridge()
    telemetry = getattr(bridge, "latest_telemetry", {}) if bridge else {}
    cpu_temp = _cpu_temp_c()
    alerts = manager.check_telemetry(telemetry=telemetry, cpu_temp=cpu_temp)
    return AlertsResponse(
        alerts=alerts,
        active_count=len(alerts),
        smoothed_values=manager.get_smoothed_values(),
        ok=True,
    )


@router.get("/sensors/alerts/history", response_model=AlertsHistoryResponse)
def get_sensor_alert_history(
    _ctx: Annotated[AuthContext, Depends(require_device)],
    limit: int = 50,
) -> AlertsHistoryResponse:
    """Return recent environmental alerts recorded from ingested telemetry."""
    manager = get_alert_manager()
    history = manager.get_history(limit=max(1, min(limit, 200)))
    return AlertsHistoryResponse(
        alerts=history,
        count=len(history),
        ok=True,
    )

"""Hardware API endpoints for Arduino telemetry and LED control."""

from __future__ import annotations

import logging
import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.auth.dependencies import AuthContext, require_device
from app.db.repositories.base import fetch_all
from app.hardware.alerts import EnvironmentalAlert, get_alert_manager
from app.hardware.unified_bridge import get_unified_bridge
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
MAX_HISTORY_POINTS = 2000
DEFAULT_HISTORY_BUCKET = 10
MAX_HISTORY_BUCKET = 86400
#: Serial events are pruned after 7 days, and the UI's widest chart window is
#: 7 days, so an unbounded `since` can never add data. Clamping keeps the
#: bucket count (and the SQLite scan) bounded.
MAX_HISTORY_WINDOW_SEC = 7 * 24 * 60 * 60.0
#: Sub-five-second buckets add no visible detail at 2 Hz telemetry and make a
#: long window (hundreds of thousands of buckets) expensive to group in SQL.
MIN_HISTORY_BUCKET = 5
#: Legacy firmware emits pressure in kPa (for example 91.8); table_robot_v3
#: emits hPa (918). `/telemetry` rescales any value below 200 by 10, so the
#: history aggregation must use the same rule or the chart shows a value
#: one decimal place off from the live card (and a step after a flash).
PRESSURE_KPA_THRESHOLD = 200.0
PRESSURE_KPA_SCALE = 10.0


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
    _ctx: Annotated[AuthContext, Depends(require_device)],
    since: float | None = None,
    until: float | None = None,
    fields: str | None = None,
    bucket: int = DEFAULT_HISTORY_BUCKET,
) -> TelemetryHistoryResponse:
    """Return time-bucketed telemetry points for the history chart.

    Rows come from ``serial_events``; values are averaged per bucket in SQL
    (``json_extract`` + ``AVG``), aliases (``tempC``/``pressHpa``/``a``) are
    folded in by the fixed field map, and the query returns at most 2,000
    buckets so a long window never loads raw 2 Hz rows into Python.

    The window is clamped to :data:`MAX_HISTORY_WINDOW_SEC` and the bucket to
    :data:`MIN_HISTORY_BUCKET`; otherwise ``since=0&bucket=1`` would ask SQLite
    to group millions of buckets.
    """
    resolved_until = float(until) if until is not None else time.time()
    resolved_since = float(since) if since is not None else resolved_until - 3600.0
    if resolved_since > resolved_until:
        resolved_since, resolved_until = resolved_until, resolved_since
    resolved_since = max(resolved_since, resolved_until - MAX_HISTORY_WINDOW_SEC)

    resolved_bucket = (
        DEFAULT_HISTORY_BUCKET
        if bucket <= 0
        else max(MIN_HISTORY_BUCKET, min(bucket, MAX_HISTORY_BUCKET))
    )
    resolved_fields = _parse_history_fields(fields)

    db = getattr(request.app.state, "db", None)
    points: list[TelemetryHistoryPoint] = []
    aggregations = [
        (name, expression)
        for name in resolved_fields
        if (expression := _history_aggregate_sql(name)) is not None
    ]
    if db is not None and aggregations:
        selected = ", ".join(f'"{name}"' for name, _ in aggregations)
        grouped = ", ".join(
            expression + ' AS "' + name + '"' for name, expression in aggregations
        )
        placeholders = ", ".join("?" for _ in TELEMETRY_EVENT_TYPES)
        # Group in SQLite and keep only the newest MAX_HISTORY_POINTS buckets;
        # the outer ORDER BY restores chronological order for the chart.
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
        # fetch_all executes and consumes under WRITE_LOCK: telemetry writes on
        # every frame must not reset a cursor that outlives the lock.
        rows = fetch_all(db, sql, params)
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

    return TelemetryHistoryResponse(
        points=points,
        fields=resolved_fields,
        bucket=resolved_bucket,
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

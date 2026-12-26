"""Telemetry module: sensor/host stores, rollups, and read helpers.

The telemetry database holds one row per accepted sensor frame plus
minute/hour/day rollups. It is written by a single batched writer and read by
the history API through a separate read-only connection, so readers never
queue behind the write lock.
"""

from app.modules.telemetry.connection import (
    connect_host_db,
    connect_host_readonly,
    connect_telemetry_db,
    connect_telemetry_readonly,
)
from app.modules.telemetry.normalize import canonicalize_sample
from app.modules.telemetry.pressure import (
    PRESSURE_FIELDS,
    PRESSURE_KPA_SCALE,
    PRESSURE_KPA_THRESHOLD,
    normalize_pressure_fields,
    normalize_pressure_hpa,
)
from app.modules.telemetry.query import (
    MAX_HISTORY_BUCKET_S,
    MAX_HISTORY_POINTS,
    query_history,
    resolve_bucket,
)
from app.modules.telemetry.rollups import (
    catch_up_rollups,
    maintain_rollups,
    needs_catch_up,
    prune_telemetry,
    rebuild_rollup,
)
from app.modules.telemetry.runtime import (
    resolve_storage_paths,
    telemetry_active,
)
from app.runtime_support import run_in_thread
from app.modules.telemetry.schema import (
    SENSOR_SAMPLE_COLUMNS,
    TELEMETRY_SCHEMA_VERSION,
    ensure_telemetry_schema,
)
from app.modules.telemetry.writer import TelemetryWriter

__all__ = [
    "MAX_HISTORY_BUCKET_S",
    "MAX_HISTORY_POINTS",
    "PRESSURE_FIELDS",
    "PRESSURE_KPA_SCALE",
    "PRESSURE_KPA_THRESHOLD",
    "SENSOR_SAMPLE_COLUMNS",
    "TELEMETRY_SCHEMA_VERSION",
    "TelemetryWriter",
    "canonicalize_sample",
    "catch_up_rollups",
    "connect_host_db",
    "connect_host_readonly",
    "connect_telemetry_db",
    "connect_telemetry_readonly",
    "ensure_telemetry_schema",
    "maintain_rollups",
    "needs_catch_up",
    "normalize_pressure_fields",
    "normalize_pressure_hpa",
    "prune_telemetry",
    "query_history",
    "rebuild_rollup",
    "resolve_bucket",
    "resolve_storage_paths",
    "run_in_thread",
    "telemetry_active",
]

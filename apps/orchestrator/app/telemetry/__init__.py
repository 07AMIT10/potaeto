"""Telemetry storage: SQLite schema and connection helpers.

The telemetry database holds one row per accepted sensor frame plus
minute/hour/day rollups. It is written by a single batched writer and read by
the history API through a separate read-only connection, so readers never
queue behind the write lock.
"""

from app.telemetry.connection import (
    connect_host_db,
    connect_host_readonly,
    connect_telemetry_db,
    connect_telemetry_readonly,
)
from app.telemetry.schema import (
    SENSOR_SAMPLE_COLUMNS,
    TELEMETRY_SCHEMA_VERSION,
    ensure_telemetry_schema,
)

__all__ = [
    "SENSOR_SAMPLE_COLUMNS",
    "TELEMETRY_SCHEMA_VERSION",
    "connect_host_db",
    "connect_host_readonly",
    "connect_telemetry_db",
    "connect_telemetry_readonly",
    "ensure_telemetry_schema",
]

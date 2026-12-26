"""SQLite schema for the telemetry database (``telemetry.db``).

Schema is defined by the insights awareness design, sections 9.1 and 9.2.
Every statement is idempotent so :func:`ensure_telemetry_schema` can run on
each startup.
"""

from __future__ import annotations

import sqlite3

#: Bumped whenever the DDL or rollup shape changes.
TELEMETRY_SCHEMA_VERSION = 1

#: ``PRAGMA auto_vacuum`` value for incremental vacuuming.
_AUTO_VACUUM_INCREMENTAL = 2

#: Exact insert column order used by the telemetry writer.
SENSOR_SAMPLE_COLUMNS: tuple[str, ...] = (
    "ts_ms",
    "source",
    "device_ms",
    "temp_c",
    "hum_pct",
    "press_hpa",
    "light",
    "sound",
    "prox",
    "ax",
    "ay",
    "az",
    "gx",
    "gy",
    "gz",
    "mx",
    "my",
    "mz",
    "state",
    "state_code",
    "gesture",
    "confidence",
    "error_code",
    "quality",
    "extra_json",
)

_SENSOR_SAMPLES_DDL = """
CREATE TABLE IF NOT EXISTS sensor_samples (
    id           INTEGER PRIMARY KEY,       -- no AUTOINCREMENT
    ts_ms        INTEGER NOT NULL,          -- server receive time, UTC epoch ms
    source       TEXT    NOT NULL,          -- 'usb' | 'ble'
    device_ms    INTEGER,                   -- firmware uptime millis (diagnostic only)
    temp_c       REAL,
    hum_pct      REAL,
    press_hpa    REAL,                      -- normalized to hPa
    light        REAL,                      -- APDS clear channel, not lux
    sound        REAL,                      -- firmware level index, not calibrated dB
    prox         INTEGER,
    ax REAL, ay REAL, az REAL,
    gx REAL, gy REAL, gz REAL,
    mx REAL, my REAL, mz REAL,
    state        TEXT,                      -- canonical state name
    state_code   INTEGER,
    gesture      INTEGER,
    confidence   INTEGER,
    error_code   INTEGER,
    quality      INTEGER NOT NULL DEFAULT 0, -- bitmask: 1 gap-adjacent, 2 sentinel, 4 alias-only, 8 duplicate
    extra_json   TEXT NOT NULL DEFAULT '{}'  -- unknown/new firmware fields, verbatim
)
"""

_SENSOR_SAMPLES_INDEXES = (
    (
        "CREATE INDEX IF NOT EXISTS idx_sensor_samples_ts"
        " ON sensor_samples(ts_ms)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_sensor_samples_src_ts"
        " ON sensor_samples(source, ts_ms)"
    ),
)

_TELEMETRY_META_DDL = """
CREATE TABLE IF NOT EXISTS telemetry_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""


def _rollup_ddl(table: str) -> str:
    """Build the rollup DDL shared by the 1m/1h/1d tiers.

    ``n_*`` counts record how many frames in the bucket carried a usable
    value for each field, so rollups can be recomputed as weighted averages
    and coverage stays honest across partial buckets.
    """
    return f"""
CREATE TABLE IF NOT EXISTS {table} (
    bucket_ms  INTEGER PRIMARY KEY,          -- UTC epoch ms, floored bucket start
    n          INTEGER NOT NULL,             -- frames in the bucket
    n_temp     INTEGER NOT NULL DEFAULT 0,
    n_hum      INTEGER NOT NULL DEFAULT 0,
    n_press    INTEGER NOT NULL DEFAULT 0,
    n_light    INTEGER NOT NULL DEFAULT 0,
    n_sound    INTEGER NOT NULL DEFAULT 0,
    n_prox     INTEGER NOT NULL DEFAULT 0,
    temp_avg REAL, temp_min REAL, temp_max REAL,
    hum_avg REAL, hum_min REAL, hum_max REAL,
    press_avg REAL, press_min REAL, press_max REAL,
    light_avg REAL, light_max REAL,
    sound_avg REAL, sound_max REAL,
    prox_avg REAL, prox_min INTEGER,
    state_last TEXT
) WITHOUT ROWID
"""


_ROLLUP_TABLES = ("telemetry_1m", "telemetry_1h", "telemetry_1d")

_DDL_STATEMENTS: tuple[str, ...] = (
    _SENSOR_SAMPLES_DDL,
    *_SENSOR_SAMPLES_INDEXES,
    _TELEMETRY_META_DDL,
    *(_rollup_ddl(table) for table in _ROLLUP_TABLES),
)

_UPSERT_SCHEMA_VERSION = """
INSERT INTO telemetry_meta (key, value) VALUES ('schema_version', ?)
ON CONFLICT(key) DO UPDATE SET value = excluded.value
"""


def _ensure_incremental_auto_vacuum(conn: sqlite3.Connection) -> None:
    """Convert a legacy store to ``auto_vacuum=INCREMENTAL`` exactly once.

    New stores are already in incremental mode because
    :func:`app.modules.telemetry.connection.connect_telemetry_db` sets the pragma before
    any table exists. An existing non-autovacuum database only adopts the new
    mode after a full ``VACUUM``, so run that one-time migration here (before
    the schema transaction starts). No-op once converted.
    """
    row = conn.execute("PRAGMA auto_vacuum").fetchone()
    if row is not None and int(row[0]) == _AUTO_VACUUM_INCREMENTAL:
        return
    if conn.in_transaction:
        raise RuntimeError(
            "telemetry auto_vacuum conversion requires no active transaction"
        )
    conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
    row = conn.execute("PRAGMA auto_vacuum").fetchone()
    if row is None or int(row[0]) != _AUTO_VACUUM_INCREMENTAL:
        conn.execute("VACUUM")
    row = conn.execute("PRAGMA auto_vacuum").fetchone()
    if row is None or int(row[0]) != _AUTO_VACUUM_INCREMENTAL:
        raise RuntimeError("telemetry database did not adopt incremental auto_vacuum")


def ensure_telemetry_schema(conn: sqlite3.Connection) -> None:
    """Create telemetry tables/indexes if missing and record the version.

    Runs the one-time incremental auto-vacuum conversion first, then all DDL
    plus the version upsert in one transaction, so a process killed mid-run
    leaves the database unchanged. Safe to call repeatedly.
    """
    _ensure_incremental_auto_vacuum(conn)
    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        for statement in _DDL_STATEMENTS:
            conn.execute(statement)
        conn.execute(_UPSERT_SCHEMA_VERSION, (str(TELEMETRY_SCHEMA_VERSION),))
    except BaseException:
        if owns_transaction:
            conn.rollback()
        raise
    if owns_transaction:
        conn.commit()

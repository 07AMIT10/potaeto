"""SQLite schema for the host database (``host.db``).

Schema is defined by the insights awareness design, section 9.3. Every
statement is idempotent so :func:`ensure_host_schema` can run on each sample,
which keeps a fresh boot safe before the core process has ever started.
"""

from __future__ import annotations

import sqlite3

#: Bumped whenever the DDL or rollup shape changes.
HOST_SCHEMA_VERSION = 2

#: Exact insert column order used by the host sampler.
HOST_SAMPLE_COLUMNS: tuple[str, ...] = (
    "ts_ms",
    "cpu_pct",
    "load1",
    "mem_used_pct",
    "mem_avail_mb",
    "swap_used_mb",
    "cpu_temp_c",
    "battery_pct",
    "battery_state",
    "ac_online",
    "lid_open",
    "session_locked",
    "idle_s",
    "disk_used_pct",
    "disk_free_gb",
    "wifi_rssi_dbm",
    "uptime_s",
    "cgroup_mem_mb",
    "extra_json",
)

HOST_SAMPLE_DDL = """
CREATE TABLE IF NOT EXISTS host_samples (
    ts_ms          INTEGER PRIMARY KEY,
    cpu_pct        REAL,          -- delta since previous sample
    load1          REAL,
    mem_used_pct   REAL,
    mem_avail_mb   REAL,
    swap_used_mb   REAL,
    cpu_temp_c     REAL,          -- preferred x86_pkg_temp, else first positive zone
    battery_pct    REAL,
    battery_state  TEXT,          -- charging | discharging | full | not-charging | unknown
    ac_online      INTEGER,       -- 0/1/NULL
    lid_open       INTEGER,       -- 0/1/NULL
    session_locked INTEGER,       -- 0/1/NULL (best effort, logind)
    idle_s         REAL,          -- best effort (logind IdleHint/IdleSinceHint)
    disk_used_pct  REAL,
    disk_free_gb   REAL,
    wifi_rssi_dbm  REAL,          -- /proc/net/wireless
    uptime_s       INTEGER,
    cgroup_mem_mb  REAL,
    extra_json     TEXT NOT NULL DEFAULT '{}'
)
"""

_HOST_META_DDL = """
CREATE TABLE IF NOT EXISTS host_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""

#: Continuous numeric fields carried through the hourly/daily rollups.
HOST_ROLLUP_FIELDS: tuple[str, ...] = (
    "cpu_pct",
    "load1",
    "mem_used_pct",
    "mem_avail_mb",
    "swap_used_mb",
    "cpu_temp_c",
    "battery_pct",
    "disk_used_pct",
    "disk_free_gb",
    "wifi_rssi_dbm",
    "cgroup_mem_mb",
    "idle_s",
)

#: Point-in-time state carried as ``<field>_last`` on the rollups.
HOST_ROLLUP_STATE_FIELDS: tuple[str, ...] = (
    "battery_state",
    "ac_online",
    "lid_open",
    "session_locked",
)

_STATE_LAST_TYPES: dict[str, str] = {
    "battery_state": "TEXT",
    "ac_online": "INTEGER",
    "lid_open": "INTEGER",
    "session_locked": "INTEGER",
}


def _rollup_columns() -> tuple[tuple[str, str], ...]:
    """Return ``(name, declaration)`` pairs shared by DDL and migration."""
    columns: list[tuple[str, str]] = [
        ("bucket_ms", "INTEGER PRIMARY KEY"),
        ("n", "INTEGER NOT NULL"),
    ]
    columns += [
        (f"n_{field}", "INTEGER NOT NULL DEFAULT 0")
        for field in HOST_ROLLUP_FIELDS
    ]
    columns += [
        (f"{field}_{agg}", "REAL")
        for field in HOST_ROLLUP_FIELDS
        for agg in ("avg", "min", "max")
    ]
    columns += [
        (f"{field}_last", _STATE_LAST_TYPES[field])
        for field in HOST_ROLLUP_STATE_FIELDS
    ]
    return tuple(columns)


def _rollup_ddl(table: str) -> str:
    """Build the rollup DDL shared by the 1h/1d tiers.

    ``n_*`` counts record how many samples in the bucket carried a usable value
    for each field, so rollups can be recomputed as weighted averages and
    coverage stays honest across partial buckets. ``*_last`` columns carry the
    state of the host at the end of the bucket (matching ``state_last`` in the
    telemetry rollups).
    """
    lines = [
        "bucket_ms  INTEGER PRIMARY KEY,   -- UTC epoch ms, floored bucket start",
        "n          INTEGER NOT NULL,      -- samples in the bucket",
    ]
    lines += [
        f"n_{field} INTEGER NOT NULL DEFAULT 0," for field in HOST_ROLLUP_FIELDS
    ]
    lines += [
        f"{field}_avg REAL, {field}_min REAL, {field}_max REAL,"
        for field in HOST_ROLLUP_FIELDS
    ]
    last_columns = [
        f"{field}_last {_STATE_LAST_TYPES[field]}"
        for field in HOST_ROLLUP_STATE_FIELDS
    ]
    lines += [
        f"{column}," if index < len(last_columns) - 1 else column
        for index, column in enumerate(last_columns)
    ]
    body = "\n".join(f"    {line}" for line in lines)
    return f"CREATE TABLE IF NOT EXISTS {table} (\n{body}\n) WITHOUT ROWID\n"


_ROLLUP_TABLES = ("host_1h", "host_1d")

_DDL_STATEMENTS: tuple[str, ...] = (
    HOST_SAMPLE_DDL,
    _HOST_META_DDL,
    *(_rollup_ddl(table) for table in _ROLLUP_TABLES),
)

_UPSERT_SCHEMA_VERSION = """
INSERT INTO host_meta (key, value) VALUES ('schema_version', ?)
ON CONFLICT(key) DO UPDATE SET value = excluded.value
"""


def _ensure_rollup_columns(conn: sqlite3.Connection) -> None:
    """Add rollup columns that a database created by an older build lacks.

    ``CREATE TABLE IF NOT EXISTS`` never alters an existing table, so a
    ``host.db`` written before a rollup field was added would otherwise miss
    that field forever. New rollup fields are always nullable or defaulted, so
    ``ALTER TABLE ... ADD COLUMN`` is safe and keeps the upgrade in place.
    """
    for table in _ROLLUP_TABLES:
        existing = {
            row[1] for row in conn.execute(f"PRAGMA table_info({table})")
        }
        for name, declaration in _rollup_columns():
            if name in existing or name in ("bucket_ms", "n"):
                continue
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN {name} {declaration}"
            )
            existing.add(name)


def ensure_host_schema(conn: sqlite3.Connection) -> None:
    """Create host tables if missing and record the version.

    Runs all DDL plus the version upsert in one transaction, so a process
    killed mid-run leaves the database unchanged. Safe to call repeatedly and
    safe to call before the core has ever touched ``host.db``.
    """
    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        for statement in _DDL_STATEMENTS:
            conn.execute(statement)
        _ensure_rollup_columns(conn)
        conn.execute(_UPSERT_SCHEMA_VERSION, (str(HOST_SCHEMA_VERSION),))
    except BaseException:
        if owns_transaction:
            conn.rollback()
        raise
    if owns_transaction:
        conn.commit()

"""SQLite connections for telemetry.db and host.db.

Writers get one long-lived connection configured for many small batched
inserts. Readers use a separate read-only connection so they never block the
writer's lock and cannot mutate the store by accident.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path


def _connect_writer(
    path: str | Path,
    *,
    cache_size_kb: int,
    mmap_size_bytes: int,
    auto_vacuum_incremental: bool = False,
) -> sqlite3.Connection:
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    if auto_vacuum_incremental:
        # Must precede table creation (and the WAL switch) on a new file:
        # SQLite only applies a new auto_vacuum mode to an existing database
        # after a full VACUUM (handled once by ensure_telemetry_schema).
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute(f"PRAGMA cache_size=-{int(cache_size_kb)}")
    conn.execute(f"PRAGMA mmap_size={int(mmap_size_bytes)}")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA journal_size_limit=67108864")
    conn.execute("PRAGMA secure_delete=OFF")
    return conn


def _connect_readonly(
    path: str | Path, *, busy_timeout_ms: int
) -> sqlite3.Connection:
    uri = f"{Path(path).expanduser().resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
    return conn


def connect_telemetry_db(path: str | Path) -> sqlite3.Connection:
    """Open the telemetry writer connection, creating parent dirs as needed.

    Telemetry stores use ``auto_vacuum=INCREMENTAL`` so bounded retention can
    return free pages without a full-file rewrite; schema init converts older
    databases that predate this setting.
    """
    return _connect_writer(
        path,
        cache_size_kb=64_000,
        mmap_size_bytes=134_217_728,
        auto_vacuum_incremental=True,
    )


def connect_telemetry_readonly(
    path: str | Path, *, busy_timeout_ms: int = 5000
) -> sqlite3.Connection:
    """Open a read-only telemetry connection for the history API."""
    return _connect_readonly(path, busy_timeout_ms=busy_timeout_ms)


def connect_host_db(path: str | Path) -> sqlite3.Connection:
    """Open the host sampler writer connection.

    Host rows are dense but small, so the cache and mmap window stay modest
    (8 MB cache, 32 MB mmap) compared to the telemetry store.
    """
    return _connect_writer(path, cache_size_kb=8_000, mmap_size_bytes=33_554_432)


def connect_host_readonly(
    path: str | Path, *, busy_timeout_ms: int = 5000
) -> sqlite3.Connection:
    """Open a read-only host connection for the history API."""
    return _connect_readonly(path, busy_timeout_ms=busy_timeout_ms)

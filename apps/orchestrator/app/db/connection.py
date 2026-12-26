"""SQLite connection setup and migration runner."""

from __future__ import annotations

import logging
import sqlite3
import threading
from pathlib import Path

from app.db.migrations import discover_migrations, discover_module_migrations

logger = logging.getLogger(__name__)

#: Process-wide write lock guarding the single shared connection.
#:
#: `check_same_thread=False` lets FastAPI's threadpool and the event loop use
#: one ``sqlite3.Connection``. Without a lock, one thread can call ``BEGIN`` or
#: ``COMMIT`` while another is mid-transaction: writes join the wrong
#: transaction, commits land early, or SQLite raises "cannot start a
#: transaction within a transaction". Every write path acquires this reentrant
#: lock (``BaseRepo.write_transaction`` and the ``transaction`` helper), and
#: ``LockedConnection``/the fetch helpers also hold it for reads, because the
#: Python sqlite3 module resets cached statements when another thread executes.
WRITE_LOCK = threading.RLock()

SCHEMA_VERSION_TABLE = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL DEFAULT (datetime('now'))
)
"""

MODULE_SCHEMA_TABLE = """
CREATE TABLE IF NOT EXISTS module_migrations (
    module TEXT NOT NULL,
    version INTEGER NOT NULL,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (module, version)
)
"""


class LockedConnection(sqlite3.Connection):
    """A shared connection whose statement entry points take the write lock.

    Python's sqlite3 connection is not safe for two threads to call
    ``execute`` concurrently even with ``check_same_thread=False`` (the module
    resets cached statements), and its transaction state is connection-wide.
    Wrapping the statement methods means reads and writes are serialized
    without every caller remembering to lock. The lock is reentrant, so a
    ``write_transaction`` holding it can keep calling ``execute``.
    """

    def execute(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        with WRITE_LOCK:
            return super().execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        with WRITE_LOCK:
            return super().executemany(*args, **kwargs)

    def executescript(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        with WRITE_LOCK:
            return super().executescript(*args, **kwargs)


def load_vec_extension(conn: sqlite3.Connection) -> bool:
    """Load sqlite-vec extension if available. Returns True if loaded."""
    try:
        import sqlite_vec

        conn.enable_load_extension(True)
        try:
            sqlite_vec.load(conn)
            return True
        finally:
            conn.enable_load_extension(False)
    except Exception as exc:
        logger.debug("sqlite-vec extension not loaded: %s", exc)
        return False


def _backfill_memory_vectors(conn: sqlite3.Connection) -> None:
    """Index vectors for any memory rows missing from vec_memories."""
    try:
        has_vec = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vec_memories'"
        ).fetchone()
        if not has_vec:
            return
        rows = conn.execute(
            """
            SELECT m.rowid, m.content
            FROM memories m
            LEFT JOIN vec_memories v ON v.rowid = m.rowid
            WHERE m.deleted = 0 AND v.rowid IS NULL AND m.content != ''
            """
        ).fetchall()
        if not rows:
            return
        from app.modules.memory import generate_embedding, serialize_float32

        with WRITE_LOCK:
            for row in rows:
                rowid, content = row[0], row[1]
                vec = generate_embedding(content)
                conn.execute(
                    "INSERT INTO vec_memories(rowid, embedding) VALUES (?, ?)",
                    (rowid, serialize_float32(vec)),
                )
            conn.commit()
    except Exception as exc:
        logger.debug("Vector backfill skipped: %s", exc)


def connect_db(path: str | Path) -> sqlite3.Connection:
    """Open a connection configured with the canonical pragmas.

    `check_same_thread=False` is required because FastAPI request handlers and
    background workers share the connection. Cross-thread writes are serialized
    by :data:`WRITE_LOCK` (not just SQLite's own locking), because a shared
    connection's transaction state is global: an unlocked second writer can
    commit the first writer's in-flight transaction.
    """
    if str(path) != ":memory:":
        path = Path(path).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, factory=LockedConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    load_vec_extension(conn)
    return conn


def connect_readonly_db(
    path: str | Path, *, busy_timeout_ms: int = 5000
) -> sqlite3.Connection:
    """Open a second, read-only handle for long analytical reads.

    Long reads must not use the shared connection: :func:`fetch_one` /
    :func:`fetch_all` hold the process-wide :data:`WRITE_LOCK` for
    execute+consume, so a multi-second aggregation stalls every telemetry write
    and every health probe behind it. WAL lets this connection read a
    consistent snapshot while the single writer keeps committing.

    ``mode=ro`` makes writes fail at the SQLite layer (a reporting path can
    never mutate data); ``query_only`` pins that for the session and
    ``busy_timeout`` bounds the wait when a checkpoint or exclusive lock is in
    progress. Callers own the handle and must close it.
    """
    uri = f"{Path(path).expanduser().resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
    return conn


def _sql_literal(value: str) -> str:
    """Quote a discovery-controlled identifier for a migration transaction."""
    return "'" + value.replace("'", "''") + "'"


def run_migrations(conn: sqlite3.Connection) -> None:
    """Apply every baseline and module migration not yet recorded.

    Baseline migrations are tracked by integer ``version`` in
    ``schema_version``; module migrations are tracked by ``(module, version)``
    in ``module_migrations`` so each module owns a conflict-free sequence.
    Each migration and its ledger row are applied atomically; calling this
    repeatedly is a no-op for already-applied migrations.
    """
    load_vec_extension(conn)
    conn.execute(SCHEMA_VERSION_TABLE)
    conn.commit()

    applied = {row[0] for row in conn.execute("SELECT version FROM schema_version")}
    for migration in discover_migrations():
        if migration.version in applied:
            continue
        script = (
            "BEGIN;\n"
            f"{migration.sql}\n"
            f"INSERT INTO schema_version (version) VALUES ({migration.version});\n"
            "COMMIT;\n"
        )
        try:
            conn.executescript(script)
        except Exception:
            conn.rollback()
            raise

    run_module_migrations(conn)
    _backfill_memory_vectors(conn)


def run_module_migrations(
    conn: sqlite3.Connection, *, modules_dir: Path | None = None
) -> int:
    """Apply pending module-owned migrations; return how many were applied.

    Each module owns its own version sequence under
    ``app/modules/<id>/migrations/NNNN_*.sql`` tracked by ``(module, version)``
    in ``module_migrations``. ``modules_dir`` is overridable for tests; normal
    calls discover every module directory on disk.
    """
    conn.execute(MODULE_SCHEMA_TABLE)
    conn.commit()
    applied_modules = {
        (row[0], row[1])
        for row in conn.execute("SELECT module, version FROM module_migrations")
    }
    applied_count = 0
    migrations = (
        discover_module_migrations(modules_dir)
        if modules_dir is not None
        else discover_module_migrations()
    )
    for module_migration in migrations:
        key = (module_migration.module, module_migration.version)
        if key in applied_modules:
            continue
        script = (
            "BEGIN;\n"
            f"{module_migration.sql}\n"
            "INSERT INTO module_migrations (module, version, name) VALUES ("
            f"{_sql_literal(module_migration.module)}, "
            f"{module_migration.version}, "
            f"{_sql_literal(module_migration.name)});\n"
            "COMMIT;\n"
        )
        try:
            conn.executescript(script)
        except Exception:
            conn.rollback()
            raise
        applied_count += 1
    return applied_count

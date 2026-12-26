"""Read-only SQLite adapter and guarded ad-hoc SQL runner.

The MCP server must never mutate Potaeto state. Every connection is opened
with SQLite's ``mode=ro`` URI, ``PRAGMA query_only=ON`` and a busy timeout.
The ad-hoc ``query`` tool adds a table allowlist (enumerated from the live
schema minus sensitive tables), an authorizer that rejects writes,
PRAGMAs, ATTACH/transactions and dangerous functions, plus a progress-handler
deadline and bounded row/cell sizes.
"""

from __future__ import annotations

import math
import sqlite3
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from app.modules.mcp.config import McpSettings
from app.modules.mcp.text import clip

DATABASE_NAMES = ("potaeto", "telemetry", "host", "papers")

#: Never readable through any MCP tool, even with explicit SQL.
SENSITIVE_TABLES = frozenset(
    {
        "devices",
        "users",
        "settings",
        "journal_settings",
        "pairing_codes",
        "client_operations",
        "sync_changes",
    }
)

_DENIED_TABLES = frozenset(
    {
        "sqlite_sequence",
        "dbstat",
        "sqlite_dbpage",
        "sqlite_dbdata",
        "sqlite_dbptr",
        "fts5vocab",
    }
)

_DENIED_FUNCTIONS = frozenset(
    {
        "load_extension",
        "readfile",
        "writefile",
        "edit",
        "fts3_tokenizer",
        "sqlite_dbpage",
        "sqlite_dbdata",
        "sqlite_dbptr",
        "sqlite_compileoption_get",
        "randomblob",
        "zeroblob",
        "printf",
        "format",
    }
)

_READ_ACTIONS = frozenset(
    {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        sqlite3.SQLITE_RECURSIVE,
    }
)
_MASTER_TABLES = frozenset(
    {"sqlite_master", "sqlite_schema", "sqlite_temp_master", "sqlite_temp_schema"}
)

_SQLITE_LIMITS = (
    ("SQLITE_LIMIT_LENGTH", 1_000_000),
    ("SQLITE_LIMIT_SQL_LENGTH", 50_000),
    ("SQLITE_LIMIT_COLUMN", 200),
    ("SQLITE_LIMIT_EXPR_DEPTH", 100),
    ("SQLITE_LIMIT_COMPOUND_SELECT", 50),
    ("SQLITE_LIMIT_VDBE_OP", 250_000),
    ("SQLITE_LIMIT_FUNCTION_ARG", 32),
    ("SQLITE_LIMIT_ATTACHED", 0),
    ("SQLITE_LIMIT_LIKE_PATTERN_LENGTH", 1000),
)


class DatabaseUnavailable(RuntimeError):
    """A configured SQLite database file does not exist."""


class QueryError(RuntimeError):
    """A rejected or failed ad-hoc SQL query."""


class DatabaseAdapter:
    """Lazy read-only connections to the four Potaeto SQLite stores."""

    def __init__(self, settings: McpSettings) -> None:
        self.settings = settings
        self._paths: dict[str, Path] = {
            "potaeto": Path(settings.db_path),
            "telemetry": Path(settings.telemetry_db_path),
            "host": Path(settings.host_db_path),
            "papers": Path(settings.papers_db_path),
        }
        self._tables_cache: dict[str, frozenset[str]] = {}
        # SQLite's read-only WAL connections contend heavily when many threads
        # open/query the same file concurrently (measured ~12x CPU burn at
        # n=12). Serializing local reads keeps latency bounded and avoids
        # starving the single-core quota on the agent host.
        self._lock = threading.RLock()

    # -- paths/availability -------------------------------------------------

    def path(self, name: str) -> Path:
        try:
            return self._paths[name]
        except KeyError as exc:
            raise KeyError(f"unknown database: {name}") from exc

    def available(self, name: str) -> bool:
        if name not in self._paths:
            return False
        try:
            return self._paths[name].is_file()
        except OSError:
            return False

    @contextmanager
    def open(self, name: str) -> Iterator[sqlite3.Connection]:
        path = self.path(name)
        if not path.is_file():
            raise DatabaseUnavailable(f"database not available: {name}")
        uri = f"{path.expanduser().resolve().as_uri()}?mode=ro"
        with self._lock:
            conn = sqlite3.connect(uri, uri=True)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA query_only=ON")
                conn.execute("PRAGMA busy_timeout=5000")
                yield conn
            finally:
                conn.close()

    def tables(self, name: str) -> frozenset[str]:
        if name in self._tables_cache:
            return self._tables_cache[name]
        with self.open(name) as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            ).fetchall()
        tables = frozenset(str(row[0]) for row in rows if row[0])
        self._tables_cache[name] = tables
        return tables

    def table_exists(self, name: str, table: str) -> bool:
        try:
            return table in self.tables(name)
        except DatabaseUnavailable:
            return False

    # -- internal reads -----------------------------------------------------

    def rows(
        self,
        name: str,
        sql: str,
        params: Sequence[Any] = (),
        max_rows: int | None = None,
    ) -> list[dict[str, Any]]:
        """Run a trusted internal SELECT and return row dicts."""
        with self.open(name) as conn:
            cursor = conn.execute(sql, tuple(params))
            rows = (
                cursor.fetchmany(int(max_rows))
                if max_rows is not None
                else cursor.fetchall()
            )
            return [dict(row) for row in rows]

    # -- guarded ad-hoc SQL -------------------------------------------------

    def run_query(
        self,
        database: str,
        sql: str,
        limit: int | None = None,
        timeout_s: float | None = None,
        max_cell_chars: int = 4000,
    ) -> dict[str, Any]:
        """Execute one read-only statement with allowlist + timeout + caps."""
        if database not in DATABASE_NAMES:
            raise QueryError(
                f"unknown database {database!r}; expected one of: {', '.join(DATABASE_NAMES)}"
            )
        statement = str(sql or "").strip()
        if not statement:
            raise QueryError("sql is required")
        if len(statement) > 50_000:
            raise QueryError("sql statement is too long")
        if not self.available(database):
            raise QueryError(f"database not available: {database}")

        cap = self.settings.max_rows
        effective_limit = cap if limit is None else max(1, min(int(limit), cap))
        timeout = (
            self.settings.query_timeout_s
            if timeout_s is None
            else max(0.01, float(timeout_s))
        )
        try:
            all_tables = {name.lower() for name in self.tables(database)}
        except (DatabaseUnavailable, sqlite3.Error) as exc:
            raise QueryError(f"could not inspect database {database}: {exc}") from exc
        allowed = all_tables - SENSITIVE_TABLES

        def authorizer(
            action: int,
            arg1: Any,
            arg2: Any,
            dbname: Any,
            trigger: Any,
        ) -> int:
            if action == sqlite3.SQLITE_READ:
                table = str(arg1 or "").lower()
                if not table:
                    return sqlite3.SQLITE_OK
                if table in SENSITIVE_TABLES or table in _DENIED_TABLES:
                    return sqlite3.SQLITE_DENY
                if table in _MASTER_TABLES:
                    return sqlite3.SQLITE_DENY
                # Table-valued PRAGMA functions (pragma_table_info, etc.)
                # bypass the PRAGMA action; deny them for a consistent policy.
                if table.startswith(("pragma_", "sqlite_")):
                    return sqlite3.SQLITE_DENY
                if table in allowed:
                    return sqlite3.SQLITE_OK
                # SQLite reports CTE names as READ tables too. Any name that is
                # not a real table in this database can only be a CTE alias.
                if table not in all_tables:
                    return sqlite3.SQLITE_OK
                return sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_FUNCTION:
                function = str(arg2 or "").lower()
                if function in _DENIED_FUNCTIONS:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            if action in _READ_ACTIONS:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        deadline = time.monotonic() + timeout
        exceeded = False

        def progress() -> int:
            nonlocal exceeded
            if time.monotonic() > deadline:
                exceeded = True
                return 1
            return 0

        try:
            with self.open(database) as conn:
                if hasattr(conn, "setlimit"):
                    for name, value in _SQLITE_LIMITS:
                        limit_id = getattr(sqlite3, name, None)
                        if limit_id is None:
                            continue
                        try:
                            conn.setlimit(limit_id, value)
                        except (AttributeError, sqlite3.Error):
                            pass
                conn.set_authorizer(authorizer)
                conn.set_progress_handler(progress, 250)
                try:
                    cursor = conn.execute(statement)
                    if cursor.description is None:
                        raise QueryError("statement does not return rows")
                    columns = [str(col[0]) for col in cursor.description]
                    fetched = cursor.fetchmany(effective_limit + 1)
                finally:
                    conn.set_progress_handler(None, 0)
            truncated = len(fetched) > effective_limit
            rows: list[dict[str, Any]] = []
            for raw_row in fetched[:effective_limit]:
                row: dict[str, Any] = {}
                for column, value in zip(columns, raw_row):
                    row[column] = _json_safe(value, max_cell_chars)
                rows.append(row)
        except QueryError:
            raise
        except Exception as exc:  # sqlite3 errors and multi-statement warnings
            if exceeded:
                raise QueryError(
                    f"query timeout after {timeout:g}s (interrupted)"
                ) from exc
            raise QueryError(str(exc) or exc.__class__.__name__) from exc

        return {
            "database": database,
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "truncated": truncated,
            "limit": effective_limit,
        }

    def close_all(self) -> None:
        """Connections are per-call; retained for lifecycle symmetry."""


def _json_safe(value: Any, max_cell_chars: int) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or value in (float("inf"), float("-inf")):
            return None
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<blob:{len(bytes(value))} bytes>"
    if isinstance(value, str):
        return clip(value, max_cell_chars)
    return clip(str(value), max_cell_chars)

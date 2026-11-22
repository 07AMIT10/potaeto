"""Resolve device bearer tokens for core and the voice worker.

Core holds one shared SQLite connection; the voice worker owns no connection
and instead opens a fresh read-only handle per request. Both paths agree on the
same one-row lookup, so a token that works on one service works on the other
and a revoked device stops working on both.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from app.auth.tokens import hash_token
from app.db.repositories.base import fetch_one


class VoiceAuthUnavailable(RuntimeError):
    """The device database cannot be consulted; the caller must fail closed."""


@dataclass(frozen=True)
class DeviceIdentity:
    """The identity attached to a validated device token."""

    user_id: str
    device_id: str


def resolve_device(conn: sqlite3.Connection, token: str) -> DeviceIdentity | None:
    """Return the device for ``token``, or ``None`` when unknown or revoked.

    One plain autocommit read: no transaction, cache, index, or ``SELECT *``.
    Rows are read by position so this works with and without ``sqlite3.Row``.
    Use ``fetch_one`` so execute+fetch stay under the shared connection's lock;
    a bare ``conn.execute(...).fetchone()`` can lose the cursor to another
    request mid-read and return a row with the wrong columns.
    """
    row = fetch_one(
        conn,
        "SELECT id, user_id, revoked_at FROM devices WHERE token_hash = ?",
        (hash_token(token),),
    )
    if row is None or row[2] is not None:
        return None
    return DeviceIdentity(user_id=row[1], device_id=row[0])


class SharedConnectionLookup:
    """Resolve tokens against the core's long-lived shared connection."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def resolve(self, token: str) -> DeviceIdentity | None:
        return resolve_device(self.conn, token)


class ReadOnlyDeviceLookup:
    """Resolve tokens by opening the SQLite file read-only once per request.

    A fresh connection per call means a database replaced by a backup/restore
    (new inode) is observed on the next request instead of pinning the old
    file. Any failure to open or read the database raises
    :class:`VoiceAuthUnavailable`, so callers fail closed with ``503``.
    """

    def __init__(self, db_path: str | Path, *, busy_timeout_ms: int = 2000) -> None:
        self.db_path = db_path
        self.busy_timeout_ms = busy_timeout_ms

    def resolve(self, token: str) -> DeviceIdentity | None:
        # ``as_uri()`` percent-encodes spaces, ``?``, and ``#`` so a path is never
        # mistaken for URI query or fragment syntax.
        uri = f"{Path(self.db_path).expanduser().resolve().as_uri()}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True)
        except (sqlite3.Error, OSError) as exc:
            raise VoiceAuthUnavailable("device database unavailable") from exc
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute(f"PRAGMA busy_timeout={int(self.busy_timeout_ms)}")
            return resolve_device(conn, token)
        except (sqlite3.Error, OSError) as exc:
            raise VoiceAuthUnavailable("device database unavailable") from exc
        finally:
            conn.close()

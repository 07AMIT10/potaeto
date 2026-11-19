"""Resolve device bearer tokens for core and the voice worker.

Core holds one shared SQLite connection; the voice worker owns no connection
and instead opens a fresh read-only handle per request. Both paths agree on the
same one-row lookup, so a token that works on one service works on the other
and a revoked device stops working on both.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from app.auth.tokens import hash_token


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
    """
    row = conn.execute(
        "SELECT id, user_id, revoked_at FROM devices WHERE token_hash = ?",
        (hash_token(token),),
    ).fetchone()
    if row is None or row[2] is not None:
        return None
    return DeviceIdentity(user_id=row[1], device_id=row[0])


class SharedConnectionLookup:
    """Resolve tokens against the core's long-lived shared connection."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def resolve(self, token: str) -> DeviceIdentity | None:
        return resolve_device(self.conn, token)

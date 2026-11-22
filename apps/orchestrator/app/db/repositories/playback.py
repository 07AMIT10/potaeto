"""Playback state and the agent/manual command queue."""

from __future__ import annotations

import sqlite3
from typing import Any

from app.db.repositories.base import BaseRepo, dump_json, new_id


def _offset(seconds: int) -> str:
    if seconds >= 0:
        return f"+{int(seconds)} seconds"
    return f"-{abs(int(seconds))} seconds"


class PlaybackRepo(BaseRepo):
    table = "playback_state"

    def upsert_state(
        self,
        user_id: str,
        *,
        work_id: str | None = None,
        chapter_id: str | None = None,
        asset_id: str | None = None,
        position_seconds: float = 0,
        status: str = "idle",
        volume: float = 1.0,
        rate: float = 1.0,
        device_id: str | None = None,
    ) -> sqlite3.Row:
        with self.write_transaction():
            existing = self.conn.execute(
                "SELECT user_id FROM playback_state WHERE user_id = ?", (user_id,)
            ).fetchone()
            if existing is None:
                self.conn.execute(
                    "INSERT INTO playback_state (user_id, work_id, chapter_id, asset_id, "
                    "position_seconds, status, volume, rate, device_id, heartbeat_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))",
                    (
                        user_id,
                        work_id,
                        chapter_id,
                        asset_id,
                        max(0.0, float(position_seconds)),
                        status,
                        volume,
                        rate,
                        device_id,
                    ),
                )
            else:
                self.conn.execute(
                    "UPDATE playback_state SET work_id = ?, chapter_id = ?, asset_id = ?, "
                    "position_seconds = ?, status = ?, volume = ?, rate = ?, device_id = ?, "
                    "heartbeat_at = datetime('now'), updated_at = datetime('now') "
                    "WHERE user_id = ?",
                    (
                        work_id,
                        chapter_id,
                        asset_id,
                        max(0.0, float(position_seconds)),
                        status,
                        volume,
                        rate,
                        device_id,
                        user_id,
                    ),
                )
            return self.get_state(user_id)  # type: ignore[return-value]

    def get_state(self, user_id: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM playback_state WHERE user_id = ?", (user_id,))

    def enqueue_command(
        self,
        user_id: str,
        action: str,
        *,
        work_id: str | None = None,
        chapter_id: str | None = None,
        asset_id: str | None = None,
        position_seconds: float | None = None,
        chapter_delta: int | None = None,
        rate: float | None = None,
        target_device_id: str | None = None,
        issued_by: str = "agent",
        ttl_seconds: int = 60,
    ) -> str:
        command_id = new_id("pc")
        with self.write_transaction():
            self.conn.execute(
                "INSERT INTO playback_commands (id, user_id, action, work_id, chapter_id, "
                "asset_id, position_seconds, chapter_delta, rate, target_device_id, "
                "issued_by, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now', ?))",
                (
                    command_id,
                    user_id,
                    action,
                    work_id,
                    chapter_id,
                    asset_id,
                    position_seconds,
                    chapter_delta,
                    rate,
                    target_device_id,
                    issued_by,
                    _offset(ttl_seconds),
                ),
            )
        return command_id

    def pending_commands(
        self, user_id: str, *, after_id: str | None = None
    ) -> list[sqlite3.Row]:
        if after_id is None:
            return self._all(
                "SELECT * FROM playback_commands WHERE user_id = ? AND status = 'pending' "
                "AND expires_at > datetime('now') ORDER BY created_at, rowid",
                (user_id,),
            )
        # `created_at` has one-second precision, and ULIDs generated in the
        # same millisecond do not preserve insert order. `rowid` is the actual
        # insertion order, so `(created_at, rowid)` is the stable cursor.
        return self._all(
            "SELECT * FROM playback_commands WHERE user_id = ? AND status = 'pending' "
            "AND expires_at > datetime('now') AND ("
            "created_at > COALESCE((SELECT created_at FROM playback_commands "
            "WHERE id = ? AND user_id = ?), '') "
            "OR (created_at = COALESCE((SELECT created_at FROM playback_commands "
            "WHERE id = ? AND user_id = ?), '') "
            "AND rowid > COALESCE((SELECT rowid FROM playback_commands "
            "WHERE id = ? AND user_id = ?), 0))) "
            "ORDER BY created_at, rowid",
            (user_id, after_id, user_id, after_id, user_id, after_id, user_id),
        )

    def get_command(self, command_id: str) -> sqlite3.Row | None:
        return self._one(
            "SELECT * FROM playback_commands WHERE id = ?", (command_id,)
        )

    def ack_command(
        self, command_id: str, status: str, *, result: dict[str, Any] | None = None
    ) -> bool:
        with self.write_transaction():
            cursor = self.conn.execute(
                "UPDATE playback_commands SET status = ?, result_json = ?, "
                "updated_at = datetime('now') WHERE id = ? AND status = 'pending'",
                (status, dump_json(result or {}), command_id),
            )
            return cursor.rowcount > 0

    def expire_commands(self) -> int:
        with self.write_transaction():
            cursor = self.conn.execute(
                "UPDATE playback_commands SET status = 'expired', updated_at = datetime('now') "
                "WHERE status = 'pending' AND expires_at <= datetime('now')"
            )
            return int(cursor.rowcount)

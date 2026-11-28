"""Append-only audit trace for listening-progress writes.

Tracing is best-effort by contract: callers wrap :meth:`ProgressTraceRepo.record`
so a broken/absent trace table can never fail a progress write.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from typing import Any

from app.db.repositories.base import BaseRepo, dump_json, new_id


def utc_stamp() -> str:
    """UTC ISO timestamp with millisecond precision (browser ``toISOString``)."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


class ProgressTraceRepo(BaseRepo):
    table = "listening_progress_events"

    def record(
        self,
        user_id: str,
        asset_id: str,
        *,
        source: str,
        work_id: str | None = None,
        chapter_id: str | None = None,
        device_id: str | None = None,
        endpoint: str = "",
        old_position_seconds: float | None = None,
        new_position_seconds: float | None = None,
        old_status: str | None = None,
        new_status: str | None = None,
        old_client_updated_at: str | None = None,
        new_client_updated_at: str | None = None,
        applied: bool = True,
        reason: str = "ok",
        raw_json: dict[str, Any] | None = None,
    ) -> str:
        """Append one event and return its id.

        A nested call joins an existing write transaction, so the trace commits
        atomically with the progress write it describes.
        """
        event_id = new_id("lpe")
        with self.write_transaction():
            self.conn.execute(
                "INSERT INTO listening_progress_events (id, user_id, work_id, "
                "asset_id, chapter_id, source, device_id, endpoint, "
                "old_position_seconds, new_position_seconds, old_status, new_status, "
                "old_client_updated_at, new_client_updated_at, applied, reason, "
                "raw_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    event_id,
                    user_id,
                    work_id,
                    asset_id,
                    chapter_id,
                    source,
                    device_id,
                    endpoint,
                    old_position_seconds,
                    new_position_seconds,
                    old_status,
                    new_status,
                    old_client_updated_at,
                    new_client_updated_at,
                    1 if applied else 0,
                    reason,
                    dump_json(raw_json or {}),
                    utc_stamp(),
                ),
            )
        return event_id

    def list_for_asset(
        self, user_id: str, asset_id: str, limit: int = 100
    ) -> list[sqlite3.Row]:
        """Return this user's events for one asset, newest first (cap 500)."""
        return self._all(
            "SELECT * FROM listening_progress_events "
            "WHERE user_id = ? AND asset_id = ? "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (user_id, asset_id, max(1, min(int(limit), 500))),
        )

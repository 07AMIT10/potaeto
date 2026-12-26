"""Per-user listening progress and bookmarks."""

from __future__ import annotations

import sqlite3

from app.db.repositories.base import BaseRepo, new_id
from app.modules.library.repo_progress_trace import ProgressTraceRepo

_FINISH_TOLERANCE_SECONDS = 15.0


def _finished_flag(
    position_seconds: float, duration_seconds: float, explicit: bool | None
) -> int:
    if explicit is not None:
        return int(bool(explicit))
    if duration_seconds > 0 and position_seconds >= duration_seconds - _FINISH_TOLERANCE_SECONDS:
        return 1
    return 0


class ProgressRepo(BaseRepo):
    table = "listening_progress"

    def _trace_write(
        self,
        *,
        user_id: str,
        work_id: str,
        asset_id: str,
        chapter_id: str | None,
        source: str,
        device_id: str | None,
        endpoint: str,
        old_row: sqlite3.Row | None,
        new_position: float | None,
        new_status: str | None,
        new_client_updated_at: str | None,
        applied: bool,
        reason: str,
    ) -> None:
        """Append an audit event inside the caller's write transaction.

        Best-effort by contract: a trace failure must never fail the progress
        write or change the row returned to the caller.
        """
        try:  # noqa: S110 - tracing must never fail a progress write
            ProgressTraceRepo(self.conn).record(
                user_id,
                asset_id,
                source=source,
                work_id=work_id,
                chapter_id=chapter_id,
                device_id=device_id,
                endpoint=endpoint,
                old_position_seconds=(
                    float(old_row["position_seconds"]) if old_row is not None else None
                ),
                new_position_seconds=new_position,
                # listening_progress has no status column: an old status is
                # genuinely unknown rather than inferable from the row.
                old_status=None,
                new_status=new_status,
                old_client_updated_at=(
                    old_row["client_updated_at"] if old_row is not None else None
                ),
                new_client_updated_at=new_client_updated_at,
                applied=applied,
                reason=reason,
                raw_json={
                    "source": source,
                    "reason": reason,
                    "requested_position_seconds": new_position,
                    "requested_client_updated_at": new_client_updated_at,
                },
            )
        except Exception:  # noqa: BLE001 - best-effort by contract
            pass  # Auditing is invisible to callers.

    def upsert(
        self,
        user_id: str,
        work_id: str,
        asset_id: str,
        position_seconds: float,
        *,
        duration_seconds: float = 0,
        chapter_id: str | None = None,
        finished: bool | None = None,
        device_id: str | None = None,
        client_updated_at: str | None = None,
        source: str = "unknown",
        status: str | None = None,
        endpoint: str = "",
    ) -> sqlite3.Row:
        position = max(0.0, float(position_seconds))
        duration = max(0.0, float(duration_seconds))
        with self.write_transaction():
            existing = self.conn.execute(
                "SELECT * FROM listening_progress WHERE user_id = ? AND asset_id = ?",
                (user_id, asset_id),
            ).fetchone()
            # COALESCEd chapter/device below means a write that omits them keeps
            # the stored values; the trace records the effective ones.
            effective_chapter = (
                chapter_id if chapter_id is not None else (
                    existing["chapter_id"] if existing is not None else None
                )
            )
            effective_device = (
                device_id if device_id is not None else (
                    existing["device_id"] if existing is not None else None
                )
            )
            if (
                existing is not None
                and client_updated_at
                and existing["client_updated_at"]
                and client_updated_at < existing["client_updated_at"]
            ):
                self._trace_write(
                    user_id=user_id,
                    work_id=work_id,
                    asset_id=asset_id,
                    chapter_id=effective_chapter,
                    source=source,
                    device_id=effective_device,
                    endpoint=endpoint,
                    old_row=existing,
                    new_position=position,
                    new_status=status,
                    new_client_updated_at=client_updated_at,
                    applied=False,
                    reason="stale_client_time",
                )
                return existing
            finished_value = _finished_flag(position, duration, finished)
            if existing is not None:
                # `chapter_id` is COALESCEd: a write that does not know the
                # chapter (the native background reporter for books whose
                # chapters live inside one asset) must never clear the chapter
                # a foreground write already stored.
                self.conn.execute(
                    "UPDATE listening_progress SET work_id = ?, "
                    "chapter_id = COALESCE(?, chapter_id), "
                    "position_seconds = ?, duration_seconds = ?, finished = ?, device_id = ?, "
                    "client_updated_at = ?, updated_at = datetime('now') "
                    "WHERE user_id = ? AND asset_id = ?",
                    (
                        work_id,
                        chapter_id,
                        position,
                        duration,
                        finished_value,
                        device_id,
                        client_updated_at,
                        user_id,
                        asset_id,
                    ),
                )
            else:
                self.conn.execute(
                    "INSERT INTO listening_progress (id, user_id, work_id, chapter_id, "
                    "asset_id, position_seconds, duration_seconds, finished, device_id, "
                    "client_updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        new_id("lp"),
                        user_id,
                        work_id,
                        chapter_id,
                        asset_id,
                        position,
                        duration,
                        finished_value,
                        device_id,
                        client_updated_at,
                    ),
                )
            self._trace_write(
                user_id=user_id,
                work_id=work_id,
                asset_id=asset_id,
                chapter_id=effective_chapter,
                source=source,
                device_id=effective_device,
                endpoint=endpoint,
                old_row=existing,
                new_position=position,
                new_status=status,
                new_client_updated_at=client_updated_at,
                applied=True,
                reason="ok",
            )
            return self.get(user_id, asset_id)  # type: ignore[return-value]

    def get(self, user_id: str, asset_id: str) -> sqlite3.Row | None:
        return self._one(
            "SELECT * FROM listening_progress WHERE user_id = ? AND asset_id = ?",
            (user_id, asset_id),
        )

    def latest_for_work(self, user_id: str, work_id: str) -> sqlite3.Row | None:
        return self._one(
            "SELECT * FROM listening_progress WHERE user_id = ? AND work_id = ? "
            "ORDER BY updated_at DESC LIMIT 1",
            (user_id, work_id),
        )

    def recent(self, user_id: str, *, limit: int = 20) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM listening_progress WHERE user_id = ? "
            "ORDER BY updated_at DESC LIMIT ?",
            (user_id, limit),
        )

    def delete(self, user_id: str, asset_id: str) -> None:
        with self.write_transaction():
            self.conn.execute(
                "DELETE FROM listening_progress WHERE user_id = ? AND asset_id = ?",
                (user_id, asset_id),
            )


class BookmarkRepo(BaseRepo):
    table = "bookmarks"

    def create(
        self,
        user_id: str,
        work_id: str,
        position_seconds: float,
        *,
        label: str | None = None,
        note: str | None = None,
        chapter_id: str | None = None,
        asset_id: str | None = None,
    ) -> str:
        bookmark_id = new_id("bm")
        with self.write_transaction():
            self.conn.execute(
                "INSERT INTO bookmarks (id, user_id, work_id, chapter_id, asset_id, "
                "position_seconds, label, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    bookmark_id,
                    user_id,
                    work_id,
                    chapter_id,
                    asset_id,
                    max(0.0, float(position_seconds)),
                    label,
                    note,
                ),
            )
        return bookmark_id

    def list_for_work(self, user_id: str, work_id: str) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM bookmarks WHERE user_id = ? AND work_id = ? AND deleted = 0 "
            "ORDER BY position_seconds, id",
            (user_id, work_id),
        )

    def delete(self, bookmark_id: str, user_id: str) -> None:
        with self.write_transaction():
            self.conn.execute(
                "UPDATE bookmarks SET deleted = 1, updated_at = datetime('now') "
                "WHERE id = ? AND user_id = ?",
                (bookmark_id, user_id),
            )

"""Player state, resume resolution, and the agent/manual command queue.

The playback contract has two halves:

* ``playback_state`` is the one-heartbeat-per-user snapshot the client writes.
  A heartbeat older than :data:`ACTIVE_HEARTBEAT_SECONDS` means no device is
  connected, so a transport tool must say so instead of pretending a command
  was heard.
* ``playback_commands`` is a short-lived (60 s) queue. The service resolves
  concrete work/chapter/asset targets before enqueueing exactly one row, so the
  client never has to guess what "my book" meant.

All ids are resolved through the user's works; foreign ids raise ``LookupError``
(the API maps that to 404) rather than leaking another user's row.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from typing import Any

from app.db.repositories.base import fetch_one
from app.modules.library.repo import (
    AssetRepo,
    ChapterRepo,
    RecordingRepo,
    WorkRepo,
)
from app.modules.library.repo_listening import ProgressRepo
from app.modules.library.repo_playback import PlaybackRepo
from app.modules.library.repo_progress_trace import ProgressTraceRepo

#: A client that has not written a heartbeat for this long is treated as gone.
ACTIVE_HEARTBEAT_SECONDS = 90.0

#: Commands are only useful to a client that is already polling.
COMMAND_TTL_SECONDS = 60

PLAYBACK_ACTIONS = frozenset(
    {
        "play",
        "pause",
        "resume",
        "seek",
        "next_chapter",
        "prev_chapter",
        "set_speed",
    }
)

ACK_STATUSES = frozenset({"applied", "failed"})


class PlaybackError(RuntimeError):
    """Base class for expected playback failures."""


class NoActivePlayerError(PlaybackError):
    """No client heartbeat is recent enough to accept transport commands."""


def _work_summary(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "title": row["title"],
        "author": row["author"],
        "total_seconds": row["total_seconds"],
        "chapter_count": row["chapter_count"],
        "source": row["source"],
    }


def _chapter_summary(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "id": row["id"],
        "chapter_no": row["chapter_no"],
        "title": row["title"],
        "start_seconds": row["start_seconds"],
        "end_seconds": row["end_seconds"],
        "duration_seconds": row["duration_seconds"],
    }


def _asset_summary(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "id": row["id"],
        "duration_seconds": row["duration_seconds"],
        "mime_type": row["mime_type"],
        "status": row["status"],
    }


def _utc_stamp() -> str:
    """Match the browser's ``toISOString`` shape (millisecond precision)."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


class PlaybackService:
    """Resolve playback targets and maintain one heartbeat/command queue."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.playback = PlaybackRepo(conn)
        self.progress_repo = ProgressRepo(conn)
        self.works = WorkRepo(conn)
        self.recordings = RecordingRepo(conn)
        self.chapters = ChapterRepo(conn)
        self.assets = AssetRepo(conn)

    # -- ownership ------------------------------------------------------

    def _work_for_user(self, user_id: str, work_id: str) -> sqlite3.Row | None:
        return self.works.get(work_id, user_id=user_id)

    def _chapter_for_user(self, user_id: str, chapter_id: str) -> sqlite3.Row | None:
        return fetch_one(
            self.conn,
            """
            SELECT c.*, r.work_id AS work_id, r.id AS recording_id
              FROM chapters c
              JOIN recordings r ON r.id = c.recording_id
              JOIN works w ON w.id = r.work_id
             WHERE c.id = ? AND w.user_id = ? AND w.deleted = 0
                   AND r.deleted = 0
            """,
            (chapter_id, user_id),
        )

    def _asset_for_user(self, user_id: str, asset_id: str) -> sqlite3.Row | None:
        return fetch_one(
            self.conn,
            """
            SELECT a.*, r.work_id AS work_id, r.id AS recording_id
              FROM assets a
              JOIN recordings r ON r.id = a.recording_id
              JOIN works w ON w.id = r.work_id
             WHERE a.id = ? AND w.user_id = ? AND w.deleted = 0
                   AND r.deleted = 0
            """,
            (asset_id, user_id),
        )

    # -- heartbeat ------------------------------------------------------

    def _heartbeat_age(self, user_id: str) -> float | None:
        row = fetch_one(
            self.conn,
            """
            SELECT heartbeat_at,
                   CASE
                     WHEN heartbeat_at IS NULL THEN NULL
                     ELSE MAX(0.0, (julianday('now') - julianday(heartbeat_at)) * 86400.0)
                   END AS age_seconds
              FROM playback_state
             WHERE user_id = ?
            """,
            (user_id,),
        )
        if row is None or row["heartbeat_at"] is None:
            return None
        return float(row["age_seconds"] or 0.0)

    def active(self, user_id: str) -> bool:
        """``True`` when a client wrote a heartbeat within the last 90 s."""
        age = self._heartbeat_age(user_id)
        return age is not None and age < ACTIVE_HEARTBEAT_SECONDS

    # -- state ----------------------------------------------------------

    def _state_payload(self, user_id: str, row: sqlite3.Row) -> dict[str, Any]:
        work = (
            self._work_for_user(user_id, str(row["work_id"]))
            if row["work_id"]
            else None
        )
        chapter = (
            self._chapter_for_user(user_id, str(row["chapter_id"]))
            if row["chapter_id"]
            else None
        )
        asset = (
            self._asset_for_user(user_id, str(row["asset_id"]))
            if row["asset_id"]
            else None
        )
        age = self._heartbeat_age(user_id)
        return {
            "active": age is not None and age < ACTIVE_HEARTBEAT_SECONDS,
            "heartbeat_at": row["heartbeat_at"],
            "heartbeat_age_seconds": age,
            "work": _work_summary(work) if work is not None else None,
            "chapter": _chapter_summary(chapter),
            "asset": _asset_summary(asset),
            "position_seconds": row["position_seconds"],
            "status": row["status"],
            "rate": row["rate"],
            "volume": row["volume"],
            "device_id": row["device_id"],
            "updated_at": row["updated_at"],
        }

    def state(self, user_id: str) -> dict[str, Any]:
        """Return the current client state, including heartbeat freshness."""
        row = self.playback.get_state(user_id)
        if row is None:
            return {
                "active": False,
                "heartbeat_at": None,
                "heartbeat_age_seconds": None,
                "work": None,
                "chapter": None,
                "asset": None,
                "position_seconds": 0.0,
                "status": "idle",
                "rate": 1.0,
                "volume": 1.0,
                "device_id": None,
                "updated_at": None,
            }
        return self._state_payload(user_id, row)

    # -- target resolution ---------------------------------------------

    def _recording_for_work(self, work_id: str) -> sqlite3.Row:
        recordings = self.recordings.list_for_work(work_id)
        if not recordings:
            raise LookupError("recording_not_found")
        return recordings[0]

    def _asset_maps(
        self, recording_id: str
    ) -> tuple[sqlite3.Row | None, dict[str, sqlite3.Row]]:
        """Return the recording-level (single-file) asset and chapter assets.

        A recording-level asset means the book is one file; its chapters keep
        ``asset_id: null`` and share that file. A chapter-per-file book has one
        ready asset per chapter instead.
        """
        single: sqlite3.Row | None = None
        by_chapter: dict[str, sqlite3.Row] = {}
        for asset in self.assets.list_for_recording(recording_id):
            if str(asset["status"]) != "ready":
                continue
            chapter_id = asset["chapter_id"]
            if chapter_id is None:
                if single is None:
                    single = asset
            else:
                by_chapter.setdefault(str(chapter_id), asset)
        return single, by_chapter

    @staticmethod
    def _chapter_at(
        chapters: list[sqlite3.Row], position_seconds: float
    ) -> sqlite3.Row | None:
        if not chapters:
            return None
        current = chapters[0]
        for chapter in chapters:
            if float(chapter["start_seconds"]) <= position_seconds:
                current = chapter
            else:
                break
        return current

    def _resolve_play_target(
        self,
        user_id: str,
        *,
        work_id: str | None,
        chapter_id: str | None,
        asset_id: str | None,
        position_seconds: float | None,
        resume: bool,
        recall_seconds: float,
    ) -> dict[str, Any]:
        """Resolve explicit ids, or the latest in-progress book, to one target."""
        latest_progress = None
        work: sqlite3.Row | None = None

        if work_id:
            work = self._work_for_user(user_id, work_id)
            if work is None:
                raise LookupError("work_not_found")
        else:
            rows = self.progress_repo.recent(user_id, limit=1)
            latest_progress = rows[0] if rows else None
            if latest_progress is not None:
                work = self._work_for_user(user_id, str(latest_progress["work_id"]))
            if work is None:
                current = self.playback.get_state(user_id)
                if current is not None and current["work_id"]:
                    work = self._work_for_user(user_id, str(current["work_id"]))
            if work is None:
                raise LookupError("no_target")

        recording = self._recording_for_work(str(work["id"]))
        chapters = self.chapters.list_for_recording(str(recording["id"]))
        single_asset, chapter_assets = self._asset_maps(str(recording["id"]))

        if latest_progress is None:
            latest_progress = self.progress_repo.latest_for_work(
                user_id, str(work["id"])
            )

        chapter: sqlite3.Row | None = None
        if chapter_id:
            chapter = self._chapter_for_user(user_id, chapter_id)
            if (
                chapter is None
                or str(chapter["recording_id"]) != str(recording["id"])
            ):
                raise LookupError("chapter_not_found")
        elif latest_progress is not None and latest_progress["chapter_id"]:
            chapter = next(
                (
                    row
                    for row in chapters
                    if str(row["id"]) == str(latest_progress["chapter_id"])
                ),
                None,
            )
        if chapter is None and latest_progress is not None and latest_progress["asset_id"]:
            progress_asset = self._asset_for_user(
                user_id, str(latest_progress["asset_id"])
            )
            if progress_asset is not None and progress_asset["chapter_id"]:
                chapter = next(
                    (
                        row
                        for row in chapters
                        if str(row["id"]) == str(progress_asset["chapter_id"])
                    ),
                    None,
                )
        if chapter is None and chapters:
            chapter = chapters[0]

        asset: sqlite3.Row | None = None
        if asset_id:
            asset = self._asset_for_user(user_id, asset_id)
            if asset is None or str(asset["work_id"]) != str(work["id"]):
                raise LookupError("asset_not_found")
            if asset["chapter_id"]:
                # An explicit asset is authoritative: play the chapter it owns.
                chapter = next(
                    (
                        row
                        for row in chapters
                        if str(row["id"]) == str(asset["chapter_id"])
                    ),
                    chapter,
                )
        if asset is None and chapter is not None:
            asset = chapter_assets.get(str(chapter["id"]))
        if asset is None and latest_progress is not None and latest_progress["asset_id"]:
            candidate = self._asset_for_user(
                user_id, str(latest_progress["asset_id"])
            )
            if candidate is not None and str(candidate["work_id"]) == str(work["id"]):
                asset = candidate
        if asset is None:
            asset = single_asset
        if asset is None:
            raise LookupError("asset_not_found")

        single_file = single_asset is not None and (
            single_asset["id"] == asset["id"] or chapter_assets == {}
        )
        chapter_floor = (
            float(chapter["start_seconds"])
            if chapter is not None and single_file
            else 0.0
        )

        if position_seconds is not None:
            position = max(0.0, float(position_seconds))
        elif (
            resume
            and latest_progress is not None
            and str(latest_progress["asset_id"]) == str(asset["id"])
            and (
                chapter_id is None
                or (
                    chapter is not None
                    and str(latest_progress["chapter_id"] or "")
                    == str(chapter["id"])
                )
            )
        ):
            position = max(0.0, float(latest_progress["position_seconds"]))
        else:
            position = chapter_floor

        recall = max(0.0, float(recall_seconds or 0.0))
        if recall:
            position = max(chapter_floor, position - recall)

        return {
            "work": work,
            "recording": recording,
            "chapters": chapters,
            "chapter": chapter,
            "asset": asset,
            "position_seconds": position,
            "single_file": single_file,
        }

    def _current_target(self, user_id: str) -> dict[str, Any]:
        """Resolve the state row (or latest progress) for non-play transport."""
        row = self.playback.get_state(user_id)
        work_id = str(row["work_id"]) if row and row["work_id"] else None
        chapter_id = str(row["chapter_id"]) if row and row["chapter_id"] else None
        asset_id = str(row["asset_id"]) if row and row["asset_id"] else None
        position = float(row["position_seconds"]) if row else None

        if work_id and self._work_for_user(user_id, work_id) is not None:
            target = self._resolve_play_target(
                user_id,
                work_id=work_id,
                chapter_id=chapter_id,
                asset_id=asset_id,
                position_seconds=position,
                resume=False,
                recall_seconds=0.0,
            )
            return target

        latest = self.progress_repo.recent(user_id, limit=1)
        if not latest:
            raise LookupError("no_target")
        progress_row = latest[0]
        target = self._resolve_play_target(
            user_id,
            work_id=str(progress_row["work_id"]),
            chapter_id=progress_row["chapter_id"],
            asset_id=progress_row["asset_id"],
            position_seconds=float(progress_row["position_seconds"]),
            resume=False,
            recall_seconds=0.0,
        )
        return target

    def _adjacent_target(self, user_id: str, delta: int) -> dict[str, Any]:
        current = self._current_target(user_id)
        chapters: list[sqlite3.Row] = current["chapters"]
        chapter = current["chapter"]
        if not chapters or chapter is None:
            raise LookupError("chapter_not_found")
        index = next(
            (
                position
                for position, row in enumerate(chapters)
                if str(row["id"]) == str(chapter["id"])
            ),
            -1,
        )
        if index < 0:
            raise LookupError("chapter_not_found")
        target_index = index + delta
        if target_index < 0 or target_index >= len(chapters):
            raise LookupError("chapter_not_found")

        target_chapter = chapters[target_index]
        single_asset, chapter_assets = self._asset_maps(
            str(current["recording"]["id"])
        )
        target_asset = chapter_assets.get(str(target_chapter["id"])) or single_asset
        if target_asset is None:
            raise LookupError("asset_not_found")
        position = (
            float(target_chapter["start_seconds"])
            if single_asset is not None
            else 0.0
        )
        return {
            **current,
            "chapter": target_chapter,
            "asset": target_asset,
            "position_seconds": position,
            "single_file": single_asset is not None,
        }

    # -- state write ----------------------------------------------------

    def _trace_zero_guard(
        self,
        user_id: str,
        *,
        work_id: str | None,
        asset_id: str,
        chapter_id: str | None,
        status: str,
        device_id: str | None,
        reason: str = "idle_zero_guard",
    ) -> None:
        """Record that a 0 s player state deliberately skipped the mirror.

        A restored/stale player can report ``0 s`` with ``idle`` *or*
        ``paused``; either would erase a real listening position. Best-effort:
        a trace failure must never fail the player request.
        """
        try:
            old = self.progress_repo.get(user_id, asset_id)
            ProgressTraceRepo(self.conn).record(
                user_id,
                asset_id,
                source="player_state",
                work_id=work_id,
                chapter_id=chapter_id,
                device_id=device_id,
                endpoint="/v1/library/player",
                old_position_seconds=(
                    float(old["position_seconds"]) if old is not None else None
                ),
                new_position_seconds=0.0,
                old_status=None,
                new_status=status,
                old_client_updated_at=(
                    old["client_updated_at"] if old is not None else None
                ),
                new_client_updated_at=None,
                applied=False,
                reason=reason,
                raw_json={"source": "player_state", "reason": reason},
            )
        except Exception:  # noqa: BLE001, S110 - best-effort by contract
            pass  # Auditing is invisible to callers.

    def put_state(
        self,
        user_id: str,
        *,
        work_id: str | None = None,
        chapter_id: str | None = None,
        asset_id: str | None = None,
        position_seconds: float | None = None,
        status: str | None = None,
        rate: float | None = None,
        volume: float | None = None,
        device_id: str | None = None,
    ) -> dict[str, Any]:
        """Upsert the heartbeat/state and mirror the position into progress.

        Omitted fields preserve the stored value. In particular a heartbeat
        from a surface with no loaded book (the chat screen) must not reset the
        position of a native player that is still running. `heartbeat()` is the
        explicit version of that no-op-state case.
        """
        if status is not None and status not in {"idle", "playing", "paused"}:
            raise ValueError("invalid_status")

        existing = self.playback.get_state(user_id)
        work_changed = (
            work_id is not None
            and existing is not None
            and str(existing["work_id"] or "") != work_id
        )
        resolved_work = work_id or (existing["work_id"] if existing else None)
        resolved_chapter = chapter_id or (
            None if work_changed else (existing["chapter_id"] if existing else None)
        )
        resolved_asset = asset_id or (
            None if work_changed else (existing["asset_id"] if existing else None)
        )
        resolved_position = (
            float(position_seconds)
            if position_seconds is not None
            else (
                0.0
                if work_changed
                else float(existing["position_seconds"] if existing else 0.0)
            )
        )
        resolved_status = status or (existing["status"] if existing else "idle")
        resolved_rate = (
            float(rate)
            if rate is not None
            else float(existing["rate"] if existing else 1.0)
        )
        resolved_volume = (
            float(volume)
            if volume is not None
            else float(existing["volume"] if existing else 1.0)
        )
        resolved_device = (
            device_id
            if device_id is not None
            else (existing["device_id"] if existing else None)
        )

        work = (
            self._work_for_user(user_id, str(resolved_work))
            if resolved_work
            else None
        )
        if resolved_work and work is None:
            raise LookupError("work_not_found")

        chapter = (
            self._chapter_for_user(user_id, str(resolved_chapter))
            if resolved_chapter
            else None
        )
        if resolved_chapter and chapter is None:
            raise LookupError("chapter_not_found")

        asset = (
            self._asset_for_user(user_id, str(resolved_asset))
            if resolved_asset
            else None
        )
        if resolved_asset and asset is None:
            raise LookupError("asset_not_found")

        # Fill the missing half of an asset/chapter pair, then derive the work.
        if asset is not None:
            if work is not None and str(asset["work_id"]) != str(work["id"]):
                raise ValueError("asset_work_mismatch")
            if chapter is not None and asset["chapter_id"] and str(
                asset["chapter_id"]
            ) != str(chapter["id"]):
                raise ValueError("asset_chapter_mismatch")
            if chapter is None and asset["chapter_id"]:
                chapter = self._chapter_for_user(
                    user_id, str(asset["chapter_id"])
                )
            if chapter is None:
                chapter = self._chapter_at(
                    self.chapters.list_for_recording(str(asset["recording_id"])),
                    max(0.0, resolved_position),
                )
        elif chapter is not None:
            if work is not None and str(chapter["work_id"]) != str(work["id"]):
                raise ValueError("chapter_work_mismatch")
            single_asset, chapter_assets = self._asset_maps(
                str(chapter["recording_id"])
            )
            asset = chapter_assets.get(str(chapter["id"])) or single_asset

        if work is None and chapter is not None:
            work = self._work_for_user(user_id, str(chapter["work_id"]))
        if work is None and asset is not None:
            work = self._work_for_user(user_id, str(asset["work_id"]))
        if work is None and resolved_work:
            raise LookupError("work_not_found")

        resolved_work_id = str(work["id"]) if work is not None else None
        resolved_chapter_id = str(chapter["id"]) if chapter is not None else None
        resolved_asset_id = str(asset["id"]) if asset is not None else None

        existing_progress = None
        existing_position = 0.0
        if work is not None and asset is not None:
            existing_progress = self.progress_repo.get(user_id, str(asset["id"]))
            existing_position = (
                float(existing_progress["position_seconds"] or 0)
                if existing_progress is not None
                else 0.0
            )

        # A restored/stale player can report 0 s with `idle` OR `paused`.
        # Any zero write that would erase a positive position is refused; an
        # explicit reset goes through DELETE /progress/{asset}. The guard must
        # also hold in `playback_state`: the player UI resumes from that row,
        # so writing 0 there makes a real 3 h position look lost even though
        # `listening_progress` is intact.
        zero_guard = (
            work is not None
            and asset is not None
            and resolved_position <= 0
            and existing_position > 0
        )
        state_position = existing_position if zero_guard else resolved_position

        self.playback.upsert_state(
            user_id,
            work_id=resolved_work_id,
            chapter_id=resolved_chapter_id,
            asset_id=resolved_asset_id,
            position_seconds=max(0.0, state_position),
            status=resolved_status,
            volume=min(1.0, max(0.0, resolved_volume)),
            rate=min(3.0, max(0.5, resolved_rate)),
            device_id=resolved_device,
        )

        if work is not None and asset is not None:
            if zero_guard:
                reason = (
                    "idle_zero_guard"
                    if resolved_status == "idle"
                    else "zero_position_guard"
                )
                self._trace_zero_guard(
                    user_id,
                    work_id=str(work["id"]),
                    asset_id=str(asset["id"]),
                    chapter_id=resolved_chapter_id,
                    status=resolved_status,
                    device_id=resolved_device,
                    reason=reason,
                )
            else:
                self.progress_repo.upsert(
                    user_id,
                    str(work["id"]),
                    str(asset["id"]),
                    max(0.0, resolved_position),
                    duration_seconds=float(asset["duration_seconds"] or 0.0),
                    chapter_id=resolved_chapter_id,
                    device_id=resolved_device,
                    client_updated_at=_utc_stamp(),
                    source="player_state",
                    status=resolved_status,
                    endpoint="/v1/library/player",
                )

        stored = self.playback.get_state(user_id)
        assert stored is not None
        return self._state_payload(user_id, stored)

    def heartbeat(
        self, user_id: str, *, device_id: str | None = None
    ) -> dict[str, Any]:
        """Refresh the heartbeat without changing playback state or progress.

        A surface that has no loaded book (for example the chat page) keeps the
        player reachable for agent commands without rewinding a native player.
        """
        existing = self.playback.get_state(user_id)
        if existing is None:
            return self.put_state(user_id, device_id=device_id)
        self.playback.upsert_state(
            user_id,
            work_id=existing["work_id"],
            chapter_id=existing["chapter_id"],
            asset_id=existing["asset_id"],
            position_seconds=existing["position_seconds"],
            status=existing["status"],
            volume=existing["volume"],
            rate=existing["rate"],
            device_id=device_id if device_id is not None else existing["device_id"],
        )
        stored = self.playback.get_state(user_id)
        assert stored is not None
        return self._state_payload(user_id, stored)

    # -- commands -------------------------------------------------------

    def enqueue(
        self,
        action: str,
        user_id: str,
        *,
        work_id: str | None = None,
        chapter_id: str | None = None,
        asset_id: str | None = None,
        position_seconds: float | None = None,
        rate: float | None = None,
        resume: bool = True,
        recall_seconds: float = 0.0,
        issued_by: str = "agent",
    ) -> dict[str, Any]:
        """Resolve a target and enqueue exactly one command row."""
        if action not in PLAYBACK_ACTIONS:
            raise ValueError("unknown_action")
        if not self.active(user_id):
            raise NoActivePlayerError("no_active_player")
        if action == "seek" and position_seconds is None:
            raise ValueError("position_required")
        if action == "set_speed":
            if rate is None:
                raise ValueError("rate_required")
            if not 0.5 <= float(rate) <= 3.0:
                raise ValueError("rate_out_of_range")
        if position_seconds is not None and float(position_seconds) < 0:
            raise ValueError("position_out_of_range")

        chapter_delta: int | None = None
        if action in {"play", "resume"}:
            target = self._resolve_play_target(
                user_id,
                work_id=work_id,
                chapter_id=chapter_id,
                asset_id=asset_id,
                position_seconds=position_seconds,
                resume=resume,
                recall_seconds=recall_seconds,
            )
        elif action in {"next_chapter", "prev_chapter"}:
            chapter_delta = 1 if action == "next_chapter" else -1
            target = self._adjacent_target(user_id, chapter_delta)
        else:
            target = self._current_target(user_id)
            if action == "seek":
                target = {
                    **target,
                    "position_seconds": max(0.0, float(position_seconds or 0.0)),
                }

        command_id = self.playback.enqueue_command(
            user_id,
            action,
            work_id=str(target["work"]["id"]),
            chapter_id=(
                str(target["chapter"]["id"])
                if target["chapter"] is not None
                else None
            ),
            asset_id=str(target["asset"]["id"]),
            position_seconds=float(target["position_seconds"])
            if target["position_seconds"] is not None
            else None,
            chapter_delta=chapter_delta,
            rate=float(rate) if action == "set_speed" and rate is not None else None,
            target_device_id=None,
            issued_by=issued_by,
            ttl_seconds=COMMAND_TTL_SECONDS,
        )
        return {
            "ok": True,
            "status": "queued",
            "command_id": command_id,
            "action": action,
            "work": _work_summary(target["work"]),
            "chapter": _chapter_summary(target["chapter"]),
            "asset_id": str(target["asset"]["id"]),
            "position_seconds": round(float(target["position_seconds"]), 3),
        }

    def pending(
        self, user_id: str, after_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Return unexpired pending commands, oldest first."""
        self.expire()
        rows = self.playback.pending_commands(user_id, after_id=after_id)
        return [
            {
                "id": row["id"],
                "action": row["action"],
                "work_id": row["work_id"],
                "chapter_id": row["chapter_id"],
                "asset_id": row["asset_id"],
                "position_seconds": row["position_seconds"],
                "chapter_delta": row["chapter_delta"],
                "rate": row["rate"],
                "issued_by": row["issued_by"],
                "status": row["status"],
                "created_at": row["created_at"],
                "expires_at": row["expires_at"],
            }
            for row in rows
        ]

    def ack(
        self,
        command_id: str,
        user_id: str,
        status: str,
        result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Acknowledge a command; re-acking a settled row is a no-op success."""
        if status not in ACK_STATUSES:
            raise ValueError("invalid_ack_status")
        row = self.playback.get_command(command_id)
        if row is None or str(row["user_id"]) != user_id:
            raise LookupError("command_not_found")
        if str(row["status"]) != "pending":
            return {
                "ok": True,
                "id": command_id,
                "status": row["status"],
                "already_acked": True,
            }
        applied = self.playback.ack_command(command_id, status, result=result)
        if not applied:
            stored = self.playback.get_command(command_id)
            return {
                "ok": True,
                "id": command_id,
                "status": stored["status"] if stored is not None else status,
                "already_acked": True,
            }
        return {"ok": True, "id": command_id, "status": status}

    def expire(self) -> int:
        return self.playback.expire_commands()

    # -- read-only summary ---------------------------------------------

    def progress(self, user_id: str) -> dict[str, Any]:
        """Return state plus chapter and remaining-file seconds.

        Fall back to the latest progress row when no player is mounted, so
        "where am I?" still answers after a restart.
        """
        state = self.state(user_id)
        if state["work"] is None:
            rows = self.progress_repo.recent(user_id, limit=1)
            if rows:
                row = rows[0]
                work = self._work_for_user(user_id, str(row["work_id"]))
                chapter = (
                    self._chapter_for_user(user_id, str(row["chapter_id"]))
                    if row["chapter_id"]
                    else None
                )
                asset = (
                    self._asset_for_user(user_id, str(row["asset_id"]))
                    if row["asset_id"]
                    else None
                )
                state = {
                    **state,
                    "work": _work_summary(work) if work is not None else None,
                    "chapter": _chapter_summary(chapter),
                    "asset": _asset_summary(asset),
                    "position_seconds": row["position_seconds"],
                    "updated_at": row["updated_at"],
                }
        asset = state.get("asset") or {}
        duration = float(asset.get("duration_seconds") or 0.0)
        position = float(state.get("position_seconds") or 0.0)
        remaining = round(max(0.0, duration - position), 3) if duration > 0 else None
        return {
            "ok": True,
            "active": bool(state.get("active")),
            "state": state,
            "work": state.get("work"),
            "chapter": state.get("chapter"),
            "position_seconds": position,
            "remaining_seconds": remaining,
        }

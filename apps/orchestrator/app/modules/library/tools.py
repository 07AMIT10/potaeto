"""Agent tools for searching and controlling the audiobook player.

Playback is queued to the connected client; these tools never touch audio
bytes themselves. Transport tools are honest about reachability: with no recent
client heartbeat they return ``no_active_player`` instead of claiming that a
book is playing.

The seven Phase-1 tools from the design are here, plus ``library_seek`` and
``library_set_speed`` because the command queue and UI already support them and
the wrappers are trivial.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Any

from app.modules.library.repo import ChapterRepo, RecordingRepo, WorkRepo
from app.modules.library.repo_listening import ProgressRepo
from app.modules.library.playback import NoActivePlayerError, PlaybackService


def _work_card(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "title": row["title"],
        "author": row["author"],
        "narrator": row["narrator"],
        "source": row["source"],
        "total_seconds": row["total_seconds"],
        "chapter_count": row["chapter_count"],
        "status": row["status"],
    }


class LibraryTools:
    """Read-only search plus user-scoped playback commands."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.service = PlaybackService(conn)
        self.works = WorkRepo(conn)
        self.recordings = RecordingRepo(conn)
        self.chapters = ChapterRepo(conn)
        self.progress_repo = ProgressRepo(conn)

    # -- helpers --------------------------------------------------------

    def _latest_work_id(self, user_id: str) -> str | None:
        rows = self.progress_repo.recent(user_id, limit=1)
        if rows:
            return str(rows[0]["work_id"])
        state = self.service.state(user_id)
        work = state.get("work")
        return str(work["id"]) if work else None

    def _enqueue(self, action: str, user_id: str, **kwargs: Any) -> dict[str, Any]:
        try:
            return self.service.enqueue(action, user_id, **kwargs)
        except NoActivePlayerError:
            return {"ok": False, "error": "no_active_player"}
        except LookupError as exc:
            return {"ok": False, "error": str(exc) or "not_found"}
        except ValueError as exc:
            return {"ok": False, "error": str(exc) or "invalid_request"}

    # -- tools ----------------------------------------------------------

    def library_search(
        self, user_id: str, query: str = "", limit: int = 8
    ) -> dict[str, Any]:
        """Search the audiobook library by title, author, or narrator."""
        rows = self.works.list(
            user_id=user_id,
            q=query.strip() or None,
            limit=max(1, min(int(limit), 20)),
        )
        return {
            "ok": True,
            "works": [_work_card(row) for row in rows],
            "count": len(rows),
        }

    def library_play(
        self,
        user_id: str,
        work_id: str | None = None,
        title_query: str | None = None,
        chapter_no: int | None = None,
        position_seconds: float | None = None,
        resume: bool = True,
        recall_seconds: float = 0,
    ) -> dict[str, Any]:
        """Start or resume a book, optionally at a chapter, position, or a few seconds earlier."""
        if not self.service.active(user_id):
            return {"ok": False, "error": "no_active_player"}

        resolved_work_id = work_id
        if resolved_work_id:
            if self.works.get(resolved_work_id, user_id=user_id) is None:
                return {"ok": False, "error": "work_not_found"}
        elif title_query and title_query.strip():
            matches = self.works.list(
                user_id=user_id, q=title_query.strip(), limit=4
            )
            if not matches:
                return {"ok": False, "error": "work_not_found"}
            exact = [
                row
                for row in matches
                if str(row["title"]).casefold() == title_query.strip().casefold()
            ]
            if len(exact) == 1:
                resolved_work_id = str(exact[0]["id"])
            elif len(matches) > 1:
                return {
                    "ok": False,
                    "error": "ambiguous",
                    "matches": [_work_card(row) for row in matches[:3]],
                }
            else:
                resolved_work_id = str(matches[0]["id"])

        chapter_id: str | None = None
        if chapter_no is not None:
            if resolved_work_id is None:
                resolved_work_id = self._latest_work_id(user_id)
            if resolved_work_id is None:
                return {"ok": False, "error": "work_not_found"}
            recordings = self.recordings.list_for_work(resolved_work_id)
            if not recordings:
                return {"ok": False, "error": "recording_not_found"}
            chapters = self.chapters.list_for_recording(str(recordings[0]["id"]))
            chapter = next(
                (
                    row
                    for row in chapters
                    if int(row["chapter_no"]) == int(chapter_no)
                ),
                None,
            )
            if chapter is None:
                return {"ok": False, "error": "chapter_not_found"}
            chapter_id = str(chapter["id"])

        return self._enqueue(
            "play",
            user_id,
            work_id=resolved_work_id,
            chapter_id=chapter_id,
            position_seconds=position_seconds,
            resume=bool(resume),
            recall_seconds=float(recall_seconds or 0.0),
        )

    def library_pause(self, user_id: str) -> dict[str, Any]:
        """Pause the connected audiobook player."""
        return self._enqueue("pause", user_id)

    def library_resume(self, user_id: str) -> dict[str, Any]:
        """Resume the current audiobook on the connected player."""
        return self._enqueue("resume", user_id)

    def library_progress(self, user_id: str) -> dict[str, Any]:
        """Report the current book, chapter, position, remaining time, and whether a player is connected."""
        return self.service.progress(user_id)

    def library_next_chapter(self, user_id: str) -> dict[str, Any]:
        """Skip to the next chapter of the current audiobook."""
        return self._enqueue("next_chapter", user_id)

    def library_previous_chapter(self, user_id: str) -> dict[str, Any]:
        """Go back to the previous chapter of the current audiobook."""
        return self._enqueue("prev_chapter", user_id)

    def library_seek(
        self, user_id: str, position_seconds: float
    ) -> dict[str, Any]:
        """Seek within the current chapter file to an absolute position in seconds."""
        return self._enqueue(
            "seek", user_id, position_seconds=float(position_seconds)
        )

    def library_set_speed(self, user_id: str, rate: float) -> dict[str, Any]:
        """Set the playback speed (0.5 to 3.0) on the connected player."""
        return self._enqueue("set_speed", user_id, rate=float(rate))

    def as_tool_map(self) -> dict[str, Callable[..., Any]]:
        """Return the audiobook tools as a name -> callable map."""
        names = (
            "library_search",
            "library_play",
            "library_pause",
            "library_resume",
            "library_progress",
            "library_next_chapter",
            "library_previous_chapter",
            "library_seek",
            "library_set_speed",
        )
        return {name: getattr(self, name) for name in names}

"""Agent tools for Kindle <-> audiobook reading sync.

The tools are honest about the two halves: ``reading_play`` only reports
``queued`` after ``PlaybackService.enqueue`` returns a command id, and
``reading_sync`` only reports a sidecar when it actually builds one. The agent
never gets write access to the Kindle; the return payload is for the USB watcher
or the on-device scriptlet.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from app.modules.library.repo import WorkRepo
from app.modules.library.repo_listening import ProgressRepo as ListeningProgressRepo
from app.modules.library.repo_reading import ReadingProgressRepo
from app.modules.library.playback import NoActivePlayerError, PlaybackService
from app.modules.library.reading.service import ReadingService


def _error(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "status": code, "error": code, "message": message, **extra}


def _capped(value: str | None, limit: int = 240) -> str:
    text = value or ""
    return text if len(text) <= limit else text[:limit] + "…"


def _clock(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    total = max(0, round(float(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _percent_label(percent: float | None) -> str | None:
    if percent is None:
        return None
    return f"{float(percent):.1f}%"


def _position_label(
    chapter_number: int | None,
    chapter_title: str | None,
    percent_label: str | None,
) -> str:
    if chapter_number is not None:
        prefix = f"Chapter {chapter_number}"
    elif chapter_title:
        prefix = chapter_title
    else:
        prefix = "This book"
    if percent_label:
        return f"{prefix}, {percent_label} of the book"
    return prefix


def _mapped_card(mapped: dict[str, Any] | None) -> dict[str, Any] | None:
    """Presentation shape for the model: printed chapter, labels, no index."""
    if not mapped:
        return None
    chapter_number = mapped.get("book_chapter_no")
    chapter_title = mapped.get("chapter_title")
    percent = mapped.get("percent")
    percent_label = _percent_label(percent)
    mapped_seconds = mapped.get("mapped_audio_seconds")
    play_seconds = mapped.get("audio_seconds")
    recall_seconds = mapped.get("recall_seconds")
    return {
        "chapter_number": chapter_number,
        "chapter_title": chapter_title,
        "percent": percent,
        "percent_label": percent_label,
        "position_label": _position_label(
            chapter_number, chapter_title, percent_label
        ),
        "mapped_audio_seconds": mapped_seconds,
        "mapped_audio_label": _clock(mapped_seconds),
        "audio_seconds": play_seconds,
        "play_from_label": _clock(play_seconds),
        "recall_seconds": recall_seconds,
        "recall_label": _clock(recall_seconds),
        "narrated": mapped.get("narrated"),
        "confidence": mapped.get("confidence"),
        "method": mapped.get("method"),
        "paragraph": _capped(mapped.get("paragraph_text")),
        "reason": mapped.get("reason"),
    }


class ReadingTools:
    """Resolve a work, read its sync status, and queue the mapped audio play."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.service = ReadingService(conn)
        self.works = WorkRepo(conn)
        self.progress_repo = ReadingProgressRepo(conn)
        self.listening = ListeningProgressRepo(conn)
        self.playback = PlaybackService(conn)

    def _resolve_work(
        self,
        user_id: str,
        work_id: str | None,
        title_query: str | None,
    ) -> tuple[str | None, dict[str, Any] | None]:
        if work_id:
            row = self.works.get(work_id, user_id=user_id)
            if row is None:
                return None, _error("work_not_found", "That work is not in the library.")
            return str(row["id"]), None
        if title_query and title_query.strip():
            matches = self.works.list(
                user_id=user_id, q=title_query.strip(), limit=5
            )
            if not matches:
                return None, _error("work_not_found", "No library work matches that title.")
            wanted = title_query.strip().casefold()
            exact = [
                row
                for row in matches
                if str(row["title"]).casefold() == wanted
                or wanted in str(row["title"]).casefold()
            ]
            if len(exact) == 1:
                return str(exact[0]["id"]), None
            if len(exact) > 1:
                return None, _error(
                    "ambiguous",
                    "More than one work matches; ask which one.",
                    matches=[
                        {"id": str(row["id"]), "title": row["title"]}
                        for row in exact[:3]
                    ],
                )
            if len(matches) == 1:
                return str(matches[0]["id"]), None
            return None, _error(
                "ambiguous",
                "More than one work matches; ask which one.",
                matches=[
                    {"id": str(row["id"]), "title": row["title"]}
                    for row in matches[:3]
                ],
            )

        latest = self.progress_repo.latest_work_id(user_id)
        if latest:
            return latest, None
        state = self.playback.state(user_id)
        work = state.get("work")
        if work:
            return str(work["id"]), None
        recent = self.listening.recent(user_id, limit=1)
        if recent:
            return str(recent[0]["work_id"]), None
        return None, _error("no_target", "There is no current reading or audiobook.")

    # -- tools ----------------------------------------------------------

    def reading_status(
        self,
        user_id: str,
        work_id: str | None = None,
        title_query: str | None = None,
    ) -> dict[str, Any]:
        """Where the Kindle and audiobook are, and what the next play would do."""
        resolved, error = self._resolve_work(user_id, work_id, title_query)
        if error:
            return error
        try:
            status = self.service.status(user_id, str(resolved))
        except LookupError:
            return _error("work_not_found", "That work is not in the library.")
        mapped = status.get("mapped") or {}
        card = _mapped_card(mapped)
        kindle = status.get("kindle") or None
        kindle_payload = (
            {
                "lpr": kindle.get("lpr"),
                "percent": kindle.get("percent"),
                "percent_label": _percent_label(kindle.get("percent")),
                "captured_at": kindle.get("captured_at"),
                "stale": kindle.get("stale"),
                "stale_seconds": kindle.get("stale_seconds"),
            }
            if kindle
            else None
        )
        return {
            "ok": True,
            "work": status["work"],
            "has_text": status["has_text"],
            "text_format": (status.get("text") or {}).get("format"),
            "kindle": kindle_payload,
            "audio": status.get("audio"),
            "mapped": card,
            "position_label": card.get("position_label") if card else None,
            "chapter_number": card.get("chapter_number") if card else None,
            "chapter_title": card.get("chapter_title") if card else None,
            "percent": card.get("percent") if card else None,
            "percent_label": card.get("percent_label") if card else None,
            "mapped_audio_label": card.get("mapped_audio_label") if card else None,
            "play_from_label": card.get("play_from_label") if card else None,
            "stale": status.get("stale"),
            "last_synced_at": status.get("last_synced_at"),
            "confidence": status.get("confidence"),
            "message": (
                status.get("message")
                if card and card.get("reason") == "not_narrated"
                else (card.get("position_label") if card else status.get("message"))
            ),
        }

    def reading_play(
        self,
        user_id: str,
        work_id: str | None = None,
        title_query: str | None = None,
        recall: bool = True,
    ) -> dict[str, Any]:
        """Start the audiobook one paragraph before the Kindle position."""
        resolved, error = self._resolve_work(user_id, work_id, title_query)
        if error:
            return error
        try:
            plan = self.service.plan(user_id, str(resolved), direction="to_audio")
        except LookupError:
            return _error("work_not_found", "That work is not in the library.")
        except ValueError as exc:
            return _error("invalid_argument", str(exc))

        if plan.get("action") != "play_audio":
            reason = str(plan.get("reason") or plan.get("status") or "no_audio")
            status = {
                "not_narrated": "not_narrated",
                "no_audio": "no_audio",
                "no_audio_window": "no_audio",
                "no_audio_duration": "no_audio",
                "no_kindle_progress": "no_kindle_progress",
                "no_text_source": "no_text",
            }.get(reason, reason)
            return {
                "ok": False,
                "status": status,
                "error": status,
                "work": plan.get("work"),
                "message": plan.get("message"),
                "confidence": plan.get("confidence"),
            }

        if not self.playback.active(user_id):
            return {
                "ok": False,
                "status": "no_active_player",
                "error": "no_active_player",
                "work": plan.get("work"),
                "message": "No audiobook player is connected right now.",
            }
        audio_seconds = float(plan["audio_seconds"])
        if not recall:
            audio_seconds = float(plan.get("mapped_audio_seconds") or audio_seconds)
        try:
            target = self.playback.enqueue(
                "play",
                user_id,
                work_id=str(resolved),
                position_seconds=audio_seconds,
                resume=False,
                issued_by="agent",
            )
        except NoActivePlayerError:
            return _error("no_active_player", "No audiobook player is connected.")
        except LookupError:
            return _error("work_not_found", "That work is not in the library.")
        except ValueError as exc:
            return _error("invalid_request", str(exc))
        card = _mapped_card(
            {
                "book_chapter_no": plan.get("book_chapter_no"),
                "chapter_title": plan.get("chapter_title"),
                "percent": plan.get("percent"),
                "mapped_audio_seconds": plan.get("mapped_audio_seconds"),
                "audio_seconds": audio_seconds,
                "recall_seconds": plan.get("recall_seconds") if recall else 0.0,
                "confidence": plan.get("confidence"),
                "method": plan.get("mapping_method"),
            }
        ) or {}
        play_label = card.get("play_from_label")
        mapped_label = card.get("mapped_audio_label")
        chapter_title = card.get("chapter_title") or "the mapped chapter"
        return {
            "ok": True,
            "status": "queued",
            "command_id": target.get("command_id"),
            "work": plan.get("work"),
            "chapter_number": card.get("chapter_number"),
            "chapter_title": chapter_title,
            "percent": card.get("percent"),
            "percent_label": card.get("percent_label"),
            "position_label": card.get("position_label"),
            "audio_seconds": round(audio_seconds, 3),
            "mapped_audio_seconds": plan.get("mapped_audio_seconds"),
            "mapped_audio_label": mapped_label,
            "play_from_label": play_label,
            "recall_seconds": plan.get("recall_seconds") if recall else 0.0,
            "recall_label": card.get("recall_label"),
            "mapped_from": "kindle",
            "confidence": plan.get("confidence"),
            "message": (
                f"Queued {plan.get('work', {}).get('title', 'the book')} at "
                f"{chapter_title}, starting at {play_label or 'the mapped point'} "
                f"(one paragraph before {mapped_label or 'the Kindle position'})."
            ),
        }

    def reading_sync(
        self,
        user_id: str,
        work_id: str | None = None,
        title_query: str | None = None,
        direction: str = "auto",
        include_payload: bool = False,
    ) -> dict[str, Any]:
        """Plan the return trip; only include a sidecar when explicitly asked."""
        resolved, error = self._resolve_work(user_id, work_id, title_query)
        if error:
            return error
        try:
            plan = self.service.plan(user_id, str(resolved), direction=direction)
        except LookupError:
            return _error("work_not_found", "That work is not in the library.")
        except ValueError as exc:
            return _error("invalid_argument", str(exc))

        result = {
            "ok": bool(plan.get("ok")),
            "direction": plan.get("direction"),
            "action": plan.get("action"),
            "status": plan.get("status"),
            "work": plan.get("work"),
            "audio_seconds": plan.get("audio_seconds"),
            "mapped_audio_seconds": plan.get("mapped_audio_seconds"),
            "recall_seconds": plan.get("recall_seconds"),
            "lpr": plan.get("lpr"),
            "percent": plan.get("percent"),
            "percent_label": _percent_label(plan.get("percent")),
            "chapter_number": plan.get("book_chapter_no"),
            "chapter_title": plan.get("chapter_title"),
            "position_label": _position_label(
                plan.get("book_chapter_no"),
                plan.get("chapter_title"),
                _percent_label(plan.get("percent")),
            ),
            "mapped_audio_label": _clock(plan.get("mapped_audio_seconds")),
            "play_from_label": _clock(plan.get("audio_seconds")),
            "paragraph": _capped(plan.get("paragraph_text")),
            "confidence": plan.get("confidence"),
            "mapping_method": plan.get("mapping_method"),
            "needs_template": plan.get("needs_template"),
            "message": plan.get("message"),
        }
        if plan.get("action") == "write_kindle" and include_payload:
            try:
                payload = self.service.to_kindle(user_id, str(resolved))
            except (LookupError, ValueError) as exc:
                result["payload_error"] = str(exc)
            else:
                result["payload"] = {
                    "lpr": payload.get("lpr"),
                    "percent": payload.get("percent"),
                    "percent_label": _percent_label(payload.get("percent")),
                    "chapter_number": payload.get("book_chapter_no"),
                    "chapter_title": payload.get("chapter_title"),
                    "sidecar_b64": payload.get("sidecar_b64"),
                    "annotation": payload.get("annotation"),
                    "applied": False,
                    "message": payload.get("message"),
                }
        elif plan.get("action") == "write_kindle":
            result["message"] = (
                str(plan.get("message") or "")
                + " Plug the Kindle in (or run PoSync) to apply it; no sidecar was written."
            )
        return result

    def as_tool_map(self) -> dict[str, Any]:
        return {
            "reading_status": self.reading_status,
            "reading_play": self.reading_play,
            "reading_sync": self.reading_sync,
        }

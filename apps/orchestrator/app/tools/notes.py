"""Agent-facing notes tools.

The loop injects ``user_id``; the model only supplies note content and ids.
Every read and write goes through :class:`NoteRepo`, so a note id from one user
can never resolve for another user. Tool payloads are compact on purpose: a
search or list result is a pointer, and only ``note_get`` returns a full body.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Any, Literal

from app.db.repositories.notes import Note, NoteRepo

#: Enum values surfaced to the model as JSON-schema enums; keep them in sync
#: with ``NoteRepo``'s constants.
NoteSource = Literal["voice", "chat", "manual", "kindle", "audio", "import"]
NoteStatus = Literal["draft", "confirmed", "archived", "all"]
AnchorType = Literal["none", "goal", "book", "audio", "day"]

CAPTURE_QUOTE_CHAR_CAP = 2_000
SEARCH_QUOTE_CHAR_CAP = 400
LIST_QUOTE_CHAR_CAP = 200
GET_QUOTE_CHAR_CAP = 4_000


def _error(code: str, message: str) -> dict[str, Any]:
    """Return the stable tool error envelope."""
    return {"ok": False, "error": code, "message": message}


def _cap(text: str, limit: int) -> str:
    """Hard-cap a string, keeping a visible truncation marker inside the cap."""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _preserve_user_span(quote: str, user_message: str) -> str:
    """Return ``quote`` exactly as the user wrote it when it appears there.

    Models sometimes title-case or otherwise normalize a quoted phrase even
    when told not to. The capture promise is verbatim user text, so when the
    model's quote is a case-insensitive substring of the turn's user message,
    prefer the user's exact characters. A corrected quote that is no longer a
    substring is left untouched.
    """
    if not quote or not user_message:
        return quote
    candidate = quote.strip()
    if not candidate:
        return quote
    if candidate in user_message:
        return candidate
    index = user_message.lower().find(candidate.lower())
    if index < 0:
        return quote
    return user_message[index : index + len(candidate)]


def _compact(note: Note, quote_cap: int) -> dict[str, Any]:
    """Serialize a note as a search/list pointer."""
    return {
        "id": note.id,
        "title": note.title,
        "quote": _cap(note.quote, quote_cap),
        "status": note.status,
        "captured_at": note.captured_at,
        "anchor_label": note.anchor_label,
    }


def _full(note: Note) -> dict[str, Any]:
    """Serialize a note for an explicit ``note_get``."""
    return {
        "id": note.id,
        "title": note.title,
        "quote": _cap(note.quote, GET_QUOTE_CHAR_CAP),
        "body": note.body,
        "source": note.source,
        "status": note.status,
        "anchor_type": note.anchor_type,
        "anchor_id": note.anchor_id,
        "anchor_label": note.anchor_label,
        "tags": note.tags,
        "captured_at": note.captured_at,
        "confirmed_at": note.confirmed_at,
        "created_at": note.created_at,
        "updated_at": note.updated_at,
    }


class NoteTools:
    """Tool wrapper around :class:`NoteRepo` for one agent."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.repo = NoteRepo(conn)

    def note_capture(
        self,
        user_id: str,
        quote: str,
        title: str = "",
        body: str = "",
        source: NoteSource = "voice",
        anchor_type: AnchorType = "none",
        anchor_id: str | None = None,
        anchor_label: str | None = None,
        tags: Any = None,
        user_message: str = "",
    ) -> dict[str, Any]:
        """Capture the user's exact words as a draft note (not saved yet)."""
        try:
            note = self.repo.create_draft(
                user_id,
                quote=_preserve_user_span(quote, user_message),
                title=title,
                body=body,
                source=source,
                anchor_type=anchor_type,
                anchor_id=anchor_id,
                anchor_label=anchor_label,
                tags=tags,
            )
        except ValueError as exc:
            return _error("invalid_argument", str(exc))
        return {
            "ok": True,
            "note_id": note.id,
            "status": note.status,
            "quote": _cap(note.quote, CAPTURE_QUOTE_CHAR_CAP),
            "title": note.title,
            "message": "Captured as a draft. Confirm it in Notes.",
        }

    def note_confirm(
        self,
        user_id: str,
        note_id: str,
        title: str | None = None,
        body: str | None = None,
        tags: Any = None,
        anchor_type: AnchorType | None = None,
        anchor_id: str | None = None,
        anchor_label: str | None = None,
        quote: str | None = None,
        user_message: str = "",
    ) -> dict[str, Any]:
        """Confirm a draft, optionally applying the user's corrections."""
        try:
            note = self.repo.confirm(
                user_id,
                note_id,
                title=title,
                body=body,
                tags=tags,
                anchor_type=anchor_type,
                anchor_id=anchor_id,
                anchor_label=anchor_label,
                quote=(
                    _preserve_user_span(quote, user_message)
                    if quote is not None
                    else None
                ),
            )
        except LookupError:
            return _error("not_found", "note not found")
        except ValueError as exc:
            return _error("invalid_argument", str(exc))
        return {
            "ok": True,
            "note_id": note.id,
            "status": note.status,
            "message": "Note confirmed.",
        }

    def note_archive(self, user_id: str, note_id: str) -> dict[str, Any]:
        """Archive a note the user does not want to keep."""
        try:
            note = self.repo.archive(user_id, note_id)
        except LookupError:
            return _error("not_found", "note not found")
        return {
            "ok": True,
            "note_id": note.id,
            "status": note.status,
            "message": "Note archived.",
        }

    def note_search(
        self,
        user_id: str,
        query: str,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Search the user's notes by title, quote, or body before answering."""
        if not query or not query.strip():
            return _error("invalid_argument", "query must not be empty")
        safe_limit = max(1, min(50, int(limit)))
        notes = self.repo.list(user_id, query=query, limit=safe_limit, status="all")
        return {
            "ok": True,
            "notes": [_compact(note, SEARCH_QUOTE_CHAR_CAP) for note in notes],
            "count": len(notes),
        }

    def note_list(
        self,
        user_id: str,
        status: NoteStatus = "draft",
        limit: int = 10,
    ) -> dict[str, Any]:
        """List the user's notes, drafts by default, newest first."""
        safe_limit = max(1, min(50, int(limit)))
        notes = self.repo.list(user_id, status=status, limit=safe_limit)
        return {
            "ok": True,
            "notes": [_compact(note, LIST_QUOTE_CHAR_CAP) for note in notes],
            "count": len(notes),
        }

    def note_get(self, user_id: str, note_id: str) -> dict[str, Any]:
        """Fetch one note in full, including its body and tags."""
        try:
            note = self.repo.get(user_id, note_id)
        except LookupError:
            return _error("not_found", "note not found")
        return {"ok": True, "note": _full(note)}

    def as_tool_map(self) -> dict[str, Callable[..., Any]]:
        """Return the six note tool names mapped to their callables."""
        names = (
            "note_capture",
            "note_confirm",
            "note_archive",
            "note_search",
            "note_list",
            "note_get",
        )
        return {name: getattr(self, name) for name in names}

"""Repository for user-facing notes.

Notes are the user's artifact: verbatim capture, a draft/confirmed lifecycle,
optional anchors, and soft deletion. Every method is scoped to ``user_id`` so a
note id alone can never read or mutate another user's row.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.db.repositories.base import BaseRepo, dump_json, new_id

#: Column caps keep one oversized note from bloating the database or a tool
#: result. The quote/body limits match the HTTP model's max length.
MAX_QUOTE_CHARS = 20_000
MAX_TITLE_CHARS = 300
MAX_BODY_CHARS = 20_000
MAX_ANCHOR_LABEL_CHARS = 300
MAX_TAGS = 20
MAX_TAG_CHARS = 60

NOTE_SOURCES = frozenset({"voice", "chat", "manual", "kindle", "audio", "import"})
NOTE_STATUSES = frozenset({"draft", "confirmed", "archived"})
ANCHOR_TYPES = frozenset({"none", "goal", "book", "audio", "day"})


def _utc_now() -> str:
    """Return a sortable UTC ISO-8601 timestamp."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def _cap(value: str, limit: int) -> str:
    """Trim a text field to its column cap."""
    return value[:limit]


def _required_quote(quote: str) -> str:
    """Validate and cap the verbatim quote (empty quotes are rejected)."""
    if not isinstance(quote, str) or not quote.strip():
        raise ValueError("quote must not be empty")
    return _cap(quote, MAX_QUOTE_CHARS)


def _check_choice(value: str, allowed: frozenset[str], field: str) -> str:
    """Validate one enum-like column before SQLite's CHECK constraint sees it."""
    if value not in allowed:
        raise ValueError(f"{field} must be one of {sorted(allowed)}")
    return value


def _normalize_tags(tags: Any) -> list[str]:
    """Return at most 20 trimmed tags, each capped at 60 characters."""
    if tags is None:
        return []
    if isinstance(tags, str):
        candidates: list[Any] = tags.split(",")
    elif isinstance(tags, (list, tuple, set)):
        candidates = list(tags)
    else:
        raise ValueError("tags must be a list of strings")

    normalized: list[str] = []
    for tag in candidates:
        if not isinstance(tag, str):
            continue
        cleaned = tag.strip()
        if not cleaned:
            continue
        normalized.append(cleaned[:MAX_TAG_CHARS])
        if len(normalized) == MAX_TAGS:
            break
    return normalized


@dataclass(frozen=True)
class Note:
    """One user-facing note row."""

    id: str
    user_id: str
    title: str
    quote: str
    body: str
    source: str
    status: str
    anchor_type: str
    anchor_id: str | None
    anchor_label: str | None
    tags: list[str]
    captured_at: str
    confirmed_at: str | None
    created_at: str
    updated_at: str
    deleted_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Note:
        """Build a note, decoding ``tags_json`` into ``tags``."""
        data = dict(row)
        raw_tags = data.pop("tags_json", "[]")
        try:
            decoded = json.loads(raw_tags) if raw_tags else []
        except (TypeError, ValueError):
            decoded = []
        if not isinstance(decoded, list):
            decoded = []
        data["tags"] = [tag for tag in decoded if isinstance(tag, str)]
        return cls(**data)


class NoteRepo(BaseRepo):
    """Stores and mutates notes for exactly one user per call."""

    table = "notes"

    _FIELDS = """
        id, user_id, title, quote, body, source, status, anchor_type,
        anchor_id, anchor_label, tags_json, captured_at, confirmed_at,
        created_at, updated_at, deleted_at
    """

    def _to_model(self, row: sqlite3.Row) -> Note:
        return Note.from_row(row)

    def create_draft(
        self,
        user_id: str,
        *,
        quote: str,
        title: str = "",
        body: str = "",
        source: str = "manual",
        anchor_type: str = "none",
        anchor_id: str | None = None,
        anchor_label: str | None = None,
        tags: Any = None,
        captured_at: str | None = None,
    ) -> Note:
        """Insert a new draft note and return it.

        Raises:
            ValueError: if the quote is blank or an enum/tag value is invalid.
        """
        quote_text = _required_quote(quote)
        source_value = _check_choice(source, NOTE_SOURCES, "source")
        anchor_value = _check_choice(anchor_type, ANCHOR_TYPES, "anchor_type")
        now = _utc_now()
        captured = (captured_at or "").strip() or now
        note_id = new_id("note")

        with self.write_transaction():
            self.conn.execute(
                """
                INSERT INTO notes (
                    id, user_id, title, quote, body, source, status,
                    anchor_type, anchor_id, anchor_label, tags_json,
                    captured_at, confirmed_at, created_at, updated_at, deleted_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, ?, NULL, ?, ?, NULL)
                """,
                (
                    note_id,
                    user_id,
                    _cap(title, MAX_TITLE_CHARS),
                    quote_text,
                    _cap(body, MAX_BODY_CHARS),
                    source_value,
                    anchor_value,
                    anchor_id,
                    _cap(anchor_label, MAX_ANCHOR_LABEL_CHARS) if anchor_label else None,
                    dump_json(_normalize_tags(tags)),
                    captured,
                    now,
                    now,
                ),
            )
        return self.get(user_id, note_id)

    def get(self, user_id: str, note_id: str) -> Note:
        """Fetch one non-deleted note owned by ``user_id``.

        Raises:
            LookupError: if the note is missing, deleted, or owned by another user.
        """
        row = self._one(
            f"""
            SELECT {self._FIELDS} FROM notes
            WHERE id = ? AND user_id = ? AND deleted_at IS NULL
            """,
            (note_id, user_id),
        )
        if row is None:
            raise LookupError(f"note {note_id!r} not found")
        return self._to_model(row)

    def list(
        self,
        user_id: str,
        *,
        status: str | None = None,
        source: str | None = None,
        anchor_type: str | None = None,
        anchor_id: str | None = None,
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Note]:
        """List a user's notes newest first with optional filters."""
        clauses = ["user_id = ?", "deleted_at IS NULL"]
        params: list[Any] = [user_id]

        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if source:
            clauses.append("source = ?")
            params.append(source)
        if anchor_type:
            clauses.append("anchor_type = ?")
            params.append(anchor_type)
        if anchor_id:
            clauses.append("anchor_id = ?")
            params.append(anchor_id)
        if query and query.strip():
            # Escape LIKE metacharacters so a literal `%` or `_` in the search
            # box matches itself instead of acting as a wildcard.
            escaped = (
                query.strip()
                .replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            pattern = f"%{escaped}%"
            clauses.append(
                "(title LIKE ? ESCAPE '\\' OR quote LIKE ? ESCAPE '\\' "
                "OR body LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern, pattern, pattern])

        safe_limit = max(1, min(100, int(limit)))
        safe_offset = max(0, int(offset))
        params.extend([safe_limit, safe_offset])

        rows = self._all(
            f"""
            SELECT {self._FIELDS} FROM notes
            WHERE {' AND '.join(clauses)}
            ORDER BY captured_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            params,
        )
        return [self._to_model(row) for row in rows]

    def counts(self, user_id: str) -> dict[str, int]:
        """Return non-deleted counts for every lifecycle status."""
        result = {"draft": 0, "confirmed": 0, "archived": 0}
        rows = self._all(
            """
            SELECT status, COUNT(*) AS total FROM notes
            WHERE user_id = ? AND deleted_at IS NULL
            GROUP BY status
            """,
            (user_id,),
        )
        for row in rows:
            if row["status"] in result:
                result[row["status"]] = int(row["total"])
        return result

    def update(
        self,
        user_id: str,
        note_id: str,
        *,
        title: str | None = None,
        quote: str | None = None,
        body: str | None = None,
        tags: Any = None,
        anchor_type: str | None = None,
        anchor_id: str | None = None,
        anchor_label: str | None = None,
    ) -> Note:
        """Edit a note in place without changing its lifecycle status.

        Raises:
            LookupError: if the note is missing, deleted, or owned by another user.
            ValueError: if the quote is blank or an enum/tag value is invalid.
        """
        values: dict[str, Any] = {}
        if title is not None:
            values["title"] = _cap(title, MAX_TITLE_CHARS)
        if quote is not None:
            values["quote"] = _required_quote(quote)
        if body is not None:
            values["body"] = _cap(body, MAX_BODY_CHARS)
        if tags is not None:
            values["tags_json"] = dump_json(_normalize_tags(tags))
        if anchor_type is not None:
            values["anchor_type"] = _check_choice(anchor_type, ANCHOR_TYPES, "anchor_type")
        if anchor_id is not None:
            values["anchor_id"] = anchor_id
        if anchor_label is not None:
            values["anchor_label"] = _cap(anchor_label, MAX_ANCHOR_LABEL_CHARS)

        self._apply(user_id, note_id, values)
        return self.get(user_id, note_id)

    def confirm(
        self,
        user_id: str,
        note_id: str,
        *,
        title: str | None = None,
        body: str | None = None,
        tags: Any = None,
        anchor_type: str | None = None,
        anchor_id: str | None = None,
        anchor_label: str | None = None,
        quote: str | None = None,
    ) -> Note:
        """Confirm a note, optionally applying corrections.

        Repeating the call keeps the first ``confirmed_at``.
        """
        existing = self.get(user_id, note_id)
        now = _utc_now()

        values: dict[str, Any] = {
            "status": "confirmed",
            "confirmed_at": existing.confirmed_at or now,
        }
        if title is not None:
            values["title"] = _cap(title, MAX_TITLE_CHARS)
        if quote is not None:
            values["quote"] = _required_quote(quote)
        if body is not None:
            values["body"] = _cap(body, MAX_BODY_CHARS)
        if tags is not None:
            values["tags_json"] = dump_json(_normalize_tags(tags))
        if anchor_type is not None:
            values["anchor_type"] = _check_choice(anchor_type, ANCHOR_TYPES, "anchor_type")
        if anchor_id is not None:
            values["anchor_id"] = anchor_id
        if anchor_label is not None:
            values["anchor_label"] = _cap(anchor_label, MAX_ANCHOR_LABEL_CHARS)

        self._apply(user_id, note_id, values)
        return self.get(user_id, note_id)

    def archive(self, user_id: str, note_id: str) -> Note:
        """Archive a note; archiving an archived note is a no-op success."""
        self.get(user_id, note_id)
        self._apply(user_id, note_id, {"status": "archived"})
        return self.get(user_id, note_id)

    def delete(self, user_id: str, note_id: str) -> None:
        """Soft-delete a note; deleting a missing/foreign note is a no-op."""
        now = _utc_now()
        with self.write_transaction():
            self.conn.execute(
                """
                UPDATE notes SET deleted_at = ?, updated_at = ?
                WHERE id = ? AND user_id = ? AND deleted_at IS NULL
                """,
                (now, now, note_id, user_id),
            )

    def list_for_anchor(
        self,
        user_id: str,
        anchor_type: str,
        anchor_id: str,
        *,
        limit: int = 50,
    ) -> list[Note]:
        """Return drafts and confirmed notes attached to one anchor."""
        safe_limit = max(1, min(100, int(limit)))
        rows = self._all(
            f"""
            SELECT {self._FIELDS} FROM notes
            WHERE user_id = ? AND anchor_type = ? AND anchor_id = ?
              AND deleted_at IS NULL AND status IN ('draft', 'confirmed')
            ORDER BY captured_at DESC, id DESC
            LIMIT ?
            """,
            (user_id, anchor_type, anchor_id, safe_limit),
        )
        return [self._to_model(row) for row in rows]

    def _apply(self, user_id: str, note_id: str, values: dict[str, Any]) -> None:
        """Apply a whitelisted update to one owned, non-deleted note."""
        assignments = [f"{column} = ?" for column in values]
        params: list[Any] = list(values.values())
        assignments.append("updated_at = ?")
        params.append(_utc_now())
        params.extend([note_id, user_id])

        with self.write_transaction():
            cursor = self.conn.execute(
                f"""
                UPDATE notes SET {', '.join(assignments)}
                WHERE id = ? AND user_id = ? AND deleted_at IS NULL
                """,
                params,
            )
            if cursor.rowcount == 0:
                raise LookupError(f"note {note_id!r} not found")

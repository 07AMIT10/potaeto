"""Repository for self-journal entries, segments, FTS, and tombstones.

Every user-facing read/write is scoped by ``user_id`` where the brief
carries one: a foreign id is indistinguishable from a missing one
(``LookupError`` on writes, ``None``/``[]`` on reads), mirroring the
movement repository. The pipeline- and job-facing markers
(``mark_transcript``, ``mark_summary``, ``mark_offloaded``,
``mark_backup_verified``, ``set_entry_media``) address an entry by id
alone, because their callers (transcription pipeline, nightly drains)
operate on entries the server already verified.

Entry states are the only honest vocabulary (spec §6.4):
``receiving`` -> ``server_verified`` (all segments ACKed), with
``offloaded_at`` / ``backup_verified_at`` as separate facts and
transcript/summary status as separate dots. ``delete_entry`` purges
segments, bubbles, and FTS rows immediately, soft-deletes the entry row
(keeping the ``youtube_video_id`` the tombstone drain needs), and
enqueues one tombstone per offsite copy kind.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime
from typing import Any

from app.db.repositories.base import BaseRepo, dump_json, fts_any_query, new_id
from app.modules.journal.settings import JournalSettings

_MD_RE = re.compile(r"^\d{2}-\d{2}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MAX_LIMIT = 500

_UNSET = object()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _bounded_limit(limit: int | None, default: int = 50) -> int:
    """Clamp an integer limit; non-integer limits are caller bugs, not defaults."""
    if limit is None:
        return default
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise TypeError("limit must be an integer")
    return max(1, min(_MAX_LIMIT, limit))


def _summary_text(value: Any) -> str:
    """Flatten a summary payload into searchable plain text."""
    if value is None:
        return ""
    if isinstance(value, str):
        stripped = value.strip()
        if stripped[:1] in ("{", "["):
            try:
                return _summary_text(json.loads(stripped))
            except (TypeError, ValueError):
                return value
        return value
    if isinstance(value, dict):
        parts: list[str] = []
        for item in value.values():
            text = _summary_text(item)
            if text:
                parts.append(text)
        return " ".join(parts)
    if isinstance(value, (list, tuple)):
        return " ".join(text for item in value if (text := _summary_text(item)))
    return str(value)


def _summary_storage(value: Any) -> str:
    if value is None:
        return dump_json({})
    if isinstance(value, str):
        return value
    return dump_json(value)


class JournalRepo(BaseRepo):
    """Stores journal entries and their server-side children."""

    table = "journal_entries"

    # -- internal helpers ----------------------------------------------------

    def _entry_row(
        self, entry_id: str, user_id: str | None = None
    ) -> sqlite3.Row | None:
        if user_id is None:
            return self._one(
                "SELECT * FROM journal_entries WHERE id = ?", (entry_id,)
            )
        return self._one(
            "SELECT * FROM journal_entries WHERE id = ? AND user_id = ?",
            (entry_id, user_id),
        )

    def _require_entry(
        self, entry_id: str, user_id: str | None = None
    ) -> sqlite3.Row:
        row = self._entry_row(entry_id, user_id)
        if row is None:
            raise LookupError(f"journal entry {entry_id!r} not found")
        return row

    @staticmethod
    def _dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return None if row is None else dict(row)

    def _fresh_dict(self, entry_id: str) -> dict[str, Any]:
        row = self._require_entry(entry_id)
        return dict(row)

    def _bump_retry_attempt(self, entry_id: str, stage: str) -> int:
        """Increment one stage's persistent attempt counter (inside a tx)."""
        now = _now()
        self.conn.execute(
            """
            INSERT INTO journal_retry_state (
                entry_id, stage, attempts, last_attempt_at, updated_at
            ) VALUES (?, ?, 1, ?, ?)
            ON CONFLICT(entry_id, stage) DO UPDATE SET
                attempts = journal_retry_state.attempts + 1,
                last_attempt_at = excluded.last_attempt_at,
                updated_at = excluded.updated_at
            """,
            (entry_id, stage, now, now),
        )
        row = self._one(
            "SELECT attempts FROM journal_retry_state "
            "WHERE entry_id = ? AND stage = ?",
            (entry_id, stage),
        )
        return int(row["attempts"]) if row is not None else 1

    def _clear_retry_attempts(self, entry_id: str, stage: str) -> None:
        """Drop a stage's retry row once the stage succeeds (inside a tx)."""
        self.conn.execute(
            "DELETE FROM journal_retry_state WHERE entry_id = ? AND stage = ?",
            (entry_id, stage),
        )

    def _update_entry(self, entry_id: str, values: dict[str, Any]) -> None:
        assignments = [f"{column} = ?" for column in values]
        params = list(values.values())
        assignments.append("updated_at = ?")
        params.append(_now())
        assignments.append("rev = rev + 1")
        params.append(entry_id)
        self.conn.execute(
            f"UPDATE {self.table} SET {', '.join(assignments)} WHERE id = ?",
            params,
        )

    def _upsert_fts(
        self,
        entry_id: str,
        user_id: str,
        *,
        summary: Any = _UNSET,
        transcript: Any = _UNSET,
    ) -> None:
        """Insert or replace the entry's FTS row, preserving the unwritten side."""
        existing = self._one(
            "SELECT rowid, summary, transcript FROM journal_fts WHERE entry_id = ?",
            (entry_id,),
        )
        if existing is None:
            self.conn.execute(
                "INSERT INTO journal_fts (entry_id, user_id, summary, transcript) "
                "VALUES (?, ?, ?, ?)",
                (
                    entry_id,
                    user_id,
                    "" if summary is _UNSET else summary,
                    "" if transcript is _UNSET else transcript,
                ),
            )
            return
        rowid = existing["rowid"]
        new_summary = existing["summary"] if summary is _UNSET else summary
        new_transcript = (
            existing["transcript"] if transcript is _UNSET else transcript
        )
        self.conn.execute("DELETE FROM journal_fts WHERE rowid = ?", (rowid,))
        self.conn.execute(
            "INSERT INTO journal_fts (rowid, entry_id, user_id, summary, transcript) "
            "VALUES (?, ?, ?, ?, ?)",
            (rowid, entry_id, user_id, new_summary, new_transcript),
        )

    # -- entries -------------------------------------------------------------

    def create_entry(self, user_id: str, data: dict[str, Any]) -> dict[str, Any]:
        """Insert an entry, idempotent on ``(user_id, device_id, session_id)``.

        Replaying the same device/session returns the stored row unchanged.
        A client-supplied ``id``/``entry_id`` is honoured when present.
        """
        device_id = str(data.get("device_id") or data.get("deviceId") or "").strip()
        session_id = str(data.get("session_id") or data.get("sessionId") or "").strip()
        if not device_id:
            raise ValueError("device_id is required")
        if not session_id:
            raise ValueError("session_id is required")
        modality = str(data.get("modality") or "video")
        if modality not in JournalSettings.MODALITIES:
            raise ValueError(
                f"modality must be one of: {', '.join(JournalSettings.MODALITIES)}"
            )
        energy = data.get("energy_1_10")
        if energy is not None and not (
            isinstance(energy, int) and not isinstance(energy, bool) and 1 <= energy <= 10
        ):
            raise ValueError("energy_1_10 must be between 1 and 10")
        mood = data.get("mood_1_5")
        if mood is not None and not (
            isinstance(mood, int) and not isinstance(mood, bool) and 1 <= mood <= 5
        ):
            raise ValueError("mood_1_5 must be between 1 and 5")
        tz_raw = data.get("tz_offset_min", data.get("tz_offset_minutes", 0))
        try:
            tz_offset_min = int(tz_raw or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("tz_offset_min must be an integer") from exc

        now = _now()
        captured_at = str(data.get("captured_at") or now)
        entry_id = str(data.get("id") or data.get("entry_id") or new_id("j"))
        with self.write_transaction():
            existing = self._one(
                "SELECT * FROM journal_entries "
                "WHERE user_id = ? AND device_id = ? AND session_id = ?",
                (user_id, device_id, session_id),
            )
            if existing is not None:
                return dict(existing)
            try:
                self.conn.execute(
                    """
                    INSERT INTO journal_entries (
                        id, user_id, device_id, session_id, captured_at, received_at,
                        tz_offset_min, tz_name, modality, prompt_id, prompt_text,
                        energy_1_10, mood_1_5, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry_id,
                        user_id,
                        device_id,
                        session_id,
                        captured_at,
                        str(data.get("received_at") or now),
                        tz_offset_min,
                        data.get("tz_name") or data.get("timezone"),
                        modality,
                        data.get("prompt_id"),
                        data.get("prompt_text") or data.get("prompt"),
                        energy,
                        mood,
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError:
                existing = self._one(
                    "SELECT * FROM journal_entries "
                    "WHERE user_id = ? AND device_id = ? AND session_id = ?",
                    (user_id, device_id, session_id),
                )
                if existing is None:
                    raise
                return dict(existing)
        return self._fresh_dict(entry_id)

    def get_entry(self, *args: str, user_id: str | None = None) -> dict[str, Any] | None:
        """Fetch one entry as a dict.

        ``get_entry(user_id, entry_id)`` is user-scoped (a foreign id reads
        as missing); ``get_entry(entry_id)`` is the unscoped pipeline form.
        Soft-deleted entries are returned (the row carries the data the
        tombstone drain needs); list/search views exclude them.
        """
        if len(args) == 1:
            scoped_user, entry_id = user_id, args[0]
        elif len(args) == 2:
            scoped_user, entry_id = args[0], args[1]
        else:
            raise TypeError("get_entry expects (entry_id) or (user_id, entry_id)")
        return self._dict(self._entry_row(entry_id, scoped_user))

    def list_entries(
        self,
        user_id: str,
        before_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List non-deleted entries newest first, cursor-paginated by id."""
        clauses = ["user_id = ?", "deleted_at IS NULL", "state != 'deleted'"]
        params: list[Any] = [user_id]
        if before_id is not None:
            cursor = self._entry_row(before_id)
            if cursor is None:
                raise LookupError(f"journal entry {before_id!r} not found")
            clauses.append("(captured_at < ? OR (captured_at = ? AND id < ?))")
            params.extend([cursor["captured_at"], cursor["captured_at"], before_id])
        params.append(_bounded_limit(limit))
        rows = self._all(
            f"SELECT * FROM {self.table} WHERE {' AND '.join(clauses)} "
            "ORDER BY captured_at DESC, id DESC LIMIT ?",
            params,
        )
        return [dict(row) for row in rows]

    # -- segments ------------------------------------------------------------

    def record_segment(
        self,
        user_id: str,
        entry_id: str,
        seq: int,
        segment_id: str,
        sha256: str,
        nbytes: int,
        ext: str = "webm",
        path: str | None = None,
    ) -> dict[str, Any]:
        """Record one sealed segment; an identical hash ACKs as a duplicate.

        Returns ``{duplicate, stored_bytes}`` where ``stored_bytes`` is the
        entry's total recorded bytes after this call. A re-uploaded segment
        whose SHA-256 already exists for the entry (any seq) inserts no new
        row. The same seq with a different hash is a ``ValueError``.
        """
        try:
            seq_value = int(seq)
            nbytes_value = int(nbytes)
        except (TypeError, ValueError) as exc:
            raise ValueError("seq and nbytes must be integers") from exc
        if seq_value < 0:
            raise ValueError("seq must be non-negative")
        if nbytes_value < 0:
            raise ValueError("nbytes must be non-negative")
        clean_sha = str(sha256 or "").strip()
        if not clean_sha:
            raise ValueError("sha256 is required")
        clean_ext = str(ext or "webm").lstrip(".")
        with self.write_transaction():
            entry = self._require_entry(entry_id, user_id)
            segment_key = (
                str(segment_id or "").strip()
                or f"{entry['device_id']}:{entry['session_id']}:{seq_value}"
            )

            def stored_total() -> int:
                value = self._scalar(
                    "SELECT COALESCE(SUM(nbytes), 0) FROM journal_segments "
                    "WHERE entry_id = ?",
                    (entry_id,),
                )
                return int(value or 0)

            by_sha = self._one(
                "SELECT id FROM journal_segments WHERE entry_id = ? AND sha256 = ?",
                (entry_id, clean_sha),
            )
            if by_sha is not None:
                return {"duplicate": True, "stored_bytes": stored_total()}
            by_seq = self._one(
                "SELECT sha256 FROM journal_segments WHERE entry_id = ? AND seq = ?",
                (entry_id, seq_value),
            )
            if by_seq is not None:
                raise ValueError(
                    f"segment seq {seq_value} already recorded with a different hash"
                )
            self.conn.execute(
                """
                INSERT INTO journal_segments (
                    id, entry_id, user_id, seq, segment_id, sha256, nbytes, ext,
                    path, acked_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id("seg"),
                    entry_id,
                    user_id,
                    seq_value,
                    segment_key,
                    clean_sha,
                    nbytes_value,
                    clean_ext,
                    path,
                    _now(),
                    _now(),
                ),
            )
            return {"duplicate": False, "stored_bytes": stored_total()}

    def list_segments(
        self, entry_id: str, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        """List an entry's segments in seq order (``bytes`` aliases ``nbytes``)."""
        if user_id is not None:
            self._require_entry(entry_id, user_id)
        elif self._entry_row(entry_id) is None:
            return []
        rows = self._all(
            "SELECT * FROM journal_segments WHERE entry_id = ? ORDER BY seq, id",
            (entry_id,),
        )
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["bytes"] = item["nbytes"]
            result.append(item)
        return result

    def get_segment(
        self, entry_id: str, seq: int, user_id: str | None = None
    ) -> dict[str, Any] | None:
        """Fetch one segment by seq, optionally user-scoped."""
        if user_id is not None:
            self._require_entry(entry_id, user_id)
        row = self._one(
            "SELECT * FROM journal_segments WHERE entry_id = ? AND seq = ?",
            (entry_id, int(seq)),
        )
        if row is None:
            return None
        item = dict(row)
        item["bytes"] = item["nbytes"]
        return item

    get_segment_by_seq = get_segment

    def complete_entry(
        self,
        user_id: str,
        entry_id: str,
        duration_sec: float,
        segment_count: int,
        *,
        manifest_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Mark an entry ``server_verified`` once every expected seq exists.

        Expected seqs are ``0 .. segment_count-1``; the ``ValueError``
        names each missing seq so the caller can surface or re-request it.
        """
        try:
            expected = int(segment_count)
        except (TypeError, ValueError) as exc:
            raise ValueError("segment_count must be an integer") from exc
        if expected <= 0:
            raise ValueError("segment_count must be positive")
        self._require_entry(entry_id, user_id)
        rows = self._all(
            "SELECT seq FROM journal_segments WHERE entry_id = ?", (entry_id,)
        )
        present = {int(row["seq"]) for row in rows}
        missing = [seq for seq in range(expected) if seq not in present]
        if missing:
            raise ValueError(f"missing segment seqs: {missing}")
        values: dict[str, Any] = {
            "state": "server_verified",
            "duration_sec": float(duration_sec),
            "segment_count": expected,
        }
        if manifest_sha256 is not None:
            values["manifest_sha256"] = manifest_sha256
        with self.write_transaction():
            self._update_entry(entry_id, values)
        return self._fresh_dict(entry_id)

    # -- transcript / summary / media ----------------------------------------

    def mark_transcript(
        self,
        entry_id: str,
        text: str,
        words: list[dict[str, Any]],
        model_id: str,
    ) -> dict[str, Any]:
        """Store transcript text + word timestamps + model; status ``done``.

        Upserts the FTS row's transcript column (summary side preserved,
        empty for a fresh row) so the entry is searchable by transcript
        before any summary exists.
        """
        entry = self._require_entry(entry_id)
        with self.write_transaction():
            values: dict[str, Any] = {
                "transcript_text": str(text),
                "transcript_words_json": dump_json(words or []),
                "transcript_model": str(model_id or ""),
                "transcript_status": "done",
                "transcript_error": None,
            }
            self._update_entry(entry_id, values)
            self._upsert_fts(
                entry_id, entry["user_id"], transcript=str(text)
            )
            self._clear_retry_attempts(entry_id, "transcript")
        return self._fresh_dict(entry_id)

    def record_transcript_error(
        self, entry_id: str, error: Any, *, max_attempts: int | None = None
    ) -> dict[str, Any]:
        """Record a transcription failure, counting attempts persistently.

        The status stays ``pending`` (retried on the next sweep) until
        ``max_attempts`` consecutive failures are reached, then becomes
        ``failed`` while keeping the error visible. ``max_attempts=None``
        preserves the legacy record-only behaviour.
        """
        entry = self._require_entry(entry_id)
        values: dict[str, Any] = {"transcript_error": str(error)}
        with self.write_transaction():
            attempts = self._bump_retry_attempt(entry["id"], "transcript")
            if max_attempts is not None and attempts >= int(max_attempts):
                values["transcript_status"] = "failed"
            self._update_entry(entry["id"], values)
        return self._fresh_dict(entry["id"])

    def mark_transcript_failed(self, entry_id: str, error: Any) -> dict[str, Any]:
        """Mark transcription ``failed`` with the recorded error."""
        self._require_entry(entry_id)
        with self.write_transaction():
            self._update_entry(
                entry_id,
                {"transcript_status": "failed", "transcript_error": str(error)},
            )
            self._clear_retry_attempts(entry_id, "transcript")
        return self._fresh_dict(entry_id)

    def mark_summary(
        self,
        entry_id: str,
        summary_json: Any,
        memory_ref: str | None,
        crisis_flag: bool | int,
    ) -> dict[str, Any]:
        """Persist the summary + memory ref + crisis flag; status ``done``.

        Upserts the FTS row's summary column with the flattened summary
        text, preserving the transcript side already indexed.
        """
        entry = self._require_entry(entry_id)
        with self.write_transaction():
            self._update_entry(
                entry_id,
                {
                    "summary_json": _summary_storage(summary_json),
                    "summary_memory_ref": memory_ref,
                    "crisis_flag": 1 if crisis_flag else 0,
                    "summary_status": "done",
                    "summary_error": None,
                },
            )
            self._upsert_fts(
                entry_id,
                entry["user_id"],
                summary=_summary_text(summary_json),
            )
            self._clear_retry_attempts(entry_id, "summary")
        return self._fresh_dict(entry_id)

    def record_summary_error(
        self, entry_id: str, error: Any, *, max_attempts: int | None = None
    ) -> dict[str, Any]:
        """Record a summary failure, counting attempts persistently.

        Same retry policy as :meth:`record_transcript_error`: pending
        until ``max_attempts`` then visibly ``failed`` with the error.
        """
        entry = self._require_entry(entry_id)
        values: dict[str, Any] = {"summary_error": str(error)}
        with self.write_transaction():
            attempts = self._bump_retry_attempt(entry["id"], "summary")
            if max_attempts is not None and attempts >= int(max_attempts):
                values["summary_status"] = "failed"
            self._update_entry(entry["id"], values)
        return self._fresh_dict(entry["id"])

    def mark_summary_failed(self, entry_id: str, error: Any) -> dict[str, Any]:
        """Mark the summary ``failed`` with the recorded error."""
        self._require_entry(entry_id)
        with self.write_transaction():
            self._update_entry(
                entry_id,
                {"summary_status": "failed", "summary_error": str(error)},
            )
            self._clear_retry_attempts(entry_id, "summary")
        return self._fresh_dict(entry_id)

    def set_entry_media(
        self,
        entry_id: str,
        audio_path: str | None = None,
        thumb_path: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Set the extracted audio / thumbnail paths (``None`` leaves unchanged)."""
        if audio_path is None:
            audio_path = kwargs.pop("audio", None)
        if thumb_path is None:
            thumb_path = kwargs.pop("thumb", None)
        self._require_entry(entry_id)
        values: dict[str, Any] = {}
        if audio_path is not None:
            values["audio_path"] = str(audio_path)
        if thumb_path is not None:
            values["thumb_path"] = str(thumb_path)
        if values:
            with self.write_transaction():
                self._update_entry(entry_id, values)
        return self._fresh_dict(entry_id)

    def pending_transcripts(
        self, *, limit: int = 5, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Oldest ``server_verified`` entries still awaiting transcription."""
        clauses = [
            "state = 'server_verified'",
            "transcript_status = 'pending'",
            "deleted_at IS NULL",
        ]
        params: list[Any] = []
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        params.append(_bounded_limit(limit, default=5))
        rows = self._all(
            f"SELECT * FROM {self.table} WHERE {' AND '.join(clauses)} "
            "ORDER BY captured_at ASC, id ASC LIMIT ?",
            params,
        )
        return [dict(row) for row in rows]

    def pending_summaries(
        self, *, limit: int = 5, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Oldest transcribed entries still awaiting a summary."""
        clauses = [
            "state = 'server_verified'",
            "transcript_status = 'done'",
            "summary_status = 'pending'",
            "deleted_at IS NULL",
        ]
        params: list[Any] = []
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        params.append(_bounded_limit(limit, default=5))
        rows = self._all(
            f"SELECT * FROM {self.table} WHERE {' AND '.join(clauses)} "
            "ORDER BY captured_at ASC, id ASC LIMIT ?",
            params,
        )
        return [dict(row) for row in rows]

    def _retryable_stage(
        self,
        *,
        stage: str,
        status_column: str,
        limit: int,
        user_id: str | None,
        retry_before: str | None,
        require_transcript_done: bool = False,
    ) -> list[dict[str, Any]]:
        clauses = [
            "e.state = 'server_verified'",
            f"e.{status_column} = 'failed'",
            "e.deleted_at IS NULL",
            "COALESCE(r.last_attempt_at, e.updated_at) <= ?",
        ]
        if require_transcript_done:
            clauses.append("e.transcript_status = 'done'")
        params: list[Any] = [stage, retry_before or _now()]
        if user_id is not None:
            clauses.append("e.user_id = ?")
            params.append(user_id)
        params.append(_bounded_limit(limit, default=5))
        rows = self._all(
            f"SELECT e.* FROM {self.table} e "
            "LEFT JOIN journal_retry_state r "
            "ON r.entry_id = e.id AND r.stage = ? "
            f"WHERE {' AND '.join(clauses)} "
            "ORDER BY e.captured_at ASC, e.id ASC LIMIT ?",
            params,
        )
        return [dict(row) for row in rows]

    def retryable_transcripts(
        self,
        *,
        limit: int = 5,
        user_id: str | None = None,
        retry_before: str | None = None,
    ) -> list[dict[str, Any]]:
        """Oldest visibly ``failed`` transcriptions due for another attempt."""
        return self._retryable_stage(
            stage="transcript",
            status_column="transcript_status",
            limit=limit,
            user_id=user_id,
            retry_before=retry_before,
        )

    def retryable_summaries(
        self,
        *,
        limit: int = 5,
        user_id: str | None = None,
        retry_before: str | None = None,
    ) -> list[dict[str, Any]]:
        """Oldest visibly ``failed`` summaries due for another attempt."""
        return self._retryable_stage(
            stage="summary",
            status_column="summary_status",
            limit=limit,
            user_id=user_id,
            retry_before=retry_before,
            require_transcript_done=True,
        )

    # -- search / on-this-day --------------------------------------------------

    def search(
        self, user_id: str, q: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Full-text search over transcript + summary for one user."""
        match = fts_any_query(q or "")
        if not match:
            return []
        rows = self._all(
            """
            SELECT e.* FROM journal_entries e
            JOIN journal_fts f ON f.entry_id = e.id
            WHERE journal_fts MATCH ? AND f.user_id = ?
              AND e.deleted_at IS NULL AND e.state != 'deleted'
            ORDER BY bm25(journal_fts), e.captured_at DESC
            LIMIT ?
            """,
            (match, user_id, _bounded_limit(limit)),
        )
        return [dict(row) for row in rows]

    def on_this_day(
        self,
        user_id: str,
        today_md: str,
        limit: int = 50,
        *,
        today: str | None = None,
    ) -> list[dict[str, Any]]:
        """Entries from this calendar day in past years (never this year).

        An entry's calendar day is its local day at capture: SQLite parses
        ``captured_at`` to a UTC instant, so shifting by the stored
        ``tz_offset_min`` recovers the local date a just-after-midnight
        entry belongs to (its UTC date is still yesterday). ``today`` is
        the device-supplied full local date (``YYYY-MM-DD``) and pins
        which year is "this year" near midnight at a year boundary;
        without it the server UTC year is the reference, as before.
        """
        if not _MD_RE.match(str(today_md or "")):
            raise ValueError("today_md must be MM-DD")
        params: list[Any] = [user_id, today_md]
        if today is not None:
            clean_today = str(today or "")
            if not _DATE_RE.match(clean_today):
                raise ValueError("today must be YYYY-MM-DD")
            try:
                parsed = datetime.strptime(clean_today, "%Y-%m-%d")
            except ValueError as exc:
                raise ValueError("today must be YYYY-MM-DD") from exc
            if parsed.strftime("%Y-%m-%d") != clean_today or clean_today[5:] != today_md:
                raise ValueError("today_md must match today")
            year_ref = "substr(?, 1, 4)"
            params.append(clean_today)
        else:
            year_ref = "strftime('%Y', 'now')"
        params.append(_bounded_limit(limit))
        local_shift = "printf('%+d minutes', COALESCE(tz_offset_min, 0))"
        rows = self._all(
            f"""
            SELECT * FROM journal_entries
            WHERE user_id = ? AND deleted_at IS NULL AND state != 'deleted'
              AND strftime('%m-%d', captured_at, {local_shift}) = ?
              AND strftime('%Y', captured_at, {local_shift}) < {year_ref}
            ORDER BY datetime(captured_at) DESC, captured_at DESC, id DESC
            LIMIT ?
            """,
            params,
        )
        return [dict(row) for row in rows]

    def recent_summary(self, user_id: str) -> dict[str, Any] | None:
        """Latest entry captured within the last 8 days, or ``None``.

        Backs the weekly card: the most recent entry (today's included)
        whose capture instant is no more than 8 days old. Deleted and
        foreign entries never qualify; ``captured_at`` is compared as an
        instant (``datetime()`` parses stored offsets to UTC), not as a
        string, so mixed-offset rows order correctly.
        """
        row = self._one(
            """
            SELECT * FROM journal_entries
            WHERE user_id = ? AND deleted_at IS NULL AND state != 'deleted'
              AND datetime(captured_at) >= datetime('now', '-8 days')
              AND datetime(captured_at) <= datetime('now')
            ORDER BY datetime(captured_at) DESC, captured_at DESC, id DESC
            LIMIT 1
            """,
            (user_id,),
        )
        return self._dict(row)

    # -- settings (key/value) --------------------------------------------------

    def get_settings(
        self, user_id: str, key: str | None = None
    ) -> dict[str, str] | str | None:
        """Return all of a user's settings, or one value by key."""
        if key is not None:
            row = self._one(
                "SELECT value FROM journal_settings WHERE user_id = ? AND key = ?",
                (user_id, key),
            )
            return None if row is None else str(row["value"])
        rows = self._all(
            "SELECT key, value FROM journal_settings WHERE user_id = ? ORDER BY key",
            (user_id,),
        )
        return {str(row["key"]): str(row["value"]) for row in rows}

    def set_settings(
        self,
        user_id: str,
        key_or_values: str | dict[str, Any],
        value: Any = None,
    ) -> dict[str, str]:
        """Upsert one setting or a mapping; returns the user's full settings."""
        if isinstance(key_or_values, dict):
            items: dict[str, Any] = dict(key_or_values)
        elif isinstance(key_or_values, str):
            if value is None:
                raise ValueError("set_settings with a key requires a value")
            items = {key_or_values: value}
        else:
            raise ValueError("set_settings expects a key or a mapping")  # noqa: TRY004
        with self.write_transaction():
            for key, item in items.items():
                if isinstance(item, (dict, list)):
                    stored = dump_json(item)
                elif item is None:
                    stored = ""
                else:
                    stored = str(item)
                self.conn.execute(
                    """
                    INSERT INTO journal_settings (user_id, key, value, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT (user_id, key)
                    DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (user_id, str(key), stored, _now()),
                )
        result = self.get_settings(user_id)
        return result if isinstance(result, dict) else {}

    # -- live bubbles ----------------------------------------------------------

    def append_bubbles(
        self,
        user_id: str,
        entry_id: str,
        bubbles: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Append live-helper bubbles to a user-scoped entry."""
        entry = self._require_entry(entry_id, user_id)
        saved: list[dict[str, Any]] = []
        with self.write_transaction():
            for bubble in bubbles:
                text = str(bubble.get("text") or "").strip()
                if not text:
                    raise ValueError("bubble text must not be empty")
                bubble_id = new_id("bub")
                self.conn.execute(
                    """
                    INSERT INTO journal_live_bubbles (
                        id, entry_id, user_id, category, text, engaged, pinned,
                        shown_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        bubble_id,
                        entry["id"],
                        entry["user_id"],
                        str(bubble.get("category") or ""),
                        text,
                        1 if bubble.get("engaged") else 0,
                        1 if bubble.get("pinned") else 0,
                        bubble.get("shown_at") or bubble.get("shownAt"),
                        _now(),
                    ),
                )
                saved.append(bubble_id)
        rows = self._all(
            "SELECT * FROM journal_live_bubbles WHERE entry_id = ? "
            "ORDER BY created_at, id",
            (entry["id"],),
        )
        by_id = {row["id"]: dict(row) for row in rows}
        return [by_id[bubble_id] for bubble_id in saved if bubble_id in by_id]

    def list_bubbles(
        self, *args: str, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        """List an entry's bubbles in arrival order (foreign reads as empty)."""
        if len(args) == 1:
            scoped_user, entry_id = user_id, args[0]
        elif len(args) == 2:
            scoped_user, entry_id = args[0], args[1]
        else:
            raise TypeError("list_bubbles expects (entry_id) or (user_id, entry_id)")
        if self._entry_row(entry_id, scoped_user) is None:
            return []
        rows = self._all(
            "SELECT * FROM journal_live_bubbles WHERE entry_id = ? "
            "ORDER BY created_at, id",
            (entry_id,),
        )
        return [dict(row) for row in rows]

    # -- offload / backup markers and candidates (Ruling 1) --------------------

    def _candidate_rows(
        self,
        condition: str,
        user_id: str | None,
        limit: int | None,
    ) -> list[dict[str, Any]]:
        clauses = [
            "state = 'server_verified'",
            "deleted_at IS NULL",
            condition,
        ]
        params: list[Any] = []
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        sql = (
            f"SELECT * FROM {self.table} WHERE {' AND '.join(clauses)} "
            "ORDER BY captured_at ASC, id ASC"
        )
        if limit is not None:
            sql += " LIMIT ?"
            params.append(_bounded_limit(limit, default=_MAX_LIMIT))
        rows = self._all(sql, params)
        return [dict(row) for row in rows]

    def offload_candidates(
        self, *, user_id: str | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """``server_verified`` entries not yet YouTube-offloaded, oldest first."""
        return self._candidate_rows("offloaded_at IS NULL", user_id, limit)

    def backup_candidates(
        self, *, user_id: str | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """``server_verified`` transcribed entries not yet backup-verified.

        Requires ``transcript_status='done'`` in addition: a bundle built
        for a pending entry would omit the transcript, yet read-back
        would still mark it verified and devices would clear their copies.
        """
        return self._candidate_rows(
            "backup_verified_at IS NULL AND transcript_status = 'done'",
            user_id,
            limit,
        )

    def offloaded_candidates(
        self, *, user_id: str | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """Entries already YouTube-offloaded, oldest first (prune listing).

        ``offloaded_at`` is the marker ``mark_offloaded`` stamps on verified
        upload, so this is its complement set to ``offload_candidates``;
        deleted entries are excluded. Same scoping shape as the other
        candidate listings.
        """
        clauses = ["deleted_at IS NULL", "offloaded_at IS NOT NULL"]
        params: list[Any] = []
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        sql = (
            f"SELECT * FROM {self.table} WHERE {' AND '.join(clauses)} "
            "ORDER BY captured_at ASC, id ASC"
        )
        if limit is not None:
            sql += " LIMIT ?"
            params.append(_bounded_limit(limit, default=_MAX_LIMIT))
        rows = self._all(sql, params)
        return [dict(row) for row in rows]

    def mark_offloaded(
        self,
        entry_id: str | None = None,
        video_id: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Record the verified YouTube video id and offload instant."""
        if video_id is None:
            video_id = kwargs.pop("youtube_video_id", None) or kwargs.pop(
                "youtube_id", None
            )
        if entry_id is None:
            entry_id = kwargs.pop("id", None)
        if not entry_id or not video_id:
            raise ValueError("mark_offloaded requires entry_id and video_id")
        self._require_entry(str(entry_id))
        with self.write_transaction():
            self._update_entry(
                str(entry_id),
                {"youtube_video_id": str(video_id), "offloaded_at": _now()},
            )
        return self._fresh_dict(str(entry_id))

    def set_youtube_video_id(
        self,
        entry_id: str,
        video_id: str,
        *,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        """Persist an uploaded YouTube id WITHOUT marking offloaded.

        The offload drain records the id immediately after insert,
        before polling processing to completion: if the drain crashes
        or times out, the next run finds the id, takes the verify-only
        path, and never re-uploads a duplicate. `offloaded_at` stays
        NULL until `mark_offloaded` stamps a processed+private verify.
        Strict signature: entry + video ids required positionally;
        `user_id=` scopes the lookup when given.
        """
        if not entry_id or not video_id:
            raise ValueError("set_youtube_video_id requires entry_id and video_id")
        if user_id is not None:
            self._require_entry(str(entry_id), user_id)
        else:
            self._require_entry(str(entry_id))
        with self.write_transaction():
            self._update_entry(
                str(entry_id), {"youtube_video_id": str(video_id)}
            )
        return self._fresh_dict(str(entry_id))

    def mark_backup_verified(self, entry_id: str) -> dict[str, Any]:
        """Stamp ``backup_verified_at`` after offsite read-back succeeds."""
        self._require_entry(entry_id)
        with self.write_transaction():
            self._update_entry(entry_id, {"backup_verified_at": _now()})
        return self._fresh_dict(entry_id)

    # -- tombstones / delete -----------------------------------------------------

    def _ensure_tombstone_locked(
        self, user_id: str, entry_id: str, kind: str, youtube_video_id: str | None
    ) -> dict[str, Any]:
        self.conn.execute(
            """
            INSERT OR IGNORE INTO journal_tombstones (
                id, user_id, entry_id, kind, state, youtube_video_id,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)
            """,
            (new_id("tomb"), user_id, entry_id, kind, youtube_video_id, _now(), _now()),
        )
        row = self._one(
            "SELECT * FROM journal_tombstones WHERE entry_id = ? AND kind = ?",
            (entry_id, kind),
        )
        return dict(self.require(row, "journal tombstone", (entry_id, kind)))

    def enqueue_tombstone(
        self, user_id: str, entry_id: str, kind: str
    ) -> dict[str, Any]:
        """Enqueue one offsite purge tombstone (idempotent per entry+kind)."""
        if kind not in JournalSettings.TOMBSTONE_KINDS:
            raise ValueError(
                f"kind must be one of: {', '.join(JournalSettings.TOMBSTONE_KINDS)}"
            )
        entry = self._require_entry(entry_id, user_id)
        with self.write_transaction():
            return self._ensure_tombstone_locked(
                user_id, entry_id, kind, entry["youtube_video_id"]
            )

    def pending_tombstones(
        self,
        *,
        user_id: str | None = None,
        kind: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Pending tombstones oldest first, optionally filtered by user/kind."""
        clauses = ["state = 'pending'"]
        params: list[Any] = []
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        sql = (
            "SELECT * FROM journal_tombstones "
            f"WHERE {' AND '.join(clauses)} ORDER BY created_at ASC, id ASC"
        )
        if limit is not None:
            sql += " LIMIT ?"
            params.append(_bounded_limit(limit, default=_MAX_LIMIT))
        rows = self._all(sql, params)
        return [dict(row) for row in rows]

    @staticmethod
    def _tombstone_id(tombstone_id: str | dict[str, Any]) -> str:
        if isinstance(tombstone_id, dict):
            return str(tombstone_id.get("id") or "")
        return str(tombstone_id)

    def mark_tombstone_done(
        self, tombstone_id: str | dict[str, Any]
    ) -> dict[str, Any] | None:
        """Mark a tombstone done (only call after verified completion)."""
        resolved = self._tombstone_id(tombstone_id)
        if not resolved:
            return None
        with self.write_transaction():
            self.conn.execute(
                "UPDATE journal_tombstones SET state = 'done', done_at = ?, "
                "updated_at = ? WHERE id = ?",
                (_now(), _now(), resolved),
            )
        row = self._one(
            "SELECT * FROM journal_tombstones WHERE id = ?", (resolved,)
        )
        return self._dict(row)

    def mark_tombstone_failed(
        self, tombstone_id: str | dict[str, Any], error: Any
    ) -> dict[str, Any] | None:
        """Record a tombstone failure; it stays pending for the next drain."""
        resolved = self._tombstone_id(tombstone_id)
        if not resolved:
            return None
        with self.write_transaction():
            self.conn.execute(
                "UPDATE journal_tombstones SET attempts = attempts + 1, "
                "last_error = ?, updated_at = ? WHERE id = ?",
                (str(error), _now(), resolved),
            )
        row = self._one(
            "SELECT * FROM journal_tombstones WHERE id = ?", (resolved,)
        )
        return self._dict(row)

    def delete_entry(
        self, user_id: str, entry_id: str
    ) -> dict[str, Any] | None:
        """Delete an entry everywhere server-side and enqueue tombstones.

        Segments, bubbles, and FTS rows are purged in the same transaction;
        the entry row is soft-deleted (state/deleted_at) with its content
        columns (transcript, summary, media paths) scrubbed, while the
        YouTube id and timestamps the tombstone drain needs are kept.
        Repeating the delete still retracts any journal memories leaked
        after the first delete (race guard) without duplicating
        tombstones; naming a foreign/missing id is a no-op.
        """
        with self.write_transaction():
            entry = self._entry_row(entry_id, user_id)
            if entry is None:
                return None
            owner = entry["user_id"]
            # Retract long-term memory BEFORE scrubbing the pointer:
            # every memory written from this entry (the stored
            # summary ref plus anything carrying its source_ref) must
            # stop influencing retrieval once the entry is deleted.
            # SQL mirror of MemoryService.retract (app/memory/service.py):
            # already-retracted rows are left untouched; otherwise the
            # prior status/valid_to are preserved for restore, valid_to
            # and retracted_at stamp the retraction instant, and the
            # audit trail records the previous status.
            #
            # This runs on EVERY delete call, including repeats on an
            # already-deleted entry (Ruling 10): a delete-vs-pipeline
            # race can leak a fresh journal:<id> memory after the first
            # delete scrubbed the row, and only a repeat delete can
            # retract it. Content scrubbing below stays first-delete-only.
            from app.audit import audit_safely

            memory_ids: set[str] = set()
            if entry["summary_memory_ref"]:
                memory_ids.add(str(entry["summary_memory_ref"]))
            for ref_row in self.conn.execute(
                "SELECT id FROM memories WHERE source_ref = ?",
                (f"journal:{entry_id}",),
            ).fetchall():
                memory_ids.add(str(ref_row[0]))
            retract_now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
            for memory_id in sorted(memory_ids):
                prior = self._one(
                    "SELECT id, status, valid_to, user_id FROM memories "
                    "WHERE id = ?",
                    (memory_id,),
                )
                if prior is None or prior["status"] == "retracted":
                    continue
                self.conn.execute(
                    "UPDATE memories SET status = 'retracted', valid_to = ?, "
                    "status_before_retract = ?, valid_to_before_retract = ?, "
                    "retracted_at = ?, updated_at = datetime('now'), "
                    "rev = rev + 1 WHERE id = ?",
                    (
                        retract_now,
                        prior["status"],
                        prior["valid_to"],
                        retract_now,
                        memory_id,
                    ),
                )
                audit_safely(
                    self.conn,
                    prior["user_id"],
                    "memory_retract",
                    memory_id,
                    {"previous_status": prior["status"]},
                )
            if entry["deleted_at"] is None:
                self.conn.execute(
                    "DELETE FROM journal_segments WHERE entry_id = ?", (entry_id,)
                )
                self.conn.execute(
                    "DELETE FROM journal_live_bubbles WHERE entry_id = ?",
                    (entry_id,),
                )
                fts_row = self._one(
                    "SELECT rowid FROM journal_fts WHERE entry_id = ?", (entry_id,)
                )
                if fts_row is not None:
                    self.conn.execute(
                        "DELETE FROM journal_fts WHERE rowid = ?",
                        (fts_row["rowid"],),
                    )
                self._update_entry(
                    entry_id,
                    {
                        "state": "deleted",
                        "deleted_at": _now(),
                        # Scrub content: a deleted entry keeps only the
                        # youtube id + timestamps the tombstone drain needs.
                        "transcript_text": "",
                        "transcript_words_json": "[]",
                        "transcript_model": "",
                        "transcript_path": None,
                        "summary_json": "{}",
                        "summary_memory_ref": None,
                        "audio_path": None,
                        "thumb_path": None,
                    },
                )
            for kind in JournalSettings.TOMBSTONE_KINDS:
                self._ensure_tombstone_locked(
                    owner, entry_id, kind, entry["youtube_video_id"]
                )
        return self._dict(self._entry_row(entry_id, user_id))


__all__ = ["JournalRepo"]

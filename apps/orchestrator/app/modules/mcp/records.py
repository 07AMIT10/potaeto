"""Record retrieval, listing and timeline queries for the MCP service."""

from __future__ import annotations

import sqlite3
from typing import Any

from app.modules.mcp.sources import (
    SourceStore,
    _clip_strings,
    _wearable_day_description,
    _wearable_day_metrics,
    flatten_json_text,
    iso_from_ms,
    json_list,
    json_obj,
)
from app.modules.mcp.text import clip, date_matches, local_date_bound

LIST_SOURCES: tuple[str, ...] = (
    "journal",
    "voice",
    "chat",
    "conversation",
    "message",
    "note",
    "memory",
    "movement",
    "place",
    "wearable_day",
    "wearable",
    "goal",
    "work",
    "paper",
    "pattern",
    "episode",
    "job",
)

GET_KIND_ORDER: tuple[str, ...] = (
    "journal",
    "voice",
    "conversation",
    "message",
    "note",
    "memory",
    "movement",
    "place",
    "wearable_day",
    "wearable",
    "goal",
    "work",
    "paper",
    "pattern",
    "episode",
    "job",
)

_KIND_TABLE: dict[str, tuple[str, str]] = {
    "journal": ("journal_entries", "id"),
    "voice": ("wearable_audio_clips", "id"),
    "conversation": ("conversations", "id"),
    "message": ("messages", "id"),
    "note": ("notes", "id"),
    "memory": ("memories", "id"),
    "movement": ("movement_sessions", "id"),
    "place": ("movement_places", "id"),
    "wearable_day": ("wearable_daily_rollups", "local_date"),
    "wearable": ("wearable_sessions", "id"),
    "goal": ("goals", "id"),
    "work": ("works", "id"),
    "paper": ("papers", "id"),
    "pattern": ("patterns", "id"),
    "episode": ("episodes", "id"),
    "job": ("jobs", "id"),
}

_KIND_ALIASES = {
    "chat": "chat",
    "voice": "voice",
    "wearable": "wearable",
    "voice_note": "voice",
    "voice_clip": "voice",
    "wearable_session": "wearable",
    "wearable_day": "wearable_day",
    "note": "note",
    "memory": "memory",
    "movement": "movement",
    "move": "movement",
    "place": "place",
    "goal": "goal",
    "work": "work",
    "book": "work",
    "paper": "paper",
    "pattern": "pattern",
    "episode": "episode",
    "job": "job",
    "journal": "journal",
    "conversation": "conversation",
    "message": "message",
}


class RecordNotFound(ValueError):
    """No record exists for the requested id/kind (or it is deleted)."""


class RecordStore(SourceStore):
    """SourceStore extension for get/list/timeline/overview."""

    # -- auto-detection -----------------------------------------------------

    def _has_row(self, table: str, column: str, record_id: str) -> bool:
        if not self.has_table(table):
            return False
        try:
            rows = self.adapter.rows(
                "potaeto",
                f"SELECT 1 AS present FROM {table} WHERE {column} = ? LIMIT 1",
                (record_id,),
            )
            return bool(rows)
        except sqlite3.Error:
            return False

    def detect_kind(self, record_id: str) -> str | None:
        rid = str(record_id or "").strip()
        if not rid:
            return None
        if len(rid) == 10 and rid[4] == "-" and rid[7] == "-":
            if self._has_row("wearable_daily_rollups", "local_date", rid):
                return "wearable_day"
            return None
        # Cheap prefix shortcuts for unambiguous ids, then full table scan.
        shortcuts = (
            ("wclip_", "voice", "wearable_audio_clips"),
            ("ws_", "wearable", "wearable_sessions"),
            ("plc_", "place", "movement_places"),
            ("act_", "movement", "movement_sessions"),
            ("note_", "note", "notes"),
            ("goal_", "goal", "goals"),
            ("mem_", "memory", "memories"),
            ("pat_", "pattern", "patterns"),
            ("ep_", "episode", "episodes"),
            ("job_", "job", "jobs"),
            ("c_", "conversation", "conversations"),
        )
        for prefix, kind, table in shortcuts:
            if rid.startswith(prefix) and self._has_row(table, "id", rid):
                return kind
        for kind in GET_KIND_ORDER:
            table, column = _KIND_TABLE[kind]
            if self._has_row(table, column, rid):
                return kind
        return None

    def _resolve_kind(self, record_id: str, kind: str | None) -> str:
        if kind is None:
            detected = self.detect_kind(record_id)
            if detected is None:
                raise RecordNotFound(f"record not found: {record_id}")
            return detected
        cleaned = str(kind).strip().lower()
        if cleaned == "chat":
            # Conversation vs message is determined by the id/table.
            if self._has_row("conversations", "id", record_id):
                return "conversation"
            if self._has_row("messages", "id", record_id):
                return "message"
            raise RecordNotFound(f"chat record not found: {record_id}")
        resolved = _KIND_ALIASES.get(cleaned)
        if resolved in ("chat", None):
            raise ValueError(
                f"unknown kind {kind!r}; supported: {', '.join(GET_KIND_ORDER)}"
            )
        if _KIND_TABLE.get(resolved) is None:
            raise ValueError(
                f"unknown kind {kind!r}; supported: {', '.join(GET_KIND_ORDER)}"
            )
        return resolved

    # -- get ----------------------------------------------------------------

    def get_record(
        self,
        record_id: str,
        kind: str | None = None,
        include: list[str] | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        rid = str(record_id or "").strip()
        if not rid:
            raise ValueError("id is required")
        kind_name = self._resolve_kind(rid, kind)
        fn = getattr(self, f"_get_{kind_name}")
        record = fn(rid, include or [], max(1, min(int(limit or 200), 500)))
        if record is None:
            raise RecordNotFound(f"{kind_name} record not found: {rid}")
        return {"kind": kind_name, "id": rid, "record": record}

    def _get_journal(
        self, entry_id: str, include: list[str], limit: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM journal_entries WHERE id = ? LIMIT 1",
            (entry_id,),
        )
        if not rows:
            return None
        row = rows[0]
        if row.get("deleted_at") or str(row.get("state") or "") == "deleted":
            return None
        summary = json_obj(row.get("summary_json"))
        words = json_list(row.get("transcript_words_json"))
        segments: list[dict[str, Any]] = []
        if self.has_table("journal_segments"):
            segments = self.adapter.rows(
                "potaeto",
                "SELECT id, seq, segment_id, sha256, nbytes, ext, path, acked_at, created_at "
                "FROM journal_segments WHERE entry_id = ? ORDER BY seq LIMIT 500",
                (entry_id,),
            )
        bubbles: list[dict[str, Any]] = []
        if self.has_table("journal_live_bubbles"):
            bubbles = self.adapter.rows(
                "potaeto",
                "SELECT id, category, text, engaged, pinned, shown_at, created_at "
                "FROM journal_live_bubbles WHERE entry_id = ? ORDER BY created_at LIMIT 100",
                (entry_id,),
            )
        linked_memories: list[dict[str, Any]] = []
        if self.has_table("memories"):
            linked_memories = self.adapter.rows(
                "potaeto",
                "SELECT id, content, kind, source, confidence, status, created_at "
                "FROM memories WHERE deleted = 0 AND status != 'retracted' AND source_ref LIKE ? ORDER BY created_at LIMIT 100",
                (f"%{entry_id}%",),
            )
        record = {
            "id": row.get("id"),
            "user_id": row.get("user_id"),
            "device_id": row.get("device_id"),
            "session_id": row.get("session_id"),
            "captured_at": row.get("captured_at"),
            "received_at": row.get("received_at"),
            "tz_offset_min": row.get("tz_offset_min"),
            "tz_name": row.get("tz_name"),
            "duration_sec": row.get("duration_sec"),
            "modality": row.get("modality"),
            "prompt_id": row.get("prompt_id"),
            "prompt_text": row.get("prompt_text"),
            "energy_1_10": row.get("energy_1_10"),
            "mood_1_5": row.get("mood_1_5"),
            "state": row.get("state"),
            "segment_count": row.get("segment_count"),
            "transcript_text": row.get("transcript_text"),
            "transcript_model": row.get("transcript_model"),
            "transcript_status": row.get("transcript_status"),
            "transcript_error": row.get("transcript_error"),
            "transcript_word_count": len(words),
            "summary": summary,
            "summary_text": flatten_json_text(summary),
            "summary_status": row.get("summary_status"),
            "summary_error": row.get("summary_error"),
            "crisis_flag": bool(row.get("crisis_flag")),
            "offloaded_at": row.get("offloaded_at"),
            "backup_verified_at": row.get("backup_verified_at"),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
            "rev": row.get("rev"),
            "segments": segments,
            "bubbles": bubbles,
            "linked_memories": linked_memories,
        }
        return record

    def _get_voice(
        self, clip_id: str, include: list[str], limit: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM wearable_audio_clips WHERE id = ? LIMIT 1",
            (clip_id,),
        )
        if not rows:
            return None
        row = dict(rows[0])
        note = None
        if row.get("note_id") and self.has_table("notes"):
            notes = self.adapter.rows(
                "potaeto",
                "SELECT * FROM notes WHERE id = ? AND deleted_at IS NULL LIMIT 1",
                (row["note_id"],),
            )
            if notes:
                n = dict(notes[0])
                n["tags"] = [str(t) for t in json_list(n.pop("tags_json", "[]"))]
                note = n
        chain: list[dict[str, Any]] = []
        if row.get("chain_id"):
            try:
                chain = self.adapter.rows(
                    "potaeto",
                    "SELECT id, part_index, is_final, duration_ms, captured_utc_ms, "
                    "created_at, transcript_status, note_id FROM wearable_audio_clips "
                    "WHERE chain_id = ? ORDER BY part_index, created_at LIMIT 50",
                    (row["chain_id"],),
                )
            except sqlite3.Error:
                chain = []
        if not chain:
            chain = [
                {
                    "id": row.get("id"),
                    "part_index": row.get("part_index"),
                    "is_final": row.get("is_final"),
                    "duration_ms": row.get("duration_ms"),
                    "captured_utc_ms": row.get("captured_utc_ms"),
                    "created_at": row.get("created_at"),
                    "transcript_status": row.get("transcript_status"),
                    "note_id": row.get("note_id"),
                }
            ]
        record = dict(row)
        record["note"] = note
        record["chain"] = chain
        return record

    def _get_conversation(
        self, conversation_id: str, include: list[str], limit: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM conversations WHERE id = ? AND deleted = 0 LIMIT 1",
            (conversation_id,),
        )
        if not rows:
            return None
        conv = dict(rows[0])
        total = 0
        messages: list[dict[str, Any]] = []
        if self.has_table("messages"):
            count_rows = self.adapter.rows(
                "potaeto",
                "SELECT COUNT(*) AS n FROM messages WHERE conversation_id = ? AND deleted = 0",
                (conversation_id,),
            )
            total = int(count_rows[0]["n"]) if count_rows else 0
            newest = self.adapter.rows(
                "potaeto",
                "SELECT id, seq, role, channel, content, meta_json, created_at, updated_at "
                "FROM messages WHERE conversation_id = ? AND deleted = 0 "
                "ORDER BY seq DESC LIMIT ?",
                (conversation_id, limit),
            )
            messages = list(reversed(newest))
            for msg in messages:
                msg["meta"] = json_obj(msg.pop("meta_json", "{}"))
        summary = ""
        if self.has_table("conversation_summaries"):
            srows = self.adapter.rows(
                "potaeto",
                "SELECT summary, last_message_id, updated_at FROM conversation_summaries "
                "WHERE conversation_id = ? LIMIT 1",
                (conversation_id,),
            )
            if srows:
                summary = str(srows[0].get("summary") or "")
        conv.update(
            {
                "id": conversation_id,
                "message_count": total,
                "messages_truncated": total > len(messages),
                "messages": messages,
                "summary": summary,
            }
        )
        return conv

    def _get_message(
        self, message_id: str, include: list[str], limit: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM messages WHERE id = ? AND deleted = 0 LIMIT 1",
            (message_id,),
        )
        if not rows:
            return None
        hit = dict(rows[0])
        hit["meta"] = json_obj(hit.pop("meta_json", "{}"))
        conversation = None
        if self.has_table("conversations"):
            crows = self.adapter.rows(
                "potaeto",
                "SELECT id, user_id, entity_id, title, created_at, updated_at "
                "FROM conversations WHERE id = ? LIMIT 1",
                (hit["conversation_id"],),
            )
            if crows:
                conversation = dict(crows[0])
        window: list[dict[str, Any]] = []
        if self.has_table("messages"):
            window = self.adapter.rows(
                "potaeto",
                "SELECT id, seq, role, channel, content, created_at FROM messages "
                "WHERE conversation_id = ? AND deleted = 0 AND seq BETWEEN ? AND ? "
                "ORDER BY seq",
                (
                    hit["conversation_id"],
                    int(hit.get("seq") or 0) - 3,
                    int(hit.get("seq") or 0) + 3,
                ),
            )
        hit["conversation"] = conversation
        hit["messages"] = window
        return hit

    def _get_note(
        self, note_id: str, include: list[str], limit: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM notes WHERE id = ? AND deleted_at IS NULL LIMIT 1",
            (note_id,),
        )
        if not rows:
            return None
        row = dict(rows[0])
        row["tags"] = [str(t) for t in json_list(row.pop("tags_json", "[]"))]
        return row

    def _get_memory(
        self, memory_id: str, include: list[str], limit: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM memories WHERE id = ? AND deleted = 0 AND status != 'retracted' LIMIT 1",
            (memory_id,),
        )
        if not rows:
            return None
        row = dict(rows[0])
        edges: list[dict[str, Any]] = []
        if self.has_table("memory_edges"):
            edges = self.adapter.rows(
                "potaeto",
                "SELECT from_id, to_id, kind FROM memory_edges "
                "WHERE from_id = ? OR to_id = ? ORDER BY from_id, to_id, kind LIMIT 200",
                (memory_id, memory_id),
            )
        row["edges"] = edges
        return row

    def _get_movement(
        self, session_id: str, include: list[str], limit: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM movement_sessions WHERE id = ? LIMIT 1",
            (session_id,),
        )
        if not rows:
            return None
        row = dict(rows[0])
        if str(row.get("status") or "") == "dismissed":
            return None
        place = None
        if row.get("place_id") and self.has_table("movement_places"):
            places = self.adapter.rows(
                "potaeto",
                "SELECT id, name, kind, lat_e7, lon_e7, radius_m FROM movement_places WHERE id = ? LIMIT 1",
                (row["place_id"],),
            )
            if places:
                p = places[0]
                place = {
                    "id": p["id"],
                    "name": p.get("name"),
                    "kind": p.get("kind"),
                    "lat": _coord_float(p.get("lat_e7")),
                    "lon": _coord_float(p.get("lon_e7")),
                    "radius_m": p.get("radius_m"),
                }
        events: list[dict[str, Any]] = []
        if self.has_table("movement_events"):
            events = self.adapter.rows(
                "potaeto",
                "SELECT seq, t_ms, kind, payload_json FROM movement_events "
                "WHERE session_id = ? ORDER BY seq LIMIT 500",
                (session_id,),
            )
            for event in events:
                event["payload"] = json_obj(event.pop("payload_json", "{}"))
        laps: list[dict[str, Any]] = []
        if self.has_table("movement_laps"):
            laps = self.adapter.rows(
                "potaeto",
                "SELECT idx, start_ms, end_ms, distance_m, duration_s, avg_hr, ascent_m "
                "FROM movement_laps WHERE session_id = ? ORDER BY idx LIMIT 500",
                (session_id,),
            )
        record = dict(row)
        record["place"] = place
        record["events"] = events
        record["laps"] = laps
        include_set = {str(item).strip().lower() for item in include}
        if include_set & {"route", "samples", "points"}:
            record["route"] = self._movement_route(session_id)
        return record

    def _movement_route(self, session_id: str) -> list[dict[str, Any]]:
        if not self.has_table("movement_samples"):
            return []
        try:
            count_rows = self.adapter.rows(
                "potaeto",
                "SELECT COUNT(*) AS n FROM movement_samples WHERE session_id = ?",
                (session_id,),
            )
            total = int(count_rows[0]["n"]) if count_rows else 0
            if total <= 0:
                return []
            if total <= 4000:
                samples = self.adapter.rows(
                    "potaeto",
                    "SELECT seq, t_ms, lat_e7, lon_e7, ele_m, accuracy_m, speed_mps, hr, cadence_spm "
                    "FROM movement_samples WHERE session_id = ? ORDER BY seq",
                    (session_id,),
                )
            else:
                # Stream a bounded evenly-spaced subset without reading every row.
                stride = max(1, total // 800)
                samples = self.adapter.rows(
                    "potaeto",
                    "SELECT seq, t_ms, lat_e7, lon_e7, ele_m, accuracy_m, speed_mps, hr, cadence_spm "
                    "FROM movement_samples WHERE session_id = ? AND (seq % ? = 0 OR seq = ?) "
                    "ORDER BY seq LIMIT 2000",
                    (session_id, stride, total - 1),
                )
            return _decimate_route(samples, max_points=400)
        except sqlite3.Error:
            return []

    def _get_place(
        self, place_id: str, include: list[str], limit: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM movement_places WHERE id = ? LIMIT 1",
            (place_id,),
        )
        if not rows:
            return None
        row = dict(rows[0])
        row["lat"] = _coord_float(row.get("lat_e7"))
        row["lon"] = _coord_float(row.get("lon_e7"))
        recent: list[dict[str, Any]] = []
        if self.has_table("movement_sessions"):
            recent = self.adapter.rows(
                "potaeto",
                "SELECT id, kind, status, started_at, distance_m, duration_s "
                "FROM movement_sessions WHERE place_id = ? AND COALESCE(status, '') != 'dismissed' "
                "ORDER BY started_at DESC LIMIT 10",
                (place_id,),
            )
        row["recent_sessions"] = recent
        row["recent_session_ids"] = [str(s["id"]) for s in recent]
        return row

    def _get_wearable_day(
        self, local_date: str, include: list[str], limit: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM wearable_daily_rollups WHERE local_date = ? ORDER BY tz_name LIMIT 1",
            (local_date,),
        )
        if not rows:
            return None
        row = dict(rows[0])
        body = json_obj(row.pop("body_json", "{}"))
        body = _slim_wearable_body(body)
        row["body"] = body
        row["metrics"] = _wearable_day_metrics({**rows[0]})
        row["id"] = local_date
        return row

    def _get_wearable(
        self, session_id: str, include: list[str], limit: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM wearable_sessions WHERE id = ? LIMIT 1",
            (session_id,),
        )
        if not rows:
            return None
        row = dict(rows[0])
        for key in ("streams_json", "manifest_json", "observed_json"):
            if key in row:
                parsed = json_obj(row.pop(key))
                row[key.removesuffix("_json")] = _clip_strings(parsed, 600)
        analytics = None
        if self.has_table("wearable_session_analytics"):
            arows = self.adapter.rows(
                "potaeto",
                "SELECT * FROM wearable_session_analytics WHERE session_id = ? LIMIT 1",
                (session_id,),
            )
            if arows:
                analytics = dict(arows[0])
                summary = json_obj(analytics.pop("summary_json", "{}"))
                analytics["summary"] = _slim_wearable_body(summary)
        clips: list[dict[str, Any]] = []
        if self.has_table("wearable_audio_clips"):
            clips = self.adapter.rows(
                "potaeto",
                "SELECT id, created_at, captured_utc_ms, duration_ms, transcript_status, "
                "note_id, transcript_text FROM wearable_audio_clips "
                "WHERE session_id = ? ORDER BY created_at, id LIMIT 100",
                (session_id,),
            )
            for c in clips:
                c["transcript_text"] = clip(c.get("transcript_text"), 2000)
        row["analytics"] = analytics
        row["audio_clips"] = clips
        return row

    def _get_goal(
        self, goal_id: str, include: list[str], limit: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM goals WHERE id = ? AND deleted_at IS NULL LIMIT 1",
            (goal_id,),
        )
        if not rows:
            return None
        row = dict(rows[0])
        row["milestones"] = self._goal_milestones(goal_id)
        row["progress"] = self._goal_progress(goal_id)
        return row

    def _get_work(
        self, work_id: str, include: list[str], limit: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM works WHERE id = ? AND deleted = 0 LIMIT 1",
            (work_id,),
        )
        if not rows:
            return None
        row = dict(rows[0])
        row["metadata"] = json_obj(row.pop("metadata_json", "{}"))
        progress = []
        if self.has_table("reading_progress"):
            progress = self.adapter.rows(
                "potaeto",
                "SELECT id, source, position_kind, position_value, chapter_no, percent, "
                "captured_at FROM reading_progress WHERE work_id = ? ORDER BY captured_at DESC LIMIT 100",
                (work_id,),
            )
        bookmarks = []
        if self.has_table("bookmarks"):
            bookmarks = self.adapter.rows(
                "potaeto",
                "SELECT id, chapter_id, position_seconds, label, note, created_at "
                "FROM bookmarks WHERE work_id = ? AND deleted = 0 ORDER BY position_seconds LIMIT 200",
                (work_id,),
            )
        chapters = []
        if self.has_table("chapters") and self.has_table("recordings"):
            chapters = self.adapter.rows(
                "potaeto",
                "SELECT c.id, c.chapter_no, c.title, c.start_seconds, c.end_seconds, "
                "c.duration_seconds, c.recording_id FROM chapters c "
                "JOIN recordings r ON r.id = c.recording_id WHERE r.work_id = ? "
                "ORDER BY c.chapter_no LIMIT 500",
                (work_id,),
            )
        listening = []
        if self.has_table("listening_progress"):
            try:
                listening = self.adapter.rows(
                    "potaeto",
                    "SELECT id, asset_id, chapter_id, position_seconds, duration_seconds, "
                    "finished, updated_at FROM listening_progress WHERE work_id = ? "
                    "ORDER BY updated_at DESC LIMIT 20",
                    (work_id,),
                )
            except sqlite3.Error:
                listening = []
        row["chapters"] = chapters
        row["progress"] = progress
        row["bookmarks"] = bookmarks
        row["listening_progress"] = listening
        return row

    def _get_paper(
        self, paper_id: str, include: list[str], limit: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM papers WHERE id = ? LIMIT 1",
            (paper_id,),
        )
        if not rows:
            return None
        row = dict(rows[0])
        meta = json_obj(row.pop("meta_json", "{}"))
        metadata = meta.get("metadata") if isinstance(meta.get("metadata"), dict) else {}
        abstract = str(
            metadata.get("abstract") or meta.get("abstract") or ""
        )
        explainers: list[dict[str, Any]] = []
        concepts: list[dict[str, Any]] = []
        if self.adapter.available("papers"):
            if self.has_table("paper_explainers", "papers"):
                try:
                    explainers = self.adapter.rows(
                        "papers",
                        "SELECT explainer_id, calibration_id, html_relpath, "
                        "public_html_relpath, qa_report_json, created_at, updated_at "
                        "FROM paper_explainers WHERE paper_id = ? ORDER BY updated_at DESC LIMIT 20",
                        (paper_id,),
                    )
                except sqlite3.Error:
                    explainers = []
            if self.has_table("nodes", "papers"):
                try:
                    concepts = self.adapter.rows(
                        "papers",
                        "SELECT node_id, node_type, layer, title, confidence "
                        "FROM nodes WHERE paper_id = ? ORDER BY layer, title LIMIT 60",
                        (paper_id,),
                    )
                except sqlite3.Error:
                    concepts = []
        row["title"] = row.get("title") or ""
        row["authors"] = [str(a) for a in json_list(row.pop("authors_json", "[]"))]
        row["abstract"] = abstract
        row["meta"] = _clip_strings(meta, 1600)
        row["explainers"] = explainers
        row["concepts"] = concepts
        return row

    def _get_pattern(
        self, pattern_id: str, include: list[str], limit: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM patterns WHERE id = ? LIMIT 1",
            (pattern_id,),
        )
        if not rows:
            return None
        row = dict(rows[0])
        row["signature"] = json_obj(row.pop("signature_json", "{}"))
        row["schedule"] = json_obj(row.pop("schedule_json", "{}"))
        row["episodes"] = self.get_recall_episodes(pattern_id)
        return row

    def _get_episode(
        self, episode_id: str, include: list[str], limit: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM episodes WHERE id = ? LIMIT 1",
            (episode_id,),
        )
        if not rows:
            return None
        row = dict(rows[0])
        row["signals"] = json_obj(row.pop("signals_json", "{}"))
        row["evidence"] = json_obj(row.pop("evidence_json", "{}"))
        row["date"] = iso_from_ms(row.get("start_ms"))
        pattern_name = None
        if row.get("pattern_id") and self.has_table("patterns"):
            prows = self.adapter.rows(
                "potaeto",
                "SELECT name FROM patterns WHERE id = ? LIMIT 1",
                (row["pattern_id"],),
            )
            if prows:
                pattern_name = prows[0].get("name")
        row["pattern_name"] = pattern_name
        return row

    def _get_job(
        self, job_id: str, include: list[str], limit: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM jobs WHERE id = ? LIMIT 1",
            (job_id,),
        )
        if not rows:
            return None
        row = dict(rows[0])
        row["workflow"] = json_obj(row.pop("workflow_json", "{}"))
        row["enabled"] = bool(row.get("enabled"))
        runs: list[dict[str, Any]] = []
        if self.has_table("job_runs"):
            runs = self.adapter.rows(
                "potaeto",
                "SELECT id, status, started_at, finished_at, error, output "
                "FROM job_runs WHERE job_id = ? ORDER BY finished_at DESC LIMIT 10",
                (job_id,),
            )
        row["runs"] = runs
        return row

    # -- list ---------------------------------------------------------------

    def list_source(
        self,
        source: str,
        *,
        since: str | None = None,
        until: str | None = None,
        status: str | None = None,
        kind: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        fn = getattr(self, f"_list_{source}", None)
        if fn is None:
            raise ValueError(f"unknown list source: {source}")
        if not self.has_table(_LIST_TABLES[source]):
            return {"items": [], "summary": None, "warnings": [f"source '{source}' unavailable"]}
        try:
            data = fn(since, until, status, kind, conversation_id)
        except sqlite3.Error:
            data = {"items": [], "summary": None}
        if isinstance(data, list):
            data = {"items": data, "summary": None}
        data.setdefault("items", [])
        data.setdefault("summary", None)
        data.setdefault("warnings", [])
        return data

    def _list_journal(self, since, until, status, kind, conversation_id):
        rows = self.adapter.rows(
            "potaeto",
            "SELECT id, captured_at, received_at, duration_sec, modality, prompt_text, "
            "transcript_text, summary_json, transcript_status, summary_status, segment_count "
            "FROM journal_entries WHERE deleted_at IS NULL AND state != 'deleted' "
            "ORDER BY captured_at DESC, id DESC LIMIT 2000",
        )
        items = []
        for row in rows:
            if not date_matches(row.get("captured_at"), since, until, tz_name=self.settings.user_tz):
                continue
            if (
                status
                and status != "all"
                and str(row.get("transcript_status") or "") != status
            ):
                continue
            if kind and str(row.get("modality") or "") != kind:
                continue
            summary_text = flatten_json_text(json_obj(row.get("summary_json")))
            items.append(
                {
                    "id": row["id"],
                    "captured_at": row.get("captured_at"),
                    "duration_sec": row.get("duration_sec"),
                    "modality": row.get("modality"),
                    "prompt_text": row.get("prompt_text"),
                    "transcript_status": row.get("transcript_status"),
                    "summary_status": row.get("summary_status"),
                    "segment_count": row.get("segment_count"),
                    "snippet": clip(row.get("transcript_text") or summary_text, 200),
                }
            )
        return {"items": items, "summary": None}

    def _list_voice(self, since, until, status, kind, conversation_id):
        has_notes = self.has_table("notes")
        join = (
            "LEFT JOIN notes n ON n.id = a.note_id AND n.deleted_at IS NULL"
            if has_notes
            else ""
        )
        cols = "n.title AS note_title" if has_notes else "NULL AS note_title"
        rows = self.adapter.rows(
            "potaeto",
            "SELECT a.id, a.session_id, a.duration_ms, a.created_at, a.captured_utc_ms, "
            "a.transcript_text, a.transcript_status, a.note_id, a.chain_id, a.part_index, "
            f"a.is_final, {cols} FROM wearable_audio_clips a {join} "
            "ORDER BY COALESCE(a.captured_utc_ms, 0) DESC, a.created_at DESC LIMIT 1000",
        )
        items = []
        for row in rows:
            date_value = (
                row.get("captured_utc_ms")
                if row.get("captured_utc_ms") is not None
                else row.get("created_at")
            )
            if not date_matches(
                date_value,
                since,
                until,
                epoch_ms=row.get("captured_utc_ms") is not None,
                tz_name=self.settings.user_tz,
            ):
                continue
            if (
                status
                and status != "all"
                and str(row.get("transcript_status") or "") != status
            ):
                continue
            items.append(
                {
                    "id": row["id"],
                    "title": row.get("note_title") or "Watch voice note",
                    "created_at": row.get("created_at"),
                    "captured_utc_ms": row.get("captured_utc_ms"),
                    "duration_ms": row.get("duration_ms"),
                    "transcript_status": row.get("transcript_status"),
                    "note_id": row.get("note_id"),
                    "session_id": row.get("session_id"),
                    "chain_id": row.get("chain_id"),
                    "part_index": row.get("part_index"),
                    "is_final": row.get("is_final"),
                    "snippet": clip(row.get("transcript_text"), 200),
                }
            )
        return {"items": items, "summary": None}

    def _list_chat(self, since, until, status, kind, conversation_id):
        rows = self.adapter.rows(
            "potaeto",
            "SELECT c.id, c.title, c.entity_id, c.created_at, c.updated_at, "
            "(SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id AND m.deleted = 0) "
            "AS message_count, "
            "(SELECT MAX(m.created_at) FROM messages m WHERE m.conversation_id = c.id "
            "AND m.deleted = 0) AS last_message_at "
            "FROM conversations c WHERE c.deleted = 0 "
            "ORDER BY c.updated_at DESC, c.id DESC LIMIT 500",
        )
        items = []
        for row in rows:
            if not date_matches(row.get("updated_at") or row.get("created_at"), since, until, tz_name=self.settings.user_tz):
                continue
            if conversation_id and str(row["id"]) != conversation_id:
                continue
            items.append(dict(row))
        return {"items": items, "summary": None}

    def _list_message(self, since, until, status, kind, conversation_id):
        clauses = ["m.deleted = 0"]
        params: list[Any] = []
        if conversation_id:
            clauses.append("m.conversation_id = ?")
            params.append(conversation_id)
        rows = self.adapter.rows(
            "potaeto",
            "SELECT m.id, m.seq, m.conversation_id, m.role, m.channel, m.content, "
            f"m.created_at, c.title AS conversation_title FROM messages m "
            "LEFT JOIN conversations c ON c.id = m.conversation_id "
            f"WHERE {' AND '.join(clauses)} ORDER BY m.created_at DESC, m.seq DESC LIMIT 5000",
            params,
        )
        items = []
        for row in rows:
            if not date_matches(row.get("created_at"), since, until, tz_name=self.settings.user_tz):
                continue
            if status and status != "all" and str(row.get("role") or "") != status:
                continue
            items.append(
                {
                    "id": row["id"],
                    "seq": row.get("seq"),
                    "conversation_id": row.get("conversation_id"),
                    "conversation_title": row.get("conversation_title"),
                    "role": row.get("role"),
                    "channel": row.get("channel"),
                    "created_at": row.get("created_at"),
                    "snippet": clip(row.get("content"), 220),
                }
            )
        return {"items": items, "summary": None}

    def _list_note(self, since, until, status, kind, conversation_id):
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM notes WHERE deleted_at IS NULL ORDER BY captured_at DESC, id DESC LIMIT 1000",
        )
        items = []
        for row in rows:
            if not date_matches(row.get("captured_at"), since, until, tz_name=self.settings.user_tz):
                continue
            if status and status != "all" and str(row.get("status") or "") != status:
                continue
            if kind and str(row.get("source") or "") != kind:
                continue
            tags = [str(t) for t in json_list(row.get("tags_json"))]
            items.append(
                {
                    "id": row["id"],
                    "title": row.get("title"),
                    "quote": clip(row.get("quote"), 200),
                    "body_snippet": clip(row.get("body"), 200),
                    "source": row.get("source"),
                    "status": row.get("status"),
                    "anchor_type": row.get("anchor_type"),
                    "anchor_id": row.get("anchor_id"),
                    "anchor_label": row.get("anchor_label"),
                    "tags": tags,
                    "captured_at": row.get("captured_at"),
                }
            )
        return {"items": items, "summary": None}

    def _list_memory(self, since, until, status, kind, conversation_id):
        rows = self.adapter.rows(
            "potaeto",
            "SELECT id, kind, content, source, source_ref, scope, status, confidence, "
            "user_confirmed, created_at, updated_at FROM memories WHERE deleted = 0 "
            "ORDER BY created_at DESC, id DESC LIMIT 2000",
        )
        items = []
        for row in rows:
            row_status = str(row.get("status") or "")
            if status is None:
                if row_status == "retracted":
                    continue
            elif status != "all" and row_status != status:
                continue
            if kind and str(row.get("kind") or "") != kind:
                continue
            if not date_matches(row.get("created_at"), since, until, tz_name=self.settings.user_tz):
                continue
            items.append(
                {
                    "id": row["id"],
                    "kind": row.get("kind"),
                    "source": row.get("source"),
                    "source_ref": row.get("source_ref"),
                    "scope": row.get("scope"),
                    "status": row.get("status"),
                    "confidence": row.get("confidence"),
                    "user_confirmed": bool(row.get("user_confirmed")),
                    "created_at": row.get("created_at"),
                    "snippet": clip(row.get("content"), 220),
                }
            )
        return {"items": items, "summary": None}

    def _list_movement(self, since, until, status, kind, conversation_id):
        has_places = self.has_table("movement_places")
        place_join = (
            "LEFT JOIN movement_places p ON p.id = s.place_id" if has_places else ""
        )
        place_name = "p.name AS place_name" if has_places else "NULL AS place_name"
        rows = self.adapter.rows(
            "potaeto",
            "SELECT s.id, s.kind, s.source, s.status, s.started_at, s.ended_at, "
            "s.duration_s, s.moving_s, s.distance_m, s.ascent_m, s.descent_m, s.steps, "
            "s.cadence_spm, s.confidence, s.place_id, s.route_label, s.note, "
            f"{place_name} FROM movement_sessions s {place_join} "
            "ORDER BY s.started_at DESC, s.id DESC LIMIT 2000",
        )
        items = []
        for row in rows:
            row_status = str(row.get("status") or "")
            if status is None:
                if row_status == "dismissed":
                    continue
            elif status != "all" and row_status != status:
                continue
            if kind and str(row.get("kind") or "") != kind:
                continue
            if not date_matches(row.get("started_at"), since, until, tz_name=self.settings.user_tz):
                continue
            items.append(
                {
                    "id": row["id"],
                    "kind": row.get("kind"),
                    "source": row.get("source"),
                    "status": row.get("status"),
                    "started_at": row.get("started_at"),
                    "ended_at": row.get("ended_at"),
                    "duration_s": row.get("duration_s"),
                    "distance_m": row.get("distance_m"),
                    "steps": row.get("steps"),
                    "place_id": row.get("place_id"),
                    "place_name": row.get("place_name"),
                    "route_label": row.get("route_label"),
                    "note": clip(row.get("note"), 200),
                }
            )
        total_distance = sum(float(i.get("distance_m") or 0) for i in items)
        total_duration = sum(float(i.get("duration_s") or 0) for i in items)
        by_kind: dict[str, int] = {}
        for item in items:
            key = str(item.get("kind") or "other")
            by_kind[key] = by_kind.get(key, 0) + 1
        summary = {
            "count": len(items),
            "distance_m": round(total_distance, 3),
            "duration_s": round(total_duration, 3),
            "by_kind": by_kind,
        }
        return {"items": items, "summary": summary}

    def _list_place(self, since, until, status, kind, conversation_id):
        if since or until:
            return {"items": [], "summary": None}
        rows = self.adapter.rows(
            "potaeto",
            "SELECT id, name, kind, lat_e7, lon_e7, radius_m FROM movement_places ORDER BY name",
        )
        items = []
        for row in rows:
            if kind and str(row.get("kind") or "") != kind:
                continue
            item = dict(row)
            item["lat"] = _coord_float(row.get("lat_e7"))
            item["lon"] = _coord_float(row.get("lon_e7"))
            items.append(item)
        return {"items": items, "summary": None}

    def _list_wearable_day(self, since, until, status, kind, conversation_id):
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM wearable_daily_rollups ORDER BY local_date DESC, tz_name LIMIT 1000",
        )
        since_date = local_date_bound(since, self.settings.user_tz)
        until_date = local_date_bound(until, self.settings.user_tz, end=True)
        items = []
        for row in rows:
            local_date = str(row.get("local_date") or "")
            if since_date and local_date < since_date:
                continue
            if until_date and local_date > until_date:
                continue
            metrics = _wearable_day_metrics(row)
            item = {
                "id": local_date,
                "local_date": local_date,
                "tz_name": row.get("tz_name"),
                "session_count": row.get("session_count"),
                "chunk_count": row.get("chunk_count"),
                "steps_delta": row.get("steps_delta"),
                "active_min": row.get("active_min"),
                "worn_min": row.get("worn_min"),
                "hr_mean": row.get("hr_mean"),
                "sleep_tst_min": row.get("sleep_tst_min"),
                "sleep_efficiency": row.get("sleep_efficiency"),
                "quality_tier": row.get("quality_tier"),
                "description": clip(_wearable_day_description(local_date, metrics), 240),
            }
            items.append(item)
        return {"items": items, "summary": None}

    def _list_wearable(self, since, until, status, kind, conversation_id):
        rows = self.adapter.rows(
            "potaeto",
            "SELECT id, device_id, device_pseudonym, app_version, firmware_fingerprint, "
            "profile, status, started_at, ended_at, battery_start, battery_end "
            "FROM wearable_sessions ORDER BY started_at DESC LIMIT 1000",
        )
        items = []
        for row in rows:
            if status and status != "all" and str(row.get("status") or "") != status:
                continue
            if kind and str(row.get("profile") or "") != kind:
                continue
            if not date_matches(row.get("started_at"), since, until, tz_name=self.settings.user_tz):
                continue
            items.append(dict(row))
        return {"items": items, "summary": None}

    def _list_goal(self, since, until, status, kind, conversation_id):
        rows = self.adapter.rows(
            "potaeto",
            "SELECT id, title, why, horizon, status, start_date, target_date, "
            "created_at, updated_at FROM goals WHERE deleted_at IS NULL "
            "ORDER BY updated_at DESC LIMIT 500",
        )
        items = []
        for row in rows:
            if status and status != "all" and str(row.get("status") or "") != status:
                continue
            if kind and str(row.get("horizon") or "") != kind:
                continue
            if not date_matches(row.get("updated_at") or row.get("created_at"), since, until, tz_name=self.settings.user_tz):
                continue
            item = dict(row)
            item["snippet"] = clip(row.get("why"), 200)
            items.append(item)
        return {"items": items, "summary": None}

    def _list_work(self, since, until, status, kind, conversation_id):
        rows = self.adapter.rows(
            "potaeto",
            "SELECT id, title, author, narrator, description, source, total_seconds, "
            "chapter_count, status, updated_at FROM works WHERE deleted = 0 "
            "ORDER BY updated_at DESC LIMIT 500",
        )
        items = []
        for row in rows:
            if status and status != "all" and str(row.get("status") or "") != status:
                continue
            if kind and str(row.get("source") or "") != kind:
                continue
            if not date_matches(row.get("updated_at"), since, until, tz_name=self.settings.user_tz):
                continue
            item = dict(row)
            item["snippet"] = clip(row.get("description"), 200)
            items.append(item)
        return {"items": items, "summary": None}

    def _list_paper(self, since, until, status, kind, conversation_id):
        rows = self.adapter.rows(
            "potaeto",
            "SELECT id, title, authors_json, source_kind, source_ref, status, meta_json, "
            "created_at, updated_at FROM papers ORDER BY created_at DESC LIMIT 500",
        )
        items = []
        for row in rows:
            if status and status != "all" and str(row.get("status") or "") != status:
                continue
            if kind and str(row.get("source_kind") or "") != kind:
                continue
            if not date_matches(row.get("created_at"), since, until, tz_name=self.settings.user_tz):
                continue
            meta = json_obj(row.get("meta_json"))
            metadata = meta.get("metadata") if isinstance(meta.get("metadata"), dict) else {}
            items.append(
                {
                    "id": row["id"],
                    "title": row.get("title"),
                    "authors": [str(a) for a in json_list(row.get("authors_json"))],
                    "status": row.get("status"),
                    "source_kind": row.get("source_kind"),
                    "source_ref": row.get("source_ref"),
                    "created_at": row.get("created_at"),
                    "updated_at": row.get("updated_at"),
                    "abstract_snippet": clip(
                        metadata.get("abstract") or meta.get("abstract"), 240
                    ),
                }
            )
        return {"items": items, "summary": None}

    def _list_pattern(self, since, until, status, kind, conversation_id):
        rows = self.adapter.rows(
            "potaeto",
            "SELECT id, name, scope, kind, status, confidence, occurrence_count, "
            "first_seen_ms, last_seen_ms, notes, updated_at FROM patterns "
            "ORDER BY last_seen_ms DESC LIMIT 1000",
        )
        items = []
        for row in rows:
            if status and status != "all" and str(row.get("status") or "") != status:
                continue
            if kind and str(row.get("kind") or "") != kind:
                continue
            if not date_matches(row.get("last_seen_ms"), since, until, epoch_ms=True, tz_name=self.settings.user_tz):
                continue
            item = dict(row)
            item["last_seen"] = iso_from_ms(row.get("last_seen_ms"))
            item["snippet"] = clip(row.get("notes"), 200)
            items.append(item)
        return {"items": items, "summary": None}

    def _list_episode(self, since, until, status, kind, conversation_id):
        rows = self.adapter.rows(
            "potaeto",
            "SELECT id, pattern_id, scope, kind, start_ms, end_ms, score, quality, "
            "status, notified_at, created_at FROM episodes ORDER BY start_ms DESC LIMIT 2000",
        )
        items = []
        for row in rows:
            if status and status != "all" and str(row.get("status") or "") != status:
                continue
            if kind and str(row.get("kind") or "") != kind:
                continue
            if not date_matches(row.get("start_ms"), since, until, epoch_ms=True, tz_name=self.settings.user_tz):
                continue
            item = dict(row)
            item["date"] = iso_from_ms(row.get("start_ms"))
            items.append(item)
        return {"items": items, "summary": None}

    def _list_job(self, since, until, status, kind, conversation_id):
        rows = self.adapter.rows(
            "potaeto",
            "SELECT id, name, schedule, timezone, enabled, last_run, next_run, "
            "workflow_json FROM jobs ORDER BY name",
        )
        items = []
        for row in rows:
            item = dict(row)
            item["enabled"] = bool(row.get("enabled"))
            item["workflow"] = json_obj(item.pop("workflow_json", "{}"))
            items.append(item)
        return {"items": items, "summary": None}

    # -- timeline -----------------------------------------------------------

    def timeline_source(
        self,
        source: str,
        since: str | None,
        until: str | None,
        order: str = "desc",
    ) -> list[dict[str, Any]]:
        if not self.has_table(_TIMELINE_TABLES.get(source, "")):
            return []
        direction = "ASC" if str(order).lower() == "asc" else "DESC"
        events: list[dict[str, Any]] = []
        if source == "journal":
            for row in self.adapter.rows(
                "potaeto",
                "SELECT id, captured_at, prompt_text, transcript_text, summary_json "
                "FROM journal_entries WHERE deleted_at IS NULL AND state != 'deleted' "
                f"ORDER BY captured_at {direction} LIMIT 5000",
            ):
                if not date_matches(row.get("captured_at"), since, until, tz_name=self.settings.user_tz):
                    continue
                summary_text = flatten_json_text(json_obj(row.get("summary_json")))
                events.append(
                    _event(
                        "journal",
                        row["id"],
                        row.get("captured_at"),
                        row.get("prompt_text") or "Journal entry",
                        clip(row.get("transcript_text") or summary_text, 220),
                    )
                )
        elif source == "voice":
            has_notes = self.has_table("notes")
            join = (
            "LEFT JOIN notes n ON n.id = a.note_id AND n.deleted_at IS NULL"
            if has_notes
            else ""
        )
            title = "n.title AS note_title" if has_notes else "NULL AS note_title"
            for row in self.adapter.rows(
                "potaeto",
                "SELECT a.id, a.created_at, a.captured_utc_ms, a.transcript_text, "
                f"{title} FROM wearable_audio_clips a {join} "
                f"ORDER BY COALESCE(a.captured_utc_ms, 0) {direction} LIMIT 5000",
            ):
                date_value = (
                    row.get("captured_utc_ms")
                    if row.get("captured_utc_ms") is not None
                    else row.get("created_at")
                )
                if not date_matches(
                    date_value,
                    since,
                    until,
                    epoch_ms=row.get("captured_utc_ms") is not None,
                    tz_name=self.settings.user_tz,
                ):
                    continue
                date_str = (
                    iso_from_ms(row.get("captured_utc_ms"))
                    if row.get("captured_utc_ms") is not None
                    else row.get("created_at")
                )
                events.append(
                    _event(
                        "voice",
                        row["id"],
                        date_str,
                        row.get("note_title") or "Watch voice note",
                        clip(row.get("transcript_text"), 220),
                    )
                )
        elif source == "chat":
            for row in self.adapter.rows(
                "potaeto",
                "SELECT m.id, m.role, m.content, m.created_at, c.title AS conversation_title "
                "FROM messages m LEFT JOIN conversations c ON c.id = m.conversation_id "
                "WHERE m.deleted = 0 AND COALESCE(c.deleted, 0) = 0 "
                f"ORDER BY m.created_at {direction} LIMIT 5000",
            ):
                if not date_matches(row.get("created_at"), since, until, tz_name=self.settings.user_tz):
                    continue
                title = f"{row.get('role') or 'message'} · {row.get('conversation_title') or 'chat'}"
                events.append(
                    _event("chat", row["id"], row.get("created_at"), title, clip(row.get("content"), 220))
                )
        elif source == "note":
            for row in self.adapter.rows(
                "potaeto",
                "SELECT id, title, quote, body, captured_at FROM notes "
                f"WHERE deleted_at IS NULL ORDER BY captured_at {direction} LIMIT 5000",
            ):
                if not date_matches(row.get("captured_at"), since, until, tz_name=self.settings.user_tz):
                    continue
                events.append(
                    _event(
                        "note",
                        row["id"],
                        row.get("captured_at"),
                        row.get("title") or "Note",
                        clip(row.get("quote") or row.get("body"), 220),
                    )
                )
        elif source == "movement":
            has_places = self.has_table("movement_places")
            join = "LEFT JOIN movement_places p ON p.id = s.place_id" if has_places else ""
            pname = "p.name AS place_name" if has_places else "NULL AS place_name"
            for row in self.adapter.rows(
                "potaeto",
                "SELECT s.id, s.kind, s.started_at, s.distance_m, s.duration_s, "
                f"s.route_label, s.note, s.status, {pname} FROM movement_sessions s {join} "
                f"WHERE COALESCE(s.status, '') != 'dismissed' ORDER BY s.started_at {direction} LIMIT 5000",
            ):
                if not date_matches(row.get("started_at"), since, until, tz_name=self.settings.user_tz):
                    continue
                title = row.get("route_label") or row.get("place_name") or str(row.get("kind") or "movement")
                summary = (
                    f"{row.get('kind')} {float(row.get('distance_m') or 0):.0f} m "
                    f"{int(float(row.get('duration_s') or 0))} s"
                )
                if row.get("note"):
                    summary += f" · {clip(row.get('note'), 120)}"
                events.append(_event("movement", row["id"], row.get("started_at"), title, summary))
        elif source == "wearable_day":
            since_date = since[:10] if since else None
            until_date = until[:10] if until else None
            for row in self.adapter.rows(
                "potaeto",
                f"SELECT * FROM wearable_daily_rollups ORDER BY local_date {direction} LIMIT 5000",
            ):
                local_date = str(row.get("local_date") or "")
                if since_date and local_date < since_date:
                    continue
                if until_date and local_date > until_date:
                    continue
                metrics = _wearable_day_metrics(row)
                events.append(
                    _event(
                        "wearable_day",
                        local_date,
                        local_date,
                        f"Wearable day {local_date}",
                        clip(_wearable_day_description(local_date, metrics), 220),
                    )
                )
        elif source == "memory":
            for row in self.adapter.rows(
                "potaeto",
                "SELECT id, kind, content, created_at FROM memories "
                f"WHERE deleted = 0 AND status != 'retracted' ORDER BY created_at {direction} LIMIT 50000",
            ):
                if not date_matches(row.get("created_at"), since, until, tz_name=self.settings.user_tz):
                    continue
                events.append(
                    _event(
                        "memory",
                        row["id"],
                        row.get("created_at"),
                        f"{str(row.get('kind') or 'fact').capitalize()} memory",
                        clip(row.get("content"), 220),
                    )
                )
        elif source == "goal":
            for row in self.adapter.rows(
                "potaeto",
                "SELECT id, title, why, updated_at, created_at FROM goals "
                f"WHERE deleted_at IS NULL ORDER BY updated_at {direction} LIMIT 5000",
            ):
                updated = row.get("updated_at") or row.get("created_at")
                if not date_matches(updated, since, until, tz_name=self.settings.user_tz):
                    continue
                events.append(
                    _event("goal", row["id"], updated, row.get("title") or "Goal", clip(row.get("why"), 220))
                )
        elif source == "work":
            for row in self.adapter.rows(
                "potaeto",
                "SELECT id, title, description, updated_at FROM works "
                f"WHERE deleted = 0 ORDER BY updated_at {direction} LIMIT 5000",
            ):
                if not date_matches(row.get("updated_at"), since, until, tz_name=self.settings.user_tz):
                    continue
                events.append(
                    _event(
                        "work",
                        row["id"],
                        row.get("updated_at"),
                        row.get("title") or "Work",
                        clip(row.get("description"), 220),
                    )
                )
        elif source == "paper":
            for row in self.adapter.rows(
                "potaeto",
                "SELECT id, title, meta_json, created_at FROM papers "
                f"ORDER BY created_at {direction} LIMIT 5000",
            ):
                if not date_matches(row.get("created_at"), since, until, tz_name=self.settings.user_tz):
                    continue
                meta = json_obj(row.get("meta_json"))
                metadata = meta.get("metadata") if isinstance(meta.get("metadata"), dict) else {}
                events.append(
                    _event(
                        "paper",
                        row["id"],
                        row.get("created_at"),
                        row.get("title") or "Paper",
                        clip(metadata.get("abstract") or meta.get("abstract"), 220),
                    )
                )
        elif source == "pattern":
            for row in self.adapter.rows(
                "potaeto",
                "SELECT id, name, notes, kind, last_seen_ms FROM patterns "
                f"ORDER BY last_seen_ms {direction} LIMIT 5000",
            ):
                if not date_matches(row.get("last_seen_ms"), since, until, epoch_ms=True, tz_name=self.settings.user_tz):
                    continue
                events.append(
                    _event(
                        "pattern",
                        row["id"],
                        iso_from_ms(row.get("last_seen_ms")),
                        row.get("name") or "Unnamed pattern",
                        clip(row.get("notes") or row.get("kind"), 220),
                    )
                )
        return events


_LIST_TABLES: dict[str, str] = {
    "journal": "journal_entries",
    "voice": "wearable_audio_clips",
    "chat": "conversations",
    "conversation": "conversations",
    "message": "messages",
    "note": "notes",
    "memory": "memories",
    "movement": "movement_sessions",
    "place": "movement_places",
    "wearable_day": "wearable_daily_rollups",
    "wearable": "wearable_sessions",
    "goal": "goals",
    "work": "works",
    "paper": "papers",
    "pattern": "patterns",
    "episode": "episodes",
    "job": "jobs",
}

_TIMELINE_TABLES: dict[str, str] = {
    "journal": "journal_entries",
    "voice": "wearable_audio_clips",
    "chat": "messages",
    "note": "notes",
    "movement": "movement_sessions",
    "wearable_day": "wearable_daily_rollups",
    "memory": "memories",
    "goal": "goals",
    "work": "works",
    "paper": "papers",
    "pattern": "patterns",
}


def _event(source: str, record_id: Any, date: Any, title: Any, summary: Any) -> dict[str, Any]:
    return {
        "source": source,
        "id": str(record_id),
        "date": date,
        "title": str(title or ""),
        "summary": str(summary or ""),
    }


def _coord_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return round(float(value) / 1e7, 7)
    except (TypeError, ValueError):
        return None


def _decimate_route(samples: list[dict[str, Any]], max_points: int = 400) -> list[dict[str, Any]]:
    if len(samples) <= max_points:
        chosen = samples
    else:
        step = (len(samples) - 1) / (max_points - 1)
        seen: set[int] = set()
        chosen = []
        for i in range(max_points):
            idx = round(i * step)
            if idx not in seen:
                seen.add(idx)
                chosen.append(samples[idx])
    out: list[dict[str, Any]] = []
    for row in chosen:
        out.append(
            {
                "seq": row.get("seq"),
                "t_ms": row.get("t_ms"),
                "lat": _coord_float(row.get("lat_e7")),
                "lon": _coord_float(row.get("lon_e7")),
                "ele_m": row.get("ele_m"),
                "accuracy_m": row.get("accuracy_m"),
                "speed_mps": row.get("speed_mps"),
                "hr": row.get("hr"),
                "cadence_spm": row.get("cadence_spm"),
            }
        )
    return out


def _slim_wearable_body(body: dict[str, Any]) -> dict[str, Any]:
    """Drop huge nested series/date maps from wearable JSON blobs."""
    drop = {
        "series",
        "by_date",
        "body_by_date",
        "sleep_by_wake_date",
        "markers",
        "dark_windows",
    }
    out: dict[str, Any] = {}
    for key, value in body.items():
        if key in drop:
            continue
        if isinstance(value, dict):
            out[key] = _clip_strings(
                {
                    k: v
                    for k, v in value.items()
                    if k not in {"series", "by_date", "body_by_date", "markers"}
                },
                500,
            )
        elif isinstance(value, list):
            out[key] = _clip_strings(value[:20], 300)
        else:
            out[key] = clip(value, 800) if isinstance(value, str) else value
    return out

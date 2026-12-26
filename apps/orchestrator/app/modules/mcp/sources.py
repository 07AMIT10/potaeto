"""Source-specific read-only queries for the Potaeto MCP context server.

Each source owns its SQL, filtering, hit normalization and recall-context
shape. Missing tables are tolerated (callers skip unavailable sources) so an
older or partial database never crashes a search.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime
from typing import Any

from app.modules.mcp.config import McpSettings
from app.modules.mcp.db import DatabaseAdapter
from app.modules.mcp.text import (
    QueryTerms,
    clip,
    date_matches,
    local_date_bound,
    parse_stored_dt,
    snippet,
    sql_time_filter,
    term_hits,
)

SUPPORTED_SOURCES: tuple[str, ...] = (
    "journal",
    "voice",
    "chat",
    "note",
    "memory",
    "movement",
    "place",
    "wearable_day",
    "goal",
    "work",
    "paper",
    "pattern",
)

SOURCE_WEIGHTS: dict[str, float] = {
    "journal": 1.0,
    "voice": 1.0,
    "note": 0.95,
    "chat": 0.88,
    "memory": 0.82,
    "movement": 0.80,
    "goal": 0.80,
    "paper": 0.72,
    "work": 0.70,
    "wearable_day": 0.65,
    "pattern": 0.65,
    "place": 0.55,
}

REQUIRED_TABLE: dict[str, str] = {
    "journal": "journal_entries",
    "voice": "wearable_audio_clips",
    "chat": "messages",
    "note": "notes",
    "memory": "memories",
    "movement": "movement_sessions",
    "place": "movement_places",
    "wearable_day": "wearable_daily_rollups",
    "goal": "goals",
    "work": "works",
    "paper": "papers",
    "pattern": "patterns",
}


def json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def flatten_json_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        stripped = value.strip()
        if stripped[:1] in ("{", "["):
            try:
                return flatten_json_text(json.loads(stripped))
            except (TypeError, ValueError):
                return value
        return value
    if isinstance(value, dict):
        return " ".join(
            text for item in value.values() if (text := flatten_json_text(item))
        )
    if isinstance(value, (list, tuple)):
        return " ".join(text for item in value if (text := flatten_json_text(item)))
    return str(value)


def iso_from_ms(value: Any) -> str | None:
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    try:
        return datetime.fromtimestamp(num / 1000.0, tz=UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _sort_key(hit: dict[str, Any]) -> tuple[float, datetime]:
    dt = parse_stored_dt(hit.get("date")) or datetime.min.replace(tzinfo=UTC)
    return (float(hit.get("score") or 0.0), dt)


def _match_score(texts: list[str], tokens: QueryTerms, mode: str) -> tuple[bool, float]:
    """Score LIKE/Python sources against tokenized query terms."""
    combined = " ".join(str(t or "") for t in texts).casefold()
    if tokens.empty:
        return False, 0.0
    terms = tokens.terms
    phrases = tokens.phrases

    def contains(term: str) -> bool:
        if len(term) <= 2:
            return bool(re.search(rf"(?<!\w){re.escape(term)}(?!\w)", combined))
        return term in combined

    term_hit_count = sum(1 for t in terms if contains(t))
    phrase_hit_count = 0
    for phrase in phrases:
        phrase_words = [
            _normalize_match_word(w) for w in re.findall(r"[^\W_]+", phrase.casefold())
        ]
        phrase_words = [w for w in phrase_words if w]
        if phrase_words and all(contains(w) for w in phrase_words):
            phrase_hit_count += 1
        elif not phrase_words and phrase.casefold() in combined:
            phrase_hit_count += 1
    if mode == "all":
        if terms and term_hit_count != len(terms):
            return False, 0.0
        if phrases and phrase_hit_count != len(phrases):
            return False, 0.0
        if not terms and not phrases:
            return False, 0.0
    else:
        if term_hit_count == 0 and phrase_hit_count == 0:
            return False, 0.0
    occurrences = sum(
        min(len(re.findall(rf"(?<!\w){re.escape(t)}(?!\w)", combined)) if len(t) <= 2 else combined.count(t), 5)
        for t in terms
    )
    score = term_hit_count * 10.0 + phrase_hit_count * 20.0 + occurrences * 0.25
    return True, score


def _normalize_match_word(word: str) -> str:
    cleaned = str(word or "").lower()
    if cleaned.endswith("'s") and len(cleaned) > 2:
        cleaned = cleaned[:-2]
    return cleaned


class SourceStore:
    """Read-only source queries bound to one DatabaseAdapter."""

    def __init__(self, adapter: DatabaseAdapter, settings: McpSettings) -> None:
        self.adapter = adapter
        self.settings = settings

    # -- availability -------------------------------------------------------

    def has_table(self, table: str, database: str = "potaeto") -> bool:
        return self.adapter.table_exists(database, table)

    def source_available(self, source: str) -> bool:
        table = REQUIRED_TABLE.get(source)
        if table is None:
            return False
        if source == "voice" and not self.has_table("wearable_audio_clips"):
            return False
        return self.has_table(table)

    # -- unified search -----------------------------------------------------

    def search_source(
        self,
        source: str,
        tokens: QueryTerms,
        since: str | None,
        until: str | None,
        limit: int,
        mode: str,
    ) -> list[dict[str, Any]]:
        if not self.source_available(source):
            return []
        fn = getattr(self, f"_search_{source}", None)
        if fn is None:
            return []
        try:
            hits = fn(tokens, since, until, limit, mode)
        except sqlite3.Error:
            return []
        hits.sort(key=_sort_key, reverse=True)
        return hits[:limit]

    # -- journal ------------------------------------------------------------

    def _search_journal(
        self,
        tokens: QueryTerms,
        since: str | None,
        until: str | None,
        limit: int,
        mode: str,
    ) -> list[dict[str, Any]]:
        fts_expr = build_fts_query_safe(tokens, mode)
        time_sql, time_params = sql_time_filter("j.captured_at", since, until, tz_name=self.settings.user_tz)
        extra = f" AND {time_sql}" if time_sql else ""
        rows: list[dict[str, Any]] = []
        if fts_expr and self.has_table("journal_fts"):
            sql = (
                "SELECT j.id, j.captured_at, j.prompt_text, j.transcript_text, "
                "j.summary_json, j.transcript_status, j.summary_status, j.modality, "
                "j.duration_sec, bm25(journal_fts) AS rank "
                "FROM journal_fts JOIN journal_entries j ON j.id = journal_fts.entry_id "
                "WHERE journal_fts MATCH ? AND j.deleted_at IS NULL AND j.state != 'deleted' "
                f"{extra} ORDER BY rank LIMIT ?"
            )
            try:
                rows = self.adapter.rows(
                    "potaeto", sql, [fts_expr, *time_params, limit]
                )
            except sqlite3.Error:
                rows = []
        if not rows:
            return self._scan_journal(tokens, since, until, limit, mode)[:limit]
        out: list[dict[str, Any]] = []
        for row in rows:
            transcript = str(row.get("transcript_text") or "")
            summary = json_obj(row.get("summary_json"))
            summary_text = flatten_json_text(summary)
            prompt = str(row.get("prompt_text") or "")
            combined = f"{transcript} {summary_text} {prompt} {row.get('modality') or ''}"
            if mode == "all":
                ok, _ = _match_score([combined], tokens, "all")
                if not ok:
                    continue
            approx = float(row.get("rank") or 0.0)
            score = (-approx) + term_hits(combined, tokens.words) * 0.01
            source_text = (
                transcript
                if term_hits(transcript, tokens.words)
                else summary_text or transcript
            )
            out.append(
                {
                    "source": "journal",
                    "id": str(row["id"]),
                    "title": prompt or _first_line(summary_text or transcript) or "Journal entry",
                    "date": row.get("captured_at"),
                    "score": score,
                    "snippet": snippet(source_text, tokens, width=240),
                    "meta": {
                        "modality": row.get("modality"),
                        "duration_sec": row.get("duration_sec"),
                        "transcript_status": row.get("transcript_status"),
                        "summary_status": row.get("summary_status"),
                    },
                }
            )
        return out

    def _scan_journal(
        self,
        tokens: QueryTerms,
        since: str | None,
        until: str | None,
        limit: int,
        mode: str,
    ) -> list[dict[str, Any]]:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT id, captured_at, prompt_text, transcript_text, summary_json, "
            "transcript_status, summary_status, modality, duration_sec "
            "FROM journal_entries WHERE deleted_at IS NULL AND state != 'deleted' "
            "ORDER BY captured_at DESC LIMIT 5000",
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            if not date_matches(row.get("captured_at"), since, until, tz_name=self.settings.user_tz):
                continue
            transcript = str(row.get("transcript_text") or "")
            summary_text = flatten_json_text(json_obj(row.get("summary_json")))
            prompt = str(row.get("prompt_text") or "")
            modality = str(row.get("modality") or "")
            ok, score = _match_score(
                [transcript, summary_text, prompt, modality], tokens, mode
            )
            if not ok:
                continue
            source_text = (
                transcript
                if term_hits(transcript, tokens.words)
                else summary_text or transcript or prompt
            )
            out.append(
                {
                    "source": "journal",
                    "id": str(row["id"]),
                    "title": prompt or _first_line(summary_text or transcript) or "Journal entry",
                    "date": row.get("captured_at"),
                    "score": score,
                    "snippet": snippet(source_text, tokens, width=240),
                    "meta": {
                        "modality": row.get("modality"),
                        "duration_sec": row.get("duration_sec"),
                        "transcript_status": row.get("transcript_status"),
                        "summary_status": row.get("summary_status"),
                    },
                }
            )
            if len(out) >= limit:
                break
        return out

    # -- voice notes (wearable audio clips) ---------------------------------

    def _search_voice(
        self,
        tokens: QueryTerms,
        since: str | None,
        until: str | None,
        limit: int,
        mode: str,
    ) -> list[dict[str, Any]]:
        join_notes = self.has_table("notes")
        if join_notes:
            sql = (
                "SELECT a.id, a.session_id, a.duration_ms, a.sample_rate, a.created_at, "
                "a.captured_utc_ms, a.transcript_text, a.transcript_status, a.note_id, "
                "a.chain_id, a.part_index, a.is_final, n.title AS note_title, "
                "n.quote AS note_quote, n.body AS note_body, n.deleted_at AS note_deleted_at "
                "FROM wearable_audio_clips a LEFT JOIN notes n ON n.id = a.note_id "
                "ORDER BY COALESCE(a.captured_utc_ms, 0) DESC, a.created_at DESC LIMIT 5000"
            )
        else:
            sql = (
                "SELECT id, session_id, duration_ms, sample_rate, created_at, "
                "captured_utc_ms, transcript_text, transcript_status, note_id, "
                "chain_id, part_index, is_final FROM wearable_audio_clips "
                "ORDER BY COALESCE(captured_utc_ms, 0) DESC, created_at DESC LIMIT 5000"
            )
        rows = self.adapter.rows("potaeto", sql)
        out: list[dict[str, Any]] = []
        for row in rows:
            note_deleted = bool(row.get("note_deleted_at"))
            transcript = str(row.get("transcript_text") or "")
            note_title = "" if note_deleted else str(row.get("note_title") or "")
            note_quote = "" if note_deleted else str(row.get("note_quote") or "")
            note_body = "" if note_deleted else str(row.get("note_body") or "")
            status = str(row.get("transcript_status") or "")
            ok, score = _match_score(
                [transcript, note_title, note_quote, note_body, status], tokens, mode
            )
            if not ok:
                continue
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
            text = transcript or note_quote or note_body
            snippet_candidates = [
                transcript, note_title, note_quote, note_body, status
            ]
            snippet_text = next(
                (c for c in snippet_candidates if c and term_hits(c, tokens.words)),
                text or f"transcript {status}",
            )
            out.append(
                {
                    "source": "voice",
                    "id": str(row["id"]),
                    "title": note_title or _first_line(text) or "Watch voice note",
                    "date": date_str,
                    "score": score,
                    "snippet": snippet(snippet_text, tokens, width=240),
                    "meta": {
                        "duration_ms": row.get("duration_ms"),
                        "transcript_status": row.get("transcript_status"),
                        "note_id": row.get("note_id"),
                        "session_id": row.get("session_id"),
                        "chain_id": row.get("chain_id"),
                        "part_index": row.get("part_index"),
                        "is_final": row.get("is_final"),
                    },
                }
            )
        return out

    # -- chats --------------------------------------------------------------

    def _search_chat(
        self,
        tokens: QueryTerms,
        since: str | None,
        until: str | None,
        limit: int,
        mode: str,
    ) -> list[dict[str, Any]]:
        fts_expr = build_fts_query_safe(tokens, mode)
        time_sql, time_params = sql_time_filter("m.created_at", since, until, tz_name=self.settings.user_tz)
        extra = f" AND {time_sql}" if time_sql else ""
        has_conv = self.has_table("conversations")
        conv_join = (
            "LEFT JOIN conversations c ON c.id = m.conversation_id"
            if has_conv
            else ""
        )
        conv_title = "c.title AS conversation_title" if has_conv else "NULL AS conversation_title"
        conv_filter = " AND COALESCE(c.deleted, 0) = 0" if has_conv else ""
        rows: list[dict[str, Any]] = []
        if fts_expr and self.has_table("messages_fts"):
            sql = (
                "SELECT m.id, m.conversation_id, m.role, m.channel, m.content, "
                "m.created_at, m.seq, "
                f"{conv_title}, bm25(messages_fts) AS rank "
                "FROM messages_fts JOIN messages m ON m.rowid = messages_fts.rowid "
                f"{conv_join} WHERE messages_fts MATCH ? AND m.deleted = 0{conv_filter}"
                f"{extra} ORDER BY rank LIMIT ?"
            )
            try:
                rows = self.adapter.rows("potaeto", sql, [fts_expr, *time_params, limit])
            except sqlite3.Error:
                rows = []
        if not rows:
            sql = (
                "SELECT m.id, m.conversation_id, m.role, m.channel, m.content, "
                f"m.created_at, m.seq, {conv_title} FROM messages m {conv_join} "
                f"WHERE m.deleted = 0{conv_filter} ORDER BY m.created_at DESC LIMIT 5000"
            )
            for row in self.adapter.rows("potaeto", sql):
                if not date_matches(row.get("created_at"), since, until, tz_name=self.settings.user_tz):
                    continue
                ok, score = _match_score([str(row.get("content") or "")], tokens, mode)
                if not ok:
                    continue
                row = dict(row)
                row["rank"] = -score
                rows.append(row)
                if len(rows) >= limit:
                    break
        out: list[dict[str, Any]] = []
        for row in rows:
            content = str(row.get("content") or "")
            if mode == "all":
                ok, _ = _match_score([content], tokens, "all")
                if not ok:
                    continue
            approx = float(row.get("rank") or 0.0)
            score = (-approx) + term_hits(content, tokens.words) * 0.01
            title = str(row.get("conversation_title") or "Chat")
            out.append(
                {
                    "source": "chat",
                    "id": str(row["id"]),
                    "title": title,
                    "date": row.get("created_at"),
                    "score": score,
                    "snippet": snippet(content, tokens, width=240),
                    "meta": {
                        "conversation_id": row.get("conversation_id"),
                        "conversation_title": row.get("conversation_title"),
                        "role": row.get("role"),
                        "channel": row.get("channel"),
                        "seq": row.get("seq"),
                    },
                }
            )
        return out

    # -- notes --------------------------------------------------------------

    def _search_note(
        self,
        tokens: QueryTerms,
        since: str | None,
        until: str | None,
        limit: int,
        mode: str,
    ) -> list[dict[str, Any]]:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT id, title, quote, body, source, status, tags_json, captured_at "
            "FROM notes WHERE deleted_at IS NULL ORDER BY captured_at DESC LIMIT 5000",
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            if not date_matches(row.get("captured_at"), since, until, tz_name=self.settings.user_tz):
                continue
            tags = [str(t) for t in json_list(row.get("tags_json"))]
            ok, score = _match_score(
                [
                    str(row.get("title") or ""),
                    str(row.get("quote") or ""),
                    str(row.get("body") or ""),
                    " ".join(tags),
                ],
                tokens,
                mode,
            )
            if not ok:
                continue
            source_text = str(row.get("quote") or "") or str(row.get("body") or "")
            out.append(
                {
                    "source": "note",
                    "id": str(row["id"]),
                    "title": str(row.get("title") or _first_line(source_text) or "Note"),
                    "date": row.get("captured_at"),
                    "score": score,
                    "snippet": snippet(source_text, tokens, width=240),
                    "meta": {
                        "source": row.get("source"),
                        "status": row.get("status"),
                        "tags": tags,
                    },
                }
            )
        return out

    # -- memories -----------------------------------------------------------

    def _search_memory(
        self,
        tokens: QueryTerms,
        since: str | None,
        until: str | None,
        limit: int,
        mode: str,
    ) -> list[dict[str, Any]]:
        fts_expr = build_fts_query_safe(tokens, mode)
        time_sql, time_params = sql_time_filter("m.created_at", since, until, tz_name=self.settings.user_tz)
        extra = f" AND {time_sql}" if time_sql else ""
        rows: list[dict[str, Any]] = []
        if fts_expr and self.has_table("memories_fts"):
            sql = (
                "SELECT m.id, m.content, m.kind, m.source, m.source_ref, m.scope, "
                "m.status, m.confidence, m.user_confirmed, m.created_at, m.updated_at, "
                "bm25(memories_fts) AS rank FROM memories_fts "
                "JOIN memories m ON m.rowid = memories_fts.rowid "
                "WHERE memories_fts MATCH ? AND m.deleted = 0 AND m.status != 'retracted' "
                f"{extra} ORDER BY rank LIMIT ?"
            )
            try:
                rows = self.adapter.rows("potaeto", sql, [fts_expr, *time_params, limit])
            except sqlite3.Error:
                rows = []
        if not rows:
            sql = (
                "SELECT id, content, kind, source, source_ref, scope, status, "
                "confidence, user_confirmed, created_at, updated_at FROM memories "
                "WHERE deleted = 0 AND status != 'retracted' "
                "ORDER BY COALESCE(updated_at, created_at) DESC LIMIT 5000"
            )
            for row in self.adapter.rows("potaeto", sql):
                if not date_matches(row.get("created_at"), since, until, tz_name=self.settings.user_tz):
                    continue
                ok, score = _match_score([str(row.get("content") or "")], tokens, mode)
                if not ok:
                    continue
                row = dict(row)
                row["rank"] = -score
                rows.append(row)
                if len(rows) >= limit:
                    break
        out: list[dict[str, Any]] = []
        for row in rows:
            content = str(row.get("content") or "")
            if mode == "all":
                ok, _ = _match_score([content], tokens, "all")
                if not ok:
                    continue
            approx = float(row.get("rank") or 0.0)
            score = (-approx) + term_hits(content, tokens.words) * 0.01
            kind = str(row.get("kind") or "fact")
            out.append(
                {
                    "source": "memory",
                    "id": str(row["id"]),
                    "title": f"{kind.capitalize()} memory",
                    "date": row.get("created_at"),
                    "score": score,
                    "snippet": snippet(content, tokens, width=240),
                    "meta": {
                        "kind": kind,
                        "source": row.get("source"),
                        "source_ref": row.get("source_ref"),
                        "scope": row.get("scope"),
                        "status": row.get("status"),
                        "confidence": row.get("confidence"),
                        "user_confirmed": bool(row.get("user_confirmed")),
                    },
                }
            )
        return out

    # -- movement / places --------------------------------------------------

    def _search_movement(
        self,
        tokens: QueryTerms,
        since: str | None,
        until: str | None,
        limit: int,
        mode: str,
    ) -> list[dict[str, Any]]:
        has_places = self.has_table("movement_places")
        place_cols = "p.name AS place_name" if has_places else "NULL AS place_name"
        place_join = (
            "LEFT JOIN movement_places p ON p.id = s.place_id" if has_places else ""
        )
        rows = self.adapter.rows(
            "potaeto",
            "SELECT s.id, s.kind, s.source, s.status, s.started_at, s.ended_at, "
            "s.duration_s, s.moving_s, s.distance_m, s.ascent_m, s.descent_m, "
            "s.steps, s.cadence_spm, s.place_id, s.route_label, s.note, s.confidence, "
            f"{place_cols} FROM movement_sessions s {place_join} "
            "WHERE COALESCE(s.status, '') != 'dismissed' "
            "ORDER BY s.started_at DESC LIMIT 5000",
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            if not date_matches(row.get("started_at"), since, until, tz_name=self.settings.user_tz):
                continue
            kind = str(row.get("kind") or "walk")
            place_name = str(row.get("place_name") or "")
            route_label = str(row.get("route_label") or "")
            note = str(row.get("note") or "")
            ok, score = _match_score(
                [route_label, note, kind, place_name], tokens, mode
            )
            if not ok:
                continue
            source_text = note or route_label or (
                f"{kind} {float(row.get('distance_m') or 0):.0f} m "
                f"{int(float(row.get('duration_s') or 0))} s"
            )
            title = route_label or place_name or f"{kind.capitalize()}"
            out.append(
                {
                    "source": "movement",
                    "id": str(row["id"]),
                    "title": title,
                    "date": row.get("started_at"),
                    "score": score,
                    "snippet": snippet(source_text, tokens, width=240),
                    "meta": {
                        "kind": kind,
                        "status": row.get("status"),
                        "distance_m": _num(row.get("distance_m")),
                        "duration_s": _num(row.get("duration_s")),
                        "steps": row.get("steps"),
                        "place_id": row.get("place_id"),
                        "place_name": row.get("place_name"),
                        "route_label": route_label,
                    },
                }
            )
        return out

    def _search_place(
        self,
        tokens: QueryTerms,
        since: str | None,
        until: str | None,
        limit: int,
        mode: str,
    ) -> list[dict[str, Any]]:
        if since or until:
            return []
        rows = self.adapter.rows(
            "potaeto",
            "SELECT id, name, kind, lat_e7, lon_e7, radius_m FROM movement_places "
            "ORDER BY name LIMIT 5000",
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            name = str(row.get("name") or "")
            kind = str(row.get("kind") or "place")
            ok, score = _match_score([name, kind], tokens, mode)
            if not ok:
                continue
            out.append(
                {
                    "source": "place",
                    "id": str(row["id"]),
                    "title": name or kind,
                    "date": None,
                    "score": score,
                    "snippet": snippet(f"{name} ({kind})", tokens, width=200),
                    "meta": {
                        "kind": kind,
                        "lat": _coord(row.get("lat_e7")),
                        "lon": _coord(row.get("lon_e7")),
                        "radius_m": row.get("radius_m"),
                    },
                }
            )
        return out

    # -- wearable day -------------------------------------------------------

    def _search_wearable_day(
        self,
        tokens: QueryTerms,
        since: str | None,
        until: str | None,
        limit: int,
        mode: str,
    ) -> list[dict[str, Any]]:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM wearable_daily_rollups "
            "ORDER BY local_date DESC LIMIT 5000",
        )
        since_date = local_date_bound(since, self.settings.user_tz)
        until_date = local_date_bound(until, self.settings.user_tz, end=True)
        out: list[dict[str, Any]] = []
        for row in rows:
            local_date = str(row.get("local_date") or "")
            if since_date and local_date < since_date:
                continue
            if until_date and local_date > until_date:
                continue
            metrics = _wearable_day_metrics(row)
            description = _wearable_day_description(local_date, metrics)
            ok, score = _match_score([description], tokens, mode)
            if not ok:
                continue
            out.append(
                {
                    "source": "wearable_day",
                    "id": local_date,
                    "title": f"Wearable day {local_date}",
                    "date": local_date,
                    "score": score,
                    "snippet": snippet(description, tokens, width=240),
                    "meta": metrics,
                }
            )
        return out

    # -- goals --------------------------------------------------------------

    def _search_goal(
        self,
        tokens: QueryTerms,
        since: str | None,
        until: str | None,
        limit: int,
        mode: str,
    ) -> list[dict[str, Any]]:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT id, title, why, horizon, status, start_date, target_date, "
            "created_at, updated_at FROM goals WHERE deleted_at IS NULL LIMIT 5000",
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            updated = row.get("updated_at") or row.get("created_at")
            if not date_matches(updated, since, until, tz_name=self.settings.user_tz):
                continue
            milestones = self._goal_milestones(str(row["id"]))
            progress = self._goal_progress(str(row["id"]))
            texts = [
                str(row.get("title") or ""),
                str(row.get("why") or ""),
                str(row.get("horizon") or ""),
                str(row.get("status") or ""),
                *(str(m.get("title") or "") for m in milestones),
                *(str(p.get("note") or "") for p in progress),
            ]
            ok, score = _match_score(texts, tokens, mode)
            if not ok:
                continue
            source_text = str(row.get("why") or "") or (
                str(progress[0].get("note") or "") if progress else str(row.get("title") or "")
            )
            out.append(
                {
                    "source": "goal",
                    "id": str(row["id"]),
                    "title": str(row.get("title") or "Goal"),
                    "date": updated,
                    "score": score,
                    "snippet": snippet(source_text, tokens, width=240),
                    "meta": {
                        "horizon": row.get("horizon"),
                        "status": row.get("status"),
                        "milestone_count": len(milestones),
                        "progress_count": len(progress),
                    },
                }
            )
        return out

    # -- works / reading ----------------------------------------------------

    def _search_work(
        self,
        tokens: QueryTerms,
        since: str | None,
        until: str | None,
        limit: int,
        mode: str,
    ) -> list[dict[str, Any]]:
        fts_expr = build_fts_query_safe(tokens, mode)
        time_sql, time_params = sql_time_filter("w.updated_at", since, until, tz_name=self.settings.user_tz)
        extra = f" AND {time_sql}" if time_sql else ""
        rows: list[dict[str, Any]] = []
        if fts_expr and self.has_table("works_fts"):
            sql = (
                "SELECT w.id, w.title, w.author, w.narrator, w.description, w.status, "
                "w.source, w.total_seconds, w.chapter_count, w.updated_at, "
                "bm25(works_fts) AS rank FROM works_fts "
                "JOIN works w ON w.rowid = works_fts.rowid "
                f"WHERE works_fts MATCH ? AND w.deleted = 0{extra} ORDER BY rank LIMIT ?"
            )
            try:
                rows = self.adapter.rows("potaeto", sql, [fts_expr, *time_params, limit])
            except sqlite3.Error:
                rows = []
        if not rows:
            for row in self.adapter.rows(
                "potaeto",
                "SELECT id, title, author, narrator, description, status, source, "
                "total_seconds, chapter_count, updated_at FROM works WHERE deleted = 0 "
                "ORDER BY updated_at DESC LIMIT 5000",
            ):
                if not date_matches(row.get("updated_at"), since, until, tz_name=self.settings.user_tz):
                    continue
                ok, score = _match_score(
                    [
                        str(row.get("title") or ""),
                        str(row.get("author") or ""),
                        str(row.get("narrator") or ""),
                        str(row.get("description") or ""),
                    ],
                    tokens,
                    mode,
                )
                if not ok:
                    continue
                row = dict(row)
                row["rank"] = -score
                rows.append(row)
                if len(rows) >= limit:
                    break
        out: list[dict[str, Any]] = []
        for row in rows:
            text = " ".join(
                [
                    str(row.get("title") or ""),
                    str(row.get("author") or ""),
                    str(row.get("narrator") or ""),
                    str(row.get("description") or ""),
                ]
            )
            if mode == "all":
                ok, _ = _match_score([text], tokens, "all")
                if not ok:
                    continue
            approx = float(row.get("rank") or 0.0)
            score = (-approx) + term_hits(text, tokens.words) * 0.01
            desc = str(row.get("description") or "")
            work_text = next(
                (
                    c
                    for c in (
                        desc,
                        str(row.get("title") or ""),
                        str(row.get("author") or ""),
                        str(row.get("narrator") or ""),
                    )
                    if c and term_hits(c, tokens.words)
                ),
                desc or str(row.get("author") or ""),
            )
            out.append(
                {
                    "source": "work",
                    "id": str(row["id"]),
                    "title": str(row.get("title") or "Untitled work"),
                    "date": row.get("updated_at"),
                    "score": score,
                    "snippet": snippet(work_text, tokens, width=240),
                    "meta": {
                        "author": row.get("author"),
                        "narrator": row.get("narrator"),
                        "status": row.get("status"),
                        "source": row.get("source"),
                        "total_seconds": row.get("total_seconds"),
                        "chapter_count": row.get("chapter_count"),
                    },
                }
            )
        return out

    # -- papers -------------------------------------------------------------

    def _search_paper(
        self,
        tokens: QueryTerms,
        since: str | None,
        until: str | None,
        limit: int,
        mode: str,
    ) -> list[dict[str, Any]]:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT id, title, authors_json, source_kind, source_ref, status, "
            "meta_json, created_at, updated_at FROM papers LIMIT 5000",
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            if not date_matches(row.get("created_at"), since, until, tz_name=self.settings.user_tz):
                continue
            meta = json_obj(row.get("meta_json"))
            metadata = meta.get("metadata") if isinstance(meta.get("metadata"), dict) else {}
            abstract = str(metadata.get("abstract") or meta.get("abstract") or "")
            authors = [str(a) for a in json_list(row.get("authors_json"))]
            ok, score = _match_score(
                [
                    str(row.get("title") or ""),
                    str(row.get("source_ref") or ""),
                    abstract,
                    " ".join(authors),
                ],
                tokens,
                mode,
            )
            if not ok:
                continue
            paper_text = next(
                (
                    c
                    for c in (
                        abstract,
                        str(row.get("title") or ""),
                        " ".join(authors),
                    )
                    if c and term_hits(c, tokens.words)
                ),
                abstract or str(row.get("title") or ""),
            )
            out.append(
                {
                    "source": "paper",
                    "id": str(row["id"]),
                    "title": str(row.get("title") or "Untitled paper"),
                    "date": row.get("created_at"),
                    "score": score,
                    "snippet": snippet(paper_text, tokens, width=240),
                    "meta": {
                        "authors": authors,
                        "status": row.get("status"),
                        "source_kind": row.get("source_kind"),
                        "source_ref": row.get("source_ref"),
                    },
                }
            )
        return out

    # -- patterns -----------------------------------------------------------

    def _search_pattern(
        self,
        tokens: QueryTerms,
        since: str | None,
        until: str | None,
        limit: int,
        mode: str,
    ) -> list[dict[str, Any]]:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT id, name, scope, kind, status, confidence, occurrence_count, "
            "last_seen_ms, notes FROM patterns LIMIT 5000",
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            date_value = row.get("last_seen_ms")
            if not date_matches(
                date_value, since, until, epoch_ms=True, tz_name=self.settings.user_tz
            ):
                continue
            name = str(row.get("name") or "Unnamed pattern")
            notes = str(row.get("notes") or "")
            ok, score = _match_score(
                [name, notes, str(row.get("kind") or ""), str(row.get("scope") or "")],
                tokens,
                mode,
            )
            if not ok:
                continue
            out.append(
                {
                    "source": "pattern",
                    "id": str(row["id"]),
                    "title": name,
                    "date": iso_from_ms(date_value),
                    "score": score,
                    "snippet": snippet(notes or f"{row.get('kind')} pattern", tokens, width=240),
                    "meta": {
                        "scope": row.get("scope"),
                        "kind": row.get("kind"),
                        "status": row.get("status"),
                        "confidence": row.get("confidence"),
                        "occurrence_count": row.get("occurrence_count"),
                    },
                }
            )
        return out

    # -- shared goal helpers ------------------------------------------------

    def _goal_milestones(self, goal_id: str) -> list[dict[str, Any]]:
        if not self.has_table("milestones"):
            return []
        try:
            return self.adapter.rows(
                "potaeto",
                "SELECT id, title, due_date, status, weight, completed_at "
                "FROM milestones WHERE goal_id = ? AND deleted_at IS NULL "
                "ORDER BY due_date IS NULL, due_date, id",
                (goal_id,),
            )
        except sqlite3.Error:
            return []

    def _goal_progress(self, goal_id: str) -> list[dict[str, Any]]:
        if not self.has_table("progress_events"):
            return []
        try:
            return self.adapter.rows(
                "potaeto",
                "SELECT id, milestone_id, occurred_on, delta, note, source "
                "FROM progress_events WHERE goal_id = ? ORDER BY occurred_on DESC, id DESC LIMIT 50",
                (goal_id,),
            )
        except sqlite3.Error:
            return []

    # -- recall context builders -------------------------------------------

    def recall_item(
        self, source: str, record_id: str, tokens: QueryTerms, text_cap: int = 1800
    ) -> dict[str, Any] | None:
        fn = getattr(self, f"_recall_{source}", None)
        if fn is None:
            return None
        try:
            return fn(record_id, tokens, text_cap)
        except sqlite3.Error:
            return None

    def _recall_journal(
        self, entry_id: str, tokens: QueryTerms, text_cap: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM journal_entries WHERE id = ? AND deleted_at IS NULL "
            "AND state != 'deleted' LIMIT 1",
            (entry_id,),
        )
        if not rows:
            return None
        row = rows[0]
        transcript = str(row.get("transcript_text") or "")
        summary = json_obj(row.get("summary_json"))
        summary_text = flatten_json_text(summary)
        transcript_clipped = clip(transcript, text_cap)
        summary_clipped = _clip_strings(summary, max(120, text_cap // 2))
        bubbles = []
        if self.has_table("journal_live_bubbles"):
            bubbles = self.adapter.rows(
                "potaeto",
                "SELECT category, text, created_at FROM journal_live_bubbles "
                "WHERE entry_id = ? ORDER BY created_at LIMIT 20",
                (entry_id,),
            )
        return {
            "source": "journal",
            "id": entry_id,
            "title": str(row.get("prompt_text") or "Journal entry"),
            "date": row.get("captured_at"),
            "text": clip(
                summary_text or transcript or str(row.get("prompt_text") or ""),
                min(400, text_cap),
            ),
            "transcript": transcript_clipped,
            "transcript_truncated": len(transcript) > text_cap,
            "summary": summary_clipped,
            "prompt": row.get("prompt_text"),
            "mood_1_5": row.get("mood_1_5"),
            "energy_1_10": row.get("energy_1_10"),
            "modality": row.get("modality"),
            "duration_sec": row.get("duration_sec"),
            "transcript_status": row.get("transcript_status"),
            "summary_status": row.get("summary_status"),
            "segment_count": row.get("segment_count"),
            "bubbles": bubbles,
        }

    def _recall_voice(
        self, clip_id: str, tokens: QueryTerms, text_cap: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM wearable_audio_clips WHERE id = ? LIMIT 1",
            (clip_id,),
        )
        if not rows:
            return None
        row = rows[0]
        note = None
        if row.get("note_id") and self.has_table("notes"):
            notes = self.adapter.rows(
                "potaeto",
                "SELECT id, title, quote, body, source, status, tags_json, captured_at "
                "FROM notes WHERE id = ? AND deleted_at IS NULL LIMIT 1",
                (row["note_id"],),
            )
            if notes:
                note_row = notes[0]
                note = {
                    "id": note_row["id"],
                    "title": note_row.get("title"),
                    "quote": clip(note_row.get("quote"), text_cap),
                    "body": clip(note_row.get("body"), text_cap),
                    "tags": json_list(note_row.get("tags_json")),
                    "status": note_row.get("status"),
                }
        transcript = str(row.get("transcript_text") or "")
        transcript_clipped = clip(transcript, text_cap)
        date_str = (
            iso_from_ms(row.get("captured_utc_ms"))
            if row.get("captured_utc_ms") is not None
            else row.get("created_at")
        )
        return {
            "source": "voice",
            "id": clip_id,
            "title": (note or {}).get("title") or "Watch voice note",
            "date": date_str,
            "text": clip(
                (note or {}).get("quote")
                or (note or {}).get("body")
                or transcript
                or f"transcript {row.get('transcript_status') or 'pending'}",
                min(300, text_cap),
            ),
            "transcript": transcript_clipped,
            "transcript_truncated": len(transcript) > text_cap,
            "transcript_status": row.get("transcript_status"),
            "duration_ms": row.get("duration_ms"),
            "session_id": row.get("session_id"),
            "chain_id": row.get("chain_id"),
            "part_index": row.get("part_index"),
            "is_final": row.get("is_final"),
            "note": note,
        }

    def _recall_chat(
        self, message_id: str, tokens: QueryTerms, text_cap: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM messages WHERE id = ? AND deleted = 0 LIMIT 1",
            (message_id,),
        )
        if not rows:
            return None
        hit = rows[0]
        conversation_title = None
        if self.has_table("conversations"):
            crows = self.adapter.rows(
                "potaeto",
                "SELECT title FROM conversations WHERE id = ? LIMIT 1",
                (hit["conversation_id"],),
            )
            if crows:
                conversation_title = crows[0].get("title")
        window = self.adapter.rows(
            "potaeto",
            "SELECT id, seq, role, channel, content, created_at FROM messages "
            "WHERE conversation_id = ? AND deleted = 0 AND seq BETWEEN ? AND ? "
            "ORDER BY seq",
            (hit["conversation_id"], int(hit["seq"]) - 2, int(hit["seq"]) + 2),
        )
        messages = [
            {
                "id": m["id"],
                "seq": m["seq"],
                "role": m["role"],
                "channel": m["channel"],
                "created_at": m["created_at"],
                "content": clip(m["content"], min(text_cap, 500)),
            }
            for m in window
        ]
        content = str(hit.get("content") or "")
        return {
            "source": "chat",
            "id": message_id,
            "title": conversation_title or f"{hit.get('role') or 'message'} · chat",
            "date": hit.get("created_at"),
            "text": clip(content, min(text_cap, 1000)),
            "conversation_id": hit.get("conversation_id"),
            "conversation_title": conversation_title,
            "role": hit.get("role"),
            "channel": hit.get("channel"),
            "messages": messages,
        }

    def _recall_note(
        self, note_id: str, tokens: QueryTerms, text_cap: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM notes WHERE id = ? AND deleted_at IS NULL LIMIT 1",
            (note_id,),
        )
        if not rows:
            return None
        row = rows[0]
        quote = str(row.get("quote") or "")
        body = str(row.get("body") or "")
        return {
            "source": "note",
            "id": note_id,
            "title": str(row.get("title") or _first_line(quote or body) or "Note"),
            "date": row.get("captured_at"),
            "text": clip(quote or body, min(240, text_cap)),
            "quote": clip(quote, text_cap),
            "body": clip(body, text_cap),
            "source_kind": row.get("source"),
            "status": row.get("status"),
            "anchor_type": row.get("anchor_type"),
            "anchor_id": row.get("anchor_id"),
            "anchor_label": row.get("anchor_label"),
            "tags": [str(t) for t in json_list(row.get("tags_json"))],
        }

    def _recall_memory(
        self, memory_id: str, tokens: QueryTerms, text_cap: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM memories WHERE id = ? AND deleted = 0 AND status != 'retracted' LIMIT 1",
            (memory_id,),
        )
        if not rows:
            return None
        row = rows[0]
        return {
            "source": "memory",
            "id": memory_id,
            "title": f"{str(row.get('kind') or 'fact').capitalize()} memory",
            "date": row.get("created_at"),
            "text": clip(row.get("content"), text_cap),
            "kind": row.get("kind"),
            "source_kind": row.get("source"),
            "source_ref": row.get("source_ref"),
            "scope": row.get("scope"),
            "status": row.get("status"),
            "confidence": row.get("confidence"),
            "user_confirmed": bool(row.get("user_confirmed")),
        }

    def _recall_movement(
        self, session_id: str, tokens: QueryTerms, text_cap: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM movement_sessions WHERE id = ? LIMIT 1",
            (session_id,),
        )
        if not rows:
            return None
        row = rows[0]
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
                    "lat": _coord(p.get("lat_e7")),
                    "lon": _coord(p.get("lon_e7")),
                }
        note = str(row.get("note") or "")
        route_label = str(row.get("route_label") or "")
        return {
            "source": "movement",
            "id": session_id,
            "title": route_label or (place or {}).get("name") or f"{row.get('kind')}",
            "date": row.get("started_at"),
            "text": clip(note or route_label, min(500, text_cap)),
            "kind": row.get("kind"),
            "status": row.get("status"),
            "started_at": row.get("started_at"),
            "ended_at": row.get("ended_at"),
            "duration_s": row.get("duration_s"),
            "moving_s": row.get("moving_s"),
            "distance_m": row.get("distance_m"),
            "ascent_m": row.get("ascent_m"),
            "descent_m": row.get("descent_m"),
            "avg_speed_mps": row.get("avg_speed_mps"),
            "avg_pace_s_km": row.get("avg_pace_s_km"),
            "steps": row.get("steps"),
            "cadence_spm": row.get("cadence_spm"),
            "point_count": row.get("point_count"),
            "route_label": route_label,
            "note": clip(note, text_cap),
            "place": place,
        }

    def _recall_place(
        self, place_id: str, tokens: QueryTerms, text_cap: int
    ) -> dict[str, Any] | None:
        if not self.has_table("movement_places"):
            return None
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM movement_places WHERE id = ? LIMIT 1",
            (place_id,),
        )
        if not rows:
            return None
        row = rows[0]
        return {
            "source": "place",
            "id": place_id,
            "title": row.get("name"),
            "date": None,
            "text": f"{row.get('name')} ({row.get('kind')})",
            "kind": row.get("kind"),
            "lat": _coord(row.get("lat_e7")),
            "lon": _coord(row.get("lon_e7")),
            "radius_m": row.get("radius_m"),
        }

    def _recall_wearable_day(
        self, local_date: str, tokens: QueryTerms, text_cap: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM wearable_daily_rollups WHERE local_date = ? "
            "ORDER BY tz_name LIMIT 5",
            (local_date,),
        )
        if not rows:
            return None
        row = rows[0]
        metrics = _wearable_day_metrics(row)
        return {
            "source": "wearable_day",
            "id": local_date,
            "title": f"Wearable day {local_date}",
            "date": local_date,
            "text": clip(_wearable_day_description(local_date, metrics), text_cap),
            "metrics": metrics,
            "tz_name": row.get("tz_name"),
        }

    def _recall_goal(
        self, goal_id: str, tokens: QueryTerms, text_cap: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM goals WHERE id = ? AND deleted_at IS NULL LIMIT 1",
            (goal_id,),
        )
        if not rows:
            return None
        row = rows[0]
        return {
            "source": "goal",
            "id": goal_id,
            "title": row.get("title"),
            "date": row.get("updated_at") or row.get("created_at"),
            "text": clip(row.get("why") or row.get("title"), min(400, text_cap)),
            "why": clip(row.get("why"), text_cap),
            "horizon": row.get("horizon"),
            "status": row.get("status"),
            "start_date": row.get("start_date"),
            "target_date": row.get("target_date"),
            "milestones": self._goal_milestones(goal_id),
            "progress": self._goal_progress(goal_id)[:10],
        }

    def _recall_work(
        self, work_id: str, tokens: QueryTerms, text_cap: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM works WHERE id = ? AND deleted = 0 LIMIT 1",
            (work_id,),
        )
        if not rows:
            return None
        row = rows[0]
        progress = []
        if self.has_table("reading_progress"):
            progress = self.adapter.rows(
                "potaeto",
                "SELECT source, position_kind, position_value, percent, captured_at "
                "FROM reading_progress WHERE work_id = ? ORDER BY captured_at DESC LIMIT 10",
                (work_id,),
            )
        bookmarks = []
        if self.has_table("bookmarks"):
            bookmarks = self.adapter.rows(
                "potaeto",
                "SELECT id, chapter_id, position_seconds, label, note, created_at "
                "FROM bookmarks WHERE work_id = ? AND deleted = 0 ORDER BY position_seconds LIMIT 50",
                (work_id,),
            )
        chapters = []
        if self.has_table("chapters"):
            chapters = self.adapter.rows(
                "potaeto",
                "SELECT c.id, c.chapter_no, c.title, c.start_seconds, c.end_seconds, "
                "c.duration_seconds FROM chapters c JOIN recordings r ON r.id = c.recording_id "
                "WHERE r.work_id = ? ORDER BY c.chapter_no",
                (work_id,),
            )
        return {
            "source": "work",
            "id": work_id,
            "title": row.get("title"),
            "date": row.get("updated_at"),
            "text": clip(row.get("description"), min(400, text_cap)),
            "author": row.get("author"),
            "narrator": row.get("narrator"),
            "description": clip(row.get("description"), text_cap),
            "source_kind": row.get("source"),
            "status": row.get("status"),
            "total_seconds": row.get("total_seconds"),
            "chapter_count": row.get("chapter_count"),
            "chapters": chapters,
            "progress": progress,
            "bookmarks": bookmarks,
        }

    def _recall_paper(
        self, paper_id: str, tokens: QueryTerms, text_cap: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM papers WHERE id = ? LIMIT 1",
            (paper_id,),
        )
        if not rows:
            return None
        row = rows[0]
        meta = json_obj(row.get("meta_json"))
        metadata = meta.get("metadata") if isinstance(meta.get("metadata"), dict) else {}
        abstract = str(metadata.get("abstract") or meta.get("abstract") or "")
        explainers: list[dict[str, Any]] = []
        if self.adapter.available("papers") and self.has_table(
            "paper_explainers", "papers"
        ):
            try:
                explainers = self.adapter.rows(
                    "papers",
                    "SELECT explainer_id, calibration_id, html_relpath, qa_report_json, "
                    "created_at, updated_at FROM paper_explainers WHERE paper_id = ? "
                    "ORDER BY updated_at DESC LIMIT 10",
                    (paper_id,),
                )
            except sqlite3.Error:
                explainers = []
        return {
            "source": "paper",
            "id": paper_id,
            "title": row.get("title"),
            "date": row.get("created_at"),
            "text": clip(abstract or row.get("title"), min(500, text_cap)),
            "authors": [str(a) for a in json_list(row.get("authors_json"))],
            "abstract": clip(abstract, text_cap),
            "status": row.get("status"),
            "source_kind": row.get("source_kind"),
            "source_ref": row.get("source_ref"),
            "meta": _clip_strings(meta, 800),
            "explainers": explainers,
        }

    def _recall_pattern(
        self, pattern_id: str, tokens: QueryTerms, text_cap: int
    ) -> dict[str, Any] | None:
        rows = self.adapter.rows(
            "potaeto",
            "SELECT * FROM patterns WHERE id = ? LIMIT 1",
            (pattern_id,),
        )
        if not rows:
            return None
        row = rows[0]
        return {
            "source": "pattern",
            "id": pattern_id,
            "title": row.get("name") or "Unnamed pattern",
            "date": iso_from_ms(row.get("last_seen_ms")),
            "text": clip(row.get("notes") or f"{row.get('kind')} pattern", text_cap),
            "scope": row.get("scope"),
            "kind": row.get("kind"),
            "status": row.get("status"),
            "confidence": row.get("confidence"),
            "occurrence_count": row.get("occurrence_count"),
            "notes": clip(row.get("notes"), text_cap),
            "signature": _clip_strings(json_obj(row.get("signature_json")), 400),
            "schedule": _clip_strings(json_obj(row.get("schedule_json")), 400),
        }

    def get_recall_episodes(self, pattern_id: str) -> list[dict[str, Any]]:
        if not self.has_table("episodes"):
            return []
        try:
            return self.adapter.rows(
                "potaeto",
                "SELECT id, start_ms, end_ms, score, quality, status, created_at "
                "FROM episodes WHERE pattern_id = ? ORDER BY start_ms DESC LIMIT 20",
                (pattern_id,),
            )
        except sqlite3.Error:
            return []


def build_fts_query_safe(tokens: QueryTerms, mode: str) -> str:
    from app.modules.mcp.text import build_fts_query

    return build_fts_query(tokens, mode)


def _first_line(text: str, limit: int = 80) -> str:
    clean = " ".join(str(text or "").split())
    return clip(clean, limit) if clean else ""


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _coord(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return round(float(value) / 1e7, 7)
    except (TypeError, ValueError):
        return None


def _wearable_day_metrics(row: dict[str, Any]) -> dict[str, Any]:
    body = json_obj(row.get("body_json"))
    tags = body.get("tags") if isinstance(body.get("tags"), dict) else {}
    keys = (
        "sleep_tst_min",
        "sleep_spt_min",
        "sleep_efficiency",
        "waso_min",
        "awakenings",
        "sleep_validity",
        "sleep_onset_local",
        "sleep_wake_local",
        "sleep_midpoint_local",
        "resting_hr_bpm",
        "steps_delta",
        "active_min",
        "sedentary_min",
        "worn_min",
        "hr_mean",
        "hrv_rmssd_ms",
        "gps_distance_m",
        "quality_tier",
        "session_count",
        "chunk_count",
    )
    metrics = {key: row.get(key) for key in keys if key in row}
    metrics["local_date"] = row.get("local_date")
    metrics["tz_name"] = row.get("tz_name")
    if tags:
        metrics["tags"] = tags
    for key in ("resting_hr_bpm", "sleep_validity", "tags"):
        if key in body and key not in metrics:
            metrics[key] = body[key]
    return metrics


def _wearable_day_description(local_date: str, metrics: dict[str, Any]) -> str:
    parts = [
        f"date {local_date}",
        "sleep sleep_tst_min",
        f"sleep_tst_min={metrics.get('sleep_tst_min')}",
        f"sleep_efficiency={metrics.get('sleep_efficiency')}",
        f"sleep_validity={metrics.get('sleep_validity')}",
        f"steps steps_delta={metrics.get('steps_delta')}",
        f"active_min={metrics.get('active_min')}",
        f"sedentary_min={metrics.get('sedentary_min')}",
        f"worn_min={metrics.get('worn_min')}",
        f"heart_rate hr_mean={metrics.get('hr_mean')}",
        f"resting_hr_bpm={metrics.get('resting_hr_bpm')}",
        f"quality_tier={metrics.get('quality_tier')}",
        f"timezone={metrics.get('tz_name')}",
        f"tags={json.dumps(metrics.get('tags') or {}, ensure_ascii=False)}",
    ]
    return " ".join(part for part in parts if part is not None)


def _clip_strings(value: Any, max_len: int) -> Any:
    if isinstance(value, str):
        return clip(value, max_len)
    if isinstance(value, dict):
        return {str(k): _clip_strings(v, max_len) for k, v in value.items()}
    if isinstance(value, list):
        return [_clip_strings(v, max_len) for v in value[:100]]
    return value

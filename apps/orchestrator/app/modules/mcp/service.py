"""High-level read-only Potaeto context service used by MCP tools."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.modules.mcp.config import McpSettings
from app.modules.mcp.db import SENSITIVE_TABLES, DatabaseAdapter
from app.modules.mcp.records import (
    LIST_SOURCES,
    RecordStore,
)
from app.modules.mcp.sources import (
    SOURCE_WEIGHTS,
    SUPPORTED_SOURCES,
    SourceStore,
)
from app.modules.mcp.text import QueryTerms, clip, parse_bound, parse_stored_dt, tokenize_query

RANK_DECAY = 0.7
MAX_QUERY_CHARS = 4000
MAX_ECHO_CHARS = 500
MAX_ID_CHARS = 256
MAX_GET_CHARS = 100_000
MAX_RECALL_CHARS = 100_000
MAX_SOURCE_ENTRIES = 32

DEFAULT_TIMELINE_SOURCES = (
    "journal",
    "voice",
    "chat",
    "note",
    "movement",
    "wearable_day",
)


def _encoded_size(response: dict[str, Any], items: list[dict[str, Any]]) -> int:
    candidate = dict(response)
    candidate["items"] = items
    candidate["count"] = len(items)
    return len(json.dumps(candidate, ensure_ascii=False, default=str))


class PotaetoService:
    """Facade over the read-only source store."""

    def __init__(self, adapter: DatabaseAdapter, settings: McpSettings) -> None:
        self.adapter = adapter
        self.settings = settings
        self.store = SourceStore(adapter, settings)
        self.records = RecordStore(adapter, settings)

    # -- helpers ------------------------------------------------------------

    def _normalize_sources(
        self,
        sources: list[str] | tuple[str, ...] | str | None,
        warnings: list[str],
        default: tuple[str, ...] = SUPPORTED_SOURCES,
    ) -> list[str]:
        if sources is None:
            return list(default)
        if isinstance(sources, str):
            requested = [sources]
        else:
            requested = list(sources or [])
        out: list[str] = []
        for raw in requested[:MAX_SOURCE_ENTRIES]:
            raw_name = str(raw or "").strip().lower()[:64]
            name = _SOURCE_ALIASES.get(raw_name, raw_name)
            if not name:
                continue
            if name not in SUPPORTED_SOURCES:
                if len(warnings) < 20:
                    warnings.append(f"unknown source: {raw_name}")
                continue
            if name not in out:
                out.append(name)
        return out

    def _extract_intents(self, tokens: QueryTerms) -> tuple[QueryTerms, list[str]]:
        intents: list[str] = []
        remaining: list[str] = []
        for term in tokens.terms:
            source = _INTENT_SOURCES.get(term)
            if source:
                if source not in intents:
                    intents.append(source)
            else:
                remaining.append(term)
        if not intents:
            return tokens, []
        if remaining or tokens.phrases:
            return (
                QueryTerms(raw=tokens.raw, terms=remaining, phrases=list(tokens.phrases)),
                intents,
            )
        return QueryTerms(raw=tokens.raw), intents

    def _browse_hits(
        self,
        intents: list[str],
        since: str | None,
        until: str | None,
        limit: int,
        warnings: list[str],
    ) -> tuple[list[dict[str, Any]], dict[str, int]]:
        hits: list[dict[str, Any]] = []
        totals: dict[str, int] = {}
        for source in intents:
            list_source = "message" if source == "chat" else source
            if list_source not in LIST_SOURCES:
                warnings.append(f"source '{source}' cannot be browsed")
                continue
            data = self.records.list_source(
                list_source, since=since, until=until
            )
            for warning in data.get("warnings", []):
                if warning not in warnings:
                    warnings.append(warning)
            items = data.get("items", [])
            totals[source] = len(items)
            for idx, item in enumerate(items[:limit]):
                hit = _list_item_to_hit(source, item, idx)
                if hit is not None:
                    hits.append(hit)
        return hits, totals

    # -- search -------------------------------------------------------------

    def search(
        self,
        query: str,
        sources: list[str] | tuple[str, ...] | str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 10,
        match: str = "any",
        *,
        _tokens: QueryTerms | None = None,
    ) -> dict[str, Any]:
        query = str(query or "")[:MAX_QUERY_CHARS]
        _validate_bounds(since, until, self.settings.user_tz)
        raw_tokens = _tokens if _tokens is not None else tokenize_query(query)
        tokens = raw_tokens
        warnings: list[str] = []
        resolved = self._normalize_sources(sources, warnings)
        mode_raw = str(match or "any").strip().lower()
        if mode_raw not in ("any", "all"):
            raise ValueError("match must be 'any' or 'all'")
        mode = mode_raw
        limit = max(1, min(int(limit or 10), 50))
        intents: list[str] = []
        if _tokens is None and sources is None:
            tokens, intents = self._extract_intents(tokens)
        response: dict[str, Any] = {
            "query": clip(raw_tokens.raw, MAX_ECHO_CHARS),
            "terms": [clip(t, 80) for t in tokens.terms[:16]],
            "phrases": [clip(t, 120) for t in tokens.phrases[:8]],
            "match": mode,
            "sources": resolved,
            "since": since,
            "until": until,
            "count": 0,
            "hits": [],
            "source_counts": {},
            "has_more": False,
            "warnings": warnings,
        }
        if intents:
            response["intent_sources"] = intents
        if tokens.empty:
            if intents:
                hits, totals = self._browse_hits(intents, since, until, limit, warnings)
                response["hits"] = hits[:limit]
                response["count"] = len(response["hits"])
                response["source_counts"] = totals
                response["browsed_sources"] = intents
                response["has_more"] = sum(totals.values()) > len(response["hits"])
                response["hint"] = (
                    "Query named data sources only; browsed them directly. "
                    "Call list(source=...) with filters or add content keywords to search."
                )
            return response

        per_source_limit = min(200, max(limit * 4, 60))
        fused: dict[tuple[str, str], dict[str, Any]] = {}
        source_counts: dict[str, int] = {}
        for source in resolved:
            if not self.store.source_available(source):
                warnings.append(f"source '{source}' unavailable")
                continue
            raw_hits = self.store.search_source(
                source, tokens, since, until, per_source_limit, mode
            )
            if raw_hits:
                source_counts[source] = len(raw_hits)
            weight = SOURCE_WEIGHTS.get(source, 0.5)
            for position, hit in enumerate(raw_hits, start=1):
                # Steep decay keeps a strong hit from every source visible even
                # when chat/memory produce many matches.
                fused_score = weight * (1.0 / (position**RANK_DECAY))
                key = (source, str(hit["id"]))
                if key in fused:
                    continue
                out_hit: dict[str, Any] = {
                    "source": source,
                    "id": str(hit["id"]),
                    "title": str(hit.get("title") or ""),
                    "date": hit.get("date"),
                    "score": round(float(fused_score), 6),
                    "snippet": str(hit.get("snippet") or ""),
                }
                if hit.get("meta"):
                    out_hit["meta"] = hit["meta"]
                fused[key] = out_hit

        hits = list(fused.values())
        hits.sort(
            key=lambda h: (
                float(h["score"]),
                str(h.get("date") or ""),
                h["source"],
                h["id"],
            ),
            reverse=True,
        )
        total_matches = sum(source_counts.values())
        response["hits"] = hits[:limit]
        response["count"] = len(response["hits"])
        response["source_counts"] = source_counts
        response["has_more"] = total_matches > response["count"]
        return response

    # -- recall -------------------------------------------------------------

    def recall(
        self,
        query: str,
        sources: list[str] | tuple[str, ...] | str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 8,
        max_chars: int = 12000,
    ) -> dict[str, Any]:
        query = str(query or "")[:MAX_QUERY_CHARS]
        _validate_bounds(since, until, self.settings.user_tz)
        raw_tokens = tokenize_query(query)
        tokens = raw_tokens
        limit = max(1, min(int(limit or 8), 25))
        max_chars = max(300, min(MAX_RECALL_CHARS, int(max_chars or 12000)))
        warnings: list[str] = []
        resolved = self._normalize_sources(sources, warnings)
        intents: list[str] = []
        if sources is None:
            tokens, intents = self._extract_intents(tokens)
        response: dict[str, Any] = {
            "query": clip(raw_tokens.raw, MAX_ECHO_CHARS),
            "terms": [clip(t, 80) for t in tokens.terms[:16]],
            "phrases": [clip(t, 120) for t in tokens.phrases[:8]],
            "sources": resolved,
            "since": since,
            "until": until,
            "count": 0,
            "truncated": False,
            "items": [],
            "source_counts": {},
            "shown_counts": {},
            "warnings": warnings,
            "hint": "Use get(id) for full records; ids are stable.",
        }
        if intents:
            response["browsed_sources"] = intents
            response["intent_sources"] = intents

        hits: list[dict[str, Any]] = []
        source_counts: dict[str, int] = {}
        browsed = False
        if tokens.empty and intents:
            hits, totals = self._browse_hits(
                intents, since, until, max(limit * 2, limit), warnings
            )
            source_counts = totals
            browsed = True
        elif tokens.empty:
            return response
        else:
            searched = self.search(
                query,
                sources=resolved if sources is not None else None,
                since=since,
                until=until,
                limit=max(limit * 4, 24),
                match="any",
                _tokens=tokens if sources is not None else None,
            )
            for warning in searched.get("warnings", []):
                if warning not in warnings:
                    warnings.append(warning)
            hits = list(searched.get("hits", []))
            source_counts = dict(searched.get("source_counts") or {})

        selected = self._select_recall_hits(hits, limit)
        response["source_counts"] = source_counts

        # Build items with an adaptive per-item character budget so unused
        # budget flows to later items and a single huge record can use more.
        items: list[dict[str, Any]] = []
        truncated = False
        _compact_recall_shell(response, max_chars)
        base_size = _encoded_size(response, [])
        current_size = base_size
        for idx, hit in enumerate(selected):
            remaining_items = len(selected) - idx
            remaining_budget = max_chars - current_size
            if remaining_budget <= 180:
                truncated = True
                break
            fair = remaining_budget // max(1, remaining_items)
            text_cap = max(200, min(20000, fair - 100))
            item = self.store.recall_item(
                str(hit["source"]), str(hit["id"]), tokens, text_cap=text_cap
            )
            if item is None and browsed:
                item = {
                    "source": hit["source"],
                    "id": hit["id"],
                    "title": hit.get("title") or "",
                    "date": hit.get("date"),
                    "text": clip(str(hit.get("snippet") or ""), min(300, text_cap)),
                }
            if not item:
                continue
            item["score"] = hit.get("score")
            if not item.get("title"):
                item["title"] = hit.get("title") or ""
            if not item.get("date"):
                item["date"] = hit.get("date")
            item.setdefault("text", "")
            trial_items = items + [item]
            trial_size = _encoded_size(response, trial_items)
            if trial_size <= max_chars:
                items.append(item)
                current_size = trial_size
                if item.get("transcript_truncated"):
                    truncated = True
                continue
            shrunk = _shrink_item_to_fit(response, items, item, max_chars)
            if shrunk is not None:
                items.append(shrunk)
                current_size = _encoded_size(response, items)
            else:
                compact_item = {
                    "source": hit["source"],
                    "id": hit["id"],
                    "title": clip(str(hit.get("title") or ""), 80),
                    "date": hit.get("date"),
                    "score": hit.get("score"),
                    "text": "",
                }
                remaining = max_chars - current_size
                room = max(40, remaining - 180)
                compact_item["text"] = clip(str(hit.get("snippet") or ""), room)
                if _encoded_size(response, items + [compact_item]) <= max_chars:
                    items.append(compact_item)
                    current_size = _encoded_size(response, items)
                    truncated = True
            truncated = True

        if len(selected) < len(hits):
            truncated = True
        if any(source_counts.get(src, 0) > 0 for src in source_counts) and len(items) < limit:
            # Not an error: fewer candidates survived diversity/dedupe or budget.
            pass
        shown_counts: dict[str, int] = {}
        for item in items:
            src = str(item.get("source") or "")
            shown_counts[src] = shown_counts.get(src, 0) + 1
        response["items"] = items
        response["count"] = len(items)
        response["shown_counts"] = shown_counts
        missing = [
            src
            for src, count in source_counts.items()
            if count > 0 and shown_counts.get(src, 0) == 0
        ]
        hints = ["Use get(id) for full records; ids are stable."]
        if browsed:
            hints.append(
                "Query named data sources only; browsed them directly. Use list(source=...) with filters for more."
            )
        if missing:
            hints.append(
                "Matched but not shown: "
                + ", ".join(missing)
                + f"; call recall(query, sources=[...]) or raise max_chars (current {max_chars})."
            )
        if not items and not missing:
            hints.append("No matches; try fewer/broader keywords or list(source=...).")
        response["hint"] = " ".join(hints)
        next_calls: list[dict[str, Any]] = []
        for src in missing[:3]:
            next_calls.append(
                {
                    "tool": "recall",
                    "arguments": {"query": raw_tokens.raw, "sources": [src], "limit": 5},
                }
            )
        if browsed:
            next_calls.append(
                {
                    "tool": "list",
                    "arguments": {"source": "message" if intents == ["chat"] else intents[0]},
                }
            )
        if max_chars < 2500:
            response.pop("next_calls", None)
            response["hint"] = "Use get(id) for full records."
            response["warnings"] = []
        elif next_calls:
            response["next_calls"] = next_calls
        response["items"] = items
        response["count"] = len(items)
        response["truncated"] = bool(
            truncated or len(items) < len(selected) or len(items) < len(hits)
        )
        shown_counts = {}
        for item in items:
            src = str(item.get("source") or "")
            shown_counts[src] = shown_counts.get(src, 0) + 1
        response["shown_counts"] = shown_counts
        return _enforce_recall_budget(response, max_chars, raw_tokens.raw)

    def _select_recall_hits(
        self, hits: list[dict[str, Any]], limit: int
    ) -> list[dict[str, Any]]:
        journal_ids = {h["id"] for h in hits if h["source"] == "journal"}
        linked_note_ids = {
            str((h.get("meta") or {}).get("note_id"))
            for h in hits
            if h["source"] == "voice" and (h.get("meta") or {}).get("note_id")
        }

        def skip(hit: dict[str, Any]) -> bool:
            if hit["source"] == "memory":
                ref = str((hit.get("meta") or {}).get("source_ref") or "")
                if any(jid and jid in ref for jid in journal_ids):
                    return True
            if hit["source"] == "note" and hit["id"] in linked_note_ids:
                return True
            return False

        candidates = [h for h in hits if not skip(h)]
        caps = {"chat": 3, "memory": 2, "note": 2}
        selected: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        per_source: dict[str, int] = {}
        conversation_counts: dict[str, int] = {}

        def can_take(hit: dict[str, Any]) -> bool:
            key = (hit["source"], hit["id"])
            if key in seen:
                return False
            if per_source.get(hit["source"], 0) >= caps.get(hit["source"], 3):
                return False
            if hit["source"] == "chat":
                conv = str(
                    (hit.get("meta") or {}).get("conversation_id") or hit["id"]
                )
                if conversation_counts.get(conv, 0) >= 2:
                    return False
            return True

        def take(hit: dict[str, Any]) -> None:
            selected.append(hit)
            seen.add((hit["source"], hit["id"]))
            per_source[hit["source"]] = per_source.get(hit["source"], 0) + 1
            if hit["source"] == "chat":
                conv = str(
                    (hit.get("meta") or {}).get("conversation_id") or hit["id"]
                )
                conversation_counts[conv] = conversation_counts.get(conv, 0) + 1

        # Pass 1: best hit from every matched source first.
        for hit in candidates:
            if len(selected) >= limit:
                break
            if per_source.get(hit["source"], 0) == 0 and can_take(hit):
                take(hit)
        # Pass 2: fill remaining slots in fused order under per-source caps.
        for hit in candidates:
            if len(selected) >= limit:
                break
            if can_take(hit):
                take(hit)
        return selected

    # -- get ----------------------------------------------------------------

    def get(
        self,
        id: str,
        kind: str | None = None,
        include: list[str] | str | None = None,
        limit: int = 200,
        max_chars: int = 20000,
    ) -> dict[str, Any]:
        record_id = str(id or "").strip()
        if not record_id:
            raise ValueError("id is required")
        if len(record_id) > MAX_ID_CHARS:
            raise ValueError("id is too long")
        include_list = _normalize_include(include)
        result = self.records.get_record(
            record_id, kind=kind, include=include_list, limit=limit
        )
        max_chars = max(200, min(MAX_GET_CHARS, int(max_chars or 20000)))
        return _cap_response(result, max_chars)

    # -- list ---------------------------------------------------------------

    def list(
        self,
        source: str,
        *,
        since: str | None = None,
        until: str | None = None,
        limit: int = 20,
        offset: int = 0,
        status: str | None = None,
        kind: str | None = None,
        conversation_id: str | None = None,
        query: str | None = None,
    ) -> dict[str, Any]:
        _validate_bounds(since, until, self.settings.user_tz)
        name = str(source or "").strip().lower()
        if name == "conversation":
            name = "chat"
        if name not in LIST_SOURCES:
            raise ValueError(
                f"unknown list source {source!r}; expected one of: {', '.join(LIST_SOURCES)}"
            )
        limit = 20 if limit is None else int(limit)
        offset = 0 if offset is None else int(offset)
        if limit < 1:
            raise ValueError("limit must be >= 1")
        limit = min(limit, 100)
        if offset < 0:
            raise ValueError("offset must be >= 0")

        response: dict[str, Any] = {
            "source": name,
            "limit": limit,
            "offset": offset,
            "total": 0,
            "count": 0,
            "items": [],
            "warnings": [],
        }
        if query and str(query).strip():
            query = str(query)[:MAX_QUERY_CHARS]
            tokens = tokenize_query(query)
            if tokens.empty:
                return response
            data = self.records.list_source(
                name,
                since=since,
                until=until,
                status=status,
                kind=kind,
                conversation_id=conversation_id,
            )
            response["warnings"].extend(data.get("warnings", []))
            items = list(data.get("items", []))
            words = tokens.words
            if name in ("chat", "message"):
                search_name = "chat"
                hit_ids: set[str] = set()
                matched_convs: set[str] = set()
                if self.store.source_available(search_name):
                    hits = self.store.search_source(
                        search_name, tokens, since, until, 5000, "any"
                    )
                    hit_ids = {str(h.get("id")) for h in hits}
                    matched_convs = {
                        str((h.get("meta") or {}).get("conversation_id"))
                        for h in hits
                        if (h.get("meta") or {}).get("conversation_id")
                    }
                if name == "chat":
                    filtered = [
                        item
                        for item in items
                        if str(item.get("id")) in matched_convs
                        or any(
                            w in str(item.get("title") or "").casefold()
                            for w in words
                        )
                    ]
                else:
                    filtered = [
                        item
                        for item in items
                        if str(item.get("id")) in hit_ids
                        or any(
                            w
                            in json.dumps(item, ensure_ascii=False, default=str).casefold()
                            for w in words
                        )
                    ]
            else:
                hit_ids = set()
                if name in SUPPORTED_SOURCES and self.store.source_available(name):
                    try:
                        hits = self.store.search_source(
                            name, tokens, since, until, 5000, "any"
                        )
                        hit_ids = {str(h.get("id")) for h in hits}
                    except Exception:  # noqa: BLE001
                        hit_ids = set()
                filtered = [
                    item
                    for item in items
                    if str(item.get("id")) in hit_ids
                    or any(
                        w in json.dumps(item, ensure_ascii=False, default=str).casefold()
                        for w in words
                    )
                ]
            response["total"] = len(filtered)
            sliced = filtered[offset : offset + limit]
            response["items"] = sliced
            response["count"] = len(sliced)
            return response

        data = self.records.list_source(
            name,
            since=since,
            until=until,
            status=status,
            kind=kind,
            conversation_id=conversation_id,
        )
        items = list(data.get("items", []))
        response["total"] = len(items)
        sliced = items[offset : offset + limit]
        response["items"] = sliced
        response["count"] = len(sliced)
        if data.get("summary") is not None:
            response["summary"] = data["summary"]
        response["warnings"].extend(data.get("warnings", []))
        return response

    # -- timeline -----------------------------------------------------------

    def timeline(
        self,
        since: str | None = None,
        until: str | None = None,
        sources: list[str] | tuple[str, ...] | str | None = None,
        limit: int = 50,
        order: str = "desc",
    ) -> dict[str, Any]:
        _validate_bounds(since, until, self.settings.user_tz)
        order_norm = str(order or "desc").strip().lower()
        if order_norm not in ("asc", "desc"):
            raise ValueError("order must be 'asc' or 'desc'")
        limit = max(1, min(int(limit or 50), 200))
        warnings: list[str] = []
        resolved = self._normalize_sources(
            sources, warnings, default=DEFAULT_TIMELINE_SOURCES
        )
        events: list[dict[str, Any]] = []
        for source in resolved:
            if not self.records.has_table(_timeline_table(source)):
                warnings.append(f"source '{source}' unavailable")
                continue
            events.extend(
                self.records.timeline_source(source, since, until, order=order_norm)
            )

        def sort_key(event: dict[str, Any]) -> tuple[datetime, str, str]:
            dt = parse_stored_dt(event.get("date")) or datetime.min.replace(tzinfo=UTC)
            return (dt, str(event.get("source") or ""), str(event.get("id") or ""))

        events.sort(key=sort_key, reverse=(order_norm == "desc"))
        total = len(events)
        source_counts: dict[str, int] = {}
        for event in events:
            src = str(event.get("source") or "")
            source_counts[src] = source_counts.get(src, 0) + 1
        events = events[:limit]
        return {
            "since": since,
            "until": until,
            "sources": resolved,
            "order": order_norm,
            "limit": limit,
            "count": len(events),
            "total": total,
            "has_more": total > len(events),
            "source_counts": source_counts,
            "events": events,
            "warnings": warnings,
        }

    # -- overview -----------------------------------------------------------

    def overview(self) -> dict[str, Any]:
        adapter = self.adapter

        def scalar(sql: str, params: tuple[Any, ...] = (), default: Any = None) -> Any:
            try:
                rows = adapter.rows("potaeto", sql, params, max_rows=1)
                if rows:
                    value = next(iter(rows[0].values()))
                    return default if value is None else value
            except Exception:  # noqa: BLE001 - overview tolerates partial stores
                return default
            return default

        def count(table: str, where: str = "", params: tuple[Any, ...] = ()) -> int:
            if not adapter.table_exists("potaeto", table):
                return 0
            clause = f" WHERE {where}" if where else ""
            value = scalar(f"SELECT COUNT(*) FROM {table}{clause}", params, 0)
            try:
                return int(value or 0)
            except (TypeError, ValueError):
                return 0

        def latest(table: str, column: str, where: str = "") -> str | None:
            if not adapter.table_exists("potaeto", table):
                return None
            clause = f" WHERE {where}" if where else ""
            value = scalar(f"SELECT MAX({column}) FROM {table}{clause}")
            return str(value) if value is not None else None

        databases: dict[str, Any] = {}
        for db_name in ("potaeto", "telemetry", "host", "papers"):
            info: dict[str, Any] = {"available": adapter.available(db_name)}
            if info["available"]:
                try:
                    info["size_bytes"] = adapter.path(db_name).stat().st_size
                except OSError:
                    info["size_bytes"] = None
                try:
                    info["tables"] = len(adapter.tables(db_name))
                except Exception:  # noqa: BLE001
                    info["tables"] = None
                if db_name == "potaeto":
                    raw = scalar("SELECT MAX(version) FROM schema_version")
                    try:
                        info["schema_version"] = int(raw) if raw is not None else None
                    except (TypeError, ValueError):
                        info["schema_version"] = None
                else:
                    counts: dict[str, int] = {}
                    names = {
                        "telemetry": (
                            "sensor_samples",
                            "telemetry_1m",
                            "telemetry_1h",
                            "telemetry_1d",
                        ),
                        "host": ("host_samples", "host_1h", "host_1d"),
                        "papers": ("nodes", "paper_explainers", "edges"),
                    }.get(db_name, ())
                    for table in names:
                        try:
                            if adapter.table_exists(db_name, table):
                                rows = adapter.rows(
                                    db_name, f"SELECT COUNT(*) AS n FROM {table}", max_rows=1
                                )
                                counts[table] = int(rows[0]["n"]) if rows else 0
                        except Exception:  # noqa: BLE001
                            counts[table] = -1
                    info["counts"] = counts
                    if db_name == "telemetry":
                        for col, table in (("ts_ms", "sensor_samples"), ("bucket_ms", "telemetry_1m")):
                            try:
                                if adapter.table_exists(db_name, table):
                                    rows = adapter.rows(
                                        db_name, f"SELECT MAX({col}) AS v FROM {table}", max_rows=1
                                    )
                                    if rows and rows[0].get("v") is not None:
                                        info["latest_ts_ms"] = rows[0]["v"]
                                        break
                            except Exception:  # noqa: BLE001, S110
                                pass
                    elif db_name == "host":
                        try:
                            if adapter.table_exists(db_name, "host_samples"):
                                rows = adapter.rows(
                                    db_name, "SELECT MAX(ts_ms) AS v FROM host_samples", max_rows=1
                                )
                                if rows:
                                    info["latest_ts_ms"] = rows[0].get("v")
                        except Exception:  # noqa: BLE001, S110
                            pass
            databases[db_name] = info

        active_journal = "deleted_at IS NULL AND state != 'deleted'"
        sources = {
            "journal": {
                "active": count("journal_entries", active_journal),
                "deleted": count("journal_entries", "state = 'deleted'"),
                "latest": latest("journal_entries", "captured_at", active_journal),
                "transcript_done": count(
                    "journal_entries", f"{active_journal} AND transcript_status = 'done'"
                ),
                "summary_done": count(
                    "journal_entries", f"{active_journal} AND summary_status = 'done'"
                ),
            },
            "chat": {
                "conversations": count("conversations", "deleted = 0"),
                "messages_non_deleted": count("messages", "deleted = 0"),
                "messages_deleted": count("messages", "deleted = 1"),
                "latest_message_at": latest("messages", "created_at", "deleted = 0"),
            },
            "voice": {
                "clips": count("wearable_audio_clips"),
                "transcript_done": count("wearable_audio_clips", "transcript_status = 'done'"),
                "transcript_pending": count(
                    "wearable_audio_clips", "transcript_status IN ('pending', 'processing')"
                ),
                "latest_created_at": latest("wearable_audio_clips", "created_at"),
            },
            "notes": {
                "active": count("notes", "deleted_at IS NULL"),
                "deleted": count("notes", "deleted_at IS NOT NULL"),
                "latest_captured_at": latest("notes", "captured_at", "deleted_at IS NULL"),
            },
            "memories": {
                "active": count("memories", "deleted = 0 AND status = 'active'"),
                "retracted": count("memories", "deleted = 0 AND status = 'retracted'"),
                "latest_created_at": latest("memories", "created_at", "deleted = 0"),
            },
            "movement": {
                "recorded_or_candidate": count(
                    "movement_sessions", "status IN ('recorded', 'candidate')"
                ),
                "dismissed": count("movement_sessions", "status = 'dismissed'"),
                "latest_started_at": latest(
                    "movement_sessions", "started_at", "COALESCE(status, '') != 'dismissed'"
                ),
                "sessions_total": count("movement_sessions"),
            },
            "wearable": {
                "sessions": count("wearable_sessions"),
                "days": count("wearable_daily_rollups"),
                "latest_day": latest("wearable_daily_rollups", "local_date"),
                "latest_session_started_at": latest("wearable_sessions", "started_at"),
            },
            "goals": {
                "count": count("goals", "deleted_at IS NULL"),
                "active": count("goals", "deleted_at IS NULL AND status = 'active'"),
                "latest_updated_at": latest("goals", "updated_at", "deleted_at IS NULL"),
            },
            "library": {
                "works": count("works", "deleted = 0"),
                "chapters": count("chapters"),
                "bookmarks": count("bookmarks", "deleted = 0"),
                "reading_progress": count("reading_progress"),
            },
            "papers": {
                "count": count("papers"),
                "latest_created_at": latest("papers", "created_at"),
            },
            "patterns": {
                "count": count("patterns"),
                "named": count("patterns", "status = 'named'"),
                "latest_updated_at": latest("patterns", "updated_at"),
            },
            "episodes": {
                "count": count("episodes"),
                "latest_started_ms": scalar("SELECT MAX(start_ms) FROM episodes")
                if adapter.table_exists("potaeto", "episodes")
                else None,
            },
            "jobs": {
                "count": count("jobs"),
                "enabled": count("jobs", "enabled = 1"),
            },
        }

        catalog = [
            {"source": "journal", "description": "Self-journal entries: transcripts, summaries, mood/energy, segments."},
            {"source": "voice", "description": "Watch voice notes (wearable_audio_clips) with transcriptions and linked notes."},
            {"source": "chat", "description": "Potaeto conversations and messages."},
            {"source": "note", "description": "Standalone notes captured from voice, chat, manual, Kindle, audio, or import."},
            {"source": "memory", "description": "Long-term memories including indexed agent-memory nodes and journal memories."},
            {"source": "movement", "description": "Recorded walks/runs: stats, places, route samples, laps, events."},
            {"source": "place", "description": "Saved movement places."},
            {"source": "wearable_day", "description": "Daily wearable rollups: steps, sleep, heart rate, worn time, quality."},
            {"source": "wearable", "description": "Wearable recording sessions and analysis summaries."},
            {"source": "goal", "description": "Polestar goals, milestones, and progress events."},
            {"source": "work", "description": "Library works, chapters, reading/listening progress, and bookmarks."},
            {"source": "paper", "description": "Saved papers with abstracts, metadata, explainers, and concept nodes."},
            {"source": "pattern", "description": "Detected/known room and system patterns with episodes."},
            {"source": "episode", "description": "Individual detected pattern episodes."},
            {"source": "job", "description": "Scheduled Potaeto jobs and recent runs."},
        ]
        try:
            zone = ZoneInfo(self.settings.user_tz)
        except (ZoneInfoNotFoundError, ValueError):
            zone = ZoneInfo("UTC")
        now = datetime.now(UTC)
        return {
            "server": {
                "name": "potaeto",
                "version": self.settings.version,
                "role": self.settings.role,
                "read_only": True,
                "timezone": self.settings.user_tz,
                "now_utc": now.isoformat(timespec="seconds"),
                "now_local": now.astimezone(zone).isoformat(timespec="seconds"),
            },
            "databases": databases,
            "sources": sources,
            "source_catalog": catalog,
            "warnings": [],
        }

    # -- schema -------------------------------------------------------------

    def schema(self) -> dict[str, Any]:
        """Allowlisted table/column metadata for SQL discoverability."""
        databases: dict[str, Any] = {}
        for db_name in ("potaeto", "telemetry", "host", "papers"):
            tables_out: dict[str, Any] = {}
            if not self.adapter.available(db_name):
                databases[db_name] = tables_out
                continue
            try:
                names = sorted(self.adapter.tables(db_name))
            except Exception:  # noqa: BLE001
                databases[db_name] = tables_out
                continue
            for table in names:
                lowered = table.lower()
                if (
                    lowered in SENSITIVE_TABLES
                    or lowered.startswith("sqlite_")
                    or lowered.startswith("pragma_")
                    or lowered == "dbstat"
                    or lowered.startswith("vec_")
                    or _is_shadow_table(lowered)
                ):
                    continue
                try:
                    with self.adapter.open(db_name) as conn:
                        escaped = table.replace('"', '""')
                        cols = conn.execute(
                            f'PRAGMA table_info("{escaped}")'
                        ).fetchall()
                    if not cols:
                        continue
                    tables_out[table] = {
                        "columns": [
                            {
                                "name": str(col[1]),
                                "type": str(col[2] or ""),
                                "notnull": bool(col[3]),
                                "pk": bool(col[5]),
                            }
                            for col in cols
                        ]
                    }
                except Exception:  # noqa: BLE001
                    continue
            databases[db_name] = tables_out
        return {
            "databases": databases,
            "notes": (
                "Sensitive tables are excluded. Timestamp storage varies: most "
                "tables use UTC ISO-8601 or naive UTC strings, some use epoch "
                "milliseconds, and wearable_daily_rollups.local_date is local date."
            ),
        }

    # -- query --------------------------------------------------------------

    def query(
        self,
        database: str = "potaeto",
        sql: str = "",
        limit: int | None = None,
    ) -> dict[str, Any]:
        return self.adapter.run_query(database, sql, limit=limit)


def _timeline_table(source: str) -> str:
    return {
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
    }.get(source, source)


def _cap_response(response: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """Shrink strings/lists/optional keys until JSON fits ``max_chars``."""
    if len(json.dumps(response, ensure_ascii=False, default=str)) <= max_chars:
        return response
    resp = dict(response)
    resp["truncated"] = True

    def size() -> int:
        return len(json.dumps(resp, ensure_ascii=False, default=str))

    for _ in range(200):
        if size() <= max_chars:
            return resp
        excess = size() - max_chars
        if _clip_longest_strings(resp, excess + 16, min_len=80):
            continue
        if _drop_longest_list_item(resp):
            continue
        break
    for _ in range(200):
        if size() <= max_chars:
            return resp
        excess = size() - max_chars
        if _clip_longest_strings(resp, excess + 16, min_len=16):
            continue
        if _drop_longest_list_item(resp):
            continue
        break

    record = resp.get("record")
    if isinstance(record, dict):
        keep = ["id", "prompt_text", "captured_at", "transcript_text", "summary",
                "transcript_status", "summary_status"]
        while size() > max_chars:
            candidates = [k for k in record if k not in keep]
            if not candidates:
                break
            victim = max(
                candidates,
                key=lambda k: len(json.dumps(record[k], ensure_ascii=False, default=str)),
            )
            record.pop(victim)
    for _ in range(200):
        if size() <= max_chars:
            return resp
        if not _clip_longest_strings(resp, size() - max_chars + 8, min_len=4):
            break
    if size() > max_chars:
        record = resp.get("record")
        minimal_record: Any = (
            {"id": record.get("id")} if isinstance(record, dict) else {}
        )
        return {
            "kind": resp.get("kind"),
            "id": resp.get("id"),
            "record": minimal_record,
            "truncated": True,
        }
    return resp


def _normalize_include(include: Any) -> list[str]:
    if include is None:
        return []
    if isinstance(include, str):
        items = [include]
    elif isinstance(include, (list, tuple)):
        items = list(include)
    else:
        return []
    out: list[str] = []
    for item in items[:20]:
        value = str(item or "").strip().lower()[:32]
        if value and value not in out:
            out.append(value)
    return out


def _validate_bounds(
    since: str | None, until: str | None, tz_name: str
) -> None:
    for label, value in (("since", since), ("until", until)):
        if value is None:
            continue
        if len(str(value)) > 64:
            raise ValueError(f"{label} is too long")
        parse_bound(value, end=(label == "until"), tz_name=tz_name)


def _is_shadow_table(name: str) -> bool:
    if "_fts_" not in name:
        return False
    return name.rsplit("_", 1)[-1] in {
        "data", "idx", "content", "docsize", "config",
    }


def _drop_longest_list_item(obj: Any) -> bool:
    holder: dict[str, Any] = {"obj": obj}
    best_path: list[Any] | None = None
    best_len = 0

    def walk(node: Any, path: list[Any]) -> None:
        nonlocal best_path, best_len
        if isinstance(node, list):
            if len(node) > best_len:
                best_len = len(node)
                best_path = list(path)
            for idx, value in enumerate(node):
                walk(value, path + [idx])
        elif isinstance(node, dict):
            for key, value in node.items():
                walk(value, path + [key])

    walk(holder["obj"], [])
    if best_path is None or best_len == 0:
        return False
    target = holder["obj"]
    for key in best_path:
        target = target[key]
    target.pop()
    return True


def _shrink_item_to_fit(
    response: dict[str, Any],
    items: list[dict[str, Any]],
    item: dict[str, Any],
    max_chars: int,
) -> dict[str, Any] | None:
    candidate = dict(item)
    for _ in range(60):
        excess = _encoded_size(response, items + [candidate]) - max_chars
        if excess <= 0:
            return candidate
        if not _clip_longest_strings(candidate, excess + 16, min_len=12):
            return None
    if _encoded_size(response, items + [candidate]) <= max_chars:
        return candidate
    return None


def _shrink_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not items:
        return items
    clipped = [dict(item) for item in items]
    target = clipped[-1]
    if not _clip_longest_strings(target, max(64, len(json.dumps(target)) // 2), min_len=8):
        clipped.pop()
    return clipped


def _clip_longest_strings(obj: Any, cut: int, *, min_len: int = 16) -> bool:
    """Clip the longest string anywhere in ``obj`` by at least ``cut`` chars."""
    holder: dict[str, Any] = {"obj": obj}
    best_path: list[Any] | None = None
    best_len = 0

    def walk(node: Any, path: list[Any]) -> None:
        nonlocal best_path, best_len
        if isinstance(node, str):
            if len(node) > best_len:
                best_len = len(node)
                best_path = list(path)
        elif isinstance(node, dict):
            for key, value in node.items():
                walk(value, path + [key])
        elif isinstance(node, list):
            for idx, value in enumerate(node):
                walk(value, path + [idx])

    walk(holder["obj"], [])
    if best_path is None or best_len <= min_len:
        return False
    parent = holder["obj"]
    for key in best_path[:-1]:
        parent = parent[key]
    last = best_path[-1]
    value = parent[last]
    keep = max(min_len - 1, len(value) - max(cut, 1))
    if keep >= len(value):
        return False
    parent[last] = value[:keep] + "…"
    return True


_SOURCE_ALIASES = {
    "message": "chat",
    "messages": "chat",
    "conversation": "chat",
    "conversations": "chat",
    "journal_entries": "journal",
    "entries": "journal",
    "diary": "journal",
    "books": "work",
    "book": "work",
    "reading": "work",
    "library": "work",
    "voice_note": "voice",
    "voice_notes": "voice",
    "voice_clip": "voice",
    "voice_clips": "voice",
    "goals": "goal",
    "papers": "paper",
    "patterns": "pattern",
    "notes": "note",
    "memories": "memory",
    "places": "place",
    "wearables": "wearable_day",
    "episodes": "episode",
}

_INTENT_SOURCES = {
    "journal": "journal",
    "journals": "journal",
    "diary": "journal",
    "diaries": "journal",
    "goal": "goal",
    "goals": "goal",
    "reading": "work",
    "library": "work",
    "book": "work",
    "books": "work",
    "paper": "paper",
    "papers": "paper",
    "pattern": "pattern",
    "patterns": "pattern",
    "chat": "chat",
    "chats": "chat",
    "conversation": "chat",
    "conversations": "chat",
    "notes": "note",
    "memories": "memory",
    "wearables": "wearable_day",
    "episodes": "episode",
    "jobs": "job",
}


def _list_item_to_hit(source: str, item: dict[str, Any], idx: int) -> dict[str, Any] | None:
    """Convert a list() item into a search-hit-like dict for intent browsing."""
    record_id = str(item.get("id") or "")
    if not record_id:
        return None
    date = None
    title = ""
    snippet = ""
    meta: dict[str, Any] = {}
    if source == "chat":
        date = item.get("created_at")
        title = str(item.get("conversation_title") or "Chat")
        snippet = str(item.get("snippet") or "")
        meta = {
            "conversation_id": item.get("conversation_id"),
            "role": item.get("role"),
            "seq": item.get("seq"),
        }
    elif source == "journal":
        date = item.get("captured_at")
        title = str(item.get("prompt_text") or "Journal entry")
        snippet = str(item.get("snippet") or "")
    elif source == "voice":
        date = item.get("captured_utc_ms") is not None and item.get("created_at") or item.get("created_at")
        title = str(item.get("title") or "Watch voice note")
        snippet = str(item.get("snippet") or "")
        meta = {
            "note_id": item.get("note_id"),
            "duration_ms": item.get("duration_ms"),
            "transcript_status": item.get("transcript_status"),
            "session_id": item.get("session_id"),
        }
    elif source == "note":
        date = item.get("captured_at")
        title = str(item.get("title") or "Note")
        snippet = str(item.get("quote") or item.get("body_snippet") or "")
    elif source == "memory":
        date = item.get("created_at")
        title = f"{str(item.get('kind') or 'fact').capitalize()} memory"
        snippet = str(item.get("snippet") or "")
        meta = {"source_ref": item.get("source_ref"), "kind": item.get("kind")}
    elif source == "movement":
        date = item.get("started_at")
        title = str(item.get("route_label") or item.get("place_name") or item.get("kind") or "Movement")
        snippet = str(item.get("note") or title)
        meta = {"kind": item.get("kind"), "place_name": item.get("place_name")}
    elif source == "place":
        title = str(item.get("name") or "Place")
        snippet = str(item.get("kind") or "")
    elif source == "wearable_day":
        local_date = str(item.get("local_date") or item.get("id") or "")
        date = local_date
        title = f"Wearable day {local_date}"
        snippet = str(item.get("description") or "")
    elif source == "goal":
        date = item.get("updated_at")
        title = str(item.get("title") or "Goal")
        snippet = str(item.get("snippet") or item.get("why") or "")
    elif source == "work":
        date = item.get("updated_at")
        title = str(item.get("title") or "Untitled work")
        snippet = str(item.get("snippet") or item.get("description") or "")
    elif source == "paper":
        date = item.get("created_at")
        title = str(item.get("title") or "Untitled paper")
        snippet = str(item.get("abstract_snippet") or "")
    elif source == "pattern":
        date = item.get("last_seen")
        title = str(item.get("name") or "Unnamed pattern")
        snippet = str(item.get("notes") or item.get("snippet") or "")
    elif source == "episode":
        date = item.get("date")
        title = f"{item.get('kind') or 'episode'} ({item.get('scope') or 'system'})"
        snippet = str(item.get("id") or "")
    elif source == "job":
        date = item.get("last_run") or item.get("next_run")
        title = str(item.get("name") or "Job")
        snippet = str(item.get("schedule") or "")
    else:
        date = item.get("date") or item.get("created_at")
        title = str(item.get("title") or item.get("name") or source)
        snippet = str(item.get("snippet") or "")
    return {
        "source": source,
        "id": record_id,
        "title": title,
        "date": date if isinstance(date, str) else None,
        "score": round(max(0.1, 1.0 - idx * 0.02), 6),
        "snippet": snippet,
        **({"meta": meta} if meta else {}),
    }


def _drop_optional_shell_field(response: dict[str, Any]) -> bool:
    for key in ("next_calls", "warnings", "hint", "source_counts", "shown_counts", "phrases", "terms", "sources"):
        if key in response and response[key]:
            response[key] = [] if isinstance(response[key], list) else ({} if isinstance(response[key], dict) else "")
            return True
    return False


def _compact_recall_shell(response: dict[str, Any], max_chars: int) -> None:
    """Drop non-essential shell fields when the budget is tight."""
    if max_chars < 2500:
        for key in ("next_calls", "warnings", "phrases", "terms", "sources"):
            if key in response:
                response[key] = []
        response["shown_counts"] = {}
        response["source_counts"] = {}
        response["hint"] = "Use get(id)."
        if "query" in response:
            response["query"] = clip(str(response.get("query") or ""), 60)
        response.pop("since", None)
        response.pop("until", None)
        return
    target = max(180, max_chars // 2)
    if _encoded_size(response, []) <= target:
        return
    for key in ("next_calls", "warnings", "phrases", "terms", "sources"):
        if key in response:
            response[key] = []
        if _encoded_size(response, []) <= target:
            return
    if "hint" in response:
        response["hint"] = clip(str(response.get("hint") or ""), 80)
    if _encoded_size(response, []) <= target:
        return
    for key in ("shown_counts", "source_counts"):
        if key in response:
            response[key] = {}
    if "query" in response:
        response["query"] = clip(str(response.get("query") or ""), 80)
    for key in ("since", "until"):
        response.pop(key, None)
        if _encoded_size(response, []) <= target:
            return


def _enforce_recall_budget(
    response: dict[str, Any], max_chars: int, raw_query: str
) -> dict[str, Any]:
    resp = response
    for _ in range(400):
        size = len(json.dumps(resp, ensure_ascii=False, default=str))
        if size <= max_chars:
            return resp
        excess = size - max_chars
        if resp.get("items"):
            if _clip_longest_strings(resp, excess + 16, min_len=8):
                continue
        if resp.get("items"):
            resp["items"] = _shrink_items(resp["items"])
            resp["count"] = len(resp["items"])
            resp["truncated"] = True
            shown: dict[str, int] = {}
            for item in resp["items"]:
                src = str(item.get("source") or "")
                shown[src] = shown.get(src, 0) + 1
            resp["shown_counts"] = shown
            continue
        if _drop_optional_shell_field(resp):
            continue
        if _clip_longest_strings(resp, excess + 16, min_len=4):
            continue
        break
    if len(json.dumps(resp, ensure_ascii=False, default=str)) <= max_chars:
        return resp
    minimal: dict[str, Any] = {
        "query": clip(raw_query, 40),
        "count": 0,
        "items": [],
        "truncated": True,
    }
    if len(json.dumps(minimal, ensure_ascii=False)) > max_chars:
        minimal = {"truncated": True}
    return minimal

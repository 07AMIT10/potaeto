"""MCP server definition: tools, resources and transport-agnostic wiring."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.modules.mcp.config import McpSettings
from app.modules.mcp.db import DatabaseAdapter, DatabaseUnavailable, QueryError
from app.modules.mcp.service import PotaetoService

INSTRUCTIONS = (
    "Potaeto is the user's personal context store on their own machine; this server is "
    "read-only. When the user refers to anything they told, recorded, logged, or did in "
    "Potaeto (journal entries, voice notes and transcriptions, chats, notes, memories, "
    "movement/walks, wearables/sleep/heart rate, goals, reading/library, papers, patterns), "
    "call `recall` first. Pass concise content keywords (not the whole question or source "
    "names); `recall` searches every source with source diversity, adds chat context, and "
    "returns bounded blocks with stable ids. For source-only asks ('what are my goals', "
    "'what was I reading', 'my papers', 'patterns', 'journal', 'chat'), call "
    "`list(source=...)` or let `recall` browse the named source; reading/library/books map "
    "to source `work`, `chat` lists conversations, and `message` lists messages. Use `search` "
    "for a compact ranked hit list, `get(id)` for a full record (kind auto-detected), "
    "`timeline` for a date range (default newest first), `overview` for inventory/health, "
    "and `query` for guarded read-only SQL over allowlisted tables when curated tools are "
    "insufficient (read resource `potaeto://schema` for tables/columns; `potaeto://overview` "
    "and `potaeto://sources` are also available). Date-only since/until bounds are "
    "interpreted in the configured Potaeto timezone shown in `overview.server.timezone` "
    "(or pass ISO timestamps with an offset). Ground answers in returned records, cite "
    "dates and ids, and say so when nothing matches. Never claim data was written or "
    "changed: all tools are read-only."
)

_SOURCES_HELP = (
    "journal, voice (watch voice notes/transcripts), chat, note, memory, movement, place, "
    "wearable_day, goal, work (reading/library/books), paper, pattern"
)

_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


def _error_result(exc: Exception) -> CallToolResult:
    return CallToolResult(
        isError=True,
        content=[TextContent(type="text", text=str(exc) or exc.__class__.__name__)],
    )


async def _run_tool(fn: Any, *args: Any, **kwargs: Any) -> dict[str, Any] | CallToolResult:
    """Run a service call off the event loop; map expected errors to tool errors."""
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except (
        ValueError,
        QueryError,
        DatabaseUnavailable,
        sqlite3.Error,
        OSError,
    ) as exc:
        return _error_result(exc)


def build_server(
    settings: McpSettings, adapter: DatabaseAdapter | None = None
) -> MCPServer:
    """Build the Potaeto context MCP server with all tools and resources."""
    adapter = adapter or DatabaseAdapter(settings)
    service = PotaetoService(adapter, settings)

    server = MCPServer(
        name="potaeto",
        title="Potaeto Context",
        description=(
            "Read-only unified context from the user's Potaeto personal data: journal, "
            "voice notes, chats, notes, memories, movement, wearables, goals, reading, "
            "papers, patterns and telemetry."
        ),
        instructions=INSTRUCTIONS,
        version=settings.version,
        log_level="WARNING",
    )

    @server.tool(
        name="search",
        description=(
            "Search across Potaeto sources and return compact ranked hits with stable ids, "
            "dates and snippets. Sources: "
            f"{_SOURCES_HELP}. "
            "Use `match='all'` to require every term, `match='any'` (default) for ranked "
            "recall. Use concise content keywords, not full questions; for browsing a "
            "source use `list`. Use `recall` when you need richer context blocks instead "
            "of snippets. Date-only bounds use the configured Potaeto timezone."
        ),
        annotations=_READ_ONLY,
        structured_output=False,
    )
    async def search_tool(
        query: str,
        sources: list[str] | str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 10,
        match: str = "any",
    ) -> dict[str, Any] | CallToolResult:
        return await _run_tool(
            service.search,
            query,
            sources=sources,
            since=since,
            until=until,
            limit=limit,
            match=match,
        )

    @server.tool(
        name="recall",
        description=(
            "Primary context tool: given a topic or question, search every Potaeto source "
            "and return ranked context blocks ready to answer from. Journal blocks include "
            "parsed summary + transcript excerpt; voice blocks include transcript + linked "
            "note; chat blocks include neighboring messages and conversation title. "
            "Diversifies across matched sources and dedupes journal-derived memories/linked "
            "notes. Bounded by max_chars; returns source_counts/shown_counts and next_calls. "
            "Source-only asks browse the named source (reading/library/books -> work). Use "
            "this first when the user says 'I told Potaeto...' or asks about their records. "
            "Date-only bounds use the configured Potaeto timezone."
        ),
        annotations=_READ_ONLY,
        structured_output=False,
    )
    async def recall_tool(
        query: str,
        sources: list[str] | str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 8,
        max_chars: int = 12000,
    ) -> dict[str, Any] | CallToolResult:
        return await _run_tool(
            service.recall,
            query,
            sources=sources,
            since=since,
            until=until,
            limit=limit,
            max_chars=max_chars,
        )

    @server.tool(
        name="get",
        description=(
            "Fetch one complete record by id. Kind is auto-detected when omitted; explicit "
            "kinds: journal, voice, conversation, message, note, memory, movement, place, "
            "wearable_day (id is YYYY-MM-DD), wearable, goal, work, paper, pattern, episode, "
            "job. Aliases: voice/voice_note/voice_clip, wearable/wearable_session, chat "
            "(conversation or message by id), book/reading -> work. Use include='route' or "
            "include=['route'] for movement route points. Returns full detail with related "
            "items; response sets truncated=true when max_chars clips content."
        ),
        annotations=_READ_ONLY,
        structured_output=False,
    )
    async def get_tool(
        id: str,
        kind: str | None = None,
        include: list[str] | str | None = None,
        limit: int = 200,
        max_chars: int = 20000,
    ) -> dict[str, Any] | CallToolResult:
        return await _run_tool(
            service.get,
            id,
            kind=kind,
            include=include,
            limit=limit,
            max_chars=max_chars,
        )

    @server.tool(
        name="list",
        description=(
            "Browse a single source with filters and pagination. Sources: journal, voice, "
            "chat, message, note, memory, movement, place, wearable_day, wearable, goal, "
            "work (reading/library/books), paper, pattern, episode, job. Sources differ: "
            "chat lists conversations, message lists messages (filter with conversation_id); "
            "journal kind=modality (video/audio_only) and status=transcript_status; voice "
            "status=transcript_status (pending/done/failed); memory/note/movement accept "
            "status='all' or a specific status; movement includes filtered totals; "
            "wearable_day lists local dates. Supports since/until, status, kind, "
            "conversation_id, query, limit and offset."
        ),
        annotations=_READ_ONLY,
        structured_output=False,
    )
    async def list_tool(
        source: str,
        since: str | None = None,
        until: str | None = None,
        limit: int = 20,
        offset: int = 0,
        status: str | None = None,
        kind: str | None = None,
        conversation_id: str | None = None,
        query: str | None = None,
    ) -> dict[str, Any] | CallToolResult:
        return await _run_tool(
            service.list,
            source,
            since=since,
            until=until,
            limit=limit,
            offset=offset,
            status=status,
            kind=kind,
            conversation_id=conversation_id,
            query=query,
        )

    @server.tool(
        name="timeline",
        description=(
            "Chronological cross-source timeline for a date range. Defaults to journal, "
            "voice, chat, note, movement and wearable_day. Optional sources: "
            f"{_SOURCES_HELP}, plus memory/goal/work/paper/pattern. Dates may be "
            "YYYY-MM-DD or ISO timestamps; order defaults to 'desc' (newest first) or 'asc'. "
            "Returns total/has_more/source_counts."
        ),
        annotations=_READ_ONLY,
        structured_output=False,
    )
    async def timeline_tool(
        since: str | None = None,
        until: str | None = None,
        sources: list[str] | str | None = None,
        limit: int = 50,
        order: str = "desc",
    ) -> dict[str, Any] | CallToolResult:
        return await _run_tool(
            service.timeline,
            since=since,
            until=until,
            sources=sources,
            limit=limit,
            order=order,
        )

    @server.tool(
        name="overview",
        description=(
            "Read-only inventory and health: configured databases, schema version, counts "
            "and latest timestamps for journal, chats, voice clips, notes, memories, "
            "movement, wearables, goals, library, papers, patterns, episodes, jobs, and the "
            "available source catalog, configured timezone and local time. Contains no "
            "secrets or sensitive tables."
        ),
        annotations=_READ_ONLY,
        structured_output=False,
    )
    async def overview_tool() -> dict[str, Any] | CallToolResult:
        return await _run_tool(service.overview)

    @server.tool(
        name="query",
        description=(
            "Run one read-only SQL SELECT/WITH/EXPLAIN statement against an allowlisted "
            "database: potaeto (primary), telemetry, host, or papers. Sensitive tables "
            "(devices, users, settings, journal_settings, pairing_codes, client_operations, "
            "sync_changes) and sqlite_master/PRAGMA are blocked; writes, PRAGMAs, ATTACH, "
            "dangerous functions and multi-statement SQL are rejected; timeout, SQLite "
            "allocation limits, and row/cell caps are enforced (default 200 rows). Read "
            "resource potaeto://schema for allowlisted table/column names. Use curated "
            "tools first; use query for precise follow-up on other tables."
        ),
        annotations=_READ_ONLY,
        structured_output=False,
    )
    async def query_tool(
        sql: str,
        database: str = "potaeto",
        limit: int = 200,
    ) -> dict[str, Any] | CallToolResult:
        return await _run_tool(
            service.query,
            database=database,
            sql=sql,
            limit=limit,
        )

    @server.resource(
        "potaeto://overview",
        name="overview",
        description="Potaeto read-only inventory and health summary.",
        mime_type="application/json",
    )
    async def overview_resource() -> str:
        data = await asyncio.to_thread(service.overview)
        return json.dumps(data, ensure_ascii=False, default=str)

    @server.resource(
        "potaeto://sources",
        name="sources",
        description="Catalog of Potaeto MCP sources and their descriptions.",
        mime_type="application/json",
    )
    async def sources_resource() -> str:
        data = await asyncio.to_thread(service.overview)
        return json.dumps(data.get("source_catalog", []), ensure_ascii=False, default=str)

    @server.resource(
        "potaeto://schema",
        name="schema",
        description="Allowlisted SQL tables and columns per Potaeto database (no sensitive tables).",
        mime_type="application/json",
    )
    async def schema_resource() -> str:
        data = await asyncio.to_thread(service.schema)
        return json.dumps(data, ensure_ascii=False, default=str)

    health_cache: dict[str, float | bool] = {"at": 0.0, "ok": False}

    @server.custom_route("/healthz", methods=["GET"], include_in_schema=False)
    async def healthz(_: Request) -> JSONResponse:
        import time as _time

        now = _time.monotonic()
        if now - float(health_cache["at"]) < 5.0:
            db_ok = bool(health_cache["ok"])
        else:
            db_ok = await asyncio.to_thread(_db_ok, adapter)
            health_cache["at"] = now
            health_cache["ok"] = db_ok
        payload = {
            "status": "ok" if db_ok else "degraded",
            "role": settings.role,
            "version": settings.version,
            "db_ok": db_ok,
        }
        return JSONResponse(payload, status_code=200 if db_ok else 503)

    return server


def _db_ok(adapter: DatabaseAdapter) -> bool:
    try:
        if not adapter.available("potaeto"):
            return False
        rows = adapter.rows("potaeto", "SELECT 1 AS ok", max_rows=1)
        return bool(rows and rows[0].get("ok") == 1)
    except (OSError, sqlite3.Error, DatabaseUnavailable):
        return False
    except Exception:  # noqa: BLE001 - health probe must never raise
        return False

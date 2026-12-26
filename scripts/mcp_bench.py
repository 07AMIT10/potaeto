#!/usr/bin/env python3
"""Reproducible benchmark for the Potaeto MCP server.

Modes:
  service  Seed a synthetic migrated Potaeto DB in a temp dir and time the
           service methods directly (search/recall/get/list/timeline/overview/query).
  stdio    Also launch the real MCP stdio server subprocess against the same
           seeded DB and measure cold handshake, tools/list, and tool calls.

Output is a single JSON document on stdout. All fixture data is synthetic.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import resource
import shlex
import sqlite3
import socket
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_ROOT = REPO_ROOT / "apps" / "orchestrator"
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from app.db.connection import connect_db, run_migrations  # noqa: E402
from app.modules.mcp.config import load_settings  # noqa: E402
from app.modules.mcp.db import DatabaseAdapter  # noqa: E402
from app.modules.mcp.service import PotaetoService  # noqa: E402


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def seed_benchmark_workspace(root: Path, scale: float) -> tuple[dict[str, Path], dict[str, int]]:
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "potaeto.db"
    conn = connect_db(db_path)
    run_migrations(conn)

    def n(base: int, floor: int = 1) -> int:
        return max(floor, int(base * scale))

    counts = {
        "journal_entries": n(60),
        "messages": n(600, 2),
        "memories": n(600),
        "notes": n(80),
        "movement_sessions": n(80),
        "wearable_days": n(40),
        "works": n(10),
        "patterns": n(20),
        "episodes": n(100),
        "papers": 2,
    }
    anchor = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)

    conn.execute(
        "INSERT OR IGNORE INTO devices (id, user_id, name, token_hash) "
        "VALUES ('d_bench', 'u_local', 'bench-watch', 'bench-hash')"
    )
    conn.execute(
        "INSERT INTO conversations (id, user_id, entity_id, title, created_at, updated_at) "
        "VALUES ('c_bench', 'u_local', 'e_bench', 'Benchmark chat', ?, ?)",
        (_iso(anchor - timedelta(days=10)), _iso(anchor)),
    )

    # Journal entries + FTS rows.
    for i in range(counts["journal_entries"]):
        captured = anchor - timedelta(days=i % 60, hours=i % 12)
        text = (
            f"Benchmark journal {i}: movement mapping notes for day {i}."
            if i % 5 == 0
            else f"Benchmark journal {i}: general reflection about work and reading."
        )
        if i == 0:
            text += " zephyr rare marker"
        summary = {
            "facts": [f"Fact {i} about movement mapping" if i % 5 == 0 else f"Fact {i}"],
            "people": ["Alex"],
            "open_loops": [f"Open loop {i}"],
            "verbatim_quote": f"quote {i}",
            "mood_language": "neutral",
            "crisis_flag": False,
        }
        entry_id = f"j_bench_{i}"
        conn.execute(
            """
            INSERT INTO journal_entries (
                id, user_id, device_id, session_id, captured_at, state, duration_sec,
                modality, prompt_text, segment_count, transcript_text, transcript_status,
                summary_json, summary_status
            ) VALUES (?, 'u_local', 'd_bench', ?, ?, 'server_verified', 60.0, 'video', ?, 1, ?, 'done', ?, 'done')
            """,
            (
                entry_id,
                f"sess-{i}",
                _iso(captured),
                f"Prompt {i}",
                text,
                json.dumps(summary),
            ),
        )
        conn.execute(
            "INSERT INTO journal_fts (entry_id, user_id, summary, transcript) VALUES (?, 'u_local', ?, ?)",
            (entry_id, " ".join(summary["facts"]), text),
        )

    # Messages (FTS triggers populate messages_fts).
    for i in range(counts["messages"]):
        created = anchor - timedelta(days=i % 45, minutes=i)
        content = (
            f"Message {i}: I told you about movement mapping and the bench plan."
            if i % 10 == 0
            else f"Message {i}: casual benchmark conversation line."
        )
        conn.execute(
            "INSERT INTO messages (id, seq, conversation_id, user_id, role, content, created_at) "
            "VALUES (?, ?, 'c_bench', 'u_local', ?, ?, ?)",
            (f"m_bench_{i}", i + 1, "user" if i % 2 == 0 else "assistant", content, _iso(created)),
        )

    # Memories.
    for i in range(counts["memories"]):
        created = anchor - timedelta(days=i % 50, minutes=i)
        content = (
            f"Memory {i}: movement mapping insight recorded during benchmark."
            if i % 10 == 0
            else f"Memory {i}: general long-term fact about projects and habits."
        )
        if i == 0:
            content += " zephyr rare marker"
        conn.execute(
            "INSERT INTO memories (id, user_id, kind, content, source, confidence, scope, status, deleted, created_at, updated_at) "
            "VALUES (?, 'u_local', 'fact', ?, 'benchmark', 0.7, 'global', 'active', 0, ?, ?)",
            (f"mem_bench_{i}", content, _iso(created), _iso(created)),
        )

    # Notes.
    for i in range(counts["notes"]):
        captured = anchor - timedelta(days=i % 40, hours=i % 6)
        conn.execute(
            "INSERT INTO notes (id, user_id, title, quote, body, source, status, tags_json, captured_at, created_at, updated_at) "
            "VALUES (?, 'u_local', ?, ?, ?, 'manual', 'confirmed', '[\"bench\"]', ?, ?, ?)",
            (
                f"note_bench_{i}",
                f"Benchmark note {i}",
                f"movement mapping quote {i}" if i % 4 == 0 else f"quote {i}",
                f"benchmark body {i}",
                _iso(captured),
                _iso(captured),
                _iso(captured),
            ),
        )

    # Movement.
    conn.execute(
        "INSERT INTO movement_places (id, user_id, name, lat_e7, lon_e7, radius_m, kind, created_at, updated_at) "
        "VALUES ('plc_bench', 'u_local', 'Benchmark Park', 100000000, 200000000, 150, 'park', ?, ?)",
        (_iso(anchor), _iso(anchor)),
    )
    for i in range(counts["movement_sessions"]):
        started = anchor - timedelta(days=i % 45, hours=i % 10)
        ended = started + timedelta(minutes=30)
        dist = 1000.0 + (i % 7) * 250.0
        conn.execute(
            """
            INSERT INTO movement_sessions (
                id, user_id, kind, source, status, started_at, ended_at, duration_s, moving_s,
                distance_m, ascent_m, descent_m, avg_speed_mps, avg_pace_s_km, steps, cadence_spm,
                point_count, confidence, place_id, route_label, note, created_at, updated_at
            ) VALUES (?, 'u_local', 'walk', 'auto', 'recorded', ?, ?, 1800, 1700, ?, 10.0, 8.0,
                      1.2, 830.0, 2500, 95.0, 20, 0.9, 'plc_bench', ?, ?, ?, ?)
            """,
            (
                f"act_bench_{i}",
                _iso(started),
                _iso(ended),
                dist,
                f"Bench walk {i}",
                "movement mapping walk in the park" if i % 6 == 0 else "evening walk",
                _iso(ended),
                _iso(ended),
            ),
        )
        conn.executemany(
            "INSERT INTO movement_samples (session_id, seq, t_ms, lat_e7, lon_e7, ele_m, accuracy_m, speed_mps, hr) "
            "VALUES (?, ?, ?, ?, ?, ?, 5.0, 1.2, 105)",
            [
                (
                    f"act_bench_{i}",
                    seq,
                    int((started + timedelta(minutes=seq)).timestamp() * 1000),
                    100000000 + seq * 1000,
                    200000000 + seq * 1000,
                    920.0 + seq,
                )
                for seq in range(20)
            ],
        )

    # Wearables + notes/clips.
    for i in range(counts["wearable_days"]):
        day = (anchor - timedelta(days=i)).strftime("%Y-%m-%d")
        conn.execute(
            "INSERT INTO wearable_daily_rollups (user_id, local_date, tz_name, session_count, chunk_count, "
            "steps_delta, active_min, worn_min, hr_mean, sleep_tst_min, sleep_efficiency, quality_tier, "
            "body_json, pipeline_ver, computed_at) VALUES ('u_local', ?, 'UTC', 1, 10, ?, 30.0, 400.0, "
            "72.0, 400.0, 88.0, 'high', '{}', 'rollup-v1', ?)",
            (day, 5000 + i * 10, _iso(anchor)),
        )
    conn.execute(
        "INSERT INTO wearable_sessions (id, user_id, device_id, status, started_at, ended_at, "
        "anchor_utc_ms, anchor_elapsed_ns, created_at, updated_at) VALUES ('ws_bench', 'u_local', "
        "'d_bench', 'completed', ?, ?, 1797897600000, 0, ?, ?)",
        (_iso(anchor), _iso(anchor), _iso(anchor), _iso(anchor)),
    )
    conn.execute(
        "INSERT INTO wearable_audio_clips (id, user_id, device_id, session_id, duration_ms, sample_rate, "
        "byte_size, sha256, rel_path, created_at, transcript_text, transcript_status) VALUES "
        "('wclip_bench', 'u_local', 'd_bench', 'ws_bench', 60000, 16000, 1000, 'bench-sha', "
        "'bench.wav', ?, 'Watch voice note about movement mapping benchmark.', 'done')",
        (_iso(anchor),),
    )

    # Goal.
    conn.execute(
        "INSERT INTO goals (id, user_id, title, why, horizon, status, created_at, updated_at) "
        "VALUES ('goal_bench', 'u_local', 'Benchmark goal', 'movement mapping and focus', '1y', "
        "'active', ?, ?)",
        (_iso(anchor), _iso(anchor)),
    )

    # Works + reading.
    for i in range(counts["works"]):
        conn.execute(
            "INSERT INTO works (id, user_id, title, author, description, source, total_seconds, "
            "chapter_count, status, updated_at) VALUES (?, 'u_local', ?, 'Alex Author', "
            "'movement mapping systems benchmark book', 'personal', 3600, 1, 'ready', ?)",
            (f"w_bench_{i}", f"Benchmark Book {i}", _iso(anchor - timedelta(days=i))),
        )

    # Papers.
    for i in range(counts["papers"]):
        conn.execute(
            "INSERT INTO papers (id, user_id, title, authors_json, source_kind, source_ref, status, "
            "meta_json, created_at) VALUES (?, 'u_local', ?, '[\"Alex Author\"]', 'arxiv', ?, "
            "'ready', ?, ?)",
            (
                f"p_bench_{i}",
                f"Benchmark Paper {i} on movement mapping",
                f"bench.{i}",
                json.dumps({"metadata": {"abstract": "movement mapping abstract benchmark"}}),
                _iso(anchor - timedelta(days=i)),
            ),
        )

    # Patterns + episodes.
    for i in range(counts["patterns"]):
        conn.execute(
            "INSERT INTO patterns (id, name, scope, kind, status, signature_json, schedule_json, "
            "confidence, occurrence_count, first_seen_ms, last_seen_ms, created_by, notes, dedupe_key, "
            "created_at, updated_at) VALUES (?, ?, 'room', 'light_step', 'named', '{}', '{}', 0.8, "
            "3, 1797900000000, 1798000000000, 'user', ?, ?, ?, ?)",
            (
                f"pat_bench_{i}",
                f"Benchmark lamp {i}",
                "movement mapping pattern notes" if i % 5 == 0 else "pattern notes",
                f"dedupe-bench-{i}",
                _iso(anchor),
                _iso(anchor),
            ),
        )
    for i in range(counts["episodes"]):
        conn.execute(
            "INSERT INTO episodes (id, pattern_id, scope, kind, start_ms, end_ms, score, quality, "
            "signals_json, evidence_json, status, dedupe_key, created_at) VALUES (?, NULL, 'room', "
            "'light_step', ?, ?, 0.8, 0.9, '{}', '{}', 'detected', ?, ?)",
            (
                f"ep_bench_{i}",
                1797900000000 + i * 60_000,
                1797900000000 + i * 60_000 + 30_000,
                f"dedupe-ep-bench-{i}",
                _iso(anchor),
            ),
        )
    conn.commit()
    conn.close()

    # Telemetry / host / papers sidecars.
    telemetry_path = data_dir / "telemetry.db"
    tconn = sqlite3.connect(telemetry_path)
    tconn.execute("CREATE TABLE telemetry_1m (bucket_ms INTEGER PRIMARY KEY, n INTEGER, temp_avg REAL)")
    tconn.executemany(
        "INSERT INTO telemetry_1m VALUES (?, 10, 21.5)",
        [(1797900000000 + i * 60000,) for i in range(n(100, 1))],
    )
    tconn.commit()
    tconn.close()

    host_path = data_dir / "host.db"
    hconn = sqlite3.connect(host_path)
    hconn.execute("CREATE TABLE host_samples (ts_ms INTEGER PRIMARY KEY, cpu_temp_c REAL)")
    hconn.executemany(
        "INSERT INTO host_samples VALUES (?, 48.0)",
        [(1797900000000 + i * 60000,) for i in range(n(100, 1))],
    )
    hconn.commit()
    hconn.close()

    papers_dir = data_dir / "papers"
    papers_dir.mkdir()
    papers_path = papers_dir / "papers.db"
    pconn = sqlite3.connect(papers_path)
    pconn.execute(
        "CREATE TABLE paper_explainers (explainer_id TEXT PRIMARY KEY, paper_id TEXT, "
        "user_id TEXT, calibration_id TEXT, calibration_json TEXT, html_relpath TEXT, "
        "public_html_relpath TEXT, qa_report_json TEXT, created_at TEXT, updated_at TEXT)"
    )
    pconn.execute(
        "INSERT INTO paper_explainers VALUES ('ex_bench', 'p_bench_0', 'u_local', NULL, "
        "'{}', 'p_bench_0/explainers/ex_bench.html', '', '{\"status\": \"ok\"}', "
        "'2026-12-20T00:00:00Z', '2026-12-20T00:00:00Z')"
    )
    pconn.execute(
        "CREATE TABLE nodes (node_id TEXT PRIMARY KEY, user_id TEXT, paper_id TEXT, "
        "node_type TEXT, layer TEXT, title TEXT, content TEXT, json_payload TEXT, "
        "visibility TEXT, confidence REAL, created_at TEXT)"
    )
    pconn.execute(
        "INSERT INTO nodes VALUES ('node_bench', 'u_local', 'p_bench_0', 'concept', "
        "'structural', 'Movement mapping concept', 'Synthetic concept content', '{}', "
        "'private_user', 0.9, '2026-12-20T00:00:00Z')"
    )
    pconn.commit()
    pconn.close()

    return (
        {
            "db_path": db_path,
            "telemetry_db_path": telemetry_path,
            "host_db_path": host_path,
            "papers_db_path": papers_path,
        },
        counts,
    )


def _stats(values: list[float]) -> dict[str, Any]:
    ordered = sorted(values)
    count = len(ordered)
    if count == 0:
        return {"n": 0, "min_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0, "mean_ms": 0.0}
    p95_idx = max(0, math.ceil(0.95 * count) - 1)
    return {
        "n": count,
        "min_ms": round(ordered[0], 3),
        "p50_ms": round(ordered[count // 2], 3),
        "p95_ms": round(ordered[p95_idx], 3),
        "max_ms": round(ordered[-1], 3),
        "mean_ms": round(sum(ordered) / count, 3),
    }


def _measure(fn: Any, iterations: int, warmup: int) -> dict[str, Any]:
    for _ in range(warmup):
        fn()
    samples: list[float] = []
    for _ in range(iterations):
        started = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - started) * 1000.0)
    return _stats(samples)


def _env_for(paths: dict[str, Path]) -> dict[str, str]:
    return {
        "POTAETO_DB_PATH": str(paths["db_path"]),
        "POTAETO_TELEMETRY_DB_PATH": str(paths["telemetry_db_path"]),
        "POTAETO_HOST_DB_PATH": str(paths["host_db_path"]),
        "POTAETO_PAPERS_DB_PATH": str(paths["papers_db_path"]),
        "POTAETO_MCP_ROLE": "benchmark",
    }


def _rss_mb(who: int = resource.RUSAGE_SELF) -> float:
    return round(resource.getrusage(who).ru_maxrss / 1024.0, 1)


def run_service_benchmark(
    paths: dict[str, Path], iterations: int, warmup: int
) -> dict[str, Any]:
    settings = load_settings(_env_for(paths), transport="stdio")
    service = PotaetoService(DatabaseAdapter(settings), settings)
    ops = {
        "search_common": lambda: _validate_tool_result(
            "search_common", service.search("movement mapping", limit=10)
        ),
        "search_rare": lambda: service.search("zephyr", limit=10),
        "recall_common": lambda: _validate_tool_result(
            "recall_common", service.recall("movement mapping", limit=5, max_chars=12000)
        ),
        "get_journal": lambda: service.get("j_bench_0"),
        "get_movement": lambda: service.get("act_bench_0", include=["route"]),
        "list_movement": lambda: service.list("movement", limit=20),
        "list_message": lambda: service.list("message", limit=20),
        "timeline_30d": lambda: service.timeline(
            since="2026-11-20", until="2026-12-25", limit=50
        ),
        "overview": lambda: service.overview(),
        "query_count": lambda: service.query(
            "potaeto", "SELECT COUNT(*) AS n FROM journal_entries WHERE deleted_at IS NULL"
        ),
    }
    results = {
        name: _measure(fn, iterations, warmup) for name, fn in ops.items()
    }
    return {"operations": results, "rss_self_mb": _rss_mb()}


def _validate_tool_result(op_name: str, payload: dict[str, Any]) -> None:
    if not isinstance(payload, dict):
        raise RuntimeError(f"{op_name}: result is not an object")
    if op_name.startswith("search"):
        if not isinstance(payload.get("hits"), list) or "source_counts" not in payload:
            raise RuntimeError(f"{op_name}: malformed search result")
    elif op_name.startswith("recall"):
        if not isinstance(payload.get("items"), list) or "source_counts" not in payload:
            raise RuntimeError(f"{op_name}: malformed recall result")
    elif op_name.startswith("get"):
        if not isinstance(payload.get("record"), dict) or not payload.get("kind"):
            raise RuntimeError(f"{op_name}: malformed get result")
    elif op_name.startswith("list"):
        if not isinstance(payload.get("items"), list) or "total" not in payload:
            raise RuntimeError(f"{op_name}: malformed list result")
    elif op_name.startswith("timeline"):
        if not isinstance(payload.get("events"), list) or "total" not in payload:
            raise RuntimeError(f"{op_name}: malformed timeline result")
    elif op_name == "overview":
        if payload.get("server", {}).get("name") != "potaeto":
            raise RuntimeError("overview: missing server identity")
    elif op_name.startswith("query"):
        if not isinstance(payload.get("rows"), list):
            raise RuntimeError(f"{op_name}: malformed query result")


def _read_proc_rss_mb(pid: int) -> float:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return round(float(line.split()[1]) / 1024.0, 1)
    except (OSError, ValueError):
        pass
    return 0.0


STDIO_CALLS: dict[str, tuple[str, dict[str, Any]]] = {
    "search_common": ("search", {"query": "movement mapping", "limit": 10}),
    "search_rare": ("search", {"query": "zephyr", "limit": 10}),
    "recall_common": (
        "recall",
        {"query": "movement mapping", "limit": 5, "max_chars": 12000},
    ),
    "get_journal": ("get", {"id": "j_bench_0"}),
    "get_movement": ("get", {"id": "act_bench_0", "include": ["route"]}),
    "list_movement": ("list", {"source": "movement", "limit": 20}),
    "list_message": ("list", {"source": "message", "limit": 20}),
    "timeline_30d": (
        "timeline",
        {"since": "2026-11-20", "until": "2026-12-25", "limit": 50},
    ),
    "overview": ("overview", {}),
    "query_count": (
        "query",
        {
            "database": "potaeto",
            "sql": "SELECT COUNT(*) AS n FROM journal_entries WHERE deleted_at IS NULL",
        },
    ),
}


async def _run_stdio_async(
    paths: dict[str, Path], iterations: int, warmup: int
) -> dict[str, Any]:
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    env = dict(_env_for(paths))
    env["PATH"] = "/usr/local/bin:/usr/bin:/bin"
    pidfile = paths["db_path"].parent / "stdio.pid"
    shell_cmd = (
        f"echo $$ > {shlex.quote(str(pidfile))}; "
        f"exec {shlex.quote(sys.executable)} -m app.modules.mcp.stdio"
    )
    params = StdioServerParameters(
        command="/bin/sh",
        args=["-c", shell_cmd],
        env=env,
        cwd=str(APP_ROOT),
    )
    started = time.perf_counter()
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            cold_start_ms = (time.perf_counter() - started) * 1000.0
            t0 = time.perf_counter()
            tools = await session.list_tools()
            tools_list_ms = (time.perf_counter() - t0) * 1000.0
            pid = int(pidfile.read_text().strip())
            child_rss_mb = _read_proc_rss_mb(pid)

            async def timed_call(tool_name: str, args: dict[str, Any]) -> float:
                t = time.perf_counter()
                result = await session.call_tool(tool_name, args)
                elapsed = (time.perf_counter() - t) * 1000.0
                if result.is_error:
                    raise RuntimeError(f"tool {tool_name} failed: {result.content}")
                payload = json.loads(result.content[0].text)
                _validate_tool_result(tool_name, payload)
                return elapsed

            results: dict[str, Any] = {}
            for op_name, (tool_name, args) in STDIO_CALLS.items():
                for _ in range(warmup):
                    await timed_call(tool_name, args)
                samples = [await timed_call(tool_name, args) for _ in range(iterations)]
                results[op_name] = _stats(samples)
            return {
                "stdio": {
                    "cold_start_ms": round(cold_start_ms, 3),
                    "tools_list_ms": round(tools_list_ms, 3),
                    "tool_count": len(tools.tools),
                    "protocol_version": init.protocol_version,
                    "rss_mb": child_rss_mb,
                },
                "operations": results,
            }


async def _run_http_async(
    paths: dict[str, Path], iterations: int, warmup: int
) -> dict[str, Any]:
    import httpx2
    import uvicorn
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    from app.modules.mcp.http import create_http_app

    env = _env_for(paths)
    env["POTAETO_MCP_TOKEN"] = "bench-token"
    env["POTAETO_MCP_HOST"] = "127.0.0.1"
    settings = load_settings(env, transport="http")
    app = create_http_app(settings)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    )
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.02)
    if not server.started:
        raise RuntimeError("HTTP benchmark server did not start")
    try:
        headers = {"Authorization": "Bearer bench-token"}
        async with httpx2.AsyncClient(headers=headers, timeout=60) as client:
            async with streamable_http_client(
                f"http://127.0.0.1:{port}/mcp", http_client=client
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    t0 = time.perf_counter()
                    init = await session.initialize()
                    init_ms = (time.perf_counter() - t0) * 1000.0
                    t0 = time.perf_counter()
                    tools = await session.list_tools()
                    tools_list_ms = (time.perf_counter() - t0) * 1000.0

                    async def timed_call(tool_name: str, args: dict[str, Any]) -> float:
                        t = time.perf_counter()
                        result = await session.call_tool(tool_name, args)
                        elapsed = (time.perf_counter() - t) * 1000.0
                        if result.is_error:
                            raise RuntimeError(f"tool {tool_name} failed: {result.content}")
                        _validate_tool_result(tool_name, json.loads(result.content[0].text))
                        return elapsed

                    results: dict[str, Any] = {}
                    for op_name, (tool_name, args) in STDIO_CALLS.items():
                        for _ in range(warmup):
                            await timed_call(tool_name, args)
                        samples = [
                            await timed_call(tool_name, args) for _ in range(iterations)
                        ]
                        results[op_name] = _stats(samples)

                    async def concurrent_one() -> float:
                        return await timed_call(
                            "recall",
                            {"query": "movement mapping", "limit": 4, "max_chars": 8000},
                        )

                    t0 = time.perf_counter()
                    lats = await asyncio.gather(*(concurrent_one() for _ in range(12)))
                    wall = (time.perf_counter() - t0) * 1000.0
                    return {
                        "http": {
                            "init_ms": round(init_ms, 3),
                            "tools_list_ms": round(tools_list_ms, 3),
                            "tool_count": len(tools.tools),
                            "protocol_version": init.protocol_version,
                            "rss_mb": _rss_mb(),
                            "concurrent_12_wall_ms": round(wall, 3),
                            "concurrent_12_p50_ms": round(_stats(lats)["p50_ms"], 3),
                            "concurrent_12_max_ms": round(_stats(lats)["max_ms"], 3),
                        },
                        "operations": results,
                    }
    finally:
        server.should_exit = True
        await task


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("service", "stdio", "http"), default="service")
    parser.add_argument("--iterations", type=int, default=20)
    parser.add_argument("--warmup", type=int, default=3)
    parser.add_argument(
        "--scale",
        type=float,
        default=1.0,
        help="Dataset size multiplier (default 1.0; 0.05 for a fast smoke run)",
    )
    args = parser.parse_args(argv)
    iterations = max(1, int(args.iterations))
    warmup = max(0, int(args.warmup))
    scale = max(0.01, float(args.scale))

    with tempfile.TemporaryDirectory(prefix="potaeto-mcp-bench-") as tmp:
        paths, dataset = seed_benchmark_workspace(Path(tmp), scale)
        payload: dict[str, Any] = {
            "mode": args.mode,
            "python": sys.version.split()[0],
            "iterations": iterations,
            "warmup": warmup,
            "scale": scale,
            "dataset": dataset,
        }
        if args.mode == "service":
            payload.update(run_service_benchmark(paths, iterations, warmup))
        elif args.mode == "stdio":
            payload.update(asyncio.run(_run_stdio_async(paths, iterations, warmup)))
            payload["rss_self_mb"] = _rss_mb()
        else:
            payload.update(asyncio.run(_run_http_async(paths, iterations, warmup)))
            payload["rss_self_mb"] = _rss_mb()
        print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

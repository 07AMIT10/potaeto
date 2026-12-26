"""Awareness context, chat tools, and scheduled-job seeding.

The context builder is read-only and must never raise: a missing or empty
telemetry/host store degrades to an empty block so a chat turn keeps working.
The chat tools are thin wrappers over the same service the API uses, and the
job seed is idempotent by ``idempotency_key``.
"""

from __future__ import annotations

import asyncio
import inspect
import sqlite3
import threading
import time
from contextlib import suppress
from datetime import UTC, datetime

import pytest

from app.agent.context import ContextBuilder
from app.agent.prompts import build_system_prompt
from app.config import Settings
from app.db.repositories.jobs import JobRepo
from app.modules.patterns.repo import EpisodeRepo, PatternRepo
from app.modules.patterns.context import build_awareness_context, build_prompt_summary
from app.modules.patterns.jobs import ensure_pattern_jobs
from app.modules.patterns.service import PatternService
from app.modules.patterns.tools import PatternTools

HOUR_MS = 3_600_000


def _seed_telemetry(path, *, now_ms: int) -> None:
    from app.modules.telemetry.connection import connect_telemetry_db
    from app.modules.telemetry.schema import ensure_telemetry_schema

    conn = connect_telemetry_db(path)
    ensure_telemetry_schema(conn)
    for offset_minutes, temp in ((1, 27.1), (2, 27.0)):
        conn.execute(
            """
            INSERT INTO telemetry_1m (
                bucket_ms, n, n_temp, n_hum, n_light, n_sound,
                temp_avg, hum_avg, light_avg, sound_avg, state_last
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_ms - offset_minutes * 60_000,
                12,
                12,
                12,
                12,
                12,
                temp,
                74.0,
                0.0,
                1.5,
                "idle",
            ),
        )
    conn.commit()
    conn.close()


def _seed_host(path, *, now_ms: int) -> None:
    from app.modules.telemetry.connection import connect_host_db
    from app.modules.telemetry.host_schema import ensure_host_schema

    conn = connect_host_db(path)
    ensure_host_schema(conn)
    conn.execute(
        """
        INSERT INTO host_samples (
            ts_ms, cpu_pct, load1, mem_used_pct, mem_avail_mb, cpu_temp_c,
            disk_used_pct, ac_online, session_locked, wifi_rssi_dbm
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (now_ms - 60_000, 12.5, 0.4, 81.0, 1_400.0, 63.0, 25.0, 1, 0, -48),
    )
    conn.commit()
    conn.close()


def test_context_shape(db, tmp_path):
    context = build_awareness_context(
        db,
        telemetry_db_path=tmp_path / "telemetry.db",
        host_db_path=tmp_path / "host.db",
        window_hours=24,
    )
    assert set(context) >= {"room", "host", "episodes", "patterns", "alerts", "generated_at"}
    summary = build_prompt_summary(context)
    assert "Room:" in summary
    assert "Host:" in summary


def test_missing_stores_degrade_to_empty_without_raising(db, tmp_path):
    from app.modules.hardware import get_alert_manager

    # Alert manager is process-global and other tests may have observed a hot
    # host CPU; isolate this test from that real-host signal.
    get_alert_manager().reset()
    context = build_awareness_context(
        db,
        telemetry_db_path=tmp_path / "nope" / "telemetry.db",
        host_db_path=tmp_path / "nope" / "host.db",
    )

    assert context["room"] is None
    assert context["host"] is None
    assert context["episodes"] == []
    assert context["patterns"] == []
    assert context["alerts"] == []
    assert context["data_quality"]["telemetry_available"] is False
    assert context["data_quality"]["host_available"] is False
    summary = build_prompt_summary(context)
    assert "Room: no recent data." in summary
    assert "Host: no recent data." in summary


def test_context_reads_latest_room_and_host_state(db, tmp_path):
    now_ms = int(time.time() * 1000)
    telemetry_path = tmp_path / "telemetry.db"
    host_path = tmp_path / "host.db"
    _seed_telemetry(telemetry_path, now_ms=now_ms)
    _seed_host(host_path, now_ms=now_ms)

    context = build_awareness_context(
        db,
        telemetry_db_path=telemetry_path,
        host_db_path=host_path,
        window_hours=1,
        timezone="UTC",
    )

    assert context["room"]["temp_c"] == 27.1
    assert context["room"]["age_min"] >= 0
    assert context["host"]["cpu_temp_c"] == 63.0
    assert context["host"]["age_min"] >= 0
    assert context["data_quality"]["telemetry_available"] is True
    assert context["data_quality"]["host_available"] is True
    summary = build_prompt_summary(context)
    assert "27.1" in summary
    assert "63" in summary


def test_summary_lists_named_patterns(db, tmp_path):
    PatternRepo(db).create(
        scope="room",
        kind="light_step",
        status="named",
        name="evening lights",
        signature_json={
            "version": 1,
            "variants": [
                {
                    "signals": [],
                    "order": [],
                    "duration": {"median_s": 600},
                    "time_of_day": {"median_local": "19:40", "mad_min": 5},
                    "weekdays": [0, 1, 2],
                }
            ],
        },
        schedule_json={"days": "daily", "typical_duration_min": 10},
        confidence=0.7,
        occurrence_count=4,
        first_seen_ms=1,
        last_seen_ms=int(time.time() * 1000),
        dedupe_key="p1",
    )

    context = build_awareness_context(
        db,
        telemetry_db_path=tmp_path / "telemetry.db",
        host_db_path=tmp_path / "host.db",
    )
    summary = build_prompt_summary(context)

    assert "Known patterns:" in summary
    assert "evening lights" in summary


def _episode(
    db,
    *,
    quality: float = 0.9,
    offset_hours: int = -1,
    pattern_id=None,
    kind: str = "light_step",
    ended: bool = True,
    truncated: bool = False,
):
    now_ms = int(time.time() * 1000)
    start_ms = now_ms + offset_hours * HOUR_MS
    end_ms = start_ms + 30 * 60_000
    light_end = start_ms + 92 * 60_000
    return EpisodeRepo(db).create(
        scope="room",
        kind=kind,
        start_ms=start_ms,
        end_ms=max(end_ms, light_end),
        score=0.9,
        quality=quality,
        pattern_id=pattern_id,
        ended=ended,
        truncated=truncated,
        signals_json={
            "light": {
                "before": 0.0,
                "during": 40.0,
                "delta": 40.0,
                "start_ms": start_ms,
                "end_ms": light_end,
            },
            "sound": {
                "before": 1.0,
                "during": 6.0,
                "delta": 5.0,
                "start_ms": start_ms + 5 * 60_000,
                "end_ms": end_ms,
            },
        },
        evidence_json={"coverage": quality, "gap_count": 0},
        dedupe_key=f"ep:{start_ms}",
    )


def test_summary_marks_open_episode_in_progress_and_keeps_completed(db, tmp_path):
    completed = _episode(db, offset_hours=-2, kind="light_step")
    open_run = _episode(
        db, offset_hours=-1, kind="sound_episode", ended=False, truncated=False
    )

    context = build_awareness_context(
        db,
        telemetry_db_path=tmp_path / "telemetry.db",
        host_db_path=tmp_path / "host.db",
        timezone="UTC",
    )
    summary = build_prompt_summary(context)

    by_id = {episode["id"]: episode for episode in context["episodes"]}
    assert by_id[completed.id]["ended"] is True
    assert by_id[completed.id]["truncated"] is False
    assert by_id[open_run.id]["ended"] is False
    assert by_id[open_run.id]["truncated"] is False

    # The completed run is still rendered as the last finished episode.
    assert "light step" in summary
    # The open run is labelled in progress and never gets an end-time span.
    assert "sound episode started at" in summary
    assert "still in progress" in summary
    assert "(sound episode)" not in summary
    open_start = datetime.fromtimestamp(open_run.start_ms / 1000, tz=UTC)
    assert f"{open_start:%H:%M}-" not in summary


def test_pattern_tools_expose_the_four_tools(db):
    tools = PatternTools(db, PatternService(db), timezone="UTC")

    assert set(tools.as_tool_map()) == {
        "pattern_name",
        "awareness_context",
        "patterns_detect",
        "patterns_daily",
    }


def test_detection_tools_are_coroutine_functions(db):
    tools = PatternTools(db, PatternService(db), timezone="UTC")

    assert inspect.iscoroutinefunction(tools.patterns_detect)
    assert inspect.iscoroutinefunction(tools.patterns_daily)
    assert inspect.iscoroutinefunction(tools.as_tool_map()["patterns_detect"])


async def test_patterns_detect_runs_detection_off_the_event_loop(db, monkeypatch):
    """A slow 14-day scan must not stop the loop from doing other work."""
    service = PatternService(db)
    observed: dict[str, object] = {}

    def slow_run(now_ms=None, *, notify=False):
        observed["thread"] = threading.current_thread()
        observed["notify"] = notify
        time.sleep(0.2)
        return {"episodes": 0, "candidates": 0, "matched": 0, "notified": 0}

    monkeypatch.setattr(service, "run_detection", slow_run)
    tools = PatternTools(db, service, timezone="UTC")

    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        for _ in range(80):
            ticks += 1
            await asyncio.sleep(0.005)

    tick_task = asyncio.create_task(ticker())
    try:
        result = await tools.patterns_detect()
    finally:
        tick_task.cancel()
        with suppress(asyncio.CancelledError):
            await tick_task

    assert result == {
        "ok": True,
        "run": "detect",
        "episodes": 0,
        "candidates": 0,
        "matched": 0,
        "notified": 0,
    }
    assert observed["notify"] is True
    assert observed["thread"] is not threading.current_thread()
    # The loop kept scheduling the ticker while the worker thread slept.
    assert ticks >= 5


def test_pattern_name_names_best_episode_and_links_it(db):
    episode = _episode(db)
    tools = PatternTools(db, PatternService(db), timezone="UTC")

    result = tools.pattern_name("cleaner", window="24h", notes="mops and turns on the fan")

    assert result["ok"] is True
    assert result["pattern_id"]
    pattern = PatternRepo(db).get(result["pattern_id"])
    assert pattern is not None
    assert pattern.name == "cleaner"
    assert pattern.status == "named"
    assert pattern.created_by == "user"
    assert pattern.notes == "mops and turns on the fan"
    assert EpisodeRepo(db).get(episode.id).pattern_id == pattern.id
    assert set((pattern.signature_json or {}).get("variants")[0]["order"]) == {
        "light",
        "sound",
    }


def test_pattern_name_reuses_a_matching_candidate(db):
    episode = _episode(db)
    draft_signature = {
        "version": 1,
        "variants": [
            {
                "signals": [
                    {
                        "metric": "light",
                        "direction": "up",
                        "delta": 40.0,
                        "min_duration_s": 5520,
                        "required": True,
                    },
                    {
                        "metric": "sound",
                        "direction": "up",
                        "delta": 5.0,
                        "min_duration_s": 1500,
                        "required": True,
                    },
                ],
                "order": ["light", "sound"],
                "duration": {"median_s": 5520, "p25_s": 5520, "p75_s": 5520},
                "time_of_day": {
                    "median_local": datetime.fromtimestamp(
                        episode.start_ms / 1000, tz=UTC
                    ).strftime("%H:%M"),
                    "mad_min": 0.0,
                },
                "weekdays": [0, 1, 2, 3, 4, 5, 6],
            }
        ],
    }
    candidate = PatternRepo(db).create(
        scope="room",
        kind="light_step",
        signature_json=draft_signature,
        schedule_json={"days": "daily", "typical_duration_min": 92},
        confidence=0.6,
        occurrence_count=2,
        first_seen_ms=episode.start_ms,
        last_seen_ms=episode.start_ms,
        dedupe_key="candidate-existing",
    )
    tools = PatternTools(db, PatternService(db), timezone="UTC")

    result = tools.pattern_name("cleaner", window="24h")

    assert result["ok"] is True
    assert result["pattern_id"] == candidate.id
    assert PatternRepo(db).list(status="named")[0].name == "cleaner"


def test_pattern_name_refuses_instead_of_inventing_an_episode(db):
    tools = PatternTools(db, PatternService(db), timezone="UTC")

    result = tools.pattern_name("cleaner", window="1h")

    assert result["ok"] is False
    assert result["reason"]
    assert PatternRepo(db).list(status="named") == []


def test_pattern_name_ignores_low_quality_episodes(db):
    _episode(db, quality=0.2)
    tools = PatternTools(db, PatternService(db), timezone="UTC")

    result = tools.pattern_name("cleaner", window="24h")

    assert result["ok"] is False
    assert "quality" in result["reason"]
    assert PatternRepo(db).list(status="named") == []


def test_pattern_name_returns_an_existing_linked_named_pattern(db):
    existing = PatternRepo(db).create(
        scope="room",
        kind="light_step",
        status="named",
        name="cleaner",
        signature_json={"version": 1, "variants": []},
        schedule_json={},
        confidence=0.7,
        occurrence_count=2,
        first_seen_ms=1,
        last_seen_ms=2,
        dedupe_key="named-existing",
    )
    _episode(db, pattern_id=existing.id)
    tools = PatternTools(db, PatternService(db), timezone="UTC")

    result = tools.pattern_name("renamed cleaner", window="24h")

    assert result["ok"] is True
    assert result["created"] is False
    assert result["pattern_id"] == existing.id
    named = PatternRepo(db).list(status="named")
    assert len(named) == 1
    assert named[0].id == existing.id
    assert named[0].name == "cleaner"


def test_prompt_includes_current_situation_and_pattern_instruction():
    prompt = build_system_prompt(
        None,
        [],
        tool_names={"pattern_name"},
        awareness_summary="Room: 21.0°C, light on.",
    )

    assert "Current situation:" in prompt
    assert "Room: 21.0°C, light on." in prompt
    assert "call `pattern_name`" in prompt


def test_prompt_omits_awareness_block_and_instruction_when_absent():
    without_summary = build_system_prompt(
        None, [], tool_names={"pattern_name"}, awareness_summary=""
    )
    without_tool = build_system_prompt(
        None, [], tool_names={"memory_search"}, awareness_summary=""
    )

    assert "Current situation:" not in without_summary
    assert "call `pattern_name`" in without_summary
    assert "Current situation:" not in without_tool
    assert "call `pattern_name`" not in without_tool


def test_awareness_summary_uses_app_settings_paths(db, tmp_path, monkeypatch):
    from app.modules import patterns as patterns_public

    telemetry_path = tmp_path / "telemetry.db"
    host_path = tmp_path / "host.db"
    captured: dict[str, object] = {}

    def fake_builder(_db, **kwargs):
        captured.update(kwargs)
        return {
            "room": None,
            "host": None,
            "episodes": [],
            "patterns": [],
            "timezone": kwargs["timezone"],
        }

    monkeypatch.setattr(
        patterns_public, "build_awareness_context", fake_builder
    )
    settings = Settings(
        db_path=tmp_path / "potaeto.db",
        telemetry_db_path=telemetry_path,
        host_db_path=host_path,
        awareness_enabled=True,
        user_tz="America/New_York",
    )
    builder = ContextBuilder(db, settings=settings)

    summary = builder._awareness_summary()

    assert captured["telemetry_db_path"] == telemetry_path
    assert captured["host_db_path"] == host_path
    assert captured["timezone"] == "America/New_York"
    assert captured["window_hours"] == 24
    assert "Room:" in summary


def test_awareness_summary_fails_open_when_the_builder_raises(
    db, tmp_path, monkeypatch
):
    from app.modules import patterns as patterns_public

    def boom(*_args, **_kwargs):
        raise RuntimeError("telemetry store is corrupt")

    monkeypatch.setattr(patterns_public, "build_awareness_context", boom)
    settings = Settings(
        db_path=tmp_path / "potaeto.db",
        telemetry_db_path=tmp_path / "telemetry.db",
        host_db_path=tmp_path / "host.db",
        awareness_enabled=True,
        user_tz="UTC",
    )
    builder = ContextBuilder(db, settings=settings)

    assert builder._awareness_summary() == ""
    messages = builder.build("u_local", "e_potaeto", "c_missing", "hello")
    assert messages[-1].content == "hello"
    assert "Current situation:" not in messages[0].content


def test_awareness_context_tool_returns_the_builder_payload(db, tmp_path):
    now_ms = int(time.time() * 1000)
    telemetry_path = tmp_path / "telemetry.db"
    host_path = tmp_path / "host.db"
    _seed_telemetry(telemetry_path, now_ms=now_ms)
    _seed_host(host_path, now_ms=now_ms)
    service = PatternService(
        db, telemetry_db_path=telemetry_path, host_db_path=host_path
    )
    tools = PatternTools(db, service, timezone="UTC")

    payload = tools.awareness_context(window="1h")

    assert payload["room"]["temp_c"] == 27.1
    assert payload["data_quality"]["window_hours"] == 1


def test_ensure_pattern_jobs_is_idempotent(db):
    created = ensure_pattern_jobs(db, timezone="UTC")

    assert len(created) == 2
    jobs = JobRepo(db).list()
    assert {job.name for job in jobs} == {"Patterns detect", "Patterns daily"}
    detect = next(job for job in jobs if job.name == "Patterns detect")
    daily = next(job for job in jobs if job.name == "Patterns daily")
    assert detect.schedule == "*/5 * * * *"
    assert daily.schedule == "15 0 * * *"
    assert detect.schedule != daily.schedule
    assert detect.idempotency_key == "patterns.detect.v1"
    assert daily.idempotency_key == "patterns.daily.v1"
    assert detect.workflow_json["steps"][0]["tool"] == "patterns_detect"
    assert daily.workflow_json["steps"][0]["tool"] == "patterns_daily"

    for job in (detect, daily):
        assert job.next_run is not None
        upcoming = datetime.fromisoformat(job.next_run)
        if upcoming.tzinfo is None:
            upcoming = upcoming.replace(tzinfo=UTC)
        assert upcoming.astimezone(UTC) > datetime.now(UTC)

    assert ensure_pattern_jobs(db, timezone="UTC") == []
    assert len(JobRepo(db).list()) == 2


def test_job_idempotency_key_is_unique_in_the_database(db):
    JobRepo(db).create("first", idempotency_key="same-key")

    with pytest.raises(sqlite3.IntegrityError):
        JobRepo(db).create("second", idempotency_key="same-key")

    assert len(JobRepo(db).list()) == 1


def test_ensure_pattern_jobs_logs_and_continues_on_bad_timezone(db):
    assert ensure_pattern_jobs(db, timezone="Not/AZone") == []
    assert JobRepo(db).list() == []

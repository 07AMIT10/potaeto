"""Task 7 tests: wearables agent tools, factory gating, awareness, memory.

Mirrors ``test_movement_tools.py``: foreign ids behave as missing, payloads are
capped and carry no coordinates/raw series, registration is interactive-only,
the prompt line fails open, and the nightly memory write is idempotent.
All coordinates/sentinels here are synthetic.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.db.repositories.devices import DeviceRepo
from app.db.repositories.users import UserRepo
from app.modules.wearables.repo import (
    WearableAnalyticsRepo,
    WearableDailyRollupRepo,
    WearableSessionRepo,
)
from app.modules.wearables.tools import WearablesTools

WEARABLES_TOOL_NAMES = {
    "wearables_summary",
    "wearables_trend",
    "wearables_daily",
    "wearables_sessions",
}

SENTINEL = "SYNTHETIC_COORD_SENTINEL_999"


@pytest.fixture()
def seeded(db):
    """Two owners so "foreign id" is testable; ``u1`` owns the wearables."""
    UserRepo(db).create("Alex", user_id="u1")
    UserRepo(db).create("Blair", user_id="u2")
    DeviceRepo(db).create("u1", "hash", device_id="dev1")
    DeviceRepo(db).create("u2", "hash", device_id="dev2")
    return db


def _daily(db, user_id="u1", local_date="2026-12-08", tz_name="UTC+00:00", **over):
    row = {
        "user_id": user_id,
        "local_date": local_date,
        "tz_name": tz_name,
        "device_ids": ["dev1"],
        "session_count": 1,
        "chunk_count": 3,
        "hw_hr_n": 0,
        "ppg_burst_n": 0,
        "steps_delta": 4234,
        "active_min": 45.0,
        "worn_min": 1260.0,
        "coverage_pct": 87.5,
        "hrv_rmssd_ms": 41.0,
        "hrv_sdnn_ms": 55.0,
        "sleep_tst_min": 402.0,
        "sleep_spt_min": 450.0,
        "sleep_efficiency": 0.89,
        "waso_min": 30.0,
        "awakenings": 2,
        "sleep_onset_local": "23:10",
        "sleep_wake_local": "06:00",
        "sleep_midpoint_local": "02:35",
        "sleep_validity": "partial",
        "activity_min": 45.0,
        "sedentary_min": 600.0,
        "light_min": 20.0,
        "resting_hr_bpm": 58.0,
        "resting_hr_n": 3,
        "quality_tier": "pass",
        "algorithm_version": "body-v3",
        "pipeline_ver": "rollup-v1",
        "computed_at": "2026-12-09T01:00:00+00:00",
        "body": {
            "cadence_steps_min": 102.5,
            "moderate_min": 30.0,
            "vigorous_min": 5.0,
            "mvpa_bout_min": 20.0,
            "sedentary_bout_min": 180.0,
            "sedentary_longest_bout_min": 95,
            "steps_reboot_resets": 1,
            "nightly_rmssd_ms": 38.0,
            "nightly_log_rmssd": 3.64,
            "nightly_n": 4,
            "raw_series": [SENTINEL],
        },
    }
    row.update(over)
    WearableDailyRollupRepo(db).upsert(row)
    return row


def _session(db, session_id, *, user_id="u1", device_id="dev1", started_at, **over):
    WearableSessionRepo(db).create(
        session_id=session_id,
        user_id=user_id,
        device_id=device_id,
        device_pseudonym="pseudo",
        schema_version=1,
        app_version="0.4.0",
        firmware_fingerprint="fp",
        os_sdk=28,
        profile="eco_continuous",
        started_at=started_at,
        tz_offset_min=0,
        anchor_utc_ms=int(datetime.fromisoformat(started_at).timestamp() * 1000),
        anchor_elapsed_ns=5_000_000_000,
        streams=over.pop("streams", [{"name": "gps", "leak": SENTINEL}]),
        manifest=over.pop("manifest", {"gps_origin": [SENTINEL]}),
    )


def _analytics(db, session_id, *, user_id="u1", **over):
    analysis = {
        "session_id": session_id,
        "computed_at": "2026-12-09T01:00:00+00:00",
        "chunk_count": 7,
        "hr_bpm_est": 71.0,
        "hrv_rmssd_ms": 39.0,
        "hrv_sdnn_ms": 52.0,
        "ibi_count": 120,
        "ppg_sqi": 0.9,
        "motion_rms": 0.12,
        "gps_distance_m": 3200.0,
        "steps_delta": 4100,
        "marker_count": 1,
        # Poisoned raw payload: must never reach a tool result.
        "series": [{"lat": SENTINEL, "lng": SENTINEL}],
        "gps_points": [[SENTINEL, SENTINEL]],
        "chunks": ["chunk-leak"],
    }
    analysis.update(over)
    WearableAnalyticsRepo(db).upsert(user_id=user_id, analysis=analysis)


def _keys(value) -> set[str]:
    found: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            found.add(str(key))
            found |= _keys(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            found |= _keys(item)
    return found


FORBIDDEN_KEYS = {
    "lat",
    "lng",
    "latitude",
    "longitude",
    "coordinates",
    "gps_points",
    "series",
    "points",
    "manifest",
    "manifest_json",
    "streams",
    "chunks",
    "raw_series",
}


def _assert_clean(payload):
    assert _keys(payload).isdisjoint(FORBIDDEN_KEYS)
    assert SENTINEL not in json.dumps(payload)


# -- summary -------------------------------------------------------------------


def test_summary_returns_recent_days_oldest_first(seeded):
    _daily(seeded, local_date="2026-12-06")
    _daily(seeded, local_date="2026-12-08")
    tools = WearablesTools(seeded)

    out = tools.wearables_summary("u1", days=7)

    assert out["ok"] is True
    assert [d["date"] for d in out["days"]] == ["2026-12-06", "2026-12-08"]
    row = out["days"][1]
    assert row["steps_delta"] == 4234
    assert row["sleep_tst_min"] == 402.0
    assert row["sleep_validity"] == "partial"
    assert row["resting_hr_bpm"] == 58.0
    assert row["hrv_rmssd_ms"] == 41.0
    assert row["worn_min"] == 1260.0
    assert row["coverage_pct"] == 87.5
    _assert_clean(out)


def test_summary_caps_days_at_31(seeded):
    base = date(2026, 1, 1)
    for i in range(40):
        _daily(seeded, local_date=(base + timedelta(days=i)).isoformat())
    tools = WearablesTools(seeded)

    out = tools.wearables_summary("u1", days=999)

    assert out["ok"] is True
    assert out["count"] == 31
    assert out["days"][0]["date"] == (base + timedelta(days=9)).isoformat()


def test_summary_rejects_bool_days(seeded):
    out = WearablesTools(seeded).wearables_summary("u1", days=True)  # type: ignore[arg-type]
    assert out["ok"] is False
    assert out["error"] == "invalid_argument"


def test_summary_foreign_user_sees_nothing(seeded):
    _daily(seeded)
    out = WearablesTools(seeded).wearables_summary("u2", days=7)
    assert out == {"ok": True, "days": [], "count": 0}


# -- trend -----------------------------------------------------------------------


def test_trend_daily_series_with_gaps(seeded):
    _daily(seeded, local_date="2026-12-08", sleep_tst_min=402.0)
    tools = WearablesTools(seeded)

    out = tools.wearables_trend("u1", metric="sleep_tst_min", weeks=1)

    assert out["ok"] is True
    assert out["metric"] == "sleep_tst_min"
    assert len(out["days"]) == 7
    by_date = {d["date"]: d["value"] for d in out["days"]}
    assert by_date["2026-12-08"] == 402.0
    assert by_date["2026-12-07"] is None
    _assert_clean(out)


def test_trend_sleep_rows_carry_validity_and_quality_tier(seeded):
    _daily(seeded, local_date="2026-12-08", sleep_tst_min=402.0)
    tools = WearablesTools(seeded)

    out = tools.wearables_trend("u1", weeks=1)  # default metric: sleep_tst_min

    by_date = {d["date"]: d for d in out["days"]}
    assert by_date["2026-12-08"]["value"] == 402.0
    # Default fixture night is 'partial' with quality_tier 'pass': a silent
    # trend value would let that partial flow into agent reasoning.
    assert by_date["2026-12-08"]["sleep_validity"] == "partial"
    assert by_date["2026-12-08"]["quality_tier"] == "pass"
    # Gap days keep the same shape, with validity unknown (None).
    assert by_date["2026-12-07"]["value"] is None
    assert by_date["2026-12-07"]["sleep_validity"] is None
    assert by_date["2026-12-07"]["quality_tier"] is None


def test_trend_sleep_efficiency_rows_carry_validity(seeded):
    _daily(seeded, local_date="2026-12-08", sleep_validity="invalid")
    out = WearablesTools(seeded).wearables_trend(
        "u1", metric="sleep_efficiency", weeks=1
    )
    row = {d["date"]: d for d in out["days"]}["2026-12-08"]
    assert row["value"] == 0.89
    assert row["sleep_validity"] == "invalid"
    assert row["quality_tier"] == "pass"


def test_trend_non_sleep_rows_keep_date_value_shape(seeded):
    _daily(seeded, local_date="2026-12-08")
    out = WearablesTools(seeded).wearables_trend("u1", metric="steps_delta", weeks=1)
    row = {d["date"]: d for d in out["days"]}["2026-12-08"]
    assert row == {"date": "2026-12-08", "value": 4234}


def test_trend_caps_weeks_at_12(seeded):
    _daily(seeded, local_date="2026-12-08")
    out = WearablesTools(seeded).wearables_trend("u1", metric="steps_delta", weeks=999)
    assert out["ok"] is True
    assert len(out["days"]) == 84


def test_trend_rejects_unknown_metric(seeded):
    out = WearablesTools(seeded).wearables_trend("u1", metric="gps_mega")  # type: ignore[arg-type]
    assert out["ok"] is False
    assert out["error"] == "invalid_argument"
    assert "sleep_tst_min" in out["message"]


@pytest.mark.parametrize(
    "metric,column",
    [
        ("resting_hr_bpm", "resting_hr_bpm"),
        ("hrv_rmssd_ms", "hrv_rmssd_ms"),
        ("steps_delta", "steps_delta"),
        ("activity_min", "activity_min"),
        ("sleep_efficiency", "sleep_efficiency"),
        ("sedentary_min", "sedentary_min"),
        ("light_min", "light_min"),
        ("worn_min", "worn_min"),
        ("coverage_pct", "coverage_pct"),
        ("hrv_sdnn_ms", "hrv_sdnn_ms"),
    ],
)
def test_trend_each_metric(seeded, metric, column):
    _daily(seeded, local_date="2026-12-08")
    out = WearablesTools(seeded).wearables_trend("u1", metric=metric, weeks=1)
    value = {d["date"]: d["value"] for d in out["days"]}["2026-12-08"]
    expected = {
        "resting_hr_bpm": 58.0,
        "hrv_rmssd_ms": 41.0,
        "steps_delta": 4234,
        "activity_min": 45.0,
        "sleep_efficiency": 0.89,
        "sedentary_min": 600.0,
        "light_min": 20.0,
        "worn_min": 1260.0,
        "coverage_pct": 87.5,
        "hrv_sdnn_ms": 55.0,
    }[column]
    assert value == expected


def test_trend_foreign_user_empty(seeded):
    _daily(seeded)
    out = WearablesTools(seeded).wearables_trend("u2", metric="steps_delta")
    assert out == {"ok": True, "metric": "steps_delta", "days": []}


# -- daily ------------------------------------------------------------------------


def test_daily_detail_includes_body_essentials_only(seeded):
    _daily(seeded)
    out = WearablesTools(seeded).wearables_daily("u1", "2026-12-08")

    assert out["ok"] is True
    day = out["day"]
    assert day["date"] == "2026-12-08"
    assert day["sleep"]["tst_min"] == 402.0
    assert day["sleep"]["validity"] == "partial"
    assert day["body"]["cadence_steps_min"] == 102.5
    assert day["body"]["sedentary_longest_bout_min"] == 95
    assert day["body"]["nightly_rmssd_ms"] == 38.0
    assert day["body"]["nightly_n"] == 4
    _assert_clean(out)


def test_daily_omits_nightly_when_absent(seeded):
    _daily(seeded, body={"cadence_steps_min": 100.0})
    out = WearablesTools(seeded).wearables_daily("u1", "2026-12-08")
    assert out["ok"] is True
    assert "nightly_rmssd_ms" not in out["day"]["body"]
    assert "nightly_n" not in out["day"]["body"]


def test_daily_foreign_equals_missing(seeded):
    _daily(seeded)
    tools = WearablesTools(seeded)
    foreign = tools.wearables_daily("u2", "2026-12-08")
    missing = tools.wearables_daily("u1", "2026-12-09")
    assert (
        foreign
        == missing
        == {"ok": False, "error": "not_found", "message": "day not found"}
    )


def test_daily_rejects_bad_date(seeded):
    out = WearablesTools(seeded).wearables_daily("u1", "08/12/2026")
    assert out["ok"] is False
    assert out["error"] == "invalid_argument"


def test_daily_defaults_to_latest_day(seeded):
    _daily(seeded, local_date="2026-12-06")
    _daily(seeded, local_date="2026-12-08")
    out = WearablesTools(seeded).wearables_daily("u1")
    assert out["ok"] is True
    assert out["day"]["date"] == "2026-12-08"


# -- sessions -----------------------------------------------------------------------


def test_sessions_scalars_only_no_manifest_or_coords(seeded):
    _session(seeded, "ws_1", started_at="2026-12-08T10:00:00+00:00")
    _analytics(seeded, "ws_1")
    out = WearablesTools(seeded).wearables_sessions("u1", limit=10)

    assert out["ok"] is True
    assert out["count"] == 1
    row = out["sessions"][0]
    assert row["id"] == "ws_1"
    assert row["status"] == "recording"
    assert row["analytics"]["hr_bpm_est"] == 71.0
    assert row["analytics"]["steps_delta"] == 4100
    assert row["analytics"]["gps_distance_m"] == 3200.0
    _assert_clean(out)


def test_sessions_caps_limit_at_20(seeded):
    for i in range(25):
        day = 1 + i % 28
        hour = i % 24
        _session(
            seeded,
            f"ws_cap{i:02d}",
            started_at=f"2026-11-{day:02d}T{hour:02d}:00:00+00:00",
        )
    out = WearablesTools(seeded).wearables_sessions("u1", limit=999)
    assert out["ok"] is True
    assert out["count"] == 20


def test_sessions_foreign_user_sees_nothing(seeded):
    _session(seeded, "ws_1", started_at="2026-12-08T10:00:00+00:00")
    out = WearablesTools(seeded).wearables_sessions("u2")
    assert out == {"ok": True, "sessions": [], "count": 0}


# -- factory registration -------------------------------------------------------------


def _wearables_keys(registry) -> set[str]:
    return {n for n in registry.as_tool_map() if n.startswith("wearables_")}


def test_default_registry_has_no_wearables_tools(seeded):
    from app.agent.factory import build_tool_registry

    assert _wearables_keys(build_tool_registry(seeded)) == set()


def test_registry_includes_wearables_when_opted_in(seeded):
    from app.agent.factory import build_tool_registry

    registry = build_tool_registry(seeded, include_wearables=True)
    assert _wearables_keys(registry) == WEARABLES_TOOL_NAMES


def test_job_registry_has_only_internal_rollup_tool(seeded):
    from app.agent.factory import build_tool_registry

    registry = build_tool_registry(seeded, include_wearables_jobs=True)
    assert _wearables_keys(registry) == {"wearables_rollup"}
    # The seeded nightly job step must reference a tool that exists there.
    from app.modules.wearables.jobs import DAILY_TOOL

    assert DAILY_TOOL == "wearables_rollup"
    assert DAILY_TOOL in registry.as_tool_map()


def test_interactive_registry_excludes_rollup_tool(seeded):
    from app.agent.factory import build_tool_registry

    registry = build_tool_registry(seeded, include_wearables=True)
    assert "wearables_rollup" not in registry.as_tool_map()


class _FakeProvider:
    name = "fake"

    async def list_models(self):
        return []

    async def stream_chat(self, request):
        from app.providers.base import StreamEvent

        yield StreamEvent.token("ok")
        yield StreamEvent.done("stop")


def test_chat_loop_includes_wearables_tools(seeded):
    from app.agent.loop import TurnQueue
    from app.api import chat
    from app.providers.registry import ProviderChoice

    state = SimpleNamespace(
        db=seeded,
        providers=SimpleNamespace(names=lambda: ["fake"]),
        provider_candidates=[ProviderChoice(_FakeProvider())],
        model="test/model",
        turn_queue=TurnQueue(),
        settings=Settings(db_path=":memory:"),
        task_engine=None,
    )
    request = SimpleNamespace(app=SimpleNamespace(state=state))

    loop = chat._resolve_loop(request)

    assert _wearables_keys(loop.registry) == WEARABLES_TOOL_NAMES


def test_background_call_sites_leave_wearables_out(seeded, monkeypatch):
    from app import main as main_module
    from app.agent import factory
    from app.agent.loop import AgentLoop
    from app.agent.swarm import SwarmCoordinator
    from app.api import tasks as tasks_api
    from app.scheduler.runner import Scheduler

    calls: list[dict] = []
    real = factory.build_tool_registry

    def spy(conn, **kwargs):
        calls.append(kwargs)
        return real(conn, **kwargs)

    monkeypatch.setattr(factory, "build_tool_registry", spy)
    monkeypatch.setattr(main_module, "build_tool_registry", spy)

    settings = Settings(db_path=":memory:")

    task_state = SimpleNamespace(
        db=seeded,
        settings=settings,
        model="",
        provider_candidates=[],
        providers=None,
        memory_scope=settings.memory_scope,
        swarm_coordinator=SwarmCoordinator(),
        swarm_runner=None,
        notify_ready=True,
        notify_fn=None,
    )
    engine = main_module._build_task_engine(SimpleNamespace(state=task_state))
    assert _wearables_keys(engine.registry) == set()

    job_state = SimpleNamespace(
        db=seeded,
        settings=settings,
        scheduler=Scheduler(seeded),
        provider_candidates=[],
        providers=None,
        model="",
        notify_ready=True,
        notify_fn=None,
    )
    runner = main_module._build_job_runner(SimpleNamespace(state=job_state))
    # Background job registry: only the internal rollup recompute tool.
    # The four read tools stay interactive-only (silent-archive doctrine).
    assert _wearables_keys(runner.registry) == {"wearables_rollup"}

    api_state = SimpleNamespace(
        db=seeded,
        settings=settings,
        model="",
        provider_candidates=[],
        providers=None,
        swarm_coordinator=SwarmCoordinator(),
        notify_fn=None,
        task_engine=None,
    )
    api_engine = tasks_api.get_task_engine(
        SimpleNamespace(app=SimpleNamespace(state=api_state)), seeded
    )
    assert _wearables_keys(api_engine.registry) == set()

    loop = AgentLoop(seeded, _FakeProvider(), model="m")
    assert _wearables_keys(loop.registry) == set()

    assert calls
    assert all(call.get("include_wearables", False) is False for call in calls)


# -- awareness line ---------------------------------------------------------------------


def _builder(db, **settings_over):
    from app.agent.context import ContextBuilder

    settings = Settings(db_path=":memory:", user_tz="UTC", **settings_over)
    return ContextBuilder(db, settings=settings)


def test_awareness_line_absent_when_flag_off(seeded):
    _daily(seeded, local_date=datetime.now(UTC).date().isoformat())
    builder = _builder(seeded)  # both flags default False
    assert builder._awareness_summary("u1") == ""


def test_awareness_line_present_when_enabled(seeded):
    yesterday = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    _daily(seeded, local_date=yesterday, sleep_validity="ok")
    builder = _builder(seeded, wearables_awareness_enabled=True)

    line = builder._awareness_summary("u1")

    assert line.startswith("Body (last night):")
    assert "sleep 6h42m (valid)" in line
    assert "steps 4.2k" in line
    assert "worn 21h" in line
    assert "HRV 38ms" in line  # nightly RMSSD preferred over pooled 41
    assert len(line) <= 160


def test_awareness_line_stands_alone_without_awareness_flag(seeded):
    _daily(seeded, local_date=datetime.now(UTC).date().isoformat())
    builder = _builder(
        seeded, wearables_awareness_enabled=True, awareness_enabled=False
    )
    line = builder._awareness_summary("u1")
    assert line.startswith("Body (today):")
    assert "Room:" not in line


def test_awareness_line_appended_to_room_summary(seeded, monkeypatch):
    from app.modules.patterns import context as patterns_context

    _daily(seeded, local_date=datetime.now(UTC).date().isoformat())

    def fake_builder(_db, **kwargs):
        return {
            "room": None,
            "host": None,
            "episodes": [],
            "patterns": [],
            "timezone": "UTC",
        }

    monkeypatch.setattr(patterns_context, "build_awareness_context", fake_builder)
    builder = _builder(seeded, wearables_awareness_enabled=True, awareness_enabled=True)
    summary = builder._awareness_summary("u1")
    assert "Room:" in summary
    assert "Body (" in summary


def test_awareness_line_fails_open_when_repo_raises(seeded, monkeypatch):
    _daily(seeded, local_date=datetime.now(UTC).date().isoformat())

    def boom(self, *args, **kwargs):
        raise RuntimeError("rollup store corrupt")

    monkeypatch.setattr(WearableDailyRollupRepo, "list_range", boom)
    builder = _builder(seeded, wearables_awareness_enabled=True)
    assert builder._awareness_summary("u1") == ""
    messages = builder.build("u1", "e_potaeto", "c_missing", "hello")
    assert messages[-1].content == "hello"


def test_awareness_line_omitted_without_data(seeded):
    builder = _builder(seeded, wearables_awareness_enabled=True)
    assert builder._awareness_summary("u1") == ""


def test_awareness_line_in_system_prompt(seeded):
    _daily(seeded, local_date=datetime.now(UTC).date().isoformat())
    builder = _builder(seeded, wearables_awareness_enabled=True)
    messages = builder.build("u1", "e_potaeto", "c_missing", "hi")
    assert "Body (today):" in messages[0].content
    assert "Current situation:" in messages[0].content


# -- nightly memory -----------------------------------------------------------------------


def _memories(db, user_id="u1"):
    return db.execute(
        "SELECT id, content, source, source_ref, kind, scope FROM memories "
        "WHERE user_id = ? AND source = 'wearables_daily' ORDER BY created_at, rowid",
        (user_id,),
    ).fetchall()


def test_nightly_memory_writes_one_per_day_idempotently(seeded):
    from app.modules.wearables.jobs import run_wearables_daily_rollups

    _daily(seeded, local_date="2026-12-08")
    _daily(seeded, local_date="2026-12-07")
    settings = Settings(db_path=":memory:", wearables_daily_enabled=True)

    first = run_wearables_daily_rollups(seeded, settings=settings)
    assert first["memories_created"] == 2
    assert first["memories_written"] == 2
    rows = _memories(seeded)
    assert len(rows) == 2
    assert rows[0]["source_ref"].startswith("u1:2026-12-07:")
    assert "Sleep estimate partial" in rows[1]["content"]  # 2026-12-08 partial

    second = run_wearables_daily_rollups(seeded, settings=settings)
    assert second["memories_written"] == 0
    assert len(_memories(seeded)) == 2


def test_nightly_memory_updates_changed_rollup_not_duplicate(seeded):
    from app.modules.wearables.jobs import run_wearables_daily_rollups

    _daily(seeded, local_date="2026-12-08", steps_delta=1000)
    settings = Settings(db_path=":memory:", wearables_daily_enabled=True)
    run_wearables_daily_rollups(seeded, settings=settings)
    assert "steps 1,000" in _memories(seeded)[0]["content"]

    _daily(seeded, local_date="2026-12-08", steps_delta=9876)
    out = run_wearables_daily_rollups(seeded, settings=settings)

    assert out["memories_updated"] == 1
    rows = _memories(seeded)
    assert len(rows) == 1
    assert "steps 9,876" in rows[0]["content"]


def test_nightly_memory_gated_off_by_default(seeded):
    from app.modules.wearables.jobs import run_wearables_daily_rollups

    _daily(seeded, local_date="2026-12-08")
    out = run_wearables_daily_rollups(
        seeded, settings=Settings(db_path=":memory:", wearables_daily_enabled=False)
    )
    assert "memories_written" not in out
    assert _memories(seeded) == []


def test_nightly_memory_scoped_to_owner(seeded):
    from app.modules.wearables.jobs import run_wearables_daily_rollups

    _daily(seeded, user_id="u2", local_date="2026-12-08", device_ids=["dev2"])
    settings = Settings(db_path=":memory:", wearables_daily_enabled=True)
    run_wearables_daily_rollups(seeded, settings=settings)
    assert _memories(seeded, "u1") == []
    rows = _memories(seeded, "u2")
    assert len(rows) == 1
    assert rows[0]["source_ref"] == "u2:2026-12-08:UTC+00:00"
    assert rows[0]["scope"] == "global"
    assert rows[0]["kind"] == "episodic"

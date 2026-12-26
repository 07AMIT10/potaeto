"""Agent-facing movement tools: read-only payloads, caps, and isolation.

Every coordinate in this file is synthetic (10.0, 20.0); no real place, route,
or bounding box appears here.

The registry tests at the bottom exercise the *real* call sites rather than the
flag in isolation: a chat loop must advertise the movement tools, while the task
engine, the job runner, the tasks API, and the ``AgentLoop`` fallback registry
must not.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.modules.movement.repo import PlaceRepo, SessionRepo
from app.db.repositories.users import UserRepo
from app.modules.movement.types import Derived, Event, Point, Split
from app.modules.movement.tools import MovementTools

MOVEMENT_TOOL_NAMES = {
    "movement_list",
    "movement_get",
    "movement_summary",
    "movement_compare",
    "movement_trend",
    "movement_records",
    "movement_places",
    "movement_route",
}


@pytest.fixture()
def seeded(db):
    """Two owners so "foreign id" is testable; ``u1`` owns the archive."""
    UserRepo(db).create("Alex", user_id="u1")
    UserRepo(db).create("Blair", user_id="u2")
    return db


def _seed(
    db,
    session_id: str,
    *,
    user_id: str = "u1",
    started: str = "2026-11-10T10:00:00+00:00",
    duration_s: int = 1800,
    moving_s: int = 1500,
    distance_m: float = 2000.0,
    kind: str = "walk",
    status: str = "recorded",
    note: str = "",
    route_label: str = "",
    place_id: str | None = None,
    avg_pace_s_km: float | None = None,
) -> None:
    """Insert a session with pinned derived numbers and no pipeline run."""
    repo = SessionRepo(db)
    start = datetime.fromisoformat(started)
    repo.create(
        user_id,
        kind=kind,
        source="tap",
        started_at=start.isoformat(),
        ended_at=(start + timedelta(seconds=duration_s)).isoformat(),
        tz_offset_min=0,
        session_id=session_id,
    )
    repo.set_derived(
        user_id,
        session_id,
        Derived(
            duration_s=duration_s,
            moving_s=moving_s,
            distance_m=distance_m,
            kind=kind,
            status=status,
            avg_pace_s_km=avg_pace_s_km,
        ),
    )
    if note:
        repo.update(user_id, session_id, note=note)
    if route_label:
        repo.update(user_id, session_id, route_label=route_label)
    if place_id:
        repo.update(user_id, session_id, place_id=place_id)


def _keys(value) -> set[str]:
    """Every mapping key reachable from a tool payload."""
    found: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            found.add(str(key))
            found |= _keys(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            found |= _keys(item)
    return found


def _local_monday(zone=None) -> date:
    today = (
        datetime.now(UTC).astimezone(zone).date() if zone else datetime.now(UTC).date()
    )
    return today - timedelta(days=today.weekday())


# -- movement_list ---------------------------------------------------------


def test_list_returns_compact_rows_capped_at_twenty(seeded):
    for index in range(25):
        _seed(
            seeded,
            f"act_list{index:02d}",
            started=f"2026-11-{1 + index:02d}T10:00:00+00:00",
            note=f"secret note {index}",
        )

    result = MovementTools(seeded).movement_list("u1", limit=100)

    assert result["ok"] is True
    assert len(result["activities"]) == 20
    assert result["count"] == 20
    row = result["activities"][0]
    assert set(row) == {
        "id",
        "date",
        "kind",
        "duration_s",
        "distance_m",
        "place",
        "route_label",
        "status",
    }
    assert "note" not in _keys(result)
    # Newest first.
    assert row["id"] == "act_list24"


def test_list_defaults_to_recorded_and_opts_into_other_states(seeded):
    _seed(seeded, "act_recorded")
    _seed(seeded, "act_candidate", status="candidate")
    _seed(seeded, "act_dismissed", status="dismissed")
    _seed(seeded, "act_pending", status="pending")

    tools = MovementTools(seeded)
    default = tools.movement_list("u1")
    assert [row["id"] for row in default["activities"]] == ["act_recorded"]

    candidates = tools.movement_list("u1", status="candidate")
    assert [row["id"] for row in candidates["activities"]] == ["act_candidate"]

    dismissed = tools.movement_list("u1", status="dismissed")
    assert [row["id"] for row in dismissed["activities"]] == ["act_dismissed"]

    everything = tools.movement_list("u1", status="all")
    ids = {row["id"] for row in everything["activities"]}
    assert ids == {"act_recorded", "act_candidate", "act_dismissed"}

    assert tools.movement_list("u1", status="pending") == {
        "ok": False,
        "error": "invalid_argument",
        "message": "status must be one of: recorded, candidate, dismissed, all",
    }


def test_list_filters_by_place_name_and_never_leaks_another_owner(seeded):
    place = PlaceRepo(seeded).create("u1", name="Lake", lat=10.0, lon=20.0)
    _seed(seeded, "act_at_lake", place_id=place.id)
    _seed(seeded, "act_elsewhere", started="2026-11-11T10:00:00+00:00")
    _seed(seeded, "act_foreign", user_id="u2")

    tools = MovementTools(seeded)
    rows = tools.movement_list("u1", place="lake")["activities"]

    assert [row["id"] for row in rows] == ["act_at_lake"]
    assert rows[0]["place"] == "Lake"

    unknown = tools.movement_list("u1", place="nowhere")
    assert unknown == {"ok": True, "activities": [], "count": 0}


# -- movement_get ----------------------------------------------------------


def test_get_returns_splits_note_and_a_route_card_but_no_raw_points(seeded):
    place = PlaceRepo(seeded).create("u1", name="Lake", lat=10.0, lon=20.0)
    _seed(
        seeded,
        "act_get",
        route_label="morning loop",
        place_id=place.id,
        note="x" * 600,
    )
    repo = SessionRepo(seeded)
    repo.add_points(
        "u1",
        "act_get",
        [Point(t_ms=1, lat=10.0, lon=20.0, accuracy_m=3.0)],
    )
    repo.add_event("u1", "act_get", Event(t_ms=1, kind="pause"))
    repo.replace_laps(
        "u1",
        "act_get",
        [
            Split(
                idx=index,
                start_ms=index * 1000,
                end_ms=(index + 1) * 1000,
                distance_m=1000.0,
                duration_s=600,
                ascent_m=2.0,
            )
            for index in range(3)
        ],
    )

    result = MovementTools(seeded).movement_get("u1", "act_get")

    assert result["ok"] is True
    activity = result["activity"]
    assert activity["id"] == "act_get"
    assert activity["place"]["name"] == "Lake"
    assert len(activity["note"]) <= 400
    assert activity["note"].endswith("…")
    assert activity["route_label"] == "morning loop"
    assert activity["event_flags"] == {"pause": 1}
    assert len(result["splits"]) == 3
    assert result["splits"][0]["idx"] == 0

    [card] = result["cards"]
    assert card["type"] == "movement_route"
    assert card["activityId"] == "act_get"
    assert card["href"] == "/movement/session?id=act_get"
    assert card["title"] == "Lake"
    assert not {"lat", "lon", "points", "samples"} & _keys(result)


def test_get_caps_splits_at_twenty(seeded):
    _seed(seeded, "act_many_splits")
    SessionRepo(seeded).replace_laps(
        "u1",
        "act_many_splits",
        [
            Split(
                idx=index,
                start_ms=index * 1000,
                end_ms=(index + 1) * 1000,
                distance_m=1000.0,
                duration_s=600,
            )
            for index in range(30)
        ],
    )

    result = MovementTools(seeded).movement_get("u1", "act_many_splits")
    assert len(result["splits"]) == 20


def test_get_treats_pending_foreign_and_missing_ids_alike(seeded):
    _seed(seeded, "act_pending_get", status="pending")
    _seed(seeded, "act_foreign_get", user_id="u2")

    tools = MovementTools(seeded)
    missing = tools.movement_get("u1", "act_missing")
    pending = tools.movement_get("u1", "act_pending_get")
    foreign = tools.movement_get("u1", "act_foreign_get")

    assert missing == {
        "ok": False,
        "error": "not_found",
        "message": "activity not found",
    }
    assert pending == missing
    assert foreign == missing


# -- movement_summary ------------------------------------------------------


def test_summary_reports_explicit_dates_and_candidate_count_without_candidates(seeded):
    _seed(
        seeded,
        "act_sum1",
        started="2026-11-02T10:00:00+00:00",
        moving_s=1200,
        distance_m=1500.0,
    )
    _seed(
        seeded,
        "act_sum2",
        started="2026-11-03T10:00:00+00:00",
        moving_s=600,
        distance_m=800.0,
    )
    _seed(
        seeded,
        "act_cand1",
        started="2026-11-04T10:00:00+00:00",
        status="candidate",
        moving_s=900,
        distance_m=1000.0,
    )
    _seed(
        seeded,
        "act_cand2",
        started="2026-11-05T10:00:00+00:00",
        status="candidate",
        moving_s=900,
        distance_m=1000.0,
    )
    _seed(
        seeded,
        "act_dismissed1",
        started="2026-11-06T10:00:00+00:00",
        status="dismissed",
    )
    _seed(
        seeded, "act_pending_sum", started="2026-11-07T10:00:00+00:00", status="pending"
    )

    result = MovementTools(seeded).movement_summary("u1", period="all", tz="UTC")

    assert result["ok"] is True
    summary = result["summary"]
    assert summary["from_date"] == "2026-11-02"
    assert summary["to_date"] == datetime.now(UTC).date().isoformat()
    assert summary["sessions"] == 2
    assert summary["moving_s"] == 1800
    assert summary["distance_m"] == 2300.0
    assert summary["active_days"] == 2
    assert summary["candidate_count"] == 2


def test_summary_month_uses_the_requested_zone(seeded):
    result = MovementTools(seeded).movement_summary(
        "u1", period="month", tz="Europe/Berlin"
    )

    assert result["ok"] is True
    summary = result["summary"]
    today = datetime.now(UTC).astimezone(ZoneInfo("Europe/Berlin"))
    assert summary["from_date"] == today.date().replace(day=1).isoformat()
    assert summary["from_date"].endswith("-01")


def test_summary_rejects_an_unknown_timezone(seeded):
    result = MovementTools(seeded).movement_summary("u1", tz="Mars/Olympus")

    assert result == {
        "ok": False,
        "error": "invalid_argument",
        "message": "unknown timezone: Mars/Olympus",
    }


# -- movement_compare ------------------------------------------------------


def test_compare_returns_both_ranges_and_deltas(seeded):
    _seed(
        seeded,
        "act_a1",
        started="2026-10-26T10:00:00+00:00",
        moving_s=600,
        distance_m=700.0,
    )
    _seed(
        seeded,
        "act_b1",
        started="2026-11-02T10:00:00+00:00",
        moving_s=1200,
        distance_m=1500.0,
    )
    _seed(
        seeded,
        "act_b2",
        started="2026-11-03T10:00:00+00:00",
        moving_s=600,
        distance_m=800.0,
    )

    result = MovementTools(seeded).movement_compare(
        "u1",
        "2026-10-26",
        "2026-11-01",
        "2026-11-02",
        "2026-11-08",
        tz="UTC",
    )

    assert result["ok"] is True
    assert result["a"]["sessions"] == 1
    assert result["b"]["sessions"] == 2
    assert result["deltas"] == {
        "sessions": 1,
        "moving_s": 1200,
        "distance_m": 1600.0,
        "active_days": 1,
    }


def test_compare_rejects_a_backwards_range(seeded):
    result = MovementTools(seeded).movement_compare(
        "u1", "2026-11-08", "2026-11-02", "2026-11-02", "2026-11-08"
    )
    assert result["ok"] is False
    assert result["error"] == "invalid_argument"


# -- movement_trend --------------------------------------------------------


def test_trend_returns_weeks_oldest_first(seeded):
    monday = _local_monday()
    _seed(
        seeded,
        "act_trend_old",
        started=f"{monday - timedelta(days=14)}T10:00:00+00:00",
        moving_s=600,
        distance_m=700.0,
    )
    _seed(
        seeded,
        "act_trend_now",
        started=f"{monday}T10:00:00+00:00",
        moving_s=1800,
        distance_m=2100.0,
    )

    result = MovementTools(seeded).movement_trend("u1", weeks=3, tz="UTC")

    assert result["ok"] is True
    assert result["metric"] == "minutes"
    starts = [week["start_date"] for week in result["weeks"]]
    assert starts == [
        (monday - timedelta(days=14)).isoformat(),
        (monday - timedelta(days=7)).isoformat(),
        monday.isoformat(),
    ]
    assert result["weeks"][0]["sessions"] == 1
    assert result["weeks"][0]["value"] == 10.0
    assert result["weeks"][1]["sessions"] == 0
    assert result["weeks"][2]["value"] == 30.0
    assert result["weeks"][2]["active_days"] == 1


# -- movement_records ------------------------------------------------------


def test_records_name_the_activity_holding_each_best(seeded):
    _seed(
        seeded,
        "act_long",
        started="2026-11-01T10:00:00+00:00",
        duration_s=3600,
        distance_m=3000.0,
    )
    _seed(
        seeded,
        "act_far",
        started="2026-11-02T10:00:00+00:00",
        duration_s=1800,
        distance_m=6000.0,
    )
    _seed(
        seeded,
        "act_fast",
        started="2026-11-03T10:00:00+00:00",
        kind="run",
        distance_m=2000.0,
        avg_pace_s_km=300.0,
    )

    result = MovementTools(seeded).movement_records("u1")

    assert result["ok"] is True
    by_name = {record["name"]: record for record in result["records"]}
    assert by_name["longest_duration"]["activity_id"] == "act_long"
    assert by_name["longest_distance"]["activity_id"] == "act_far"
    assert by_name["fastest_run_pace"]["activity_id"] == "act_fast"
    assert by_name["fastest_run_pace"]["unit"] == "s/km"


def test_records_can_be_filtered_to_runs(seeded):
    _seed(seeded, "act_walk", distance_m=9000.0)
    _seed(seeded, "act_run", kind="run", distance_m=2000.0, avg_pace_s_km=280.0)

    result = MovementTools(seeded).movement_records("u1", kind="run")

    by_name = {record["name"]: record for record in result["records"]}
    assert by_name["longest_distance"]["activity_id"] == "act_run"
    assert by_name["fastest_run_pace"]["activity_id"] == "act_run"


# -- movement_places -------------------------------------------------------


def test_places_report_visit_counts_without_coordinates(seeded):
    place = PlaceRepo(seeded).create("u1", name="Lake", lat=10.0, lon=20.0)
    _seed(seeded, "act_visit1", started="2026-11-01T10:00:00+00:00", place_id=place.id)
    _seed(seeded, "act_visit2", started="2026-11-02T10:00:00+00:00", place_id=place.id)
    _seed(
        seeded,
        "act_cand_visit",
        started="2026-11-03T10:00:00+00:00",
        status="candidate",
        place_id=place.id,
    )

    result = MovementTools(seeded).movement_places("u1")

    assert result["ok"] is True
    assert result["count"] == 1
    [row] = result["places"]
    assert row == {
        "id": place.id,
        "name": "Lake",
        "kind": "place",
        "radius_m": 150,
        "visit_count": 2,
        "last_visit": "2026-11-02T10:00:00+00:00",
    }
    assert not {"lat", "lon", "lat_e7", "lon_e7"} & _keys(result)


# -- movement_route --------------------------------------------------------


def test_route_returns_a_card_and_never_coordinates(seeded):
    _seed(seeded, "act_route", route_label="morning loop")

    result = MovementTools(seeded).movement_route("u1", "act_route")

    assert result["ok"] is True
    assert result["activity_id"] == "act_route"
    [card] = result["cards"]
    assert set(card) == {"type", "activityId", "title", "subtitle", "href"}
    assert card["type"] == "movement_route"
    assert card["activityId"] == "act_route"
    assert card["title"] == "morning loop"
    assert card["href"] == "/movement/session?id=act_route"
    assert "km" in card["subtitle"]
    assert "moving" in card["subtitle"]
    assert not {"lat", "lon", "points", "samples"} & _keys(result)


def test_card_labels_moving_and_elapsed_time(seeded):
    _seed(seeded, "act_card", moving_s=300, duration_s=540)

    [card] = MovementTools(seeded).movement_route("u1", "act_card")["cards"]

    assert card["subtitle"].endswith("5 min moving · 9 min elapsed")


def test_card_omits_elapsed_when_it_matches_moving(seeded):
    _seed(seeded, "act_card_even", moving_s=300, duration_s=310)

    [card] = MovementTools(seeded).movement_route("u1", "act_card_even")["cards"]

    assert card["subtitle"].endswith("5 min moving")
    assert "elapsed" not in card["subtitle"]


def test_route_rejects_a_foreign_or_pending_id(seeded):
    _seed(seeded, "act_route_foreign", user_id="u2")
    _seed(seeded, "act_route_pending", status="pending")

    tools = MovementTools(seeded)
    assert tools.movement_route("u1", "act_route_foreign") == {
        "ok": False,
        "error": "not_found",
        "message": "activity not found",
    }
    assert tools.movement_route("u1", "act_route_pending")["error"] == "not_found"


# -- read-only -------------------------------------------------------------


def test_no_tool_mutates_the_database(seeded):
    place = PlaceRepo(seeded).create("u1", name="Lake", lat=10.0, lon=20.0)
    _seed(seeded, "act_ro", place_id=place.id)
    tools = MovementTools(seeded)
    before = seeded.total_changes

    for name, fn in tools.as_tool_map().items():
        if name == "movement_list":
            fn("u1")
        elif name in {"movement_get", "movement_route"}:
            fn("u1", "act_ro")
        elif name == "movement_summary":
            fn("u1", period="all", tz="UTC")
        elif name == "movement_compare":
            fn("u1", "2026-11-01", "2026-11-07", "2026-11-08", "2026-11-14", tz="UTC")
        elif name == "movement_trend":
            fn("u1", weeks=2, tz="UTC")
        elif name == "movement_records" or name == "movement_places":
            fn("u1")

    assert seeded.total_changes == before


def test_user_id_is_hidden_from_tool_schemas(seeded):
    from app.agent.loop import AgentLoop

    tools = MovementTools(seeded).as_tool_map()
    loop = AgentLoop(seeded, SimpleNamespace(name="fake"), tools=tools, model="m")

    for name, fn in tools.items():
        schema = loop._tool_schema(name, fn)
        properties = schema["function"]["parameters"]["properties"]
        assert "user_id" not in properties
        if name in {"movement_get", "movement_route"}:
            assert "activity_id" in properties


# -- registry gate (real call sites) --------------------------------------


class _FakeProvider:
    """Minimal streaming provider; no network, no catalog."""

    name = "fake"

    async def list_models(self):
        return []

    async def stream_chat(self, request):
        from app.providers.base import StreamEvent

        yield StreamEvent.token("ok")
        yield StreamEvent.done("stop")


def _movement_keys(registry) -> set[str]:
    return {name for name in registry.as_tool_map() if name.startswith("movement_")}


def test_default_registry_has_no_movement_tools(seeded):
    from app.agent.factory import build_tool_registry

    assert _movement_keys(build_tool_registry(seeded)) == set()


def test_registry_includes_movement_tools_when_opted_in(seeded):
    from app.agent.factory import build_tool_registry

    registry = build_tool_registry(seeded, include_movement=True)

    assert _movement_keys(registry) == MOVEMENT_TOOL_NAMES


def _spy_registry(monkeypatch):
    """Record every factory call, including background call sites' kwargs."""
    from app import main as main_module
    from app.agent import factory

    calls: list[dict] = []
    real = factory.build_tool_registry

    def spy(conn, **kwargs):
        calls.append(kwargs)
        return real(conn, **kwargs)

    monkeypatch.setattr(factory, "build_tool_registry", spy)
    monkeypatch.setattr(main_module, "build_tool_registry", spy)
    return calls


def test_chat_loop_includes_movement_tools(seeded, monkeypatch):
    from app.agent.loop import TurnQueue
    from app.api import chat
    from app.config import Settings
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

    assert _movement_keys(loop.registry) == MOVEMENT_TOOL_NAMES


def test_background_call_sites_leave_movement_out(seeded, monkeypatch):
    from app import main as main_module
    from app.agent.loop import AgentLoop
    from app.agent.swarm import SwarmCoordinator
    from app.api import tasks as tasks_api
    from app.config import Settings
    from app.scheduler.runner import Scheduler

    calls = _spy_registry(monkeypatch)
    settings = Settings(db_path=":memory:")

    # TaskEngine (main.py)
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
    task_app = SimpleNamespace(state=task_state)
    engine = main_module._build_task_engine(task_app)
    assert _movement_keys(engine.registry) == set()

    # JobRunner (main.py)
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
    job_app = SimpleNamespace(state=job_state)
    runner = main_module._build_job_runner(job_app)
    assert _movement_keys(runner.registry) == set()

    # tasks API fallback engine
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
    api_request = SimpleNamespace(app=SimpleNamespace(state=api_state))
    api_engine = tasks_api.get_task_engine(api_request, seeded)
    assert _movement_keys(api_engine.registry) == set()

    # AgentLoop fallback registry
    loop = AgentLoop(seeded, _FakeProvider(), model="m")
    assert _movement_keys(loop.registry) == set()

    assert calls  # every real call site built a registry through the factory
    assert all(call.get("include_movement", False) is False for call in calls)

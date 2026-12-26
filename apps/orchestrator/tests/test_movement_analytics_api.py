"""HTTP contract for movement analytics, routes, samples, export, and import.

Every coordinate here is synthetic around the origin: the fixtures and the
generated tracks carry no real place, route, or bounding box.
"""

from __future__ import annotations

import hashlib
import itertools
import time as time_module
import xml.etree.ElementTree as ET
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import gpxpy
import pytest

from app.auth.pairing import PairingService
from app.modules.movement.repo import SessionRepo
from app.db.repositories.users import UserRepo
from app.modules.movement import analytics
from app.modules.movement.pipeline import compute
from app.modules.movement.settings import movement_settings
from app.modules.movement.types import Derived, Point

PREFIX = "/v1/movement"
FIXTURES = Path(__file__).parent / "fixtures" / "movement"
CLEAN_GPX = FIXTURES / "clean.gpx"

BERLIN = ZoneInfo("Europe/Berlin")
#: 2024-01-01T00:00:00Z, the clean fixture's first timestamp.
FIXTURE_BASE_MS = 1_704_067_200_000


@pytest.fixture(autouse=True)
def _fresh_movement_settings(monkeypatch):
    """Keep the cached settings out of the way of per-test env overrides."""
    from app.modules.movement import api as movement_api

    monkeypatch.delenv("POTAETO_MOVEMENT_TZ", raising=False)
    monkeypatch.delenv("POTAETO_MOVEMENT_RAW_DIR", raising=False)
    movement_settings.cache_clear()
    # The in-process samples cache must not leak stored-sequences across the
    # fresh in-memory DBs of different tests (session ids are reused here).
    movement_api._clear_cumdist_cache()
    yield
    movement_api._clear_cumdist_cache()
    movement_settings.cache_clear()


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds")


def _local(day: date, hour: int = 10, minute: int = 0) -> datetime:
    """An instant at ``day``/``hour`` in Europe/Berlin, as UTC."""
    return datetime.combine(day, time(hour, minute), tzinfo=BERLIN).astimezone(UTC)


def _seed(
    db,
    session_id: str,
    *,
    started: datetime,
    duration_s: int = 1800,
    moving_s: int = 1500,
    distance_m: float = 2000.0,
    kind: str = "walk",
    status: str = "recorded",
    avg_pace_s_km: float | None = None,
    tz_offset_min: int = 0,
    user_id: str = "auth-user",
) -> None:
    """Insert a session with pinned derived numbers (no pipeline run)."""
    repo = SessionRepo(db)
    repo.create(
        user_id,
        kind=kind,
        source="tap",
        started_at=_iso(started),
        ended_at=_iso(started + timedelta(seconds=duration_s)),
        tz_offset_min=tz_offset_min,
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
            status=None if status == "pending" else status,
            avg_speed_mps=distance_m / moving_s if moving_s else None,
            avg_pace_s_km=avg_pace_s_km,
        ),
    )


def _seed_points(
    db,
    session_id: str,
    count: int = 120,
    *,
    start_ms: int = FIXTURE_BASE_MS,
    user_id: str = "auth-user",
) -> list[Point]:
    """Store a northward 1 Hz synthetic track on an existing session."""
    points = [
        Point(
            t_ms=start_ms + index * 1000,
            lat=index * 1e-5,
            lon=0.0,
            ele_m=10.0 + index * 0.01,
            accuracy_m=4.0,
            speed_mps=1.1,
        )
        for index in range(count)
    ]
    SessionRepo(db).add_points(user_id, session_id, points)
    return points


def _count_sessions(db) -> int:
    row = db.execute(
        "SELECT COUNT(*) FROM movement_sessions WHERE user_id = 'auth-user'"
    ).fetchone()
    return int(row[0])


def _second_headers(db, user_id: str = "u2") -> dict[str, str]:
    UserRepo(db).create(user_id, user_id=user_id)
    service = PairingService(db)
    token = service.exchange(service.create_code(user_id), f"{user_id}-device").token
    return {"Authorization": f"Bearer {token}"}


def _gpx_bytes(count: int = 200) -> bytes:
    """A synthetic 1 Hz GPX that starts when the clean fixture does."""
    start = datetime(2024, 1, 1, tzinfo=UTC)
    prefix = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<gpx version="1.1" creator="fixture" '
        'xmlns="http://www.topografix.com/GPX/1/1"><trk><name>synthetic</name>'
        "<trkseg>"
    )
    parts = [prefix]
    for index in range(count):
        stamp = (start + timedelta(seconds=index)).strftime("%Y-%m-%dT%H:%M:%SZ")
        parts.append(
            f'<trkpt lat="{index * 0.00001:.9f}" lon="0.000000000">'
            f"<ele>10.00</ele><time>{stamp}</time></trkpt>"
        )
    parts.append("</trkseg></trk></gpx>")
    return "".join(parts).encode()


def _raw_dir(monkeypatch, tmp_path) -> Path:
    raw = tmp_path / "movement-raw"
    monkeypatch.setenv("POTAETO_MOVEMENT_RAW_DIR", str(raw))
    movement_settings.cache_clear()
    return raw


def _set_rate_limits(client, **overrides) -> None:
    """Point the test app's settings at tighter movement budgets."""
    from dataclasses import replace

    client.app.state.settings = replace(client.app.state.settings, **overrides)


def test_analytics_routes_require_device_auth(client):
    assert client.get(f"{PREFIX}/summary").status_code == 401
    assert client.get(f"{PREFIX}/trend").status_code == 401
    assert client.get(f"{PREFIX}/records").status_code == 401
    assert client.get(f"{PREFIX}/places").status_code == 401
    assert client.post(f"{PREFIX}/import").status_code == 401
    assert client.get(f"{PREFIX}/routes.geojson").status_code == 401


def test_summary_week_uses_owner_local_week(client, api_db, auth_headers):
    today = datetime.now(UTC).astimezone(BERLIN).date()
    monday = today - timedelta(days=today.weekday())
    _seed(
        api_db,
        "act_mon",
        started=_local(monday, 9),
        moving_s=600,
        distance_m=3000.0,
    )
    _seed(
        api_db,
        "act_wed",
        started=_local(monday + timedelta(days=2), 18),
        duration_s=2400,
        moving_s=2100,
        distance_m=1200.0,
    )
    # Outside the local week, and never counted in totals.
    _seed(api_db, "act_prev", started=_local(monday - timedelta(days=7), 9))
    _seed(
        api_db,
        "act_dismissed",
        started=_local(monday + timedelta(days=1), 11),
        status="dismissed",
    )
    _seed(
        api_db,
        "act_candidate",
        started=_local(monday + timedelta(days=3), 11),
        status="candidate",
    )
    _seed(
        api_db,
        "act_pending",
        started=_local(monday + timedelta(days=4), 11),
        status="pending",
    )

    response = client.get(
        f"{PREFIX}/summary",
        params={"period": "week", "tz": "Europe/Berlin"},
        headers=auth_headers,
    )

    assert response.status_code == 200
    body = response.json()
    assert body["from_date"] == monday.isoformat()
    assert body["to_date"] == (monday + timedelta(days=6)).isoformat()
    assert body["sessions"] == 2
    assert body["moving_s"] == 2700
    assert body["distance_m"] == pytest.approx(4200.0)
    assert body["active_days"] == 2
    assert body["candidate_count"] == 1
    # Time on feet wins even though the other session is farther.
    assert body["longest"]["activity_id"] == "act_wed"
    assert body["longest"]["moving_s"] == 2100
    assert body["longest"]["distance_m"] == pytest.approx(1200.0)


def test_summary_all_window_covers_old_candidates(client, api_db, auth_headers):
    _seed(
        api_db,
        "act_old_candidate",
        started=datetime(2025, 1, 15, 10, 0, tzinfo=UTC),
        status="candidate",
    )

    response = client.get(
        f"{PREFIX}/summary",
        params={"period": "all", "tz": "UTC"},
        headers=auth_headers,
    )

    assert response.status_code == 200
    body = response.json()
    assert body["from_date"] == "2025-01-15"
    assert body["sessions"] == 0
    assert body["moving_s"] == 0
    assert body["candidate_count"] == 1


def test_summary_places_late_utc_session_on_the_next_local_day(
    client, api_db, auth_headers
):
    # 2026-06-07T22:30Z is 00:30 on 2026-06-08 in Berlin (UTC+2). The stored
    # device offset agrees, but the query's IANA zone is what groups the day.
    _seed(
        api_db,
        "act_late",
        started=datetime(2026, 6, 7, 22, 30, tzinfo=UTC),
        moving_s=1200,
        distance_m=1600.0,
        tz_offset_min=120,
    )

    next_day = client.get(
        f"{PREFIX}/summary",
        params={"from": "2026-06-08", "to": "2026-06-08", "tz": "Europe/Berlin"},
        headers=auth_headers,
    )
    previous_day = client.get(
        f"{PREFIX}/summary",
        params={"from": "2026-06-07", "to": "2026-06-07", "tz": "Europe/Berlin"},
        headers=auth_headers,
    )

    assert next_day.status_code == 200
    assert next_day.json()["sessions"] == 1
    assert next_day.json()["from_date"] == "2026-06-08"
    assert previous_day.json()["sessions"] == 0


def test_summary_groups_by_local_days_across_a_dst_change(
    client, api_db, auth_headers
):
    """A spring-forward day must keep real local-midnight windows.

    Europe/Berlin 2026-03-29 springs from UTC+1 to UTC+2. Both sessions below
    start on the same UTC date (2026-03-29), but they belong to two different
    local days (23:30 on the 29th and 00:30 on the 30th), so a fixed offset
    would put them in one bucket while the zone-aware window must not.
    """
    # Berlin's local midnights around the transition are not 24 h apart.
    assert analytics.local_midnight_utc(
        date(2026, 3, 29), BERLIN
    ) == datetime(2026, 3, 28, 23, 0, tzinfo=UTC)
    assert analytics.local_midnight_utc(
        date(2026, 3, 30), BERLIN
    ) == datetime(2026, 3, 29, 22, 0, tzinfo=UTC)

    _seed(
        api_db,
        "act_dst_sunday",
        started=_local(date(2026, 3, 29), 23, 30),
        moving_s=1200,
        distance_m=1600.0,
    )
    _seed(
        api_db,
        "act_dst_monday",
        started=_local(date(2026, 3, 30), 0, 30),
        moving_s=1200,
        distance_m=1600.0,
    )

    sunday = client.get(
        f"{PREFIX}/summary",
        params={"from": "2026-03-29", "to": "2026-03-29", "tz": "Europe/Berlin"},
        headers=auth_headers,
    )
    monday = client.get(
        f"{PREFIX}/summary",
        params={"from": "2026-03-30", "to": "2026-03-30", "tz": "Europe/Berlin"},
        headers=auth_headers,
    )

    assert sunday.status_code == 200
    assert sunday.json()["sessions"] == 1
    assert monday.status_code == 200
    assert monday.json()["sessions"] == 1


def test_summary_timezone_precedence_query_then_env_then_server(
    client, api_db, auth_headers, monkeypatch
):
    # 22:30Z on 2026-06-07 lands on the next local day in Berlin, not in UTC.
    _seed(
        api_db,
        "act_late",
        started=datetime(2026, 6, 7, 22, 30, tzinfo=UTC),
        moving_s=1200,
        distance_m=1600.0,
    )

    # Query zone wins over the environment.
    monkeypatch.setenv("POTAETO_MOVEMENT_TZ", "UTC")
    movement_settings.cache_clear()
    assert (
        client.get(
            f"{PREFIX}/summary",
            params={"from": "2026-06-07", "to": "2026-06-07"},
            headers=auth_headers,
        ).json()["sessions"]
        == 1
    )
    assert (
        client.get(
            f"{PREFIX}/summary",
            params={
                "from": "2026-06-07",
                "to": "2026-06-07",
                "tz": "Europe/Berlin",
            },
            headers=auth_headers,
        ).json()["sessions"]
        == 0
    )

    # Environment wins over the server zone when no query zone is supplied.
    monkeypatch.setenv("POTAETO_MOVEMENT_TZ", "Europe/Berlin")
    movement_settings.cache_clear()
    assert (
        client.get(
            f"{PREFIX}/summary",
            params={"from": "2026-06-08", "to": "2026-06-08"},
            headers=auth_headers,
        ).json()["sessions"]
        == 1
    )

    # Neither supplied: the server's local zone groups the day.
    monkeypatch.delenv("POTAETO_MOVEMENT_TZ", raising=False)
    movement_settings.cache_clear()
    try:
        monkeypatch.setenv("TZ", "UTC")
        time_module.tzset()
        assert (
            client.get(
                f"{PREFIX}/summary",
                params={"from": "2026-06-07", "to": "2026-06-07"},
                headers=auth_headers,
            ).json()["sessions"]
            == 1
        )
        monkeypatch.setenv("TZ", "Europe/Berlin")
        time_module.tzset()
        assert (
            client.get(
                f"{PREFIX}/summary",
                params={"from": "2026-06-08", "to": "2026-06-08"},
                headers=auth_headers,
            ).json()["sessions"]
            == 1
        )
    finally:
        monkeypatch.delenv("TZ", raising=False)
        time_module.tzset()


def test_summary_rejects_an_invalid_timezone(client, auth_headers):
    response = client.get(
        f"{PREFIX}/summary",
        params={"tz": "Mars/Olympus_Mons"},
        headers=auth_headers,
    )
    assert response.status_code == 400


def test_trend_returns_two_weeks_oldest_first(client, api_db, auth_headers):
    today = datetime.now(UTC).astimezone(BERLIN).date()
    monday = today - timedelta(days=today.weekday())
    last_monday = monday - timedelta(days=7)
    _seed(
        api_db,
        "act_last",
        started=_local(last_monday, 9),
        moving_s=1200,
        distance_m=1800.0,
    )
    _seed(
        api_db,
        "act_mon",
        started=_local(monday, 9),
        moving_s=600,
        distance_m=800.0,
    )
    _seed(
        api_db,
        "act_wed",
        started=_local(monday + timedelta(days=2), 18),
        moving_s=900,
        distance_m=1300.0,
    )
    _seed(
        api_db,
        "act_old",
        started=_local(last_monday - timedelta(days=7), 9),
    )

    response = client.get(
        f"{PREFIX}/trend",
        params={"weeks": 2, "tz": "Europe/Berlin"},
        headers=auth_headers,
    )

    assert response.status_code == 200
    weeks = response.json()["weeks"]
    assert [week["start_date"] for week in weeks] == [
        last_monday.isoformat(),
        monday.isoformat(),
    ]
    assert weeks[0]["sessions"] == 1
    assert weeks[0]["moving_s"] == 1200
    assert weeks[0]["distance_m"] == pytest.approx(1800.0)
    assert weeks[0]["active_days"] == 1
    assert weeks[1]["sessions"] == 2
    assert weeks[1]["moving_s"] == 1500
    assert weeks[1]["distance_m"] == pytest.approx(2100.0)
    assert weeks[1]["active_days"] == 2


def test_records_report_duration_distance_and_run_pace(client, api_db, auth_headers):
    base = datetime(2026, 3, 2, 8, 0, tzinfo=UTC)
    _seed(
        api_db,
        "act_long_time",
        started=base,
        duration_s=7200,
        moving_s=7000,
        distance_m=20_000.0,
    )
    _seed(
        api_db,
        "act_long_distance",
        started=base + timedelta(days=1),
        duration_s=3600,
        moving_s=3500,
        distance_m=25_000.0,
    )
    _seed(
        api_db,
        "act_run_fast",
        started=base + timedelta(days=2),
        kind="run",
        duration_s=1500,
        moving_s=1500,
        distance_m=5000.0,
        avg_pace_s_km=300.0,
    )
    # Below 1 km: never a pace record, even though the pace would be fastest.
    _seed(
        api_db,
        "act_run_short",
        started=base + timedelta(days=3),
        kind="run",
        duration_s=60,
        moving_s=60,
        distance_m=400.0,
        avg_pace_s_km=150.0,
    )

    response = client.get(
        f"{PREFIX}/records", params={"tz": "Europe/Berlin"}, headers=auth_headers
    )

    assert response.status_code == 200
    records = {record["name"]: record for record in response.json()["records"]}
    assert records["longest_duration"]["activity_id"] == "act_long_time"
    assert records["longest_duration"]["value"] == pytest.approx(7200)
    assert records["longest_duration"]["unit"] == "s"
    assert records["longest_distance"]["activity_id"] == "act_long_distance"
    assert records["longest_distance"]["value"] == pytest.approx(25_000.0)
    assert records["longest_distance"]["unit"] == "m"
    assert records["fastest_run_pace"]["activity_id"] == "act_run_fast"
    assert records["fastest_run_pace"]["value"] == pytest.approx(300.0)
    assert records["fastest_run_pace"]["unit"] == "s/km"
    for record in records.values():
        assert record["started_at"]


def test_route_geojson_returns_the_full_line_and_endpoints(
    client, api_db, auth_headers
):
    _seed(
        api_db,
        "act_route",
        started=datetime(2024, 1, 1, tzinfo=UTC),
        duration_s=119,
        moving_s=119,
        distance_m=156.9,
    )
    points = _seed_points(api_db, "act_route", count=120)

    response = client.get(
        f"{PREFIX}/sessions/act_route/route.geojson",
        params={"max_points": 10},
        headers=auth_headers,
    )

    assert response.status_code == 200
    body = response.json()
    assert body["type"] == "FeatureCollection"
    line = body["features"][0]
    assert line["geometry"]["type"] == "LineString"
    # No trim parameter: the whole recorded route comes back.
    assert len(line["geometry"]["coordinates"]) == len(points)
    first_lon, first_lat = line["geometry"]["coordinates"][0][:2]
    assert first_lat == pytest.approx(points[0].lat)
    assert first_lon == pytest.approx(points[0].lon)

    endpoints = {
        feature["properties"]["role"]: feature
        for feature in body["features"]
        if feature["geometry"]["type"] == "Point"
    }
    assert set(endpoints) == {"start", "end"}
    assert endpoints["start"]["geometry"]["coordinates"][1] == pytest.approx(
        points[0].lat
    )
    assert endpoints["end"]["geometry"]["coordinates"][1] == pytest.approx(
        points[-1].lat
    )


def test_bulk_routes_defaults_to_recorded_and_hides_foreign(
    client, api_db, auth_headers
):
    UserRepo(api_db).create("u2", user_id="u2")
    _seed(api_db, "act_bulk_new", started=datetime(2024, 1, 2, tzinfo=UTC))
    _seed(api_db, "act_bulk_old", started=datetime(2024, 1, 1, tzinfo=UTC))
    _seed(
        api_db,
        "act_bulk_candidate",
        started=datetime(2024, 1, 3, tzinfo=UTC),
        status="candidate",
    )
    _seed(
        api_db,
        "act_bulk_foreign",
        started=datetime(2024, 1, 4, tzinfo=UTC),
        user_id="u2",
    )
    for session_id in ("act_bulk_new", "act_bulk_old", "act_bulk_candidate"):
        _seed_points(api_db, session_id, count=4)
    _seed_points(api_db, "act_bulk_foreign", count=4, user_id="u2")

    response = client.get(f"{PREFIX}/routes.geojson", headers=auth_headers)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/geo+json")
    body = response.json()
    assert body["type"] == "FeatureCollection"
    # Newest first, recorded only: candidate and foreign rows never appear.
    assert [f["properties"]["activity_id"] for f in body["features"]] == [
        "act_bulk_new",
        "act_bulk_old",
    ]
    assert body["session_count"] == 2
    assert body["truncated"] is False
    assert body["total_points"] == 8
    for feature in body["features"]:
        assert feature["geometry"]["type"] == "LineString"
        coordinates = feature["geometry"]["coordinates"]
        assert len(coordinates) == 4
        # Elevation is dropped for payload size even though points carry it.
        assert all(len(coordinate) == 2 for coordinate in coordinates)
        properties = feature["properties"]
        assert properties["kind"] == "walk"
        assert properties["point_count"] == 4
        assert properties["started_at"].startswith("2024-01-0")


def test_bulk_routes_status_candidate_and_date_window(client, api_db, auth_headers):
    _seed(api_db, "act_bulk_rec", started=datetime(2024, 1, 1, tzinfo=UTC))
    _seed(
        api_db,
        "act_bulk_candidate",
        started=datetime(2024, 1, 3, tzinfo=UTC),
        status="candidate",
    )
    _seed_points(api_db, "act_bulk_rec", count=3)
    _seed_points(api_db, "act_bulk_candidate", count=3)

    candidates = client.get(
        f"{PREFIX}/routes.geojson",
        params={"status": "candidate"},
        headers=auth_headers,
    )
    assert candidates.status_code == 200
    body = candidates.json()
    assert [f["properties"]["activity_id"] for f in body["features"]] == [
        "act_bulk_candidate"
    ]
    assert body["session_count"] == 1
    assert body["total_points"] == 3

    # ``from``/``to`` keep the list endpoint's inclusive-day semantics.
    windowed = client.get(
        f"{PREFIX}/routes.geojson",
        params={"status": "candidate", "from": "2024-01-03", "to": "2024-01-03"},
        headers=auth_headers,
    )
    assert windowed.status_code == 200
    assert windowed.json()["session_count"] == 1

    outside = client.get(
        f"{PREFIX}/routes.geojson",
        params={"status": "candidate", "from": "2024-01-02", "to": "2024-01-02"},
        headers=auth_headers,
    )
    assert outside.status_code == 200
    outside_body = outside.json()
    assert outside_body["features"] == []
    assert outside_body["session_count"] == 0
    assert outside_body["truncated"] is False
    assert outside_body["total_points"] == 0


def test_bulk_routes_per_route_cap_strides_large_session(client, api_db, auth_headers):
    _seed(api_db, "act_bulk_large", started=datetime(2024, 1, 1, tzinfo=UTC))
    points = _seed_points(api_db, "act_bulk_large", count=120)

    response = client.get(
        f"{PREFIX}/routes.geojson",
        params={"max_points_per_route": 10},
        headers=auth_headers,
    )

    assert response.status_code == 200
    body = response.json()
    assert body["session_count"] == 1
    assert body["total_points"] == 10
    feature = body["features"][0]
    coordinates = feature["geometry"]["coordinates"]
    # ceil(120 / 10) = 12, so seqs 0, 12, 24, ... survive.
    assert len(coordinates) == 10
    assert coordinates[0][1] == pytest.approx(points[0].lat)
    assert coordinates[1][1] == pytest.approx(points[12].lat)
    assert feature["properties"]["point_count"] == 10


def test_bulk_routes_max_points_per_route_hard_cap(client, api_db, auth_headers):
    _seed(api_db, "act_bulk_huge", started=datetime(2024, 1, 1, tzinfo=UTC))
    _seed_points(api_db, "act_bulk_huge", count=2500)

    response = client.get(
        f"{PREFIX}/routes.geojson",
        params={"max_points_per_route": 50_000},
        headers=auth_headers,
    )

    assert response.status_code == 200
    feature = response.json()["features"][0]
    # The 2000 hard cap clamps the request: stride = ceil(2500 / 2000) = 2.
    assert len(feature["geometry"]["coordinates"]) == 1250
    assert feature["properties"]["point_count"] == 1250


def test_bulk_routes_truncation_flag_when_budget_exceeded(
    client, api_db, auth_headers, monkeypatch
):
    monkeypatch.setattr("app.modules.movement.api.MAX_BULK_ROUTE_POINTS", 7)
    _seed(api_db, "act_trunc_new", started=datetime(2024, 1, 2, tzinfo=UTC))
    _seed(api_db, "act_trunc_old", started=datetime(2024, 1, 1, tzinfo=UTC))
    _seed_points(api_db, "act_trunc_new", count=5)
    _seed_points(api_db, "act_trunc_old", count=5)

    response = client.get(f"{PREFIX}/routes.geojson", headers=auth_headers)

    assert response.status_code == 200
    body = response.json()
    # Newest route fits the budget; the older one is beyond it and omitted.
    assert body["truncated"] is True
    assert [f["properties"]["activity_id"] for f in body["features"]] == [
        "act_trunc_new"
    ]
    assert body["session_count"] == 1
    assert body["total_points"] == 5


def test_bulk_routes_requires_device_auth(client):
    response = client.get(f"{PREFIX}/routes.geojson")
    summary = client.get(f"{PREFIX}/summary")

    assert response.status_code == 401
    assert response.json() == summary.json()


def test_samples_decimate_and_respect_the_point_cap(client, api_db, auth_headers):
    _seed(
        api_db,
        "act_samples",
        started=datetime(2024, 1, 1, tzinfo=UTC),
        duration_s=11,
        moving_s=11,
        distance_m=12.0,
    )
    points = _seed_points(api_db, "act_samples", count=12)

    strided = client.get(
        f"{PREFIX}/sessions/act_samples/samples",
        params={"stride": 2, "max_points": 3000},
        headers=auth_headers,
    )
    capped = client.get(
        f"{PREFIX}/sessions/act_samples/samples",
        params={"stride": 1, "max_points": 4},
        headers=auth_headers,
    )
    oversized = client.get(
        f"{PREFIX}/sessions/act_samples/samples",
        params={"max_points": 50_000},
        headers=auth_headers,
    )
    too_small = client.get(
        f"{PREFIX}/sessions/act_samples/samples",
        params={"max_points": 1},
        headers=auth_headers,
    )

    assert strided.status_code == 200
    body = strided.json()
    assert body["stride"] == 2
    assert [sample["t_ms"] for sample in body["samples"]] == [
        point.t_ms for point in points[::2]
    ]
    assert len(capped.json()["samples"]) == 4
    # Above the hard cap is clamped, never a 422 and never more than the cap.
    assert oversized.status_code == 200
    assert len(oversized.json()["samples"]) == len(points)
    # The spec's lower bound is 2 points.
    assert too_small.status_code == 422


def test_samples_series_is_smoothed_and_keeps_timing(
    client, api_db, auth_headers
):
    """The route applies the pipeline's 21 s smoother without changing timing."""
    _seed(
        api_db,
        "act_spike",
        started=datetime(2024, 1, 1, tzinfo=UTC),
        duration_s=59,
        moving_s=59,
        distance_m=60.0,
    )
    points = [
        Point(
            t_ms=FIXTURE_BASE_MS + index * 1000,
            lat=index * 1e-5,
            lon=0.0,
            ele_m=10.0,
            accuracy_m=4.0,
            speed_mps=30.0 if index == 10 else 1.0,
        )
        for index in range(60)
    ]
    SessionRepo(api_db).add_points("auth-user", "act_spike", points)

    response = client.get(
        f"{PREFIX}/sessions/act_spike/samples", headers=auth_headers
    )

    assert response.status_code == 200
    body = response.json()
    samples = body["samples"]
    assert body["stride"] == 1
    # Smoothing never drops, adds, or retimes a sample.
    assert len(samples) == len(points)
    assert [sample["t_ms"] for sample in samples] == [
        point.t_ms for point in points
    ]
    # A 30 m/s spike is attenuated by the 21 s triangular window.
    spike = samples[10]["speed_mps"]
    assert spike is not None
    assert 1.0 < spike < 5.0
    # Far outside the window the baseline is untouched.
    assert samples[30]["speed_mps"] == pytest.approx(1.0)


def test_samples_include_cumulative_distance_from_first_point(
    client, api_db, auth_headers
):
    """Each sample carries cumulative distance over the stored sequence.

    The fixture steps 1e-4 degrees of latitude per sample (about 11.1 m on
    the WGS-84 meridian), so seq N sits near N times that leg.
    """
    _seed(
        api_db,
        "act_cumdist",
        started=datetime(2024, 1, 1, tzinfo=UTC),
        duration_s=40,
        moving_s=40,
        distance_m=44.0,
    )
    points = [
        Point(
            t_ms=FIXTURE_BASE_MS + index * 10_000,
            lat=index * 1e-4,
            lon=0.0,
            ele_m=10.0,
            accuracy_m=4.0,
            speed_mps=1.1,
        )
        for index in range(5)
    ]
    SessionRepo(api_db).add_points("auth-user", "act_cumdist", points)

    response = client.get(
        f"{PREFIX}/sessions/act_cumdist/samples", headers=auth_headers
    )

    assert response.status_code == 200
    samples = response.json()["samples"]
    assert len(samples) == len(points)
    assert samples[0]["distance_m"] == 0.0
    assert [sample["distance_m"] for sample in samples] == pytest.approx(
        [index * 11.057 for index in range(5)], abs=0.1
    )
    distances = [sample["distance_m"] for sample in samples]
    assert all(
        later >= earlier for earlier, later in itertools.pairwise(distances)
    )


def test_samples_stride_uses_full_resolution_cumulative(
    client, api_db, auth_headers
):
    """Strided rows keep full-sequence cumulative, not decimated-leg sums.

    The staircase fixture turns at every sample, so a decimated chord
    (seq 0 -> 2, then 2 -> 4) measures about 15.7 m per hop while the full
    two-leg path measures about 22.2 m; stride 2 must report the latter.
    """
    _seed(
        api_db,
        "act_cumstride",
        started=datetime(2024, 1, 1, tzinfo=UTC),
        duration_s=40,
        moving_s=40,
        distance_m=44.0,
    )
    coords = [
        (0.0, 0.0),
        (1e-4, 0.0),
        (1e-4, 1e-4),
        (2e-4, 1e-4),
        (2e-4, 2e-4),
    ]
    points = [
        Point(
            t_ms=FIXTURE_BASE_MS + index * 10_000,
            lat=lat,
            lon=lon,
            ele_m=10.0,
            accuracy_m=4.0,
            speed_mps=1.1,
        )
        for index, (lat, lon) in enumerate(coords)
    ]
    SessionRepo(api_db).add_points("auth-user", "act_cumstride", points)

    response = client.get(
        f"{PREFIX}/sessions/act_cumstride/samples",
        params={"stride": 2},
        headers=auth_headers,
    )

    assert response.status_code == 200
    samples = response.json()["samples"]
    assert [sample["t_ms"] for sample in samples] == [
        point.t_ms for point in points[::2]
    ]
    distances = [sample["distance_m"] for sample in samples]
    assert distances[0] == 0.0
    assert distances == pytest.approx([0.0, 22.19, 44.38], abs=0.1)
    # Full-resolution legs, not the ~31.4 m decimated-chord total.
    assert distances[1] > 20.0
    assert distances[2] > 40.0
    assert all(
        later >= earlier for earlier, later in itertools.pairwise(distances)
    )


def _cum_fixture_points(fixtures) -> list[Point]:
    """Points from ``(t_s, lat, lon, accuracy_m)`` rows at the fixture base."""
    return [
        Point(
            t_ms=FIXTURE_BASE_MS + t_s * 1000,
            lat=lat,
            lon=lon,
            ele_m=10.0,
            accuracy_m=accuracy_m,
            speed_mps=1.1,
        )
        for t_s, lat, lon, accuracy_m in fixtures
    ]


def _cum_distances(client, session_id, auth_headers, **params) -> list[float]:
    response = client.get(
        f"{PREFIX}/sessions/{session_id}/samples",
        params=params or None,
        headers=auth_headers,
    )
    assert response.status_code == 200
    distances = [sample["distance_m"] for sample in response.json()["samples"]]
    assert all(
        later >= earlier for earlier, later in itertools.pairwise(distances)
    )
    return distances


def test_samples_cumulative_gates_out_spike_fix(client, api_db, auth_headers):
    """A teleporting spike contributes no leg: cumulative stays flat at it.

    Plain geodesic summing would add the ~1 100 m out-and-back legs; the
    pipeline-gated cumulative (and the pipeline session total) must not.
    """
    _seed(
        api_db,
        "act_cumspike",
        started=datetime(2024, 1, 1, tzinfo=UTC),
        duration_s=22,
        moving_s=22,
        distance_m=33.0,
    )
    points = _cum_fixture_points(
        [
            (0, 0.0, 0.0, 4.0),
            (10, 1e-4, 0.0, 4.0),
            (11, 0.01, 0.0, 4.0),
            (12, 2e-4, 0.0, 4.0),
            (22, 3e-4, 0.0, 4.0),
        ]
    )
    SessionRepo(api_db).add_points("auth-user", "act_cumspike", points)

    distances = _cum_distances(client, "act_cumspike", auth_headers)

    assert distances == pytest.approx([0.0, 11.057, 11.057, 22.115, 33.172], abs=0.1)
    assert distances[-1] == pytest.approx(
        compute(points, [], source="tap").distance_m, abs=0.1
    )


def test_samples_cumulative_gates_out_inaccurate_fix(
    client, api_db, auth_headers
):
    """An inaccurate fix is gated out; the next leg is measured from the
    last accepted fix, not from the inaccurate one (bent fixture)."""
    _seed(
        api_db,
        "act_cuminacc",
        started=datetime(2024, 1, 1, tzinfo=UTC),
        duration_s=40,
        moving_s=40,
        distance_m=33.0,
    )
    points = _cum_fixture_points(
        [
            (0, 0.0, 0.0, 4.0),
            (10, 1e-4, 0.0, 4.0),
            (20, 2e-4, 0.0, 100.0),
            (30, 1e-4, 1e-4, 4.0),
            (40, 2e-4, 1e-4, 4.0),
        ]
    )
    SessionRepo(api_db).add_points("auth-user", "act_cuminacc", points)

    distances = _cum_distances(client, "act_cuminacc", auth_headers)

    assert distances == pytest.approx(
        [0.0, 11.057, 11.057, 22.189, 33.247], abs=0.1
    )
    assert distances[-1] == pytest.approx(
        compute(points, [], source="tap").distance_m, abs=0.1
    )


def test_samples_cumulative_is_zero_before_first_accepted_fix(
    client, api_db, auth_headers
):
    """Rows before the first accepted fix sit at 0.0, flat."""
    _seed(
        api_db,
        "act_cumfirst",
        started=datetime(2024, 1, 1, tzinfo=UTC),
        duration_s=20,
        moving_s=10,
        distance_m=11.0,
    )
    points = _cum_fixture_points(
        [
            (0, 0.0, 0.0, 100.0),
            (10, 1e-4, 0.0, 4.0),
            (20, 2e-4, 0.0, 4.0),
        ]
    )
    SessionRepo(api_db).add_points("auth-user", "act_cumfirst", points)

    distances = _cum_distances(client, "act_cumfirst", auth_headers)

    assert distances == pytest.approx([0.0, 0.0, 11.057], abs=0.1)
    assert distances[-1] == pytest.approx(
        compute(points, [], source="tap").distance_m, abs=0.1
    )


def test_samples_cumulative_is_flat_across_gap(client, api_db, auth_headers):
    """No leg is summed across a >30 s gap segment boundary."""
    _seed(
        api_db,
        "act_cumgap",
        started=datetime(2024, 1, 1, tzinfo=UTC),
        duration_s=61,
        moving_s=30,
        distance_m=33.0,
    )
    points = _cum_fixture_points(
        [
            (0, 0.0, 0.0, 4.0),
            (10, 1e-4, 0.0, 4.0),
            (41, 2e-4, 0.0, 4.0),
            (51, 3e-4, 0.0, 4.0),
            (61, 4e-4, 0.0, 4.0),
        ]
    )
    SessionRepo(api_db).add_points("auth-user", "act_cumgap", points)

    distances = _cum_distances(client, "act_cumgap", auth_headers)

    assert distances == pytest.approx([0.0, 11.057, 11.057, 22.115, 33.172], abs=0.1)
    assert distances[-1] == pytest.approx(
        compute(points, [], source="tap").distance_m, abs=0.1
    )


def test_samples_cumulative_handles_duplicate_identical_fixes(
    client, api_db, auth_headers
):
    """Identical consecutive fixes are distinct rows with zero legs."""
    _seed(
        api_db,
        "act_cumdup",
        started=datetime(2024, 1, 1, tzinfo=UTC),
        duration_s=20,
        moving_s=20,
        distance_m=22.0,
    )
    points = _cum_fixture_points(
        [
            (0, 0.0, 0.0, 4.0),
            (10, 1e-4, 0.0, 4.0),
            (10, 1e-4, 0.0, 4.0),
            (10, 1e-4, 0.0, 4.0),
            (20, 2e-4, 0.0, 4.0),
        ]
    )
    SessionRepo(api_db).add_points("auth-user", "act_cumdup", points)

    assert _cum_distances(client, "act_cumdup", auth_headers) == pytest.approx(
        [0.0, 11.057, 11.057, 11.057, 22.115], abs=0.1
    )
    assert _cum_distances(
        client, "act_cumdup", auth_headers, stride=2
    ) == pytest.approx([0.0, 11.057, 22.115], abs=0.1)


def test_samples_distance_loads_only_the_needed_prefix(
    client, api_db, auth_headers, monkeypatch
):
    """The full-sequence load is bounded by returned count x stride."""
    _seed(
        api_db,
        "act_cumprefix",
        started=datetime(2024, 1, 1, tzinfo=UTC),
        duration_s=11,
        moving_s=11,
        distance_m=12.0,
    )
    _seed_points(api_db, "act_cumprefix", count=12)
    calls: list[tuple[int, int]] = []
    original = SessionRepo.list_points

    def spy(self, user_id, session_id, *, stride=1, limit=100_000):
        calls.append((stride, limit))
        return original(self, user_id, session_id, stride=stride, limit=limit)

    monkeypatch.setattr(SessionRepo, "list_points", spy)

    response = client.get(
        f"{PREFIX}/sessions/act_cumprefix/samples",
        params={"stride": 2, "max_points": 4},
        headers=auth_headers,
    )

    assert response.status_code == 200
    assert len(response.json()["samples"]) == 4
    # Decimated call (stride=2, cap=4), then the prefix call bounded to
    # returned (4) x stride (2) = 8 rows -- never the 100 000-row cap.
    assert calls == [(2, 4), (1, 8)]


def test_samples_cumulative_chunked_prefix_matches_full_prefix(
    client, api_db, auth_headers, monkeypatch
):
    """Chunk-loaded prefixes give identical gated cumulative values.

    Shrinking the module load cap to 4 forces the chunked path (chunks of
    4) across both an inaccurate fix and a segment split; the results must
    equal the single-load prefix, proving gate/split state carries across
    chunk boundaries.
    """
    _seed(
        api_db,
        "act_cumchunk",
        started=datetime(2024, 1, 1, tzinfo=UTC),
        duration_s=80,
        moving_s=40,
        distance_m=33.0,
    )
    points = _cum_fixture_points(
        [
            (0, 0.0, 0.0, 4.0),
            (10, 1e-4, 0.0, 4.0),
            (20, 1e-4, 1e-4, 4.0),
            (30, 2e-4, 1e-4, 100.0),
            (70, 2e-4, 1e-4, 4.0),
            (80, 2e-4, 2e-4, 4.0),
        ]
    )
    SessionRepo(api_db).add_points("auth-user", "act_cumchunk", points)
    expected = [0.0, 11.057, 22.189, 22.189, 22.189, 33.321]

    baseline = _cum_distances(client, "act_cumchunk", auth_headers)
    assert baseline == pytest.approx(expected, abs=0.1)

    monkeypatch.setattr("app.modules.movement.api.MAX_POINTS_LIMIT", 4)
    chunked = _cum_distances(client, "act_cumchunk", auth_headers)

    assert chunked == pytest.approx(expected, abs=0.1)
    assert chunked == baseline
    assert chunked[-1] == pytest.approx(
        compute(points, [], source="tap").distance_m, abs=0.1
    )


def _spy_on_cumulative_helpers(monkeypatch):
    """Count prefix loads and gated computations in the movement module."""
    from app.modules.movement import api as movement_api

    loader_calls: list[int] = []
    gated_calls: list[int] = []
    original_loader = movement_api._load_stored_prefix
    original_gated = movement_api._gated_cumulative_distances

    def loader_spy(db, user_id, session_id, needed, *, chunk_points=None):
        loader_calls.append(needed)
        return original_loader(
            db, user_id, session_id, needed, chunk_points=chunk_points
        )

    def gated_spy(points):
        gated_calls.append(len(points))
        return original_gated(points)

    monkeypatch.setattr(movement_api, "_load_stored_prefix", loader_spy)
    monkeypatch.setattr(movement_api, "_gated_cumulative_distances", gated_spy)
    return loader_calls, gated_calls


def test_samples_cumulative_is_cached_for_identical_requests(
    client, api_db, auth_headers, monkeypatch
):
    """A repeated identical request reuses the gated cumulative array."""
    _seed(
        api_db,
        "act_cachehit",
        started=datetime(2024, 1, 1, tzinfo=UTC),
        duration_s=40,
        moving_s=40,
        distance_m=44.0,
    )
    points = _cum_fixture_points(
        [
            (0, 0.0, 0.0, 4.0),
            (10, 1e-4, 0.0, 4.0),
            (20, 2e-4, 0.0, 4.0),
            (30, 3e-4, 0.0, 4.0),
            (40, 4e-4, 0.0, 4.0),
        ]
    )
    SessionRepo(api_db).add_points("auth-user", "act_cachehit", points)
    loader_calls, gated_calls = _spy_on_cumulative_helpers(monkeypatch)

    first = client.get(
        f"{PREFIX}/sessions/act_cachehit/samples", headers=auth_headers
    )
    second = client.get(
        f"{PREFIX}/sessions/act_cachehit/samples", headers=auth_headers
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json() == first.json()
    assert [sample["distance_m"] for sample in second.json()["samples"]] == (
        pytest.approx([index * 11.057 for index in range(5)], abs=0.1)
    )
    # The prefix is loaded and gated only once for the two requests.
    assert loader_calls == [5]
    assert gated_calls == [5]


def test_samples_cumulative_recomputes_after_points_appended(
    client, api_db, auth_headers, monkeypatch
):
    """Appending stored points invalidates the cached cumulative array."""
    _seed(
        api_db,
        "act_cacheappend",
        started=datetime(2024, 1, 1, tzinfo=UTC),
        duration_s=40,
        moving_s=40,
        distance_m=44.0,
    )
    points = _cum_fixture_points(
        [
            (0, 0.0, 0.0, 4.0),
            (10, 1e-4, 0.0, 4.0),
            (20, 2e-4, 0.0, 4.0),
        ]
    )
    SessionRepo(api_db).add_points("auth-user", "act_cacheappend", points)
    loader_calls, gated_calls = _spy_on_cumulative_helpers(monkeypatch)

    before = _cum_distances(client, "act_cacheappend", auth_headers)
    assert before == pytest.approx([0.0, 11.057, 22.115], abs=0.1)
    assert gated_calls == [3]

    extra = _cum_fixture_points(
        [
            (30, 3e-4, 0.0, 4.0),
            (40, 4e-4, 0.0, 4.0),
        ]
    )
    SessionRepo(api_db).add_points(
        "auth-user", "act_cacheappend", extra, start_seq=len(points)
    )

    after = _cum_distances(client, "act_cacheappend", auth_headers)
    assert after == pytest.approx(
        [index * 11.057 for index in range(5)], abs=0.1
    )
    # The fingerprint changed, so the appended prefix was recomputed.
    assert gated_calls == [3, 5]

    again = _cum_distances(client, "act_cacheappend", auth_headers)
    assert again == after
    # The recomputed array is itself cached: no third gated pass.
    assert gated_calls == [3, 5]
    assert loader_calls == [3, 5]


def test_samples_cache_is_not_served_after_session_deletion(
    client, api_db, auth_headers
):
    """A deleted session 404s even though its cumulative array was cached."""
    _seed(
        api_db,
        "act_cachegone",
        started=datetime(2024, 1, 1, tzinfo=UTC),
        duration_s=20,
        moving_s=20,
        distance_m=22.0,
    )
    _seed_points(api_db, "act_cachegone", count=3)
    primed = client.get(
        f"{PREFIX}/sessions/act_cachegone/samples", headers=auth_headers
    )
    assert primed.status_code == 200

    SessionRepo(api_db).hard_delete("auth-user", "act_cachegone")

    gone = client.get(
        f"{PREFIX}/sessions/act_cachegone/samples", headers=auth_headers
    )
    assert gone.status_code == 404


def test_samples_route_404s_for_missing_and_foreign_sessions(
    client, api_db, auth_headers
):
    UserRepo(api_db).create("u2", user_id="u2")
    SessionRepo(api_db).create(
        "u2",
        kind="walk",
        source="tap",
        started_at=_iso(datetime(2024, 1, 1, tzinfo=UTC)),
        ended_at=_iso(datetime(2024, 1, 1, 0, 5, tzinfo=UTC)),
        tz_offset_min=0,
        session_id="act_foreign",
    )

    assert (
        client.get(
            f"{PREFIX}/sessions/act_missing/samples", headers=auth_headers
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"{PREFIX}/sessions/act_foreign/samples", headers=auth_headers
        ).status_code
        == 404
    )


def test_export_gpx_is_privacy_safe(client, api_db, auth_headers):
    _seed(
        api_db,
        "act_export",
        started=datetime(2024, 1, 1, tzinfo=UTC),
        duration_s=119,
        moving_s=119,
        distance_m=156.9,
    )
    points = _seed_points(api_db, "act_export", count=120)

    response = client.get(
        f"{PREFIX}/sessions/act_export/export.gpx", headers=auth_headers
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/gpx+xml")
    document = gpxpy.parse(response.text)
    assert document.creator == "Potaeto"
    assert document.name is None
    assert document.description is None
    assert document.author_name is None
    assert document.time is not None

    root = ET.fromstring(response.text)
    metadata = root.find("{http://www.topografix.com/GPX/1/1}metadata")
    assert metadata is not None
    children = {child.tag.rsplit("}", 1)[-1] for child in metadata}
    assert children <= {"time"}
    assert "extensions" not in response.text
    assert "device" not in response.text.lower()

    exported = document.tracks[0].segments[0].points
    assert len(exported) == len(points)
    assert exported[0].latitude == pytest.approx(points[0].lat)
    assert exported[-1].longitude == pytest.approx(points[-1].lon)


def test_export_gpx_clamps_a_legacy_out_of_range_sample(
    client, api_db, auth_headers
):
    """A row written before the ingest bound must not 500 the export."""
    _seed(api_db, "act_legacy", started=datetime(2024, 1, 1, tzinfo=UTC))
    # The largest instant SQLite can store (2**63 - 1 ms): far outside the
    # ingest bound, and fatal for datetime.fromtimestamp without the clamp.
    legacy = SessionRepo(api_db).add_points(
        "auth-user",
        "act_legacy",
        [
            Point(
                t_ms=2**63 - 1,
                lat=0.0,
                lon=0.0,
                ele_m=10.0,
                accuracy_m=4.0,
            )
        ],
    )
    assert legacy == 0

    response = client.get(
        f"{PREFIX}/sessions/act_legacy/export.gpx", headers=auth_headers
    )

    assert response.status_code == 200
    document = gpxpy.parse(response.text)
    assert document.tracks[0].segments[0].points[0].time == datetime(
        2100, 1, 1, tzinfo=UTC
    )


def test_import_creates_a_recorded_session_and_replays_are_idempotent(
    client, api_db, auth_headers, monkeypatch, tmp_path
):
    raw_dir = _raw_dir(monkeypatch, tmp_path)
    data = CLEAN_GPX.read_bytes()
    files = {"file": ("clean.gpx", data, "application/gpx+xml")}

    first = client.post(f"{PREFIX}/import", files=files, headers=auth_headers)
    second = client.post(
        f"{PREFIX}/import",
        files={"file": ("clean.gpx", data, "application/gpx+xml")},
        headers=auth_headers,
    )

    assert first.status_code == 200
    body = first.json()
    assert body["status"] == "recorded"
    assert body["source"] == "import"
    assert body["raw_format"] == "gpx"
    assert body["point_count"] == 120
    assert body["distance_m"] == pytest.approx(156.903, rel=1e-3)
    assert body["raw_sha256"] == hashlib.sha256(data).hexdigest()
    assert second.status_code == 200
    assert second.json()["id"] == body["id"]
    assert second.json()["status"] == "recorded"
    assert _count_sessions(api_db) == 1
    assert (raw_dir / f"{body['raw_sha256']}.gpx").exists()


def test_import_dedupes_an_overlapping_different_file(
    client, api_db, auth_headers, monkeypatch, tmp_path
):
    _raw_dir(monkeypatch, tmp_path)
    data = CLEAN_GPX.read_bytes()
    first = client.post(
        f"{PREFIX}/import",
        files={"file": ("clean.gpx", data, "application/gpx+xml")},
        headers=auth_headers,
    )
    # Same times, a different first coordinate: new bytes, same walk.
    overlapping = data.replace(b'lat="0.000000000"', b'lat="0.000000100"', 1)

    second = client.post(
        f"{PREFIX}/import",
        files={"file": ("copy.gpx", overlapping, "application/gpx+xml")},
        headers=auth_headers,
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["id"] == first.json()["id"]
    assert _count_sessions(api_db) == 1


def test_import_rejects_unsupported_extensions_and_oversized_files(
    client, auth_headers, monkeypatch, tmp_path
):
    _raw_dir(monkeypatch, tmp_path)

    unsupported = client.post(
        f"{PREFIX}/import",
        files={"file": ("track.fit", b"not a gpx", "application/octet-stream")},
        headers=auth_headers,
    )
    oversized = client.post(
        f"{PREFIX}/import",
        files={
            "file": (
                "huge.gpx",
                b"0" * (5 * 1024 * 1024 + 1),
                "application/gpx+xml",
            )
        },
        headers=auth_headers,
    )

    assert unsupported.status_code == 400
    assert oversized.status_code == 413


def test_import_rejects_a_dtd_and_cleans_the_raw_file(
    client, api_db, auth_headers, monkeypatch, tmp_path
):
    raw_dir = _raw_dir(monkeypatch, tmp_path)
    # Well-formed GPX whose only sin is a DTD declaration.
    doctype_gpx = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<!DOCTYPE gpx [<!ENTITY laughs "ha">]>'
        + CLEAN_GPX.read_bytes().split(b"?>", 1)[1]
    )

    response = client.post(
        f"{PREFIX}/import",
        files={"file": ("dtd.gpx", doctype_gpx, "application/gpx+xml")},
        headers=auth_headers,
    )

    assert response.status_code == 400
    assert "DTD" in response.json()["error"]["message"]
    # The stored raw bytes never outlive the failed parse.
    assert list(raw_dir.iterdir()) == []
    assert _count_sessions(api_db) == 0


def test_import_rejects_zero_timed_points_and_cleans_the_raw_file(
    client, api_db, auth_headers, monkeypatch, tmp_path
):
    """A well-formed GPX with no timed track points is a 400, not a session.

    The parse failure path must also unlink the raw bytes it just stored.
    """
    raw_dir = _raw_dir(monkeypatch, tmp_path)
    untimed = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<gpx version="1.1" creator="fixture" '
        b'xmlns="http://www.topografix.com/GPX/1/1"><trk><name>no time</name>'
        b"<trkseg><trkpt lat=\"0.000000000\" lon=\"0.000000000\">"
        b"<ele>10.00</ele></trkpt></trkseg></trk></gpx>"
    )

    response = client.post(
        f"{PREFIX}/import",
        files={"file": ("untimed.gpx", untimed, "application/gpx+xml")},
        headers=auth_headers,
    )

    assert response.status_code == 400
    assert "timed track points" in response.json()["error"]["message"]
    assert list(raw_dir.iterdir()) == []
    assert _count_sessions(api_db) == 0


def test_import_is_rate_limited_per_device(
    client, api_db, auth_headers, monkeypatch, tmp_path
):
    _raw_dir(monkeypatch, tmp_path)
    _set_rate_limits(client, rate_limit_movement_import_per_min=2)
    data = CLEAN_GPX.read_bytes()
    files = {"file": ("clean.gpx", data, "application/gpx+xml")}

    # Identical bytes are a cheap replay, so two honest uploads fit the budget.
    assert client.post(f"{PREFIX}/import", files=files, headers=auth_headers).status_code == 200
    assert client.post(f"{PREFIX}/import", files=files, headers=auth_headers).status_code == 200

    exceeded = client.post(f"{PREFIX}/import", files=files, headers=auth_headers)
    assert exceeded.status_code == 429
    assert exceeded.headers["retry-after"] == "60"
    body = exceeded.json()
    assert body["error"]["code"] == "rate_limited"
    assert body["error"]["message"]
    assert _count_sessions(api_db) == 1


def test_delete_removes_raw_bytes_only_when_nobody_shares_them(
    client, api_db, auth_headers, monkeypatch, tmp_path
):
    raw_dir = _raw_dir(monkeypatch, tmp_path)
    data = CLEAN_GPX.read_bytes()
    first = client.post(
        f"{PREFIX}/import",
        files={"file": ("clean.gpx", data, "application/gpx+xml")},
        headers=auth_headers,
    )
    digest = first.json()["raw_sha256"]
    raw_path = raw_dir / f"{digest}.gpx"
    assert raw_path.exists()

    # A second owner imports identical bytes: same content-addressed file.
    other = _second_headers(api_db)
    second = client.post(
        f"{PREFIX}/import",
        files={"file": ("clean.gpx", data, "application/gpx+xml")},
        headers=other,
    )
    assert second.json()["id"] != first.json()["id"]
    assert raw_path.exists()

    assert (
        client.delete(
            f"{PREFIX}/sessions/{first.json()['id']}", headers=auth_headers
        ).status_code
        == 204
    )
    assert raw_path.exists()
    # A replay stays a 204 and still does not remove the shared file.
    assert (
        client.delete(
            f"{PREFIX}/sessions/{first.json()['id']}", headers=auth_headers
        ).status_code
        == 204
    )
    assert raw_path.exists()

    assert (
        client.delete(
            f"{PREFIX}/sessions/{second.json()['id']}", headers=other
        ).status_code
        == 204
    )
    assert not raw_path.exists()


def _seed_pending_raw_owner(
    db,
    digest: str,
    session_id: str = "act_pending_owner",
    *,
    age_minutes: int = 0,
):
    """Seed a crashed import: a pending row that already holds the raw sha."""
    repo = SessionRepo(db)
    repo.create(
        "auth-user",
        kind="walk",
        source="import",
        started_at="2024-01-01T00:00:00+00:00",
        ended_at="2024-01-01T00:02:00+00:00",
        tz_offset_min=0,
        session_id=session_id,
    )
    created_at = _iso(datetime.now(UTC) - timedelta(minutes=age_minutes))
    with repo.write_transaction():
        repo.conn.execute(
            "UPDATE movement_sessions SET raw_sha256 = ?, raw_format = 'gpx', "
            "created_at = ? WHERE id = ?",
            (digest, created_at, session_id),
        )
    return session_id


def _miss_first_pending_owner(monkeypatch) -> None:
    """Force the import's pre-check to miss a pending owner (race window)."""
    from app.modules.movement import api as movement_api

    real_lookup = movement_api._session_by_raw_sha
    state = {"missed": False}

    def flaky_lookup(db, user_id, value, *, include_pending=False):
        if include_pending and not state["missed"]:
            state["missed"] = True
            return None
        return real_lookup(db, user_id, value, include_pending=include_pending)

    monkeypatch.setattr(movement_api, "_session_by_raw_sha", flaky_lookup)


def _row_exists(db, session_id: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM movement_sessions WHERE id = ?", (session_id,)
    ).fetchone()
    return row is not None


def test_import_replaces_a_crashed_pending_import(
    client, api_db, auth_headers, monkeypatch, tmp_path
):
    _raw_dir(monkeypatch, tmp_path)
    data = CLEAN_GPX.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    pending_id = _seed_pending_raw_owner(api_db, digest, age_minutes=11)

    response = client.post(
        f"{PREFIX}/import",
        files={"file": ("clean.gpx", data, "application/gpx+xml")},
        headers=auth_headers,
    )

    assert response.status_code == 200
    assert response.json()["id"] != pending_id
    assert response.json()["status"] == "recorded"
    assert not _row_exists(api_db, pending_id)
    assert _count_sessions(api_db) == 1


def test_a_fresh_pending_import_makes_import_return_409(
    client, api_db, auth_headers, monkeypatch, tmp_path
):
    _raw_dir(monkeypatch, tmp_path)
    data = CLEAN_GPX.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    pending_id = _seed_pending_raw_owner(api_db, digest)

    response = client.post(
        f"{PREFIX}/import",
        files={"file": ("clean.gpx", data, "application/gpx+xml")},
        headers=auth_headers,
    )

    assert response.status_code == 409
    assert response.json() == {
        "error": {"code": "conflict", "message": "import in progress"}
    }
    assert _row_exists(api_db, pending_id)
    assert _count_sessions(api_db) == 1


def test_import_race_handler_retries_past_a_stale_pending_owner(
    client, api_db, auth_headers, monkeypatch, tmp_path
):
    _raw_dir(monkeypatch, tmp_path)
    data = CLEAN_GPX.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    pending_id = _seed_pending_raw_owner(api_db, digest, age_minutes=11)
    _miss_first_pending_owner(monkeypatch)

    response = client.post(
        f"{PREFIX}/import",
        files={"file": ("clean.gpx", data, "application/gpx+xml")},
        headers=auth_headers,
    )

    assert response.status_code == 200
    assert response.json()["status"] == "recorded"
    assert response.json()["id"] != pending_id
    assert not _row_exists(api_db, pending_id)
    assert _count_sessions(api_db) == 1


def test_import_race_keeps_raw_bytes_when_repairing_the_same_format(
    client, api_db, auth_headers, monkeypatch, tmp_path
):
    raw_dir = _raw_dir(monkeypatch, tmp_path)
    data = CLEAN_GPX.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    pending_id = _seed_pending_raw_owner(api_db, digest, age_minutes=11)
    _miss_first_pending_owner(monkeypatch)

    response = client.post(
        f"{PREFIX}/import",
        files={"file": ("clean.gpx", data, "application/gpx+xml")},
        headers=auth_headers,
    )

    assert response.status_code == 200
    assert response.json()["status"] == "recorded"
    assert response.json()["id"] != pending_id
    raw_path = raw_dir / f"{digest}.gpx"
    # The race winner relies on the bytes this import just stored.
    assert raw_path.exists()
    assert raw_path.read_bytes() == data


def test_import_race_handler_conflicts_with_a_live_pending_owner(
    client, api_db, auth_headers, monkeypatch, tmp_path
):
    _raw_dir(monkeypatch, tmp_path)
    data = CLEAN_GPX.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    pending_id = _seed_pending_raw_owner(api_db, digest)
    _miss_first_pending_owner(monkeypatch)

    response = client.post(
        f"{PREFIX}/import",
        files={"file": ("clean.gpx", data, "application/gpx+xml")},
        headers=auth_headers,
    )

    assert response.status_code == 409
    assert response.json() == {
        "error": {"code": "conflict", "message": "import in progress"}
    }
    assert _row_exists(api_db, pending_id)
    assert _count_sessions(api_db) == 1


def test_delete_survives_a_raw_unlink_failure(
    client, api_db, auth_headers, monkeypatch, tmp_path
):
    _raw_dir(monkeypatch, tmp_path)
    imported = client.post(
        f"{PREFIX}/import",
        files={
            "file": ("clean.gpx", CLEAN_GPX.read_bytes(), "application/gpx+xml")
        },
        headers=auth_headers,
    )
    session_id = imported.json()["id"]
    raw_name = f"{imported.json()['raw_sha256']}.gpx"
    real_unlink = Path.unlink

    def failing_unlink(self, *args, **kwargs):
        if self.name == raw_name:
            raise PermissionError("read-only raw directory")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing_unlink)

    assert (
        client.delete(f"{PREFIX}/sessions/{session_id}", headers=auth_headers).status_code
        == 204
    )
    # The audit row was written before cleanup, so a replay is still a 204.
    assert (
        client.delete(f"{PREFIX}/sessions/{session_id}", headers=auth_headers).status_code
        == 204
    )


def test_import_dedupe_removes_the_losing_import_raw_file(
    client, api_db, auth_headers, monkeypatch, tmp_path
):
    raw_dir = _raw_dir(monkeypatch, tmp_path)
    first = client.post(
        f"{PREFIX}/import",
        files={
            "file": ("clean.gpx", CLEAN_GPX.read_bytes(), "application/gpx+xml")
        },
        headers=auth_headers,
    )
    first_path = raw_dir / f"{first.json()['raw_sha256']}.gpx"
    assert first_path.exists()

    longer = _gpx_bytes(count=200)
    second = client.post(
        f"{PREFIX}/import",
        files={"file": ("longer.gpx", longer, "application/gpx+xml")},
        headers=auth_headers,
    )

    assert second.status_code == 200
    assert second.json()["id"] != first.json()["id"]
    assert second.json()["status"] == "recorded"
    assert _count_sessions(api_db) == 1
    # The superseded import's bytes are gone; the winner's are on disk.
    assert not first_path.exists()
    assert (raw_dir / f"{second.json()['raw_sha256']}.gpx").exists()


def _complete_tap_over_fixture(
    client, api_db, auth_headers, session_id: str
) -> dict:
    """Open, fill, and complete a tap session covering the clean fixture."""
    started = datetime(2024, 1, 1, tzinfo=UTC)
    created = client.post(
        f"{PREFIX}/sessions",
        json={
            "id": session_id,
            "started_at": _iso(started),
            "kind": "walk",
            "source": "tap",
            "tz_offset_min": 0,
        },
        headers=auth_headers,
    )
    assert created.status_code == 201
    points = _seed_points(api_db, session_id, count=120)
    response = client.post(
        f"{PREFIX}/sessions/{session_id}/complete",
        json={
            "ended_at": _iso(started + timedelta(seconds=119)),
            "point_count": len(points),
        },
        headers=auth_headers,
    )
    assert response.status_code == 200
    return response.json()


def test_complete_dedupe_removes_the_losing_import_raw_file(
    client, api_db, auth_headers, monkeypatch, tmp_path
):
    raw_dir = _raw_dir(monkeypatch, tmp_path)
    imported = client.post(
        f"{PREFIX}/import",
        files={
            "file": ("clean.gpx", CLEAN_GPX.read_bytes(), "application/gpx+xml")
        },
        headers=auth_headers,
    )
    assert imported.status_code == 200
    import_id = imported.json()["id"]
    raw_path = raw_dir / f"{imported.json()['raw_sha256']}.gpx"
    assert raw_path.exists()

    # The tap session outranks the import and supersedes it on completion.
    body = _complete_tap_over_fixture(
        client, api_db, auth_headers, "act_tapoverimport"
    )

    assert body["status"] == "recorded"
    assert body["surviving_id"] == "act_tapoverimport"
    assert (
        client.get(f"{PREFIX}/sessions/{import_id}", headers=auth_headers).status_code
        == 404
    )
    # The dead import row no longer owns its bytes, so the file is unlinked.
    assert not raw_path.exists()


def test_complete_dedupe_keeps_raw_bytes_a_sharing_session_owns(
    client, api_db, auth_headers, monkeypatch, tmp_path
):
    raw_dir = _raw_dir(monkeypatch, tmp_path)
    data = CLEAN_GPX.read_bytes()
    imported = client.post(
        f"{PREFIX}/import",
        files={"file": ("clean.gpx", data, "application/gpx+xml")},
        headers=auth_headers,
    )
    digest = imported.json()["raw_sha256"]
    raw_path = raw_dir / f"{digest}.gpx"
    assert raw_path.exists()

    # Another owner importing identical bytes shares the content-addressed file.
    other = _second_headers(api_db)
    second = client.post(
        f"{PREFIX}/import",
        files={"file": ("clean.gpx", data, "application/gpx+xml")},
        headers=other,
    )
    assert second.json()["id"] != imported.json()["id"]
    assert raw_path.exists()

    _complete_tap_over_fixture(
        client, api_db, auth_headers, "act_tapsharedimport"
    )

    assert (
        client.get(
            f"{PREFIX}/sessions/{imported.json()['id']}", headers=auth_headers
        ).status_code
        == 404
    )
    # The surviving owner still references the digest, so the file stays.
    assert raw_path.exists()

    assert (
        client.delete(
            f"{PREFIX}/sessions/{second.json()['id']}", headers=other
        ).status_code
        == 204
    )
    assert not raw_path.exists()

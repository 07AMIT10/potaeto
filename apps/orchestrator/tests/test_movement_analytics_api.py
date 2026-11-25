"""HTTP contract for movement analytics, routes, samples, export, and import.

Every coordinate here is synthetic around the origin: the fixtures and the
generated tracks carry no real place, route, or bounding box.
"""

from __future__ import annotations

import hashlib
import time as time_module
import xml.etree.ElementTree as ET
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import gpxpy
import pytest

from app.auth.pairing import PairingService
from app.db.repositories.movement import SessionRepo
from app.db.repositories.users import UserRepo
from app.movement import analytics
from app.movement.settings import movement_settings
from app.movement.types import Derived, Point

PREFIX = "/v1/movement"
FIXTURES = Path(__file__).parent / "fixtures" / "movement"
CLEAN_GPX = FIXTURES / "clean.gpx"

BERLIN = ZoneInfo("Europe/Berlin")
#: 2024-01-01T00:00:00Z, the clean fixture's first timestamp.
FIXTURE_BASE_MS = 1_704_067_200_000


@pytest.fixture(autouse=True)
def _fresh_movement_settings(monkeypatch):
    """Keep the cached settings out of the way of per-test env overrides."""
    monkeypatch.delenv("POTAETO_MOVEMENT_TZ", raising=False)
    monkeypatch.delenv("POTAETO_MOVEMENT_RAW_DIR", raising=False)
    movement_settings.cache_clear()
    yield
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
) -> None:
    """Insert a session with pinned derived numbers (no pipeline run)."""
    repo = SessionRepo(db)
    repo.create(
        "auth-user",
        kind=kind,
        source="tap",
        started_at=_iso(started),
        ended_at=_iso(started + timedelta(seconds=duration_s)),
        tz_offset_min=tz_offset_min,
        session_id=session_id,
    )
    repo.set_derived(
        "auth-user",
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
    db, session_id: str, count: int = 120, *, start_ms: int = FIXTURE_BASE_MS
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
    SessionRepo(db).add_points("auth-user", session_id, points)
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
    from app.api import movement as movement_api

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

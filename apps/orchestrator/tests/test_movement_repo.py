"""Repository contract for movement sessions, places, and raw children.

Coordinates here are synthetic (10.0, 20.0) so the file carries no real places.
"""

from __future__ import annotations

import pytest

from app.modules.movement.repo import PlaceRepo, SessionRepo
from app.db.repositories.users import UserRepo
from app.modules.movement.types import Derived, Event, Point, Split

STARTED = "2026-11-20T06:00:00+00:00"
ENDED = "2026-11-20T06:30:00+00:00"


@pytest.fixture()
def repo(db):
    UserRepo(db).create("Alex", user_id="u1")
    UserRepo(db).create("Blair", user_id="u2")
    return SessionRepo(db)


@pytest.fixture()
def places(db):
    UserRepo(db).create("Alex", user_id="u1")
    UserRepo(db).create("Blair", user_id="u2")
    return PlaceRepo(db)


def make_session(repo, *, status="pending", kind="walk", source="tap", **kwargs):
    return repo.create(
        "u1",
        kind=kind,
        source=source,
        started_at=kwargs.pop("started_at", STARTED),
        ended_at=kwargs.pop("ended_at", ENDED),
        tz_offset_min=kwargs.pop("tz_offset_min", 330),
        status=status,
        **kwargs,
    )


def sample_points(count: int = 3) -> list[Point]:
    return [
        Point(
            t_ms=1_000 + index,
            lat=10.0 + index * 0.0001,
            lon=20.0,
            ele_m=50.0,
            accuracy_m=4.0,
            speed_mps=1.3,
        )
        for index in range(count)
    ]


def child_count(db, table: str, session_id: str) -> int:
    return int(
        db.execute(
            f"SELECT COUNT(*) FROM {table} WHERE session_id = ?", (session_id,)
        ).fetchone()[0]
    )


def test_create_assigns_id_defaults_and_round_trips(repo):
    session = make_session(repo)

    assert session.id.startswith("act_")
    assert session.user_id == "u1"
    assert session.kind == "walk"
    assert session.source == "tap"
    assert session.status == "pending"
    assert session.started_at == STARTED
    assert session.ended_at == ENDED
    assert session.tz_offset_min == 330
    assert session.duration_s == 0
    assert session.moving_s == 0
    assert session.distance_m == 0.0
    assert session.ascent_m == 0.0
    assert session.descent_m == 0.0
    assert session.avg_speed_mps is None
    assert session.avg_pace_s_km is None
    assert session.steps is None
    assert session.cadence_spm is None
    assert session.avg_hr is None
    assert session.max_hr is None
    assert session.point_count == 0
    assert session.confidence is None
    assert session.place_id is None
    assert session.route_label == ""
    assert session.note == ""
    assert session.pipeline_ver == "1"
    assert session.raw_sha256 is None
    assert session.raw_format is None
    assert session.device_id is None
    assert session.created_at == session.updated_at

    assert repo.get("u1", session.id) == session


def test_create_rejects_unknown_enums(repo):
    with pytest.raises(ValueError):
        make_session(repo, kind="swim")
    with pytest.raises(ValueError):
        make_session(repo, source="email")
    with pytest.raises(ValueError):
        make_session(repo, status="confirmed")


def test_create_with_client_id_is_idempotent(repo):
    session = repo.create(
        "u1",
        session_id="act_client",
        kind="walk",
        source="tap",
        started_at=STARTED,
        ended_at=ENDED,
        tz_offset_min=0,
    )
    again = repo.create(
        "u1",
        session_id="act_client",
        kind="run",
        source="auto",
        started_at=STARTED,
        ended_at=ENDED,
        tz_offset_min=0,
    )
    assert again.id == session.id
    assert again.kind == "walk"
    assert again.source == "tap"

    with pytest.raises(LookupError):
        repo.create(
            "u2",
            session_id="act_client",
            kind="walk",
            source="tap",
            started_at=STARTED,
            ended_at=ENDED,
            tz_offset_min=0,
        )


def test_get_is_user_scoped(repo):
    session = make_session(repo)

    with pytest.raises(LookupError):
        repo.get("u2", session.id)
    with pytest.raises(LookupError):
        repo.get("u1", "act_missing")


def test_add_points_is_idempotent_and_returns_max_seq(repo):
    session = make_session(repo)
    points = sample_points(3)

    assert repo.add_points("u1", session.id, points) == 2
    assert repo.count_points("u1", session.id) == 3
    assert repo.get("u1", session.id).point_count == 3

    # A replayed chunk is ignored, not duplicated.
    assert repo.add_points("u1", session.id, points) == 2
    assert repo.count_points("u1", session.id) == 3

    stored = repo.list_points("u1", session.id)
    assert [point.t_ms for point in stored] == [1_000, 1_001, 1_002]
    assert stored[0].lat == pytest.approx(10.0)
    assert stored[0].lon == pytest.approx(20.0)
    assert stored[0].ele_m == pytest.approx(50.0)
    assert stored[0].speed_mps == pytest.approx(1.3)


def test_add_points_continues_from_start_seq(repo):
    session = make_session(repo)

    assert repo.add_points("u1", session.id, sample_points(2), start_seq=0) == 1
    assert repo.add_points("u1", session.id, sample_points(2), start_seq=2) == 3
    assert repo.count_points("u1", session.id) == 4

    with pytest.raises(LookupError):
        repo.add_points("u2", session.id, sample_points(1))


def test_list_points_stride_returns_every_second_point(repo):
    session = make_session(repo)
    repo.add_points("u1", session.id, sample_points(6))

    strided = repo.list_points("u1", session.id, stride=2)
    assert [point.t_ms for point in strided] == [1_000, 1_002, 1_004]

    with pytest.raises(LookupError):
        repo.list_points("u2", session.id)


def test_set_derived_updates_only_derived_fields(repo):
    session = make_session(repo)
    repo.update("u1", session.id, note="keep me", route_label="morning loop")
    before = repo.get("u1", session.id)

    derived = Derived(
        duration_s=1_800,
        moving_s=1_500,
        distance_m=2_100.5,
        ascent_m=12.0,
        descent_m=9.0,
        avg_speed_mps=1.4,
        avg_pace_s_km=714.0,
        steps=2_600,
        cadence_spm=104.0,
        avg_hr=None,
        max_hr=None,
        point_count=42,
        confidence=0.97,
        pipeline_ver="1",
    )
    after = repo.set_derived("u1", session.id, derived)

    assert after.duration_s == 1_800
    assert after.moving_s == 1_500
    assert after.distance_m == pytest.approx(2_100.5)
    assert after.ascent_m == pytest.approx(12.0)
    assert after.descent_m == pytest.approx(9.0)
    assert after.avg_speed_mps == pytest.approx(1.4)
    assert after.avg_pace_s_km == pytest.approx(714.0)
    assert after.steps == 2_600
    assert after.cadence_spm == pytest.approx(104.0)
    assert after.point_count == 42
    assert after.confidence == pytest.approx(0.97)
    assert after.pipeline_ver == "1"

    assert after.kind == before.kind
    assert after.source == before.source
    assert after.status == before.status
    assert after.started_at == before.started_at
    assert after.note == "keep me"
    assert after.route_label == "morning loop"
    assert after.updated_at >= before.updated_at

    with pytest.raises(LookupError):
        repo.set_derived("u2", session.id, derived)


def test_set_derived_can_change_kind_and_status(repo):
    session = make_session(repo)
    assert session.kind == "walk"
    assert session.status == "pending"

    classified = repo.set_derived(
        "u1",
        session.id,
        Derived(kind="run", status="recorded", distance_m=3_000.0),
    )
    assert classified.kind == "run"
    assert classified.status == "recorded"
    assert classified.distance_m == pytest.approx(3_000.0)

    # None means "leave the stored value alone".
    unchanged = repo.set_derived("u1", session.id, Derived(distance_m=3_100.0))
    assert unchanged.kind == "run"
    assert unchanged.status == "recorded"
    assert unchanged.distance_m == pytest.approx(3_100.0)

    with pytest.raises(ValueError):
        repo.set_derived("u1", session.id, Derived(kind="swim"))
    with pytest.raises(ValueError):
        repo.set_derived("u1", session.id, Derived(status="confirmed"))


def test_create_same_id_twice_in_succession_returns_the_same_row(repo, db):
    first = repo.create(
        "u1",
        session_id="act_race",
        kind="walk",
        source="tap",
        started_at=STARTED,
        ended_at=ENDED,
        tz_offset_min=0,
    )
    second = repo.create(
        "u1",
        session_id="act_race",
        kind="walk",
        source="tap",
        started_at=STARTED,
        ended_at=ENDED,
        tz_offset_min=0,
    )

    assert second == first
    stored = db.execute(
        "SELECT COUNT(*) FROM movement_sessions WHERE id = ?", ("act_race",)
    ).fetchone()[0]
    assert stored == 1


def test_update_clears_place_and_route_label_only_when_asked(repo):
    session = make_session(repo)
    place = PlaceRepo(repo.conn).create("u1", name="Park", lat=10.0, lon=20.0)

    tagged = repo.update("u1", session.id, place_id=place.id, route_label="morning loop")
    assert tagged.place_id == place.id
    assert tagged.route_label == "morning loop"

    kept = repo.update("u1", session.id, note="felt good")
    assert kept.place_id == place.id
    assert kept.route_label == "morning loop"
    assert kept.note == "felt good"

    still_attached = repo.update("u1", session.id, place_id=None)
    assert still_attached.place_id == place.id
    assert still_attached.route_label == "morning loop"

    cleared = repo.update("u1", session.id, place_id="", route_label="")
    assert cleared.place_id is None
    assert cleared.route_label == ""
    assert cleared.note == "felt good"


def test_update_rejects_foreign_place_and_unknown_values(repo):
    session = make_session(repo)
    foreign = PlaceRepo(repo.conn).create("u2", name="Other park", lat=10.0, lon=20.0)

    with pytest.raises(LookupError):
        repo.update("u1", session.id, place_id=foreign.id)
    with pytest.raises(ValueError):
        repo.update("u1", session.id, kind="swim")
    with pytest.raises(ValueError):
        repo.update("u1", session.id, status="confirmed")
    with pytest.raises(LookupError):
        repo.update("u2", session.id, note="stolen")


def test_hard_delete_removes_children_and_is_idempotent(repo, db):
    session = make_session(repo)
    repo.add_points("u1", session.id, sample_points(3))
    repo.add_event("u1", session.id, Event(t_ms=1_500, kind="gps_gap"))
    repo.replace_laps(
        "u1",
        session.id,
        [
            Split(idx=0, start_ms=1_000, end_ms=601_000, distance_m=1_000.0, duration_s=600),
            Split(idx=1, start_ms=601_000, end_ms=901_000, distance_m=400.0, duration_s=300),
        ],
    )

    repo.hard_delete("u1", session.id)

    with pytest.raises(LookupError):
        repo.get("u1", session.id)
    assert child_count(db, "movement_samples", session.id) == 0
    assert child_count(db, "movement_events", session.id) == 0
    assert child_count(db, "movement_laps", session.id) == 0

    repo.hard_delete("u1", session.id)  # second call is a no-op


def test_hard_delete_does_not_cross_users(repo, db):
    session = make_session(repo)
    repo.add_points("u1", session.id, sample_points(1))

    repo.hard_delete("u2", session.id)

    assert repo.get("u1", session.id).id == session.id
    assert child_count(db, "movement_samples", session.id) == 1


def test_events_and_laps_round_trip(repo):
    session = make_session(repo)

    repo.add_event("u1", session.id, Event(t_ms=1_000, kind="start"))
    repo.add_event(
        "u1",
        session.id,
        Event(t_ms=1_500, kind="gps_gap", payload={"reason": "reboot"}),
    )
    events = repo.list_events("u1", session.id)
    assert [event.t_ms for event in events] == [1_000, 1_500]
    assert events[0].kind == "start"
    assert events[0].payload == {}
    assert events[1].payload == {"reason": "reboot"}

    repo.replace_laps(
        "u1",
        session.id,
        [
            Split(idx=0, start_ms=1_000, end_ms=601_000, distance_m=1_000.0, duration_s=600),
            Split(
                idx=1,
                start_ms=601_000,
                end_ms=901_000,
                distance_m=400.0,
                duration_s=300,
                avg_hr=None,
                ascent_m=3.0,
            ),
        ],
    )
    laps = repo.list_laps("u1", session.id)
    assert [lap.idx for lap in laps] == [0, 1]
    assert laps[1].distance_m == pytest.approx(400.0)
    assert laps[1].ascent_m == pytest.approx(3.0)

    # Replacing is a rebuild, not an append.
    repo.replace_laps(
        "u1",
        session.id,
        [Split(idx=0, start_ms=1_000, end_ms=301_000, distance_m=500.0, duration_s=300)],
    )
    assert [lap.idx for lap in repo.list_laps("u1", session.id)] == [0]

    with pytest.raises(LookupError):
        repo.list_events("u2", session.id)
    with pytest.raises(LookupError):
        repo.list_laps("u2", session.id)
    with pytest.raises(LookupError):
        repo.add_event("u2", session.id, Event(t_ms=1_000, kind="start"))
    with pytest.raises(LookupError):
        repo.replace_laps("u2", session.id, [])


def test_default_list_shows_only_recorded(repo):
    pending = make_session(repo)
    recorded = make_session(repo, status="recorded")
    candidate = make_session(repo, status="candidate")
    dismissed = make_session(repo, status="dismissed")

    assert pending.status == "pending"
    assert [row.id for row in repo.list("u1")] == [recorded.id]
    assert [row.id for row in repo.list("u1", status="candidate")] == [candidate.id]
    assert [row.id for row in repo.list("u1", status="dismissed")] == [dismissed.id]
    assert {row.id for row in repo.list("u1", status="all")} == {
        pending.id,
        recorded.id,
        candidate.id,
        dismissed.id,
    }


def test_dismissed_session_can_be_restored(repo):
    session = make_session(repo, status="recorded")

    dismissed = repo.update("u1", session.id, status="dismissed")
    assert dismissed.status == "dismissed"
    assert repo.list("u1") == []

    restored = repo.update("u1", session.id, status="recorded")
    assert restored.status == "recorded"
    assert [row.id for row in repo.list("u1")] == [session.id]


def test_list_filters_by_kind_place_query_and_dates(repo):
    place = PlaceRepo(repo.conn).create("u1", name="Lake", lat=10.0, lon=20.0)
    lake_walk = make_session(
        repo, status="recorded", started_at="2026-11-20T06:00:00+00:00"
    )
    repo.update("u1", lake_walk.id, place_id=place.id, route_label="lake loop", note="sunrise")
    run = make_session(
        repo,
        status="recorded",
        kind="run",
        started_at="2026-11-21T06:00:00+00:00",
        ended_at="2026-11-21T06:30:00+00:00",
    )
    make_session(
        repo, status="recorded", started_at="2026-10-01T06:00:00+00:00"
    )

    assert [row.id for row in repo.list("u1", kind="run")] == [run.id]
    assert [row.id for row in repo.list("u1", place_id=place.id)] == [lake_walk.id]
    assert [row.id for row in repo.list("u1", q="LAKE")] == [lake_walk.id]
    assert [row.id for row in repo.list("u1", q="sunrise")] == [lake_walk.id]
    assert [row.id for row in repo.list("u1", from_date="2026-11-21")] == [run.id]
    assert [
        row.id
        for row in repo.list("u1", from_date="2026-11-20", to_date="2026-11-20")
    ] == [lake_walk.id]
    assert repo.list("u1", limit=0)  # clamped to at least one row
    with pytest.raises(ValueError):
        repo.list("u1", to_date="not-a-date")


def test_place_create_list_and_update(places):
    home = places.create("u1", name="  Home  ", lat=10.0, lon=20.0, radius_m=120, kind="home")
    park = places.create("u1", name="Park", lat=10.01, lon=20.0)

    assert home.id.startswith("plc_")
    assert home.user_id == "u1"
    assert home.name == "Home"
    assert home.lat == pytest.approx(10.0)
    assert home.lon == pytest.approx(20.0)
    assert home.radius_m == 120
    assert home.kind == "home"
    assert home.created_at == home.updated_at

    assert park.radius_m == 150
    assert park.kind == "place"
    assert [place.name for place in places.list("u1")] == ["Home", "Park"]
    assert places.list("u2") == []

    updated = places.update("u1", park.id, name="Big park", radius_m=300, kind="park")
    assert updated.name == "Big park"
    assert updated.radius_m == 300
    assert updated.kind == "park"
    assert updated.lat == pytest.approx(10.01)
    assert updated.updated_at >= park.updated_at

    with pytest.raises(LookupError):
        places.update("u2", park.id, name="Stolen")
    with pytest.raises(LookupError):
        places.get("u2", park.id)
    with pytest.raises(ValueError):
        places.create("u1", name="  ", lat=10.0, lon=20.0)
    with pytest.raises(ValueError):
        places.create("u1", name="Nowhere", lat=10.0, lon=20.0, kind="pub")
    with pytest.raises(ValueError):
        places.create("u1", name="Nowhere", lat=10.0, lon=20.0, radius_m=0)


def test_place_delete_is_hard_idempotent_and_nulls_sessions(places):
    repo = SessionRepo(places.conn)
    place = places.create("u1", name="Park", lat=10.0, lon=20.0)
    session = make_session(repo)
    repo.update("u1", session.id, place_id=place.id)

    places.delete("u1", place.id)

    with pytest.raises(LookupError):
        places.get("u1", place.id)
    assert repo.get("u1", session.id).place_id is None

    places.delete("u1", place.id)  # second call is a no-op


def test_place_delete_does_not_cross_users(places):
    place = places.create("u1", name="Park", lat=10.0, lon=20.0)

    places.delete("u2", place.id)

    assert places.get("u1", place.id).id == place.id


def test_place_nearest_picks_nearest_inside_radius(places):
    near = places.create("u1", name="Near", lat=10.0, lon=20.0, radius_m=150)
    places.create("u1", name="Far", lat=10.002, lon=20.0, radius_m=500)

    # ~55 m from `near`, ~167 m from `far`: both within radius, `near` wins.
    assert places.nearest("u1", 10.0005, 20.0).id == near.id
    # Both centres are inside their own radius but the point is outside both.
    assert places.nearest("u1", 10.01, 20.0) is None
    # Another user never sees these places.
    assert places.nearest("u2", 10.0, 20.0) is None


def test_place_nearest_tie_breaks_on_smaller_radius(places):
    wide = places.create("u1", name="Wide", lat=10.0, lon=20.0, radius_m=300)
    tight = places.create("u1", name="Tight", lat=10.0, lon=20.0, radius_m=100)

    assert places.nearest("u1", 10.0, 20.0).id == tight.id
    assert wide.id != tight.id

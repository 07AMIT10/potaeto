"""HTTP contract for `/v1/movement`.

Every coordinate here is synthetic: the tracks start at the origin and run
north, so the file carries no real place, route, or bounding box.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from geographiclib.geodesic import Geodesic

from app.auth.pairing import PairingService
from app.db.repositories.audit import AuditRepo
from app.db.repositories.movement import PlaceRepo, SessionRepo
from app.db.repositories.users import UserRepo

BASE = datetime(2026, 1, 5, 8, 0, tzinfo=UTC)
BASE_MS = int(BASE.timestamp() * 1000)
WGS84 = Geodesic.WGS84

PREFIX = "/v1/movement"


def _second_headers(db, user_id: str = "u2") -> dict[str, str]:
    UserRepo(db).create(user_id, user_id=user_id)
    service = PairingService(db)
    token = service.exchange(service.create_code(user_id), f"{user_id}-device").token
    return {"Authorization": f"Bearer {token}"}


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds")


def _track(
    seconds: int,
    *,
    speed_mps: float = 1.4,
    start: datetime = BASE,
    start_lat: float = 0.0,
) -> list[dict[str, object]]:
    """Build a northward 1 Hz synthetic track with ``seconds + 1`` fixes."""
    start_ms = int(start.timestamp() * 1000)
    points: list[dict[str, object]] = []
    for index in range(seconds + 1):
        position = WGS84.Direct(start_lat, 0.0, 0.0, index * speed_mps)
        points.append(
            {
                "t_ms": start_ms + index * 1000,
                "lat": position["lat2"],
                "lon": position["lon2"],
                "ele_m": 10.0,
                "accuracy_m": 4.0,
            }
        )
    return points


def _create(client, headers, **overrides):
    payload: dict[str, object] = {
        "started_at": _iso(BASE),
        "kind": "walk",
        "source": "tap",
        "tz_offset_min": 0,
    }
    payload.update(overrides)
    return client.post(f"{PREFIX}/sessions", json=payload, headers=headers)


def _upload(client, headers, session_id: str, points, *, from_seq: int = 0):
    return client.post(
        f"{PREFIX}/sessions/{session_id}/points",
        json={"from_seq": from_seq, "points": points},
        headers=headers,
    )


def _upload_events(client, headers, session_id: str, events):
    return client.post(
        f"{PREFIX}/sessions/{session_id}/events",
        json={"events": events},
        headers=headers,
    )


def _complete(client, headers, session_id: str, ended_at: datetime, point_count: int):
    return client.post(
        f"{PREFIX}/sessions/{session_id}/complete",
        json={"ended_at": _iso(ended_at), "point_count": point_count},
        headers=headers,
    )


def _set_rate_limits(client, **overrides) -> None:
    """Point the test app's settings at tighter movement budgets."""
    from dataclasses import replace

    client.app.state.settings = replace(client.app.state.settings, **overrides)


def _seed(db, session_id: str, *, started: datetime, kind="walk", status="recorded"):
    SessionRepo(db).create(
        "auth-user",
        kind=kind,
        source="tap",
        started_at=_iso(started),
        ended_at=_iso(started + timedelta(minutes=30)),
        tz_offset_min=0,
        status=status,
        session_id=session_id,
    )


def test_requires_device_auth(client):
    assert client.get(f"{PREFIX}/sessions").status_code == 401
    assert (
        client.post(
            f"{PREFIX}/sessions",
            json={
                "started_at": _iso(BASE),
                "kind": "walk",
                "source": "tap",
                "tz_offset_min": 0,
            },
        ).status_code
        == 401
    )
    assert client.get(f"{PREFIX}/sessions/act_x").status_code == 401
    assert client.patch(f"{PREFIX}/sessions/act_x", json={"note": "x"}).status_code == 401
    assert client.delete(f"{PREFIX}/sessions/act_x").status_code == 401
    assert (
        client.post(
            f"{PREFIX}/sessions/act_x/points",
            json={"from_seq": 0, "points": []},
        ).status_code
        == 401
    )
    assert (
        client.post(
            f"{PREFIX}/sessions/act_x/events", json={"events": []}
        ).status_code
        == 401
    )
    assert (
        client.post(
            f"{PREFIX}/sessions/act_x/complete",
            json={"ended_at": _iso(BASE), "point_count": 0},
        ).status_code
        == 401
    )
    assert client.post(f"{PREFIX}/sessions/act_x/recompute").status_code == 401


def test_create_requires_fields_and_defaults_ended_at(client, auth_headers):
    created = _create(client, auth_headers, id="act_create1")
    assert created.status_code == 201
    assert created.json() == {"id": "act_create1", "acked_seq": -1}

    detail = client.get(f"{PREFIX}/sessions/act_create1", headers=auth_headers)
    assert detail.status_code == 200
    body = detail.json()
    assert body["status"] == "pending"
    assert body["ended_at"] == body["started_at"] == _iso(BASE)
    assert body["point_count"] == 0
    assert body["duration_s"] == 0
    assert body["distance_m"] == 0

    generated = _create(client, auth_headers)
    assert generated.status_code == 201
    assert generated.json()["id"].startswith("act_")
    assert generated.json()["id"] != "act_create1"

    complete_payload: dict[str, object] = {
        "started_at": _iso(BASE),
        "kind": "walk",
        "source": "tap",
        "tz_offset_min": 0,
    }
    for field in ("started_at", "kind", "source", "tz_offset_min"):
        payload = dict(complete_payload)
        payload.pop(field)
        assert (
            client.post(f"{PREFIX}/sessions", json=payload, headers=auth_headers).status_code
            == 422
        )
    assert _create(client, auth_headers, kind="swim").status_code == 422
    assert _create(client, auth_headers, source="watch").status_code == 422
    assert _create(client, auth_headers, id="session-1").status_code == 422


def test_create_is_idempotent_and_pending_is_hidden(client, auth_headers):
    session_id = "act_idem1"
    first = _create(client, auth_headers, id=session_id)
    assert first.status_code == 201
    assert first.json() == {"id": session_id, "acked_seq": -1}

    points = _track(2)
    assert _upload(client, auth_headers, session_id, points).status_code == 200

    replay = _create(client, auth_headers, id=session_id)
    assert replay.status_code == 201
    assert replay.json() == {"id": session_id, "acked_seq": 2}

    default = client.get(f"{PREFIX}/sessions", headers=auth_headers).json()
    assert default == {"sessions": [], "count": 0}

    pending = client.get(
        f"{PREFIX}/sessions?status=pending", headers=auth_headers
    ).json()
    assert [session["id"] for session in pending["sessions"]] == [session_id]
    assert pending["count"] == 1


def test_point_upload_is_idempotent(client, auth_headers):

    session_id = "act_points1"
    _create(client, auth_headers, id=session_id)
    points = _track(2)

    first = _upload(client, auth_headers, session_id, points)
    assert first.status_code == 200
    assert first.json() == {"acked_through": 2, "received": 3}

    replay = _upload(client, auth_headers, session_id, points)
    assert replay.status_code == 200
    assert replay.json() == {"acked_through": 2, "received": 3}

    detail = client.get(f"{PREFIX}/sessions/{session_id}", headers=auth_headers).json()
    assert detail["point_count"] == 3


def test_point_upload_rejects_an_out_of_range_t_ms(client, auth_headers):
    session_id = "act_tmsbound"
    _create(client, auth_headers, id=session_id)
    points = _track(2)

    far_future = [dict(point) for point in points]
    far_future[0]["t_ms"] = 10**20
    assert _upload(client, auth_headers, session_id, far_future).status_code == 422

    before_epoch = [dict(point) for point in points]
    before_epoch[0]["t_ms"] = -1
    assert _upload(client, auth_headers, session_id, before_epoch).status_code == 422

    # The epoch-through-2100 range itself is accepted.
    boundary = [dict(point) for point in points]
    boundary[0]["t_ms"] = 4_102_444_800_000
    assert _upload(client, auth_headers, session_id, boundary).status_code == 200


def test_event_upload_is_idempotent(client, auth_headers):
    session_id = "act_events1"
    _create(client, auth_headers, id=session_id)
    events = [
        {"seq": 0, "t_ms": BASE_MS, "kind": "start"},
        {"seq": 1, "t_ms": BASE_MS + 30_000, "kind": "pause"},
        {"seq": 2, "t_ms": BASE_MS + 60_000, "kind": "resume"},
        {"seq": 3, "t_ms": BASE_MS + 90_000, "kind": "stop"},
        {"seq": 4, "t_ms": BASE_MS + 90_000, "kind": "auto_start"},
        {"seq": 5, "t_ms": BASE_MS + 90_000, "kind": "auto_end"},
    ]

    first = _upload_events(client, auth_headers, session_id, events)
    assert first.status_code == 200
    assert first.json() == {"count": 6}

    replay = _upload_events(client, auth_headers, session_id, events)
    assert replay.json() == {"count": 0}

    detail = client.get(f"{PREFIX}/sessions/{session_id}", headers=auth_headers).json()
    assert [event["kind"] for event in detail["events"]] == [
        "start", "pause", "resume", "stop", "auto_start", "auto_end"
    ]

    bad = _upload_events(
        client,
        auth_headers,
        session_id,
        [{"seq": 6, "t_ms": BASE_MS, "kind": "warmup"}],
    )
    assert bad.status_code == 422


def test_event_batch_and_payload_are_capped(client, auth_headers):
    session_id = "act_eventcap"
    _create(client, auth_headers, id=session_id)

    too_many = [
        {"seq": index, "t_ms": BASE_MS, "kind": "start"}
        for index in range(1_001)
    ]
    assert _upload_events(client, auth_headers, session_id, too_many).status_code == 422

    oversized = [
        {
            "seq": 0,
            "t_ms": BASE_MS,
            "kind": "start",
            "payload": {"blob": "x" * 5_000},
        }
    ]
    assert (
        _upload_events(client, auth_headers, session_id, oversized).status_code == 422
    )

    # A batch at the cap with payloads at the cap is accepted.
    at_cap = [
        {
            "seq": index,
            "t_ms": BASE_MS,
            "kind": "start",
            "payload": {"blob": "x" * 4_080},
        }
        for index in range(1_000)
    ]
    assert _upload_events(client, auth_headers, session_id, at_cap).status_code == 200


def test_complete_computes_metrics_and_is_idempotent(client, auth_headers):
    session_id = "act_complete1"
    points = _track(120)
    _create(client, auth_headers, id=session_id)
    _upload(client, auth_headers, session_id, points)

    ended_at = BASE + timedelta(seconds=120)
    first = _complete(client, auth_headers, session_id, ended_at, len(points))
    assert first.status_code == 200
    body = first.json()
    assert body["status"] == "recorded"
    assert body["surviving_id"] is None
    session = body["session"]
    assert session["status"] == "recorded"
    assert session["kind"] == "walk"
    assert session["duration_s"] == 120
    assert session["point_count"] == 121
    assert session["distance_m"] > 150
    assert session["ended_at"] == _iso(ended_at)

    detail = client.get(f"{PREFIX}/sessions/{session_id}", headers=auth_headers).json()
    assert len(detail["laps"]) == 1

    second = _complete(client, auth_headers, session_id, ended_at, len(points))
    assert second.status_code == 200
    assert second.json()["session"]["distance_m"] == session["distance_m"]
    assert second.json()["surviving_id"] is None

    replay_detail = client.get(
        f"{PREFIX}/sessions/{session_id}", headers=auth_headers
    ).json()
    assert replay_detail["laps"] == detail["laps"]


def test_complete_validates_point_count(client, auth_headers):
    session_id = "act_count1"
    _create(client, auth_headers, id=session_id)
    _upload(client, auth_headers, session_id, _track(2))
    response = _complete(
        client, auth_headers, session_id, BASE + timedelta(seconds=2), 99
    )
    assert response.status_code == 400


def test_complete_is_rate_limited_per_device(client, auth_headers):
    _set_rate_limits(client, rate_limit_movement_complete_per_min=2)
    session_id = "act_rlcomplete"
    points = _track(120)
    _create(client, auth_headers, id=session_id)
    _upload(client, auth_headers, session_id, points)

    ended_at = BASE + timedelta(seconds=120)
    # Completion is idempotent, so the honest replay stays inside the budget.
    assert (
        _complete(client, auth_headers, session_id, ended_at, len(points)).status_code
        == 200
    )
    assert (
        _complete(client, auth_headers, session_id, ended_at, len(points)).status_code
        == 200
    )

    exceeded = _complete(client, auth_headers, session_id, ended_at, len(points))
    assert exceeded.status_code == 429
    assert exceeded.headers["retry-after"] == "60"
    body = exceeded.json()
    assert body["error"]["code"] == "rate_limited"
    assert body["error"]["message"]


def test_recompute_is_rate_limited_per_device(client, auth_headers):
    _set_rate_limits(client, rate_limit_movement_recompute_per_min=2)
    session_id = "act_rlrecompute"
    points = _track(120)
    _create(client, auth_headers, id=session_id)
    _upload(client, auth_headers, session_id, points)
    _complete(
        client, auth_headers, session_id, BASE + timedelta(seconds=120), len(points)
    )

    url = f"{PREFIX}/sessions/{session_id}/recompute"
    assert client.post(url, headers=auth_headers).status_code == 200
    assert client.post(url, headers=auth_headers).status_code == 200

    exceeded = client.post(url, headers=auth_headers)
    assert exceeded.status_code == 429
    assert exceeded.headers["retry-after"] == "60"
    assert exceeded.json()["error"]["code"] == "rate_limited"


def test_complete_dedupes_auto_against_tap(client, auth_headers):
    points = _track(600)
    auto_id = "act_auto1"
    _create(
        client,
        auth_headers,
        id=auto_id,
        source="auto",
        ended_at=_iso(BASE + timedelta(seconds=600)),
    )
    _upload(client, auth_headers, auto_id, points)
    auto_done = _complete(
        client, auth_headers, auto_id, BASE + timedelta(seconds=600), len(points)
    )
    assert auto_done.status_code == 200
    assert auto_done.json()["status"] == "recorded"

    tap_id = "act_tap1"
    _create(
        client,
        auth_headers,
        id=tap_id,
        source="tap",
        started_at=_iso(BASE + timedelta(seconds=60)),
        ended_at=_iso(BASE + timedelta(seconds=600)),
    )
    _upload(client, auth_headers, tap_id, points)
    tap_done = _complete(
        client, auth_headers, tap_id, BASE + timedelta(seconds=600), len(points)
    )
    assert tap_done.status_code == 200
    assert tap_done.json()["status"] == "recorded"
    assert tap_done.json()["surviving_id"] == tap_id

    assert (
        client.get(f"{PREFIX}/sessions/{auto_id}", headers=auth_headers).status_code
        == 404
    )
    listing = client.get(f"{PREFIX}/sessions", headers=auth_headers).json()
    assert [session["id"] for session in listing["sessions"]] == [tap_id]


def test_short_automatic_session_is_discarded_without_a_row(client, auth_headers):
    session_id = "act_discard1"
    points = _track(180, speed_mps=1.1)
    _create(
        client,
        auth_headers,
        id=session_id,
        source="auto",
        ended_at=_iso(BASE + timedelta(seconds=180)),
    )
    _upload(client, auth_headers, session_id, points)

    response = _complete(
        client, auth_headers, session_id, BASE + timedelta(seconds=180), len(points)
    )
    assert response.status_code == 200
    assert response.json() == {
        "status": "discarded",
        "session": None,
        "surviving_id": None,
    }
    assert (
        client.get(f"{PREFIX}/sessions/{session_id}", headers=auth_headers).status_code
        == 404
    )
    assert client.get(f"{PREFIX}/sessions", headers=auth_headers).json()["count"] == 0


def test_place_label_requires_two_of_first_three_fixes(client, api_db, auth_headers):
    place = PlaceRepo(api_db).create(
        "auth-user", name="Park", lat=0.0, lon=0.0, radius_m=150
    )

    inside_id = "act_place1"
    _create(client, auth_headers, id=inside_id)
    _upload(client, auth_headers, inside_id, _track(120))
    _complete(
        client, auth_headers, inside_id, BASE + timedelta(seconds=120), 121
    )
    inside = client.get(f"{PREFIX}/sessions/{inside_id}", headers=auth_headers).json()
    assert inside["place_id"] == place.id
    assert inside["place"]["name"] == "Park"
    assert inside["place"]["lat"] == 0.0

    outside_start = BASE + timedelta(hours=2)
    outside_id = "act_place2"
    _create(client, auth_headers, id=outside_id, started_at=_iso(outside_start))
    _upload(
        client,
        auth_headers,
        outside_id,
        _track(120, start=outside_start, start_lat=1.0),
    )
    _complete(
        client,
        auth_headers,
        outside_id,
        outside_start + timedelta(seconds=120),
        121,
    )
    outside = client.get(
        f"{PREFIX}/sessions/{outside_id}", headers=auth_headers
    ).json()
    assert outside["place_id"] is None
    assert outside["place"] is None


def test_gap_event_and_laps_are_persisted(client, auth_headers):
    session_id = "act_gap1"
    points = _track(60) + _track(60, start=BASE + timedelta(seconds=120))
    _create(client, auth_headers, id=session_id)
    _upload(client, auth_headers, session_id, points)

    ended_at = BASE + timedelta(seconds=180)
    first = _complete(client, auth_headers, session_id, ended_at, len(points))
    assert first.status_code == 200
    detail = client.get(f"{PREFIX}/sessions/{session_id}", headers=auth_headers).json()
    gaps = [event for event in detail["events"] if event["kind"] == "gps_gap"]
    assert len(gaps) == 1
    assert gaps[0]["payload"]["reason"] == "gap"
    assert len(detail["laps"]) == 1

    replay = _complete(client, auth_headers, session_id, ended_at, len(points))
    assert replay.status_code == 200
    replay_detail = client.get(
        f"{PREFIX}/sessions/{session_id}", headers=auth_headers
    ).json()
    assert len(
        [event for event in replay_detail["events"] if event["kind"] == "gps_gap"]
    ) == 1
    assert replay_detail["laps"] == detail["laps"]


def test_recompute_preserves_samples_and_derived_values(client, api_db, auth_headers):
    session_id = "act_recompute1"
    points = _track(120)
    _create(client, auth_headers, id=session_id)
    _upload(client, auth_headers, session_id, points)
    _complete(
        client, auth_headers, session_id, BASE + timedelta(seconds=120), len(points)
    )

    before = client.get(f"{PREFIX}/sessions/{session_id}", headers=auth_headers).json()
    samples_before = [
        tuple(row)
        for row in api_db.execute(
            "SELECT * FROM movement_samples WHERE session_id = ? ORDER BY seq",
            (session_id,),
        ).fetchall()
    ]

    response = client.post(
        f"{PREFIX}/sessions/{session_id}/recompute", headers=auth_headers
    )
    assert response.status_code == 200
    after = response.json()
    for field in (
        "kind",
        "status",
        "duration_s",
        "moving_s",
        "distance_m",
        "point_count",
        "confidence",
        "pipeline_ver",
    ):
        assert after[field] == before[field]

    detail = client.get(f"{PREFIX}/sessions/{session_id}", headers=auth_headers).json()
    assert detail["laps"] == before["laps"]
    samples_after = [
        tuple(row)
        for row in api_db.execute(
            "SELECT * FROM movement_samples WHERE session_id = ? ORDER BY seq",
            (session_id,),
        ).fetchall()
    ]
    assert samples_after == samples_before


def test_foreign_session_is_not_found(client, api_db, auth_headers):
    session_id = "act_foreign1"
    _create(client, auth_headers, id=session_id)
    other = _second_headers(api_db)

    assert client.get(f"{PREFIX}/sessions/{session_id}", headers=other).status_code == 404
    assert (
        client.patch(
            f"{PREFIX}/sessions/{session_id}", json={"note": "mine"}, headers=other
        ).status_code
        == 404
    )
    assert client.delete(f"{PREFIX}/sessions/{session_id}", headers=other).status_code == 404
    assert (
        client.post(
            f"{PREFIX}/sessions/{session_id}/points",
            json={"from_seq": 0, "points": []},
            headers=other,
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"{PREFIX}/sessions/{session_id}/complete",
            json={"ended_at": _iso(BASE), "point_count": 0},
            headers=other,
        ).status_code
        == 404
    )
    # The owner still sees it.
    assert (
        client.get(f"{PREFIX}/sessions/{session_id}", headers=auth_headers).status_code
        == 200
    )


def test_list_filters_by_date_kind_and_status(client, api_db, auth_headers):
    day_one = BASE
    day_two = BASE + timedelta(days=1)
    day_three = BASE + timedelta(days=2)
    day_four = BASE + timedelta(days=3)
    _seed(api_db, "act_l1", started=day_one, kind="walk", status="recorded")
    _seed(api_db, "act_l2", started=day_two, kind="run", status="recorded")
    _seed(api_db, "act_l3", started=day_three, kind="walk", status="dismissed")
    _seed(
        api_db,
        "act_l4",
        started=day_three + timedelta(hours=6),
        kind="walk",
        status="candidate",
    )
    _seed(api_db, "act_l5", started=day_four, kind="walk", status="pending")

    default = client.get(f"{PREFIX}/sessions", headers=auth_headers).json()
    assert [session["id"] for session in default["sessions"]] == ["act_l2", "act_l1"]
    assert default["count"] == 2

    walks = client.get(f"{PREFIX}/sessions?kind=walk", headers=auth_headers).json()
    assert [session["id"] for session in walks["sessions"]] == ["act_l1"]

    dated = client.get(
        f"{PREFIX}/sessions",
        params={"from": "2026-01-06", "to": "2026-01-06"},
        headers=auth_headers,
    ).json()
    assert [session["id"] for session in dated["sessions"]] == ["act_l2"]

    dismissed = client.get(
        f"{PREFIX}/sessions?status=dismissed", headers=auth_headers
    ).json()
    assert [session["id"] for session in dismissed["sessions"]] == ["act_l3"]

    candidates = client.get(
        f"{PREFIX}/sessions?status=candidate", headers=auth_headers
    ).json()
    assert [session["id"] for session in candidates["sessions"]] == ["act_l4"]
    everything = client.get(
        f"{PREFIX}/sessions?status=all", headers=auth_headers
    ).json()
    assert everything["count"] == 5
    assert {session["id"] for session in everything["sessions"]} == {
        "act_l1",
        "act_l2",
        "act_l3",
        "act_l4",
        "act_l5",
    }

    assert (
        client.get(
            f"{PREFIX}/sessions", params={"from": "not-a-date"}, headers=auth_headers
        ).status_code
        == 422
    )


def test_list_searches_notes_labels_and_place_names(client, api_db, auth_headers):
    """The archive's ``q`` filter reaches the note, label, and place name."""
    _seed(api_db, "act_q1", started=BASE)
    SessionRepo(api_db).update("auth-user", "act_q1", note="Riverside loop")
    _seed(api_db, "act_q2", started=BASE + timedelta(days=1))
    SessionRepo(api_db).update("auth-user", "act_q2", route_label="Hill start")
    place = PlaceRepo(api_db).create(
        "auth-user", name="Home trail", lat=0.001, lon=0.001
    )
    SessionRepo(api_db).update("auth-user", "act_q2", place_id=place.id)
    # A third session with no note, label, or place never matches anything.
    _seed(api_db, "act_q3", started=BASE + timedelta(days=2))

    def search(term: str) -> list[str]:
        body = client.get(
            f"{PREFIX}/sessions", params={"q": term}, headers=auth_headers
        ).json()
        return [session["id"] for session in body["sessions"]]

    # SQLite LIKE is case-insensitive for ASCII.
    assert search("riverside") == ["act_q1"]
    assert search("hill") == ["act_q2"]
    assert search("home trail") == ["act_q2"]

    # SQL wildcards stay literal, and ids are not searchable text.
    assert search("%") == []
    assert search("act_q") == []


def test_patch_updates_fields_clears_place_and_restores(client, api_db, auth_headers):
    place = PlaceRepo(api_db).create(
        "auth-user", name="Park", lat=0.0, lon=0.0, radius_m=150
    )
    repo = SessionRepo(api_db)
    _seed(api_db, "act_patch1", started=BASE)
    repo.update("auth-user", "act_patch1", place_id=place.id)

    patched = client.patch(
        f"{PREFIX}/sessions/act_patch1",
        json={"note": "morning loop", "kind": "run", "route_label": "the loop"},
        headers=auth_headers,
    )
    assert patched.status_code == 200
    body = patched.json()
    assert body["note"] == "morning loop"
    assert body["kind"] == "run"
    assert body["route_label"] == "the loop"
    assert body["place_id"] == place.id

    unchanged = client.patch(
        f"{PREFIX}/sessions/act_patch1", json={"place_id": None}, headers=auth_headers
    ).json()
    assert unchanged["place_id"] == place.id

    cleared = client.patch(
        f"{PREFIX}/sessions/act_patch1", json={"place_id": ""}, headers=auth_headers
    ).json()
    assert cleared["place_id"] is None

    dismissed = client.patch(
        f"{PREFIX}/sessions/act_patch1",
        json={"status": "dismissed"},
        headers=auth_headers,
    ).json()
    assert dismissed["status"] == "dismissed"
    assert client.get(f"{PREFIX}/sessions", headers=auth_headers).json()["count"] == 0
    assert [
        session["id"]
        for session in client.get(
            f"{PREFIX}/sessions?status=dismissed", headers=auth_headers
        ).json()["sessions"]
    ] == ["act_patch1"]

    restored = client.patch(
        f"{PREFIX}/sessions/act_patch1",
        json={"status": "recorded"},
        headers=auth_headers,
    ).json()
    assert restored["status"] == "recorded"
    assert [
        session["id"]
        for session in client.get(
            f"{PREFIX}/sessions", headers=auth_headers
        ).json()["sessions"]
    ] == ["act_patch1"]

    assert (
        client.patch(
            f"{PREFIX}/sessions/act_patch1", json={"note": ""}, headers=auth_headers
        ).json()["note"]
        == ""
    )
    assert (
        client.patch(
            f"{PREFIX}/sessions/act_patch1", json={"kind": "swim"}, headers=auth_headers
        ).status_code
        == 422
    )
    assert (
        client.patch(
            f"{PREFIX}/sessions/act_patch1",
            json={"status": "pending"},
            headers=auth_headers,
        ).status_code
        == 422
    )


def test_delete_removes_children_and_writes_audit(client, api_db, paired_device):
    headers = {"Authorization": f"Bearer {paired_device.token}"}
    session_id = "act_delete1"
    _create(client, headers, id=session_id)
    _upload(client, headers, session_id, _track(2))

    first = client.delete(f"{PREFIX}/sessions/{session_id}", headers=headers)
    assert first.status_code == 204
    assert client.get(f"{PREFIX}/sessions/{session_id}", headers=headers).status_code == 404
    remaining = api_db.execute(
        "SELECT COUNT(*) FROM movement_samples WHERE session_id = ?", (session_id,)
    ).fetchone()[0]
    assert remaining == 0

    audits = AuditRepo(api_db).list(kind="movement.session.delete", actor="u1")
    assert len(audits) == 1
    assert audits[0].subject == session_id
    assert audits[0].detail_json == {"device_id": paired_device.device_id}
    assert "lat" not in audits[0].detail_json
    assert "lon" not in audits[0].detail_json

    second = client.delete(f"{PREFIX}/sessions/{session_id}", headers=headers)
    assert second.status_code == 204


def test_chunk_and_duration_limits(client, auth_headers):
    session_id = "act_limits1"
    _create(client, auth_headers, id=session_id)
    too_many = _track(1000)
    assert _upload(client, auth_headers, session_id, too_many).status_code == 422

    long_id = "act_limits2"
    long_end = BASE + timedelta(hours=25)
    created = _create(
        client, auth_headers, id=long_id, ended_at=_iso(long_end)
    )
    assert created.status_code == 201
    response = _complete(client, auth_headers, long_id, long_end, 0)
    assert response.status_code == 400


def test_complete_keeps_sessions_beyond_the_old_sample_cap(client, auth_headers):
    """A ~2h47m 1 Hz walk must complete with every sample accounted for."""
    session_id = "act_long1"
    points = _track(10_049)
    _create(
        client,
        auth_headers,
        id=session_id,
        ended_at=_iso(BASE + timedelta(seconds=10_049)),
    )
    for start in range(0, len(points), 1000):
        chunk = points[start : start + 1000]
        uploaded = _upload(
            client, auth_headers, session_id, chunk, from_seq=start
        )
        assert uploaded.status_code == 200

    response = _complete(
        client,
        auth_headers,
        session_id,
        BASE + timedelta(seconds=10_049),
        len(points),
    )
    assert response.status_code == 200
    session = response.json()["session"]
    assert session["point_count"] == 10_050
    assert session["duration_s"] == 10_049
    assert session["distance_m"] > 13_000
    assert len(
        client.get(f"{PREFIX}/sessions/{session_id}", headers=auth_headers).json()[
            "laps"
        ]
    ) >= 13


def test_dedupe_does_not_delete_a_surviving_duplicate(client, api_db, auth_headers):
    """A losing incoming session must not take a surviving duplicate with it."""
    repo = SessionRepo(api_db)

    def seed(session_id, *, started, ended, source, status="recorded"):
        repo.create(
            "auth-user",
            kind="walk",
            source=source,
            started_at=_iso(started),
            ended_at=_iso(ended),
            tz_offset_min=0,
            status=status,
            session_id=session_id,
        )

    # B overlaps A only (and ends before C starts).
    seed(
        "act_dupb",
        started=BASE,
        ended=BASE + timedelta(minutes=5),
        source="auto",
    )
    # C is tap like A but longer, so it outranks A under equal precedence.
    seed(
        "act_dupc",
        started=BASE + timedelta(minutes=10),
        ended=BASE + timedelta(minutes=130),
        source="tap",
    )

    incoming_id = "act_dupa"
    points = _track(3_600)
    _create(
        client,
        auth_headers,
        id=incoming_id,
        ended_at=_iso(BASE + timedelta(seconds=3_600)),
    )
    for start in range(0, len(points), 1000):
        chunk = points[start : start + 1000]
        assert (
            _upload(client, auth_headers, incoming_id, chunk, from_seq=start)
            .status_code
            == 200
        )

    response = _complete(
        client,
        auth_headers,
        incoming_id,
        BASE + timedelta(seconds=3_600),
        len(points),
    )
    assert response.status_code == 200
    assert response.json() == {
        "status": "discarded",
        "session": None,
        "surviving_id": "act_dupc",
    }

    assert (
        client.get(f"{PREFIX}/sessions/{incoming_id}", headers=auth_headers).status_code
        == 404
    )
    assert (
        client.get(f"{PREFIX}/sessions/act_dupb", headers=auth_headers).status_code
        == 200
    )
    surviving = client.get(
        f"{PREFIX}/sessions/act_dupc", headers=auth_headers
    ).json()
    assert surviving["id"] == "act_dupc"

    everything = client.get(
        f"{PREFIX}/sessions?status=all", headers=auth_headers
    ).json()
    assert {session["id"] for session in everything["sessions"]} == {
        "act_dupb",
        "act_dupc",
    }


def test_recomplete_preserves_a_dismissed_status(client, auth_headers):
    session_id = "act_redismiss1"
    points = _track(120)
    _create(client, auth_headers, id=session_id)
    _upload(client, auth_headers, session_id, points)
    ended_at = BASE + timedelta(seconds=120)
    assert (
        _complete(client, auth_headers, session_id, ended_at, len(points)).json()[
            "status"
        ]
        == "recorded"
    )

    dismissed = client.patch(
        f"{PREFIX}/sessions/{session_id}",
        json={"status": "dismissed"},
        headers=auth_headers,
    )
    assert dismissed.status_code == 200
    assert dismissed.json()["status"] == "dismissed"

    again = _complete(client, auth_headers, session_id, ended_at, len(points))
    assert again.status_code == 200
    assert again.json()["status"] == "dismissed"
    assert again.json()["session"]["status"] == "dismissed"
    assert again.json()["session"]["point_count"] == len(points)

    detail = client.get(f"{PREFIX}/sessions/{session_id}", headers=auth_headers).json()
    assert detail["status"] == "dismissed"
    assert len(detail["laps"]) == 1

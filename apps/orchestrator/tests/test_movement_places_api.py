"""HTTP contract for movement places and place labelling.

All places and tracks are synthetic and sit around the origin; no coordinate
here comes from a real location.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.auth.pairing import PairingService
from app.db.repositories.movement import PlaceRepo, SessionRepo
from app.db.repositories.users import UserRepo

PREFIX = "/v1/movement"
BASE = datetime(2026, 1, 5, 8, 0, tzinfo=UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds")


def _second_headers(db, user_id: str = "u2") -> dict[str, str]:
    UserRepo(db).create(user_id, user_id=user_id)
    service = PairingService(db)
    token = service.exchange(service.create_code(user_id), f"{user_id}-device").token
    return {"Authorization": f"Bearer {token}"}


def _create_place(client, headers, **overrides):
    payload: dict[str, object] = {
        "name": "Home circle",
        "lat": 0.001,
        "lon": 0.001,
        "radius_m": 150,
    }
    payload.update(overrides)
    return client.post(f"{PREFIX}/places", json=payload, headers=headers)


def _complete_track(client, headers, session_id: str, positions, *, started: datetime = BASE):
    """Record a tap session whose fixes follow ``positions`` at 1 Hz."""
    started_ms = int(started.timestamp() * 1000)
    create = client.post(
        f"{PREFIX}/sessions",
        json={
            "id": session_id,
            "started_at": _iso(started),
            "kind": "walk",
            "source": "tap",
            "tz_offset_min": 0,
        },
        headers=headers,
    )
    assert create.status_code == 201
    points = [
        {
            "t_ms": started_ms + index * 1000,
            "lat": lat,
            "lon": lon,
            "ele_m": 10.0,
            "accuracy_m": 4.0,
        }
        for index, (lat, lon) in enumerate(positions)
    ]
    upload = client.post(
        f"{PREFIX}/sessions/{session_id}/points",
        json={"from_seq": 0, "points": points},
        headers=headers,
    )
    assert upload.status_code == 200
    return client.post(
        f"{PREFIX}/sessions/{session_id}/complete",
        json={
            "ended_at": _iso(started + timedelta(seconds=len(points) - 1)),
            "point_count": len(points),
        },
        headers=headers,
    )


def _north_run(lat: float, lon: float, count: int = 60):
    """``count`` synthetic northward fixes, ~1.1 m apart at 1 Hz."""
    return [(lat + index * 1e-5, lon) for index in range(count)]


def test_places_require_device_auth(client):
    assert client.get(f"{PREFIX}/places").status_code == 401
    assert client.post(f"{PREFIX}/places", json={}).status_code == 401


def test_places_crud_is_user_scoped(client, api_db, auth_headers):
    created = _create_place(client, auth_headers)
    assert created.status_code == 201
    place = created.json()
    assert place["name"] == "Home circle"
    assert place["radius_m"] == 150
    assert place["kind"] == "place"
    assert place["id"].startswith("plc_")

    listed = client.get(f"{PREFIX}/places", headers=auth_headers)
    assert listed.status_code == 200
    assert [row["id"] for row in listed.json()["places"]] == [place["id"]]

    patched = client.patch(
        f"{PREFIX}/places/{place['id']}",
        json={"name": "Park gate", "radius_m": 250, "kind": "park"},
        headers=auth_headers,
    )
    assert patched.status_code == 200
    assert patched.json()["name"] == "Park gate"
    assert patched.json()["radius_m"] == 250
    assert patched.json()["kind"] == "park"

    other = _second_headers(api_db)
    assert client.get(f"{PREFIX}/places", headers=other).json()["places"] == []
    assert (
        client.patch(
            f"{PREFIX}/places/{place['id']}",
            json={"name": "Hijacked"},
            headers=other,
        ).status_code
        == 404
    )
    # A foreign delete is a replay-safe 204 that deletes nothing: a foreign id
    # is indistinguishable from a missing one, and the owner's place survives.
    assert (
        client.delete(f"{PREFIX}/places/{place['id']}", headers=other).status_code
        == 204
    )
    assert len(client.get(f"{PREFIX}/places", headers=auth_headers).json()["places"]) == 1
    assert client.get(f"{PREFIX}/places", headers=other).json()["places"] == []


def test_deleting_a_place_hard_deletes_it_and_clears_linked_sessions(
    client, api_db, auth_headers
):
    place = _create_place(client, auth_headers).json()
    SessionRepo(api_db).create(
        "auth-user",
        kind="walk",
        source="tap",
        started_at=_iso(BASE),
        ended_at=_iso(BASE + timedelta(minutes=30)),
        tz_offset_min=0,
        session_id="act_linked",
    )
    SessionRepo(api_db).update("auth-user", "act_linked", place_id=place["id"])
    assert SessionRepo(api_db).get("auth-user", "act_linked").place_id == place["id"]

    deleted = client.delete(f"{PREFIX}/places/{place['id']}", headers=auth_headers)
    repeated = client.delete(f"{PREFIX}/places/{place['id']}", headers=auth_headers)

    assert deleted.status_code == 204
    assert repeated.status_code == 204
    assert client.get(f"{PREFIX}/places", headers=auth_headers).json()["places"] == []
    assert PlaceRepo(api_db).list("auth-user") == []
    assert SessionRepo(api_db).get("auth-user", "act_linked").place_id is None


def test_two_of_three_opening_fixes_inside_a_place_labels_the_session(
    client, api_db, auth_headers
):
    place = _create_place(client, auth_headers).json()
    inside = (0.001, 0.001)
    far = (0.02, 0.02)
    positions = [inside, far, inside, *_north_run(0.001, 0.001)]

    labelled = _complete_track(client, auth_headers, "act_labelled", positions)
    elsewhere = _complete_track(
        client,
        auth_headers,
        "act_elsewhere",
        [(0.05, 0.05), *_north_run(0.05, 0.05)],
        started=BASE + timedelta(hours=3),
    )

    assert labelled.status_code == 200
    assert labelled.json()["session"]["place_id"] == place["id"]
    assert elsewhere.status_code == 200
    assert elsewhere.json()["session"]["place_id"] is None


def test_overlapping_places_resolve_to_the_nearest_centre(
    client, auth_headers
):
    first = _create_place(
        client, auth_headers, name="Near", lat=0.001, lon=0.001, radius_m=300
    ).json()
    second = _create_place(
        client, auth_headers, name="Nearer", lat=0.00105, lon=0.00105, radius_m=300
    ).json()
    target = (0.00104, 0.00104)

    completed = _complete_track(
        client,
        auth_headers,
        "act_nearest",
        [target, target, target, *_north_run(*target)],
    )

    assert completed.status_code == 200
    place_id = completed.json()["session"]["place_id"]
    assert place_id == second["id"]
    assert place_id != first["id"]


def test_a_tie_between_overlapping_places_prefers_the_smaller_radius(
    client, auth_headers
):
    _create_place(
        client, auth_headers, name="Wide", lat=0.001, lon=0.001, radius_m=400
    )
    narrow = _create_place(
        client, auth_headers, name="Narrow", lat=0.001, lon=0.001, radius_m=100
    ).json()
    target = (0.001, 0.001)

    completed = _complete_track(
        client,
        auth_headers,
        "act_smaller",
        [target, target, target, *_north_run(*target)],
    )

    assert completed.status_code == 200
    assert completed.json()["session"]["place_id"] == narrow["id"]


def test_patch_missing_place_is_404_and_delete_stays_replay_safe(
    client, auth_headers
):
    missing = "plc_doesnotexist"
    assert (
        client.patch(
            f"{PREFIX}/places/{missing}", json={"name": "x"}, headers=auth_headers
        ).status_code
        == 404
    )
    # A delete of a missing (or foreign) place is a 204, like a session delete.
    assert (
        client.delete(f"{PREFIX}/places/{missing}", headers=auth_headers).status_code
        == 204
    )

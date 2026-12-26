"""Planned-route migration, repository, and HTTP contracts.

All coordinates are synthetic and no route is sent to a live provider.
"""

from __future__ import annotations

import logging

import httpx
import pytest

from app.modules.movement import api as movement_api
from app.auth.pairing import PairingService
from app.db.connection import run_migrations
from app.modules.movement import repo as movement
from app.db.repositories.users import UserRepo
from app.modules.movement.settings import movement_settings
from app.security.ratelimit import RateLimiter

PREFIX = "/v1/movement"
ROUTER_URL = "https://routing.openstreetmap.de/routed-foot"
WAYPOINTS = [
    {"lat": 10.0, "lon": 20.0},
    {"lat": 10.001, "lon": 20.001},
    {"lat": 10.002, "lon": 20.002},
]
GEOMETRY = {
    "type": "LineString",
    "coordinates": [[20.0, 10.0], [20.001, 10.001], [20.002, 10.002]],
}
STEPS = [
    {
        "index": 0,
        "distanceM": 111.2,
        "durationS": 80.5,
        "name": "Test path",
        "type": "depart",
        "modifier": None,
        "location": [20.0, 10.0],
    }
]
OSRM_RESPONSE = {
    "code": "Ok",
    "routes": [
        {
            "distance": 250.5,
            "duration": 180.4,
            "geometry": GEOMETRY,
            "legs": [
                {
                    "steps": [
                        {
                            "distance": 111.2,
                            "duration": 80.5,
                            "name": "Test path",
                            "maneuver": {
                                "type": "depart",
                                "modifier": None,
                                "location": [20.0, 10.0],
                            },
                        },
                        {
                            "distance": 139.3,
                            "duration": 99.9,
                            "name": "Park gate",
                            "maneuver": {
                                "type": "turn",
                                "modifier": "left",
                                "location": [20.001, 10.001],
                            },
                        },
                    ]
                }
            ],
        }
    ],
    "waypoints": [
        {"location": [20.0001, 10.0001]},
        {"location": [20.0011, 10.0011]},
        {"location": [20.0021, 10.0021]},
    ],
}


def test_planned_routes_migration_applies_once_and_creates_the_user_index(db):
    tables = {
        row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert "movement_planned_routes" in tables

    columns = {
        row["name"]: row for row in db.execute("PRAGMA table_info(movement_planned_routes)")
    }
    assert set(columns) == {
        "id",
        "user_id",
        "name",
        "profile",
        "waypoints_json",
        "geometry_json",
        "steps_json",
        "distance_m",
        "duration_s",
        "created_at",
        "updated_at",
    }
    assert columns["profile"]["dflt_value"] == "'foot'"
    assert columns["steps_json"]["dflt_value"] == "'[]'"

    index_names = {
        row["name"] for row in db.execute("PRAGMA index_list(movement_planned_routes)")
    }
    index_sql = {
        row[0]: row[1]
        for row in db.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type = 'index' AND tbl_name = 'movement_planned_routes'"
        )
        if row[0] in index_names and row[1]
    }
    assert any(
        "user_id" in sql and "created_at DESC" in sql
        for sql in index_sql.values()
    )

    run_migrations(db)
    assert db.execute("SELECT COUNT(*) FROM schema_version WHERE version = 19").fetchone()[0] == 1


@pytest.fixture()
def route_users(db):
    UserRepo(db).create("Alex", user_id="u1")
    UserRepo(db).create("Blair", user_id="u2")


def make_route(repo, user_id: str = "u1", **overrides):
    payload: dict[str, object] = {
        "name": "Park loop",
        "profile": "foot",
        "waypoints": WAYPOINTS,
        "geometry": GEOMETRY,
        "steps": STEPS,
        "distance_m": 250.5,
        "duration_s": 180,
    }
    payload.update(overrides)
    return repo.create(user_id, **payload)


def test_planned_route_repo_round_trips_decoded_json(route_users, db):
    repo = movement.PlannedRouteRepo(db)
    route = make_route(repo)

    assert route.__class__.__name__ == "PlannedRoute"
    assert route.id.startswith("rte_")
    assert route.user_id == "u1"
    assert route.name == "Park loop"
    assert route.profile == "foot"
    assert route.waypoints == WAYPOINTS
    assert route.geometry == GEOMETRY
    assert route.steps == STEPS
    assert route.distance_m == pytest.approx(250.5)
    assert route.duration_s == 180
    assert route.created_at == route.updated_at
    assert repo.get("u1", route.id) == route


def test_planned_route_repo_lists_newest_first_with_a_cap(route_users, db, monkeypatch):
    instants = iter(
        [
            "2026-01-01T00:00:00+00:00",
            "2026-01-02T00:00:00+00:00",
            "2026-01-03T00:00:00+00:00",
            "2026-01-04T00:00:00+00:00",
        ]
    )
    monkeypatch.setattr(movement, "_now", lambda: next(instants))
    repo = movement.PlannedRouteRepo(db)
    oldest = make_route(repo, name="Oldest")
    middle = make_route(repo, name="Middle")
    newest = make_route(repo, name="Newest")
    make_route(repo, user_id="u2", name="Other user")

    assert [route.id for route in repo.list("u1")] == [newest.id, middle.id, oldest.id]
    assert [route.id for route in repo.list("u1", limit=1)] == [newest.id]
    assert repo.list("u2", limit=1)[0].name == "Other user"
    assert len(repo.list("u1", limit=1_000)) == 3


def test_planned_route_repo_get_and_rename_are_user_scoped(route_users, db):
    repo = movement.PlannedRouteRepo(db)
    route = make_route(repo)

    renamed = repo.rename("u1", route.id, "  Riverside loop  ")
    assert renamed.name == "Riverside loop"
    assert renamed.updated_at >= route.updated_at
    assert repo.get("u1", route.id).name == "Riverside loop"

    with pytest.raises(LookupError):
        repo.get("u2", route.id)
    with pytest.raises(LookupError):
        repo.rename("u2", route.id, "Stolen")
    with pytest.raises(LookupError):
        repo.get("u1", "rte_missing")


@pytest.mark.parametrize("name", ["", "   ", "x" * 81])
def test_planned_route_repo_rejects_invalid_names(route_users, db, name):
    repo = movement.PlannedRouteRepo(db)
    with pytest.raises(ValueError):
        make_route(repo, name=name)

    route = make_route(repo)
    with pytest.raises(ValueError):
        repo.rename("u1", route.id, name)


def test_planned_route_repo_delete_is_idempotent_and_user_scoped(route_users, db):
    repo = movement.PlannedRouteRepo(db)
    route = make_route(repo)

    repo.delete("u2", route.id)
    assert repo.get("u1", route.id).id == route.id

    repo.delete("u1", route.id)
    repo.delete("u1", route.id)
    with pytest.raises(LookupError):
        repo.get("u1", route.id)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("profile", "car"),
        ("waypoints", WAYPOINTS[:1]),
        ("waypoints", WAYPOINTS * 9),
        ("waypoints", [{"lat": 91.0, "lon": 20.0}, WAYPOINTS[1]]),
        ("waypoints", [{"lat": 10.0, "lon": 181.0}, WAYPOINTS[1]]),
        ("waypoints", [{"lat": float("nan"), "lon": 20.0}, WAYPOINTS[1]]),
        ("geometry", {"type": "Point", "coordinates": [20.0, 10.0]}),
        ("geometry", {"type": "LineString", "coordinates": [[20.0, 10.0]]}),
        (
            "geometry",
            {"type": "LineString", "coordinates": [[float("inf"), 10.0], [20.0, 10.0]]},
        ),
        (
            "geometry",
            {"type": "LineString", "coordinates": [[181.0, 10.0], [20.0, 10.0]]},
        ),
        ("distance_m", -1.0),
        ("distance_m", float("nan")),
        ("duration_s", -1),
        ("duration_s", 1.5),
        ("duration_s", True),
        ("steps", [{}] * (getattr(movement, "MAX_ROUTE_STEPS", 5_000) + 1)),
    ],
)
def test_planned_route_repo_validates_payloads(route_users, db, field, value):
    repo = movement.PlannedRouteRepo(db)
    with pytest.raises(ValueError):
        make_route(repo, **{field: value})


def test_planned_route_repo_caps_geometry_and_json_payload_size(route_users, db):
    repo = movement.PlannedRouteRepo(db)
    with pytest.raises(ValueError, match="positions"):
        make_route(
            repo,
            geometry={
                "type": "LineString",
                "coordinates": [[20.0, 10.0]]
                * (getattr(movement, "MAX_ROUTE_GEOMETRY_POINTS", 50_000) + 1),
            },
        )

    payload_cap = getattr(movement, "MAX_ROUTE_PAYLOAD_BYTES", 5 * 1024 * 1024)
    with pytest.raises(ValueError, match="payload"):
        make_route(repo, steps=[{"name": "x" * payload_cap}])


def test_router_settings_defaults_and_environment_overrides(monkeypatch):
    names = (
        "POTAETO_MOVEMENT_ROUTER_URL",
        "POTAETO_MOVEMENT_ROUTER_TIMEOUT_S",
        "POTAETO_MOVEMENT_ROUTER_MAX_WAYPOINTS",
    )
    for name in names:
        monkeypatch.delenv(name, raising=False)
    movement_settings.cache_clear()
    try:
        settings = movement_settings()
        assert settings.router_url == "https://routing.openstreetmap.de/routed-foot"
        assert settings.router_timeout_s == 8
        assert settings.router_max_waypoints == 25

        monkeypatch.setenv("POTAETO_MOVEMENT_ROUTER_URL", "https://example.com/router/")
        monkeypatch.setenv("POTAETO_MOVEMENT_ROUTER_TIMEOUT_S", "3.5")
        monkeypatch.setenv("POTAETO_MOVEMENT_ROUTER_MAX_WAYPOINTS", "12")
        movement_settings.cache_clear()
        overridden = movement_settings()
        assert overridden.router_url == "https://example.com/router/"
        assert overridden.router_timeout_s == 3.5
        assert overridden.router_max_waypoints == 12
    finally:
        movement_settings.cache_clear()


def _second_headers(db, user_id: str = "u2") -> dict[str, str]:
    UserRepo(db).create(user_id, user_id=user_id)
    service = PairingService(db)
    token = service.exchange(service.create_code(user_id), f"{user_id}-device").token
    return {"Authorization": f"Bearer {token}"}


def _save_payload(**overrides):
    payload: dict[str, object] = {
        "name": "Park loop",
        "profile": "foot",
        "waypoints": WAYPOINTS,
        "geometry": GEOMETRY,
        "steps": STEPS,
        "distanceM": 250.5,
        "durationS": 180,
    }
    payload.update(overrides)
    return payload


def test_plan_proxies_osrm_with_lon_lat_order_and_no_audit(
    client, api_db, auth_headers, httpx_mock, caplog
):
    caplog.set_level(logging.INFO)
    httpx_mock.add_response(json=OSRM_RESPONSE)
    audit_count = api_db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]

    response = client.post(
        f"{PREFIX}/routes/plan", json={"waypoints": WAYPOINTS}, headers=auth_headers
    )

    assert response.status_code == 200
    body = response.json()
    assert body["geometry"] == GEOMETRY
    assert body["distanceM"] == 250.5
    assert body["durationS"] == 180
    assert body["waypoints"] == [[20.0001, 10.0001], [20.0011, 10.0011], [20.0021, 10.0021]]
    assert body["provider"] == "osrm"
    assert body["steps"] == [
        {
            "index": 0,
            "distanceM": 111.2,
            "durationS": 80.5,
            "name": "Test path",
            "type": "depart",
            "modifier": None,
            "location": [20.0, 10.0],
        },
        {
            "index": 1,
            "distanceM": 139.3,
            "durationS": 99.9,
            "name": "Park gate",
            "type": "turn",
            "modifier": "left",
            "location": [20.001, 10.001],
        },
    ]
    request = httpx_mock.get_requests()[0]
    assert str(request.url) == (
        f"{ROUTER_URL}/route/v1/foot/20.0,10.0;20.001,10.001;20.002,10.002"
        "?overview=full&geometries=geojson&steps=true"
    )
    # The public FOSSGIS router answers 403 to an unidentified client.
    assert request.headers["user-agent"] == "PotaetoMovement/1.0"
    assert request.headers["accept"] == "application/json"
    assert api_db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == audit_count
    assert "20.0,10.0" not in caplog.text


@pytest.mark.parametrize(
    "payload",
    [
        {"waypoints": WAYPOINTS[:1]},
        {"waypoints": [{"lat": 10.0 + index * 0.001, "lon": 20.0} for index in range(26)]},
        {"waypoints": [{"lat": 91.0, "lon": 20.0}, WAYPOINTS[1]]},
        {"waypoints": [{"lat": 10.0, "lon": 181.0}, WAYPOINTS[1]]},
        {"profile": "car", "waypoints": WAYPOINTS},
    ],
)
def test_plan_rejects_invalid_waypoints_and_profiles_before_proxy(
    client, auth_headers, httpx_mock, payload
):
    response = client.post(f"{PREFIX}/routes/plan", json=payload, headers=auth_headers)
    assert response.status_code == 422
    assert httpx_mock.get_requests() == []


def test_plan_rejects_non_finite_coordinates(client, auth_headers, httpx_mock):
    response = client.post(
        f"{PREFIX}/routes/plan",
        content='{"waypoints":[{"lat":NaN,"lon":20.0},{"lat":10.001,"lon":20.001}]}',
        headers={**auth_headers, "Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize("failure", ["status", "timeout", "json", "shape"])
def test_plan_maps_provider_failures_to_502(client, auth_headers, httpx_mock, failure):
    if failure == "status":
        httpx_mock.add_response(status_code=500, json={"code": "Error"})
    elif failure == "timeout":
        httpx_mock.add_exception(httpx.ReadTimeout("timed out"))
    elif failure == "json":
        httpx_mock.add_response(text="not-json")
    else:
        httpx_mock.add_response(json={"code": "Ok", "routes": []})

    response = client.post(
        f"{PREFIX}/routes/plan", json={"waypoints": WAYPOINTS}, headers=auth_headers
    )

    assert response.status_code == 502
    assert response.json()["detail"] == {
        "code": "router_unavailable",
        "message": "routing service unavailable",
    }


def test_plan_is_rate_limited(client, auth_headers, httpx_mock, monkeypatch):
    monkeypatch.setattr(movement_api, "ROUTE_PLAN_RATE_LIMIT", 2, raising=False)
    client.app.state.rate_limiter = RateLimiter(clock=lambda: 0.0)
    httpx_mock.add_response(json=OSRM_RESPONSE)
    httpx_mock.add_response(json=OSRM_RESPONSE)
    payload = {"waypoints": WAYPOINTS}

    assert client.post(f"{PREFIX}/routes/plan", json=payload, headers=auth_headers).status_code == 200
    assert client.post(f"{PREFIX}/routes/plan", json=payload, headers=auth_headers).status_code == 200
    limited = client.post(f"{PREFIX}/routes/plan", json=payload, headers=auth_headers)
    assert limited.status_code == 429
    assert limited.headers["Retry-After"] == "60"
    assert len(httpx_mock.get_requests()) == 2


def test_saved_route_crud_is_camel_case_and_user_scoped(client, api_db, auth_headers):
    created = client.post(f"{PREFIX}/routes", json=_save_payload(), headers=auth_headers)
    assert created.status_code == 201
    route = created.json()
    assert route["id"].startswith("rte_")
    assert route["userId"] == "auth-user"
    assert route["name"] == "Park loop"
    assert route["profile"] == "foot"
    assert route["waypoints"] == WAYPOINTS
    assert route["geometry"] == GEOMETRY
    assert route["steps"] == STEPS
    assert route["distanceM"] == 250.5
    assert route["durationS"] == 180
    assert route["createdAt"] == route["updatedAt"]
    assert "distance_m" not in route
    assert "user_id" not in route

    listed = client.get(f"{PREFIX}/routes", headers=auth_headers)
    assert listed.status_code == 200
    assert listed.json() == {"routes": [route], "count": 1}
    assert client.get(f"{PREFIX}/routes/{route['id']}", headers=auth_headers).json() == route

    renamed = client.patch(
        f"{PREFIX}/routes/{route['id']}",
        json={"name": "Riverside loop"},
        headers=auth_headers,
    )
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Riverside loop"
    assert renamed.json()["updatedAt"] >= route["updatedAt"]

    other = _second_headers(api_db)
    assert client.get(f"{PREFIX}/routes", headers=other).json() == {"routes": [], "count": 0}
    for method in (client.get, client.patch):
        response = method(
            f"{PREFIX}/routes/{route['id']}",
            headers=other,
            **({"json": {"name": "Stolen"}} if method == client.patch else {}),
        )
        assert response.status_code == 404
        assert response.json()["detail"] == "planned route not found"
    assert client.delete(f"{PREFIX}/routes/{route['id']}", headers=other).status_code == 404
    assert client.get(f"{PREFIX}/routes/{route['id']}", headers=auth_headers).status_code == 200

    deleted = client.delete(f"{PREFIX}/routes/{route['id']}", headers=auth_headers)
    repeated = client.delete(f"{PREFIX}/routes/{route['id']}", headers=auth_headers)
    assert deleted.status_code == 204
    assert deleted.content == b""
    assert repeated.status_code == 204
    missing = client.get(f"{PREFIX}/routes/{route['id']}", headers=auth_headers)
    assert missing.status_code == 404
    assert missing.json()["detail"] == "planned route not found"


@pytest.mark.parametrize(
    ("overrides", "status_code"),
    [
        ({"name": "   "}, 400),
        ({"name": "x" * 81}, 422),
        ({"waypoints": WAYPOINTS[:1]}, 422),
        ({"geometry": {"type": "Point", "coordinates": [20.0, 10.0]}}, 422),
        ({"distanceM": -1.0}, 422),
        ({"durationS": 1.5}, 422),
    ],
)
def test_save_validates_route_payload(client, auth_headers, overrides, status_code):
    response = client.post(
        f"{PREFIX}/routes", json=_save_payload(**overrides), headers=auth_headers
    )
    assert response.status_code == status_code


def test_route_list_limit_is_capped(client, auth_headers):
    assert client.get(f"{PREFIX}/routes?limit=101", headers=auth_headers).status_code == 422
    assert client.get(f"{PREFIX}/routes?limit=1", headers=auth_headers).status_code == 200


def test_planned_routes_require_device_auth(client):
    assert client.get(f"{PREFIX}/routes").status_code == 401
    assert client.post(f"{PREFIX}/routes/plan", json={"waypoints": WAYPOINTS}).status_code == 401
    assert client.post(f"{PREFIX}/routes", json=_save_payload()).status_code == 401
    assert client.get(f"{PREFIX}/routes/rte_missing").status_code == 401
    assert client.patch(f"{PREFIX}/routes/rte_missing", json={"name": "x"}).status_code == 401
    assert client.delete(f"{PREFIX}/routes/rte_missing").status_code == 401

"""Polestar HTTP contract: auth, CRUD, timelines, and user isolation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.auth.pairing import PairingService
from app.db.repositories.users import UserRepo


def _date(offset: int) -> str:
    return (datetime.now(UTC).date() + timedelta(days=offset)).isoformat()


def _other_headers(db) -> dict[str, str]:
    UserRepo(db).create("other-user", user_id="other-user")
    service = PairingService(db)
    token = service.exchange(service.create_code("other-user"), "other-device").token
    return {"Authorization": f"Bearer {token}"}


def _create_goal(client, headers, **overrides):
    body = {
        "title": "Ship the example project",
        "why": "It makes the workflow real.",
        "horizon": "quarter",
        "target_date": _date(30),
    }
    body.update(overrides)
    response = client.post("/v1/polestar/goals", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def test_polestar_requires_auth(client):
    assert client.get("/v1/polestar/goals").status_code == 401
    assert client.post("/v1/polestar/goals", json={"title": "x"}).status_code == 401
    assert client.get("/v1/polestar/timeline").status_code == 401
    assert client.get("/v1/polestar/summary").status_code == 401


def test_goal_crud_and_detail(client, auth_headers):
    goal = _create_goal(client, auth_headers)
    assert goal["id"].startswith("goal_")
    assert goal["status"] == "active"
    assert goal["horizon"] == "quarter"
    assert goal["start_date"] is not None

    listed = client.get("/v1/polestar/goals", headers=auth_headers)
    assert listed.status_code == 200
    body = listed.json()
    assert body["count"] == 1
    row = body["goals"][0]
    assert row["id"] == goal["id"]
    assert row["progress_pct"] == 0.0
    assert row["milestone_total"] == 0
    assert row["days_remaining"] == 30

    detail = client.get(f"/v1/polestar/goals/{goal['id']}", headers=auth_headers)
    assert detail.status_code == 200
    payload = detail.json()
    assert payload["goal"]["id"] == goal["id"]
    assert payload["milestones"] == []
    assert payload["events"] == []
    assert payload["summary"]["next_milestone"] is None

    patched = client.patch(
        f"/v1/polestar/goals/{goal['id']}",
        json={"title": "Renamed goal", "status": "paused"},
        headers=auth_headers,
    )
    assert patched.status_code == 200
    assert patched.json()["title"] == "Renamed goal"
    assert patched.json()["status"] == "paused"

    deleted = client.delete(f"/v1/polestar/goals/{goal['id']}", headers=auth_headers)
    assert deleted.status_code == 204
    assert client.get(f"/v1/polestar/goals/{goal['id']}", headers=auth_headers).status_code == 404
    assert client.get("/v1/polestar/goals", headers=auth_headers).json()["count"] == 0
    # Repeating the delete on an owned (already soft-deleted) goal is a no-op.
    assert client.delete(f"/v1/polestar/goals/{goal['id']}", headers=auth_headers).status_code == 204


def test_weighted_milestones_drive_progress(client, auth_headers):
    goal = _create_goal(client, auth_headers)
    milestone_ids = []
    for title, weight in (("One", 1), ("Two", 2), ("Three", 3)):
        response = client.post(
            f"/v1/polestar/goals/{goal['id']}/milestones",
            json={"title": title, "weight": weight, "due_date": _date(7)},
            headers=auth_headers,
        )
        assert response.status_code == 201, response.text
        milestone_ids.append(response.json()["id"])

    for milestone_id in milestone_ids[:2]:
        completed = client.post(
            f"/v1/polestar/milestones/{milestone_id}/complete",
            headers=auth_headers,
        )
        assert completed.status_code == 200
        assert completed.json()["status"] == "done"
        # Idempotent: the second call keeps the first completed_at.
        again = client.post(
            f"/v1/polestar/milestones/{milestone_id}/complete",
            headers=auth_headers,
        )
        assert again.json()["completed_at"] == completed.json()["completed_at"]

    detail = client.get(
        f"/v1/polestar/goals/{goal['id']}", headers=auth_headers
    ).json()
    assert detail["summary"]["progress_pct"] == pytest.approx(50.0)
    assert detail["summary"]["milestone_total"] == 3
    assert detail["summary"]["milestone_done"] == 2
    assert detail["summary"]["next_milestone"]["id"] == milestone_ids[2]

    updated = client.patch(
        f"/v1/polestar/milestones/{milestone_ids[2]}",
        json={"title": "Three (revised)", "weight": 5},
        headers=auth_headers,
    )
    assert updated.status_code == 200
    assert updated.json()["weight"] == 5

    removed = client.delete(
        f"/v1/polestar/milestones/{milestone_ids[2]}", headers=auth_headers
    )
    assert removed.status_code == 204
    detail = client.get(
        f"/v1/polestar/goals/{goal['id']}", headers=auth_headers
    ).json()
    assert detail["summary"]["progress_pct"] == 100.0


def test_progress_journey_and_delete(client, auth_headers):
    goal = _create_goal(client, auth_headers)
    response = client.post(
        f"/v1/polestar/goals/{goal['id']}/progress",
        json={
            "note": "Wrote the first page.",
            "occurred_on": _date(-1),
            "metric": "pages",
            "delta": 1,
            "source": "voice",
        },
        headers=auth_headers,
    )
    assert response.status_code == 201, response.text
    event = response.json()
    assert event["note"] == "Wrote the first page."
    assert event["source"] == "voice"

    listed = client.get(
        f"/v1/polestar/goals/{goal['id']}/progress", headers=auth_headers
    )
    assert listed.status_code == 200
    assert listed.json()["count"] == 1

    timeline = client.get("/v1/polestar/timeline", headers=auth_headers).json()
    assert [row["id"] for row in timeline["events"]] == [event["id"]]
    assert timeline["events"][0]["goal_id"] == goal["id"]

    deleted = client.delete(
        f"/v1/polestar/progress/{event['id']}", headers=auth_headers
    )
    assert deleted.status_code == 204
    listed = client.get(
        f"/v1/polestar/goals/{goal['id']}/progress", headers=auth_headers
    )
    assert listed.json()["count"] == 0
    assert client.delete(
        f"/v1/polestar/progress/{event['id']}", headers=auth_headers
    ).status_code == 404


def test_timeline_plan_ordering(client, auth_headers):
    first = _create_goal(client, auth_headers, title="First", target_date=_date(10))
    second = _create_goal(client, auth_headers, title="Second", target_date=_date(20))
    step_one = client.post(
        f"/v1/polestar/goals/{first['id']}/milestones",
        json={"title": "Step one", "due_date": _date(5)},
        headers=auth_headers,
    ).json()
    step_two = client.post(
        f"/v1/polestar/goals/{second['id']}/milestones",
        json={"title": "Step two", "due_date": _date(15)},
        headers=auth_headers,
    ).json()

    timeline = client.get("/v1/polestar/timeline", headers=auth_headers).json()
    assert [row["id"] for row in timeline["goals"]] == [first["id"], second["id"]]
    assert [row["id"] for row in timeline["milestones"]] == [
        step_one["id"],
        step_two["id"],
    ]
    assert timeline["goals"][0]["next_milestone"]["id"] == step_one["id"]


def test_summary_payload(client, auth_headers):
    goal = _create_goal(client, auth_headers, title="Active goal")
    client.post(
        f"/v1/polestar/goals/{goal['id']}/milestones",
        json={"title": "Due soon", "due_date": _date(2)},
        headers=auth_headers,
    )
    client.post(
        f"/v1/polestar/goals/{goal['id']}/progress",
        json={"note": "Made a start."},
        headers=auth_headers,
    )
    achieved = _create_goal(client, auth_headers, title="Achieved goal")
    client.patch(
        f"/v1/polestar/goals/{achieved['id']}",
        json={"status": "achieved"},
        headers=auth_headers,
    )

    summary = client.get("/v1/polestar/summary", headers=auth_headers)
    assert summary.status_code == 200
    body = summary.json()
    assert body["active_goals"] == 1
    assert body["milestones_due_7d"] == 1
    assert body["events_7d"] == 1
    assert len(body["goals"]) == 1
    assert body["goals"][0]["id"] == goal["id"]
    assert body["goals"][0]["next_milestone"]["title"] == "Due soon"


def test_user_isolation_returns_404(client, auth_headers, api_db):
    goal = _create_goal(client, auth_headers)
    milestone = client.post(
        f"/v1/polestar/goals/{goal['id']}/milestones",
        json={"title": "Private step"},
        headers=auth_headers,
    ).json()
    event = client.post(
        f"/v1/polestar/goals/{goal['id']}/progress",
        json={"note": "Private note"},
        headers=auth_headers,
    ).json()
    other = _other_headers(api_db)

    assert client.get("/v1/polestar/goals", headers=other).json()["count"] == 0
    assert client.get(f"/v1/polestar/goals/{goal['id']}", headers=other).status_code == 404
    assert client.patch(
        f"/v1/polestar/goals/{goal['id']}", json={"title": "Mine"}, headers=other
    ).status_code == 404
    assert client.delete(
        f"/v1/polestar/goals/{goal['id']}", headers=other
    ).status_code == 404
    assert client.post(
        f"/v1/polestar/goals/{goal['id']}/milestones",
        json={"title": "Mine"},
        headers=other,
    ).status_code == 404
    assert client.post(
        f"/v1/polestar/milestones/{milestone['id']}/complete", headers=other
    ).status_code == 404
    assert client.delete(
        f"/v1/polestar/milestones/{milestone['id']}", headers=other
    ).status_code == 404
    assert client.get(
        f"/v1/polestar/goals/{goal['id']}/progress", headers=other
    ).status_code == 404
    assert client.delete(
        f"/v1/polestar/progress/{event['id']}", headers=other
    ).status_code == 404
    assert client.get("/v1/polestar/timeline", headers=other).json() == {
        "goals": [],
        "milestones": [],
        "events": [],
    }

    # The owner still sees everything.
    assert client.get(
        f"/v1/polestar/goals/{goal['id']}", headers=auth_headers
    ).status_code == 200


def test_invalid_input_status_codes(client, auth_headers):
    goal = _create_goal(client, auth_headers)

    assert client.post(
        "/v1/polestar/goals",
        json={"title": "Bad horizon", "horizon": "decade"},
        headers=auth_headers,
    ).status_code == 422
    assert client.post(
        "/v1/polestar/goals",
        json={"title": "Bad date", "target_date": "2026/01/01"},
        headers=auth_headers,
    ).status_code == 400
    assert client.post(
        "/v1/polestar/goals",
        json={"title": ""},
        headers=auth_headers,
    ).status_code == 422
    assert client.post(
        f"/v1/polestar/goals/{goal['id']}/milestones",
        json={"title": "Zero weight", "weight": 0},
        headers=auth_headers,
    ).status_code == 422
    assert client.post(
        f"/v1/polestar/goals/{goal['id']}/progress",
        json={"note": ""},
        headers=auth_headers,
    ).status_code == 422
    assert client.get(
        "/v1/polestar/goals?status=someday", headers=auth_headers
    ).status_code == 422
    assert client.get(
        f"/v1/polestar/goals/{goal['id']}", headers=auth_headers
    ).status_code == 200
    assert client.get(
        "/v1/polestar/goals/goal_missing", headers=auth_headers
    ).status_code == 404

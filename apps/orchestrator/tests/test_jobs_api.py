"""Per-job API: detail, edit, delete, run-now, history, and schedule preview.

Every route requires a paired device. Invalid cron/timezone/steps are 422 and
unknown ids are 404; a delete with run history must succeed, and "run now" must
never duplicate a run the scheduler already holds.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.db.repositories.job_runs import JobRunRepo
from app.db.repositories.jobs import JobRepo


@pytest.fixture()
def auth_headers(paired_device):
    return {"Authorization": f"Bearer {paired_device.token}"}


def _create_job(client, auth_headers, **overrides) -> dict:
    payload = {
        "name": "briefing",
        "schedule": "0 8 * * *",
        "timezone": "UTC",
        "workflow": {"steps": [{"type": "noop"}]},
    }
    payload.update(overrides)
    response = client.post("/v1/jobs", json=payload, headers=auth_headers)
    assert response.status_code == 201, response.text
    return response.json()


def _seed_run(db, job_id: str, *, status: str, finished_at: str, error: str | None = None):
    return JobRunRepo(db).create(
        job_id=job_id,
        status=status,
        started_at=None,
        finished_at=finished_at,
        output={"status": status},
        error=error,
    )


def test_every_job_route_requires_a_device(client):
    for method, path, body in (
        ("GET", "/v1/jobs/j_missing", None),
        ("PATCH", "/v1/jobs/j_missing", {"enabled": False}),
        ("DELETE", "/v1/jobs/j_missing", None),
        ("POST", "/v1/jobs/j_missing/run", None),
        ("GET", "/v1/jobs/j_missing/runs", None),
        ("POST", "/v1/jobs/preview", {"schedule": "0 8 * * *"}),
    ):
        response = client.request(method, path, json=body)
        assert response.status_code == 401, (method, path, response.text)


def test_get_job_and_unknown_id(client, auth_headers):
    created = _create_job(client, auth_headers)

    detail = client.get(f"/v1/jobs/{created['id']}", headers=auth_headers)
    assert detail.status_code == 200
    assert detail.json()["id"] == created["id"]
    assert detail.json()["last_run_status"] is None

    missing = client.get("/v1/jobs/j_missing", headers=auth_headers)
    assert missing.status_code == 404


def test_patch_job_toggles_and_recomputes(client, auth_headers):
    created = _create_job(client, auth_headers)

    disabled = client.patch(
        f"/v1/jobs/{created['id']}", json={"enabled": False}, headers=auth_headers
    )
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False
    assert disabled.json()["next_run"] is None

    enabled = client.patch(
        f"/v1/jobs/{created['id']}", json={"enabled": True}, headers=auth_headers
    )
    assert enabled.status_code == 200
    assert enabled.json()["enabled"] is True
    assert enabled.json()["next_run"] is not None
    assert datetime.fromisoformat(enabled.json()["next_run"]) > datetime.now(
        UTC
    ).replace(tzinfo=None)


def test_patch_job_rejects_invalid_schedule_and_timezone(client, auth_headers):
    created = _create_job(client, auth_headers)
    for patch, message in (
        ({"schedule": "not a cron"}, "invalid cron schedule"),
        ({"schedule": "0 0 8 * * *"}, "invalid cron schedule"),
        ({"timezone": "Mars/Olympus"}, "unknown timezone"),
    ):
        response = client.patch(
            f"/v1/jobs/{created['id']}", json=patch, headers=auth_headers
        )
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "validation_error"
        assert message in response.json()["error"]["message"]


def test_patch_job_rejects_an_unknown_step_type(client, auth_headers):
    created = _create_job(client, auth_headers)
    response = client.patch(
        f"/v1/jobs/{created['id']}",
        json={"workflow": {"steps": [{"type": "launch_missiles"}]}},
        headers=auth_headers,
    )
    assert response.status_code == 422
    assert "unknown step type" in response.json()["error"]["message"]


def test_patch_job_replaces_the_workflow(client, auth_headers):
    created = _create_job(client, auth_headers)
    workflow = {"steps": [{"type": "notify", "text": "hello"}]}
    response = client.patch(
        f"/v1/jobs/{created['id']}", json={"workflow": workflow}, headers=auth_headers
    )
    assert response.status_code == 200
    assert response.json()["workflow"] == workflow


def test_patch_and_delete_unknown_id_are_404(client, auth_headers):
    patched = client.patch(
        "/v1/jobs/j_missing", json={"name": "x"}, headers=auth_headers
    )
    assert patched.status_code == 404
    deleted = client.delete("/v1/jobs/j_missing", headers=auth_headers)
    assert deleted.status_code == 404


def test_create_job_rejects_an_unknown_step_type(client, auth_headers):
    response = client.post(
        "/v1/jobs",
        json={
            "name": "bad",
            "schedule": "0 8 * * *",
            "workflow": {"steps": [{"type": "launch_missiles"}]},
        },
        headers=auth_headers,
    )
    assert response.status_code == 422
    assert "unknown step type" in response.json()["error"]["message"]


def test_create_disabled_job_has_no_next_run(client, auth_headers):
    created = _create_job(client, auth_headers, enabled=False)
    assert created["enabled"] is False
    assert created["next_run"] is None


def test_delete_job_with_run_history(client, auth_headers, api_db):
    created = _create_job(client, auth_headers)
    _seed_run(api_db, created["id"], status="success", finished_at="2026-01-01 00:00:00")

    deleted = client.delete(f"/v1/jobs/{created['id']}", headers=auth_headers)
    assert deleted.status_code == 204
    assert JobRepo(api_db).get(created["id"]) is None
    assert JobRunRepo(api_db).list_for_job(created["id"]) == []
    assert client.get(f"/v1/jobs/{created['id']}", headers=auth_headers).status_code == 404


def test_job_runs_history_is_newest_first_and_paginates(client, auth_headers, api_db):
    created = _create_job(client, auth_headers)
    _seed_run(api_db, created["id"], status="error", finished_at="2026-01-01 00:00:00", error="boom")
    _seed_run(api_db, created["id"], status="success", finished_at="2026-01-02 00:00:00")

    response = client.get(f"/v1/jobs/{created['id']}/runs", headers=auth_headers)
    assert response.status_code == 200
    runs = response.json()["runs"]
    assert [run["status"] for run in runs] == ["success", "error"]
    assert runs[1]["error"] == "boom"
    assert runs[0]["started_at"] is None
    assert runs[0]["output"] == '{"status":"success"}'

    page = client.get(
        f"/v1/jobs/{created['id']}/runs?limit=1&offset=1", headers=auth_headers
    )
    assert [run["status"] for run in page.json()["runs"]] == ["error"]

    listed = client.get("/v1/jobs", headers=auth_headers).json()["jobs"][0]
    assert listed["last_run_status"] == "success"


def test_job_runs_unknown_job_is_404(client, auth_headers):
    response = client.get("/v1/jobs/j_missing/runs", headers=auth_headers)
    assert response.status_code == 404


def test_run_now_executes_and_preserves_the_scheduled_occurrence(client, auth_headers):
    created = _create_job(client, auth_headers)

    response = client.post(f"/v1/jobs/{created['id']}/run", headers=auth_headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["last_run_status"] == "success"
    assert body["last_run"] is not None
    assert body["attempt_count"] == 1
    # A manual run before the due time must not consume tomorrow's occurrence.
    assert body["next_run"] == created["next_run"]

    runs = client.get(f"/v1/jobs/{created['id']}/runs", headers=auth_headers).json()[
        "runs"
    ]
    assert len(runs) == 1
    assert runs[0]["status"] == "success"


def test_run_now_records_a_failing_step(client, auth_headers):
    created = _create_job(
        client, auth_headers, workflow={"steps": [{"type": "notify", "text": ""}]}
    )
    response = client.post(f"/v1/jobs/{created['id']}/run", headers=auth_headers)
    assert response.status_code == 200, response.text
    assert response.json()["last_run_status"] == "error"

    [run] = client.get(
        f"/v1/jobs/{created['id']}/runs", headers=auth_headers
    ).json()["runs"]
    assert run["status"] == "error"
    assert "notify" in (run["output"] or "")


def test_run_now_does_not_double_run_a_leased_job(client, auth_headers):
    created = _create_job(client, auth_headers)
    claimed = client.app.state.scheduler.claim_job(created["id"])
    assert claimed is not None

    response = client.post(f"/v1/jobs/{created['id']}/run", headers=auth_headers)
    assert response.status_code == 200, response.text
    assert response.json()["attempt_count"] == 0
    assert response.json()["last_run_status"] is None
    assert (
        client.get(f"/v1/jobs/{created['id']}/runs", headers=auth_headers).json()[
            "runs"
        ]
        == []
    )


def test_run_now_does_not_double_run_a_due_leased_job(client, auth_headers, api_db):
    created = _create_job(client, auth_headers)
    # Make the job due and let the worker win the lease first.
    JobRepo(api_db).update(created["id"], next_run="2000-01-01 00:00:00")
    [leased] = client.app.state.scheduler.lease_due()
    assert leased.id == created["id"]

    response = client.post(f"/v1/jobs/{created['id']}/run", headers=auth_headers)
    assert response.status_code == 200, response.text
    assert response.json()["attempt_count"] == 0
    assert (
        client.get(f"/v1/jobs/{created['id']}/runs", headers=auth_headers).json()[
            "runs"
        ]
        == []
    )


def test_run_now_of_a_due_job_advances_the_schedule(client, auth_headers, api_db):
    created = _create_job(client, auth_headers)
    JobRepo(api_db).update(created["id"], next_run="2000-01-01 00:00:00")

    response = client.post(f"/v1/jobs/{created['id']}/run", headers=auth_headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["last_run_status"] == "success"
    assert body["attempt_count"] == 1
    assert body["next_run"] is not None
    assert body["next_run"] > "2000-01-01 00:00:00"


def test_run_now_unknown_and_disabled_jobs(client, auth_headers):
    assert client.post("/v1/jobs/j_missing/run", headers=auth_headers).status_code == 404

    created = _create_job(client, auth_headers, enabled=False)
    response = client.post(f"/v1/jobs/{created['id']}/run", headers=auth_headers)
    assert response.status_code == 422
    assert "disabled" in response.json()["error"]["message"]


def test_preview_returns_the_next_three_occurrences(client, auth_headers):
    response = client.post(
        "/v1/jobs/preview",
        json={"schedule": "0 8 * * *", "timezone": "America/New_York"},
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text
    next_runs = response.json()["next_runs"]
    assert len(next_runs) == 3
    parsed = [datetime.fromisoformat(value) for value in next_runs]
    assert parsed == sorted(parsed)
    assert all(moment.hour == 8 and moment.minute == 0 for moment in parsed)
    assert all(moment.utcoffset().total_seconds() in (-18000, -14400) for moment in parsed)


def test_preview_rejects_invalid_schedule_and_timezone(client, auth_headers):
    for payload in (
        {"schedule": "not a cron", "timezone": "UTC"},
        {"schedule": "61 8 * * *", "timezone": "UTC"},
        {"schedule": "0 8 * * *", "timezone": "Mars/Olympus"},
    ):
        response = client.post("/v1/jobs/preview", json=payload, headers=auth_headers)
        assert response.status_code == 422, response.text

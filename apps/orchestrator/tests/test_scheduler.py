"""Durable, lease-based scheduler and the `/v1/jobs` endpoints.

The lease is the contract: exactly one worker can hold a job, an expired lease
is reclaimable, and completing a run advances `next_run` past the completed
occurrence. The misfire policy is "run once, then advance": a job that missed
several windows fires once and jumps to the next future occurrence.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.agent.factory import build_tool_registry
from app.config import Settings
from app.db.repositories.job_runs import JobRunRepo
from app.db.repositories.jobs import JobRepo
from app.main import create_app
from app.scheduler.runner import JobRunner, LeaseLostError, Scheduler


def _utc_now_string(offset: timedelta = timedelta()) -> str:
    return (datetime.now(UTC) + offset).strftime("%Y-%m-%d %H:%M:%S")


def test_lease_prevents_duplicate_run(db):
    s = Scheduler(db)
    job = s.create_job("briefing", "0 8 * * *", "America/New_York", {"steps": []})
    first = s.lease_due(now=job.next_run)
    second = s.lease_due(now=job.next_run)
    assert [j.id for j in first] == [job.id]
    assert second == []


def test_expired_lease_is_reclaimable(db):
    s = Scheduler(db)
    job = s.create_job("briefing", "0 8 * * *", "America/New_York", {"steps": []})
    [leased] = s.lease_due(now=job.next_run)
    lease_until = datetime.fromisoformat(leased.lease_until).replace(tzinfo=UTC)
    assert s.lease_due(now=lease_until - timedelta(seconds=1)) == []
    assert [j.id for j in s.lease_due(now=lease_until + timedelta(seconds=1))] == [
        job.id
    ]


def test_completion_advances_next_run(db):
    s = Scheduler(db)
    job = s.create_job("briefing", "0 8 * * *", "America/New_York", {"steps": []})
    previous = job.next_run
    s.lease_due(now=job.next_run)
    s.complete(job.id, "success", {"text": "done"})

    updated = JobRepo(db).get(job.id)
    assert updated.next_run > previous
    assert updated.last_run is not None
    assert updated.lease_owner is None
    assert updated.lease_until is None

    run = db.execute("SELECT * FROM job_runs WHERE job_id = ?", (job.id,)).fetchone()
    assert run["status"] == "success"
    assert run["finished_at"] is not None


def test_create_job_schedules_in_requested_timezone(db):
    s = Scheduler(db)
    job = s.create_job("briefing", "0 8 * * *", "America/New_York", {"steps": []})
    next_run = datetime.fromisoformat(job.next_run).replace(tzinfo=UTC)
    local = next_run.astimezone(ZoneInfo("America/New_York"))
    assert (local.hour, local.minute) == (8, 0)
    assert next_run > datetime.now(UTC)


def test_missed_run_fires_once_then_advances(db):
    s = Scheduler(db)
    job = s.create_job("briefing", "0 8 * * *", "America/New_York", {"steps": []})
    three_days_ago = _utc_now_string(timedelta(days=-3))
    JobRepo(db).update(job.id, next_run=three_days_ago)

    leased = s.lease_due()
    assert [j.id for j in leased] == [job.id]
    s.complete(job.id, "success", {})

    updated = JobRepo(db).get(job.id)
    assert updated.next_run is not None
    assert updated.next_run > _utc_now_string()
    # The missed window does not queue a catch-up run.
    before_due = datetime.fromisoformat(updated.next_run).replace(
        tzinfo=UTC
    ) - timedelta(seconds=1)
    assert s.lease_due(now=before_due) == []


def test_jobs_endpoints_require_device(client):
    assert client.get("/v1/jobs").status_code == 401
    assert client.post("/v1/jobs", json={"name": "briefing"}).status_code == 401


def test_create_and_list_jobs(client, paired_device):
    headers = {"Authorization": f"Bearer {paired_device.token}"}
    created = client.post(
        "/v1/jobs",
        headers=headers,
        json={
            "name": "briefing",
            "schedule": "0 8 * * *",
            "timezone": "America/New_York",
            "workflow": {"steps": []},
        },
    )
    assert created.status_code == 201
    body = created.json()
    assert body["id"].startswith("j_")
    assert body["name"] == "briefing"
    assert body["next_run"]

    listed = client.get("/v1/jobs", headers=headers)
    assert listed.status_code == 200
    assert [job["id"] for job in listed.json()["jobs"]] == [body["id"]]


def test_create_job_rejects_invalid_schedule_and_timezone(client, paired_device):
    headers = {"Authorization": f"Bearer {paired_device.token}"}
    for payload in (
        {"name": "bad-cron", "schedule": "not a cron", "timezone": "America/New_York"},
        {"name": "six-fields", "schedule": "0 0 8 * * *", "timezone": "America/New_York"},
        {"name": "bad-zone", "schedule": "0 8 * * *", "timezone": "Mars/Olympus"},
    ):
        response = client.post("/v1/jobs", headers=headers, json=payload)
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation_error"


# -- Scheduler edits, deletes, and single-job leases -----------------------


def test_disable_clears_next_run_and_enable_recomputes(db):
    s = Scheduler(db)
    job = s.create_job("j", "0 8 * * *", "UTC", {"steps": []})
    s.update_job(job.id, enabled=False)
    assert JobRepo(db).get(job.id).enabled == 0
    assert JobRepo(db).get(job.id).next_run is None
    reenabled = s.update_job(job.id, enabled=True)
    assert reenabled.next_run is not None
    assert reenabled.next_run > _utc_now_string()


def test_delete_removes_runs_first(db):
    s = Scheduler(db)
    job = s.create_job("j", "0 8 * * *", "UTC", {"steps": []})
    JobRunRepo(db).create(
        job_id=job.id,
        status="success",
        started_at=None,
        finished_at=None,
        output=None,
        error=None,
    )
    s.delete_job(job.id)
    assert JobRepo(db).get(job.id) is None
    assert JobRunRepo(db).list_for_job(job.id) == []


def test_update_recomputes_next_run_when_the_schedule_changes(db):
    s = Scheduler(db)
    job = s.create_job("j", "0 8 * * *", "UTC", {"steps": []})
    updated = s.update_job(job.id, schedule="*/5 * * * *")
    assert updated.schedule == "*/5 * * * *"
    assert updated.next_run != job.next_run
    assert updated.next_run > _utc_now_string()


def test_update_rejects_invalid_schedule_and_timezone(db):
    s = Scheduler(db)
    job = s.create_job("j", "0 8 * * *", "UTC", {"steps": []})
    for patch in (
        {"schedule": "not a cron"},
        {"schedule": "0 0 8 * * *"},
        {"schedule": "61 8 * * *"},
        {"timezone": "Mars/Olympus"},
    ):
        with pytest.raises(ValueError):
            s.update_job(job.id, **patch)
    stored = JobRepo(db).get(job.id)
    assert (stored.schedule, stored.timezone) == ("0 8 * * *", "UTC")


def test_update_missing_job_raises_lookup_error(db):
    with pytest.raises(LookupError):
        Scheduler(db).update_job("missing", name="nope")


def test_delete_missing_job_raises_lookup_error(db):
    with pytest.raises(LookupError):
        Scheduler(db).delete_job("missing")


def test_rename_preserves_a_live_lease_and_keeps_the_job_unclaimable(db):
    s = Scheduler(db)
    job = s.create_job("j", "0 8 * * *", "UTC", {"steps": []})
    # Make it due, then let this worker win the lease.
    JobRepo(db).update(job.id, next_run="2000-01-01 00:00:00")
    [leased] = s.lease_due()
    assert leased.lease_owner is not None
    lease_owner, lease_until = leased.lease_owner, leased.lease_until

    renamed = s.update_job(
        job.id, name="renamed", workflow_json={"steps": [{"type": "noop"}]}
    )
    assert renamed.name == "renamed"
    # A presentation/workflow edit must not hand a running job to another worker.
    assert renamed.lease_owner == lease_owner
    assert renamed.lease_until == lease_until
    assert renamed.next_run == leased.next_run

    assert s.lease_due() == []
    other = Scheduler(db, owner="other-worker")
    assert other.lease_due() == []
    assert other.lease_job(job.id) is None
    assert other.claim_job(job.id) is None


def test_schedule_change_invalidates_a_live_lease(db):
    s = Scheduler(db)
    job = s.create_job("j", "0 8 * * *", "UTC", {"steps": []})
    [leased] = s.lease_due(now=job.next_run)
    assert leased.lease_owner is not None

    updated = s.update_job(job.id, schedule="*/5 * * * *")
    assert updated.lease_owner is None
    assert updated.lease_until is None


def test_disable_invalidates_a_live_lease(db):
    s = Scheduler(db)
    job = s.create_job("j", "0 8 * * *", "UTC", {"steps": []})
    [leased] = s.lease_due(now=job.next_run)
    assert leased.lease_owner is not None

    updated = s.update_job(job.id, enabled=False)
    assert updated.lease_owner is None
    assert updated.lease_until is None


def test_disabled_job_is_never_leased(db):
    s = Scheduler(db)
    job = s.create_job("j", "0 8 * * *", "UTC", {"steps": []})
    # Make it due, then disable it: neither the worker nor run-now may claim it.
    JobRepo(db).update(job.id, next_run="2000-01-01 00:00:00")
    s.update_job(job.id, enabled=False)
    assert s.lease_due() == []
    assert s.lease_job(job.id) is None
    assert s.claim_job(job.id) is None


def test_lease_job_claims_only_that_job(db):
    s = Scheduler(db)
    job = s.create_job("j", "0 8 * * *", "UTC", {"steps": []})
    other = s.create_job("other", "0 8 * * *", "UTC", {"steps": []})
    JobRepo(db).update(other.id, next_run="2999-01-01 00:00:00")
    assert s.lease_job(other.id, now=job.next_run) is None
    claimed = s.lease_job(job.id, now=job.next_run)
    assert claimed is not None
    assert claimed.id == job.id
    # Single-flight: a second claim before expiry loses.
    assert s.lease_job(job.id, now=job.next_run) is None


def test_claim_job_ignores_due_time_but_respects_the_lease(db):
    s = Scheduler(db)
    job = s.create_job("j", "0 8 * * *", "UTC", {"steps": []})
    now = _utc_now_string()
    assert s.lease_job(job.id, now=now) is None  # not due yet
    claimed = s.claim_job(job.id, now=now)
    assert claimed is not None
    assert claimed.id == job.id
    # A claimed job cannot be claimed again while the lease is live.
    assert s.claim_job(job.id, now=now) is None
    # Even once it falls due, the live lease still blocks the worker.
    JobRepo(db).update(job.id, next_run=now)
    assert s.lease_job(job.id, now=now) is None


def test_stale_owner_completion_is_rejected(db):
    holder = Scheduler(db, owner="worker-a")
    job = holder.create_job("j", "0 8 * * *", "UTC", {"steps": []})
    [leased] = holder.lease_due(now=job.next_run)

    with pytest.raises(LeaseLostError):
        Scheduler(db, owner="worker-b").complete(job.id, "success", {"text": "late"})

    stored = JobRepo(db).get(job.id)
    assert stored.lease_owner == leased.lease_owner == "worker-a"
    assert stored.next_run == job.next_run
    assert stored.attempt_count == 0
    assert JobRunRepo(db).list_for_job(job.id) == []

    # The owner still completes exactly once; no duplicate row and one advance.
    holder.complete(job.id, "success", {})
    runs = JobRunRepo(db).list_for_job(job.id)
    assert len(runs) == 1
    assert JobRepo(db).get(job.id).next_run > job.next_run


def test_expired_lease_owner_cannot_complete_after_reclaim(db):
    holder = Scheduler(db, owner="worker-a", lease_seconds=1)
    job = holder.create_job("j", "0 8 * * *", "UTC", {"steps": []})
    [leased] = holder.lease_due(now=job.next_run)
    lease_until = datetime.fromisoformat(leased.lease_until).replace(tzinfo=UTC)

    reclaimer = Scheduler(db, owner="worker-b")
    [reclaimed] = reclaimer.lease_due(now=lease_until + timedelta(seconds=1))
    assert reclaimed.id == job.id

    with pytest.raises(LeaseLostError):
        holder.complete(job.id, "success", {})
    assert JobRunRepo(db).list_for_job(job.id) == []
    assert JobRepo(db).get(job.id).next_run == job.next_run

    reclaimer.complete(job.id, "success", {})
    assert len(JobRunRepo(db).list_for_job(job.id)) == 1


# -- JobRunner ------------------------------------------------------------


async def test_due_job_runs_once_and_notifies(db):
    texts: list[str] = []

    async def notify(text: str) -> None:
        texts.append(text)

    s = Scheduler(db)
    job = s.create_job(
        "briefing",
        "0 8 * * *",
        "America/New_York",
        {"steps": [{"type": "notify", "text": "Good morning"}]},
    )
    runner = JobRunner(s, notify)
    completed = await runner.run_once(now=job.next_run)

    assert [j.id for j in completed] == [job.id]
    assert texts == ["Good morning"]
    updated = JobRepo(db).get(job.id)
    assert updated.attempt_count == 1
    assert updated.lease_owner is None
    assert updated.lease_until is None
    runs = db.execute("SELECT * FROM job_runs WHERE job_id = ?", (job.id,)).fetchall()
    assert len(runs) == 1
    assert runs[0]["status"] == "success"
    assert "Good morning" in runs[0]["output"]


async def test_leased_job_is_not_run_twice(db):
    texts: list[str] = []

    async def notify(text: str) -> None:
        texts.append(text)

    s = Scheduler(db)
    job = s.create_job(
        "briefing",
        "0 8 * * *",
        "America/New_York",
        {"steps": [{"type": "notify", "text": "once"}]},
    )
    [held] = s.lease_due(now=job.next_run)
    assert held.id == job.id

    runner = JobRunner(s, notify)
    assert await runner.run_once(now=job.next_run) == []
    assert texts == []


async def test_long_run_heartbeats_its_lease(db):
    lease_seconds = 1.0
    observed: dict[str, object] = {}
    s = Scheduler(db, owner="worker-a", lease_seconds=lease_seconds)
    job = s.create_job(
        "j", "0 8 * * *", "UTC", {"steps": [{"type": "notify", "text": "slow"}]}
    )
    JobRepo(db).update(job.id, next_run="2000-01-01 00:00:00")

    async def notify(text: str) -> None:
        # Run for longer than one lease period, then check the lease is still live.
        claimed_until = JobRepo(db).get(job.id).lease_until
        await asyncio.sleep(lease_seconds * 1.5)
        during = JobRepo(db).get(job.id)
        observed["claimed_until"] = claimed_until
        observed["lease_until"] = during.lease_until
        observed["leased_by_other"] = Scheduler(db, owner="worker-b").lease_due()

    [completed] = await JobRunner(s, notify).run_once()

    assert observed["leased_by_other"] == []
    assert observed["lease_until"] is not None
    # The heartbeat moved the expiry past the lease handed out at claim time.
    assert observed["lease_until"] > observed["claimed_until"]
    assert completed.lease_owner is None
    assert len(JobRunRepo(db).list_for_job(job.id)) == 1


async def test_rename_during_a_run_does_not_allow_a_second_run(db):
    observed: dict[str, object] = {}
    s = Scheduler(db, owner="worker-a")
    job = s.create_job(
        "j", "0 8 * * *", "UTC", {"steps": [{"type": "notify", "text": "slow"}]}
    )
    JobRepo(db).update(job.id, next_run="2000-01-01 00:00:00")

    async def notify(text: str) -> None:
        # An operator renames the job while its run holds the lease.
        s.update_job(job.id, name="renamed", workflow_json={"steps": []})
        other = JobRunner(Scheduler(db, owner="worker-b"))
        observed["other_completed"] = await other.run_once()

    [completed] = await JobRunner(s, notify).run_once()

    assert observed["other_completed"] == []
    assert completed.name == "renamed"
    assert len(JobRunRepo(db).list_for_job(job.id)) == 1


async def test_runner_advances_next_run(db):
    s = Scheduler(db)
    job = s.create_job(
        "briefing", "0 8 * * *", "America/New_York", {"steps": [{"type": "noop"}]}
    )
    previous = job.next_run
    [completed] = await JobRunner(s).run_once(now=job.next_run)

    assert completed.next_run > previous
    assert completed.last_run is not None
    # The completed occurrence is never due again.
    assert await JobRunner(s).run_once(now=previous) == []


async def test_notify_step_without_callback_is_a_noop(db):
    s = Scheduler(db)
    job = s.create_job(
        "briefing",
        "0 8 * * *",
        "America/New_York",
        {"steps": [{"type": "notify", "text": "nobody is listening"}]},
    )
    [completed] = await JobRunner(s).run_once(now=job.next_run)
    assert completed.enabled == 1
    run = db.execute("SELECT * FROM job_runs WHERE job_id = ?", (job.id,)).fetchone()
    assert run["status"] == "success"


async def test_unknown_step_records_error(db):
    texts: list[str] = []

    async def notify(text: str) -> None:
        texts.append(text)

    s = Scheduler(db)
    job = s.create_job(
        "briefing",
        "0 8 * * *",
        "America/New_York",
        {"steps": [{"type": "notify", "text": "before"}, {"type": "launch_missiles"}]},
    )
    previous = job.next_run
    [completed] = await JobRunner(s, notify).run_once(now=job.next_run)

    assert texts == ["before"]
    assert completed.next_run > previous
    run = db.execute("SELECT * FROM job_runs WHERE job_id = ?", (job.id,)).fetchone()
    assert run["status"] == "error"
    assert "unknown step type" in run["output"]
    assert "launch_missiles" in run["output"]


async def test_notify_failure_records_error_and_releases_the_lease(db):
    async def notify(text: str) -> None:
        raise RuntimeError("telegram is down")

    s = Scheduler(db)
    job = s.create_job(
        "briefing",
        "0 8 * * *",
        "America/New_York",
        {"steps": [{"type": "notify", "text": "hello"}]},
    )
    [completed] = await JobRunner(s, notify).run_once(now=job.next_run)

    assert completed.lease_owner is None
    assert completed.next_run > job.next_run
    run = db.execute("SELECT * FROM job_runs WHERE job_id = ?", (job.id,)).fetchone()
    assert run["status"] == "error"
    assert "telegram is down" in run["output"]


def test_app_starts_and_stops_the_job_runner_when_enabled():
    app = create_app(Settings(db_path=":memory:", scheduler_enabled=True))
    with TestClient(app) as client:
        assert app.state.job_runner is not None
        # The background poll must not block request handling.
        assert client.get("/v1/health").status_code == 200
    # Reaching here means the lifespan cancelled the task cleanly.


async def test_api_created_job_fires_once_through_the_app_runner(
    client, paired_device, api_db
):
    headers = {"Authorization": f"Bearer {paired_device.token}"}
    created = client.post(
        "/v1/jobs",
        headers=headers,
        json={
            "name": "briefing",
            "schedule": "0 8 * * *",
            "timezone": "America/New_York",
            "workflow": {"steps": [{"type": "notify", "text": "from the app"}]},
        },
    )
    assert created.status_code == 201
    job_id = created.json()["id"]
    # Simulate the job becoming due without waiting for 08:00 IST.
    JobRepo(api_db).update(job_id, next_run="2000-01-01 00:00:00")

    texts: list[str] = []

    async def notify(text: str) -> None:
        texts.append(text)

    runner = JobRunner(client.app.state.scheduler, notify)
    [completed] = await runner.run_once()

    assert completed.id == job_id
    assert texts == ["from the app"]
    run = api_db.execute(
        "SELECT * FROM job_runs WHERE job_id = ?", (job_id,)
    ).fetchone()
    assert run["status"] == "success"


# -- production runner wiring ---------------------------------------------


def test_runner_has_tools_and_provider(db):
    registry = build_tool_registry(db, memory_scope="project:potaeto")
    assert "memory_search" in registry.as_tool_map()
    runner = JobRunner(Scheduler(db), registry=registry, provider=object())
    assert runner.registry is registry
    assert runner.provider is not None
    # No active model supplied means None, never a placeholder.
    assert runner.model is None


# -- scheduled LLM steps use the active model -----------------------------


class _ScheduledFakeProvider:
    """Streaming fake that records the model requested for each LLM step."""

    name = "fake"

    def __init__(self) -> None:
        self.models: list[str] = []

    async def stream_chat(self, request):
        from app.providers.base import StreamEvent

        self.models.append(request.model)
        yield StreamEvent.token("scheduled digest")
        yield StreamEvent.done("stop")


async def test_scheduled_llm_step_uses_the_active_model(db):
    provider = _ScheduledFakeProvider()
    s = Scheduler(db)
    job = s.create_job(
        "digest",
        "0 8 * * *",
        "UTC",
        {"steps": [{"type": "llm", "prompt": "summarize today"}]},
    )

    [completed] = await JobRunner(
        s, provider=provider, model="test/active-model"
    ).run_once(now=job.next_run)

    assert completed.id == job.id
    run = JobRunRepo(db).latest_for_job(job.id)
    assert run is not None
    assert run.status == "success"
    assert provider.models == ["test/active-model"]
    assert "scheduled digest" in (run.output or "")


async def test_scheduled_llm_step_without_a_model_reports_no_model_configured(db):
    provider = _ScheduledFakeProvider()
    s = Scheduler(db)
    job = s.create_job(
        "digest",
        "0 8 * * *",
        "UTC",
        {"steps": [{"type": "llm", "prompt": "summarize today"}]},
    )

    await JobRunner(s, provider=provider).run_once(now=job.next_run)

    run = JobRunRepo(db).latest_for_job(job.id)
    assert run is not None
    assert run.status == "error"
    assert "no model configured" in (run.error or "")
    assert "default is not a valid model" not in (run.error or "")
    assert provider.models == []


async def test_build_job_runner_threads_the_active_model_into_due_jobs(db):
    from types import SimpleNamespace

    from app import main as main_module
    from app.providers.registry import ProviderChoice

    provider = _ScheduledFakeProvider()
    state = SimpleNamespace(
        db=db,
        settings=Settings(db_path=":memory:"),
        scheduler=Scheduler(db),
        provider_candidates=[ProviderChoice(provider)],
        providers=None,
        model="test/active-model",
    )
    app = SimpleNamespace(state=state)

    runner = main_module._build_job_runner(app)
    assert runner.model == "test/active-model"

    job = state.scheduler.create_job(
        "digest",
        "0 8 * * *",
        "UTC",
        {"steps": [{"type": "llm", "prompt": "summarize today"}]},
    )
    await runner.run_once(now=job.next_run)

    run = JobRunRepo(db).latest_for_job(job.id)
    assert run is not None
    assert run.status == "success"
    assert provider.models == ["test/active-model"]


async def test_failed_run_persists_error(db):
    async def notify(text: str) -> None:
        raise RuntimeError("telegram is down")

    s = Scheduler(db)
    job = s.create_job(
        "j", "0 8 * * *", "UTC", {"steps": [{"type": "notify", "text": "x"}]}
    )
    [completed] = await JobRunner(s, notify).run_once(now=job.next_run)

    assert completed.id == job.id
    run = JobRunRepo(db).latest_for_job(job.id)
    assert run is not None
    assert run.status == "error"
    assert "telegram is down" in (run.error or "")
    # The full output stays available for the history view.
    assert "telegram is down" in (run.output or "")


async def test_successful_run_has_no_error(db):
    s = Scheduler(db)
    job = s.create_job(
        "j", "0 8 * * *", "UTC", {"steps": [{"type": "noop"}]}
    )
    await JobRunner(s).run_once(now=job.next_run)

    run = JobRunRepo(db).latest_for_job(job.id)
    assert run is not None
    assert run.status == "success"
    assert run.error is None


async def test_cancelled_run_releases_lease_without_recording_run(db):
    import asyncio as _asyncio

    s = Scheduler(db)
    job = s.create_job(
        "j", "0 8 * * *", "UTC", {"steps": [{"type": "notify", "text": "wait"}]}
    )
    started = _asyncio.Event()
    never = _asyncio.Event()

    async def notify(text: str) -> None:
        started.set()
        await never.wait()

    task = _asyncio.create_task(JobRunner(s, notify).run_once(now=job.next_run))
    await _asyncio.wait_for(started.wait(), timeout=1.0)
    task.cancel()
    with pytest.raises(_asyncio.CancelledError):
        await task

    stored = JobRepo(db).get(job.id)
    assert stored.lease_owner is None
    assert stored.lease_until is None
    assert stored.next_run == job.next_run
    assert JobRunRepo(db).list_for_job(job.id) == []


def test_dead_local_owner_lease_is_reclaimed_immediately(db):
    import socket

    s = Scheduler(db)
    job = s.create_job("j", "0 8 * * *", "UTC", {"steps": []})
    future = _utc_now_string(timedelta(minutes=5))
    JobRepo(db).update(
        job.id,
        next_run="2000-01-01 00:00:00",
        lease_owner=f"{socket.gethostname()}:999999999:dead",
        lease_until=future,
    )
    other = Scheduler(db, owner="worker-b")
    leased = other.lease_due()
    assert [item.id for item in leased] == [job.id]
    assert JobRepo(db).get(job.id).lease_owner == "worker-b"


def test_production_runner_is_wired_to_tools_and_the_active_provider(monkeypatch):
    from app import main as main_module

    class FakeProvider:
        name = "fake"

        def stream_chat(self, request):  # pragma: no cover - never streamed here
            raise AssertionError("the wiring test does not run a model")

    class FakeRegistry:
        def names(self):
            return ["fake"]

        def get(self, name):
            return FakeProvider() if name == "fake" else None

    monkeypatch.setattr(
        main_module.ProviderRegistry,
        "from_settings",
        classmethod(lambda cls, settings: FakeRegistry()),
    )
    app = create_app(Settings(db_path=":memory:", scheduler_enabled=True))
    with TestClient(app):
        runner = app.state.job_runner
        assert runner is not None
        assert "memory_search" in runner.registry.as_tool_map()
        assert runner.provider is not None
        assert runner.provider.name == "fake"

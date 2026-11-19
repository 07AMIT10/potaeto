"""Queued/orphan task recovery: nothing is left queued forever."""

from __future__ import annotations

import asyncio
import time

import pytest

from app.agent.tasks import TaskEngine
from app.config import Settings
from app.db.connection import connect_db, run_migrations
from app.db.repositories.tasks import TaskRepo
from app.providers.base import StreamEvent


class Provider:
    name = "fake"

    async def stream_chat(self, request):
        if any(m.role == "tool" for m in request.messages):
            yield StreamEvent.token("# Report\n\n## Summary\nRecovered and done.")
            yield StreamEvent.done("stop")
            return
        yield StreamEvent.tool_call_delta(0, "c1", "system_health", "{}")
        yield StreamEvent.done("tool_calls")


class HangingProvider:
    name = "fake"

    async def stream_chat(self, request):
        await asyncio.sleep(30)
        yield StreamEvent.done("stop")


@pytest.fixture
def task_db(tmp_path):
    conn = connect_db(tmp_path / "recovery.db")
    run_migrations(conn)
    yield conn
    conn.close()


async def _wait(engine: TaskEngine, task_id: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        task = engine.task_repo.get_task(task_id)
        if task and task["status"] in ("completed", "failed", "cancelled"):
            return task
        await asyncio.sleep(0.02)
    raise AssertionError("task did not settle")


def _engine(db, provider=None) -> TaskEngine:
    return TaskEngine(
        db,
        provider=provider or Provider(),
        model="fake",
        settings=Settings(),
    )


@pytest.mark.asyncio
async def test_poller_claims_a_queued_goal_task(task_db):
    queued = TaskRepo(task_db).create_task(
        "Recovered goal", goal="Check host", profile="ops"
    )
    engine = _engine(task_db)

    started = await engine.run_queued_once()
    assert started == [queued["id"]]

    task = await _wait(engine, queued["id"])
    assert task["status"] == "completed"
    assert task["artifact_count"] == 1


@pytest.mark.asyncio
async def test_orphan_recovery_requeues_then_the_poller_runs_it(task_db):
    """The restart path from the design: lease expires, task is requeued, poller runs it."""
    repo = TaskRepo(task_db)
    task = repo.create_task("Crashed", goal="Check host", profile="ops")
    repo.claim_task(task["id"], "dead-worker", lease_duration_sec=-10.0)

    engine = _engine(task_db)
    recovered = engine.recover_orphans()
    assert recovered[0]["action"] == "requeued"
    assert repo.get_task(task["id"])["status"] == "queued"

    await engine.run_queued_once()
    settled = await _wait(engine, task["id"])
    assert settled["status"] == "completed"
    assert settled["retry_count"] == 1


@pytest.mark.asyncio
async def test_poller_does_not_double_run_a_running_task(task_db):
    engine = _engine(task_db, provider=HangingProvider())
    created = await engine.enqueue_task("Running", goal="Wait", profile="ops")
    await asyncio.sleep(0.05)

    assert await engine.run_queued_once() == []
    assert engine.task_repo.get_task(created["id"])["status"] == "running"

    await engine.cancel_task(created["id"])


@pytest.mark.asyncio
async def test_poller_runs_a_recovered_dag_from_metadata(task_db):
    from app.tools.registry import ToolRegistry

    registry = ToolRegistry.from_tool_map({"probe": lambda: {"ok": True, "value": 1}})
    dag = {
        "nodes": [
            {
                "id": "probe",
                "type": "action",
                "label": "Probe",
                "config": {"tool_name": "probe"},
            }
        ],
        "edges": [],
    }
    task = TaskRepo(task_db).create_task(
        "Queued DAG", metadata={"dag": dag}
    )
    engine = TaskEngine(task_db, registry=registry)

    await engine.run_queued_once()
    settled = await _wait(engine, task["id"])
    assert settled["status"] == "completed"
    steps = engine.step_repo.list_steps(task["id"])
    assert steps[0]["outputs"]["result"] == {"ok": True, "value": 1}


@pytest.mark.asyncio
async def test_run_poller_loop_picks_up_queued_work(task_db):
    engine = _engine(task_db)
    task = TaskRepo(task_db).create_task("Loop", goal="Check host", profile="ops")

    poller = asyncio.create_task(engine.run_poller(interval=0.05))
    try:
        settled = await _wait(engine, task["id"])
    finally:
        poller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await poller

    assert settled["status"] == "completed"

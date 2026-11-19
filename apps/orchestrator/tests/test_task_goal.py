"""Goal-mode task tests: real runner lifecycle, evidence, failures, cancel."""

from __future__ import annotations

import asyncio
import time

import pytest

from app.agent.tasks import TaskEngine
from app.config import Settings
from app.db.connection import connect_db, run_migrations
from app.providers.base import StreamEvent

REPORT = """# Host report

system_health returned a real reading.

## Summary

The host answered the health probe and the report contains real evidence.
"""


class GoalProvider:
    name = "fake"

    def __init__(self, tool_name: str = "system_health") -> None:
        self.tool_name = tool_name

    async def stream_chat(self, request):
        if any(m.role == "tool" for m in request.messages):
            yield StreamEvent.token(REPORT)
            yield StreamEvent.done(
                "stop",
                usage={"prompt_tokens": 7, "completion_tokens": 9, "cost": 0.001},
            )
            return
        yield StreamEvent.tool_call_delta(0, "c1", self.tool_name, "{}")
        yield StreamEvent.done("tool_calls")


class HangingProvider:
    name = "fake"

    async def stream_chat(self, request):
        await asyncio.sleep(30)
        yield StreamEvent.done("stop")


class Recorder:
    def __init__(self) -> None:
        self.messages: list[str] = []

    async def __call__(self, text: str) -> None:
        self.messages.append(text)


@pytest.fixture
def task_db(tmp_path):
    conn = connect_db(tmp_path / "goal_tasks.db")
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
    raise AssertionError(f"task {task_id} did not settle: {engine.task_repo.get_task(task_id)}")


@pytest.mark.asyncio
async def test_goal_task_runs_tools_and_persists_result(task_db):
    notifier = Recorder()
    engine = TaskEngine(
        task_db,
        provider=GoalProvider(),
        model="fake-model",
        settings=Settings(),
        notifier=notifier,
    )

    created = await engine.enqueue_task(
        "Check host health", goal="Check host health and write a short report", profile="ops"
    )
    assert created["goal"] == "Check host health and write a short report"
    assert created["profile"] == "ops"
    assert created["autonomy"] == "read_only"

    task = await _wait(engine, created["id"])
    assert task["status"] == "completed"
    assert task["progress"] == 100
    assert task["result"].startswith("The host answered")
    assert task["usage"]["prompt_tokens"] == 7
    assert task["usage"]["tool_calls"] == 1

    steps = engine.step_repo.list_steps(task["id"])
    assert len(steps) == 1
    assert steps[0]["node_id"] == "agent"
    assert steps[0]["status"] == "completed"
    evidence = steps[0]["outputs"]["evidence"]
    assert evidence[0]["tool"] == "system_health"
    assert evidence[0]["ok"] is True
    assert "transcript" in steps[0]["outputs"]

    assert len(notifier.messages) == 1
    assert "Task complete" in notifier.messages[0]
    assert "The host answered" in notifier.messages[0]


@pytest.mark.asyncio
async def test_goal_task_without_provider_fails_and_notifies(task_db):
    notifier = Recorder()
    engine = TaskEngine(task_db, provider=None, notifier=notifier)

    created = await engine.enqueue_task("No provider", goal="Do something", profile="ops")
    task = await _wait(engine, created["id"])

    assert task["status"] == "failed"
    assert "provider" in (task["error"] or "").lower()
    steps = engine.step_repo.list_steps(task["id"])
    assert steps[0]["status"] == "failed"
    assert any("Task failed" in m for m in notifier.messages)


@pytest.mark.asyncio
async def test_goal_and_dag_are_mutually_exclusive(task_db):
    engine = TaskEngine(task_db)
    with pytest.raises(ValueError, match="mutually exclusive"):
        await engine.enqueue_task(
            "Both",
            goal="Do work",
            dag={"nodes": [], "edges": []},
        )


@pytest.mark.asyncio
async def test_unknown_profile_is_rejected(task_db):
    engine = TaskEngine(task_db, provider=GoalProvider())
    with pytest.raises(ValueError, match="unknown task profile"):
        await engine.enqueue_task("Bad profile", goal="Do work", profile="root")


@pytest.mark.asyncio
async def test_non_read_only_autonomy_is_rejected(task_db):
    engine = TaskEngine(task_db, provider=GoalProvider())
    with pytest.raises(ValueError, match="read_only"):
        await engine.enqueue_task(
            "Write", goal="Change files", profile="repo", autonomy="auto"
        )


@pytest.mark.asyncio
async def test_goal_task_cancel(task_db):
    engine = TaskEngine(
        task_db,
        provider=HangingProvider(),
        model="fake",
        settings=Settings(),
    )
    created = await engine.enqueue_task("Cancel research", goal="Research", profile="research")
    await asyncio.sleep(0.1)

    assert await engine.cancel_task(created["id"]) is True
    await asyncio.sleep(0.05)
    task = engine.task_repo.get_task(created["id"])
    assert task["status"] == "cancelled"
    steps = engine.step_repo.list_steps(created["id"])
    assert steps[0]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_runner_without_evidence_cannot_complete(task_db):
    """An injected runner that returns no evidence is rejected."""

    async def empty_runner(db, *, goal, profile, **kwargs):
        from app.agent.runner import AgentTaskResult

        return AgentTaskResult(
            summary="done", artifact_markdown="# done", evidence=[], usage={}
        )

    engine = TaskEngine(task_db, runner=empty_runner)
    created = await engine.enqueue_task("Empty", goal="Do work", profile="ops")
    task = await _wait(engine, created["id"])

    assert task["status"] == "failed"
    assert "no evidence" in (task["error"] or "").lower()

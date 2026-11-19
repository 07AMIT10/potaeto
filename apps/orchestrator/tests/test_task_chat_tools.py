"""Chat-facing start_task/task_status tools and honest prompt wiring."""

from __future__ import annotations

import asyncio
import time

import pytest

from app.agent.factory import build_tool_registry
from app.agent.loop import AgentLoop
from app.agent.prompts import build_system_prompt
from app.agent.tasks import TaskEngine
from app.config import Settings
from app.providers.base import StreamEvent
from app.tools.registry import ToolRegistry
from app.tools.tasks import TaskTools


class BackgroundProvider:
    """The task's own provider: real system_health call, then a report."""

    name = "fake"

    async def stream_chat(self, request):
        if any(m.role == "tool" for m in request.messages):
            yield StreamEvent.token("# Report\n\n## Summary\nHost is healthy.")
            yield StreamEvent.done("stop", usage={"prompt_tokens": 1, "completion_tokens": 2})
            return
        yield StreamEvent.tool_call_delta(0, "bg_1", "system_health", "{}")
        yield StreamEvent.done("tool_calls")


class ChatProvider:
    """The chat turn: call start_task, then confirm after the tool result."""

    name = "fake"

    def __init__(self, arguments: str = '{"goal": "Check host", "profile": "ops"}') -> None:
        self.arguments = arguments

    async def stream_chat(self, request):
        if any(m.role == "tool" for m in request.messages):
            yield StreamEvent.token("Started it. I'll report when it finishes.")
            yield StreamEvent.done("stop")
            return
        yield StreamEvent.tool_call_delta(0, "chat_1", "start_task", self.arguments)
        yield StreamEvent.done("tool_calls")


async def _wait(engine: TaskEngine, task_id: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        task = engine.task_repo.get_task(task_id)
        if task and task["status"] in ("completed", "failed"):
            return task
        await asyncio.sleep(0.02)
    raise AssertionError("task did not settle")


def test_registry_exposes_task_tools_only_with_an_engine(db):
    engine = TaskEngine(db)
    with_engine = build_tool_registry(db, task_engine=engine)
    assert "start_task" in with_engine
    assert "task_status" in with_engine

    without_engine = build_tool_registry(db)
    assert "start_task" not in without_engine
    assert "task_status" not in without_engine


@pytest.mark.asyncio
async def test_start_task_and_task_status_tools(db):
    engine = TaskEngine(
        db, provider=BackgroundProvider(), model="fake", settings=Settings()
    )
    tools = TaskTools(engine)

    started = await tools.start_task("Check host", profile="ops")
    assert started["status"] == "queued"
    assert started["goal"] == "Check host"

    task = await _wait(engine, started["task_id"])
    assert task["status"] == "completed"

    status = tools.task_status(started["task_id"])
    assert status["status"] == "completed"
    assert status["result"].startswith("Host is healthy")
    assert status["artifacts"] == ["report.md"]

    missing = tools.task_status("tsk_missing")
    assert missing["status"] == "not_found"


@pytest.mark.asyncio
async def test_chat_loop_can_start_a_real_task(db):
    engine = TaskEngine(
        db, provider=BackgroundProvider(), model="fake", settings=Settings()
    )
    registry = ToolRegistry.from_tool_map(TaskTools(engine).as_tool_map())
    loop = AgentLoop(db, ChatProvider(), tools=registry)
    conversation = loop.ensure_conversation("u1", "e1")

    events = [event async for event in loop.run(conversation, "Check the host")]
    tool_results = [e for e in events if e.type == "tool_result"]
    assert len(tool_results) == 1
    started = tool_results[0].data["result"]
    assert started["task_id"].startswith("tsk_")

    task = await _wait(engine, started["task_id"])
    assert task["status"] == "completed"
    assert task["goal"] == "Check host"


def test_prompt_mentions_tasks_only_when_registered():
    with_tasks = build_system_prompt(
        None, [], tool_names={"start_task", "task_status", "memory_search"}
    )
    assert "start_task" in with_tasks
    assert "background task" in with_tasks.lower()
    assert "read-only" in with_tasks.lower()

    without_tasks = build_system_prompt(None, [], tool_names={"memory_search"})
    assert "start_task" not in without_tasks
    assert "background task" not in without_tasks.lower()

    tools_off = build_system_prompt(
        None, [], tools_enabled=False, tool_names={"start_task"}
    )
    assert "start_task" not in tools_off
    assert "unavailable" in tools_off.lower()

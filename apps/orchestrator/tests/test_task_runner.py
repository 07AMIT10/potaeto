"""Tests for the real background-task runner (no network, fake provider)."""

from __future__ import annotations

import pytest

from app.agent.factory import build_tool_registry
from app.agent.profiles import READ_ONLY_PROFILES, resolve_profile
from app.agent.runner import MAX_ARTIFACT_BYTES, run_agent_task
from app.config import Settings
from app.providers.base import StreamEvent
from app.tools.registry import ToolRegistry

REPORT = """# Ops check

CPU temperature reported by system_health was 42.0 C.

## Summary

The host is healthy with a CPU temperature of 42.0 C.
"""


class ToolCallProvider:
    """Calls one tool, then writes the report after seeing the tool result."""

    name = "fake"

    def __init__(
        self,
        tool_name: str = "system_health",
        args: str = "{}",
        report: str = REPORT,
        usage: dict | None = None,
    ) -> None:
        self.tool_name = tool_name
        self.args = args
        self.report = report
        self.usage = usage or {
            "prompt_tokens": 11,
            "completion_tokens": 22,
            "cost": 0.002,
        }
        self.requests = []

    async def stream_chat(self, request):
        self.requests.append(request)
        if any(m.role == "tool" for m in request.messages):
            yield StreamEvent.token(self.report)
            yield StreamEvent.done("stop", usage=self.usage)
            return
        yield StreamEvent.tool_call_delta(0, "call_1", self.tool_name, self.args)
        yield StreamEvent.done("tool_calls")


class TextOnlyProvider:
    name = "fake"

    async def stream_chat(self, request):
        yield StreamEvent.token("I think everything is fine.")
        yield StreamEvent.done("stop")


class ErrorProvider:
    name = "fake"

    async def stream_chat(self, request):
        yield StreamEvent.error("rate_limited", "slow down")


def _registry(handler=None) -> ToolRegistry:
    return ToolRegistry.from_tool_map(
        {"system_health": handler or (lambda: {"cpu_temp_c": 42.0, "load_1m": 0.5})}
    )


@pytest.mark.asyncio
async def test_runner_executes_tool_and_returns_markdown(db):
    provider = ToolCallProvider()

    result = await run_agent_task(
        db,
        goal="Check system health and write a short report",
        profile="ops",
        provider=provider,
        model="fake-model",
        settings=Settings(),
        registry=_registry(),
    )

    assert result.artifact_markdown.startswith("# Ops check")
    assert result.summary.startswith("The host is healthy")
    assert result.evidence and result.evidence[0]["tool"] == "system_health"
    assert result.evidence[0]["result"]["cpu_temp_c"] == 42.0
    assert result.evidence[0]["ok"] is True
    assert result.usage["tool_calls"] == 1
    assert result.usage["prompt_tokens"] == 11
    assert any(e.get("type") == "tool_result" for e in result.transcript)

    # The profile prompt is actually sent to the provider.
    system = provider.requests[0].messages[0]
    assert system.role == "system"
    assert "background task agent" in system.content
    assert "Never invent" in system.content


@pytest.mark.asyncio
async def test_runner_rejects_a_session_without_tool_evidence(db):
    with pytest.raises(RuntimeError, match="no tool evidence"):
        await run_agent_task(
            db,
            goal="Say something",
            profile="ops",
            provider=TextOnlyProvider(),
            model="fake-model",
            settings=Settings(),
            registry=_registry(),
        )


@pytest.mark.asyncio
async def test_runner_propagates_provider_failure(db):
    with pytest.raises(RuntimeError, match="rate_limited"):
        await run_agent_task(
            db,
            goal="Check system health",
            profile="ops",
            provider=ErrorProvider(),
            model="fake-model",
            settings=Settings(),
            registry=_registry(),
        )


@pytest.mark.asyncio
async def test_unknown_tool_is_recorded_as_failed_evidence(db):
    provider = ToolCallProvider(tool_name="not_a_tool")

    result = await run_agent_task(
        db,
        goal="Call a missing tool",
        profile="ops",
        provider=provider,
        model="fake-model",
        settings=Settings(),
        registry=_registry(),
    )

    assert result.evidence[0]["tool"] == "not_a_tool"
    assert result.evidence[0]["result"]["error"] == "unknown_tool"
    assert result.evidence[0]["ok"] is False


def test_profile_allowlist_is_read_only(db):
    ops = resolve_profile(db, "ops")
    registry = build_tool_registry(db, allowed=set(ops.allowed_tools))

    assert "system_health" in registry
    assert "memory_search" in registry
    assert "run_command" not in registry
    assert "memory_add" not in registry
    assert "arduino_read" in registry

    for name, profile in READ_ONLY_PROFILES.items():
        assert profile.allowed_tools, name
        assert "run_command" not in profile.allowed_tools

    with pytest.raises(ValueError, match="unknown task profile"):
        resolve_profile(db, "root")


def test_report_is_trimmed_to_the_artifact_limit(db):
    from app.agent.runner import trim_to_bytes

    huge = "x" * (MAX_ARTIFACT_BYTES + 1000)
    trimmed = trim_to_bytes(huge)
    assert len(trimmed.encode("utf-8")) <= MAX_ARTIFACT_BYTES
    assert trimmed.endswith("(truncated)")

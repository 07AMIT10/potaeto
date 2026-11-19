"""Tests for SwarmCoordinator, SubagentPoolManager, and DelegationArtifact."""

import asyncio
import time
import pytest

from app.agent.swarm import (
    ContextCompactor,
    DEFAULT_PROFILES,
    DelegationArtifact,
    SubagentProfile,
    SwarmCoordinator,
)


@pytest.mark.asyncio
async def test_spawn_without_runner_is_refused():
    """The coordinator must never return a canned artifact when no runner exists."""
    coordinator = SwarmCoordinator(max_concurrency=2)
    with pytest.raises(RuntimeError, match="runner is not configured"):
        await coordinator.spawn_subagent(
            role="sub_research", instruction="Do research"
        )
    assert coordinator.active_count == 0


@pytest.mark.asyncio
async def test_swarm_bounded_concurrency():
    """Verify host concurrency is strictly bounded to max 2 active subagents."""
    coordinator = SwarmCoordinator(max_concurrency=2)
    max_active_observed = 0
    lock = asyncio.Lock()

    async def slow_runner(profile: SubagentProfile, scratch_dir, context_vars):
        nonlocal max_active_observed
        async with lock:
            current = coordinator.active_count
            if current > max_active_observed:
                max_active_observed = current
        # simulate work
        await asyncio.sleep(0.1)
        return {"result": f"done for {profile.role}"}

    # Launch 4 subagents simultaneously
    tasks = [
        coordinator.spawn_subagent(
            role="sub_research",
            instruction=f"Query {i}",
            runner_fn=slow_runner,
        )
        for i in range(4)
    ]

    results = await asyncio.gather(*tasks)

    assert len(results) == 4
    for r in results:
        assert r.status == "completed"
    # Concurrency never exceeded 2
    assert max_active_observed <= 2
    # After completion, active count is 0
    assert coordinator.active_count == 0


@pytest.mark.asyncio
async def test_subagent_profiles_and_roster():
    """Ensure all required specialized subagent profiles are present and valid."""
    required_roles = ["sub_research", "sub_coder", "sub_gardener", "sub_actuator"]
    for role in required_roles:
        assert role in DEFAULT_PROFILES
        p = DEFAULT_PROFILES[role]
        assert p.role == role
        assert len(p.system_prompt) > 20
        assert len(p.allowed_tools) > 0
        assert p.max_turns in (4, 6)
        assert p.timeout_sec > 0


@pytest.mark.asyncio
async def test_delegation_artifact_compaction():
    """Verify subagent trace compaction produces <250 token high-density briefing."""
    verbose_text = "word " * 500  # 500 words
    many_findings = [f"Finding {i}: detailed result here with lots of explanation" for i in range(10)]

    artifact = ContextCompactor.compact(
        task_id="tsk_123",
        subagent_role="sub_research",
        status="completed",
        raw_text=verbose_text,
        key_findings=many_findings,
        outputs={"key": "val"},
        artifact_refs=[{"name": "file.md", "uri": "sqlite://uri", "bytes": 100}],
    )

    assert artifact.status == "completed"
    assert len(artifact.key_findings) <= 4
    compact_text = artifact.to_compact_context()
    tokens = artifact.estimate_tokens()

    # Must be compact for Po's conversational context (~150-250 tokens)
    assert tokens < 250
    assert "[sub_research briefing: COMPLETED]" in compact_text
    assert "Summary:" in compact_text
    assert "Key Findings:" in compact_text
    assert "Artifacts: file.md" in compact_text


@pytest.mark.asyncio
async def test_subagent_timeout_handling():
    """Verify subagent times out cleanly and returns a failed DelegationArtifact."""
    coordinator = SwarmCoordinator(max_concurrency=2)

    async def hanging_runner(profile: SubagentProfile, scratch_dir, context_vars):
        await asyncio.sleep(5.0)
        return "finished"

    artifact = await coordinator.spawn_subagent(
        role="sub_research",
        instruction="Long research",
        timeout_sec=0.1,  # Short timeout
        runner_fn=hanging_runner,
    )

    assert artifact.status == "failed"
    assert "timeout" in (artifact.error or "").lower()
    assert coordinator.active_count == 0


@pytest.mark.asyncio
async def test_swarm_status_endpoint():
    """Verify coordinator status reflects active instances and concurrency."""
    coordinator = SwarmCoordinator(max_concurrency=2)
    status = coordinator.get_status()

    assert status["host_concurrency"]["max_concurrency"] == 2
    assert status["host_concurrency"]["active_subagents"] == 0
    assert status["host_concurrency"]["available_slots"] == 2
    assert status["active_instances"] == []

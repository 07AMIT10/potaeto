"""Real background-task runner.

One task is one bounded agent session: a fresh :class:`AgentLoop`, a filtered
read-only tool registry, a profile prompt, at most ``MAX_TURNS`` tool rounds,
and a markdown report. Nothing here simulates work: a provider failure raises,
and a session with no tool evidence is rejected by the caller.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.agent.factory import build_tool_registry
from app.agent.loop import AgentLoop
from app.agent.profiles import TaskProfile, profile_toolset, resolve_profile
from app.agent.swarm import DelegationArtifact, SubagentProfile
from app.config import Settings

#: Hard cap on a stored report. Text/markdown only in v1.
MAX_ARTIFACT_BYTES = 200 * 1024
DEFAULT_MAX_TURNS = 6

_SUMMARY_HEADING = re.compile(
    r"(?ims)^#{1,6}\s*summary\s*$\s*(.*?)(?=^#{1,6}\s|\Z)"
)
_MARKDOWN_NOISE = re.compile(r"[*_`>#]")


@dataclass
class AgentTaskResult:
    """Outcome of one real agent task."""

    summary: str
    artifact_markdown: str
    transcript: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    evidence: list[dict[str, Any]] = field(default_factory=list)


def trim_to_bytes(text: str, limit: int = MAX_ARTIFACT_BYTES) -> str:
    """Trim ``text`` so its UTF-8 encoding fits ``limit`` bytes."""
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    marker = "\n\n… (truncated)"
    budget = max(0, limit - len(marker.encode("utf-8")))
    return encoded[:budget].decode("utf-8", errors="ignore") + marker


def summarize_report(text: str, *, limit: int = 400) -> str:
    """Derive a short result line from the report (prefer its Summary section)."""
    match = _SUMMARY_HEADING.search(text)
    candidate = match.group(1) if match else text
    cleaned = _MARKDOWN_NOISE.sub("", candidate)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return "Task completed."
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 1].rstrip() + "…"
    return cleaned


def _evidence_from_transcript(transcript: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pair each tool result with the call that produced it."""
    arguments: dict[str, dict[str, Any]] = {}
    evidence: list[dict[str, Any]] = []
    for entry in transcript:
        if entry.get("type") == "tool_call":
            arguments[entry.get("id") or ""] = entry.get("arguments") or {}
        elif entry.get("type") == "tool_result":
            result = entry.get("result")
            failed = isinstance(result, dict) and bool(result.get("error"))
            evidence.append(
                {
                    "tool": entry.get("name"),
                    "arguments": arguments.get(entry.get("id") or "", {}),
                    "result": result,
                    "ok": not failed,
                }
            )
    return evidence


async def run_agent_task(
    db: sqlite3.Connection,
    *,
    goal: str,
    profile: str,
    provider: Any,
    model: str,
    settings: Settings,
    max_turns: int = DEFAULT_MAX_TURNS,
    registry: Any = None,
    loop_factory: Callable[..., AgentLoop] | None = None,
) -> AgentTaskResult:
    """Execute one goal with a real agent loop and return its report.

    ``registry`` and ``loop_factory`` exist for tests: a fake provider plus a
    real (or injected) registry exercises the tool path without any network.
    """
    if not (goal or "").strip():
        raise ValueError("task goal must be non-empty")
    if provider is None:
        raise RuntimeError("no provider configured for background task")

    resolved: TaskProfile = resolve_profile(db, profile)
    allowed = profile_toolset(resolved)
    tools = registry or build_tool_registry(
        db, memory_scope=settings.memory_scope, allowed=allowed
    )
    turns = max(1, min(int(max_turns), resolved.max_turns))

    if loop_factory is not None:
        loop = loop_factory(
            db=db,
            provider=provider,
            tools=tools,
            model=model,
            settings=settings,
        )
    else:
        loop = AgentLoop(
            db,
            provider,
            tools=tools,
            model=model,
            max_tokens=settings.max_output_tokens,
            memory_scope=settings.memory_scope,
        )

    session = await loop.run_session(
        system_prompt=resolved.system_prompt(),
        user_message=goal.strip(),
        max_turns=turns,
    )

    evidence = _evidence_from_transcript(session.transcript)
    if not evidence:
        raise RuntimeError(
            "task produced no tool evidence; refusing to report success"
        )

    markdown = trim_to_bytes(session.text)
    return AgentTaskResult(
        summary=summarize_report(markdown),
        artifact_markdown=markdown,
        transcript=session.transcript,
        usage=session.usage,
        evidence=evidence,
    )


#: Map the legacy DAG subagent roles onto v1 read-only profiles.
PROFILE_FOR_SUBAGENT_ROLE: dict[str, str] = {
    "sub_research": "research",
    "sub_coder": "repo",
    "sub_gardener": "repo",
    "sub_actuator": "ops",
}


def build_subagent_runner(
    db: sqlite3.Connection,
    *,
    provider: Any,
    model: str,
    settings: Settings,
) -> Callable[[SubagentProfile, Path, dict[str, Any]], Any]:
    """Adapt ``run_agent_task`` to the SwarmCoordinator runner signature.

    A DAG ``subagent`` node therefore executes a real read-only agent session.
    When the adapter cannot run (no provider, no tools, no evidence) it raises;
    the coordinator turns that into an explicit ``failed`` artifact.
    """

    async def runner(
        profile: SubagentProfile,
        scratch_dir: Path,
        context_vars: dict[str, Any],
    ) -> DelegationArtifact:
        task_profile = PROFILE_FOR_SUBAGENT_ROLE.get(profile.role)
        if task_profile is None:
            raise RuntimeError(
                f"no read-only task profile is mapped to subagent role {profile.role!r}"
            )
        instruction = str(
            context_vars.get("instruction")
            or context_vars.get("goal")
            or "Execute the assigned directive and report evidence."
        )
        result = await run_agent_task(
            db,
            goal=instruction,
            profile=task_profile,
            provider=provider,
            model=model,
            settings=settings,
        )
        return DelegationArtifact(
            task_id=str(context_vars.get("task_id") or ""),
            subagent_role=profile.role,
            status="completed",
            executive_summary=result.summary,
            key_findings=[f"{e['tool']}: {e['ok']}" for e in result.evidence[:4]],
            outputs={"evidence": result.evidence, "report": result.artifact_markdown},
            resource_metrics=result.usage,
        )

    return runner

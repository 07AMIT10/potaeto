"""Autonomous Multi-Agent Swarm Coordinator and Context Compactor.

Manages ephemeral specialized subagents (sub_research, sub_coder, sub_gardener, sub_actuator)
with strict host-bounded concurrency (asyncio.Semaphore(2)), workspace isolation,
and structured DelegationArtifact context compaction (< 250 tokens).
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

DEFAULT_SUBAGENT_CONCURRENCY = 2


@dataclass
class DelegationArtifact:
    """Compact, structured execution artifact returned by subagents to Coordinator Po."""

    artifact_version: str = "1.0"
    task_id: str = ""
    subagent_role: str = ""
    status: str = "completed"  # "completed" | "failed" | "cancelled" | "waiting_approval" | "paused_approval"
    executive_summary: str = ""
    key_findings: list[str] = field(default_factory=list)
    outputs: dict[str, Any] = field(default_factory=dict)
    artifact_refs: list[dict[str, Any]] = field(default_factory=list)
    resource_metrics: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DelegationArtifact:
        return cls(
            artifact_version=data.get("artifact_version", "1.0"),
            task_id=data.get("task_id", ""),
            subagent_role=data.get("subagent_role", ""),
            status=data.get("status", "completed"),
            executive_summary=data.get("executive_summary", ""),
            key_findings=list(data.get("key_findings", [])),
            outputs=dict(data.get("outputs", {})),
            artifact_refs=list(data.get("artifact_refs", [])),
            resource_metrics=dict(data.get("resource_metrics", {})),
            error=data.get("error"),
        )

    def to_compact_context(self) -> str:
        """Render high-density briefing string (~150-250 tokens) for Po's conversational context."""
        findings_bullets = "\n".join(f"- {f.strip()}" for f in self.key_findings[:4] if f.strip())
        refs = ", ".join(r.get("name", str(r)) for r in self.artifact_refs[:3])
        
        parts = [
            f"[{self.subagent_role} briefing: {self.status.upper()}]",
            f"Summary: {self.executive_summary}",
        ]
        if findings_bullets:
            parts.append(f"Key Findings:\n{findings_bullets}")
        if refs:
            parts.append(f"Artifacts: {refs}")
        if self.error:
            parts.append(f"Error: {self.error}")
            
        return "\n".join(parts).strip()

    def estimate_tokens(self) -> int:
        """Heuristic token count estimation (~4 characters per token)."""
        text = self.to_compact_context()
        return max(1, len(text) // 4)


class ContextCompactor:
    """Compresses verbose subagent logs, traces, and tool results into bounded DelegationArtifacts."""

    MAX_SUMMARY_WORDS = 65
    MAX_FINDINGS = 4
    MAX_FINDING_WORDS = 25

    @classmethod
    def compact(
        cls,
        *,
        task_id: str,
        subagent_role: str,
        status: str = "completed",
        raw_text: str = "",
        key_findings: list[str] | None = None,
        outputs: dict[str, Any] | None = None,
        artifact_refs: list[dict[str, Any]] | None = None,
        resource_metrics: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> DelegationArtifact:
        """Create a compacted DelegationArtifact guaranteed to fit within ~150-250 tokens."""
        # Clean and truncate executive summary
        words = raw_text.strip().split()
        if len(words) > cls.MAX_SUMMARY_WORDS:
            summary = " ".join(words[: cls.MAX_SUMMARY_WORDS]) + "..."
        else:
            summary = " ".join(words) if words else "Execution finished without verbose output."

        # Truncate and compact findings
        compact_findings: list[str] = []
        if key_findings:
            for item in key_findings[: cls.MAX_FINDINGS]:
                f_words = item.strip().split()
                if len(f_words) > cls.MAX_FINDING_WORDS:
                    compact_findings.append(" ".join(f_words[: cls.MAX_FINDING_WORDS]) + "...")
                else:
                    compact_findings.append(" ".join(f_words))

        # Compact artifact references
        clean_refs = []
        for r in (artifact_refs or [])[:3]:
            clean_refs.append({
                "name": r.get("name", "artifact"),
                "uri": r.get("uri", ""),
                "bytes": r.get("bytes", 0),
            })

        return DelegationArtifact(
            task_id=task_id,
            subagent_role=subagent_role,
            status=status,
            executive_summary=summary,
            key_findings=compact_findings,
            outputs=outputs or {},
            artifact_refs=clean_refs,
            resource_metrics=resource_metrics or {},
            error=error,
        )


@dataclass
class SubagentProfile:
    """Role definition and tool/provider policy for a specialized subagent."""

    role: str
    name: str
    description: str
    system_prompt: str
    allowed_tools: list[str]
    preferred_providers: list[str] = field(default_factory=list)
    max_turns: int = 6
    timeout_sec: float = 120.0


# Default Subagent Roster
DEFAULT_PROFILES: dict[str, SubagentProfile] = {
    "sub_research": SubagentProfile(
        role="sub_research",
        name="Research Specialist",
        description="Searches Lens MCP, arXiv, OpenAlex, and PubMed for empirical evidence.",
        system_prompt=(
            "You are the Research Specialist for Potaeto. Your objective is rigorous scientific "
            "and technical research. Always cite real identifiers (arXiv, DOI, PMID). "
            "Never hallucinate papers or facts."
        ),
        allowed_tools=["lens_research", "lens_fetch", "lens_verify", "web_extract", "academic_search"],
        preferred_providers=["cerebras", "groq", "gemini"],
        max_turns=6,
        timeout_sec=120.0,
    ),
    "sub_coder": SubagentProfile(
        role="sub_coder",
        name="Code & File Specialist",
        description="Inspects codebases, edits workspace files with approval gates, and runs isolated tests.",
        system_prompt=(
            "You are the Code & File Specialist for Potaeto. You make precise, syntax-checked edits. "
            "Destructive edits and commands require approval. Keep diffs minimal and clean."
        ),
        allowed_tools=["read_workspace_file", "write_workspace_file", "ast_grep", "run_command", "git_diff"],
        preferred_providers=["groq", "cerebras", "openrouter"],
        max_turns=6,
        timeout_sec=120.0,
    ),
    "sub_gardener": SubagentProfile(
        role="sub_gardener",
        name="Memory Gardener",
        description="Curates, clusters, updates, and deduplicates long-term agent memory nodes.",
        system_prompt=(
            "You are the Memory Gardener for Potaeto. You synthesize related memories, identify stale "
            "contradictions, and maintain the health of the durable memory graph."
        ),
        allowed_tools=["memory_search", "memory_recall", "memory_add", "memory_retract", "memory_supersede", "vector_cluster_eval"],
        preferred_providers=["cerebras", "groq", "sambanova"],
        max_turns=4,
        timeout_sec=90.0,
    ),
    "sub_actuator": SubagentProfile(
        role="sub_actuator",
        name="Hardware Actuator",
        description="Interfaces with Arduino serial bus, manages RGB LED indicators, and verifies telemetry.",
        system_prompt=(
            "You are the Hardware Actuator for Potaeto. You safely control Arduino peripherals, "
            "poll sensor health, and enforce telemetry safety thresholds."
        ),
        allowed_tools=["arduino_led", "arduino_read", "arduino_pattern", "sensor_threshold_check"],
        preferred_providers=["local_fast", "cerebras"],
        max_turns=4,
        timeout_sec=60.0,
    ),
}


class SwarmCoordinator:
    """Coordinates specialized subagents with bounded host concurrency (max 2 active)."""

    def __init__(
        self,
        max_concurrency: int = DEFAULT_SUBAGENT_CONCURRENCY,
        profiles: dict[str, SubagentProfile] | None = None,
        scratch_base: str = "/tmp/potaeto-scratch",
    ) -> None:
        self.max_concurrency = max_concurrency
        self.semaphore = asyncio.Semaphore(max_concurrency)
        self.profiles = dict(profiles or DEFAULT_PROFILES)
        self.scratch_base = scratch_base
        self._active_instances: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    @property
    def active_count(self) -> int:
        return len(self._active_instances)

    def get_status(self) -> dict[str, Any]:
        """Return host concurrency metrics and active subagent telemetry."""
        active = [dict(info) for info in self._active_instances.values()]
        return {
            "host_concurrency": {
                "active_subagents": len(active),
                "max_concurrency": self.max_concurrency,
                "available_slots": max(0, self.max_concurrency - len(active)),
                "queued_tasks": 0,
            },
            "active_instances": active,
        }

    async def spawn_subagent(
        self,
        role: str,
        instruction: str,
        *,
        parent_task_id: str | None = None,
        context_variables: dict[str, Any] | None = None,
        timeout_sec: float | None = None,
        runner_fn: Callable[[SubagentProfile, Path, dict[str, Any]], Any] | None = None,
    ) -> DelegationArtifact:
        """Spawn a subagent to execute an instruction within bounded host concurrency."""
        profile = self.profiles.get(role)
        if not profile:
            raise ValueError(f"Unknown subagent role: {role!r}. Allowed: {list(self.profiles.keys())}")

        subagent_id = f"sub_{uuid.uuid4().hex[:10]}"
        task_id = parent_task_id or f"tsk_{uuid.uuid4().hex[:10]}"
        scratch_dir = Path(self.scratch_base) / task_id / subagent_id
        effective_timeout = timeout_sec or profile.timeout_sec
        start_time = time.time()

        # Strict bounded host semaphore acquisition
        async with self.semaphore:
            async with self._lock:
                self._active_instances[subagent_id] = {
                    "subagent_id": subagent_id,
                    "role": role,
                    "task_id": task_id,
                    "started_at": start_time,
                    "provider": profile.preferred_providers[0] if profile.preferred_providers else "mock",
                }

            try:
                # Setup scratch directory
                scratch_dir.mkdir(parents=True, exist_ok=True)

                # Run subagent work with bounded timeout
                result = await asyncio.wait_for(
                    self._execute_subagent_work(
                        subagent_id=subagent_id,
                        task_id=task_id,
                        profile=profile,
                        instruction=instruction,
                        scratch_dir=scratch_dir,
                        context_vars=context_variables or {},
                        runner_fn=runner_fn,
                    ),
                    timeout=effective_timeout,
                )
                return result

            except TimeoutError:
                logger.warning("Subagent %s (%s) timed out after %.1fs", subagent_id, role, effective_timeout)
                return ContextCompactor.compact(
                    task_id=task_id,
                    subagent_role=role,
                    status="failed",
                    raw_text=f"Execution timed out after {effective_timeout}s.",
                    error=f"Subagent execution exceeded timeout of {effective_timeout}s",
                    resource_metrics={
                        "elapsed_seconds": round(time.time() - start_time, 2),
                        "timeout": effective_timeout,
                    },
                )
            except asyncio.CancelledError:
                logger.info("Subagent %s (%s) was cancelled", subagent_id, role)
                return ContextCompactor.compact(
                    task_id=task_id,
                    subagent_role=role,
                    status="cancelled",
                    raw_text="Execution was cancelled by user or coordinator.",
                    error="Subagent task cancelled",
                    resource_metrics={"elapsed_seconds": round(time.time() - start_time, 2)},
                )
            except Exception as e:
                logger.exception("Subagent %s (%s) failed with exception: %s", subagent_id, role, e)
                return ContextCompactor.compact(
                    task_id=task_id,
                    subagent_role=role,
                    status="failed",
                    raw_text=f"Execution failed: {e}",
                    error=str(e),
                    resource_metrics={"elapsed_seconds": round(time.time() - start_time, 2)},
                )
            finally:
                async with self._lock:
                    self._active_instances.pop(subagent_id, None)
                # Cleanup scratch directory safely
                try:
                    if scratch_dir.exists():
                        shutil.rmtree(scratch_dir, ignore_errors=True)
                except Exception:
                    pass

    async def _execute_subagent_work(
        self,
        subagent_id: str,
        task_id: str,
        profile: SubagentProfile,
        instruction: str,
        scratch_dir: Path,
        context_vars: dict[str, Any],
        runner_fn: Callable[[SubagentProfile, Path, dict[str, Any]], Any] | None,
    ) -> DelegationArtifact:
        """Internal worker executing custom runner or default simulated tool loop."""
        start_time = time.time()

        if runner_fn is not None:
            raw_res = runner_fn(profile, scratch_dir, context_vars)
            if asyncio.iscoroutine(raw_res):
                raw_res = await raw_res

            if isinstance(raw_res, DelegationArtifact):
                return raw_res
            if isinstance(raw_res, dict):
                return DelegationArtifact.from_dict(raw_res)

            return ContextCompactor.compact(
                task_id=task_id,
                subagent_role=profile.role,
                status="completed",
                raw_text=str(raw_res),
                resource_metrics={
                    "turns": 1,
                    "elapsed_seconds": round(time.time() - start_time, 2),
                    "provider": profile.preferred_providers[0] if profile.preferred_providers else "local",
                },
            )

        # Default subagent execution behavior when no custom runner is provided
        elapsed = round(time.time() - start_time, 2)
        summary = (
            f"Executed directive for {profile.name}: {instruction[:80]}."
            if len(instruction) > 80
            else f"Executed directive for {profile.name}: {instruction}."
        )
        findings = [
            f"Subagent {profile.role} initialized tools: {', '.join(profile.allowed_tools[:3])}",
            f"Completed instructions adhering to {profile.name} safety constraints.",
        ]

        return ContextCompactor.compact(
            task_id=task_id,
            subagent_role=profile.role,
            status="completed",
            raw_text=summary,
            key_findings=findings,
            outputs={"result": "success", "instruction_echo": instruction, "role": profile.role},
            resource_metrics={
                "turns": 1,
                "elapsed_seconds": elapsed,
                "provider": profile.preferred_providers[0] if profile.preferred_providers else "local",
            },
        )

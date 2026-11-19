"""Asynchronous Long-Running Task Engine and Visual DAG Pipeline Runner.

Features:
- Real goal-driven agent runs (read-only tools, markdown artifact, evidence)
- Lease-based conditional claiming and periodic heartbeat renewals
- Startup crash recovery for orphaned tasks (`recover_orphans`) plus a
  queued-task poller so recovered work is actually claimed
- Fine-grained approval checkpointing (`paused_approval`) and resume
- Topological DAG workflow execution with real action tools and subagents
- Event streaming with Last-Event-ID replay for SSE and WebSockets
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import sqlite3
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.agent.profiles import resolve_profile
from app.agent.runner import AgentTaskResult, run_agent_task
from app.agent.swarm import DelegationArtifact, SwarmCoordinator
from app.config import Settings
from app.db.repositories.approvals import ApprovalRepo
from app.db.repositories.tasks import (
    TaskArtifactRepo,
    TaskRepo,
    TaskStepRepo,
    WorkflowDefinitionRepo,
)

logger = logging.getLogger(__name__)


@dataclass
class TaskEvent:
    """A streaming task event for SSE and WebSockets."""

    id: str
    task_id: str
    type: str  # "task_heartbeat" | "step_progress" | "approval_required" | "task_completed" | "task_failed" | "task_cancelled"
    timestamp: float
    data: dict[str, Any] = field(default_factory=dict)
    step_key: str | None = None
    subagent_role: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "task_id": self.task_id,
            "type": self.type,
            "timestamp": self.timestamp,
            "step_key": self.step_key,
            "subagent_role": self.subagent_role,
            "data": self.data,
        }

    def to_sse(self) -> str:
        """Format as standard Server-Sent Event."""
        payload = json.dumps(self.to_dict())
        return f"id: {self.id}\nevent: {self.type}\ndata: {payload}\n\n"


class TaskEngine:
    """Executes long-running DAG workflows and tasks in the background."""

    def __init__(
        self,
        db_conn: sqlite3.Connection,
        swarm_coordinator: SwarmCoordinator | None = None,
        approval_repo: ApprovalRepo | None = None,
        worker_id: str | None = None,
        heartbeat_interval: float = 10.0,
        lease_duration: float = 40.0,
        *,
        registry: Any = None,
        subagent_runner: Callable[[Any, Any, dict[str, Any]], Any] | None = None,
        provider: Any = None,
        model: str = "",
        settings: Settings | None = None,
        runner: Callable[..., Any] | None = None,
        notifier: Callable[[str], Awaitable[None]] | None = None,
        max_turns: int = 6,
    ) -> None:
        self.conn = db_conn
        self.task_repo = TaskRepo(db_conn)
        self.step_repo = TaskStepRepo(db_conn)
        self.artifact_repo = TaskArtifactRepo(db_conn)
        self.wf_repo = WorkflowDefinitionRepo(db_conn)
        self.approval_repo = approval_repo or ApprovalRepo(db_conn)
        self.swarm = swarm_coordinator or SwarmCoordinator()
        #: Registry used by ``action`` DAG nodes. ``None`` means the engine
        #: refuses to execute an action instead of pretending it succeeded.
        self.registry = registry
        #: Executor for ``subagent`` DAG nodes. ``None`` makes those nodes fail
        #: with ``runner_required`` rather than return canned text.
        self.subagent_runner = subagent_runner
        #: Provider/model/settings for real goal tasks. Injected from app state
        #: and overridable in tests; a missing provider fails the task.
        self.provider = provider
        self.model = model
        self.settings = settings or Settings()
        self.runner = runner or run_agent_task
        self.notifier = notifier
        self.max_turns = max_turns
        self.worker_id = worker_id or f"worker_{uuid.uuid4().hex[:8]}"
        self.heartbeat_interval = heartbeat_interval
        self.lease_duration = lease_duration

        # Active tasks and event streaming
        self._running_tasks: dict[str, asyncio.Task] = {}
        self._task_events: dict[str, list[TaskEvent]] = {}
        self._subscribers: dict[str, set[asyncio.Queue[TaskEvent]]] = {}
        self._approval_events: dict[str, asyncio.Event] = {}
        self._approval_decisions: dict[str, str] = {}
        self._lock = asyncio.Lock()

    def recover_orphans(self) -> list[dict[str, Any]]:
        """Recover any orphaned tasks left by a previous crash or shutdown."""
        recovered = self.task_repo.recover_orphans()
        if recovered:
            logger.info("TaskEngine recovered %d orphaned task(s): %s", len(recovered), recovered)
        return recovered

    def emit_event(
        self,
        task_id: str,
        event_type: str,
        data: dict[str, Any],
        *,
        step_key: str | None = None,
        subagent_role: str | None = None,
    ) -> TaskEvent:
        """Record and broadcast an event to all active subscribers."""
        event = TaskEvent(
            id=f"evt_{uuid.uuid4().hex[:12]}",
            task_id=task_id,
            type=event_type,
            timestamp=time.time(),
            data=data,
            step_key=step_key,
            subagent_role=subagent_role,
        )

        # Store in event log
        if task_id not in self._task_events:
            self._task_events[task_id] = []
        self._task_events[task_id].append(event)

        # Dispatch to in-memory subscriber queues
        if task_id in self._subscribers:
            for q in list(self._subscribers[task_id]):
                try:
                    q.put_nowait(event)
                except Exception:
                    pass

        return event

    async def subscribe(
        self,
        task_id: str,
        last_event_id: str | None = None,
    ) -> AsyncIterator[TaskEvent]:
        """Async generator yielding historical and real-time events for a task."""
        queue: asyncio.Queue[TaskEvent] = asyncio.Queue()
        async with self._lock:
            if task_id not in self._subscribers:
                self._subscribers[task_id] = set()
            self._subscribers[task_id].add(queue)

            # Replay historical events if requested
            events_to_replay: list[TaskEvent] = []
            if task_id in self._task_events:
                history = self._task_events[task_id]
                if last_event_id:
                    # Find index of last_event_id
                    found = False
                    for ev in history:
                        if found:
                            events_to_replay.append(ev)
                        elif ev.id == last_event_id:
                            found = True
                    if not found:
                        # If ID not found, replay all to be safe
                        events_to_replay = list(history)
                else:
                    events_to_replay = list(history)

        try:
            for ev in events_to_replay:
                yield ev

            while True:
                # Wait for next live event with a periodic heartbeat timeout
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield event
                    if event.type in ("task_completed", "task_failed", "task_cancelled"):
                        break
                except TimeoutError:
                    # Heartbeat event
                    yield TaskEvent(
                        id=f"evt_hb_{uuid.uuid4().hex[:6]}",
                        task_id=task_id,
                        type="task_heartbeat",
                        timestamp=time.time(),
                        data={"timestamp": time.time()},
                    )
        finally:
            async with self._lock:
                if task_id in self._subscribers:
                    self._subscribers[task_id].discard(queue)
                    if not self._subscribers[task_id]:
                        self._subscribers.pop(task_id, None)

    async def enqueue_task(
        self,
        title: str,
        *,
        workflow_id: str | None = None,
        dag: dict[str, Any] | None = None,
        inputs: dict[str, Any] | None = None,
        priority: int = 1,
        metadata: dict[str, Any] | None = None,
        user_id: str = "local-user",
        goal: str | None = None,
        profile: str | None = None,
        autonomy: str = "read_only",
    ) -> dict[str, Any]:
        """Create and start background execution of a task.

        A task is either a natural-language ``goal`` (real agent run) or a
        ``dag``/``workflow_id``; passing both is a programming error. Goal tasks
        are read-only in v1 and must name a known profile.
        """
        if goal and (dag or workflow_id):
            raise ValueError("goal and dag/workflow_id are mutually exclusive")
        goal_text: str | None = None
        profile_name: str | None = None
        if goal is not None:
            goal_text = goal.strip()
            if not goal_text:
                raise ValueError("goal must be non-empty")
            if autonomy != "read_only":
                raise ValueError(
                    f"unsupported autonomy {autonomy!r}; v1 only supports 'read_only'"
                )
            profile_name = (profile or "ops").strip()
            resolve_profile(self.conn, profile_name)  # validate before persisting

        meta = dict(metadata or {})
        if dag:
            meta["dag"] = dag
        if inputs:
            meta["inputs"] = inputs

        task = self.task_repo.create_task(
            title=title,
            workflow_id=workflow_id,
            user_id=user_id,
            priority=priority,
            metadata=meta,
            goal=goal_text,
            profile=profile_name,
            autonomy=autonomy,
        )
        task_id = task["id"]

        # Launch execution in background. ``_run_task_lifecycle`` routes a goal
        # task to the real agent runner and a DAG task to the graph executor.
        bg_task = asyncio.create_task(
            self._run_task_lifecycle(task_id, dag=dag, inputs=inputs),
            name=f"task-engine-{task_id}",
        )
        self._running_tasks[task_id] = bg_task
        return task

    async def run_queued_once(self, limit: int = 20) -> list[str]:
        """Claim and start every queued task (including recovered orphans).

        The poller is what makes ``recover_orphans`` durable: a requeued task
        would otherwise sit in ``queued`` forever because only the enqueue call
        used to start the lifecycle. Returns the ids started by this sweep.
        """
        started: list[str] = []
        for task in self.task_repo.list_queued(limit=limit):
            task_id = task["id"]
            if task_id in self._running_tasks:
                continue
            bg_task = asyncio.create_task(
                self._run_task_lifecycle(task_id),
                name=f"task-engine-{task_id}",
            )
            self._running_tasks[task_id] = bg_task
            started.append(task_id)
        return started

    async def run_poller(self, interval: float = 2.0) -> None:
        """Poll for queued tasks until cancelled; one bad sweep never stops it."""
        while True:
            try:
                await self.run_queued_once()
            except Exception:
                logger.exception("task poller sweep failed")
            await asyncio.sleep(interval)

    async def cancel_task(self, task_id: str) -> bool:
        """Cancel an in-flight background task."""
        self.task_repo.cancel_task(task_id)
        self.emit_event(
            task_id,
            "task_cancelled",
            {"task_id": task_id, "message": "Task cancelled by user"},
        )
        async with self._lock:
            bg_task = self._running_tasks.get(task_id)
            if bg_task and not bg_task.done():
                bg_task.cancel()
        return True

    async def resolve_approval(
        self,
        approval_id: str,
        decision: str,
        resolved_by: str = "u_local",
    ) -> bool:
        """Resolve a pending approval gate and resume the suspended task."""
        if decision not in ("approved", "rejected"):
            raise ValueError(f"Decision must be 'approved' or 'rejected', got {decision!r}")

        self.approval_repo.resolve(approval_id, decision, resolved_by=resolved_by)
        self._approval_decisions[approval_id] = decision

        event = self._approval_events.get(approval_id)
        if event:
            event.set()
            return True
        return False

    async def _run_task_lifecycle(
        self,
        task_id: str,
        dag: dict[str, Any] | None = None,
        inputs: dict[str, Any] | None = None,
    ) -> None:
        """Manages the full lifecycle of a task including lease renewals and DAG execution."""
        # Claim task
        claimed = self.task_repo.claim_task(task_id, self.worker_id, self.lease_duration)
        if not claimed:
            logger.warning("Worker %s failed to claim task %s", self.worker_id, task_id)
            self._running_tasks.pop(task_id, None)
            return

        self.emit_event(
            task_id,
            "step_progress",
            {"message": "Task claimed and running", "progress_pct": 5},
        )

        # Start lease heartbeat in background
        heartbeat_task = asyncio.create_task(self._lease_heartbeat(task_id))

        try:
            task = self.task_repo.get_task(task_id)
            if task and task.get("goal"):
                await self._execute_goal_task(task, inputs or {})
                return

            # DAG from the caller, from the persisted task metadata (recovered
            # tasks), or from the referenced workflow definition.
            active_dag = dag
            task_meta = (task or {}).get("metadata") or {}
            if not active_dag:
                active_dag = task_meta.get("dag")
            if not inputs and isinstance(task_meta.get("inputs"), dict):
                inputs = task_meta["inputs"]
            if not active_dag and task and task.get("workflow_id"):
                wf_def = self.wf_repo.get_definition(task["workflow_id"])
                if wf_def:
                    active_dag = wf_def.get("dag")

            if active_dag:
                await self._execute_dag(task_id, active_dag, inputs or {})
            else:
                # Nothing was requested that can actually run. Never complete a
                # task with a placeholder summary: that is fake success.
                raise RuntimeError(
                    "task has no goal and no DAG/workflow to execute"
                )

        except asyncio.CancelledError:
            self.task_repo.cancel_task(task_id)
            self.emit_event(
                task_id,
                "task_cancelled",
                {"task_id": task_id, "message": "Task cancelled"},
            )
        except Exception as e:
            logger.exception("Task %s failed: %s", task_id, e)
            self.task_repo.fail_task(task_id, str(e))
            self.emit_event(
                task_id,
                "task_failed",
                {"task_id": task_id, "status": "failed", "error": str(e)},
            )
            failed = self.task_repo.get_task(task_id) or {}
            await self._notify(
                f"❌ Task failed — {failed.get('title', task_id)}\n{e}"
            )
        finally:
            heartbeat_task.cancel()
            self._running_tasks.pop(task_id, None)

    async def _call_runner(self, *, goal: str, profile: str) -> AgentTaskResult:
        """Invoke the injected runner (real by default) and validate its shape."""
        raw = self.runner(
            self.conn,
            goal=goal,
            profile=profile,
            provider=self.provider,
            model=self.model,
            settings=self.settings,
            max_turns=self.max_turns,
        )
        if inspect.isawaitable(raw):
            raw = await raw
        if isinstance(raw, AgentTaskResult):
            return raw
        if isinstance(raw, dict):
            try:
                return AgentTaskResult(**raw)
            except TypeError as exc:
                raise RuntimeError(f"runner returned an invalid result: {exc}") from exc
        raise RuntimeError(
            f"runner returned {type(raw).__name__}, expected AgentTaskResult"
        )

    async def _execute_goal_task(
        self, task: dict[str, Any], inputs: dict[str, Any]
    ) -> None:
        """Run one real agent session and persist its evidence, result and usage."""
        task_id = task["id"]
        goal = task.get("goal") or ""
        profile = task.get("profile") or "ops"
        step_key = "agent"

        step = self.step_repo.create_step(
            task_id=task_id,
            node_id="agent",
            step_key=step_key,
            subagent_role=profile,
            inputs={"goal": goal, **({"inputs": inputs} if inputs else {})},
        )
        step_id = step["id"]
        self.step_repo.start_step(step_id)
        self.task_repo.update_progress(task_id, 10)
        self.emit_event(
            task_id,
            "step_progress",
            {
                "step_key": step_key,
                "subagent_role": profile,
                "progress_pct": 10,
                "message": "Starting background agent",
            },
            step_key=step_key,
            subagent_role=profile,
        )

        try:
            result = await self._call_runner(goal=goal, profile=profile)
            if not result.evidence:
                raise RuntimeError(
                    "agent task produced no evidence; refusing to mark it complete"
                )

            outputs = {
                "summary": result.summary,
                "evidence": result.evidence,
                "transcript": result.transcript,
                "usage": result.usage,
            }
            artifact = self.artifact_repo.create_artifact(
                task_id,
                "report.md",
                result.artifact_markdown,
                mime_type="text/markdown",
            )
            outputs["artifacts"] = [artifact]
            self.step_repo.complete_step(step_id, outputs=outputs)
            self.task_repo.set_result(
                task_id, result=result.summary, usage=result.usage
            )
            meta = dict(task.get("metadata") or {})
            meta.update(
                {
                    "summary": result.summary,
                    "profile": profile,
                    "goal": goal,
                    "evidence_count": len(result.evidence),
                    "artifact_count": 1,
                }
            )
            self.task_repo.complete_task(task_id, metadata=meta)
            self.emit_event(
                task_id,
                "task_completed",
                {
                    "task_id": task_id,
                    "status": "completed",
                    "progress_pct": 100,
                    "executive_summary": result.summary,
                    "result": result.summary,
                    "usage": result.usage,
                    "artifacts": [artifact],
                },
                step_key=step_key,
                subagent_role=profile,
            )
            await self._notify(
                f"✅ Task complete — {task.get('title', task_id)}\n"
                f"{result.summary}\n\n"
                f"Artifact: {artifact['name']} ({artifact['size_bytes']} bytes)"
            )
        except asyncio.CancelledError:
            self.step_repo.cancel_step(step_id, "Task cancelled by user")
            raise
        except Exception as exc:
            self.step_repo.fail_step(step_id, str(exc))
            raise

    async def _notify(self, text: str) -> None:
        """Deliver one notification; a transport error never fails the task."""
        if self.notifier is None:
            return
        try:
            await self.notifier(text)
        except Exception:
            logger.exception("task notification failed")

    async def _lease_heartbeat(self, task_id: str) -> None:
        """Periodically renew lease for running task."""
        try:
            while True:
                await asyncio.sleep(self.heartbeat_interval)
                renewed = self.task_repo.renew_lease(task_id, self.worker_id, self.lease_duration)
                if not renewed:
                    logger.warning("Failed to renew lease for task %s; worker %s", task_id, self.worker_id)
                    break
        except asyncio.CancelledError:
            pass

    async def _execute_dag(
        self,
        task_id: str,
        dag: dict[str, Any],
        initial_inputs: dict[str, Any],
    ) -> None:
        """Topological execution of a Directed Acyclic Graph."""
        nodes: list[dict[str, Any]] = dag.get("nodes", [])
        edges: list[dict[str, Any]] = dag.get("edges", [])

        # Topological sort & cycle check
        ordered_nodes = self._topological_sort(nodes, edges)
        total_nodes = len(ordered_nodes)
        node_outputs: dict[str, Any] = {"inputs": dict(initial_inputs)}

        for index, node in enumerate(ordered_nodes):
            node_id = node["id"]
            node_type = node.get("type", "subagent")
            subagent_role = node.get("subagent_role") or node.get("config", {}).get("role") or "sub_research"
            step_key = node.get("label") or node_id

            # Create step record
            step = self.step_repo.create_step(
                task_id=task_id,
                node_id=node_id,
                step_key=step_key,
                subagent_role=subagent_role,
                inputs=node_outputs,
            )
            step_id = step["id"]
            self.step_repo.start_step(step_id)

            progress_pct = int(((index) / max(1, total_nodes)) * 100)
            self.task_repo.update_progress(task_id, progress_pct)
            self.emit_event(
                task_id,
                "step_progress",
                {
                    "step_key": step_key,
                    "subagent_role": subagent_role,
                    "progress_pct": progress_pct,
                    "message": f"Starting step {step_key}",
                },
                step_key=step_key,
                subagent_role=subagent_role,
            )

            # Check if this node is an approval gate or requires approval
            config = node.get("config", {})
            requires_approval = node_type == "approval_gate" or config.get("requires_approval", False)

            if requires_approval:
                # Pause task and await resolution
                approval = self.approval_repo.create_request(
                    tool_name=config.get("tool_name", f"gate_{node_id}"),
                    arguments=self._interpolate(config.get("arguments", {}), node_outputs),
                    requested_by=self.worker_id,
                    ttl_seconds=config.get("ttl_seconds", 900),
                )
                approval_id = approval["id"]
                self.task_repo.pause_task_approval(task_id)
                self.step_repo.pause_step_approval(step_id, approval_id)

                self.emit_event(
                    task_id,
                    "approval_required",
                    {
                        "approval_id": approval_id,
                        "step_key": step_key,
                        "action_hash": approval["action_hash"],
                        "tool_name": approval["tool_name"],
                        "arguments": approval["arguments"],
                        "expires_at": approval["expires_at"],
                    },
                    step_key=step_key,
                )

                # Wait for approval resolution
                evt = asyncio.Event()
                self._approval_events[approval_id] = evt
                await evt.wait()
                self._approval_events.pop(approval_id, None)

                decision = self._approval_decisions.pop(approval_id, "rejected")
                if decision != "approved":
                    self.step_repo.fail_step(step_id, "Approval was rejected by operator")
                    raise RuntimeError(f"Step {step_key} approval was rejected")

                # Resumed
                self.task_repo.resume_task(task_id)
                self.emit_event(
                    task_id,
                    "step_progress",
                    {"step_key": step_key, "message": "Approval granted; resuming step"},
                    step_key=step_key,
                )

            # Execute node logic
            try:
                node_output = await self._execute_node(node, node_outputs, task_id)
            except Exception as exc:
                self.step_repo.fail_step(step_id, str(exc))
                raise
            node_outputs[node_id] = node_output
            self.step_repo.complete_step(step_id, outputs=node_output)

        # Mark task completed
        self.task_repo.complete_task(
            task_id,
            metadata={"summary": f"Completed all {total_nodes} DAG nodes", "outputs": node_outputs},
        )
        self.emit_event(
            task_id,
            "task_completed",
            {
                "task_id": task_id,
                "status": "completed",
                "progress_pct": 100,
                "executive_summary": f"Workflow completed successfully ({total_nodes} steps).",
            },
        )

    async def _execute_node(
        self,
        node: dict[str, Any],
        context: dict[str, Any],
        task_id: str,
    ) -> dict[str, Any]:
        """Execute a single DAG node based on type."""
        node_type = node.get("type", "subagent")
        config = node.get("config", {})

        if node_type == "trigger":
            return {"status": "triggered", "timestamp": time.time()}

        if node_type == "subagent":
            role = node.get("subagent_role") or config.get("role") or "sub_research"
            raw_instruction = config.get("instruction") or f"Execute step {node.get('label', node['id'])}"
            instruction = self._interpolate_str(raw_instruction, context)

            artifact: DelegationArtifact = await self.swarm.spawn_subagent(
                role=role,
                instruction=instruction,
                parent_task_id=task_id,
                context_variables=self._interpolate(config.get("context_variables", {}), context),
                timeout_sec=config.get("timeout_sec"),
                runner_fn=self.subagent_runner,
            )
            if artifact.status != "completed":
                raise RuntimeError(
                    artifact.error
                    or f"Subagent {role!r} finished with status {artifact.status!r}"
                )
            if not artifact.executive_summary.strip() and not artifact.key_findings:
                raise RuntimeError(
                    f"Subagent {role!r} returned no evidence; refusing to mark the step complete"
                )
            return artifact.to_dict()

        if node_type == "action":
            # Real tool invocation through the injected registry. There is no
            # simulated path: a missing registry or tool fails the step.
            tool_name = config.get("tool_name")
            if not tool_name:
                raise ValueError(f"action node {node.get('id')!r} has no tool_name")
            args = self._interpolate(config.get("arguments", {}), context)
            if self.registry is None:
                raise RuntimeError(
                    f"tool registry is not configured; refusing to simulate action {tool_name!r}"
                )
            tool_def = self.registry.get(tool_name)
            if tool_def is None:
                raise RuntimeError(f"tool {tool_name!r} is not registered")
            if inspect.iscoroutinefunction(tool_def.handler):
                result = await self.registry.execute_async(tool_name, args)
            else:
                result = await asyncio.to_thread(
                    self.registry.execute, tool_name, args
                )
                if inspect.isawaitable(result):
                    result = await result
            return {"action": tool_name, "inputs": args, "result": result}

        if node_type == "approval_gate":
            return {"gate": node["id"], "decision": "approved"}

        raise ValueError(f"unsupported DAG node type: {node_type!r}")

    @staticmethod
    def _topological_sort(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Kahn's algorithm for topological sorting and cycle detection."""
        node_map = {n["id"]: n for n in nodes}
        in_degree: dict[str, int] = {n["id"]: 0 for n in nodes}
        adj: dict[str, list[str]] = {n["id"]: [] for n in nodes}

        for e in edges:
            src = e.get("source")
            tgt = e.get("target")
            if src in adj and tgt in in_degree:
                adj[src].append(tgt)
                in_degree[tgt] += 1

        queue = [nid for nid, deg in in_degree.items() if deg == 0]
        sorted_nodes: list[dict[str, Any]] = []

        while queue:
            curr = queue.pop(0)
            sorted_nodes.append(node_map[curr])
            for neighbor in adj.get(curr, []):
                in_degree[neighbor] -= 1
                if in_degree[neighbor] == 0:
                    queue.append(neighbor)

        if len(sorted_nodes) != len(nodes):
            cycle_nodes = [nid for nid, deg in in_degree.items() if deg > 0]
            raise ValueError(f"DAG cycle detected involving nodes: {cycle_nodes}")

        return sorted_nodes

    def _interpolate(self, value: Any, context: dict[str, Any]) -> Any:
        """Recursively interpolate {{outputs.x.y}} variables in dicts/lists."""
        if isinstance(value, str):
            return self._interpolate_str(value, context)
        if isinstance(value, dict):
            return {k: self._interpolate(v, context) for k, v in value.items()}
        if isinstance(value, list):
            return [self._interpolate(v, context) for v in value]
        return value

    def _interpolate_str(self, text: str, context: dict[str, Any]) -> str:
        """Replace {{expression}} with matched value from context."""
        pattern = re.compile(r"\{\{([^}]+)\}\}")

        def repl(match: re.Match) -> str:
            path = match.group(1).strip()
            parts = path.split(".")
            curr: Any = context
            for part in parts:
                if isinstance(curr, dict) and part in curr:
                    curr = curr[part]
                else:
                    return match.group(0)
            return str(curr)

        return pattern.sub(repl, text)

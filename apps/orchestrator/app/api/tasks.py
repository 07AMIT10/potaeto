"""Task Engine, Autonomous Swarms, and DAG Workflows API."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from pathlib import Path
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from app.agent.swarm import ContextCompactor, DelegationArtifact, SwarmCoordinator
from app.agent.tasks import TaskEngine, TaskEvent
from app.auth.dependencies import AuthContext, get_db, require_device
from app.db.repositories.tasks import (
    TaskArtifactRepo,
    TaskRepo,
    TaskStepRepo,
    WorkflowDefinitionRepo,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["tasks"])


def get_task_engine(
    request: Request,
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> TaskEngine:
    """Retrieve or construct the TaskEngine singleton from app state."""
    engine = getattr(request.app.state, "task_engine", None)
    if engine is not None and engine.conn == db:
        return engine

    state = request.app.state
    swarm = getattr(state, "swarm_coordinator", None) or SwarmCoordinator()
    provider = None
    registry = None
    try:
        from app.agent.factory import build_tool_registry, choices_from_state
        from app.providers.registry import build_provider

        choices = choices_from_state(state)
        provider = build_provider(choices) if choices else None
        registry = build_tool_registry(
            db, memory_scope=getattr(state.settings, "memory_scope", "global")
        )
    except Exception:  # noqa: BLE001 - the engine still fails goal tasks honestly
        provider = None
        registry = None

    engine = TaskEngine(
        db,
        swarm_coordinator=swarm,
        registry=registry,
        provider=provider,
        model=getattr(state, "model", "") or "",
        settings=getattr(state, "settings", None),
        subagent_runner=getattr(state, "swarm_runner", None),
        notifier=getattr(state, "notify_fn", None),
    )
    state.task_engine = engine
    return engine


def get_swarm_coordinator(request: Request) -> SwarmCoordinator:
    """Retrieve or construct the SwarmCoordinator singleton from app state."""
    swarm = getattr(request.app.state, "swarm_coordinator", None)
    if swarm is None:
        swarm = SwarmCoordinator()
        request.app.state.swarm_coordinator = swarm
    return swarm


# --- Request & Response Models ---

class CreateTaskRequest(BaseModel):
    title: str | None = None
    goal: str | None = None
    profile: str | None = None
    autonomy: str = "read_only"
    workflow_id: str | None = None
    priority: int = Field(default=1, ge=0, le=2)
    metadata: dict[str, Any] = Field(default_factory=dict)
    dag: dict[str, Any] | None = None
    inputs: dict[str, Any] | None = None


class SpawnSubagentRequest(BaseModel):
    subagent_role: str = Field(min_length=1)
    instruction: str = Field(min_length=1)
    parent_task_id: str | None = None
    context_variables: dict[str, Any] = Field(default_factory=dict)
    timeout_sec: float | None = None


class WorkflowDAGRequest(BaseModel):
    name: str = Field(min_length=1)
    description: str = ""
    nodes: list[dict[str, Any]] = Field(default_factory=list)
    edges: list[dict[str, Any]] = Field(default_factory=list)
    enabled: bool = True


# --- Task Endpoints ---

@router.post("/v1/tasks", status_code=status.HTTP_201_CREATED)
async def create_task(
    req: CreateTaskRequest,
    ctx: Annotated[AuthContext, Depends(require_device)],
    engine: Annotated[TaskEngine, Depends(get_task_engine)],
) -> dict[str, Any]:
    """Create and enqueue a new asynchronous background task run.

    ``goal`` and ``dag``/``workflow_id`` are mutually exclusive. A goal task is
    one real read-only agent run; its title defaults to the first part of the
    goal when omitted.
    """
    if req.goal and (req.dag or req.workflow_id):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="goal and dag/workflow_id are mutually exclusive",
        )
    title = (req.title or "").strip()
    if not title:
        if req.goal:
            title = req.goal.strip()[:80]
        elif req.workflow_id:
            title = f"Execute: {req.workflow_id}"
        else:
            title = "Background task"

    try:
        task = await engine.enqueue_task(
            title=title,
            workflow_id=req.workflow_id,
            dag=req.dag,
            inputs=req.inputs,
            priority=req.priority,
            metadata=req.metadata,
            user_id=ctx.user_id,
            goal=req.goal,
            profile=req.profile,
            autonomy=req.autonomy,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    return task


@router.get("/v1/tasks")
def list_tasks(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    status: str | None = None,
    limit: int = Query(default=50, ge=1, le=100),
) -> list[dict[str, Any]]:
    """List recent background tasks."""
    return TaskRepo(db).list_tasks(status=status, limit=limit, user_id=ctx.user_id)


@router.get("/v1/tasks/{task_id}")
def get_task(
    task_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    """Fetch a task run with its plan-less v1 steps, artifacts, usage and result."""
    task = TaskRepo(db).get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Task {task_id!r} not found")
    steps = TaskStepRepo(db).list_steps(task_id)
    artifacts = TaskArtifactRepo(db).list_artifacts(task_id)
    return {**task, "steps": steps, "artifacts": artifacts}


@router.get("/v1/tasks/{task_id}/artifacts")
def list_task_artifacts(
    task_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> list[dict[str, Any]]:
    """List artifacts produced by a task (metadata only)."""
    if TaskRepo(db).get_task(task_id) is None:
        raise HTTPException(status_code=404, detail=f"Task {task_id!r} not found")
    return TaskArtifactRepo(db).list_artifacts(task_id)


@router.get("/v1/tasks/{task_id}/artifacts/{artifact_id}")
def get_task_artifact(
    task_id: str,
    artifact_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> Response:
    """Return one artifact's content with its stored media type."""
    artifact = TaskArtifactRepo(db).get_artifact(task_id, artifact_id)
    if artifact is None:
        raise HTTPException(
            status_code=404,
            detail=f"Artifact {artifact_id!r} not found for task {task_id!r}",
        )
    filename = Path(str(artifact["name"])).name.replace('"', "")
    return Response(
        content=artifact["content"],
        media_type=artifact["mime_type"],
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Artifact-Id": str(artifact["id"]),
        },
    )


@router.post("/v1/tasks/{task_id}/cancel")
async def cancel_task(
    task_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    engine: Annotated[TaskEngine, Depends(get_task_engine)],
) -> dict[str, Any]:
    """Cancel a running or queued background task."""
    cancelled = await engine.cancel_task(task_id)
    return {"id": task_id, "status": "cancelled", "success": cancelled}


@router.get("/v1/tasks/{task_id}/stream")
async def stream_task_events(
    task_id: str,
    engine: Annotated[TaskEngine, Depends(get_task_engine)],
    last_event_id: str | None = Query(default=None),
    last_event_id_header: str | None = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    """Stream real-time task progress and step events with Last-Event-ID reconnect replay."""
    reconnect_id = last_event_id or last_event_id_header

    async def event_generator():
        try:
            async for event in engine.subscribe(task_id, last_event_id=reconnect_id):
                yield event.to_sse()
        except asyncio.CancelledError:
            pass

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.websocket("/v1/tasks/events")
async def tasks_websocket(
    websocket: WebSocket,
) -> None:
    """Bidirectional WebSocket endpoint for multiplexed task event monitoring and controls."""
    await websocket.accept()
    engine: TaskEngine = getattr(websocket.app.state, "task_engine", None)
    if not engine:
        swarm = getattr(websocket.app.state, "swarm_coordinator", None) or SwarmCoordinator()
        db = getattr(websocket.app.state, "db", None)
        if db:
            engine = TaskEngine(db, swarm_coordinator=swarm)
            websocket.app.state.task_engine = engine

    active_subscriptions: dict[str, asyncio.Task] = {}

    async def forward_stream(task_id: str):
        try:
            async for ev in engine.subscribe(task_id):
                await websocket.send_text(json.dumps(ev.to_dict()))
        except (asyncio.CancelledError, WebSocketDisconnect):
            pass

    try:
        while True:
            raw_msg = await websocket.receive_text()
            try:
                cmd = json.loads(raw_msg)
            except Exception:
                await websocket.send_text(json.dumps({"error": "invalid JSON"}))
                continue

            action = cmd.get("action")
            if action == "subscribe":
                tid = cmd.get("task_id")
                if tid and tid not in active_subscriptions and engine:
                    sub_task = asyncio.create_task(forward_stream(tid))
                    active_subscriptions[tid] = sub_task
                    await websocket.send_text(json.dumps({"status": "subscribed", "task_id": tid}))

            elif action == "cancel":
                tid = cmd.get("task_id")
                if tid and engine:
                    await engine.cancel_task(tid)
                    await websocket.send_text(json.dumps({"status": "cancelled", "task_id": tid}))

            elif action == "resolve_approval":
                aid = cmd.get("approval_id")
                decision = cmd.get("decision", "approved")
                if aid and engine:
                    resolved = await engine.resolve_approval(aid, decision)
                    await websocket.send_text(json.dumps({"status": "resolved", "approval_id": aid, "success": resolved}))

            elif action == "ping":
                await websocket.send_text(json.dumps({"type": "pong", "timestamp": asyncio.get_event_loop().time()}))

    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    finally:
        for t in active_subscriptions.values():
            t.cancel()


# --- Swarm Endpoints ---

@router.post("/v1/swarms/spawn")
async def spawn_subagent(
    req: SpawnSubagentRequest,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    swarm: Annotated[SwarmCoordinator, Depends(get_swarm_coordinator)],
) -> dict[str, Any]:
    """Spawn an ephemeral subagent within host concurrency limits.

    A real runner must be configured (app state or coordinator default). Without
    one this returns 503 instead of a canned "completed" artifact.
    """
    try:
        artifact = await swarm.spawn_subagent(
            role=req.subagent_role,
            instruction=req.instruction,
            parent_task_id=req.parent_task_id,
            context_variables=req.context_variables,
            timeout_sec=req.timeout_sec,
            runner_fn=getattr(request.app.state, "swarm_runner", None),
        )
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    return artifact.to_dict()


@router.get("/v1/swarms/status")
def get_swarm_status(
    ctx: Annotated[AuthContext, Depends(require_device)],
    swarm: Annotated[SwarmCoordinator, Depends(get_swarm_coordinator)],
) -> dict[str, Any]:
    """Return host concurrency limit, active slots, and subagent instances."""
    return swarm.get_status()


# --- Visual DAG Workflows Endpoints ---

@router.get("/v1/workflows/dag")
def list_dag_workflows(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> list[dict[str, Any]]:
    """List available visual DAG workflow definitions."""
    return WorkflowDefinitionRepo(db).list_definitions()


@router.post("/v1/workflows/dag")
def create_or_update_dag_workflow(
    req: WorkflowDAGRequest,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> dict[str, Any]:
    """Create or update a DAG workflow definition with strict cycle validation."""
    # Validate DAG with cycle detection
    try:
        TaskEngine._topological_sort(req.nodes, req.edges)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"DAG cycle detected: {e}",
        ) from e

    dag_data = {"nodes": req.nodes, "edges": req.edges}
    wf = WorkflowDefinitionRepo(db).create_definition(
        name=req.name,
        description=req.description,
        dag=dag_data,
        enabled=req.enabled,
        user_id=ctx.user_id,
    )
    return wf


@router.post("/v1/workflows/dag/{workflow_id}/execute")
async def execute_dag_workflow(
    workflow_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    engine: Annotated[TaskEngine, Depends(get_task_engine)],
) -> dict[str, Any]:
    """Instantiate and execute a DAG workflow definition as an active background task."""
    wf = WorkflowDefinitionRepo(db).get_definition(workflow_id)
    if not wf:
        raise HTTPException(status_code=404, detail=f"Workflow definition {workflow_id!r} not found")

    task = await engine.enqueue_task(
        title=f"Execute: {wf['name']}",
        workflow_id=workflow_id,
        dag=wf.get("dag"),
        user_id=ctx.user_id,
    )
    return task

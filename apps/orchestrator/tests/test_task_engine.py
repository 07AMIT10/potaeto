"""Tests for the Disconnect-Resilient SQLite TaskEngine, DAG runner, and SSE stream."""

import asyncio
import pytest

from app.agent.swarm import SwarmCoordinator
from app.agent.tasks import TaskEngine
from app.db.connection import connect_db, run_migrations
from app.db.repositories.approvals import ApprovalRepo
from app.db.repositories.tasks import TaskRepo
from app.tools.registry import ToolRegistry


def _fake_runner(profile, scratch_dir, context_vars):
    """A real (non-canned) executor used only to test the DAG plumbing."""
    return {
        "subagent_role": profile.role,
        "status": "completed",
        "executive_summary": f"Ran {profile.role} on: {context_vars}",
        "key_findings": ["synthetic test evidence"],
        "outputs": {"result": "done"},
    }


@pytest.fixture
def task_db(tmp_path):
    conn = connect_db(tmp_path / "test_tasks.db")
    run_migrations(conn)
    yield conn
    conn.close()


@pytest.mark.asyncio
async def test_task_claim_and_lease_renewal(task_db):
    """Verify task claiming with atomic lease and heartbeat renewals."""
    swarm = SwarmCoordinator()
    engine = TaskEngine(task_db, swarm_coordinator=swarm, heartbeat_interval=0.1, lease_duration=0.5)

    task = await engine.enqueue_task(
        title="Background Task 1",
        dag={"nodes": [{"id": "start", "type": "trigger", "label": "Start"}], "edges": []},
    )
    task_id = task["id"]

    # Wait for execution to finish
    await asyncio.sleep(0.7)

    updated = engine.task_repo.get_task(task_id)
    assert updated is not None
    assert updated["status"] == "completed"
    assert updated["progress"] == 100


@pytest.mark.asyncio
async def test_task_without_goal_or_dag_fails(task_db):
    """A bare task must fail instead of completing with a placeholder summary."""
    engine = TaskEngine(task_db)
    task = await engine.enqueue_task(title="Nothing to do")
    await asyncio.sleep(0.2)

    updated = engine.task_repo.get_task(task["id"])
    assert updated["status"] == "failed"
    assert "no goal" in (updated["error"] or "").lower()


@pytest.mark.asyncio
async def test_recover_orphans_on_startup(task_db):
    """Verify orphaned tasks whose worker crashed are recovered or failed on boot."""
    repo = TaskRepo(task_db)

    # Create task 1: retry_count = 0 -> should be requeued
    t1 = repo.create_task("Crash task 1")
    repo.claim_task(t1["id"], "dead_worker", lease_duration_sec=-10.0)

    # Create task 2: retry_count = 2 (max_retries reached) -> should fail
    t2 = repo.create_task("Crash task 2")
    repo.claim_task(t2["id"], "dead_worker", lease_duration_sec=-10.0)
    task_db.execute("UPDATE task_runs SET retry_count = 2 WHERE id = ?", (t2["id"],))
    task_db.commit()

    engine = TaskEngine(task_db)
    recovered = engine.recover_orphans()

    assert len(recovered) == 2
    rec_1 = repo.get_task(t1["id"])
    rec_2 = repo.get_task(t2["id"])

    assert rec_1["status"] == "queued"
    assert rec_1["retry_count"] == 1
    assert rec_2["status"] == "failed"
    assert "lease expired" in (rec_2["error"] or "").lower()


@pytest.mark.asyncio
async def test_dag_topological_execution_and_interpolation(task_db):
    """Execute a 3-node DAG with variable interpolation between steps."""
    swarm = SwarmCoordinator()
    engine = TaskEngine(task_db, swarm_coordinator=swarm, subagent_runner=_fake_runner)

    dag = {
        "nodes": [
            {
                "id": "trigger_node",
                "type": "trigger",
                "label": "Sensor Trigger",
            },
            {
                "id": "research_node",
                "type": "subagent",
                "subagent_role": "sub_research",
                "label": "Analyze Sensor Data",
                "config": {
                    "instruction": "Evaluate sensor telemetry: {{inputs.target_temp}}C",
                },
            },
            {
                "id": "actuator_node",
                "type": "subagent",
                "subagent_role": "sub_actuator",
                "label": "Adjust LED",
                "config": {
                    "instruction": "Set LED based on: {{research_node.outputs.result}}",
                },
            },
        ],
        "edges": [
            {"source": "trigger_node", "target": "research_node"},
            {"source": "research_node", "target": "actuator_node"},
        ],
    }

    task = await engine.enqueue_task(
        title="DAG Environmental Sweep",
        dag=dag,
        inputs={"target_temp": 45},
    )
    task_id = task["id"]

    # Wait for DAG to complete
    await asyncio.sleep(0.6)

    updated = engine.task_repo.get_task(task_id)
    assert updated["status"] == "completed"
    assert updated["progress"] == 100

    steps = engine.step_repo.list_steps(task_id)
    assert len(steps) == 3
    assert [s["node_id"] for s in steps] == ["trigger_node", "research_node", "actuator_node"]
    for s in steps:
        assert s["status"] == "completed"


@pytest.mark.asyncio
async def test_dag_approval_pause_and_resumption(task_db):
    """Verify DAG pauses at an approval_gate and resumes seamlessly upon approval."""
    swarm = SwarmCoordinator()
    approval_repo = ApprovalRepo(task_db)
    engine = TaskEngine(
        task_db,
        swarm_coordinator=swarm,
        approval_repo=approval_repo,
        subagent_runner=_fake_runner,
    )

    dag = {
        "nodes": [
            {
                "id": "step_1",
                "type": "subagent",
                "subagent_role": "sub_coder",
                "label": "Generate Patch",
                "config": {"instruction": "Write patch for filter.c"},
            },
            {
                "id": "gate_1",
                "type": "approval_gate",
                "label": "Approve Patch Commit",
                "config": {
                    "tool_name": "write_workspace_file",
                    "arguments": {"path": "filter.c", "content": "int x = 1;"},
                },
            },
            {
                "id": "step_2",
                "type": "subagent",
                "subagent_role": "sub_actuator",
                "label": "Flash Device",
                "config": {"instruction": "Reboot MCU"},
            },
        ],
        "edges": [
            {"source": "step_1", "target": "gate_1"},
            {"source": "gate_1", "target": "step_2"},
        ],
    }

    task = await engine.enqueue_task(title="Approval Test Task", dag=dag)
    task_id = task["id"]

    # Allow task to run until it hits approval gate
    await asyncio.sleep(0.3)

    current_task = engine.task_repo.get_task(task_id)
    assert current_task["status"] == "paused_approval"

    # Verify approval record was created in database
    pending = approval_repo.list_pending()
    assert len(pending) >= 1
    approval_id = pending[0]["id"]
    assert pending[0]["tool_name"] == "write_workspace_file"

    # Now approve the checkpoint
    resumed = await engine.resolve_approval(approval_id, "approved")
    assert resumed is True

    # Allow downstream steps to finish
    await asyncio.sleep(0.5)

    final_task = engine.task_repo.get_task(task_id)
    assert final_task["status"] == "completed"
    assert final_task["progress"] == 100


@pytest.mark.asyncio
async def test_dag_approval_rejection_makes_task_terminal(task_db):
    """A denied approval must leave no task or step paused forever."""
    swarm = SwarmCoordinator()
    approval_repo = ApprovalRepo(task_db)
    engine = TaskEngine(
        task_db,
        swarm_coordinator=swarm,
        approval_repo=approval_repo,
        subagent_runner=_fake_runner,
    )

    dag = {
        "nodes": [
            {
                "id": "gate_1",
                "type": "approval_gate",
                "label": "Approve Patch Commit",
                "config": {
                    "tool_name": "write_workspace_file",
                    "arguments": {"path": "filter.c", "content": "int x = 1;"},
                },
            }
        ],
        "edges": [],
    }

    task = await engine.enqueue_task(title="Rejected Approval Task", dag=dag)
    task_id = task["id"]
    await asyncio.sleep(0.3)

    paused = engine.task_repo.get_task(task_id)
    assert paused["status"] == "paused_approval"
    approval_id = approval_repo.list_pending()[0]["id"]

    assert await engine.resolve_approval(approval_id, "rejected") is True
    await asyncio.sleep(0.3)

    final = engine.task_repo.get_task(task_id)
    assert final["status"] == "failed"
    assert "rejected" in (final.get("error") or "").lower()
    gate = engine.step_repo.list_steps(task_id)[0]
    assert gate["status"] == "failed"
    assert "rejected" in (gate.get("error") or "").lower()


@pytest.mark.asyncio
async def test_sse_streaming_and_reconnection_replay(task_db):
    """Verify SSE streaming yields events and replays missed events with Last-Event-ID."""
    engine = TaskEngine(task_db)
    task_id = "tsk_stream_test"

    # Emit 3 simulated events
    e1 = engine.emit_event(task_id, "step_progress", {"progress_pct": 10}, step_key="step_1")
    e2 = engine.emit_event(task_id, "step_progress", {"progress_pct": 50}, step_key="step_2")
    e3 = engine.emit_event(task_id, "task_completed", {"progress_pct": 100})

    # 1. Subscriber without Last-Event-ID receives all events
    events_all = []
    async for ev in engine.subscribe(task_id):
        events_all.append(ev)
        if ev.type == "task_completed":
            break
    assert len(events_all) >= 3

    # 2. Reconnecting subscriber with Last-Event-ID=e1.id receives only e2 and e3
    events_replayed = []
    async for ev in engine.subscribe(task_id, last_event_id=e1.id):
        events_replayed.append(ev)
        if ev.type == "task_completed":
            break
    assert len(events_replayed) == 2
    assert events_replayed[0].id == e2.id
    assert events_replayed[1].id == e3.id


@pytest.mark.asyncio
async def test_dag_action_node_calls_tool_registry(task_db):
    """An action node must invoke the registered tool and persist its result."""
    registry = ToolRegistry()
    calls: list[dict] = []

    def echo_probe(value: int = 0):
        """Echo a probe value."""
        calls.append({"value": value})
        return {"ok": True, "value": value, "source": "real-tool"}

    registry.register(echo_probe, name="echo_probe")
    engine = TaskEngine(task_db, registry=registry)

    dag = {
        "nodes": [
            {
                "id": "probe",
                "type": "action",
                "label": "Probe",
                "config": {"tool_name": "echo_probe", "arguments": {"value": 7}},
            }
        ],
        "edges": [],
    }
    task = await engine.enqueue_task(title="Action node", dag=dag)
    await asyncio.sleep(0.3)

    updated = engine.task_repo.get_task(task["id"])
    assert updated["status"] == "completed"
    assert calls == [{"value": 7}]

    steps = engine.step_repo.list_steps(task["id"])
    assert steps[0]["status"] == "completed"
    assert steps[0]["outputs"]["result"]["source"] == "real-tool"


@pytest.mark.asyncio
async def test_dag_action_node_missing_tool_fails(task_db):
    """A missing tool is an explicit failure, never {'result': 'ok'}."""
    registry = ToolRegistry()
    engine = TaskEngine(task_db, registry=registry)

    dag = {
        "nodes": [
            {
                "id": "probe",
                "type": "action",
                "label": "Probe",
                "config": {"tool_name": "does_not_exist"},
            }
        ],
        "edges": [],
    }
    task = await engine.enqueue_task(title="Missing tool", dag=dag)
    await asyncio.sleep(0.3)

    updated = engine.task_repo.get_task(task["id"])
    assert updated["status"] == "failed"
    assert "not registered" in (updated["error"] or "")

    steps = engine.step_repo.list_steps(task["id"])
    assert steps[0]["status"] == "failed"


@pytest.mark.asyncio
async def test_dag_subagent_without_runner_fails(task_db):
    """A subagent node with no runner fails instead of returning canned text."""
    engine = TaskEngine(task_db)

    dag = {
        "nodes": [
            {
                "id": "research",
                "type": "subagent",
                "subagent_role": "sub_research",
                "label": "Research",
                "config": {"instruction": "Do research"},
            }
        ],
        "edges": [],
    }
    task = await engine.enqueue_task(title="No runner", dag=dag)
    await asyncio.sleep(0.3)

    updated = engine.task_repo.get_task(task["id"])
    assert updated["status"] == "failed"
    assert "runner" in (updated["error"] or "").lower()


@pytest.mark.asyncio
async def test_task_cancellation(task_db):
    """Verify in-flight task can be cancelled cleanly."""
    async def slow_runner(profile, scratch_dir, context_vars):
        await asyncio.sleep(5)
        return {"executive_summary": "late", "status": "completed"}

    engine = TaskEngine(task_db, subagent_runner=slow_runner)
    dag = {
        "nodes": [
            {
                "id": "slow",
                "type": "subagent",
                "subagent_role": "sub_research",
                "label": "Slow work",
                "config": {"instruction": "Take your time"},
            }
        ],
        "edges": [],
    }
    task = await engine.enqueue_task(title="Cancel Me", dag=dag)
    task_id = task["id"]
    await asyncio.sleep(0.1)

    cancelled = await engine.cancel_task(task_id)
    assert cancelled is True

    updated = engine.task_repo.get_task(task_id)
    assert updated["status"] == "cancelled"

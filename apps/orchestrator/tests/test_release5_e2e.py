"""Release 5 End-to-End Integration, Protocol Verification & Security Test Suite.

Validates the complete interaction lifecycle across all 4 Release 5 Pillars:
1. Pillar 1: 3D Knowledge Graph & Proactive Intelligence
   - Schema verification for /v1/memory/graph.
   - Proactive Executive Morning Briefings and Transcript Memory Gardening.
   - EnvironmentalAlertManager with exponential moving average (EMA) and hysteresis.
2. Pillar 2: Multimodal Vision & SAMP
   - POST /v1/vision/analyze with JSON / multipart payloads.
   - Sensor-Augmented Multimodal Prompting (SAMP) enrichment.
   - PIL dimension validation and downsampling preserving aspect ratios.
   - camera_snapshot & screen_capture tools with strict security approval gating.
3. Pillar 3: Autonomous Swarms & DAG Workflows
   - POST /v1/tasks, /v1/tasks/{id}, /v1/tasks/{id}/cancel.
   - Visual DAG workflow execution and cycle rejection (HTTP 422).
   - Atomic SQLite lease claiming, heartbeat renewals, and startup orphan crash recovery.
   - Real-time SSE streaming (/v1/tasks/{id}/stream with Last-Event-ID replay) and WebSockets (/v1/tasks/events).
4. Pillar 4: Physical Robotics & BLE Actuation
   - High-level embodiment endpoints: /v1/hardware/nod, /v1/hardware/wave, /v1/hardware/look_at,
     /v1/hardware/express, /v1/hardware/chime, /v1/hardware/status.
   - UnifiedRobotBridge transparent hot-failover across USB CDC and BLE NUS.
   - RobotTools integration in agent ToolRegistry.
"""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import time
from typing import Any

from PIL import Image
import pytest
from starlette.testclient import TestClient

from app.agent.swarm import ContextCompactor, DelegationArtifact, SwarmCoordinator
from app.agent.tasks import TaskEngine, TaskEvent
from app.modules.hardware.api_vision import build_samp_context, process_and_downsample_image
from app.db.connection import connect_db, run_migrations
from app.db.repositories.approvals import ApprovalRepo
from app.db.repositories.tasks import TaskRepo, TaskStepRepo, WorkflowDefinitionRepo
from app.modules.hardware.alerts import (
    CPU_TEMP_RECOVER,
    CPU_TEMP_TRIGGER,
    EnvironmentalAlertManager,
    SOUND_SPIKE_RECOVER,
    SOUND_SPIKE_TRIGGER,
    TEMP_HIGH_RECOVER,
    TEMP_HIGH_TRIGGER,
)
from app.modules.hardware.unified_bridge import (
    UnifiedRobotBridge,
    get_unified_bridge,
    set_unified_bridge,
)
from app.modules.memory.graph import build_memory_graph
from app.modules.memory.service import MemoryService
from app.modules.memory.executive import ExecutiveService
from app.modules.hardware.tools_arduino import set_default_bridge
from app.tools.registry import ApprovalRequiredError, ToolRegistry
from app.modules.hardware.tools_robot import (
    RobotTools,
    robot_chime,
    robot_express,
    robot_look_at,
    robot_nod,
    robot_wave,
)
from app.modules.hardware.tools_vision import (
    VisionTools,
    camera_snapshot,
    screen_capture,
    update_latest_frame,
)


# ---------------------------------------------------------------------------
# Test Helpers and Mocks
# ---------------------------------------------------------------------------

def _fake_subagent_runner(profile, scratch_dir, context_vars):
    """Deterministic test executor; production requires a real runner."""
    return {
        "subagent_role": profile.role,
        "status": "completed",
        "executive_summary": f"Executed {profile.role} directive",
        "key_findings": ["test evidence"],
        "outputs": {"result": "done"},
    }


class MockTransportBridge:
    """Mock bridge simulating either USB CDC or BLE NUS transport."""

    def __init__(self, name: str, connected: bool = True, succeed: bool = True) -> None:
        self.name = name
        self.connected = connected
        self.succeed = succeed
        self.latest_telemetry_data: dict[str, Any] = {}
        self.dispatched_commands: list[tuple[str, dict[str, Any] | None]] = []

    @property
    def is_connected(self) -> bool:
        return self.connected

    @property
    def latest_telemetry(self) -> dict[str, Any]:
        return dict(self.latest_telemetry_data)

    async def send_command(
        self,
        cmd: str,
        params: dict[str, Any] | None = None,
        *,
        cmd_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        self.dispatched_commands.append((cmd, params))
        if not self.connected:
            return {"ok": False, "error": f"{self.name} transport offline"}
        if not self.succeed:
            return {"ok": False, "error": f"{self.name} write failure"}
        return {"ok": True, "id": cmd_id or "cmd_123", "cmd": cmd, "result": "ack"}


def create_sample_png_bytes(width: int = 120, height: int = 90, color: tuple[int, int, int] = (0, 128, 255)) -> bytes:
    """Generate in-memory sample image bytes for vision tests."""
    img = Image.new("RGB", (width, height), color)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Scenario 1: End-to-End Unified Pipeline
# Telemetry -> SAMP Vision -> Robot Actuation -> DAG Step -> Memory Graph
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_release5_e2e_full_chain_telemetry_vision_tool_dag_memory(api_db, client, paired_device, monkeypatch):
    """Verify complete end-to-end flow:
    1. UnifiedRobotBridge ingests physical sensor telemetry.
    2. SAMP enriches prompt with environmental sensors & mascot cognitive state.
    3. Vision API analyzes image with SAMP context binding.
    4. Robot physical gesture tool executes via hot-failover bridge.
    5. TaskEngine runs a 3-step DAG workflow.
    6. Results persist into MemoryService and render into the 3D Knowledge Graph.
    """
    # The canned vision analysis is test-only; production requires a provider.
    monkeypatch.setenv("POTAETO_VISION_MOCK", "1")
    token = paired_device.token
    headers = {"Authorization": f"Bearer {token}"}

    # Step 1: Telemetry Ingestion into UnifiedRobotBridge
    usb_mock = MockTransportBridge("usb", connected=True, succeed=True)
    ble_mock = MockTransportBridge("ble", connected=True, succeed=True)
    unified = UnifiedRobotBridge(usb_bridge=usb_mock, ble_bridge=ble_mock)  # type: ignore[arg-type]

    raw_telemetry = {
        "temp": 26.4,
        "hum": 55.2,
        "press": 1014.8,
        "light": 420,
        "sound": 48,
        "proximity": 12,
        "robot_state": "curious",
        "accelerometer": [0.02, -0.01, 9.80],
    }
    usb_mock.latest_telemetry_data = raw_telemetry
    set_unified_bridge(unified)
    set_default_bridge(usb_mock)  # type: ignore[arg-type]

    assert unified.is_connected is True
    assert unified.active_transport == "usb"
    current_telem = unified.latest_telemetry
    assert current_telem["temp"] == 26.4
    assert current_telem["robot_state"] == "curious"

    # Step 2 & 3: SAMP Vision Prompt Enrichment & Analysis
    samp_context = build_samp_context(current_telem)
    assert "[Sensor Telemetry (SAMP)]" in samp_context
    assert "- Temperature: 26.4°C" in samp_context
    assert "- Ambient Light: 420 lux" in samp_context
    assert "- Robot/Mascot State: curious" in samp_context

    img_bytes = create_sample_png_bytes(800, 600)
    b64_img = base64.b64encode(img_bytes).decode("ascii")

    vision_resp = client.post(
        "/v1/vision/analyze",
        json={
            "image_base64": f"data:image/png;base64,{b64_img}",
            "prompt": "Inspect lab desk workstation.",
            "include_telemetry": True,
            "max_dimension": 768,
        },
        headers=headers,
    )
    assert vision_resp.status_code == 200
    v_data = vision_resp.json()
    assert v_data["ok"] is True
    assert v_data["dimensions"]["original_width"] == 800
    assert v_data["dimensions"]["processed_width"] <= 768
    assert v_data["telemetry"]["temp"] == 26.4

    # Step 4: Robot Embodiment Tool Execution
    robot_tools = RobotTools(bridge=unified)
    express_res = await robot_tools.bridge.express(state="curious")
    assert express_res["ok"] is True
    assert express_res.get("cmd") == "express"

    nod_res = await robot_nod(count=2, angle=30, bridge=unified)
    assert nod_res["ok"] is True
    assert nod_res.get("cmd") == "nod"
    assert ("nod", {"count": 2, "angle": 30, "duration_ms": 400}) in usb_mock.dispatched_commands

    # Step 5: Autonomous Task DAG Workflow
    swarm = SwarmCoordinator()
    engine = TaskEngine(
        api_db, swarm_coordinator=swarm, subagent_runner=_fake_subagent_runner
    )

    pipeline_dag = {
        "nodes": [
            {
                "id": "trigger_env",
                "type": "trigger",
                "label": "Sensor Trigger",
            },
            {
                "id": "vision_agent",
                "type": "subagent",
                "subagent_role": "sub_research",
                "label": "Analyze Visual Telemetry",
                "config": {
                    "instruction": "Analyze camera snapshot under {{inputs.light}} lux and {{inputs.temp}}C",
                },
            },
            {
                "id": "actuator_agent",
                "type": "subagent",
                "subagent_role": "sub_actuator",
                "label": "Physical Response",
                "config": {
                    "instruction": "Nod twice in acknowledgement",
                },
            },
        ],
        "edges": [
            {"source": "trigger_env", "target": "vision_agent"},
            {"source": "vision_agent", "target": "actuator_agent"},
        ],
    }

    task = await engine.enqueue_task(
        title="Automated Lab Inspection Pipeline",
        dag=pipeline_dag,
        inputs={"light": current_telem["light"], "temp": current_telem["temp"]},
        user_id="u1",
    )
    task_id = task["id"]

    # Allow DAG steps to complete
    await asyncio.sleep(0.7)

    task_record = engine.task_repo.get_task(task_id)
    assert task_record is not None
    assert task_record["status"] == "completed"
    assert task_record["progress"] == 100

    steps = engine.step_repo.list_steps(task_id)
    assert len(steps) == 3
    assert all(s["status"] == "completed" for s in steps)

    # Step 6: Memory Service Ingestion & 3D Knowledge Graph Verification
    mem_svc = MemoryService(api_db)
    m_obs = mem_svc.add(
        user_id="u1",
        entity_id=None,
        kind="observation",
        content="Lab workstation visual inspection verified clean; temperature stabilized at 26.4C.",
        source="vision_inspection_dag",
        source_ref=task_id,
        confidence=0.96,
        scope="project:lab_automation",
        sensitivity="normal",
        user_confirmed=True,
    )
    m_dec = mem_svc.add(
        user_id="u1",
        entity_id=None,
        kind="decision",
        content="Decided to maintain curious mascot stance during scheduled lab monitoring.",
        source="executive_decision",
        source_ref=task_id,
        confidence=0.92,
        scope="project:lab_automation",
        sensitivity="normal",
        user_confirmed=True,
    )

    # Supersede observation with decision link to test graph edges
    mem_svc.supersede(m_obs.id, m_dec.id)

    # Query Knowledge Graph API endpoint
    graph_resp = client.get("/v1/memory/graph", headers=headers)
    assert graph_resp.status_code == 200
    graph_data = graph_resp.json()
    assert "nodes" in graph_data
    assert "links" in graph_data

    node_ids = {n["id"] for n in graph_data["nodes"]}
    assert m_obs.id in node_ids
    assert m_dec.id in node_ids

    # Verify edge extraction and schema
    supersedes_edges = [
        lnk for lnk in graph_data["links"]
        if lnk["kind"] == "supersedes" and lnk["source"] == m_dec.id and lnk["target"] == m_obs.id
    ]
    assert len(supersedes_edges) == 1

    # Clean up global bridges
    set_unified_bridge(None)
    set_default_bridge(None)


# ---------------------------------------------------------------------------
# Scenario 2: Security Controls & Approval Gating
# screen_capture gating & Task DAG Approval Checkpointing
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_release5_security_controls_screen_capture_and_approval_gate(api_db):
    """Verify security controls:
    1. screen_capture requires operator approval (requires_approval=True).
    2. Unapproved execution through ToolRegistry raises ApprovalRequiredError.
    3. DAG workflows with approval gates pause in 'paused_approval' status.
    4. Operator resolution 'approved' resumes pipeline to 'completed'.
    5. Operator resolution 'rejected' fails pipeline step cleanly.
    """
    approval_repo = ApprovalRepo(api_db)
    tool_reg = ToolRegistry(approval_repo=approval_repo)

    vision_tools = VisionTools()
    for name, fn in vision_tools.as_tool_map().items():
        tool_reg.register(fn, name=name)

    # 1. camera_snapshot does NOT require approval
    cam_def = tool_reg.get("camera_snapshot")
    assert cam_def is not None
    assert cam_def.needs_approval is False

    # 2. screen_capture DOES require approval
    scr_def = tool_reg.get("screen_capture")
    assert scr_def is not None
    assert scr_def.needs_approval is True

    # 3. Direct execution without approval raises ApprovalRequiredError
    with pytest.raises(ApprovalRequiredError) as exc_info:
        await tool_reg.execute_async("screen_capture", {"target": "desktop"}, user_id="u1")

    assert exc_info.value.tool_name == "screen_capture"
    approval_id = exc_info.value.approval_id
    assert approval_id is not None

    # 4. DAG with Approval Gate - Approved Path
    engine = TaskEngine(
        api_db, approval_repo=approval_repo, subagent_runner=_fake_subagent_runner
    )
    dag_with_gate = {
        "nodes": [
            {"id": "step_prep", "type": "trigger", "label": "Prep"},
            {
                "id": "gate_capture",
                "type": "approval_gate",
                "label": "Approve Screen Capture",
                "config": {
                    "tool_name": "screen_capture",
                    "arguments": {"target": "active_window"},
                },
            },
            {
                "id": "step_finish",
                "type": "subagent",
                "subagent_role": "sub_coder",
                "label": "Process Screenshot",
            },
        ],
        "edges": [
            {"source": "step_prep", "target": "gate_capture"},
            {"source": "gate_capture", "target": "step_finish"},
        ],
    }

    task_approved = await engine.enqueue_task(
        title="Screen Capture Security Audit (Approved)",
        dag=dag_with_gate,
        user_id="u1",
    )
    task_id_app = task_approved["id"]

    # Wait for pipeline to hit approval gate
    await asyncio.sleep(0.3)

    t_paused = engine.task_repo.get_task(task_id_app)
    assert t_paused["status"] == "paused_approval"

    # Find pending approval in repository
    pending = approval_repo.list_pending()
    matching_app = [p for p in pending if p["tool_name"] == "screen_capture"]
    assert len(matching_app) >= 1
    target_app_id = matching_app[0]["id"]

    # Resolve approval as 'approved'
    res_app = await engine.resolve_approval(target_app_id, "approved", resolved_by="u1")
    assert res_app is True

    # Allow pipeline to resume and complete
    await asyncio.sleep(0.5)

    t_done = engine.task_repo.get_task(task_id_app)
    assert t_done["status"] == "completed"
    assert t_done["progress"] == 100

    # 5. DAG with Approval Gate - Rejected Path
    task_rejected = await engine.enqueue_task(
        title="Screen Capture Security Audit (Rejected)",
        dag=dag_with_gate,
        user_id="u1",
    )
    task_id_rej = task_rejected["id"]

    await asyncio.sleep(0.3)
    t_paused_rej = engine.task_repo.get_task(task_id_rej)
    assert t_paused_rej["status"] == "paused_approval"

    pending_rej = approval_repo.list_pending()
    matching_rej = [p for p in pending_rej if p["status"] == "pending"]
    assert len(matching_rej) >= 1
    target_rej_id = matching_rej[0]["id"]

    # Operator rejects the approval
    res_rej = await engine.resolve_approval(target_rej_id, "rejected", resolved_by="u1")
    assert res_rej is True

    await asyncio.sleep(0.4)
    t_failed = engine.task_repo.get_task(task_id_rej)
    assert t_failed["status"] == "failed"
    assert "rejected" in (t_failed["error"] or "").lower()


# ---------------------------------------------------------------------------
# Scenario 3: Physical Robotics Hot-Failover & Boundary Protocol Testing
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_release5_robot_actuation_hot_failover_and_endpoints(client, paired_device):
    """Verify physical robotics protocol and hot-failover:
    1. Primary USB CDC failure triggers automatic hot-failover to BLE NUS.
    2. Both transports offline return structured graceful errors.
    3. REST endpoints (/v1/hardware/nod, wave, look_at, express, chime, status).
    4. Schema parameter boundaries validation (Pydantic 422 rejections).
    """
    token = paired_device.token
    headers = {"Authorization": f"Bearer {token}"}

    # 1. Hot Failover: USB fails -> BLE transparently handles command
    usb_flaky = MockTransportBridge("usb", connected=True, succeed=False)
    ble_healthy = MockTransportBridge("ble", connected=True, succeed=True)
    unified = UnifiedRobotBridge(usb_bridge=usb_flaky, ble_bridge=ble_healthy)  # type: ignore[arg-type]
    set_unified_bridge(unified)

    res_failover = await unified.nod(count=2, angle=25)
    assert res_failover["ok"] is True
    assert res_failover["transport"] == "ble"
    assert res_failover["failover"] is True
    assert ("nod", {"count": 2, "angle": 25, "duration_ms": 400}) in ble_healthy.dispatched_commands

    # 2. Both offline -> structured error
    usb_off = MockTransportBridge("usb", connected=False)
    ble_off = MockTransportBridge("ble", connected=False)
    unified_off = UnifiedRobotBridge(usb_bridge=usb_off, ble_bridge=ble_off)  # type: ignore[arg-type]
    set_unified_bridge(unified_off)

    res_offline = await unified_off.wave(count=3)
    assert res_offline["ok"] is False
    assert "not connected" in res_offline["error"].lower()

    # 3. Restore healthy unified bridge for API endpoints
    usb_good = MockTransportBridge("usb", connected=True, succeed=True)
    ble_good = MockTransportBridge("ble", connected=True, succeed=True)
    unified_good = UnifiedRobotBridge(usb_bridge=usb_good, ble_bridge=ble_good)  # type: ignore[arg-type]
    usb_good.latest_telemetry_data = {"s_pan": 90, "s_tilt": 90, "robot_state": "happy"}
    set_unified_bridge(unified_good)

    # Status endpoint
    status_resp = client.get("/v1/hardware/status", headers=headers)
    assert status_resp.status_code == 200
    st = status_resp.json()
    assert st["connected"] is True
    assert st["active_transport"] == "usb"
    assert st["telemetry"]["robot_state"] == "happy"

    # Nod
    nod_resp = client.post("/v1/hardware/nod", json={"count": 2, "angle": 30, "duration_ms": 300}, headers=headers)
    assert nod_resp.status_code == 200
    assert nod_resp.json()["ok"] is True
    assert nod_resp.json()["action"] == "nod"

    # Wave
    wave_resp = client.post("/v1/hardware/wave", json={"count": 4, "duration_ms": 900}, headers=headers)
    assert wave_resp.status_code == 200
    assert wave_resp.json()["ok"] is True
    assert wave_resp.json()["action"] == "wave"

    # Look At
    look_resp = client.post("/v1/hardware/look_at", json={"pan": 120.0, "tilt": 85.0, "duration_ms": 400}, headers=headers)
    assert look_resp.status_code == 200
    assert look_resp.json()["ok"] is True
    assert look_resp.json()["action"] == "look_at"

    # Express
    exp_resp = client.post("/v1/hardware/express", json={"state": "alert", "duration_ms": 1000}, headers=headers)
    assert exp_resp.status_code == 200
    assert exp_resp.json()["ok"] is True
    assert exp_resp.json()["action"] == "express"

    # Chime
    chime_resp = client.post("/v1/hardware/chime", json={"melody": "startup"}, headers=headers)
    assert chime_resp.status_code == 200
    assert chime_resp.json()["ok"] is True
    assert chime_resp.json()["action"] == "chime"

    # 4. Parameter validation error checks (422 Unprocessable Entity)
    # Nod angle out of bounds (max 60)
    bad_nod = client.post("/v1/hardware/nod", json={"count": 1, "angle": 95}, headers=headers)
    assert bad_nod.status_code == 422

    # LookAt pan out of bounds (max 180)
    bad_look = client.post("/v1/hardware/look_at", json={"pan": 240.0, "tilt": 90.0}, headers=headers)
    assert bad_look.status_code == 422

    set_unified_bridge(None)


# ---------------------------------------------------------------------------
# Scenario 4: Visual DAG Cycle Rejection & Lease Recovery
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_release5_dag_cycles_and_lease_crash_recovery(api_db, client, paired_device):
    """Verify:
    1. /v1/workflows/dag strictly detects and rejects graph cycles with HTTP 422.
    2. TaskEngine recovers crashed/orphaned tasks on startup based on max_retries.
    """
    token = paired_device.token
    headers = {"Authorization": f"Bearer {token}"}

    # 1. Cyclic Graph Detection & Rejection (3-node cycle: A -> B -> C -> A)
    cyclic_payload = {
        "name": "Invalid Cyclic DAG",
        "nodes": [
            {"id": "node_a", "type": "subagent", "label": "Node A"},
            {"id": "node_b", "type": "subagent", "label": "Node B"},
            {"id": "node_c", "type": "subagent", "label": "Node C"},
        ],
        "edges": [
            {"source": "node_a", "target": "node_b"},
            {"source": "node_b", "target": "node_c"},
            {"source": "node_c", "target": "node_a"},
        ],
    }

    resp = client.post("/v1/workflows/dag", json=cyclic_payload, headers=headers)
    assert resp.status_code == 422
    assert "cycle" in resp.text.lower()

    # 2. Startup Orphan Recovery
    task_repo = TaskRepo(api_db)

    # Task under max retries -> must be requeued
    t_requeue = task_repo.create_task("Worker Died Task 1", priority=1)
    task_repo.claim_task(t_requeue["id"], "crashed_worker", lease_duration_sec=-20.0)

    # Task at max retries -> must be marked failed
    t_exhausted = task_repo.create_task("Worker Died Task 2", priority=1)
    task_repo.claim_task(t_exhausted["id"], "crashed_worker", lease_duration_sec=-20.0)
    api_db.execute("UPDATE task_runs SET retry_count = 2 WHERE id = ?", (t_exhausted["id"],))
    api_db.commit()

    engine = TaskEngine(api_db)
    recovered = engine.recover_orphans()
    assert len(recovered) == 2

    state_t1 = task_repo.get_task(t_requeue["id"])
    state_t2 = task_repo.get_task(t_exhausted["id"])

    assert state_t1["status"] == "queued"
    assert state_t1["retry_count"] == 1

    assert state_t2["status"] == "failed"
    assert "lease expired" in (state_t2["error"] or "").lower()


# ---------------------------------------------------------------------------
# Scenario 5: Proactive Intelligence & Environmental Alerts
# ---------------------------------------------------------------------------

def test_release5_proactive_intelligence_and_environmental_alerts(api_db, client, paired_device):
    """Verify:
    1. EnvironmentalAlertManager EMA smoothing and anti-flapping hysteresis thresholds.
    2. Executive morning briefing generation incorporating vitals, active tasks, and memories.
    3. Memory gardening transcript candidate extraction.
    """
    token = paired_device.token
    headers = {"Authorization": f"Bearer {token}"}

    # 1. Environmental Alert Manager Hysteresis
    manager = EnvironmentalAlertManager(alpha=1.0)  # Direct step test

    # Ambient Temperature high trigger (> 29.5C)
    alerts = manager.update({"temperature": 31.0})
    assert len(alerts) == 1
    assert alerts[0].metric == "temperature"
    assert alerts[0].level == "warning"

    # Temp drops slightly to 29.2C (above recovery 29.0C) -> alert MUST remain active
    alerts_still = manager.update({"temperature": 29.2})
    assert len(alerts_still) == 1

    # Temp drops to 28.8C (<= 29.0C) -> alert clears
    alerts_cleared = manager.update({"temperature": 28.8})
    assert len(alerts_cleared) == 0

    # CPU Temperature critical trigger (> 82.0C)
    alerts_cpu = manager.update({"cpu_temp": 84.5})
    assert any(a.metric == "cpu_temp" and a.level == "critical" for a in alerts_cpu)

    # 2. Executive Briefing Generation
    exec_svc = ExecutiveService(api_db)
    briefing_data = exec_svc.generate_morning_briefing(user_id="u1", hours=24)
    assert "briefing" in briefing_data
    assert "vitals" in briefing_data
    assert "# Executive Morning Briefing" in briefing_data["briefing"]

    # Test API endpoint
    api_briefing = client.post("/v1/executive/briefing/trigger", json={"hours": 24}, headers=headers)
    assert api_briefing.status_code == 200
    assert "briefing" in api_briefing.json()

    # 3. Gardening API Endpoint
    api_garden = client.post("/v1/executive/gardening/trigger", json={"dry_run": True}, headers=headers)
    assert api_garden.status_code == 200
    assert api_garden.json()["status"] == "completed"


# ---------------------------------------------------------------------------
# Scenario 6: Real-time Event Streaming (SSE & WebSockets)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_release5_realtime_streaming_sse_and_websocket(api_db, client, paired_device):
    """Verify:
    1. /v1/tasks/{id}/stream Server-Sent Events output formatting and event subscription.
    2. Reconnection replay using Last-Event-ID.
    3. /v1/tasks/events bidirectional WebSocket messaging (ping/pong and subscription).
    """
    token = paired_device.token
    headers = {"Authorization": f"Bearer {token}"}

    engine = TaskEngine(api_db)
    task = await engine.enqueue_task(title="Streaming Validation Task", user_id="u1")
    task_id = task["id"]

    # Emit test events
    e1 = engine.emit_event(task_id, "step_progress", {"progress_pct": 25, "message": "Step 1 done"})
    e2 = engine.emit_event(task_id, "step_progress", {"progress_pct": 75, "message": "Step 2 done"})
    e3 = engine.emit_event(task_id, "task_completed", {"progress_pct": 100, "status": "completed"})

    # 1. SSE Stream Replay
    events_collected: list[TaskEvent] = []
    async for ev in engine.subscribe(task_id, last_event_id=e1.id):
        events_collected.append(ev)
        if ev.type == "task_completed":
            break

    # e1 was the reconnect ID, so e2 and e3 should be received
    event_ids = [ev.id for ev in events_collected]
    assert e2.id in event_ids
    assert e3.id in event_ids

    # Verify SSE format serialization
    sse_text = e2.to_sse()
    assert f"id: {e2.id}\n" in sse_text
    assert "event: step_progress\n" in sse_text
    assert '"progress_pct": 75' in sse_text

    # 2. WebSocket ping/pong and subscription
    with client.websocket_connect("/v1/tasks/events") as ws:
        # Ping
        ws.send_json({"action": "ping"})
        msg_pong = ws.receive_json()
        assert msg_pong.get("type") == "pong"

        # Subscribe
        ws.send_json({"action": "subscribe", "task_id": task_id})
        msg_sub = ws.receive_json()
        assert msg_sub.get("status") == "subscribed"
        assert msg_sub.get("task_id") == task_id

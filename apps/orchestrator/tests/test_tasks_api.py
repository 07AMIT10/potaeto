"""Tests for Tasks, Swarms, and DAG Workflows API endpoints."""

import pytest
from starlette.testclient import TestClient


def test_tasks_api_lifecycle(client: TestClient, paired_device):
    """Test full API lifecycle: create task, list, get details, and cancel."""
    token = paired_device.token
    headers = {"Authorization": f"Bearer {token}"}

    # 1. Create a task
    resp = client.post(
        "/v1/tasks",
        json={"title": "Test Task via API", "priority": 1},
        headers=headers,
    )
    assert resp.status_code == 201
    task = resp.json()
    assert task["title"] == "Test Task via API"
    task_id = task["id"]

    # 2. List tasks
    list_resp = client.get("/v1/tasks", headers=headers)
    assert list_resp.status_code == 200
    tasks = list_resp.json()
    assert any(t["id"] == task_id for t in tasks)

    # 3. Get task details
    get_resp = client.get(f"/v1/tasks/{task_id}", headers=headers)
    assert get_resp.status_code == 200
    details = get_resp.json()
    assert details["id"] == task_id
    assert "steps" in details

    # 4. Cancel task
    cancel_resp = client.post(f"/v1/tasks/{task_id}/cancel", headers=headers)
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "cancelled"


def test_swarms_api(client: TestClient, paired_device):
    """Test /v1/swarms/status and /v1/swarms/spawn with a real runner injected."""
    token = paired_device.token
    headers = {"Authorization": f"Bearer {token}"}

    # Status
    status_resp = client.get("/v1/swarms/status", headers=headers)
    assert status_resp.status_code == 200
    data = status_resp.json()
    assert data["host_concurrency"]["max_concurrency"] == 2

    async def fake_runner(profile, scratch_dir, context_vars):
        return {
            "subagent_role": profile.role,
            "status": "completed",
            "executive_summary": "runner executed",
        }

    client.app.state.swarm_runner = fake_runner

    # Spawn subagent
    spawn_resp = client.post(
        "/v1/swarms/spawn",
        json={
            "subagent_role": "sub_research",
            "instruction": "Test research directive",
        },
        headers=headers,
    )
    assert spawn_resp.status_code == 200
    artifact = spawn_resp.json()
    assert artifact["subagent_role"] == "sub_research"
    assert artifact["status"] == "completed"
    assert artifact["executive_summary"] == "runner executed"


def test_swarms_api_without_runner_is_503(client: TestClient, paired_device):
    """No configured runner must fail loudly, not fabricate an artifact."""
    token = paired_device.token
    headers = {"Authorization": f"Bearer {token}"}
    client.app.state.swarm_coordinator.runner = None
    client.app.state.swarm_runner = None

    resp = client.post(
        "/v1/swarms/spawn",
        json={"subagent_role": "sub_research", "instruction": "Anything"},
        headers=headers,
    )
    assert resp.status_code == 503
    assert "runner" in resp.text.lower()


def test_dag_workflows_api_and_cycle_rejection(client: TestClient, paired_device):
    """Test creating DAG workflows, rejecting cycles with 422, and executing."""
    token = paired_device.token
    headers = {"Authorization": f"Bearer {token}"}

    # 1. Attempt to create DAG with cycle (A -> B -> A) -> HTTP 422
    cycle_resp = client.post(
        "/v1/workflows/dag",
        json={
            "name": "Cycle DAG",
            "nodes": [
                {"id": "a", "type": "subagent", "label": "Node A", "position": {"x": 0, "y": 0}},
                {"id": "b", "type": "subagent", "label": "Node B", "position": {"x": 100, "y": 0}},
            ],
            "edges": [
                {"id": "e1", "source": "a", "target": "b"},
                {"id": "e2", "source": "b", "target": "a"},
            ],
        },
        headers=headers,
    )
    assert cycle_resp.status_code == 422
    assert "cycle" in cycle_resp.text.lower()

    # 2. Create valid DAG
    valid_resp = client.post(
        "/v1/workflows/dag",
        json={
            "name": "Valid DAG",
            "nodes": [
                {"id": "start", "type": "trigger", "label": "Trigger", "position": {"x": 0, "y": 0}},
                {"id": "step1", "type": "subagent", "label": "Step 1", "position": {"x": 100, "y": 0}},
            ],
            "edges": [{"id": "e1", "source": "start", "target": "step1"}],
        },
        headers=headers,
    )
    assert valid_resp.status_code == 200
    wf = valid_resp.json()
    wf_id = wf["id"]

    # 3. List DAG workflows
    list_resp = client.get("/v1/workflows/dag", headers=headers)
    assert list_resp.status_code == 200
    assert any(w["id"] == wf_id for w in list_resp.json())

    # 4. Execute DAG workflow
    exec_resp = client.post(f"/v1/workflows/dag/{wf_id}/execute", headers=headers)
    assert exec_resp.status_code == 200
    task = exec_resp.json()
    assert task["workflow_id"] == wf_id

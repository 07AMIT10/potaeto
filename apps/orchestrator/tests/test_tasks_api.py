"""Tests for Tasks, Swarms, and DAG Workflows API endpoints."""

import time

from starlette.testclient import TestClient

from app.providers.base import StreamEvent


class GoalProvider:
    name = "fake"

    async def stream_chat(self, request):
        if any(m.role == "tool" for m in request.messages):
            yield StreamEvent.token(
                "# Report\n\nsystem_health answered.\n\n## Summary\nHost checked."
            )
            yield StreamEvent.done("stop", usage={"prompt_tokens": 3, "completion_tokens": 4})
            return
        yield StreamEvent.tool_call_delta(0, "c1", "system_health", "{}")
        yield StreamEvent.done("tool_calls")


def _install_goal_engine(client: TestClient) -> None:
    from app.agent.tasks import TaskEngine
    from app.config import Settings

    client.app.state.task_engine = TaskEngine(
        client.app.state.db,
        provider=GoalProvider(),
        model="fake-model",
        settings=Settings(),
    )


def _wait_for_task(client: TestClient, task_id: str, headers: dict, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = client.get(f"/v1/tasks/{task_id}", headers=headers)
        assert resp.status_code == 200
        task = resp.json()
        if task["status"] in ("completed", "failed", "cancelled"):
            return task
        time.sleep(0.02)
    raise AssertionError(f"task {task_id} did not settle")



def test_goal_task_api_lifecycle(client: TestClient, paired_device):
    """POST a goal task, then read it back as a completed history entry."""
    _install_goal_engine(client)
    token = paired_device.token
    headers = {"Authorization": f"Bearer {token}"}

    resp = client.post(
        "/v1/tasks",
        json={
            "goal": "Check system health and write a short report",
            "profile": "ops",
        },
        headers=headers,
    )
    assert resp.status_code == 201
    created = resp.json()
    assert created["goal"] == "Check system health and write a short report"
    assert created["profile"] == "ops"
    assert created["autonomy"] == "read_only"
    # The title defaults to the goal when omitted.
    assert created["title"].startswith("Check system health")

    task = _wait_for_task(client, created["id"], headers)
    assert task["status"] == "completed"
    assert task["result"].startswith("Host checked")
    assert task["usage"]["tool_calls"] == 1
    assert len(task["steps"]) == 1

    history = client.get("/v1/tasks?status=all", headers=headers)
    assert history.status_code == 200
    assert any(t["id"] == created["id"] for t in history.json())


def test_goal_task_api_rejects_goal_plus_dag(client: TestClient, paired_device):
    token = paired_device.token
    headers = {"Authorization": f"Bearer {token}"}
    resp = client.post(
        "/v1/tasks",
        json={
            "goal": "Do work",
            "profile": "ops",
            "dag": {"nodes": [], "edges": []},
        },
        headers=headers,
    )
    assert resp.status_code == 422
    assert "mutually exclusive" in resp.text


def test_goal_task_api_rejects_unknown_profile(client: TestClient, paired_device):
    token = paired_device.token
    headers = {"Authorization": f"Bearer {token}"}
    resp = client.post(
        "/v1/tasks",
        json={"goal": "Do work", "profile": "root"},
        headers=headers,
    )
    assert resp.status_code == 422
    assert "unknown task profile" in resp.text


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

"""Task artifact persistence and API tests."""

from __future__ import annotations

import asyncio
import time

import pytest
from starlette.testclient import TestClient

from app.agent.tasks import TaskEngine
from app.config import Settings
from app.db.connection import connect_db, run_migrations
from app.db.repositories.tasks import (
    MAX_ARTIFACT_BYTES,
    TaskArtifactRepo,
    TaskRepo,
)
from app.providers.base import StreamEvent


class GoalProvider:
    name = "fake"

    async def stream_chat(self, request):
        if any(m.role == "tool" for m in request.messages):
            yield StreamEvent.token(
                "# Ops report\n\nReal tool evidence.\n\n## Summary\nHost is fine."
            )
            yield StreamEvent.done("stop", usage={"prompt_tokens": 2, "completion_tokens": 3})
            return
        yield StreamEvent.tool_call_delta(0, "c1", "system_health", "{}")
        yield StreamEvent.done("tool_calls")


@pytest.fixture
def task_db(tmp_path):
    conn = connect_db(tmp_path / "artifacts.db")
    run_migrations(conn)
    yield conn
    conn.close()


def test_migration_adds_task_artifact_columns_and_table(task_db):
    columns = {
        row[1] for row in task_db.execute("PRAGMA table_info(task_runs)").fetchall()
    }
    assert {"goal", "profile", "autonomy", "result", "usage_json"} <= columns

    tables = {
        row[0]
        for row in task_db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    assert "task_artifacts" in tables


def test_artifact_repository_roundtrip(task_db):
    task = TaskRepo(task_db).create_task("Artifact task", goal="g", profile="ops")
    repo = TaskArtifactRepo(task_db)

    created = repo.create_artifact(task["id"], "report.md", "# hello\n")
    assert created["size_bytes"] == len("# hello\n".encode("utf-8"))
    assert created["mime_type"] == "text/markdown"

    listed = repo.list_artifacts(task["id"])
    assert [a["name"] for a in listed] == ["report.md"]
    assert "content" not in listed[0]

    fetched = repo.get_artifact(task["id"], created["id"])
    assert fetched["content"] == "# hello\n"

    assert repo.get_artifact(task["id"], "art_missing") is None


def test_artifact_content_is_capped_at_the_v1_limit(task_db):
    task = TaskRepo(task_db).create_task("Huge", goal="g", profile="ops")
    repo = TaskArtifactRepo(task_db)
    created = repo.create_artifact(task["id"], "report.md", "x" * (MAX_ARTIFACT_BYTES + 500))
    assert created["size_bytes"] <= MAX_ARTIFACT_BYTES

    fetched = repo.get_artifact(task["id"], created["id"])
    assert fetched["content"].endswith("(truncated)")
    assert len(fetched["content"].encode("utf-8")) <= MAX_ARTIFACT_BYTES


def test_artifacts_cascade_with_the_task(task_db):
    task = TaskRepo(task_db).create_task("Cascade", goal="g", profile="ops")
    TaskArtifactRepo(task_db).create_artifact(task["id"], "report.md", "body")
    with task_db:
        task_db.execute("DELETE FROM task_runs WHERE id = ?", (task["id"],))
    assert TaskArtifactRepo(task_db).list_artifacts(task["id"]) == []


@pytest.mark.asyncio
async def test_goal_task_stores_the_markdown_artifact(task_db):
    engine = TaskEngine(
        task_db,
        provider=GoalProvider(),
        model="fake",
        settings=Settings(),
    )
    created = await engine.enqueue_task("Ops", goal="Check the host", profile="ops")

    deadline = time.time() + 5
    while time.time() < deadline:
        task = engine.task_repo.get_task(created["id"])
        if task["status"] in ("completed", "failed"):
            break
        await asyncio.sleep(0.02)

    task = engine.task_repo.get_task(created["id"])
    assert task["status"] == "completed"
    assert task["artifact_count"] == 1

    artifacts = engine.artifact_repo.list_artifacts(created["id"])
    assert len(artifacts) == 1
    assert artifacts[0]["name"] == "report.md"
    assert artifacts[0]["size_bytes"] > 0

    content = engine.artifact_repo.get_artifact(created["id"], artifacts[0]["id"])
    assert "# Ops report" in content["content"]


def _install_engine(client: TestClient) -> None:
    client.app.state.task_engine = TaskEngine(
        client.app.state.db,
        provider=GoalProvider(),
        model="fake",
        settings=Settings(),
    )


def _wait_for(client: TestClient, task_id: str, headers: dict, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = client.get(f"/v1/tasks/{task_id}", headers=headers)
        assert resp.status_code == 200
        detail = resp.json()
        if detail["status"] in ("completed", "failed", "cancelled"):
            return detail
        time.sleep(0.02)
    raise AssertionError("task did not settle")


def test_artifact_endpoints_return_content_and_metadata(client: TestClient, paired_device):
    _install_engine(client)
    headers = {"Authorization": f"Bearer {paired_device.token}"}

    created = client.post(
        "/v1/tasks",
        json={"goal": "Check the host", "profile": "ops"},
        headers=headers,
    ).json()
    detail = _wait_for(client, created["id"], headers)

    assert detail["status"] == "completed"
    assert len(detail["artifacts"]) == 1
    assert detail["artifacts"][0]["name"] == "report.md"

    listed = client.get(f"/v1/tasks/{created['id']}/artifacts", headers=headers)
    assert listed.status_code == 200
    assert listed.json()[0]["size_bytes"] > 0
    artifact_id = listed.json()[0]["id"]

    content = client.get(
        f"/v1/tasks/{created['id']}/artifacts/{artifact_id}", headers=headers
    )
    assert content.status_code == 200
    assert content.headers["content-type"].startswith("text/markdown")
    assert "attachment" in content.headers["content-disposition"]
    assert "# Ops report" in content.text

    missing = client.get(
        f"/v1/tasks/{created['id']}/artifacts/art_missing", headers=headers
    )
    assert missing.status_code == 404


def test_artifact_list_for_unknown_task_is_404(client: TestClient, paired_device):
    headers = {"Authorization": f"Bearer {paired_device.token}"}
    resp = client.get("/v1/tasks/tsk_missing/artifacts", headers=headers)
    assert resp.status_code == 404

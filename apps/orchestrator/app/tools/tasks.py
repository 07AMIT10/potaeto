"""Agent-facing tools for starting and checking real background tasks.

Only registered when a :class:`~app.agent.tasks.TaskEngine` is available, so
the model can never call a tool that is not backed by a real engine.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.agent.tasks import TaskEngine


class TaskTools:
    """Thin, read-only wrapper over the task engine for chat/voice."""

    def __init__(self, engine: "TaskEngine") -> None:
        self.engine = engine

    async def start_task(
        self,
        goal: str,
        profile: str = "ops",
        title: str | None = None,
        user_id: str = "local-user",
    ) -> dict[str, Any]:
        """Start a read-only background task; returns its id immediately."""
        resolved_title = (title or goal).strip()[:80] or "Background task"
        task = await self.engine.enqueue_task(
            resolved_title,
            goal=goal,
            profile=profile,
            autonomy="read_only",
            user_id=user_id,
        )
        return {
            "task_id": task["id"],
            "status": task["status"],
            "goal": task.get("goal"),
            "profile": task.get("profile"),
        }

    def task_status(self, task_id: str) -> dict[str, Any]:
        """Report a background task's status, result, and artifact names."""
        task = self.engine.task_repo.get_task(task_id)
        if task is None:
            return {
                "task_id": task_id,
                "status": "not_found",
                "error": f"task {task_id!r} not found",
            }
        artifacts = self.engine.artifact_repo.list_artifacts(task_id)
        return {
            "task_id": task["id"],
            "title": task["title"],
            "status": task["status"],
            "profile": task.get("profile"),
            "result": task.get("result"),
            "error": task.get("error"),
            "progress": task.get("progress"),
            "artifacts": [a["name"] for a in artifacts],
        }

    def as_tool_map(self) -> dict[str, Callable[..., Any]]:
        """Return the agent-facing tool dictionary."""
        return {
            "start_task": self.start_task,
            "task_status": self.task_status,
        }

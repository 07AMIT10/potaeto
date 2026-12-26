"""Agent-facing Polestar tools.

The chat/voice loop injects ``user_id`` (it is hidden from the model), so every
tool scopes through the repositories. Failures are returned as
``{"ok": False, "error": ..., "message": ...}`` instead of raising: a model can
recover from a bad id, but a traceback ends the turn.

Tool payloads stay compact. Goal titles and progress notes are user-authored
text, so they are returned to the model but never logged by this module, and
long fields are capped before they enter the context.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import asdict
from typing import Any, Literal

from app.modules.polestar.repo import (
    Goal,
    GoalRepo,
    Milestone,
    MilestoneRepo,
    ProgressEvent,
    ProgressRepo,
)

#: Enum values surfaced to the model as JSON-schema enums; keep them in sync
#: with ``app.modules.polestar.repo`` when the repository constants change.
Horizon = Literal["life", "10y", "5y", "3y", "1y", "quarter", "custom"]
GoalStatus = Literal["active", "paused", "achieved", "abandoned"]
GoalStatusFilter = Literal["active", "paused", "achieved", "abandoned", "all"]
ProgressSource = Literal["voice", "chat", "manual", "derived"]

AGENT_WHY_CHAR_CAP = 1_000
AGENT_NOTE_CHAR_CAP = 500


def _capped(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[:limit] + "…"


def _goal_dict(goal: Goal) -> dict[str, Any]:
    data = asdict(goal)
    data["why"] = _capped(data["why"], AGENT_WHY_CHAR_CAP)
    return data


def _milestone_dict(milestone: Milestone) -> dict[str, Any]:
    return asdict(milestone)


def _milestone_pointer(milestone: Milestone | None) -> dict[str, Any] | None:
    if milestone is None:
        return None
    return {
        "id": milestone.id,
        "title": milestone.title,
        "due_date": milestone.due_date,
        "status": milestone.status,
    }


def _event_dict(event: ProgressEvent) -> dict[str, Any]:
    return {
        "id": event.id,
        "goal_id": event.goal_id,
        "milestone_id": event.milestone_id,
        "occurred_on": event.occurred_on,
        "delta": event.delta,
        "metric": event.metric,
        "note": _capped(event.note, AGENT_NOTE_CHAR_CAP),
        "source": event.source,
    }


def _summary_dict(summary) -> dict[str, Any]:
    return {
        "goal": _goal_dict(summary.goal),
        "progress_pct": summary.progress_pct,
        "milestone_total": summary.milestone_total,
        "milestone_done": summary.milestone_done,
        "event_count": summary.event_count,
        "last_event_on": summary.last_event_on,
        "days_remaining": summary.days_remaining,
        "next_milestone": _milestone_pointer(summary.next_milestone),
    }


def _error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": code, "message": message}


class PolestarTools:
    """Tool wrapper around the goal, milestone, and progress repositories."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.goals = GoalRepo(conn)
        self.milestones = MilestoneRepo(conn)
        self.progress = ProgressRepo(conn)

    # -- goals ---------------------------------------------------------

    def goal_create(
        self,
        user_id: str,
        title: str,
        why: str = "",
        horizon: Horizon = "1y",
        target_date: str | None = None,
        parent_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a Polestar goal after the user confirms the proposal."""
        try:
            goal = self.goals.create_goal(
                user_id,
                title=title,
                why=why,
                horizon=horizon,
                target_date=target_date,
                parent_id=parent_id,
            )
        except ValueError as exc:
            return _error("invalid_argument", str(exc))
        return {
            "ok": True,
            "goal": _goal_dict(goal),
            "message": f"Created Polestar goal {goal.id}.",
        }

    def goal_list(
        self, user_id: str, status: GoalStatusFilter = "active", limit: int = 10
    ) -> dict[str, Any]:
        """List compact goal rows with progress and the next milestone."""
        try:
            goals = self.goals.list_goals(user_id, status=status, limit=limit)
            rows = [self.goals.summary(user_id, goal.id) for goal in goals]
        except ValueError as exc:
            return _error("invalid_argument", str(exc))
        return {
            "ok": True,
            "goals": [
                {
                    "id": row.goal.id,
                    "title": row.goal.title,
                    "horizon": row.goal.horizon,
                    "status": row.goal.status,
                    "target_date": row.goal.target_date,
                    "progress_pct": row.progress_pct,
                    "next_milestone": _milestone_pointer(row.next_milestone),
                }
                for row in rows
            ],
            "count": len(rows),
        }

    def goal_get(self, user_id: str, goal_id: str) -> dict[str, Any]:
        """Return one goal with milestones and the last ten events."""
        try:
            goal = self.goals.get_goal(user_id, goal_id)
            summary = self.goals.summary(user_id, goal_id)
            milestones = self.milestones.list_milestones(user_id, goal_id)
            events = self.progress.list_progress(user_id, goal_id, limit=10)
        except LookupError as exc:
            return _error("not_found", str(exc))
        return {
            "ok": True,
            "goal": _goal_dict(goal),
            "progress_pct": summary.progress_pct,
            "days_remaining": summary.days_remaining,
            "next_milestone": _milestone_pointer(summary.next_milestone),
            "milestones": [_milestone_dict(row) for row in milestones],
            "events": [_event_dict(row) for row in events],
        }

    def goal_update(
        self,
        user_id: str,
        goal_id: str,
        title: str | None = None,
        why: str | None = None,
        horizon: Horizon | None = None,
        status: GoalStatus | None = None,
        target_date: str | None = None,
    ) -> dict[str, Any]:
        """Patch a goal; only the supplied fields change."""
        try:
            goal = self.goals.update_goal(
                user_id,
                goal_id,
                title=title,
                why=why,
                horizon=horizon,
                status=status,
                target_date=target_date,
            )
        except LookupError as exc:
            return _error("not_found", str(exc))
        except ValueError as exc:
            return _error("invalid_argument", str(exc))
        return {
            "ok": True,
            "goal": _goal_dict(goal),
            "message": f"Updated Polestar goal {goal.id}.",
        }

    # -- milestones ----------------------------------------------------

    def milestone_add(
        self,
        user_id: str,
        goal_id: str,
        title: str,
        due_date: str | None = None,
        weight: float = 1.0,
    ) -> dict[str, Any]:
        """Add a weighted milestone to an owned goal."""
        try:
            milestone = self.milestones.add_milestone(
                user_id, goal_id, title=title, due_date=due_date, weight=weight
            )
        except LookupError as exc:
            return _error("not_found", str(exc))
        except ValueError as exc:
            return _error("invalid_argument", str(exc))
        return {
            "ok": True,
            "milestone": _milestone_dict(milestone),
            "message": f"Added milestone {milestone.id}.",
        }

    def milestone_complete(
        self, user_id: str, milestone_id: str
    ) -> dict[str, Any]:
        """Mark a milestone done (idempotent)."""
        try:
            milestone = self.milestones.complete_milestone(user_id, milestone_id)
        except LookupError as exc:
            return _error("not_found", str(exc))
        return {
            "ok": True,
            "milestone": _milestone_dict(milestone),
            "message": f"Completed milestone {milestone.id}.",
        }

    # -- progress ------------------------------------------------------

    def progress_log(
        self,
        user_id: str,
        goal_id: str,
        note: str,
        occurred_on: str | None = None,
        milestone_id: str | None = None,
        delta: float = 1.0,
        metric: str | None = None,
        source: ProgressSource = "voice",
    ) -> dict[str, Any]:
        """Append a progress event using the user's own words."""
        try:
            event = self.progress.log_progress(
                user_id,
                goal_id,
                note=note,
                occurred_on=occurred_on,
                milestone_id=milestone_id,
                delta=delta,
                metric=metric,
                source=source,
            )
        except LookupError as exc:
            return _error("not_found", str(exc))
        except ValueError as exc:
            return _error("invalid_argument", str(exc))
        return {
            "ok": True,
            "event": _event_dict(event),
            "message": f"Logged progress on goal {goal_id}.",
        }

    # -- summary -------------------------------------------------------

    def goal_summary(
        self, user_id: str, goal_id: str | None = None
    ) -> dict[str, Any]:
        """Summarize one goal, or every active goal when no id is given."""
        if goal_id:
            try:
                summary = self.goals.summary(user_id, goal_id)
                events = self.progress.list_progress(user_id, goal_id, limit=5)
            except LookupError as exc:
                return _error("not_found", str(exc))
            return {
                "ok": True,
                "summary": _summary_dict(summary),
                "events": [_event_dict(row) for row in events],
            }
        goals = self.goals.list_goals(user_id, status="active")
        return {
            "ok": True,
            "goals": [
                _summary_dict(self.goals.summary(user_id, goal.id))
                for goal in goals
            ],
            "count": len(goals),
        }

    def as_tool_map(self) -> dict[str, Callable[..., Any]]:
        """Return the Polestar tool names mapped to their callables."""
        names = (
            "goal_create",
            "goal_list",
            "goal_get",
            "goal_update",
            "milestone_add",
            "milestone_complete",
            "progress_log",
            "goal_summary",
        )
        return {name: getattr(self, name) for name in names}

"""Polestar repositories: goals, weighted milestones, and the progress ledger.

Every read and write is scoped by ``user_id``; there is deliberately no
"get by id only" method. A foreign id is indistinguishable from a missing one
(:class:`LookupError`) so an API caller can never confirm that another user's
goal exists.
"""

from __future__ import annotations

import math
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from app.db.repositories.base import BaseRepo, from_row, new_id

HORIZONS = ("life", "10y", "5y", "3y", "1y", "quarter", "custom")
GOAL_STATUSES = ("active", "paused", "achieved", "abandoned")
MILESTONE_STATUSES = ("pending", "done", "missed", "cancelled")
PROGRESS_SOURCES = ("voice", "chat", "manual", "derived")

MAX_TITLE_CHARS = 300
MAX_WHY_CHARS = 4_000
MAX_NOTE_CHARS = 4_000
MAX_COLOR_CHARS = 20
MAX_ICON_CHARS = 20
MAX_METRIC_CHARS = 40
MAX_MILESTONE_WEIGHT = 1_000.0
MAX_GOAL_LIMIT = 500
MAX_PROGRESS_LIMIT = 200

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class Goal:
    id: str
    user_id: str
    title: str
    why: str
    horizon: str
    status: str
    start_date: str | None
    target_date: str | None
    achieved_at: str | None
    parent_id: str | None
    color: str | None
    icon: str | None
    created_at: str
    updated_at: str
    deleted_at: str | None


@dataclass(frozen=True)
class Milestone:
    id: str
    goal_id: str
    user_id: str
    title: str
    due_date: str | None
    status: str
    weight: float
    completed_at: str | None
    created_at: str
    updated_at: str
    deleted_at: str | None


@dataclass(frozen=True)
class ProgressEvent:
    id: str
    goal_id: str
    user_id: str
    milestone_id: str | None
    occurred_on: str
    delta: float
    metric: str | None
    note: str
    note_id: str | None
    source: str
    created_at: str


@dataclass(frozen=True)
class GoalSummary:
    """A goal plus the derived numbers the UI and agent read."""

    goal: Goal
    progress_pct: float
    milestone_total: int
    milestone_done: int
    event_count: int
    last_event_on: str | None
    days_remaining: int | None
    next_milestone: Milestone | None


@dataclass(frozen=True)
class GoalDetail:
    goal: Goal
    milestones: list[Milestone]
    events: list[ProgressEvent]
    summary: GoalSummary


@dataclass(frozen=True)
class Timeline:
    goals: list[GoalSummary]
    milestones: list[Milestone]
    events: list[ProgressEvent]


def _now() -> str:
    """Return the current UTC instant as ISO-8601 text."""
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def today() -> str:
    """Return today's UTC date as ``YYYY-MM-DD``."""
    return datetime.now(UTC).date().isoformat()


def _validate_date(value: str | None, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _DATE_RE.match(value):
        raise ValueError(f"{field} must be YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be a valid date") from exc
    return value


def _validate_choice(value: str, field: str, choices: tuple[str, ...]) -> str:
    if value not in choices:
        raise ValueError(f"{field} must be one of: {', '.join(choices)}")
    return value


def _text(value: str | None, field: str, cap: int, *, required: bool) -> str:
    if value is None:
        if required:
            raise ValueError(f"{field} is required")
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text")
    cleaned = value.strip()
    if required and not cleaned:
        raise ValueError(f"{field} is required")
    if len(cleaned) > cap:
        raise ValueError(f"{field} is limited to {cap} characters")
    return cleaned


def _optional_text(value: str | None, field: str, cap: int) -> str | None:
    if value is None:
        return None
    cleaned = _text(value, field, cap, required=False)
    return cleaned or None


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field} must be a finite number")
    return number


def _weight(value: Any) -> float:
    number = _number(value, "weight")
    if number <= 0 or number > MAX_MILESTONE_WEIGHT:
        raise ValueError(f"weight must be greater than 0 and at most {MAX_MILESTONE_WEIGHT:g}")
    return number


class GoalRepo(BaseRepo):
    """Reads and writes goals, and composes the derived summaries."""

    table = "goals"

    # -- goals ---------------------------------------------------------

    def create_goal(
        self,
        user_id: str,
        *,
        title: str,
        why: str = "",
        horizon: str = "1y",
        target_date: str | None = None,
        start_date: str | None = None,
        parent_id: str | None = None,
        color: str | None = None,
        icon: str | None = None,
    ) -> Goal:
        """Insert one goal and return it."""
        clean_title = _text(title, "title", MAX_TITLE_CHARS, required=True)
        clean_why = _text(why, "why", MAX_WHY_CHARS, required=False)
        clean_horizon = _validate_choice(horizon, "horizon", HORIZONS)
        clean_target = _validate_date(target_date, "target_date")
        clean_start = _validate_date(start_date, "start_date") or today()
        clean_color = _optional_text(color, "color", MAX_COLOR_CHARS)
        clean_icon = _optional_text(icon, "icon", MAX_ICON_CHARS)
        if parent_id is not None:
            self._require_parent(user_id, parent_id)

        goal_id = new_id("goal")
        now = _now()
        with self.write_transaction():
            self.conn.execute(
                """
                INSERT INTO goals (
                    id, user_id, title, why, horizon, status, start_date,
                    target_date, achieved_at, parent_id, color, icon,
                    created_at, updated_at, deleted_at
                ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, NULL, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    goal_id,
                    user_id,
                    clean_title,
                    clean_why,
                    clean_horizon,
                    clean_start,
                    clean_target,
                    parent_id,
                    clean_color,
                    clean_icon,
                    now,
                    now,
                ),
            )
        return self.get_goal(user_id, goal_id)

    def get_goal(self, user_id: str, goal_id: str) -> Goal:
        """Return one non-deleted goal owned by ``user_id``."""
        row = self._one(
            "SELECT * FROM goals WHERE id = ? AND user_id = ? AND deleted_at IS NULL",
            (goal_id, user_id),
        )
        if row is None:
            raise LookupError(f"goal {goal_id!r} not found")
        return from_row(Goal, row)

    def list_goals(
        self,
        user_id: str,
        *,
        status: str | None = None,
        horizon: str | None = None,
        include_achieved: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Goal]:
        """List the user's goals, soonest target first (undated last)."""
        clauses = ["user_id = ?", "deleted_at IS NULL"]
        params: list[Any] = [user_id]
        if status and status != "all":
            _validate_choice(status, "status", GOAL_STATUSES)
            clauses.append("status = ?")
            params.append(status)
        elif not status and not include_achieved:
            clauses.append("status NOT IN ('achieved', 'abandoned')")
        if horizon:
            _validate_choice(horizon, "horizon", HORIZONS)
            clauses.append("horizon = ?")
            params.append(horizon)
        query = (
            "SELECT * FROM goals WHERE "
            + " AND ".join(clauses)
            + " ORDER BY target_date IS NULL, target_date ASC, created_at DESC, id DESC"
            + " LIMIT ? OFFSET ?"
        )
        limit = max(1, min(int(limit), MAX_GOAL_LIMIT))
        params.extend([limit, max(0, int(offset))])
        return [from_row(Goal, row) for row in self._all(query, params)]

    def update_goal(
        self,
        user_id: str,
        goal_id: str,
        *,
        title: str | None = None,
        why: str | None = None,
        horizon: str | None = None,
        status: str | None = None,
        start_date: str | None = None,
        target_date: str | None = None,
        parent_id: str | None = None,
        color: str | None = None,
        icon: str | None = None,
    ) -> Goal:
        """Patch the supplied fields and bump ``updated_at``."""
        goal = self.get_goal(user_id, goal_id)
        updates: dict[str, Any] = {}
        if title is not None:
            updates["title"] = _text(title, "title", MAX_TITLE_CHARS, required=True)
        if why is not None:
            updates["why"] = _text(why, "why", MAX_WHY_CHARS, required=False)
        if horizon is not None:
            updates["horizon"] = _validate_choice(horizon, "horizon", HORIZONS)
        if status is not None:
            clean_status = _validate_choice(status, "status", GOAL_STATUSES)
            updates["status"] = clean_status
            if clean_status == "achieved":
                updates["achieved_at"] = goal.achieved_at or _now()
            else:
                updates["achieved_at"] = None
        if start_date is not None:
            updates["start_date"] = _validate_date(start_date, "start_date")
        if target_date is not None:
            updates["target_date"] = _validate_date(target_date, "target_date")
        if parent_id is not None:
            if parent_id == goal_id:
                raise ValueError("a goal cannot be its own parent")
            self._require_parent(user_id, parent_id)
            updates["parent_id"] = parent_id
        if color is not None:
            updates["color"] = _optional_text(color, "color", MAX_COLOR_CHARS)
        if icon is not None:
            updates["icon"] = _optional_text(icon, "icon", MAX_ICON_CHARS)

        assignments = [f"{column} = ?" for column in updates]
        params = list(updates.values())
        assignments.append("updated_at = ?")
        params.append(_now())
        params.extend([goal_id, user_id])
        with self.write_transaction():
            self.conn.execute(
                f"UPDATE goals SET {', '.join(assignments)} "
                "WHERE id = ? AND user_id = ? AND deleted_at IS NULL",
                params,
            )
        return self.get_goal(user_id, goal_id)

    def delete_goal(self, user_id: str, goal_id: str) -> None:
        """Soft delete a goal. Repeating the call is a no-op."""
        owns = self._one(
            "SELECT id FROM goals WHERE id = ? AND user_id = ?",
            (goal_id, user_id),
        )
        if owns is None:
            raise LookupError(f"goal {goal_id!r} not found")
        now = _now()
        with self.write_transaction():
            self.conn.execute(
                """
                UPDATE goals SET deleted_at = ?, updated_at = ?
                WHERE id = ? AND user_id = ? AND deleted_at IS NULL
                """,
                (now, now, goal_id, user_id),
            )

    def progress_pct(self, user_id: str, goal_id: str) -> float:
        """Weighted milestone completion, 0–100 (0 when there are none)."""
        self.get_goal(user_id, goal_id)
        row = self._one(
            """
            SELECT
                COALESCE(SUM(weight), 0) AS total_weight,
                COALESCE(SUM(CASE WHEN status = 'done' THEN weight ELSE 0 END), 0)
                    AS done_weight
            FROM milestones
            WHERE user_id = ? AND goal_id = ? AND deleted_at IS NULL
            """,
            (user_id, goal_id),
        )
        total = float(row["total_weight"]) if row is not None else 0.0
        if total <= 0:
            return 0.0
        done = float(row["done_weight"]) if row is not None else 0.0
        return done / total * 100.0

    def next_milestone(self, user_id: str, goal_id: str) -> Milestone | None:
        """Earliest pending milestone; undated milestones sort last."""
        self.get_goal(user_id, goal_id)
        row = self._one(
            """
            SELECT * FROM milestones
            WHERE user_id = ? AND goal_id = ? AND deleted_at IS NULL
              AND status = 'pending'
            ORDER BY due_date IS NULL, due_date ASC, created_at ASC, id ASC
            LIMIT 1
            """,
            (user_id, goal_id),
        )
        return from_row(Milestone, row) if row is not None else None

    def summary(self, user_id: str, goal_id: str) -> GoalSummary:
        """Return the goal plus progress, counts, and timing."""
        goal = self.get_goal(user_id, goal_id)
        return self._summary_for_goal(goal)

    def detail(self, user_id: str, goal_id: str) -> GoalDetail:
        """Return a goal with its milestones, recent events, and summary."""
        goal = self.get_goal(user_id, goal_id)
        milestones = self._list_milestones(user_id, goal.id)
        events = ProgressRepo(self.conn).list_progress(user_id, goal.id, limit=20)
        return GoalDetail(
            goal=goal,
            milestones=milestones,
            events=events,
            summary=self._summary_for_goal(goal),
        )

    def timeline(
        self, user_id: str, *, include_achieved: bool = False
    ) -> Timeline:
        """Goals, their milestones, and the recent ledger as one payload."""
        goals = self.list_goals(user_id, include_achieved=include_achieved)
        summaries = [self._summary_for_goal(goal) for goal in goals]
        if not goals:
            return Timeline(goals=[], milestones=[], events=[])
        goal_ids = [goal.id for goal in goals]
        placeholders = ", ".join("?" for _ in goal_ids)
        milestone_rows = self._all(
            f"""
            SELECT * FROM milestones
            WHERE user_id = ? AND deleted_at IS NULL
              AND goal_id IN ({placeholders})
            ORDER BY due_date IS NULL, due_date ASC, created_at ASC, id ASC
            """,
            [user_id, *goal_ids],
        )
        event_rows = self._all(
            f"""
            SELECT * FROM progress_events
            WHERE user_id = ? AND goal_id IN ({placeholders})
            ORDER BY occurred_on DESC, id DESC
            LIMIT 100
            """,
            [user_id, *goal_ids],
        )
        return Timeline(
            goals=summaries,
            milestones=[from_row(Milestone, row) for row in milestone_rows],
            events=[from_row(ProgressEvent, row) for row in event_rows],
        )

    # -- internals -----------------------------------------------------

    def _require_parent(self, user_id: str, parent_id: str) -> None:
        row = self._one(
            "SELECT id FROM goals WHERE id = ? AND user_id = ? AND deleted_at IS NULL",
            (parent_id, user_id),
        )
        if row is None:
            raise ValueError("parent goal not found")

    def _list_milestones(self, user_id: str, goal_id: str) -> list[Milestone]:
        rows = self._all(
            """
            SELECT * FROM milestones
            WHERE user_id = ? AND goal_id = ? AND deleted_at IS NULL
            ORDER BY due_date IS NULL, due_date ASC, created_at ASC, id ASC
            """,
            (user_id, goal_id),
        )
        return [from_row(Milestone, row) for row in rows]

    def _summary_for_goal(self, goal: Goal) -> GoalSummary:
        milestone_row = self._one(
            """
            SELECT
                COUNT(*) AS total,
                COALESCE(SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END), 0)
                    AS done,
                COALESCE(SUM(weight), 0) AS total_weight,
                COALESCE(SUM(CASE WHEN status = 'done' THEN weight ELSE 0 END), 0)
                    AS done_weight
            FROM milestones
            WHERE user_id = ? AND goal_id = ? AND deleted_at IS NULL
            """,
            (goal.user_id, goal.id),
        )
        total = int(milestone_row["total"]) if milestone_row is not None else 0
        done = int(milestone_row["done"]) if milestone_row is not None else 0
        total_weight = (
            float(milestone_row["total_weight"]) if milestone_row is not None else 0.0
        )
        done_weight = (
            float(milestone_row["done_weight"]) if milestone_row is not None else 0.0
        )
        pct = (done_weight / total_weight * 100.0) if total_weight > 0 else 0.0

        event_row = self._one(
            """
            SELECT COUNT(*) AS count, MAX(occurred_on) AS last_event_on
            FROM progress_events
            WHERE user_id = ? AND goal_id = ?
            """,
            (goal.user_id, goal.id),
        )
        event_count = int(event_row["count"]) if event_row is not None else 0
        last_event_on = event_row["last_event_on"] if event_row is not None else None

        return GoalSummary(
            goal=goal,
            progress_pct=pct,
            milestone_total=total,
            milestone_done=done,
            event_count=event_count,
            last_event_on=last_event_on,
            days_remaining=_days_remaining(goal.target_date),
            next_milestone=self.next_milestone(goal.user_id, goal.id),
        )


class MilestoneRepo(BaseRepo):
    """Milestone CRUD. Milestones are always reached through an owned goal."""

    table = "milestones"

    def add_milestone(
        self,
        user_id: str,
        goal_id: str,
        *,
        title: str,
        due_date: str | None = None,
        weight: float = 1.0,
    ) -> Milestone:
        """Add one milestone to a goal owned by ``user_id``."""
        GoalRepo(self.conn).get_goal(user_id, goal_id)
        clean_title = _text(title, "title", MAX_TITLE_CHARS, required=True)
        clean_due = _validate_date(due_date, "due_date")
        clean_weight = _weight(weight)
        milestone_id = new_id("ms")
        now = _now()
        with self.write_transaction():
            self.conn.execute(
                """
                INSERT INTO milestones (
                    id, goal_id, user_id, title, due_date, status, weight,
                    completed_at, created_at, updated_at, deleted_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?, NULL, ?, ?, NULL)
                """,
                (
                    milestone_id,
                    goal_id,
                    user_id,
                    clean_title,
                    clean_due,
                    clean_weight,
                    now,
                    now,
                ),
            )
        return self.get_milestone(user_id, milestone_id)

    def get_milestone(self, user_id: str, milestone_id: str) -> Milestone:
        """Return one non-deleted milestone owned by ``user_id``."""
        row = self._one(
            "SELECT * FROM milestones "
            "WHERE id = ? AND user_id = ? AND deleted_at IS NULL",
            (milestone_id, user_id),
        )
        if row is None:
            raise LookupError(f"milestone {milestone_id!r} not found")
        return from_row(Milestone, row)

    def list_milestones(self, user_id: str, goal_id: str) -> list[Milestone]:
        """List a goal's non-deleted milestones in due-date order."""
        goals = GoalRepo(self.conn)
        goals.get_goal(user_id, goal_id)
        return goals._list_milestones(user_id, goal_id)

    def update_milestone(
        self,
        user_id: str,
        milestone_id: str,
        *,
        title: str | None = None,
        due_date: str | None = None,
        weight: float | None = None,
        status: str | None = None,
    ) -> Milestone:
        """Patch the supplied milestone fields."""
        milestone = self.get_milestone(user_id, milestone_id)
        updates: dict[str, Any] = {}
        if title is not None:
            updates["title"] = _text(title, "title", MAX_TITLE_CHARS, required=True)
        if due_date is not None:
            updates["due_date"] = _validate_date(due_date, "due_date")
        if weight is not None:
            updates["weight"] = _weight(weight)
        if status is not None:
            clean_status = _validate_choice(status, "status", MILESTONE_STATUSES)
            updates["status"] = clean_status
            if clean_status == "done":
                updates["completed_at"] = milestone.completed_at or _now()
            else:
                updates["completed_at"] = None

        assignments = [f"{column} = ?" for column in updates]
        params = list(updates.values())
        assignments.append("updated_at = ?")
        params.append(_now())
        params.extend([milestone_id, user_id])
        with self.write_transaction():
            self.conn.execute(
                f"UPDATE milestones SET {', '.join(assignments)} "
                "WHERE id = ? AND user_id = ? AND deleted_at IS NULL",
                params,
            )
        return self.get_milestone(user_id, milestone_id)

    def complete_milestone(self, user_id: str, milestone_id: str) -> Milestone:
        """Mark a milestone done. Completing it twice keeps the first instant."""
        milestone = self.get_milestone(user_id, milestone_id)
        if milestone.status == "done":
            return milestone
        now = _now()
        with self.write_transaction():
            self.conn.execute(
                """
                UPDATE milestones
                SET status = 'done', completed_at = ?, updated_at = ?
                WHERE id = ? AND user_id = ? AND deleted_at IS NULL
                """,
                (now, now, milestone_id, user_id),
            )
        return self.get_milestone(user_id, milestone_id)

    def delete_milestone(self, user_id: str, milestone_id: str) -> None:
        """Soft delete a milestone owned by ``user_id``."""
        self.get_milestone(user_id, milestone_id)
        now = _now()
        with self.write_transaction():
            self.conn.execute(
                """
                UPDATE milestones SET deleted_at = ?, updated_at = ?
                WHERE id = ? AND user_id = ? AND deleted_at IS NULL
                """,
                (now, now, milestone_id, user_id),
            )

    def due_within(
        self, user_id: str, *, days: int = 7, include_overdue: bool = False
    ) -> list[Milestone]:
        """Pending milestones due in the next ``days`` days (user-wide)."""
        start = today()
        end = (datetime.now(UTC).date() + timedelta(days=days)).isoformat()
        clauses = [
            "user_id = ?",
            "deleted_at IS NULL",
            "status = 'pending'",
            "due_date IS NOT NULL",
            "due_date <= ?",
        ]
        params: list[Any] = [user_id, end]
        if not include_overdue:
            clauses.append("due_date >= ?")
            params.append(start)
        query = (
            "SELECT * FROM milestones WHERE "
            + " AND ".join(clauses)
            + " ORDER BY due_date ASC, created_at ASC"
        )
        return [from_row(Milestone, row) for row in self._all(query, params)]


class ProgressRepo(BaseRepo):
    """The append-only-ish progress ledger (hard deletes keep it user-owned)."""

    table = "progress_events"

    def log_progress(
        self,
        user_id: str,
        goal_id: str,
        *,
        note: str,
        occurred_on: str | None = None,
        milestone_id: str | None = None,
        delta: float = 1.0,
        metric: str | None = None,
        source: str = "manual",
        note_id: str | None = None,
    ) -> ProgressEvent:
        """Append one progress event. Completion stays an explicit action."""
        GoalRepo(self.conn).get_goal(user_id, goal_id)
        clean_note = _text(note, "note", MAX_NOTE_CHARS, required=True)
        clean_date = _validate_date(occurred_on, "occurred_on") or today()
        clean_delta = _number(delta, "delta")
        clean_metric = _optional_text(metric, "metric", MAX_METRIC_CHARS)
        clean_source = _validate_choice(source, "source", PROGRESS_SOURCES)
        if milestone_id is not None:
            row = self._one(
                """
                SELECT id FROM milestones
                WHERE id = ? AND user_id = ? AND goal_id = ? AND deleted_at IS NULL
                """,
                (milestone_id, user_id, goal_id),
            )
            if row is None:
                raise ValueError("milestone does not belong to this goal")

        event_id = new_id("pev")
        now = _now()
        with self.write_transaction():
            self.conn.execute(
                """
                INSERT INTO progress_events (
                    id, goal_id, user_id, milestone_id, occurred_on, delta,
                    metric, note, note_id, source, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    goal_id,
                    user_id,
                    milestone_id,
                    clean_date,
                    clean_delta,
                    clean_metric,
                    clean_note,
                    note_id,
                    clean_source,
                    now,
                ),
            )
        return self.get_progress(user_id, event_id)

    def get_progress(self, user_id: str, event_id: str) -> ProgressEvent:
        """Return one progress event owned by ``user_id``."""
        row = self._one(
            "SELECT * FROM progress_events WHERE id = ? AND user_id = ?",
            (event_id, user_id),
        )
        if row is None:
            raise LookupError(f"progress event {event_id!r} not found")
        return from_row(ProgressEvent, row)

    def list_progress(
        self,
        user_id: str,
        goal_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ProgressEvent]:
        """List a goal's events newest first, capped at 200 per page."""
        GoalRepo(self.conn).get_goal(user_id, goal_id)
        limit = max(1, min(int(limit), MAX_PROGRESS_LIMIT))
        rows = self._all(
            """
            SELECT * FROM progress_events
            WHERE user_id = ? AND goal_id = ?
            ORDER BY occurred_on DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            (user_id, goal_id, limit, max(0, int(offset))),
        )
        return [from_row(ProgressEvent, row) for row in rows]

    def delete_progress(self, user_id: str, event_id: str) -> None:
        """Hard delete one event the user owns."""
        with self.write_transaction():
            cursor = self.conn.execute(
                "DELETE FROM progress_events WHERE id = ? AND user_id = ?",
                (event_id, user_id),
            )
            if cursor.rowcount == 0:
                raise LookupError(f"progress event {event_id!r} not found")

    def count_since(self, user_id: str, *, days: int = 7) -> int:
        """Count the user's events in the trailing ``days`` window."""
        start = (datetime.now(UTC).date() - timedelta(days=days)).isoformat()
        value = self._scalar(
            """
            SELECT COUNT(*) FROM progress_events
            WHERE user_id = ? AND occurred_on >= ?
            """,
            (user_id, start),
        )
        return int(value or 0)


def _days_remaining(target_date: str | None) -> int | None:
    """Days from today to ``target_date``; negative means overdue."""
    if not target_date:
        return None
    try:
        target = date.fromisoformat(target_date)
    except ValueError:
        return None
    return (target - datetime.now(UTC).date()).days

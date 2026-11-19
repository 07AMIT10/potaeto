"""Repository for background task runs, granular task steps, and DAG workflow definitions."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from typing import Any

from app.db.repositories.base import BaseRepo, transaction

#: v1 artifact policy: text/markdown only, capped so one report cannot bloat the DB.
MAX_ARTIFACT_BYTES = 200 * 1024
_TRUNCATION_MARKER = "\n\n… (truncated)"


def _cap_artifact(content: str, limit: int = MAX_ARTIFACT_BYTES) -> str:
    """Trim artifact text so its UTF-8 encoding fits ``limit`` bytes."""
    encoded = content.encode("utf-8")
    if len(encoded) <= limit:
        return content
    budget = max(0, limit - len(_TRUNCATION_MARKER.encode("utf-8")))
    return encoded[:budget].decode("utf-8", errors="ignore") + _TRUNCATION_MARKER



class TaskRepo(BaseRepo):
    """Stores and coordinates asynchronous, lease-backed background task runs."""

    table = "task_runs"

    #: Columns selected for every task read. ``artifact_count`` is computed so
    #: list/detail views never need a second query per row.
    _FIELDS = """
        id, title, workflow_id, parent_task_id, user_id, conversation_id,
        status, priority, progress, lease_owner, lease_until, retry_count,
        max_retries, metadata_json, error, started_at, completed_at,
        created_at, updated_at, goal, profile, autonomy, result, usage_json,
        (SELECT COUNT(*) FROM task_artifacts a WHERE a.task_id = task_runs.id)
            AS artifact_count
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        super().__init__(conn)

    def create_task(
        self,
        title: str,
        *,
        workflow_id: str | None = None,
        parent_task_id: str | None = None,
        user_id: str = "local-user",
        conversation_id: str | None = None,
        priority: int = 1,
        metadata: dict[str, Any] | None = None,
        task_id: str | None = None,
        goal: str | None = None,
        profile: str | None = None,
        autonomy: str = "read_only",
    ) -> dict[str, Any]:
        """Insert a new queued task run."""
        tid = task_id or f"tsk_{uuid.uuid4().hex[:12]}"
        now = time.time()
        meta_json = json.dumps(metadata or {})

        with transaction(self.conn):
            self.conn.execute(
                """
                INSERT INTO task_runs (
                    id, title, workflow_id, parent_task_id, user_id, conversation_id,
                    status, priority, progress, retry_count, max_retries, metadata_json,
                    created_at, updated_at, goal, profile, autonomy, usage_json
                ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, 0, 0, 2, ?, ?, ?, ?, ?, ?, '{}')
                """,
                (
                    tid,
                    title,
                    workflow_id,
                    parent_task_id,
                    user_id,
                    conversation_id,
                    priority,
                    meta_json,
                    now,
                    now,
                    goal,
                    profile,
                    autonomy,
                ),
            )

        return self.get_task(tid) or {}

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        """Fetch a task run by id."""
        row = self._one(
            f"SELECT {self._FIELDS} FROM task_runs WHERE id = ?",
            (task_id,),
        )
        if row is None:
            return None
        return self._row_to_task(row)

    def list_tasks(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List task runs with optional status filtering.

        ``status='all'`` (or ``None``) means history: no status predicate.
        """
        query = f"SELECT {self._FIELDS} FROM task_runs WHERE 1=1"
        params: list[Any] = []
        if status and status != "all":
            query += " AND status = ?"
            params.append(status)
        if user_id:
            query += " AND user_id = ?"
            params.append(user_id)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)

        return [self._row_to_task(row) for row in self._all(query, params)]

    def set_result(
        self,
        task_id: str,
        *,
        result: str | None = None,
        usage: dict[str, Any] | None = None,
    ) -> None:
        """Persist the final result summary and usage accounting."""
        now = time.time()
        updates: list[str] = []
        params: list[Any] = []
        if result is not None:
            updates.append("result = ?")
            params.append(result)
        if usage is not None:
            updates.append("usage_json = ?")
            params.append(json.dumps(usage))
        if not updates:
            return
        updates.append("updated_at = ?")
        params.extend([now, task_id])
        with transaction(self.conn):
            self.conn.execute(
                f"UPDATE task_runs SET {', '.join(updates)} WHERE id = ?", params
            )

    def list_queued(self, limit: int = 20) -> list[dict[str, Any]]:
        """Return queued tasks ordered by priority and age (poller input)."""
        rows = self._all(
            f"""
            SELECT {self._FIELDS} FROM task_runs
            WHERE status = 'queued'
            ORDER BY priority ASC, created_at ASC
            LIMIT ?
            """,
            (limit,),
        )
        return [self._row_to_task(row) for row in rows]

    def claim_task(
        self,
        task_id: str,
        worker_id: str,
        lease_duration_sec: float = 60.0,
    ) -> bool:
        """Atomically claim a queued or expired running task with a lease."""
        now = time.time()
        lease_expiry = now + lease_duration_sec
        with transaction(self.conn):
            cursor = self.conn.execute(
                """
                UPDATE task_runs
                SET status = 'running',
                    lease_owner = ?,
                    lease_until = ?,
                    started_at = COALESCE(started_at, ?),
                    updated_at = ?
                WHERE id = ? AND (
                    status = 'queued' OR (status = 'running' AND (lease_until IS NULL OR lease_until < ?))
                )
                """,
                (worker_id, lease_expiry, now, now, task_id, now),
            )
            return cursor.rowcount > 0

    def renew_lease(
        self,
        task_id: str,
        worker_id: str,
        lease_duration_sec: float = 60.0,
    ) -> bool:
        """Extend lease for an actively running task owned by this worker."""
        now = time.time()
        lease_expiry = now + lease_duration_sec
        with transaction(self.conn):
            cursor = self.conn.execute(
                """
                UPDATE task_runs
                SET lease_until = ?,
                    updated_at = ?
                WHERE id = ? AND lease_owner = ? AND status = 'running'
                """,
                (lease_expiry, now, task_id, worker_id),
            )
            return cursor.rowcount > 0

    def update_progress(self, task_id: str, progress: int) -> None:
        """Update integer progress [0, 100]."""
        clamped = max(0, min(100, int(progress)))
        now = time.time()
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE task_runs SET progress = ?, updated_at = ? WHERE id = ?",
                (clamped, now, task_id),
            )

    def pause_task_approval(self, task_id: str) -> None:
        """Transition running task to paused_approval."""
        now = time.time()
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE task_runs SET status = 'paused_approval', updated_at = ? WHERE id = ?",
                (now, task_id),
            )

    def resume_task(self, task_id: str) -> None:
        """Resume task after approval."""
        now = time.time()
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE task_runs SET status = 'running', updated_at = ? WHERE id = ?",
                (now, task_id),
            )

    def complete_task(self, task_id: str, metadata: dict[str, Any] | None = None) -> None:
        """Mark task completed at 100% progress and clear lease."""
        now = time.time()
        with transaction(self.conn):
            if metadata:
                self.conn.execute(
                    """
                    UPDATE task_runs
                    SET status = 'completed', progress = 100, completed_at = ?, updated_at = ?,
                        lease_owner = NULL, lease_until = NULL, metadata_json = ?
                    WHERE id = ?
                    """,
                    (now, now, json.dumps(metadata), task_id),
                )
            else:
                self.conn.execute(
                    """
                    UPDATE task_runs
                    SET status = 'completed', progress = 100, completed_at = ?, updated_at = ?,
                        lease_owner = NULL, lease_until = NULL
                    WHERE id = ?
                    """,
                    (now, now, task_id),
                )

    def fail_task(self, task_id: str, error: str) -> None:
        """Mark task failed and clear lease."""
        now = time.time()
        with transaction(self.conn):
            self.conn.execute(
                """
                UPDATE task_runs
                SET status = 'failed', error = ?, completed_at = ?, updated_at = ?,
                    lease_owner = NULL, lease_until = NULL
                WHERE id = ?
                """,
                (error, now, now, task_id),
            )

    def cancel_task(self, task_id: str) -> None:
        """Cancel queued or running task."""
        now = time.time()
        with transaction(self.conn):
            self.conn.execute(
                """
                UPDATE task_runs
                SET status = 'cancelled', completed_at = ?, updated_at = ?,
                    lease_owner = NULL, lease_until = NULL
                WHERE id = ? AND status IN ('queued', 'running', 'paused_approval', 'waiting_approval')
                """,
                (now, now, task_id),
            )

    def recover_orphans(self, now: float | None = None) -> list[dict[str, Any]]:
        """Recover orphaned running tasks whose lease has expired.

        If retry_count < max_retries: requeue with incremented retry_count.
        Else: mark failed.
        """
        curr = now if now is not None else time.time()
        recovered = []
        with transaction(self.conn):
            cursor = self.conn.execute(
                """
                SELECT id, retry_count, max_retries
                FROM task_runs
                WHERE status = 'running' AND lease_until IS NOT NULL AND lease_until < ?
                """,
                (curr,),
            )
            rows = cursor.fetchall()
            for r in rows:
                tid = r[0]
                retries = r[1]
                max_retries = r[2]
                if retries < max_retries:
                    self.conn.execute(
                        """
                        UPDATE task_runs
                        SET status = 'queued',
                            retry_count = retry_count + 1,
                            lease_owner = NULL,
                            lease_until = NULL,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (curr, tid),
                    )
                    recovered.append({"id": tid, "action": "requeued", "retry_count": retries + 1})
                else:
                    self.conn.execute(
                        """
                        UPDATE task_runs
                        SET status = 'failed',
                            error = 'Host process terminated unexpectedly; lease expired',
                            lease_owner = NULL,
                            lease_until = NULL,
                            completed_at = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (curr, curr, tid),
                    )
                    recovered.append({"id": tid, "action": "failed", "error": "lease_expired"})
        return recovered

    @staticmethod
    def _row_to_task(row: tuple[Any, ...]) -> dict[str, Any]:
        data = dict(row)
        metadata = {}
        if data.get("metadata_json"):
            try:
                metadata = json.loads(data["metadata_json"])
            except Exception:
                metadata = {}
        usage: dict[str, Any] = {}
        if data.get("usage_json"):
            try:
                decoded = json.loads(data["usage_json"])
                usage = decoded if isinstance(decoded, dict) else {}
            except Exception:
                usage = {}
        return {
            "id": data["id"],
            "title": data["title"],
            "workflow_id": data["workflow_id"],
            "parent_task_id": data["parent_task_id"],
            "user_id": data["user_id"],
            "conversation_id": data["conversation_id"],
            "status": data["status"],
            "priority": data["priority"],
            "progress": data["progress"],
            "lease_owner": data["lease_owner"],
            "lease_until": data["lease_until"],
            "retry_count": data["retry_count"],
            "max_retries": data["max_retries"],
            "metadata": metadata,
            "error": data["error"],
            "started_at": data["started_at"],
            "completed_at": data["completed_at"],
            "created_at": data["created_at"],
            "updated_at": data["updated_at"],
            "goal": data["goal"],
            "profile": data["profile"],
            "autonomy": data["autonomy"],
            "result": data["result"],
            "usage": usage,
            "artifact_count": data.get("artifact_count", 0),
        }


class TaskArtifactRepo(BaseRepo):
    """Stores text/markdown deliverables produced by a task.

    Artifact bodies live in SQLite (v1 policy: local only, max 200 KB, no
    binaries). Listing returns metadata; content is fetched by id.
    """

    table = "task_artifacts"

    def create_artifact(
        self,
        task_id: str,
        name: str,
        content: str,
        *,
        mime_type: str = "text/markdown",
        artifact_id: str | None = None,
    ) -> dict[str, Any]:
        """Insert one artifact and return its metadata (without the body)."""
        aid = artifact_id or f"art_{uuid.uuid4().hex[:12]}"
        safe_name = (name or "artifact.md").strip() or "artifact.md"
        stored = _cap_artifact(content)
        size = len(stored.encode("utf-8"))
        now = time.time()
        with transaction(self.conn):
            self.conn.execute(
                """
                INSERT INTO task_artifacts (
                    id, task_id, name, mime_type, size_bytes, content, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (aid, task_id, safe_name, mime_type, size, stored, now),
            )
        return {
            "id": aid,
            "task_id": task_id,
            "name": safe_name,
            "mime_type": mime_type,
            "size_bytes": size,
            "created_at": now,
        }

    def list_artifacts(self, task_id: str) -> list[dict[str, Any]]:
        """List artifact metadata for a task, oldest first, without bodies."""
        rows = self._all(
            """
            SELECT id, task_id, name, mime_type, size_bytes, created_at
            FROM task_artifacts
            WHERE task_id = ?
            ORDER BY created_at ASC, rowid ASC
            """,
            (task_id,),
        )
        return [dict(row) for row in rows]

    def get_artifact(
        self, task_id: str, artifact_id: str
    ) -> dict[str, Any] | None:
        """Fetch one artifact including its content."""
        row = self._one(
            """
            SELECT id, task_id, name, mime_type, size_bytes, content, created_at
            FROM task_artifacts
            WHERE task_id = ? AND id = ?
            """,
            (task_id, artifact_id),
        )
        return dict(row) if row is not None else None


class TaskStepRepo(BaseRepo):
    """Stores individual node and tool executions within a task run."""

    table = "task_steps"

    def __init__(self, conn: sqlite3.Connection) -> None:
        super().__init__(conn)

    def create_step(
        self,
        task_id: str,
        node_id: str,
        *,
        step_key: str | None = None,
        subagent_role: str | None = None,
        inputs: dict[str, Any] | None = None,
        step_id: str | None = None,
    ) -> dict[str, Any]:
        """Insert a pending step."""
        sid = step_id or f"stp_{uuid.uuid4().hex[:12]}"
        inputs_json = json.dumps(inputs or {})
        with transaction(self.conn):
            self.conn.execute(
                """
                INSERT INTO task_steps (
                    id, task_id, node_id, step_key, subagent_role, status, inputs_json
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?)
                """,
                (sid, task_id, node_id, step_key or node_id, subagent_role, inputs_json),
            )
        return self.get_step(sid) or {}

    def get_step(self, step_id: str) -> dict[str, Any] | None:
        cursor = self.conn.execute(
            """
            SELECT id, task_id, node_id, step_key, subagent_role, status,
                   inputs_json, outputs_json, approval_id, retry_count,
                   started_at, completed_at, elapsed_sec, error
            FROM task_steps
            WHERE id = ?
            """,
            (step_id,),
        )
        row = cursor.fetchone()
        if not row:
            return None
        return self._row_to_step(row)

    def list_steps(self, task_id: str) -> list[dict[str, Any]]:
        cursor = self.conn.execute(
            """
            SELECT id, task_id, node_id, step_key, subagent_role, status,
                   inputs_json, outputs_json, approval_id, retry_count,
                   started_at, completed_at, elapsed_sec, error
            FROM task_steps
            WHERE task_id = ?
            ORDER BY rowid ASC
            """,
            (task_id,),
        )
        return [self._row_to_step(r) for r in cursor.fetchall()]

    def start_step(self, step_id: str) -> None:
        now = time.time()
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE task_steps SET status = 'running', started_at = ? WHERE id = ?",
                (now, step_id),
            )

    def pause_step_approval(self, step_id: str, approval_id: str) -> None:
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE task_steps SET status = 'paused_approval', approval_id = ? WHERE id = ?",
                (approval_id, step_id),
            )

    def complete_step(self, step_id: str, outputs: dict[str, Any] | None = None) -> None:
        now = time.time()
        step = self.get_step(step_id)
        started = step.get("started_at") if step else None
        elapsed = (now - started) if started else None
        outputs_json = json.dumps(outputs or {})
        with transaction(self.conn):
            self.conn.execute(
                """
                UPDATE task_steps
                SET status = 'completed', outputs_json = ?, completed_at = ?, elapsed_sec = ?
                WHERE id = ?
                """,
                (outputs_json, now, elapsed, step_id),
            )

    def fail_step(self, step_id: str, error: str) -> None:
        now = time.time()
        step = self.get_step(step_id)
        started = step.get("started_at") if step else None
        elapsed = (now - started) if started else None
        with transaction(self.conn):
            self.conn.execute(
                """
                UPDATE task_steps
                SET status = 'failed', error = ?, completed_at = ?, elapsed_sec = ?
                WHERE id = ?
                """,
                (error, now, elapsed, step_id),
            )

    def cancel_step(self, step_id: str, reason: str = "Task cancelled") -> None:
        """Mark a still-running step cancelled (e.g. the task was cancelled)."""
        now = time.time()
        step = self.get_step(step_id)
        started = step.get("started_at") if step else None
        elapsed = (now - started) if started else None
        with transaction(self.conn):
            self.conn.execute(
                """
                UPDATE task_steps
                SET status = 'cancelled', error = ?, completed_at = ?, elapsed_sec = ?
                WHERE id = ?
                """,
                (reason, now, elapsed, step_id),
            )

    @staticmethod
    def _row_to_step(row: tuple[Any, ...]) -> dict[str, Any]:
        inputs = {}
        outputs = None
        if row[6]:
            try:
                inputs = json.loads(row[6])
            except Exception:
                inputs = {}
        if row[7]:
            try:
                outputs = json.loads(row[7])
            except Exception:
                outputs = None
        return {
            "id": row[0],
            "task_id": row[1],
            "node_id": row[2],
            "step_key": row[3],
            "subagent_role": row[4],
            "status": row[5],
            "inputs": inputs,
            "outputs": outputs,
            "approval_id": row[8],
            "retry_count": row[9],
            "started_at": row[10],
            "completed_at": row[11],
            "elapsed_sec": row[12],
            "error": row[13],
        }


class WorkflowDefinitionRepo(BaseRepo):
    """Stores visual DAG workflow definitions."""

    table = "workflow_definitions"

    def __init__(self, conn: sqlite3.Connection) -> None:
        super().__init__(conn)

    def create_definition(
        self,
        name: str,
        description: str = "",
        dag: dict[str, Any] | None = None,
        *,
        enabled: bool = True,
        user_id: str = "local-user",
        workflow_id: str | None = None,
    ) -> dict[str, Any]:
        wid = workflow_id or f"wf_{uuid.uuid4().hex[:12]}"
        now = time.time()
        dag_json = json.dumps(dag or {"nodes": [], "edges": []})
        with transaction(self.conn):
            self.conn.execute(
                """
                INSERT INTO workflow_definitions (
                    id, name, description, dag_json, enabled, user_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (wid, name, description, dag_json, 1 if enabled else 0, user_id, now, now),
            )
        return self.get_definition(wid) or {}

    def get_definition(self, workflow_id: str) -> dict[str, Any] | None:
        cursor = self.conn.execute(
            """
            SELECT id, name, description, dag_json, enabled, user_id, created_at, updated_at
            FROM workflow_definitions
            WHERE id = ?
            """,
            (workflow_id,),
        )
        row = cursor.fetchone()
        if not row:
            return None
        dag = {}
        if row[3]:
            try:
                dag = json.loads(row[3])
            except Exception:
                dag = {}
        return {
            "id": row[0],
            "name": row[1],
            "description": row[2],
            "dag": dag,
            "enabled": bool(row[4]),
            "user_id": row[5],
            "created_at": row[6],
            "updated_at": row[7],
        }

    def list_definitions(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        query = "SELECT id, name, description, dag_json, enabled, user_id, created_at, updated_at FROM workflow_definitions"
        params: list[Any] = []
        if enabled_only:
            query += " WHERE enabled = 1"
        query += " ORDER BY created_at DESC"
        cursor = self.conn.execute(query, params)
        res = []
        for r in cursor.fetchall():
            dag = {}
            if r[3]:
                try:
                    dag = json.loads(r[3])
                except Exception:
                    dag = {}
            res.append({
                "id": r[0],
                "name": r[1],
                "description": r[2],
                "dag": dag,
                "enabled": bool(r[4]),
                "user_id": r[5],
                "created_at": r[6],
                "updated_at": r[7],
            })
        return res

"""Repositories for the durable audiobook import queue and its event log."""

from __future__ import annotations

import sqlite3
from typing import Any

from app.db.repositories.base import BaseRepo, dump_json, new_id


class ImportRepo(BaseRepo):
    table = "imports"

    def create(
        self,
        kind: str,
        *,
        remote_id: str | None = None,
        params: dict[str, Any] | None = None,
        user_id: str = "u_local",
    ) -> str:
        import_id = new_id("imp")
        with self.write_transaction():
            self.conn.execute(
                "INSERT INTO imports (id, user_id, kind, remote_id, params_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (import_id, user_id, kind, remote_id, dump_json(params or {})),
            )
        return import_id

    def get(self, import_id: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM imports WHERE id = ?", (import_id,))

    def claim_next(
        self, lease_owner: str, *, lease_seconds: int = 120
    ) -> sqlite3.Row | None:
        with self.write_transaction():
            row = self.conn.execute(
                "SELECT id FROM imports WHERE status = 'queued' "
                "AND next_attempt_at <= datetime('now') "
                "AND (lease_until IS NULL OR lease_until < datetime('now')) "
                # rowid is the insertion order: created_at has second precision
                # and ids are randomized within a millisecond, so ordering by
                # ``id`` would let two same-second imports be claimed out of order.
                "ORDER BY rowid LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            self.conn.execute(
                "UPDATE imports SET status = 'running', lease_owner = ?, "
                "lease_until = datetime('now', ?), attempts = attempts + 1, "
                "updated_at = datetime('now') WHERE id = ?",
                (lease_owner, f"+{int(lease_seconds)} seconds", row["id"]),
            )
            return self.get(row["id"])

    def heartbeat(
        self, import_id: str, lease_owner: str, *, lease_seconds: int = 120
    ) -> None:
        with self.write_transaction():
            self.conn.execute(
                "UPDATE imports SET lease_until = datetime('now', ?), "
                "updated_at = datetime('now') WHERE id = ? AND lease_owner = ?",
                (f"+{int(lease_seconds)} seconds", import_id, lease_owner),
            )

    def set_stage(
        self, import_id: str, stage: str, *, progress: float | None = None
    ) -> None:
        if progress is None:
            sql = "UPDATE imports SET stage = ?, updated_at = datetime('now') WHERE id = ?"
            params: tuple[Any, ...] = (stage, import_id)
        else:
            sql = (
                "UPDATE imports SET stage = ?, progress = ?, "
                "updated_at = datetime('now') WHERE id = ?"
            )
            params = (stage, max(0.0, min(100.0, progress)), import_id)
        with self.write_transaction():
            self.conn.execute(sql, params)

    def finish(
        self,
        import_id: str,
        *,
        work_id: str | None = None,
        counts: dict[str, Any] | None = None,
    ) -> None:
        with self.write_transaction():
            self.conn.execute(
                "UPDATE imports SET status = 'succeeded', stage = 'done', progress = 100, "
                "work_id = COALESCE(?, work_id), counts_json = ?, lease_owner = NULL, "
                "lease_until = NULL, updated_at = datetime('now') WHERE id = ?",
                (work_id, dump_json(counts or {}), import_id),
            )

    def fail(self, import_id: str, error: str, *, retry: bool = False) -> None:
        with self.write_transaction():
            row = self.conn.execute(
                "SELECT attempts FROM imports WHERE id = ?", (import_id,)
            ).fetchone()
            attempts = int(row["attempts"]) if row else 0
            if retry and attempts < 3:
                delay = f"+{min(2**attempts, 30)} minutes"
                self.conn.execute(
                    "UPDATE imports SET status = 'queued', stage = 'retry', error = ?, "
                    "next_attempt_at = datetime('now', ?), lease_owner = NULL, "
                    "lease_until = NULL, updated_at = datetime('now') WHERE id = ?",
                    (error, delay, import_id),
                )
            else:
                self.conn.execute(
                    "UPDATE imports SET status = 'failed', stage = 'failed', error = ?, "
                    "lease_owner = NULL, lease_until = NULL, updated_at = datetime('now') "
                    "WHERE id = ?",
                    (error, import_id),
                )

    def retry(self, import_id: str) -> bool:
        with self.write_transaction():
            cursor = self.conn.execute(
                "UPDATE imports SET status = 'queued', stage = 'queued', progress = 0, "
                "error = NULL, next_attempt_at = datetime('now'), lease_owner = NULL, "
                "lease_until = NULL, updated_at = datetime('now') "
                "WHERE id = ? AND status IN ('failed', 'cancelled')",
                (import_id,),
            )
            return cursor.rowcount > 0

    def cancel(self, import_id: str) -> None:
        with self.write_transaction():
            self.conn.execute(
                "UPDATE imports SET status = 'cancelled', stage = 'cancelled', "
                "lease_owner = NULL, lease_until = NULL, updated_at = datetime('now') "
                "WHERE id = ? AND status IN ('queued', 'running')",
                (import_id,),
            )

    def counts(self) -> dict[str, int]:
        rows = self._all(
            "SELECT status, COUNT(*) AS n FROM imports GROUP BY status"
        )
        return {str(row["status"]): int(row["n"]) for row in rows}

    def list(
        self, *, status: str | None = None, limit: int = 50, offset: int = 0
    ) -> list[sqlite3.Row]:
        if status is None:
            return self._all(
                "SELECT * FROM imports ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                (limit, offset),
            )
        return self._all(
            "SELECT * FROM imports WHERE status = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
            (status, limit, offset),
        )


class ImportEventRepo(BaseRepo):
    table = "import_events"

    def append(
        self, import_id: str, kind: str, payload: dict[str, Any] | None = None
    ) -> int:
        with self.write_transaction():
            cursor = self.conn.execute(
                "INSERT INTO import_events (import_id, kind, payload_json) VALUES (?, ?, ?)",
                (import_id, kind, dump_json(payload or {})),
            )
            return int(cursor.lastrowid)

    def after(self, import_id: str, seq: int = 0) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM import_events WHERE import_id = ? AND seq > ? ORDER BY seq",
            (import_id, seq),
        )

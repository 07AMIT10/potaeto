"""Persistence for derived media variants and the transcode job queue.

Both tables land in migration ``0014_media_variants.sql``. One repository owns
the pair because a transcode job and its variant rows are always written
together by the worker, and keeping the queue helpers beside the variant
helpers avoids a second import at every call site.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from app.db.repositories.base import BaseRepo, dump_json, new_id

VARIANT_KINDS = frozenset({"hls", "m4b"})
ACTIVE_JOB_STATUSES = ("queued", "running")


class MediaVariantRepo(BaseRepo):
    table = "media_variants"

    # -- media_variants -----------------------------------------------------

    def upsert(
        self,
        asset_id: str,
        kind: str,
        path: str,
        status: str = "pending",
        bytes: int = 0,
        duration_ms: int = 0,
        params_hash: str = "",
    ) -> str:
        """Insert a variant, or update the row with the same identity.

        The identity is ``(asset_id, kind, params_hash)``: re-rendering the same
        plan is idempotent, while a changed plan creates a new row that becomes
        the latest variant for that kind.
        """
        if kind not in VARIANT_KINDS:
            raise ValueError(f"unsupported media variant kind: {kind!r}")
        with self.write_transaction():
            row = self.conn.execute(
                "SELECT id FROM media_variants "
                "WHERE asset_id = ? AND kind = ? AND params_hash = ?",
                (asset_id, kind, params_hash),
            ).fetchone()
            if row is not None:
                variant_id = row["id"]
                self.conn.execute(
                    "UPDATE media_variants SET path = ?, status = ?, bytes = ?, "
                    "duration_ms = ?, updated_at = datetime('now') WHERE id = ?",
                    (path, status, int(bytes), int(duration_ms), variant_id),
                )
                return variant_id

            variant_id = new_id("mv")
            self.conn.execute(
                "INSERT INTO media_variants (id, asset_id, kind, path, status, "
                "bytes, duration_ms, params_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    variant_id,
                    asset_id,
                    kind,
                    path,
                    status,
                    int(bytes),
                    int(duration_ms),
                    params_hash,
                ),
            )
        return variant_id

    def get(self, variant_id: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM media_variants WHERE id = ?", (variant_id,))

    def get_for_asset(self, asset_id: str) -> dict[str, sqlite3.Row]:
        """Return the newest row per kind keyed by ``kind``."""
        rows = self._all(
            "SELECT * FROM media_variants WHERE asset_id = ? "
            "ORDER BY updated_at DESC, rowid DESC",
            (asset_id,),
        )
        variants: dict[str, sqlite3.Row] = {}
        for row in rows:
            variants.setdefault(str(row["kind"]), row)
        return variants

    def list_for_asset(self, asset_id: str) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM media_variants WHERE asset_id = ? "
            "ORDER BY kind, updated_at DESC, rowid DESC",
            (asset_id,),
        )

    def set_status(
        self,
        asset_id: str,
        kind: str,
        status: str,
        *,
        params_hash: str | None = None,
        path: str | None = None,
        bytes: int | None = None,
        duration_ms: int | None = None,
    ) -> int:
        """Update the status of matching variants; returns rows changed.

        When ``params_hash`` is ``None`` every variant of that kind for the
        asset is updated, which is what a terminal failure wants.
        """
        assignments = ["status = ?", "updated_at = datetime('now')"]
        params: list[Any] = [status]
        for column, value in (
            ("path", path),
            ("bytes", bytes),
            ("duration_ms", duration_ms),
        ):
            if value is not None:
                assignments.append(f"{column} = ?")
                params.append(value)
        clauses = ["asset_id = ?", "kind = ?"]
        params.extend([asset_id, kind])
        if params_hash is not None:
            clauses.append("params_hash = ?")
            params.append(params_hash)
        with self.write_transaction():
            cursor = self.conn.execute(
                f"UPDATE media_variants SET {', '.join(assignments)} "
                f"WHERE {' AND '.join(clauses)}",
                params,
            )
            return int(cursor.rowcount)

    # -- transcode_jobs -----------------------------------------------------

    def enqueue(
        self, asset_id: str, *, params: dict[str, Any] | None = None
    ) -> str:
        """Queue an asset once; an active job is returned instead of duplicated."""
        with self.write_transaction():
            row = self.conn.execute(
                "SELECT id FROM transcode_jobs WHERE asset_id = ? "
                "AND status IN ('queued', 'running') ORDER BY rowid LIMIT 1",
                (asset_id,),
            ).fetchone()
            if row is not None:
                return str(row["id"])

            job_id = new_id("tj")
            self.conn.execute(
                "INSERT INTO transcode_jobs (id, asset_id, params_json) "
                "VALUES (?, ?, ?)",
                (job_id, asset_id, dump_json(params or {})),
            )
        return job_id

    def get_job(self, job_id: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM transcode_jobs WHERE id = ?", (job_id,))

    def list_jobs_for_asset(self, asset_id: str) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM transcode_jobs WHERE asset_id = ? ORDER BY rowid",
            (asset_id,),
        )

    def list_jobs(
        self, *, status: str | None = None, limit: int = 50, offset: int = 0
    ) -> list[sqlite3.Row]:
        if status is None:
            return self._all(
                "SELECT * FROM transcode_jobs ORDER BY rowid LIMIT ? OFFSET ?",
                (limit, offset),
            )
        return self._all(
            "SELECT * FROM transcode_jobs WHERE status = ? "
            "ORDER BY rowid LIMIT ? OFFSET ?",
            (status, limit, offset),
        )

    def claim_next(
        self, lease_owner: str, lease_seconds: int = 900
    ) -> sqlite3.Row | None:
        """Claim the oldest job, including one whose lease has expired."""
        with self.write_transaction():
            row = self.conn.execute(
                "SELECT id FROM transcode_jobs "
                "WHERE status IN ('queued', 'running') "
                "AND (lease_until IS NULL OR lease_until < datetime('now')) "
                # rowid is insertion order; created_at has second precision.
                "ORDER BY rowid LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            self.conn.execute(
                "UPDATE transcode_jobs SET status = 'running', stage = 'running', "
                "lease_owner = ?, lease_until = datetime('now', ?), "
                "updated_at = datetime('now') WHERE id = ?",
                (lease_owner, f"+{int(lease_seconds)} seconds", row["id"]),
            )
            return self.get_job(row["id"])

    def finish(self, job_id: str) -> None:
        with self.write_transaction():
            self.conn.execute(
                "UPDATE transcode_jobs SET status = 'succeeded', stage = 'done', "
                "progress = 100, error = NULL, lease_owner = NULL, lease_until = NULL, "
                "updated_at = datetime('now') WHERE id = ?",
                (job_id,),
            )

    def fail(self, job_id: str, error: str, *, blocked: bool = False) -> None:
        status = "blocked" if blocked else "failed"
        with self.write_transaction():
            self.conn.execute(
                "UPDATE transcode_jobs SET status = ?, stage = ?, error = ?, "
                "lease_owner = NULL, lease_until = NULL, updated_at = datetime('now') "
                "WHERE id = ?",
                (status, status, error, job_id),
            )

    def fail_active_for_asset(
        self, asset_id: str, error: str, *, blocked: bool = True
    ) -> int:
        """Terminal-fail queued/running jobs for one asset (used when blocked)."""
        status = "blocked" if blocked else "failed"
        with self.write_transaction():
            cursor = self.conn.execute(
                "UPDATE transcode_jobs SET status = ?, stage = ?, error = ?, "
                "lease_owner = NULL, lease_until = NULL, updated_at = datetime('now') "
                "WHERE asset_id = ? AND status IN ('queued', 'running')",
                (status, status, error, asset_id),
            )
            return int(cursor.rowcount)

"""Repository for the thin ``papers`` registry table in ``potaeto.db``.

Heavy paper content lives in the ``papers.db`` sidecar; this table only
indexes a user's papers and their pipeline status so the library list and
polling endpoints stay fast. IDs are ULIDs (``p_...``), timestamps are
SQLite UTC text, and reads/writes go through the shared connection helpers.
"""

from __future__ import annotations

from typing import Any

from app.db.repositories.base import (
    BaseRepo,
    dump_json,
    load_json,
    new_id,
    transaction,
)

SOURCE_KINDS = frozenset({"arxiv", "pdf", "doi", "pmc", "url"})
PAPER_STATUSES = frozenset(
    {
        "queued",
        "acquiring",
        "parsing",
        "analyzing",
        "needs_calibration",
        "compiling",
        "ready",
        "failed",
    }
)
_UPDATABLE_COLUMNS = (
    "title",
    "authors_json",
    "source_kind",
    "source_ref",
    "source_url",
    "pdf_sha256",
    "status",
    "stage",
    "progress",
    "message",
    "error",
    "ir_relpath",
    "explainer_id",
    "meta_json",
)


class PaperRepo(BaseRepo):
    table = "papers"

    @staticmethod
    def _row(row: Any) -> dict[str, Any]:
        data = dict(row)
        authors = load_json(data.get("authors_json"))
        meta = load_json(data.get("meta_json"))
        data["authors"] = authors if isinstance(authors, list) else []
        data["meta"] = meta if isinstance(meta, dict) else {}
        return data

    def create(
        self,
        user_id: str,
        *,
        source_kind: str,
        source_ref: str = "",
        source_url: str = "",
        title: str = "",
        authors: list[str] | None = None,
        pdf_sha256: str | None = None,
        status: str = "queued",
        stage: str = "queued",
        progress: float = 0.0,
        message: str = "",
        meta: dict[str, Any] | None = None,
        paper_id: str | None = None,
    ) -> dict[str, Any]:
        kind = str(source_kind or "url").strip().lower()
        if kind not in SOURCE_KINDS:
            raise ValueError(f"unsupported paper source_kind: {source_kind!r}")
        if status not in PAPER_STATUSES:
            raise ValueError(f"unsupported paper status: {status!r}")
        identifier = paper_id or new_id("p")
        clean_authors = [str(a).strip() for a in (authors or []) if str(a).strip()]
        with transaction(self.conn):
            self.conn.execute(
                """
                INSERT INTO papers (
                    id, user_id, title, authors_json, source_kind, source_ref,
                    source_url, pdf_sha256, status, stage, progress, message,
                    error, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    identifier,
                    str(user_id),
                    str(title or ""),
                    dump_json(clean_authors),
                    kind,
                    str(source_ref or ""),
                    str(source_url or ""),
                    pdf_sha256,
                    status,
                    str(stage or status),
                    float(progress or 0.0),
                    str(message or ""),
                    dump_json(meta if isinstance(meta, dict) else {}),
                ),
            )
        row = self.get(identifier)
        if row is None:  # pragma: no cover - insert above guarantees a row
            raise RuntimeError(f"paper {identifier!r} was not created")
        return row

    def get(self, paper_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM papers WHERE id = ?", (str(paper_id),))
        return None if row is None else self._row(row)

    def get_for_user(self, paper_id: str, user_id: str) -> dict[str, Any] | None:
        row = self._one(
            "SELECT * FROM papers WHERE id = ? AND user_id = ?",
            (str(paper_id), str(user_id)),
        )
        return None if row is None else self._row(row)

    def list_for_user(self, user_id: str) -> list[dict[str, Any]]:
        rows = self._all(
            "SELECT * FROM papers WHERE user_id = ? "
            "ORDER BY created_at DESC, id DESC",
            (str(user_id),),
        )
        return [self._row(row) for row in rows]

    def update(self, paper_id: str, **fields: Any) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for key, value in fields.items():
            if key in ("authors", "authors_json"):
                authors = value if isinstance(value, list) else []
                values["authors_json"] = dump_json(
                    [str(a).strip() for a in authors if str(a).strip()]
                )
            elif key in ("meta", "meta_json"):
                meta = value if isinstance(value, dict) else {}
                values["meta_json"] = dump_json(meta)
            elif key in _UPDATABLE_COLUMNS:
                values[key] = value
            else:
                continue
        if "status" in values and values["status"] not in PAPER_STATUSES:
            raise ValueError(f"unsupported paper status: {values['status']!r}")
        if not values:
            return self.get(paper_id) or {}
        assignments = [f"{column} = ?" for column in values]
        assignments.append("updated_at = datetime('now')")
        params = list(values.values())
        params.append(str(paper_id))
        with transaction(self.conn):
            self.conn.execute(
                f"UPDATE papers SET {', '.join(assignments)} WHERE id = ?",
                params,
            )
        return self.get(paper_id) or {}


__all__ = ["PAPER_STATUSES", "SOURCE_KINDS", "PaperRepo"]

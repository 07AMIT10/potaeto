"""`papers.db` sidecar graph: SQLite + FTS5 + sqlite-vec + bi-temporal edges.

Heavy paper chunks, vectors, graph edges, mastery state, calibration vectors,
telemetry and explainer metadata live in a dedicated WAL SQLite database so
``potaeto.db`` stays small. All queries are scoped by ``user_id``; paper
content (Layers 0-2) is tagged ``visibility='public_paper'`` while the
personal overlay (Layer 3) is ``private_user`` and never overwritten by
re-ingest.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import secrets
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable

from app.db.connection import load_vec_extension
from app.modules.memory import (
    EMBEDDING_DIM,
    cosine_similarity,
    deserialize_float32,
    generate_embedding,
    serialize_float32,
)
from app.modules.papers import ir as ir_helpers
from app.modules.papers.settings import MASTERY_STAGES, PaperLimits

logger = logging.getLogger(__name__)

_PAPER_LAYERS = ("raw", "rhetorical", "abstracted")
_MASTERY_FIELDS = (
    "stage",
    "elo_rating",
    "fsrs_difficulty",
    "fsrs_stability",
    "last_evidence_at",
    "misconception_notes",
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS nodes (
  node_id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  paper_id TEXT,
  node_type TEXT NOT NULL,
  layer TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  content TEXT NOT NULL DEFAULT '',
  json_payload TEXT NOT NULL DEFAULT '{}',
  visibility TEXT NOT NULL DEFAULT 'private_user',
  confidence REAL NOT NULL DEFAULT 1.0,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_nodes_user_paper ON nodes(user_id, paper_id);
CREATE INDEX IF NOT EXISTS idx_nodes_user_type ON nodes(user_id, node_type);
CREATE INDEX IF NOT EXISTS idx_nodes_paper_layer ON nodes(paper_id, layer);
CREATE INDEX IF NOT EXISTS idx_nodes_user_layer ON nodes(user_id, layer);

CREATE TABLE IF NOT EXISTS edges (
  edge_id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL DEFAULT '',
  src_id TEXT NOT NULL REFERENCES nodes(node_id),
  dst_id TEXT NOT NULL REFERENCES nodes(node_id),
  rel_type TEXT NOT NULL,
  weight REAL NOT NULL DEFAULT 1.0,
  confidence REAL NOT NULL DEFAULT 1.0,
  valid_at TEXT,
  valid_to TEXT,
  created_at TEXT NOT NULL,
  expired_at TEXT,
  prov_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_edges_src_active ON edges(src_id, rel_type) WHERE expired_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_edges_dst_active ON edges(dst_id, rel_type) WHERE expired_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_edges_user ON edges(user_id, rel_type);

CREATE VIRTUAL TABLE IF NOT EXISTS nodes_fts USING fts5(
  node_id UNINDEXED,
  node_type UNINDEXED,
  title,
  content
);

CREATE TABLE IF NOT EXISTS paper_vectors (
  node_id TEXT NOT NULL,
  space TEXT NOT NULL,
  embedding BLOB NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (node_id, space)
);
CREATE INDEX IF NOT EXISTS idx_paper_vectors_space ON paper_vectors(space);

CREATE TABLE IF NOT EXISTS concept_mastery (
  user_id TEXT NOT NULL,
  concept_id TEXT NOT NULL,
  stage TEXT NOT NULL DEFAULT 'unknown',
  elo_rating REAL NOT NULL DEFAULT 1000.0,
  fsrs_difficulty REAL NOT NULL DEFAULT 5.0,
  fsrs_stability REAL NOT NULL DEFAULT 0.0,
  last_evidence_at TEXT,
  misconception_notes TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (user_id, concept_id)
);

CREATE TABLE IF NOT EXISTS paper_calibrations (
  calibration_id TEXT PRIMARY KEY,
  paper_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'in_progress',
  state_json TEXT NOT NULL DEFAULT '{}',
  vector_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_calibrations_user_paper
  ON paper_calibrations(user_id, paper_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS paper_explainers (
  explainer_id TEXT PRIMARY KEY,
  paper_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  calibration_id TEXT,
  calibration_json TEXT NOT NULL DEFAULT '{}',
  html_relpath TEXT NOT NULL,
  public_html_relpath TEXT NOT NULL DEFAULT '',
  qa_report_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_explainers_user_paper
  ON paper_explainers(user_id, paper_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS telemetry_events (
  event_id TEXT PRIMARY KEY,
  paper_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  explainer_id TEXT,
  event_type TEXT NOT NULL,
  payload_json TEXT NOT NULL DEFAULT '{}',
  processed INTEGER NOT NULL DEFAULT 0,
  processed_at TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_telemetry_pending
  ON telemetry_events(processed, created_at, event_id);

CREATE TABLE IF NOT EXISTS analogy_feedback (
  feedback_id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  paper_id TEXT NOT NULL,
  explainer_id TEXT,
  analogy_id TEXT NOT NULL,
  verdict TEXT NOT NULL,
  schema_label TEXT NOT NULL DEFAULT '',
  source_domain TEXT NOT NULL DEFAULT '',
  source_node_id TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_analogy_feedback_user
  ON analogy_feedback(user_id, paper_id, created_at DESC);
"""

_VEC_TABLES_SQL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS vec_surface USING vec0("
    "node_id TEXT PRIMARY KEY, embedding float[384])",
    "CREATE VIRTUAL TABLE IF NOT EXISTS vec_structural USING vec0("
    "node_id TEXT PRIMARY KEY, embedding float[384])",
)


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def new_event_id(prefix: str = "evt") -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    return f"{prefix}_{stamp}_{secrets.token_hex(5)}"


def _loads(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        value = json.loads(raw)
        return value if value is not None else default
    except (TypeError, ValueError):
        return default


def _dumps(value: Any) -> str:
    try:
        return json.dumps(value if value is not None else {}, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return "{}"


def _normalize_vec(vector: list[float]) -> list[float]:
    if len(vector) != EMBEDDING_DIM:
        if len(vector) > EMBEDDING_DIM:
            vector = vector[:EMBEDDING_DIM]
        else:
            vector = list(vector) + [0.0] * (EMBEDDING_DIM - len(vector))
    vector = [float(x) for x in vector]
    norm = math.sqrt(sum(x * x for x in vector))
    if norm > 0.0:
        vector = [x / norm for x in vector]
    return vector


_FTS_TOKEN_RE = re.compile(
    r"[A-Za-z0-9\u0370-\u03ff\u00b2\u00b3\u2070-\u209f]+(?:_[A-Za-z0-9\u0370-\u03ff]+)*"
)
_LINK_STOPWORDS = frozenset(
    {
        "this", "that", "with", "from", "have", "were", "when", "where", "which",
        "their", "there", "these", "those", "about", "after", "before", "under",
        "over", "into", "between", "through", "during", "while", "using", "used",
        "shows", "show", "result", "results", "paper", "model", "models", "method",
        "data", "value", "values", "high", "lower", "higher", "more", "than",
    }
)


def ensure_schema(conn: sqlite3.Connection, *, vec_ok: bool | None = None) -> bool:
    """Create tables if missing. Returns True when vec0 tables are usable."""
    conn.executescript(_SCHEMA_SQL)
    try:
        cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(telemetry_events)").fetchall()
        }
        if "attempts" not in cols:
            conn.execute(
                "ALTER TABLE telemetry_events ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
            )
        if "last_error" not in cols:
            conn.execute(
                "ALTER TABLE telemetry_events ADD COLUMN last_error TEXT"
            )
    except sqlite3.Error as exc:
        logger.debug("papers.db: telemetry_events migration skipped: %s", exc)
    if vec_ok is None:
        vec_ok = load_vec_extension(conn)
    vec_enabled = False
    if vec_ok:
        try:
            for statement in _VEC_TABLES_SQL:
                conn.execute(statement)
            vec_enabled = True
        except sqlite3.Error as exc:
            logger.debug("papers.db: vec tables unavailable: %s", exc)
            vec_enabled = False
    conn.commit()
    return vec_enabled


def connect_papers_db(path: str | Path) -> sqlite3.Connection:
    """Open the ``papers.db`` sidecar with canonical pragmas and schema."""
    raw_path = str(path)
    if raw_path != ":memory:":
        p = Path(raw_path).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        raw_path = str(p)
    conn = sqlite3.connect(raw_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    vec_ok = load_vec_extension(conn)
    ensure_schema(conn, vec_ok=vec_ok)
    return conn


class PapersGraph:
    """Knowledge graph operations over a ``papers.db`` connection."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        if self.conn.row_factory is None:
            self.conn.row_factory = sqlite3.Row
        ensure_schema(self.conn)
        self.vec_enabled = self._probe_vec()
        self._in_batch = False

    # ── infrastructure ───────────────────────────────────────────────

    def _probe_vec(self) -> bool:
        try:
            self.conn.execute("SELECT node_id FROM vec_surface LIMIT 1").fetchall()
            self.conn.execute("SELECT node_id FROM vec_structural LIMIT 1").fetchall()
            return True
        except sqlite3.Error:
            return False

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass

    def _commit(self) -> None:
        if self._in_batch:
            return
        try:
            self.conn.commit()
        except sqlite3.Error:
            pass

    # ── node helpers ─────────────────────────────────────────────────

    def _row_to_node(self, row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        data = dict(row)
        data["json_payload"] = _loads(data.get("json_payload"), {})
        try:
            data["confidence"] = float(data.get("confidence") or 0.0)
        except (TypeError, ValueError):
            data["confidence"] = 0.0
        return data

    def _row_to_edge(self, row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        data = dict(row)
        data["prov"] = _loads(data.get("prov_json"), {})
        try:
            data["weight"] = float(data.get("weight") or 0.0)
        except (TypeError, ValueError):
            data["weight"] = 0.0
        try:
            data["confidence"] = float(data.get("confidence") or 0.0)
        except (TypeError, ValueError):
            data["confidence"] = 0.0
        return data

    # ── nodes ────────────────────────────────────────────────────────

    def upsert_node(
        self,
        node_id: str,
        *,
        user_id: str,
        paper_id: str | None = None,
        node_type: str,
        layer: str,
        title: str = "",
        content: str = "",
        json_payload: Any = None,
        visibility: str = "private_user",
        confidence: float = 1.0,
    ) -> dict[str, Any]:
        node_id = str(node_id)
        now = utc_now()
        payload = (
            json_payload
            if isinstance(json_payload, str)
            else _dumps(json_payload if json_payload is not None else {})
        )
        existing = self.conn.execute(
            "SELECT created_at FROM nodes WHERE node_id = ?", (node_id,)
        ).fetchone()
        created_at = existing["created_at"] if existing else now
        if existing:
            self.conn.execute(
                """
                UPDATE nodes SET user_id = ?, paper_id = ?, node_type = ?, layer = ?,
                  title = ?, content = ?, json_payload = ?, visibility = ?,
                  confidence = ?
                WHERE node_id = ?
                """,
                (
                    user_id,
                    paper_id,
                    node_type,
                    layer,
                    str(title or ""),
                    str(content or ""),
                    payload,
                    visibility,
                    float(confidence if confidence is not None else 1.0),
                    node_id,
                ),
            )
        else:
            self.conn.execute(
                """
                INSERT INTO nodes(node_id, user_id, paper_id, node_type, layer,
                  title, content, json_payload, visibility, confidence, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    node_id,
                    user_id,
                    paper_id,
                    node_type,
                    layer,
                    str(title or ""),
                    str(content or ""),
                    payload,
                    visibility,
                    float(confidence if confidence is not None else 1.0),
                    created_at,
                ),
            )
        self.conn.execute("DELETE FROM nodes_fts WHERE node_id = ?", (node_id,))
        self.conn.execute(
            "INSERT INTO nodes_fts(node_id, node_type, title, content) VALUES (?, ?, ?, ?)",
            (node_id, node_type, str(title or ""), str(content or "")),
        )
        self._commit()
        return self.get_node(node_id) or {}

    def get_node(self, node_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM nodes WHERE node_id = ?", (str(node_id),)
        ).fetchone()
        return self._row_to_node(row) if row else None

    def list_nodes(
        self,
        *,
        user_id: str | None = None,
        paper_id: str | None = None,
        node_type: str | None = None,
        layer: str | None = None,
        visibility: str | None = None,
        limit: int = 200,
        order_by: str = "ASC",
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        if paper_id is not None:
            clauses.append("paper_id = ?")
            params.append(paper_id)
        if node_type is not None:
            clauses.append("node_type = ?")
            params.append(node_type)
        if layer is not None:
            clauses.append("layer = ?")
            params.append(layer)
        if visibility is not None:
            clauses.append("visibility = ?")
            params.append(visibility)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        direction = "DESC" if str(order_by or "ASC").strip().upper() == "DESC" else "ASC"
        try:
            lim = max(1, min(int(limit), 5000))
        except (TypeError, ValueError):
            lim = 200
        rows = self.conn.execute(
            f"SELECT * FROM nodes {where} ORDER BY created_at {direction}, node_id {direction} LIMIT ?",
            (*params, lim),
        ).fetchall()
        return [self._row_to_node(r) for r in rows]

    def delete_paper_data(self, paper_id: str, user_id: str) -> dict[str, int]:
        """Remove all nodes (all layers), edges, vectors, and records for one paper."""
        all_layers = (*_PAPER_LAYERS, "personal")
        nodes_removed = self.delete_nodes_for_paper(
            paper_id, user_id, layers=all_layers
        )
        # Prune paper_id from shared cross-paper concept nodes owned by this user.
        concept_rows = self.conn.execute(
            "SELECT node_id, json_payload FROM nodes "
            "WHERE user_id = ? AND paper_id IS NULL AND node_type = 'concept'",
            (user_id,),
        ).fetchall()
        for crow in concept_rows:
            payload = _loads(crow["json_payload"], {})
            if isinstance(payload, dict) and isinstance(payload.get("paper_ids"), list):
                if paper_id in payload["paper_ids"]:
                    updated = [p for p in payload["paper_ids"] if p != paper_id]
                    payload["paper_ids"] = updated
                    self.conn.execute(
                        "UPDATE nodes SET json_payload = ? WHERE node_id = ?",
                        (_dumps(payload), crow["node_id"]),
                    )
        cal_cur = self.conn.execute(
            "DELETE FROM paper_calibrations WHERE paper_id = ? AND user_id = ?",
            (paper_id, user_id),
        )
        exp_cur = self.conn.execute(
            "DELETE FROM paper_explainers WHERE paper_id = ? AND user_id = ?",
            (paper_id, user_id),
        )
        evt_cur = self.conn.execute(
            "DELETE FROM telemetry_events WHERE paper_id = ? AND user_id = ?",
            (paper_id, user_id),
        )
        afb_cur = self.conn.execute(
            "DELETE FROM analogy_feedback WHERE paper_id = ? AND user_id = ?",
            (paper_id, user_id),
        )
        self._commit()
        return {
            "nodes": nodes_removed,
            "calibrations": int(cal_cur.rowcount or 0),
            "explainers": int(exp_cur.rowcount or 0),
            "events": int(evt_cur.rowcount or 0),
            "feedback": int(afb_cur.rowcount or 0),
        }

    def delete_nodes_for_paper(
        self, paper_id: str, user_id: str, *, layers: Iterable[str] | None = None
    ) -> int:
        selected = tuple(layers) if layers is not None else _PAPER_LAYERS
        if not selected:
            return 0
        placeholders = ", ".join("?" for _ in selected)
        rows = self.conn.execute(
            f"SELECT node_id FROM nodes WHERE paper_id = ? AND user_id = ? "
            f"AND layer IN ({placeholders})",
            (paper_id, user_id, *selected),
        ).fetchall()
        ids = [r["node_id"] for r in rows]
        if not ids:
            return 0
        for node_id in ids:
            self.conn.execute(
                "DELETE FROM edges WHERE src_id = ? OR dst_id = ?", (node_id, node_id)
            )
            self.conn.execute("DELETE FROM nodes_fts WHERE node_id = ?", (node_id,))
            self.conn.execute("DELETE FROM paper_vectors WHERE node_id = ?", (node_id,))
            if self.vec_enabled:
                for table in ("vec_surface", "vec_structural"):
                    try:
                        self.conn.execute(f"DELETE FROM {table} WHERE node_id = ?", (node_id,))
                    except sqlite3.Error:
                        pass
            self.conn.execute("DELETE FROM nodes WHERE node_id = ?", (node_id,))
        self._commit()
        return len(ids)

    # ── vectors ──────────────────────────────────────────────────────

    def _store_vector(self, node_id: str, space: str, vector: list[float]) -> None:
        blob = serialize_float32(vector)
        now = utc_now()
        self.conn.execute(
            """
            INSERT INTO paper_vectors(node_id, space, embedding, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(node_id, space) DO UPDATE SET
              embedding = excluded.embedding, updated_at = excluded.updated_at
            """,
            (node_id, space, blob, now),
        )
        if self.vec_enabled:
            table = "vec_surface" if space == "surface" else "vec_structural"
            try:
                self.conn.execute(f"DELETE FROM {table} WHERE node_id = ?", (node_id,))
                self.conn.execute(
                    f"INSERT INTO {table}(node_id, embedding) VALUES (?, ?)",
                    (node_id, blob),
                )
            except sqlite3.Error as exc:
                logger.debug("papers.db: vector insert into %s failed: %s", table, exc)

    def index_vectors(
        self, node_id: str, surface_text: str, structural_text: str | None = None
    ) -> dict[str, Any]:
        node_id = str(node_id)
        surface = str(surface_text or "").strip() or node_id
        structural = str(structural_text or "").strip() or surface
        surface_vec = _normalize_vec(generate_embedding(surface))
        structural_vec = _normalize_vec(generate_embedding(structural))
        self._store_vector(node_id, "surface", surface_vec)
        self._store_vector(node_id, "structural", structural_vec)
        self._commit()
        return {"node_id": node_id, "spaces": ["surface", "structural"]}

    def _vector_blob(self, node_id: str, space: str) -> bytes | None:
        row = self.conn.execute(
            "SELECT embedding FROM paper_vectors WHERE node_id = ? AND space = ?",
            (node_id, space),
        ).fetchone()
        return bytes(row["embedding"]) if row and row["embedding"] is not None else None

    def _vec_query(self, space: str, query_vec: list[float], limit: int) -> list[tuple[str, float]]:
        table = "vec_surface" if space == "surface" else "vec_structural"
        if not self.vec_enabled:
            return []
        try:
            rows = self.conn.execute(
                f"SELECT node_id, distance FROM {table} WHERE embedding MATCH ? AND k = ? "
                "ORDER BY distance",
                (serialize_float32(query_vec), limit),
            ).fetchall()
        except sqlite3.Error as exc:
            logger.debug("papers.db: vec query failed on %s: %s", table, exc)
            return []
        out: list[tuple[str, float]] = []
        for row in rows:
            try:
                out.append((str(row["node_id"]), float(row["distance"])))
            except (TypeError, ValueError, KeyError):
                continue
        return out

    def _fallback_vector_query(
        self,
        space: str,
        query_vec: list[float],
        *,
        user_id: str | None,
        paper_id: str | None,
        limit: int,
    ) -> list[tuple[str, float]]:
        clauses = ["v.space = ?"]
        params: list[Any] = [space]
        if user_id is not None:
            clauses.append("n.user_id = ?")
            params.append(user_id)
        if paper_id is not None:
            clauses.append("n.paper_id = ?")
            params.append(paper_id)
        rows = self.conn.execute(
            f"SELECT v.node_id, v.embedding FROM paper_vectors v "
            f"JOIN nodes n ON n.node_id = v.node_id WHERE {' AND '.join(clauses)}",
            params,
        ).fetchall()
        scored: list[tuple[str, float]] = []
        for row in rows:
            try:
                vec = deserialize_float32(bytes(row["embedding"]))
            except (TypeError, ValueError):
                continue
            sim = cosine_similarity(query_vec, vec)
            scored.append((str(row["node_id"]), float(sim)))
        scored.sort(key=lambda item: item[1], reverse=True)
        return scored[:limit]

    # ── edges ────────────────────────────────────────────────────────

    def add_edge(
        self,
        src_id: str,
        dst_id: str,
        rel_type: str,
        *,
        user_id: str,
        weight: float = 1.0,
        confidence: float = 1.0,
        valid_at: str | None = None,
        valid_to: str | None = None,
        prov: Any = None,
    ) -> str:
        prov_json = prov if isinstance(prov, str) else _dumps(prov if prov is not None else {})
        existing = self.conn.execute(
            "SELECT edge_id FROM edges WHERE src_id = ? AND dst_id = ? AND rel_type = ? "
            "AND user_id = ? AND expired_at IS NULL",
            (src_id, dst_id, rel_type, user_id),
        ).fetchone()
        if existing:
            self.conn.execute(
                "UPDATE edges SET weight = ?, confidence = ?, valid_at = COALESCE(?, valid_at), "
                "valid_to = COALESCE(?, valid_to), prov_json = ? WHERE edge_id = ?",
                (
                    float(weight),
                    float(confidence),
                    valid_at,
                    valid_to,
                    prov_json,
                    existing["edge_id"],
                ),
            )
            self._commit()
            return str(existing["edge_id"])
        edge_id = f"edge_{secrets.token_hex(8)}"
        self.conn.execute(
            """
            INSERT INTO edges(edge_id, user_id, src_id, dst_id, rel_type, weight,
              confidence, valid_at, valid_to, created_at, expired_at, prov_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
            """,
            (
                edge_id,
                user_id,
                src_id,
                dst_id,
                rel_type,
                float(weight),
                float(confidence),
                valid_at,
                valid_to,
                utc_now(),
                prov_json,
            ),
        )
        self._commit()
        return edge_id

    def expire_edge(self, edge_id: str, *, expired_at: str | None = None) -> bool:
        when = expired_at or utc_now()
        cur = self.conn.execute(
            "UPDATE edges SET expired_at = ? WHERE edge_id = ? AND expired_at IS NULL",
            (when, str(edge_id)),
        )
        self._commit()
        return bool(cur.rowcount)

    def active_edges(
        self,
        *,
        user_id: str | None = None,
        src_id: str | None = None,
        dst_id: str | None = None,
        rel_type: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["expired_at IS NULL"]
        params: list[Any] = []
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        if src_id is not None:
            clauses.append("src_id = ?")
            params.append(src_id)
        if dst_id is not None:
            clauses.append("dst_id = ?")
            params.append(dst_id)
        if rel_type is not None:
            clauses.append("rel_type = ?")
            params.append(rel_type)
        rows = self.conn.execute(
            f"SELECT * FROM edges WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at ASC, edge_id ASC",
            params,
        ).fetchall()
        return [self._row_to_edge(r) for r in rows]

    # ── retrieval ────────────────────────────────────────────────────

    @staticmethod
    def _fts_query(query: str) -> str:
        raw = str(query or "").strip()
        if not raw:
            return ""
        tokens: list[str] = []
        seen: set[str] = set()
        for match in _FTS_TOKEN_RE.findall(raw):
            tok = match.strip().strip("_")
            if not tok:
                continue
            key = tok.lower()
            if key in seen:
                continue
            seen.add(key)
            tokens.append(tok)
            if len(tokens) >= 12:
                break
        if not tokens:
            tokens = [
                t
                for t in ir_helpers.slugify(raw, max_len=400).split("-")
                if len(t) >= 1
            ][:12]
        if not tokens:
            return ""
        return " OR ".join(f'"{t}"*' for t in tokens)

    def _fts_search(
        self, query: str, *, user_id: str, paper_id: str | None, limit: int
    ) -> list[tuple[str, float]]:
        match = self._fts_query(query)
        if not match:
            return []
        clauses = ["n.user_id = ?"]
        params: list[Any] = [match, user_id]
        if paper_id is not None:
            clauses.append("n.paper_id = ?")
            params.append(paper_id)
        try:
            rows = self.conn.execute(
                "SELECT f.node_id, bm25(nodes_fts) AS rank FROM nodes_fts f "
                "JOIN nodes n ON n.node_id = f.node_id "
                f"WHERE nodes_fts MATCH ? AND {' AND '.join(clauses)} "
                "ORDER BY rank LIMIT ?",
                (*params, limit),
            ).fetchall()
        except sqlite3.Error as exc:
            logger.debug("papers.db: FTS query failed: %s", exc)
            return []
        return [(str(r["node_id"]), float(r["rank"])) for r in rows]

    def _surface_vector_search(
        self, query: str, *, user_id: str, paper_id: str | None, limit: int
    ) -> list[tuple[str, float]]:
        query_vec = _normalize_vec(generate_embedding(str(query or "")))
        raw_limit = max(limit * 8, 64)
        rows = self._vec_query("surface", query_vec, raw_limit)
        if rows:
            filtered: list[tuple[str, float]] = []
            for node_id, distance in rows:
                node = self.get_node(node_id)
                if not node or node.get("user_id") != user_id:
                    continue
                if paper_id is not None and node.get("paper_id") != paper_id:
                    continue
                filtered.append((node_id, distance))
                if len(filtered) >= limit:
                    break
            if filtered:
                return filtered
        fallback = self._fallback_vector_query(
            "surface", query_vec, user_id=user_id, paper_id=paper_id, limit=limit
        )
        return fallback

    def search(
        self,
        query: str,
        *,
        user_id: str,
        paper_id: str | None = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        text = str(query or "").strip()
        if not text:
            return []
        try:
            lim = max(1, min(int(limit), 100))
        except (TypeError, ValueError):
            lim = 8
        candidate_limit = max(lim * 3, 20)
        fts = self._fts_search(text, user_id=user_id, paper_id=paper_id, limit=candidate_limit)
        vec = self._surface_vector_search(
            text, user_id=user_id, paper_id=paper_id, limit=candidate_limit
        )
        rrf_k = 60.0
        scores: dict[str, float] = {}
        meta: dict[str, dict[str, Any]] = {}
        for rank, (node_id, bm25_score) in enumerate(fts, start=1):
            scores[node_id] = scores.get(node_id, 0.0) + 1.0 / (rrf_k + rank)
            meta.setdefault(node_id, {})["fts_rank"] = rank
            meta[node_id]["fts_score"] = bm25_score
        for rank, (node_id, distance) in enumerate(vec, start=1):
            scores[node_id] = scores.get(node_id, 0.0) + 1.0 / (rrf_k + rank)
            meta.setdefault(node_id, {})["vector_rank"] = rank
            meta[node_id]["vector_distance"] = distance
        ordered = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:lim]
        results: list[dict[str, Any]] = []
        for node_id, score in ordered:
            node = self.get_node(node_id)
            if not node or node.get("user_id") != user_id:
                continue
            enriched = dict(node)
            enriched["score"] = score
            enriched.update(meta.get(node_id, {}))
            results.append(enriched)
        return results

    def structural_search(
        self, text: str, *, user_id: str | None = None, limit: int = 8
    ) -> list[dict[str, Any]]:
        query = str(text or "").strip()
        if not query:
            return []
        try:
            lim = max(1, min(int(limit), 100))
        except (TypeError, ValueError):
            lim = 8
        query_vec = _normalize_vec(generate_embedding(query))
        raw_limit = max(lim * 8, 64)
        results: list[dict[str, Any]] = []
        rows = self._vec_query("structural", query_vec, raw_limit)
        if rows:
            for node_id, distance in rows:
                node = self.get_node(node_id)
                if not node:
                    continue
                if user_id is not None and node.get("user_id") != user_id:
                    continue
                enriched = dict(node)
                enriched["score"] = 1.0 - float(distance)
                enriched["distance"] = float(distance)
                results.append(enriched)
                if len(results) >= lim:
                    break
        if not results:
            for node_id, sim in self._fallback_vector_query(
                "structural", query_vec, user_id=user_id, paper_id=None, limit=lim
            ):
                node = self.get_node(node_id)
                if not node:
                    continue
                enriched = dict(node)
                enriched["score"] = float(sim)
                results.append(enriched)
        return results[:lim]

    def ppr(
        self,
        seed_ids: Iterable[str] | str,
        *,
        user_id: str,
        top_k: int = 10,
        alpha: float = 0.85,
        iterations: int = 20,
    ) -> list[dict[str, Any]]:
        if isinstance(seed_ids, str):
            seeds = [seed_ids]
        else:
            seeds = [str(s) for s in (seed_ids or []) if str(s).strip()]
        if not seeds:
            return []
        try:
            k = max(1, int(top_k))
        except (TypeError, ValueError):
            k = 10
        edges = self.active_edges(user_id=user_id)
        adj: dict[str, list[tuple[str, float]]] = {}
        nodes_present: set[str] = set()
        for edge in edges:
            src, dst = edge["src_id"], edge["dst_id"]
            weight = max(0.0, float(edge.get("weight") or 1.0))
            adj.setdefault(src, []).append((dst, weight))
            adj.setdefault(dst, []).append((src, weight))
            nodes_present.add(src)
            nodes_present.add(dst)
        # Keep seeds that exist for this user (seed itself may be a node with no edges).
        valid_seeds: list[str] = []
        for seed in seeds:
            node = self.get_node(seed)
            if node and node.get("user_id") == user_id:
                valid_seeds.append(seed)
                nodes_present.add(seed)
        if not valid_seeds:
            return []
        all_nodes = set(nodes_present)
        # Ensure any neighbor nodes belong to the same user.
        all_nodes = {
            nid for nid in all_nodes if (self.get_node(nid) or {}).get("user_id") == user_id
        }
        if not all_nodes:
            return []
        n = len(all_nodes)
        if n == 1:
            only = next(iter(all_nodes))
            return [{"node_id": only, "score": 1.0}]
        p0 = {nid: 0.0 for nid in all_nodes}
        seed_share = 1.0 / len(valid_seeds)
        for seed in valid_seeds:
            if seed in p0:
                p0[seed] += seed_share
        p = dict(p0)
        outgoing: dict[str, float] = {}
        for src, neighbors in adj.items():
            if src in all_nodes:
                outgoing[src] = sum(w for dst, w in neighbors if dst in all_nodes and w > 0)
        for _ in range(max(1, int(iterations))):
            nxt = {nid: 0.0 for nid in all_nodes}
            dangling = 0.0
            for src, score in p.items():
                if score <= 0.0:
                    continue
                total = outgoing.get(src, 0.0)
                if total <= 0.0:
                    dangling += score
                    continue
                for dst, weight in adj.get(src, []):
                    if dst in nxt and weight > 0.0:
                        nxt[dst] += alpha * score * (weight / total)
            # Restart plus dangling mass redistribution back to seeds.
            dangling_mass = (1.0 - alpha) + alpha * dangling
            for nid in all_nodes:
                nxt[nid] += dangling_mass * p0[nid]
            p = nxt
        ranked = sorted(p.items(), key=lambda kv: (-kv[1], kv[0]))[:k]
        total_mass = sum(score for _, score in ranked)
        if total_mass > 0:
            ranked = [(nid, score / total_mass) for nid, score in ranked]
        return [{"node_id": nid, "score": round(score, 8)} for nid, score in ranked]

    def analogy_candidates(
        self,
        *,
        user_id: str,
        paper_id: str,
        anchor_domains: Iterable[str] | None = None,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        try:
            lim = max(1, min(int(limit), 50))
        except (TypeError, ValueError):
            lim = 5
        anchors = {
            str(a).strip().lower().replace("-", "_").replace(" ", "_")
            for a in (anchor_domains or [])
            if str(a).strip()
        }
        paper_nodes = self.list_nodes(user_id=user_id, paper_id=paper_id, limit=5000)
        target_surface_vecs: list[list[float]] = []
        target_structural_vecs: list[list[float]] = []
        for node in paper_nodes:
            if node.get("node_type") == "paper" or len(paper_nodes) <= 3:
                for space, bucket in (
                    ("surface", target_surface_vecs),
                    ("structural", target_structural_vecs),
                ):
                    blob = self._vector_blob(node["node_id"], space)
                    if blob:
                        bucket.append(deserialize_float32(blob))
        if not target_structural_vecs:
            for node in paper_nodes:
                blob = self._vector_blob(node["node_id"], "structural")
                if blob:
                    target_structural_vecs.append(deserialize_float32(blob))
        if not target_surface_vecs:
            for node in paper_nodes:
                blob = self._vector_blob(node["node_id"], "surface")
                if blob:
                    target_surface_vecs.append(deserialize_float32(blob))

        def mean_vec(vecs: list[list[float]]) -> list[float]:
            if not vecs:
                return []
            dim = len(vecs[0])
            out = [0.0] * dim
            for vec in vecs:
                for i in range(dim):
                    out[i] += vec[i]
            return [x / len(vecs) for x in out]

        target_surface = mean_vec(target_surface_vecs)
        target_structural = mean_vec(target_structural_vecs)

        # Load analogy feedback signals so clicked schemas/nodes/domains are
        # boosted and flopped ones are penalized.
        clicked_nodes: dict[str, int] = {}
        flopped_nodes: dict[str, int] = {}
        clicked_domains: dict[str, int] = {}
        flopped_domains: dict[str, int] = {}
        clicked_schemas: dict[str, int] = {}
        flopped_schemas: dict[str, int] = {}
        try:
            fb_rows = self.conn.execute(
                "SELECT verdict, schema_label, source_domain, source_node_id "
                "FROM analogy_feedback WHERE user_id = ?",
                (user_id,),
            ).fetchall()
            for fb in fb_rows:
                verdict = str(fb["verdict"] or "").strip().lower()
                snode = str(fb["source_node_id"] or "").strip()
                sdom = str(fb["source_domain"] or "").strip().lower().replace("-", "_").replace(" ", "_")
                slabel = str(fb["schema_label"] or "").strip().lower().replace("-", "_").replace(" ", "_")
                if verdict == "clicked":
                    if snode:
                        clicked_nodes[snode] = clicked_nodes.get(snode, 0) + 1
                    if sdom:
                        clicked_domains[sdom] = clicked_domains.get(sdom, 0) + 1
                    if slabel:
                        clicked_schemas[slabel] = clicked_schemas.get(slabel, 0) + 1
                elif verdict == "flopped":
                    if snode:
                        flopped_nodes[snode] = flopped_nodes.get(snode, 0) + 1
                    if sdom:
                        flopped_domains[sdom] = flopped_domains.get(sdom, 0) + 1
                    if slabel:
                        flopped_schemas[slabel] = flopped_schemas.get(slabel, 0) + 1
        except sqlite3.Error:
            pass
        try:
            for rel_type, n_bucket, d_bucket, s_bucket in (
                ("EXPLAINS_CLICKED", clicked_nodes, clicked_domains, clicked_schemas),
                ("EXPLAINS_FLOPPED", flopped_nodes, flopped_domains, flopped_schemas),
            ):
                for edge in self.active_edges(user_id=user_id, rel_type=rel_type):
                    dst_id = str(edge.get("dst_id") or "")
                    prov = edge.get("prov") if isinstance(edge.get("prov"), dict) else {}
                    if dst_id.startswith("schema:"):
                        skey = dst_id.split(":", 1)[1].lower().replace("-", "_")
                        s_bucket[skey] = s_bucket.get(skey, 0) + 1
                    elif dst_id and not dst_id.startswith("analogy:"):
                        n_bucket[dst_id] = n_bucket.get(dst_id, 0) + 1
                    src_id = str(edge.get("src_id") or "")
                    if src_id and not src_id.startswith("analogy:"):
                        n_bucket[src_id] = n_bucket.get(src_id, 0) + 1
                    pdom = str(prov.get("source_domain") or "").strip().lower().replace("-", "_").replace(" ", "_")
                    if pdom:
                        d_bucket[pdom] = d_bucket.get(pdom, 0) + 1
        except Exception:  # noqa: BLE001
            pass

        # Gather candidate nodes from other papers and cross-paper concepts/schemas.
        rows = self.conn.execute(
            "SELECT * FROM nodes WHERE user_id = ? AND visibility = 'public_paper' "
            "AND ((paper_id IS NOT NULL AND paper_id != ? "
            "AND node_type IN ('paper', 'concept', 'schema', 'claim', 'hypothesis')) "
            "OR (paper_id IS NULL AND node_type IN ('concept', 'schema')))",
            (user_id, paper_id),
        ).fetchall()
        candidates: list[dict[str, Any]] = []
        for row in rows:
            node = self._row_to_node(row)
            blob = self._vector_blob(node["node_id"], "structural")
            if not blob:
                continue
            try:
                cand_structural = deserialize_float32(blob)
            except (TypeError, ValueError):
                continue
            structural_sim = (
                cosine_similarity(target_structural, cand_structural)
                if target_structural
                else 0.0
            )
            surface_sim = 0.0
            if target_surface:
                sblob = self._vector_blob(node["node_id"], "surface")
                if sblob:
                    try:
                        surface_sim = cosine_similarity(
                            target_surface, deserialize_float32(sblob)
                        )
                    except (TypeError, ValueError):
                        surface_sim = 0.0
            payload = node.get("json_payload") or {}
            tags: list[str] = []
            for key in ("domain_tags", "mechanism_tags"):
                value = payload.get(key) if isinstance(payload, dict) else None
                if isinstance(value, list):
                    tags.extend(str(v) for v in value if str(v).strip())
            if not tags and isinstance(payload, dict):
                single = payload.get("domain") or payload.get("source_domain")
                if single:
                    tags.append(str(single))
            normalized_tags = {
                t.strip().lower().replace("-", "_").replace(" ", "_") for t in tags
            }
            familiarity = 1.0 if (anchors and normalized_tags & anchors) else 0.25
            feedback_adj = 0.0
            nid = node["node_id"]
            if clicked_nodes.get(nid):
                feedback_adj += min(0.30, 0.15 * clicked_nodes[nid])
            if flopped_nodes.get(nid):
                feedback_adj -= min(0.40, 0.20 * flopped_nodes[nid])
            if normalized_tags & set(clicked_domains):
                feedback_adj += min(
                    0.16,
                    0.08 * sum(clicked_domains[t] for t in normalized_tags if t in clicked_domains),
                )
            if normalized_tags & set(flopped_domains):
                feedback_adj -= min(
                    0.16,
                    0.08 * sum(flopped_domains[t] for t in normalized_tags if t in flopped_domains),
                )
            if nid.startswith("schema:"):
                skey = nid.split(":", 1)[1].lower().replace("-", "_")
                if clicked_schemas.get(skey):
                    feedback_adj += min(0.16, 0.08 * clicked_schemas[skey])
                if flopped_schemas.get(skey):
                    feedback_adj -= min(0.16, 0.08 * flopped_schemas[skey])
            elif normalized_tags & set(clicked_schemas):
                feedback_adj += 0.06
            elif normalized_tags & set(flopped_schemas):
                feedback_adj -= 0.06
            score = (
                0.6 * max(0.0, structural_sim)
                + 0.3 * familiarity
                - 0.4 * max(0.0, surface_sim)
                + feedback_adj
            )
            summary = ""
            if isinstance(payload, dict):
                summary = str(
                    payload.get("mechanism_summary")
                    or payload.get("description")
                    or payload.get("summary")
                    or ""
                )
            if not summary:
                summary = str(node.get("content") or "")[:240]
            cand_entry: dict[str, Any] = {
                "node_id": nid,
                "paper_id": node.get("paper_id"),
                "title": str(node.get("title") or ""),
                "summary": summary,
                "domain_tags": tags,
                "node_type": node.get("node_type"),
                "score": round(score, 6),
                "structural_sim": round(float(structural_sim), 6),
                "surface_sim": round(float(surface_sim), 6),
            }
            if feedback_adj:
                cand_entry["feedback_adjustment"] = round(feedback_adj, 4)
            candidates.append(cand_entry)
        # Prefer paper-level / schema nodes when duplicate paper contributions exist.
        candidates.sort(
            key=lambda c: (
                -c["score"],
                0 if c.get("node_type") in ("paper", "schema", "concept") else 1,
                c["node_id"],
            )
        )
        dedup: list[dict[str, Any]] = []
        seen: set[tuple[str | None, str]] = set()
        for cand in candidates:
            key = (cand.get("paper_id"), cand["node_id"])
            if key in seen:
                continue
            seen.add(key)
            dedup.append(cand)
            if len(dedup) >= lim:
                break
        return dedup

    # ── ingest ───────────────────────────────────────────────────────

    @staticmethod
    def _structural_text(ir: dict[str, Any]) -> str:
        structural = ir.get("structural") or {}
        parts: list[str] = []
        if structural.get("mechanism_summary"):
            parts.append(str(structural["mechanism_summary"]))
        for tag in structural.get("mechanism_tags") or []:
            parts.append(str(tag).replace("_", " "))
        for var in structural.get("state_variables") or []:
            parts.append(str(var))
        for triple in structural.get("causal_triples") or []:
            if isinstance(triple, dict):
                items = [
                    str(triple.get(k) or "")
                    for k in ("cause", "src", "from", "effect", "dst", "to", "relation", "mechanism")
                    if triple.get(k)
                ]
                if not items:
                    items = [str(v) for v in triple.values() if isinstance(v, (str, int, float))]
                parts.append(" ".join(items))
            elif triple:
                parts.append(str(triple))
        if structural.get("causal_dynamics"):
            parts.append(str(structural["causal_dynamics"]))
        if not parts:
            solvent = structural.get("solvent") or {}
            parts.extend(str(v) for v in solvent.values() if v)
        return ir_helpers.normalize_ws(" ".join(parts))

    def ingest_ir(self, ir: dict[str, Any], *, user_id: str) -> dict[str, Any]:
        data = ir_helpers.normalize_ir(ir or {})
        paper_id = str(data.get("paper_id") or "").strip()
        if not paper_id:
            raise ValueError("ingest_ir requires ir['paper_id']")
        meta = data.get("metadata") or {}
        structural = data.get("structural") or {}
        title = str(meta.get("title") or paper_id)
        abstract = str(meta.get("abstract") or "")
        structural_text = self._structural_text(data)
        if not structural_text:
            structural_text = ir_helpers.flatten_ir_text(data, limit=4000)

        created: list[str] = []
        edge_count = 0
        chunks_created = 0
        concept_nodes: dict[str, str] = {}
        schema_node_ids: list[str] = []
        paper_node_id = f"paper:{paper_id}"

        def add_node(
            node_id: str,
            *,
            node_type: str,
            layer: str,
            title_text: str,
            content: str,
            payload: Any = None,
            visibility: str = "public_paper",
            paper_ref: str | None = paper_id,
            structural_for_vectors: str | None = None,
        ) -> str:
            self.upsert_node(
                node_id,
                user_id=user_id,
                paper_id=paper_ref,
                node_type=node_type,
                layer=layer,
                title=title_text,
                content=content,
                json_payload=payload or {},
                visibility=visibility,
            )
            surface_text = f"{title_text}. {content}".strip()
            # Default to node-specific text so chunks/equations/claims stay distinct
            # in structural vector search; only the paper node gets paper-level text.
            self.index_vectors(
                node_id,
                surface_text,
                structural_for_vectors if structural_for_vectors is not None else surface_text,
            )
            if node_id not in created:
                created.append(node_id)
            return node_id

        def add_edge_safe(src: str, dst: str, rel: str, extra: dict[str, Any] | None = None) -> None:
            nonlocal edge_count
            if not src or not dst:
                return
            if not self.get_node(src) or not self.get_node(dst):
                return
            self.add_edge(
                src,
                dst,
                rel,
                user_id=user_id,
                prov=extra or {"paper_id": paper_id},
            )
            edge_count += 1

        def _content_tokens(text: str) -> set[str]:
            return {
                tok.lower()
                for tok in _FTS_TOKEN_RE.findall(str(text or ""))
                if len(tok) >= 4 and tok.lower() not in _LINK_STOPWORDS
            }

        prev_batch = self._in_batch
        self._in_batch = True
        try:
            self.delete_nodes_for_paper(paper_id, user_id)

            paper_content = " ".join(
                part
                for part in (
                    title,
                    abstract,
                    f"Authors: {', '.join(meta.get('authors') or [])}" if meta.get("authors") else "",
                )
                if part
            )
            add_node(
                paper_node_id,
                node_type="paper",
                layer="raw",
                title_text=title,
                content=paper_content,
                payload={
                    "metadata": meta,
                    "domain_tags": structural.get("domain_tags") or [],
                    "mechanism_tags": structural.get("mechanism_tags") or [],
                    "mechanism_summary": structural.get("mechanism_summary") or "",
                    "causal_triples": structural.get("causal_triples") or [],
                    "state_variables": structural.get("state_variables") or [],
                    "failure_modes": structural.get("failure_modes") or [],
                    "solvent": structural.get("solvent") or {},
                    "abstract_ladder": structural.get("abstract_ladder") or {},
                },
                structural_for_vectors=structural_text,
            )

            # Causal state variables and CAUSES edges.
            var_nodes: dict[str, str] = {}

            def _ensure_var_node(raw_name: Any) -> str:
                name = ir_helpers.normalize_ws(raw_name)
                if not name:
                    return ""
                key = ir_helpers.slugify(name, max_len=40)
                if key in var_nodes:
                    return var_nodes[key]
                nid = f"var:{paper_id}:{key}"
                add_node(
                    nid,
                    node_type="state_variable",
                    layer="abstracted",
                    title_text=name,
                    content=name,
                    payload={"name": name, "paper_id": paper_id},
                    structural_for_vectors=f"{name} {structural.get('mechanism_summary') or ''}".strip(),
                )
                var_nodes[key] = nid
                add_edge_safe(paper_node_id, nid, "MENTIONS")
                return nid

            for var_name in structural.get("state_variables") or []:
                _ensure_var_node(var_name)
            for triple in structural.get("causal_triples") or []:
                if not isinstance(triple, dict):
                    continue
                cause = triple.get("cause") or triple.get("src") or triple.get("from")
                effect = triple.get("effect") or triple.get("dst") or triple.get("to")
                relation = str(
                    triple.get("relation") or triple.get("mechanism") or "causes"
                ).strip()
                src_var = _ensure_var_node(cause)
                dst_var = _ensure_var_node(effect)
                if src_var and dst_var and src_var != dst_var:
                    add_edge_safe(
                        src_var,
                        dst_var,
                        "CAUSES",
                        {"paper_id": paper_id, "relation": relation},
                    )

            # Sections and contextualized chunk nodes.
            blocks_by_id = {
                str(b.get("id")): b for b in (data.get("blocks") or []) if isinstance(b, dict)
            }
            section_titles: dict[str, str] = {}
            for section in data.get("sections") or []:
                if not isinstance(section, dict):
                    continue
                sec_id = str(section.get("id") or "")
                sec_title = str(section.get("title") or "Section")
                section_titles[sec_id] = sec_title
                sec_text = " ".join(
                    str((blocks_by_id.get(bid) or {}).get("text") or "")
                    for bid in (section.get("blocks") or [])
                ).strip()
                sec_node_id = f"section:{paper_id}:{ir_helpers.slugify(sec_id, max_len=40)}"
                add_node(
                    sec_node_id,
                    node_type="section",
                    layer="raw",
                    title_text=sec_title,
                    content=sec_text[:8000],
                    payload={
                        "section_id": sec_id,
                        "level": section.get("level"),
                        "page": section.get("page"),
                    },
                    structural_for_vectors=f"{sec_title}: {sec_text[:2000]}".strip(),
                )
                add_edge_safe(sec_node_id, paper_node_id, "DERIVED_FROM")

            max_chunks = int(PaperLimits().max_chunks)
            for index, block in enumerate(data.get("blocks") or []):
                if chunks_created >= max_chunks:
                    break
                if not isinstance(block, dict):
                    continue
                text = str(block.get("text") or "").strip()
                if not text:
                    continue
                sec_id = str(block.get("section_id") or "")
                sec_title = section_titles.get(sec_id, "Paper")
                page = block.get("page", 1)
                block_id = str(block.get("id") or f"blk_{index + 1:04d}")
                chunk_id = f"chunk:{paper_id}:{index + 1:04d}"
                contextual = f"{title} — {sec_title}: {text}"
                add_node(
                    chunk_id,
                    node_type="chunk",
                    layer="raw",
                    title_text=f"{sec_title} (p.{page})",
                    content=contextual[:12000],
                    payload={
                        "block_id": block_id,
                        "section_id": sec_id,
                        "page": page,
                        "bbox": block.get("bbox"),
                        "type": block.get("type"),
                    },
                    structural_for_vectors=f"{sec_title}: {text[:2000]}".strip(),
                )
                chunks_created += 1
                if sec_id:
                    sec_node_id = f"section:{paper_id}:{ir_helpers.slugify(sec_id, max_len=40)}"
                    add_edge_safe(chunk_id, sec_node_id, "DERIVED_FROM")

            # Figures.
            for idx, fig in enumerate(data.get("figures") or []):
                if not isinstance(fig, dict):
                    continue
                fig_id = str(fig.get("id") or f"fig_{idx + 1}")
                analysis = fig.get("analysis") or {}
                content_parts = [str(fig.get("caption") or "")]
                if isinstance(analysis, dict):
                    for key in ("trend_summary", "plot_type", "uncertainty_notes"):
                        if analysis.get(key):
                            content_parts.append(str(analysis[key]))
                fig_content = " ".join(p for p in content_parts if p).strip()
                node_id = f"figure:{paper_id}:{ir_helpers.slugify(fig_id, max_len=40)}"
                add_node(
                    node_id,
                    node_type="figure",
                    layer="raw",
                    title_text=str(fig.get("label") or f"Figure {idx + 1}"),
                    content=fig_content,
                    payload={
                        "figure_id": fig_id,
                        "page": fig.get("page"),
                        "bbox": fig.get("bbox"),
                        "crop_relpath": fig.get("crop_relpath"),
                        "analysis": analysis,
                        "hotspots": fig.get("hotspots") or [],
                    },
                    structural_for_vectors=fig_content or str(fig.get("label") or fig_id),
                )
                add_edge_safe(node_id, paper_node_id, "DERIVED_FROM")

            # Tables.
            for idx, table in enumerate(data.get("tables") or []):
                if not isinstance(table, dict):
                    continue
                tbl_id = str(table.get("id") or f"tbl_{idx + 1}")
                content = (
                    str(table.get("caption") or "")
                    + " "
                    + ir_helpers.strip_html(table.get("html") or "")
                ).strip()
                node_id = f"table:{paper_id}:{ir_helpers.slugify(tbl_id, max_len=40)}"
                add_node(
                    node_id,
                    node_type="table",
                    layer="raw",
                    title_text=str(table.get("label") or f"Table {idx + 1}"),
                    content=content[:12000],
                    payload={
                        "table_id": tbl_id,
                        "page": table.get("page"),
                        "caption": table.get("caption"),
                        "html": table.get("html"),
                        "units": table.get("units"),
                        "footnotes": table.get("footnotes") or [],
                        "analysis": table.get("analysis") or {},
                    },
                    structural_for_vectors=content[:2000] or str(table.get("label") or tbl_id),
                )
                add_edge_safe(node_id, paper_node_id, "DERIVED_FROM")

            # Equations and equation dependency edges.
            equation_node_ids: dict[str, str] = {}
            for idx, eq in enumerate(data.get("equations") or []):
                if not isinstance(eq, dict):
                    continue
                eq_id = str(eq.get("id") or f"eq_{idx + 1}")
                content_parts = [str(eq.get("raw_latex") or ""), str(eq.get("context") or "")]
                terms = eq.get("terms") or []
                if terms:
                    content_parts.append("terms: " + ", ".join(str(t) for t in terms))
                eq_content = " ".join(p for p in content_parts if p).strip()
                node_id = f"equation:{paper_id}:{ir_helpers.slugify(eq_id, max_len=40)}"
                add_node(
                    node_id,
                    node_type="equation",
                    layer="raw",
                    title_text=str(eq.get("label") or f"Equation ({idx + 1})"),
                    content=eq_content,
                    payload={
                        "equation_id": eq_id,
                        "page": eq.get("page"),
                        "raw_latex": eq.get("raw_latex"),
                        "context": eq.get("context"),
                        "terms": terms,
                        "verification": eq.get("verification") or {},
                    },
                    structural_for_vectors=eq_content or str(eq.get("label") or eq_id),
                )
                equation_node_ids[eq_id] = node_id
                add_edge_safe(node_id, paper_node_id, "DERIVED_FROM")
            for edge in data.get("equation_edges") or []:
                if not isinstance(edge, dict):
                    continue
                src = equation_node_ids.get(str(edge.get("src") or ""))
                dst = equation_node_ids.get(str(edge.get("dst") or ""))
                if src and dst:
                    add_edge_safe(src, dst, "DERIVED_FROM", {"relation": edge.get("relation")})

            # Rhetorical units: claims / evidence / hypothesis / ...
            claim_node_ids: list[str] = []
            claim_unit_map: dict[str, str] = {}
            claim_tokens: dict[str, set[str]] = {}
            evidence_units: list[tuple[str, dict[str, Any], str]] = []
            for idx, unit in enumerate(data.get("rhetorical_units") or []):
                if not isinstance(unit, dict):
                    continue
                ru_id = str(unit.get("id") or f"ru_{idx + 1:04d}")
                utype = str(unit.get("type") or "claim")
                text = str(unit.get("text") or unit.get("quote") or "").strip()
                if not text:
                    continue
                scope_list = unit.get("scope_conditions") or []
                node_id = f"{ir_helpers.slugify(utype, max_len=20)}:{paper_id}:{ir_helpers.slugify(ru_id, max_len=40)}"
                ru_struct = " ".join(
                    [text, *(str(s) for s in scope_list if str(s).strip())]
                ).strip()
                add_node(
                    node_id,
                    node_type=utype,
                    layer="rhetorical",
                    title_text=f"{utype.replace('_', ' ').title()}: {text[:70]}",
                    content=text,
                    payload={
                        "unit_id": ru_id,
                        "type": utype,
                        "quote": unit.get("quote"),
                        "scope_conditions": scope_list,
                        "verification_status": unit.get("verification_status"),
                        "quote_grounded": unit.get("quote_grounded"),
                        "supports": unit.get("supports") or [],
                    },
                    structural_for_vectors=ru_struct,
                )
                add_edge_safe(node_id, paper_node_id, "DERIVED_FROM")
                if utype == "claim":
                    claim_node_ids.append(node_id)
                    claim_unit_map[ru_id] = node_id
                    claim_tokens[node_id] = _content_tokens(text)
                elif utype == "evidence":
                    evidence_units.append((node_id, unit, text))

            # Grounded SUPPORTS edges only (explicit target reference or token overlap),
            # never a blind Cartesian evidence × claims loop.
            for ev_id, ev_unit, ev_text in evidence_units[:200]:
                linked = False
                explicit_refs = ev_unit.get("supports") or ev_unit.get("claim_ids") or []
                if isinstance(explicit_refs, str):
                    explicit_refs = [explicit_refs]
                single_ref = (
                    ev_unit.get("claim_id")
                    or ev_unit.get("target_id")
                    or ev_unit.get("target_unit_id")
                )
                if single_ref:
                    explicit_refs = [*explicit_refs, single_ref]
                for ref in explicit_refs:
                    ref_str = str(ref or "").strip()
                    if not ref_str:
                        continue
                    target = claim_unit_map.get(ref_str) or (
                        ref_str if ref_str in claim_tokens else None
                    )
                    if target:
                        add_edge_safe(ev_id, target, "SUPPORTS", {"paper_id": paper_id, "grounded": "explicit"})
                        linked = True
                if linked:
                    continue
                ev_toks = _content_tokens(ev_text)
                if not ev_toks:
                    continue
                for claim_id in claim_node_ids:
                    overlap = ev_toks & claim_tokens.get(claim_id, set())
                    if len(overlap) >= 2:
                        add_edge_safe(
                            ev_id,
                            claim_id,
                            "SUPPORTS",
                            {"paper_id": paper_id, "grounded": "token_overlap"},
                        )

            # Prerequisite concepts (cross-paper, stable ids).
            prereqs = structural.get("prerequisites") or []
            for prereq in prereqs:
                if not isinstance(prereq, dict):
                    continue
                cid = str(prereq.get("concept_id") or ir_helpers.concept_id(prereq.get("name") or ""))
                name = str(prereq.get("name") or cid.split(":", 1)[-1])
                description = str(prereq.get("description") or "")
                probe = prereq.get("probe") or {}
                existing = self.get_node(cid)
                existing_payload = (existing or {}).get("json_payload") or {}
                related_papers = []
                if isinstance(existing_payload, dict):
                    related_papers = list(existing_payload.get("paper_ids") or [])
                if paper_id not in related_papers:
                    related_papers.append(paper_id)
                payload = {
                    "concept_id": cid,
                    "name": name,
                    "description": description,
                    "difficulty": prereq.get("difficulty", 3),
                    "importance": prereq.get("importance", 3),
                    "probe": probe if isinstance(probe, dict) else {},
                    "depends_on": prereq.get("depends_on") or [],
                    "domain_tags": structural.get("domain_tags") or [],
                    "mechanism_tags": structural.get("mechanism_tags") or [],
                    "mechanism_summary": structural.get("mechanism_summary") or "",
                    "paper_ids": related_papers,
                }
                struct_concept = " ".join(
                    part
                    for part in (
                        name,
                        description,
                        " ".join(
                            str(t).replace("_", " ") for t in (structural.get("mechanism_tags") or [])
                        ),
                    )
                    if part
                )
                add_node(
                    cid,
                    node_type="concept",
                    layer="abstracted",
                    title_text=name,
                    content=description or name,
                    payload=payload,
                    paper_ref=None,
                    structural_for_vectors=struct_concept,
                )
                concept_nodes[cid] = cid
                add_edge_safe(paper_node_id, cid, "MENTIONS")
                name_lower = name.lower()
                for claim_id in claim_node_ids[:20]:
                    claim = self.get_node(claim_id)
                    if claim and name_lower and name_lower in str(claim.get("content") or "").lower():
                        add_edge_safe(claim_id, cid, "MENTIONS")

            # Concept prerequisite edges.
            for prereq in prereqs:
                if not isinstance(prereq, dict):
                    continue
                cid = str(prereq.get("concept_id") or ir_helpers.concept_id(prereq.get("name") or ""))
                for dep in prereq.get("depends_on") or []:
                    dep_id = ir_helpers.concept_id(dep)
                    if dep_id != cid and self.get_node(dep_id):
                        add_edge_safe(dep_id, cid, "PREREQUISITE_OF")

            # Schema nodes from mechanism tags (cross-paper, deterministic ids).
            for tag in structural.get("mechanism_tags") or []:
                label = str(tag).strip()
                if not label:
                    continue
                schema_id = self.promote_schema(
                    label,
                    user_id=user_id,
                    description=str(structural.get("mechanism_summary") or ""),
                    source_node_ids=[paper_node_id],
                    mechanism_tags=[label],
                )
                schema_node_ids.append(schema_id)
                if schema_id not in created:
                    created.append(schema_id)

            if not prev_batch:
                self.conn.commit()
        except Exception:
            if not prev_batch:
                try:
                    self.conn.rollback()
                except sqlite3.Error:
                    pass
            raise
        finally:
            self._in_batch = prev_batch

        return {
            "paper_id": paper_id,
            "user_id": user_id,
            "node_ids": created,
            "nodes_created": len(created),
            "edges_created": edge_count,
            "chunks": chunks_created,
            "concepts": sorted(concept_nodes),
            "schemas": sorted(set(schema_node_ids)),
            "paper_node_id": paper_node_id,
        }

    # ── mastery ──────────────────────────────────────────────────────

    def _row_to_mastery(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        for key in ("elo_rating", "fsrs_difficulty", "fsrs_stability"):
            try:
                data[key] = float(data.get(key) or 0.0)
            except (TypeError, ValueError):
                data[key] = 0.0
        return data

    def get_mastery_record(self, user_id: str, concept_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM concept_mastery WHERE user_id = ? AND concept_id = ?",
            (user_id, concept_id),
        ).fetchone()
        return self._row_to_mastery(row) if row else None

    def get_mastery(
        self, user_id: str, concept_id: str | None = None
    ) -> dict[str, Any] | list[dict[str, Any]] | None:
        if concept_id is not None:
            return self.get_mastery_record(user_id, concept_id)
        return self.list_mastery(user_id)

    def list_mastery(
        self, user_id: str, concept_ids: Iterable[str] | None = None
    ) -> list[dict[str, Any]]:
        if concept_ids is not None:
            ids = [str(c) for c in concept_ids]
            if not ids:
                return []
            placeholders = ", ".join("?" for _ in ids)
            rows = self.conn.execute(
                f"SELECT * FROM concept_mastery WHERE user_id = ? "
                f"AND concept_id IN ({placeholders}) ORDER BY updated_at DESC, concept_id",
                (user_id, *ids),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM concept_mastery WHERE user_id = ? "
                "ORDER BY updated_at DESC, concept_id",
                (user_id,),
            ).fetchall()
        return [self._row_to_mastery(r) for r in rows]

    def upsert_mastery(self, user_id: str, concept_id: str, **fields: Any) -> dict[str, Any]:
        existing = self.get_mastery_record(user_id, concept_id)
        now = utc_now()
        values: dict[str, Any] = {
            "stage": "unknown",
            "elo_rating": 1000.0,
            "fsrs_difficulty": 5.0,
            "fsrs_stability": 0.0,
            "last_evidence_at": None,
            "misconception_notes": None,
            "updated_at": now,
        }
        if existing:
            for key in (*_MASTERY_FIELDS, "updated_at"):
                values[key] = existing.get(key, values.get(key))
        for key in _MASTERY_FIELDS:
            if key in fields and fields[key] is not None:
                values[key] = fields[key]
        if fields.get("misconception_notes") == "":
            values["misconception_notes"] = None
        if values["stage"] not in MASTERY_STAGES:
            values["stage"] = existing.get("stage", "unknown") if existing else "unknown"
        notes = values.get("misconception_notes")
        if notes is not None and not isinstance(notes, str):
            notes = _dumps(notes)
        if "updated_at" not in fields:
            values["updated_at"] = now
        else:
            values["updated_at"] = str(fields["updated_at"] or now)
        try:
            elo = float(values.get("elo_rating", 1000.0))
        except (TypeError, ValueError):
            elo = 1000.0
        try:
            diff = float(values.get("fsrs_difficulty", 5.0))
        except (TypeError, ValueError):
            diff = 5.0
        try:
            stab = float(values.get("fsrs_stability", 0.0))
        except (TypeError, ValueError):
            stab = 0.0
        self.conn.execute(
            """
            INSERT INTO concept_mastery(user_id, concept_id, stage, elo_rating,
              fsrs_difficulty, fsrs_stability, last_evidence_at,
              misconception_notes, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, concept_id) DO UPDATE SET
              stage = excluded.stage,
              elo_rating = excluded.elo_rating,
              fsrs_difficulty = excluded.fsrs_difficulty,
              fsrs_stability = excluded.fsrs_stability,
              last_evidence_at = excluded.last_evidence_at,
              misconception_notes = excluded.misconception_notes,
              updated_at = excluded.updated_at
            """,
            (
                user_id,
                concept_id,
                values["stage"],
                elo,
                diff,
                stab,
                values.get("last_evidence_at"),
                notes,
                values["updated_at"],
            ),
        )
        self._commit()
        return self.get_mastery_record(user_id, concept_id) or {
            "user_id": user_id,
            "concept_id": concept_id,
        }

    def mastery_summary(self, user_id: str) -> dict[str, Any]:
        records = self.list_mastery(user_id)
        by_stage = {stage: 0 for stage in MASTERY_STAGES}
        for rec in records:
            stage = str(rec.get("stage") or "unknown")
            if stage not in by_stage:
                by_stage[stage] = 0
            by_stage[stage] += 1
        stage_index = {name: i for i, name in enumerate(MASTERY_STAGES)}
        working_index = stage_index.get("working", 2)
        mastered = sum(
            1
            for rec in records
            if stage_index.get(str(rec.get("stage") or "unknown"), 0) >= working_index
        )
        stabilities = [
            float(rec.get("fsrs_stability") or 0.0) for rec in records
        ]
        return {
            "user_id": user_id,
            "total": len(records),
            "by_stage": by_stage,
            "stages": by_stage,
            "mastered": mastered,
            "average_stability": (
                round(sum(stabilities) / len(stabilities), 4) if stabilities else 0.0
            ),
            "updated_at": utc_now(),
        }

    # ── calibrations ─────────────────────────────────────────────────

    def _row_to_calibration(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        state = _loads(data.pop("state_json", "{}"), {})
        vector = _loads(data.pop("vector_json", None), None)
        data["state"] = state if isinstance(state, dict) else {}
        data["vector"] = vector if isinstance(vector, dict) else None
        return data

    def save_calibration(
        self,
        calibration_id: str,
        *,
        paper_id: str,
        user_id: str,
        status: str,
        state: Any,
        vector: Any = None,
    ) -> dict[str, Any]:
        now = utc_now()
        state_json = state if isinstance(state, str) else _dumps(state if state is not None else {})
        vector_json = (
            None
            if vector is None
            else (vector if isinstance(vector, str) else _dumps(vector))
        )
        existing = self.conn.execute(
            "SELECT calibration_id FROM paper_calibrations WHERE calibration_id = ?",
            (str(calibration_id),),
        ).fetchone()
        if existing:
            self.conn.execute(
                "UPDATE paper_calibrations SET paper_id = ?, user_id = ?, status = ?, "
                "state_json = ?, vector_json = COALESCE(?, vector_json), updated_at = ? "
                "WHERE calibration_id = ?",
                (paper_id, user_id, status, state_json, vector_json, now, str(calibration_id)),
            )
        else:
            self.conn.execute(
                "INSERT INTO paper_calibrations(calibration_id, paper_id, user_id, status, "
                "state_json, vector_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (str(calibration_id), paper_id, user_id, status, state_json, vector_json, now, now),
            )
        self._commit()
        return self.get_calibration(calibration_id) or {}

    def get_calibration(self, calibration_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM paper_calibrations WHERE calibration_id = ?",
            (str(calibration_id),),
        ).fetchone()
        return self._row_to_calibration(row) if row else None

    def list_calibrations(
        self, user_id: str, paper_id: str | None = None
    ) -> list[dict[str, Any]]:
        if paper_id is not None:
            rows = self.conn.execute(
                "SELECT * FROM paper_calibrations WHERE user_id = ? AND paper_id = ? "
                "ORDER BY updated_at DESC, rowid DESC",
                (user_id, paper_id),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM paper_calibrations WHERE user_id = ? "
                "ORDER BY updated_at DESC, rowid DESC",
                (user_id,),
            ).fetchall()
        return [self._row_to_calibration(r) for r in rows]

    # ── explainers ───────────────────────────────────────────────────

    def _row_to_explainer(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        calibration = _loads(data.pop("calibration_json", "{}"), {})
        qa_report = _loads(data.pop("qa_report_json", "{}"), {})
        data["calibration"] = calibration if isinstance(calibration, dict) else {}
        data["qa_report"] = qa_report if isinstance(qa_report, dict) else {}
        return data

    def save_explainer(
        self,
        explainer_id: str,
        *,
        paper_id: str,
        user_id: str,
        calibration_id: str | None = None,
        calibration: Any = None,
        html_relpath: str,
        public_html_relpath: str = "",
        qa_report: Any = None,
    ) -> dict[str, Any]:
        now = utc_now()
        cal_json = (
            calibration
            if isinstance(calibration, str)
            else _dumps(calibration if calibration is not None else {})
        )
        qa_json = (
            qa_report
            if isinstance(qa_report, str)
            else _dumps(qa_report if qa_report is not None else {})
        )
        existing = self.conn.execute(
            "SELECT created_at FROM paper_explainers WHERE explainer_id = ?",
            (str(explainer_id),),
        ).fetchone()
        if existing:
            self.conn.execute(
                "UPDATE paper_explainers SET paper_id = ?, user_id = ?, calibration_id = ?, "
                "calibration_json = ?, html_relpath = ?, public_html_relpath = ?, "
                "qa_report_json = ?, updated_at = ? WHERE explainer_id = ?",
                (
                    paper_id,
                    user_id,
                    calibration_id,
                    cal_json,
                    html_relpath,
                    public_html_relpath or "",
                    qa_json,
                    now,
                    str(explainer_id),
                ),
            )
        else:
            self.conn.execute(
                "INSERT INTO paper_explainers(explainer_id, paper_id, user_id, "
                "calibration_id, calibration_json, html_relpath, public_html_relpath, "
                "qa_report_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(explainer_id),
                    paper_id,
                    user_id,
                    calibration_id,
                    cal_json,
                    html_relpath,
                    public_html_relpath or "",
                    qa_json,
                    now,
                    now,
                ),
            )
        self._commit()
        return self.get_explainer(explainer_id) or {}

    def get_explainer(self, explainer_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM paper_explainers WHERE explainer_id = ?",
            (str(explainer_id),),
        ).fetchone()
        return self._row_to_explainer(row) if row else None

    def list_explainers(
        self, user_id: str, paper_id: str | None = None
    ) -> list[dict[str, Any]]:
        if paper_id is not None:
            rows = self.conn.execute(
                "SELECT * FROM paper_explainers WHERE user_id = ? AND paper_id = ? "
                "ORDER BY updated_at DESC, rowid DESC",
                (user_id, paper_id),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM paper_explainers WHERE user_id = ? "
                "ORDER BY updated_at DESC, rowid DESC",
                (user_id,),
            ).fetchall()
        return [self._row_to_explainer(r) for r in rows]

    # ── telemetry ────────────────────────────────────────────────────

    def _row_to_event(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["payload"] = _loads(data.pop("payload_json", "{}"), {})
        data["processed"] = bool(data.get("processed"))
        return data

    def record_event(
        self,
        *,
        paper_id: str,
        user_id: str,
        event_type: str,
        payload: Any = None,
        explainer_id: str | None = None,
    ) -> str:
        event_id = new_event_id("evt")
        payload_json = (
            payload if isinstance(payload, str) else _dumps(payload if payload is not None else {})
        )
        self.conn.execute(
            "INSERT INTO telemetry_events(event_id, paper_id, user_id, explainer_id, "
            "event_type, payload_json, processed, processed_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, NULL, ?)",
            (
                event_id,
                paper_id,
                user_id,
                explainer_id,
                str(event_type),
                payload_json,
                utc_now(),
            ),
        )
        self._commit()
        return event_id

    def pending_events(
        self, limit: int = 100, *, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        try:
            lim = max(1, min(int(limit), 1000))
        except (TypeError, ValueError):
            lim = 100
        if user_id is not None:
            rows = self.conn.execute(
                "SELECT * FROM telemetry_events WHERE processed = 0 AND user_id = ? "
                "ORDER BY created_at ASC, rowid ASC LIMIT ?",
                (str(user_id), lim),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM telemetry_events WHERE processed = 0 "
                "ORDER BY created_at ASC, rowid ASC LIMIT ?",
                (lim,),
            ).fetchall()
        return [self._row_to_event(r) for r in rows]

    def record_event_failure(
        self,
        event_id: str,
        error: str,
        *,
        max_attempts: int = 3,
        now: str | None = None,
    ) -> dict[str, Any]:
        """Track a failed telemetry event; dead-letter only after max_attempts."""
        when = now or utc_now()
        row = self.conn.execute(
            "SELECT attempts FROM telemetry_events WHERE event_id = ?",
            (str(event_id),),
        ).fetchone()
        if row is None:
            return {"updated": False, "attempts": 0, "dead_lettered": False}
        attempts = int(row["attempts"] or 0) + 1
        dead_lettered = attempts >= max(1, int(max_attempts))
        err_text = str(error or "")[:1000]
        if dead_lettered:
            self.conn.execute(
                "UPDATE telemetry_events SET attempts = ?, last_error = ?, "
                "processed = 1, processed_at = ? WHERE event_id = ?",
                (attempts, err_text, when, str(event_id)),
            )
        else:
            self.conn.execute(
                "UPDATE telemetry_events SET attempts = ?, last_error = ? WHERE event_id = ?",
                (attempts, err_text, str(event_id)),
            )
        self._commit()
        return {
            "updated": True,
            "attempts": attempts,
            "dead_lettered": dead_lettered,
        }

    def mark_event_processed(self, event_id: str, *, now: str | None = None) -> bool:
        when = now or utc_now()
        cur = self.conn.execute(
            "UPDATE telemetry_events SET processed = 1, processed_at = ? "
            "WHERE event_id = ? AND processed = 0",
            (when, str(event_id)),
        )
        self._commit()
        return bool(cur.rowcount)

    # ── schema promotion / analogy feedback ──────────────────────────

    def promote_schema(
        self,
        label: str,
        *,
        user_id: str,
        description: str = "",
        source_node_ids: Iterable[str] = (),
        mechanism_tags: Iterable[str] = (),
    ) -> str:
        clean_label = str(label or "").strip() or "unnamed-schema"
        schema_node_id = f"schema:{ir_helpers.slugify(clean_label, max_len=64)}"
        existing = self.get_node(schema_node_id)
        existing_payload = (existing or {}).get("json_payload") or {}
        tags: list[str] = []
        if isinstance(existing_payload, dict):
            tags = list(existing_payload.get("mechanism_tags") or [])
        for tag in mechanism_tags or ():
            text = str(tag).strip()
            if text and text not in tags:
                tags.append(text)
        if clean_label not in tags:
            tags.append(clean_label)
        content = str(description or "").strip() or str(
            (existing or {}).get("content") or clean_label
        )
        self.upsert_node(
            schema_node_id,
            user_id=user_id,
            paper_id=None,
            node_type="schema",
            layer="abstracted",
            title=str((existing or {}).get("title") or clean_label.replace("_", " ").title()),
            content=content,
            json_payload={
                "label": clean_label,
                "description": content,
                "mechanism_tags": tags,
            },
            visibility="public_paper",
            confidence=1.0,
        )
        self.index_vectors(
            schema_node_id,
            f"{clean_label}: {content}",
            f"{clean_label.replace('_', ' ')} {content}",
        )
        for src_id in source_node_ids or ():
            if not src_id or not self.get_node(src_id):
                continue
            self.add_edge(
                src_id,
                schema_node_id,
                "INSTANTIATES_SCHEMA",
                user_id=user_id,
                prov={"schema_label": clean_label, "description": content[:200]},
            )
        self._commit()
        return schema_node_id

    def _ensure_node(self, node_id: str, *, user_id: str, paper_id: str | None) -> dict[str, Any]:
        node = self.get_node(node_id)
        if node:
            return node
        node_type = node_id.split(":", 1)[0] if ":" in node_id else "node"
        return self.upsert_node(
            node_id,
            user_id=user_id,
            paper_id=paper_id,
            node_type=node_type,
            layer="personal",
            title=node_id,
            content="",
            json_payload={},
            visibility="private_user",
        )

    def record_analogy_feedback(
        self,
        *,
        user_id: str,
        paper_id: str,
        explainer_id: str | None = None,
        analogy_id: str,
        verdict: str,
        schema_label: str = "",
        schema_summary: str = "",
        source_domain: str = "",
        source_node_id: str | None = None,
    ) -> dict[str, Any]:
        feedback_id = f"afb_{secrets.token_hex(8)}"
        now = utc_now()
        clean_verdict = str(verdict or "").strip().lower()
        analogy_node_id = (
            str(analogy_id)
            if str(analogy_id).startswith("analogy:")
            else f"analogy:{ir_helpers.slugify(analogy_id, max_len=60)}"
        )
        self.conn.execute(
            "INSERT INTO analogy_feedback(feedback_id, user_id, paper_id, explainer_id, "
            "analogy_id, verdict, schema_label, source_domain, source_node_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                feedback_id,
                user_id,
                paper_id,
                explainer_id,
                analogy_node_id,
                clean_verdict,
                schema_label or "",
                source_domain or "",
                source_node_id,
                now,
            ),
        )
        self._commit()

        # Ensure the analogy node exists so feedback edges satisfy FK constraints.
        analogy_node = self.get_node(analogy_node_id)
        if not analogy_node:
            analogy_node = self.upsert_node(
                analogy_node_id,
                user_id=user_id,
                paper_id=paper_id,
                node_type="analogy",
                layer="personal",
                title=schema_label or analogy_node_id,
                content=schema_summary or "",
                json_payload={
                    "analogy_id": analogy_node_id,
                    "schema_label": schema_label,
                    "schema_summary": schema_summary,
                    "source_domain": source_domain,
                },
                visibility="private_user",
            )
        payload = analogy_node.get("json_payload") or {}
        if isinstance(payload, dict):
            label = schema_label or str(payload.get("schema_label") or "")
            summary = schema_summary or str(payload.get("schema_summary") or "")
            domain = source_domain or str(payload.get("source_domain") or "")
            source_id = source_node_id or payload.get("source_node_id")
            if not label:
                label = str(payload.get("title") or analogy_node.get("title") or analogy_node_id)
        else:
            label, summary, domain, source_id = schema_label, schema_summary, source_domain, source_node_id
        if not label:
            label = schema_label or analogy_node_id
        if not domain:
            domain = source_domain

        schema_node_id = ""
        edge_ids: list[str] = []
        if clean_verdict == "clicked":
            sources: list[str] = [analogy_node_id]
            if source_id and self.get_node(str(source_id)):
                sources.append(str(source_id))
            schema_node_id = self.promote_schema(
                label,
                user_id=user_id,
                description=summary,
                source_node_ids=sources,
                mechanism_tags=[label, domain] if domain else [label],
            )
            edge_ids.append(
                self.add_edge(
                    analogy_node_id,
                    schema_node_id,
                    "EXPLAINS_CLICKED",
                    user_id=user_id,
                    confidence=1.0,
                    prov={
                        "verdict": "clicked",
                        "explainer_id": explainer_id,
                        "source_domain": domain,
                        "feedback_id": feedback_id,
                    },
                )
            )
            if source_id and self.get_node(str(source_id)):
                self.add_edge(
                    str(source_id),
                    schema_node_id,
                    "EXPLAINS_CLICKED",
                    user_id=user_id,
                    prov={"verdict": "clicked", "feedback_id": feedback_id},
                )
        elif clean_verdict == "flopped":
            # Never promote a flopped analogy into a public_paper schema node.
            target = None
            if source_id and self.get_node(str(source_id)):
                target = str(source_id)
            elif self.get_node(f"paper:{paper_id}"):
                target = f"paper:{paper_id}"
            else:
                target = analogy_node_id
            edge_ids.append(
                self.add_edge(
                    analogy_node_id,
                    target,
                    "EXPLAINS_FLOPPED",
                    user_id=user_id,
                    confidence=1.0,
                    prov={
                        "verdict": "flopped",
                        "explainer_id": explainer_id,
                        "source_domain": domain,
                        "schema_label": label,
                        "feedback_id": feedback_id,
                    },
                )
            )
            schema_node_id = ""
        row = self.conn.execute(
            "SELECT * FROM analogy_feedback WHERE feedback_id = ?", (feedback_id,)
        ).fetchone()
        return {
            "feedback_id": feedback_id,
            "user_id": user_id,
            "paper_id": paper_id,
            "explainer_id": explainer_id,
            "analogy_id": analogy_node_id,
            "verdict": clean_verdict,
            "schema_label": label,
            "schema_summary": summary,
            "source_domain": domain,
            "schema_node_id": schema_node_id or None,
            "edge_id": edge_ids[0] if edge_ids else None,
            "edge_ids": edge_ids,
            "promoted": bool(clean_verdict == "clicked" and schema_node_id),
            "created_at": row["created_at"] if row else now,
        }

    def analogy_feedback(
        self,
        *,
        user_id: str,
        paper_id: str,
        explainer_id: str | None = None,
        analogy_id: str,
        verdict: str,
        schema_label: str = "",
        schema_summary: str = "",
        source_domain: str = "",
        source_node_id: str | None = None,
    ) -> dict[str, Any]:
        """Contract alias for :meth:`record_analogy_feedback`."""
        return self.record_analogy_feedback(
            user_id=user_id,
            paper_id=paper_id,
            explainer_id=explainer_id,
            analogy_id=analogy_id,
            verdict=verdict,
            schema_label=schema_label,
            schema_summary=schema_summary,
            source_domain=source_domain,
            source_node_id=source_node_id,
        )


__all__ = [
    "PapersGraph",
    "connect_papers_db",
    "ensure_schema",
    "utc_now",
]

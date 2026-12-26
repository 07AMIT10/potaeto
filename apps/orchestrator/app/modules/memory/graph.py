"""Memory Knowledge Graph extractor and builder.

Constructs a unified knowledge graph combining ~/agent-memory/graph/links.json
and the SQLite memories table, with degree computation and schema normalization.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

VALID_NODE_TYPES = {
    "project",
    "decision",
    "observation",
    "reflection",
    "error",
    "pattern",
    "reference",
}

TYPE_MAP = {
    "session": "observation",
    "intervention": "decision",
    "fact": "observation",
    "preference": "observation",
    "rule": "reference",
    "note": "observation",
}

VALID_LINK_KINDS = {
    "references",
    "parent",
    "causes",
    "supersedes",
    "contradicts",
    "derived-from",
}

KIND_MAP = {
    "caused-by": "causes",
    "causes": "causes",
    "cause": "causes",
    "contradict": "contradicts",
    "contradicts": "contradicts",
    "supersede": "supersedes",
    "supersedes": "supersedes",
    "parent": "parent",
    "child": "parent",
    "derived-from": "derived-from",
    "derived_from": "derived-from",
    "references": "references",
    "reference": "references",
}


def normalize_node_type(raw_type: str | None) -> str:
    """Normalize node type to one of the seven recognized graph node categories."""
    if not raw_type:
        return "observation"
    cleaned = raw_type.strip().lower()
    if cleaned in VALID_NODE_TYPES:
        return cleaned
    return TYPE_MAP.get(cleaned, "observation")


def normalize_link_kind(raw_kind: str | None) -> str:
    """Normalize edge/link kind to one of the six recognized relationship kinds."""
    if not raw_kind:
        return "references"
    cleaned = raw_kind.strip().lower()
    if cleaned in VALID_LINK_KINDS:
        return cleaned
    return KIND_MAP.get(cleaned, "references")


def build_memory_graph(
    db: sqlite3.Connection | None = None,
    links_path: Path | str | None = None,
) -> dict[str, Any]:
    """Build knowledge graph merging ~/agent-memory/graph/links.json and SQLite memories."""
    nodes_by_id: dict[str, dict[str, Any]] = {}
    links: list[dict[str, str]] = []

    # 1. Resolve path to links.json
    resolved_path: Path | None = None
    if links_path is not None:
        resolved_path = Path(links_path)
    elif "AGENT_MEMORY_PATH" in os.environ:
        p = Path(os.environ["AGENT_MEMORY_PATH"])
        if p.is_file():
            resolved_path = p
        elif (p / "graph" / "links.json").exists():
            resolved_path = p / "graph" / "links.json"
        elif (p / "links.json").exists():
            resolved_path = p / "links.json"
        else:
            resolved_path = p / "graph" / "links.json"
    else:
        resolved_path = Path.home() / "agent-memory" / "graph" / "links.json"

    # 2. Ingest from links.json if available
    if resolved_path and resolved_path.exists():
        try:
            with open(resolved_path, encoding="utf-8") as f:
                data = json.load(f)

            raw_nodes = data.get("nodes", [])
            for n in raw_nodes:
                if not isinstance(n, dict):
                    continue
                nid = str(n.get("id", "")).strip()
                if not nid:
                    continue

                nodes_by_id[nid] = {
                    "id": nid,
                    "title": str(n.get("title", nid)),
                    "type": normalize_node_type(n.get("type")),
                    "importance": float(n.get("importance", 0.7)),
                    "confidence": float(n.get("confidence", 0.8)),
                    "degree": 0,
                    "project": str(n.get("project", "_global")),
                    "status": "active",
                }

            # Edges may be named 'edges' or 'links'
            raw_edges = data.get("edges") or data.get("links") or []
            for e in raw_edges:
                if not isinstance(e, dict):
                    continue
                src = str(e.get("source", "")).strip()
                tgt = str(e.get("target", "")).strip()
                if not src or not tgt:
                    continue

                raw_kind = e.get("kind") or e.get("type") or "references"
                links.append(
                    {
                        "source": src,
                        "target": tgt,
                        "kind": normalize_link_kind(raw_kind),
                    }
                )
        except Exception as exc:
            logger.warning("Failed to load graph from %s: %s", resolved_path, exc)

    # 3. Ingest from SQLite memories table if db connection is provided
    if db is not None:
        try:
            rows = db.execute(
                """
                SELECT id, content, kind, confidence, supersedes, scope, entity_id, status
                FROM memories
                WHERE deleted = 0
                """
            ).fetchall()

            for row in rows:
                mid = str(row["id"])
                content = str(row["content"] or "")
                title = content.split("\n")[0][:100] if content else mid
                kind = str(row["kind"] or "observation")
                confidence = float(row["confidence"] or 0.8)
                supersedes = str(row["supersedes"]) if row["supersedes"] else None
                project = str(row["scope"] or row["entity_id"] or "_global")
                status = str(row["status"] or "active")

                node_type = normalize_node_type(kind)

                if mid not in nodes_by_id:
                    nodes_by_id[mid] = {
                        "id": mid,
                        "title": title,
                        "type": node_type,
                        "importance": round(min(1.0, max(0.1, confidence * 0.9)), 2),
                        "confidence": round(confidence, 2),
                        "degree": 0,
                        "project": project,
                        "status": status,
                    }
                else:
                    nodes_by_id[mid]["status"] = status

                # Link if supersedes an older memory
                if supersedes:
                    links.append(
                        {
                            "source": mid,
                            "target": supersedes,
                            "kind": "supersedes",
                        }
                    )
        except Exception as exc:
            logger.warning("Failed to load memories from SQLite: %s", exc)

    # 4. Synthesize missing nodes referenced by links
    for link in links:
        for endpoint in (link["source"], link["target"]):
            if endpoint not in nodes_by_id:
                ptype = "project" if endpoint.startswith("project") else "reference"
                nodes_by_id[endpoint] = {
                    "id": endpoint,
                    "title": endpoint,
                    "type": ptype,
                    "importance": 0.7,
                    "confidence": 0.8,
                    "degree": 0,
                    "project": "projects" if endpoint.startswith("project") else "_global",
                    "status": "active",
                }

    # 5. Compute degree for all nodes
    degree_counts: dict[str, int] = defaultdict(int)
    for link in links:
        degree_counts[link["source"]] += 1
        degree_counts[link["target"]] += 1

    for nid, node in nodes_by_id.items():
        node["degree"] = degree_counts[nid]

    return {
        "nodes": list(nodes_by_id.values()),
        "links": links,
    }


__all__ = ["build_memory_graph", "normalize_node_type", "normalize_link_kind"]

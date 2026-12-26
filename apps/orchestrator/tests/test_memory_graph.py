"""Tests for Knowledge Graph extraction, normalization, and API endpoint."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.modules.memory.graph import (
    build_memory_graph,
    normalize_link_kind,
    normalize_node_type,
)
from app.modules.memory.service import MemoryService


def test_normalize_node_type():
    assert normalize_node_type("decision") == "decision"
    assert normalize_node_type("project") == "project"
    assert normalize_node_type("session") == "observation"
    assert normalize_node_type("intervention") == "decision"
    assert normalize_node_type("fact") == "observation"
    assert normalize_node_type("unknown_xyz") == "observation"
    assert normalize_node_type(None) == "observation"


def test_normalize_link_kind():
    assert normalize_link_kind("parent") == "parent"
    assert normalize_link_kind("references") == "references"
    assert normalize_link_kind("caused-by") == "causes"
    assert normalize_link_kind("supersedes") == "supersedes"
    assert normalize_link_kind("contradicts") == "contradicts"
    assert normalize_link_kind("derived_from") == "derived-from"
    assert normalize_link_kind("unknown_link") == "references"
    assert normalize_link_kind(None) == "references"


def test_build_memory_graph_from_json(tmp_path: Path):
    links_file = tmp_path / "links.json"
    dummy_data = {
        "nodes": [
            {
                "id": "node_1",
                "title": "Node 1 Title",
                "type": "decision",
                "project": "proj_a",
                "importance": 0.9,
                "confidence": 0.95,
            },
            {
                "id": "node_2",
                "title": "Node 2 Title",
                "type": "observation",
                "project": "proj_a",
            },
        ],
        "edges": [
            {
                "source": "node_1",
                "target": "node_2",
                "kind": "references",
            },
            {
                "source": "node_1",
                "target": "external_proj",
                "type": "parent",
            },
        ],
    }
    links_file.write_text(json.dumps(dummy_data))

    graph = build_memory_graph(db=None, links_path=links_file)

    nodes = {n["id"]: n for n in graph["nodes"]}
    assert "node_1" in nodes
    assert "node_2" in nodes
    assert "external_proj" in nodes  # Synthesized missing endpoint
    assert nodes["node_1"]["type"] == "decision"
    assert nodes["node_1"]["degree"] == 2  # Connected to node_2 and external_proj
    assert nodes["node_2"]["degree"] == 1
    assert nodes["external_proj"]["degree"] == 1

    links = graph["links"]
    assert len(links) == 2
    assert links[0] == {"source": "node_1", "target": "node_2", "kind": "references"}
    assert links[1] == {"source": "node_1", "target": "external_proj", "kind": "parent"}


def test_build_memory_graph_from_sqlite(db):
    svc = MemoryService(db)
    m1 = svc.add(
        user_id="u_test",
        entity_id=None,
        kind="fact",
        content="First memory item",
        source="user",
        source_ref=None,
        confidence=0.9,
        scope="project:alpha",
        sensitivity="normal",
        user_confirmed=True,
    )
    m2 = svc.add(
        user_id="u_test",
        entity_id=None,
        kind="fact",
        content="Superseding memory item",
        source="user",
        source_ref=None,
        confidence=0.95,
        scope="project:alpha",
        sensitivity="normal",
        user_confirmed=True,
    )
    # Supersede m1 with m2
    svc.supersede(m1.id, m2.id)

    # Empty file path to test SQLite ingestion only
    non_existent = Path("/tmp/does_not_exist_links_123.json")
    graph = build_memory_graph(db=db, links_path=non_existent)

    nodes = {n["id"]: n for n in graph["nodes"]}
    assert m1.id in nodes
    assert m2.id in nodes
    assert nodes[m1.id]["degree"] >= 1
    assert nodes[m2.id]["degree"] >= 1

    supersedes_links = [l for l in graph["links"] if l["kind"] == "supersedes"]
    assert len(supersedes_links) >= 1
    assert supersedes_links[0]["source"] == m2.id
    assert supersedes_links[0]["target"] == m1.id


def test_graph_includes_memory_status(db):
    svc = MemoryService(db)
    m = svc.add(
        "u1", "e1", "fact", "Alex likes tea", "user", None, 0.9, "global", "normal", True
    )
    svc.retract(m.id)
    graph = build_memory_graph(db=db)
    node = next(n for n in graph["nodes"] if n["id"] == m.id)
    assert node["status"] == "retracted"


def test_graph_defaults_json_and_synthetic_nodes_to_active(tmp_path: Path):
    links_file = tmp_path / "links.json"
    links_file.write_text(
        json.dumps(
            {
                "nodes": [{"id": "node_1", "title": "Node 1", "type": "decision"}],
                "edges": [{"source": "node_1", "target": "node_missing"}],
            }
        )
    )
    graph = build_memory_graph(db=None, links_path=links_file)
    nodes = {n["id"]: n for n in graph["nodes"]}
    assert nodes["node_1"]["status"] == "active"
    assert nodes["node_missing"]["status"] == "active"


def test_memory_graph_api_auth(client):
    res = client.get("/v1/memory/graph")
    assert res.status_code == 401


def test_memory_graph_api_success(client, paired_device, api_db, tmp_path: Path, monkeypatch):
    test_links = tmp_path / "links.json"
    test_links.write_text(
        json.dumps(
            {
                "nodes": [
                    {
                        "id": "item_1",
                        "title": "Item 1",
                        "type": "pattern",
                        "project": "core",
                    }
                ],
                "edges": [],
            }
        )
    )
    monkeypatch.setenv("AGENT_MEMORY_PATH", str(tmp_path))

    headers = {"Authorization": f"Bearer {paired_device.token}"}
    res = client.get("/v1/memory/graph", headers=headers)
    assert res.status_code == 200
    payload = res.json()
    assert "nodes" in payload
    assert "links" in payload
    assert any(n["id"] == "item_1" for n in payload["nodes"])

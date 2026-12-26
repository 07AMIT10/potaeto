"""Unified search and recall tests across every Potaeto data source."""

from __future__ import annotations

import json
import sqlite3

from mcp_fixtures import env_for, seed_workspace

from app.modules.mcp.config import load_settings
from app.modules.mcp.db import DatabaseAdapter
from app.modules.mcp.service import PotaetoService


def _service(paths):
    settings = load_settings(env_for(paths), transport="stdio")
    return PotaetoService(DatabaseAdapter(settings), settings)


def test_search_finds_all_text_sources_and_filters_deleted_or_retracted(tmp_path):
    paths = seed_workspace(tmp_path)
    svc = _service(paths)
    result = svc.search("Atlas module")
    assert result["query"] == "Atlas module"
    assert result["count"] <= 10
    assert result["count"] >= 5
    hits = result["hits"]
    sources = {h["source"] for h in hits}
    assert {"journal", "voice", "chat", "note", "memory"} <= sources
    ids = {(h["source"], h["id"]) for h in hits}
    assert ("journal", "j_alpha") in ids
    assert ("voice", "wclip_1") in ids
    assert ("chat", "m_2") in ids
    assert ("note", "note_atlas") in ids
    assert ("memory", "mem_atlas") in ids
    forbidden = {"j_deleted", "wclip_pending", "m_deleted", "note_deleted", "mem_deleted", "mem_retracted", "act_dismissed"}
    assert not any(h["id"] in forbidden for h in hits)
    for hit in hits:
        assert set(hit) >= {"source", "id", "title", "date", "score", "snippet"}
        assert hit["snippet"]
        assert isinstance(hit["score"], float)
    scores = [h["score"] for h in hits]
    assert scores == sorted(scores, reverse=True)


def test_search_respects_source_filter_and_limit(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    only_journal = svc.search("Atlas module", sources=["journal"])
    assert [h["id"] for h in only_journal["hits"]] == ["j_alpha"]
    svc_only = svc.search("Atlas module", sources=["voice"])
    assert [h["id"] for h in svc_only["hits"]] == ["wclip_1"]
    assert "Atlas" in svc_only["hits"][0]["snippet"]
    limited = svc.search("Atlas module", limit=2)
    assert len(limited["hits"]) == 2
    # Unknown source names are ignored with a warning rather than crashing.
    unknown = svc.search("Atlas", sources=["nope", "journal"])
    assert unknown["warnings"]
    assert all(h["source"] == "journal" for h in unknown["hits"])


def test_search_date_bounds_are_inclusive_and_handle_date_only(tmp_path):
    svc = _service(seed_workspace(tmp_path))

    day20 = svc.search("Atlas module", since="2026-12-20", until="2026-12-20")
    ids = {h["id"] for h in day20["hits"]}
    assert "j_alpha" in ids
    assert "note_atlas" in ids
    assert "m_2" not in ids  # Dec 21

    day21 = svc.search("Atlas module", since="2026-12-21", until="2026-12-21")
    assert any(h["id"] == "m_2" for h in day21["hits"])
    assert not any(h["id"] == "j_alpha" for h in day21["hits"])

    sourdough = svc.search("sourdough", since="2026-12-10", until="2026-12-10")
    assert {h["id"] for h in sourdough["hits"]} >= {"j_old", "note_bread"}


def test_search_match_all_requires_every_term(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    any_hits = svc.search("Atlas park", match="any", limit=20)
    all_hits = svc.search("Atlas park", match="all", limit=20)
    assert any(h["id"] for h in any_hits["hits"])
    all_ids = {h["id"] for h in all_hits["hits"]}
    assert "j_alpha" in all_ids
    assert "note_atlas" not in all_ids
    assert "m_2" not in all_ids


def test_search_handles_punctuation_quotes_and_filler_queries(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    quoted = svc.search('"Atlas module"!!!')
    assert any(h["id"] == "j_alpha" for h in quoted["hits"])
    filler = svc.search("what did I tell potaeto about the")
    assert "hits" in filler
    empty = svc.search("   ")
    assert empty["hits"] == []
    assert empty["count"] == 0


def test_search_covers_structured_sources(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    movement = svc.search("park", sources=["movement"])
    assert [h["id"] for h in movement["hits"]] == ["act_walk1"]
    assert movement["hits"][0]["meta"]["distance_m"] == 5000.0

    place = svc.search("Sample Park", sources=["place"])
    assert [h["id"] for h in place["hits"]] == ["plc_park"]

    wearable = svc.search("sleep", sources=["wearable_day"])
    assert [h["id"] for h in wearable["hits"]] == ["2026-12-22"]
    assert wearable["hits"][0]["meta"]["sleep_tst_min"] == 390.0

    goal = svc.search("focus", sources=["goal"])
    assert [h["id"] for h in goal["hits"]] == ["goal_1"]

    work = svc.search("Atomic Habits", sources=["work"])
    assert [h["id"] for h in work["hits"]] == ["w_book"]

    paper = svc.search("attention", sources=["paper"])
    assert [h["id"] for h in paper["hits"]] == ["p_paper"]

    pattern = svc.search("desk lamp", sources=["pattern"])
    assert [h["id"] for h in pattern["hits"]] == ["pat_1"]


def test_recall_returns_richer_context_blocks_for_each_source(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    result = svc.recall("Atlas module", limit=8, max_chars=12000)
    assert result["count"] == len(result["items"])
    by_source = {}
    for item in result["items"]:
        by_source.setdefault(item["source"], []).append(item)
        assert {"source", "id", "title", "date", "score", "text"} <= set(item)

    journal = next(i for i in by_source["journal"] if i["id"] == "j_alpha")
    assert journal["summary"]["facts"][0] == "Building the Atlas module"
    assert "Atlas module" in journal["transcript"]
    assert journal["prompt"] == "What stood out today?"

    voice = next(i for i in by_source["voice"] if i["id"] == "wclip_1")
    assert "Atlas module" in voice["transcript"]
    assert voice["note"]["id"] == "note_voice"
    assert voice["duration_ms"] == 60000

    chat = next(i for i in by_source["chat"] if i["id"] == "m_2")
    assert chat["conversation_id"] == "c_chat1"
    win_ids = [m["id"] for m in chat["messages"]]
    assert "m_2" in win_ids
    assert "m_1" in win_ids and "m_4" in win_ids
    assert "m_deleted" not in win_ids

    note = next(i for i in by_source["note"] if i["id"] == "note_atlas")
    assert note["quote"] == "build a modular Atlas module"
    assert "atlas" in note["tags"]

    memory = next(i for i in by_source["memory"] if i["id"] == "mem_atlas")
    assert "Atlas module" in memory["text"]
    assert memory["source_ref"] == "journal/session-atlas"


def test_recall_enforces_char_budget_and_marks_truncation(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    result = svc.recall("Atlas module movement park walk", limit=10, max_chars=1400)
    encoded = json.dumps(result, ensure_ascii=False)
    assert len(encoded) <= 1400
    assert result["truncated"] is True
    assert result["count"] <= 10


def test_search_and_recall_degrade_gracefully_for_empty_database(tmp_path):
    empty_db = tmp_path / "empty.db"
    conn = sqlite3.connect(empty_db)
    conn.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    paths = {
        "db_path": empty_db,
        "telemetry_db_path": tmp_path / "missing_telemetry.db",
        "host_db_path": tmp_path / "missing_host.db",
        "papers_db_path": tmp_path / "missing_papers.db",
    }
    svc = _service(paths)
    result = svc.search("anything")
    assert result["hits"] == []
    assert result["warnings"]
    recalled = svc.recall("anything")
    assert recalled["items"] == []
    assert recalled["warnings"]

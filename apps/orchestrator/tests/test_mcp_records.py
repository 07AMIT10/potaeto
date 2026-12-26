"""Tests for get/list/timeline/overview/query service methods."""

from __future__ import annotations

import json

import pytest
from mcp_fixtures import env_for, seed_workspace

from app.modules.mcp.config import load_settings
from app.modules.mcp.db import DatabaseAdapter, QueryError
from app.modules.mcp.service import PotaetoService


def _service(paths):
    settings = load_settings(env_for(paths), transport="stdio")
    return PotaetoService(DatabaseAdapter(settings), settings)


# --- get ------------------------------------------------------------------


def test_get_auto_detects_journal_and_includes_summary_segments_bubbles_and_memories(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    result = svc.get("j_alpha")
    assert result["kind"] == "journal"
    rec = result["record"]
    assert rec["id"] == "j_alpha"
    assert rec["prompt_text"] == "What stood out today?"
    assert rec["summary"]["facts"] == ["Building the Atlas module", "Walked in the park"]
    assert "Atlas module" in rec["transcript_text"]
    assert [s["seq"] for s in rec["segments"]] == [0, 1]
    assert rec["bubbles"][0]["text"] == "Atlas module idea noted"
    assert any(m["id"] == "mem_walk" for m in rec["linked_memories"])

    with pytest.raises(ValueError):
        svc.get("j_deleted")
    with pytest.raises(ValueError):
        svc.get("does-not-exist")
    with pytest.raises(ValueError):
        svc.get("j_alpha", kind="note")


def test_get_voice_clip_includes_linked_note_and_chain(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    explicit = svc.get("wclip_1", kind="voice")
    assert explicit["kind"] == "voice"
    rec = explicit["record"]
    assert rec["id"] == "wclip_1"
    assert "Atlas module" in rec["transcript_text"]
    assert rec["transcript_status"] == "done"
    assert rec["note"]["id"] == "note_voice"
    assert {c["id"] for c in rec["chain"]} == {"wclip_1"}
    assert rec["session_id"] == "ws_1"


def test_get_conversation_and_message_and_aliases(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    conv = svc.get("c_chat1")
    assert conv["kind"] == "conversation"
    messages = conv["record"]["messages"]
    ids = [m["id"] for m in messages]
    assert "m_2" in ids
    assert "m_deleted" not in ids
    assert all("content" in m for m in messages)

    msg = svc.get("m_2")
    assert msg["kind"] == "message"
    rec = msg["record"]
    assert rec["id"] == "m_2"
    assert rec["conversation"]["id"] == "c_chat1"
    assert rec["conversation"]["title"] == "Evening chat"
    window_ids = [m["id"] for m in rec["messages"]]
    assert "m_2" in window_ids and "m_1" in window_ids and "m_4" in window_ids
    assert "m_deleted" not in window_ids

    alias = svc.get("m_2", kind="chat")
    assert alias["kind"] == "message"
    alias_conv = svc.get("c_chat1", kind="chat")
    assert alias_conv["kind"] == "conversation"
    with pytest.raises(ValueError):
        svc.get("m_deleted")


def test_get_note_memory_movement_place_wearables(tmp_path):
    svc = _service(seed_workspace(tmp_path))

    note = svc.get("note_atlas")["record"]
    assert note["title"] == "Atlas module idea"
    assert note["tags"] == ["idea", "atlas"]
    assert note["status"] == "confirmed"
    with pytest.raises(ValueError):
        svc.get("note_deleted")

    memory = svc.get("mem_atlas")["record"]
    assert "Atlas module plan" in memory["content"]
    assert memory["edges"] == [{"from_id": "mem_atlas", "to_id": "mem_walk", "kind": "related"}]
    with pytest.raises(ValueError):
        svc.get("mem_deleted")

    movement = svc.get("act_walk1")["record"]
    assert movement["distance_m"] == 5000.0
    assert movement["place"]["name"] == "Sample Park"
    assert [e["kind"] for e in movement["events"]] == ["start", "stop"]
    assert len(movement["laps"]) == 1
    assert "route" not in movement
    routed = svc.get("act_walk1", include=["route"])["record"]
    assert len(routed["route"]) == 3
    assert abs(routed["route"][0]["lat"] - 10.0) < 1e-6
    with pytest.raises(ValueError):
        svc.get("act_dismissed")

    place = svc.get("plc_park")["record"]
    assert place["name"] == "Sample Park"
    assert place["recent_session_ids"] == ["act_walk1"]

    day = svc.get("2026-12-22")["record"]
    assert day["local_date"] == "2026-12-22"
    assert day["metrics"]["sleep_tst_min"] == 390.0
    assert "series" not in json.dumps(day.get("body") or {})

    session = svc.get("ws_1", kind="wearable")["record"]
    assert session["id"] == "ws_1"
    assert session["analytics"]["hr_bpm_est"] == 72.5
    assert [c["id"] for c in session["audio_clips"]] == ["wclip_1", "wclip_pending"]


def test_get_goal_work_paper_pattern_episode_job(tmp_path):
    svc = _service(seed_workspace(tmp_path))

    goal = svc.get("goal_1")["record"]
    assert goal["title"] == "Build the Atlas module"
    assert len(goal["milestones"]) == 1
    assert len(goal["progress"]) == 1

    work = svc.get("w_book")["record"]
    assert work["author"] == "Alex Author"
    assert work["progress"][0]["percent"] == 42.0
    assert work["bookmarks"][0]["label"] == "Key idea"
    assert work["chapters"][0]["title"] == "Systems over goals"

    paper = svc.get("p_paper")["record"]
    assert paper["authors"] == ["Alex Author"]
    assert "attention" in paper["abstract"].lower()
    assert paper["explainers"][0]["explainer_id"] == "ex_1"

    pattern = svc.get("pat_1")["record"]
    assert pattern["name"] == "Evening desk lamp"
    assert pattern["episodes"][0]["id"] == "ep_1"

    episode = svc.get("ep_1")["record"]
    assert episode["signals"]["light"] == "+50"
    assert episode["pattern_name"] == "Evening desk lamp"

    job = svc.get("job_1")["record"]
    assert job["name"] == "Digest"
    assert job["runs"] == []


def test_get_respects_max_chars_and_unknown_kind(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    tiny = svc.get("j_alpha", max_chars=600)
    assert len(json.dumps(tiny, ensure_ascii=False)) <= 600
    with pytest.raises(ValueError):
        svc.get("j_alpha", kind="bogus")
    with pytest.raises(ValueError):
        svc.get("pat_missing", kind="pattern")


# --- list -----------------------------------------------------------------


def test_list_journal_voice_chat_messages_notes_memories(tmp_path):
    svc = _service(seed_workspace(tmp_path))

    journal = svc.list("journal")
    assert [i["id"] for i in journal["items"]] == ["j_alpha", "j_old"]
    assert journal["total"] == 2
    assert svc.list("journal", query="Atlas")["items"][0]["id"] == "j_alpha"

    voice = svc.list("voice")
    assert {i["id"] for i in voice["items"]} == {"wclip_1", "wclip_pending"}

    chats = svc.list("chat")
    assert [i["id"] for i in chats["items"]] == ["c_chat1", "c_chat2"]
    assert chats["items"][0]["message_count"] == 6

    messages = svc.list("message", conversation_id="c_chat1", limit=3)
    assert len(messages["items"]) == 3
    assert all(i["conversation_id"] == "c_chat1" for i in messages["items"])
    assert messages["total"] > 3

    notes = svc.list("note", status="confirmed")
    assert [i["id"] for i in notes["items"]] == ["note_atlas"]

    memories = svc.list("memory")
    assert {i["id"] for i in memories["items"]} == {"mem_atlas", "mem_walk"}
    assert svc.list("memory", status="retracted")["items"][0]["id"] == "mem_retracted"


def test_list_movement_with_totals_and_filters(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    listing = svc.list("movement")
    assert [i["id"] for i in listing["items"]] == ["act_walk1"]
    assert listing["summary"]["count"] == 1
    assert listing["summary"]["distance_m"] == 5000.0
    assert listing["summary"]["duration_s"] == 3600.0
    assert listing["summary"]["by_kind"] == {"walk": 1}
    dismissed = svc.list("movement", status="dismissed")
    assert [i["id"] for i in dismissed["items"]] == ["act_dismissed"]
    walk = svc.list("movement", kind="walk", since="2026-12-22", until="2026-12-22")
    assert [i["id"] for i in walk["items"]] == ["act_walk1"]
    run = svc.list("movement", kind="run")
    assert run["items"] == []


def test_list_wearables_goals_works_papers_patterns_episodes_places_jobs(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    days = svc.list("wearable_day")
    assert [i["id"] for i in days["items"]] == ["2026-12-22"]
    assert days["items"][0]["sleep_tst_min"] == 390.0

    wearable = svc.list("wearable")
    assert [i["id"] for i in wearable["items"]] == ["ws_1"]

    goals = svc.list("goal")
    assert [i["id"] for i in goals["items"]] == ["goal_1"]
    works = svc.list("work")
    assert [i["id"] for i in works["items"]] == ["w_book"]
    papers = svc.list("paper")
    assert [i["id"] for i in papers["items"]] == ["p_paper"]
    patterns = svc.list("pattern", status="named")
    assert [i["id"] for i in patterns["items"]] == ["pat_1"]
    episodes = svc.list("episode")
    assert [i["id"] for i in episodes["items"]] == ["ep_1"]
    places = svc.list("place")
    assert [i["id"] for i in places["items"]] == ["plc_park"]
    jobs = svc.list("job")
    assert [i["id"] for i in jobs["items"]] == ["job_1"]


def test_list_pagination_and_validation(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    page = svc.list("journal", limit=1, offset=1)
    assert page["items"][0]["id"] == "j_old"
    assert page["total"] == 2
    assert page["offset"] == 1
    with pytest.raises(ValueError):
        svc.list("bogus")
    with pytest.raises(ValueError):
        svc.list("journal", limit=0)


# --- timeline -------------------------------------------------------------


def test_timeline_merges_sources_chronologically_with_filters(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    events = svc.timeline(
        since="2026-12-20",
        until="2026-12-22",
        sources=["journal", "voice", "movement", "wearable_day", "note"],
        order="asc",
    )
    pairs = [(e["source"], e["id"]) for e in events["events"]]
    assert ("journal", "j_alpha") in pairs
    assert ("voice", "wclip_1") in pairs
    assert ("movement", "act_walk1") in pairs
    assert ("wearable_day", "2026-12-22") in pairs
    assert ("note", "note_atlas") in pairs
    assert not any(e["id"] in {"j_deleted", "act_dismissed"} for e in events["events"])
    dates = [e["date"] for e in events["events"]]
    assert dates == sorted(dates)
    assert events["count"] == len(events["events"])

    desc = svc.timeline(
        since="2026-12-20", until="2026-12-22", sources=["journal", "movement"], order="desc"
    )
    d_pairs = [(e["source"], e["id"]) for e in desc["events"]]
    assert d_pairs[0] == ("movement", "act_walk1")
    assert d_pairs[-1] == ("journal", "j_alpha")

    limited = svc.timeline(limit=1, sources=["journal", "movement"])
    assert len(limited["events"]) == 1
    with pytest.raises(ValueError):
        svc.timeline(order="sideways")


# --- overview -------------------------------------------------------------


def test_overview_reports_counts_ranges_and_excludes_secrets(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    data = svc.overview()
    assert data["server"]["name"] == "potaeto"
    assert data["server"]["read_only"] is True
    assert data["server"]["role"] == "local"
    assert data["databases"]["potaeto"]["available"] is True
    assert data["databases"]["potaeto"]["schema_version"] >= 34
    assert data["databases"]["telemetry"]["available"] is True
    assert data["databases"]["host"]["available"] is True
    assert data["databases"]["papers"]["available"] is True
    counts = data["sources"]
    assert counts["journal"]["active"] == 2
    assert counts["journal"]["deleted"] == 1
    assert counts["chat"]["conversations"] == 2
    assert counts["chat"]["messages_non_deleted"] == 7
    assert counts["voice"]["clips"] == 2
    assert counts["voice"]["transcript_done"] == 1
    assert counts["notes"]["active"] == 3
    assert counts["memories"]["active"] == 2
    assert counts["movement"]["recorded_or_candidate"] == 1
    assert counts["wearable"]["days"] == 1
    assert counts["goals"]["count"] == 1
    assert counts["library"]["works"] == 1
    assert counts["papers"]["count"] == 1
    assert counts["patterns"]["count"] == 1
    assert data["source_catalog"]
    dumped = json.dumps(data)
    assert "secret-hash" not in dumped
    assert "fixture-hash" not in dumped
    assert "ics_token_hash" not in dumped


# --- query ----------------------------------------------------------------


def test_query_wraps_guarded_sql_for_each_database(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    potaeto = svc.query(
        "potaeto",
        "SELECT id FROM journal_entries WHERE deleted_at IS NULL ORDER BY id",
    )
    assert [r["id"] for r in potaeto["rows"]] == ["j_alpha", "j_old"]
    telemetry = svc.query("telemetry", "SELECT temp_avg FROM telemetry_1m")
    assert telemetry["rows"] == [{"temp_avg": 21.5}]
    host = svc.query("host", "SELECT cpu_temp_c FROM host_samples")
    assert host["rows"] == [{"cpu_temp_c": 48.0}]
    with pytest.raises(QueryError):
        svc.query("potaeto", "SELECT * FROM settings")
    with pytest.raises(QueryError):
        svc.query("potaeto", "DELETE FROM journal_entries")
    with pytest.raises(QueryError):
        svc.query("unknown", "SELECT 1")
    # limit argument is respected and clamped to adapter max
    tiny = svc.query("potaeto", "SELECT id FROM journal_entries", limit=1)
    assert tiny["row_count"] == 1
    assert tiny["truncated"] is True

"""Regression tests for retrieval quality, source intents, timezone, and payload budget."""

from __future__ import annotations

import json
import sqlite3

from mcp_fixtures import env_for, seed_workspace

from app.modules.mcp.config import load_settings
from app.modules.mcp.db import DatabaseAdapter
from app.modules.mcp.service import PotaetoService
from app.modules.mcp.text import parse_bound, tokenize_query


def _service(paths, **extra):
    settings = load_settings(env_for(paths, **extra), transport="stdio")
    return PotaetoService(DatabaseAdapter(settings), settings)


def _add_crowding(paths):
    conn = sqlite3.connect(paths["db_path"])
    for i in range(30):
        conn.execute(
            "INSERT INTO messages (id, seq, conversation_id, user_id, role, content, created_at) "
            "VALUES (?, ?, 'c_chat1', 'u_local', 'user', ?, ?)",
            (
                f"m_crowd_{i}",
                100 + i,
                f"Crowded message {i}: walk and sleep update.",
                f"2026-12-22T10:{i:02d}:00",
            ),
        )
        conn.execute(
            "INSERT INTO memories (id, user_id, kind, content, source, confidence, scope, status, deleted, created_at, updated_at) "
            "VALUES (?, 'u_local', 'fact', ?, 'opencode', 0.5, 'global', 'active', 0, ?, ?)",
            (
                f"mem_crowd_{i}",
                f"Crowded memory {i}: walk and sleep note.",
                f"2026-12-22 11:{i:02d}:00",
                f"2026-12-22 11:{i:02d}:00",
            ),
        )
    conn.commit()
    conn.close()


def _add_long_journal(paths):
    conn = sqlite3.connect(paths["db_path"])
    long_text = "longtopic " + ("deep context " * 2000)
    summary = json.dumps(
        {
            "facts": ["Long synthetic journal fact about longtopic"],
            "people": ["Alex"],
            "open_loops": [],
            "verbatim_quote": "longtopic quote",
            "mood_language": "neutral",
            "crisis_flag": False,
        }
    )
    conn.execute(
        "INSERT INTO journal_entries (id, user_id, device_id, session_id, captured_at, state, "
        "duration_sec, modality, prompt_text, segment_count, transcript_text, transcript_status, "
        "summary_json, summary_status) VALUES ('j_long', 'u_local', 'd_journal', 'sess-long', "
        "'2026-12-23T10:00:00.000Z', 'server_verified', 3000.0, 'video', 'Long prompt', 1, ?, "
        "'done', ?, 'done')",
        (long_text, summary),
    )
    conn.execute(
        "INSERT INTO journal_fts (entry_id, user_id, summary, transcript) VALUES ('j_long', 'u_local', ?, ?)",
        ("Long synthetic journal fact about longtopic", long_text),
    )
    conn.commit()
    conn.close()


def test_timezone_date_bounds_respect_user_zone():
    start = parse_bound("2026-12-24", tz_name="America/New_York")
    end = parse_bound("2026-12-24", end=True, tz_name="America/New_York")
    # 2026-12-24 in New York (EST, UTC-5) spans 05:00 UTC to 04:59:59.999999 next day.
    assert start == "2026-12-24 05:00:00.000000"
    assert end == "2026-12-25 04:59:59.999999"
    assert parse_bound("2026-12-24") == "2026-12-24 00:00:00.000000"


def test_tokenizer_contractions_fillers_and_short_terms(tmp_path):
    tokens = tokenize_query("what's my sleep and HR show last week")
    assert "sleep" in tokens.terms
    assert "hr" in tokens.terms
    assert "what's" not in tokens.terms
    assert "show" not in tokens.terms
    assert "last" not in tokens.terms
    assert "week" not in tokens.terms

    paths = seed_workspace(tmp_path)
    conn = sqlite3.connect(paths["db_path"])
    conn.execute(
        "INSERT INTO notes (id, user_id, title, quote, body, source, status, tags_json, "
        "captured_at, created_at, updated_at) VALUES ('note_through', 'u_local', 'Night bake', "
        "'Bake through the night', 'Bake through the night at high heat', 'manual', 'confirmed', "
        "'[]', '2026-12-20T12:00:00+00:00', '2026-12-20T12:00:00+00:00', "
        "'2026-12-20T12:00:00+00:00')"
    )
    conn.commit()
    conn.close()
    svc = _service(paths)
    assert svc.search("hr", sources=["note"])["hits"] == []


def test_recall_surfaces_structured_sources_under_chat_memory_crowding(tmp_path):
    paths = seed_workspace(tmp_path)
    _add_crowding(paths)
    svc = _service(paths)

    walk = svc.recall("walk", limit=8, max_chars=12000)
    sources = {i["source"] for i in walk["items"]}
    assert "movement" in sources
    assert "journal" in sources
    assert walk["source_counts"]
    assert "shown_counts" in walk
    assert walk["truncated"] is True
    # Chat contributions are capped per conversation (at most 2 each).
    chat_items = [i for i in walk["items"] if i["source"] == "chat"]
    per_conv: dict[str, int] = {}
    for item in chat_items:
        key = str(item.get("conversation_id"))
        per_conv[key] = per_conv.get(key, 0) + 1
    assert all(count <= 2 for count in per_conv.values())

    sleep = svc.recall("sleep", limit=8, max_chars=12000)
    assert "wearable_day" in {i["source"] for i in sleep["items"]}

    search = svc.search("walk", limit=12)
    top_sources = [h["source"] for h in search["hits"][:6]]
    assert "movement" in top_sources
    assert search["source_counts"]
    assert "has_more" in search


def test_recall_adaptive_budget_and_no_duplicate_payload_fields(tmp_path):
    paths = seed_workspace(tmp_path)
    _add_long_journal(paths)
    svc = _service(paths)

    one = svc.recall("longtopic", sources=["journal"], limit=1, max_chars=50000)
    assert one["count"] == 1
    item = one["items"][0]
    assert len(item["transcript"]) > 4000
    assert item["text"] != item["transcript"]
    assert one["truncated"] is True  # full 24k transcript still exceeds cap

    many = svc.recall("Atlas module", limit=8, max_chars=12000)
    for item in many["items"]:
        if item["source"] == "journal":
            assert len(item.get("text", "")) <= 400
        if item["source"] == "note":
            assert len(item.get("text", "")) <= 240
    assert len(json.dumps(many, ensure_ascii=False)) <= 12000


def test_recall_source_intents_autobrowse_and_hints(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    goals = svc.recall("what are my goals")
    assert "goal" in {i["source"] for i in goals["items"]}
    assert "goal" in goals["browsed_sources"]

    reading = svc.recall("what was I reading")
    assert "work" in {i["source"] for i in reading["items"]}

    papers = svc.recall("papers")
    assert "paper" in {i["source"] for i in papers["items"]}

    patterns = svc.recall("patterns")
    assert "pattern" in {i["source"] for i in patterns["items"]}

    chat = svc.recall("what did we chat about")
    assert "chat" in {i["source"] for i in chat["items"]}

    journal = svc.recall("journal")
    assert "journal" in {i["source"] for i in journal["items"]}

    mixed = svc.search("what did we chat about the Atlas module")
    assert any(h["source"] == "chat" for h in mixed["hits"])
    assert any(h["source"] == "journal" for h in mixed["hits"])


def test_source_aliases_and_scalar_friendly_service_arguments(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    assert svc.search("Atomic Habits", sources=["reading"])["hits"][0]["id"] == "w_book"
    assert svc.search("Atlas module", sources=["messages"])["hits"][0]["source"] == "chat"
    assert svc.search("Atlas module", sources=["journal_entries"])["hits"][0]["id"] == "j_alpha"
    route = svc.get("act_walk1", include="route")["record"]
    assert len(route["route"]) == 3


def test_get_truncation_flag_and_meaningful_transcript(tmp_path):
    paths = seed_workspace(tmp_path)
    _add_long_journal(paths)
    svc = _service(paths)
    got = svc.get("j_long", max_chars=3000)
    assert len(json.dumps(got, ensure_ascii=False)) <= 3000
    assert got.get("truncated") is True
    assert len(got["record"]["transcript_text"]) > 200

    tiny = svc.get("j_long", max_chars=600)
    assert len(json.dumps(tiny, ensure_ascii=False)) <= 600
    assert tiny.get("truncated") is True


def test_list_chat_query_status_all_and_voice_pending_journal_modality(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    chats = svc.list("chat", query="Atlas")
    assert [i["id"] for i in chats["items"]] == ["c_chat1"]
    assert chats["items"][0]["message_count"] == 6

    assert len(svc.list("journal", status="all")["items"]) == 2
    assert {i["id"] for i in svc.list("voice", status="all")["items"]} == {"wclip_1", "wclip_pending"}
    assert svc.list("message", status="all")["total"] >= 6

    pending = svc.search("pending", sources=["voice"])["hits"]
    assert [h["id"] for h in pending] == ["wclip_pending"]
    assert pending[0]["snippet"]

    modality = svc.search("audio_only", sources=["journal"])["hits"]
    assert [h["id"] for h in modality] == ["j_alpha"]
    prompt = svc.search("stood", sources=["journal"])["hits"]
    assert [h["id"] for h in prompt] == ["j_alpha"]


def test_recall_dedupes_journal_derived_memory_and_timeline_defaults(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    recalled = svc.recall("walk", sources=["journal", "memory"], limit=5)
    ids = {(i["source"], i["id"]) for i in recalled["items"]}
    assert ("journal", "j_alpha") in ids
    assert ("memory", "mem_walk") not in ids

    timeline = svc.timeline(limit=3)
    assert timeline["count"] == 3
    assert timeline["order"] == "desc"
    assert timeline["total"] >= timeline["count"]
    assert timeline["has_more"] is True


def test_overview_timezone_and_schema_resource_data(tmp_path):
    svc = _service(seed_workspace(tmp_path), POTAETO_USER_TZ="America/New_York")
    overview = svc.overview()
    assert overview["server"]["timezone"] == "America/New_York"
    assert overview["server"]["now_local"]
    schema = svc.schema()
    assert "journal_entries" in schema["databases"]["potaeto"]
    cols = {c["name"] for c in schema["databases"]["potaeto"]["journal_entries"]["columns"]}
    assert "transcript_text" in cols
    for hidden in ("devices", "users", "settings", "pairing_codes", "sync_changes"):
        assert hidden not in schema["databases"]["potaeto"]


def test_recall_tiny_budgets_stay_within_budget_and_keep_best_item(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    for budget in (300, 500, 800, 1200):
        result = svc.recall("Atlas module", limit=8, max_chars=budget)
        encoded = len(json.dumps(result, ensure_ascii=False))
        assert encoded <= budget, (budget, encoded)
        assert result["truncated"] is True
    assert svc.recall("Atlas module", limit=8, max_chars=800)["count"] >= 1


def test_search_fts_fallback_all_hyphen_and_apostrophe(tmp_path):
    svc = _service(seed_workspace(tmp_path))
    partial_all = svc.search("uilding", sources=["journal"], match="all")
    assert any(h["id"] == "j_alpha" for h in partial_all["hits"])
    hyphen = svc.search('"Atlas-module"', sources=["journal"], match="all")
    assert any(h["id"] == "j_alpha" for h in hyphen["hits"])
    apostrophe = svc.search("sourdough's", sources=["chat"])
    assert any(h["id"] == "m_6" for h in apostrophe["hits"])


def test_date_bounds_validation_and_undated_records(tmp_path):
    from app.modules.mcp.text import date_matches

    assert date_matches(None, None, None) is True
    svc = _service(seed_workspace(tmp_path))
    for call in (
        lambda: svc.search("sleep", sources=["wearable_day"], since="garbage"),
        lambda: svc.list("journal", since="garbage"),
        lambda: svc.timeline(since="garbage"),
    ):
        try:
            call()
        except ValueError:
            pass
        else:
            raise AssertionError("invalid date bound should raise ValueError")


def test_deleted_linked_note_retracted_memory_and_missing_samples(tmp_path):
    paths = seed_workspace(tmp_path)
    conn = sqlite3.connect(paths["db_path"])
    conn.execute("UPDATE notes SET deleted_at = '2026-12-24T00:00:00+00:00' WHERE id = 'note_voice'")
    conn.execute("DROP TABLE movement_samples")
    conn.commit()
    conn.close()
    svc = _service(paths)
    clip = svc.get("wclip_1")["record"]
    assert clip["note"] is None
    assert "Atlas" in clip["transcript_text"]
    assert svc.search("Atlas", sources=["voice"])["hits"]
    assert all(i["title"] != "Watch Voice Note 2026-12-22" for i in svc.list("voice")["items"])
    try:
        svc.get("mem_retracted")
    except ValueError:
        pass
    else:
        raise AssertionError("retracted memory should not be returned by get")
    journal = svc.get("j_alpha")["record"]
    assert "mem_retracted" not in {m["id"] for m in journal["linked_memories"]}
    assert svc.get("act_walk1", include="route")["record"]["route"] == []


def test_list_query_respects_filters_and_conversation(tmp_path):
    paths = seed_workspace(tmp_path)
    conn = sqlite3.connect(paths["db_path"])
    for i in range(60):
        conn.execute(
            "INSERT INTO messages (id, seq, conversation_id, user_id, role, content, created_at) "
            "VALUES (?, ?, 'c_chat2', 'u_local', 'user', ?, ?)",
            (
                f"m_common2_{i}",
                100 + i,
                f"common newer chatter {i}",
                f"2026-12-23T10:{i:02d}:00",
            ),
        )
    conn.execute(
        "INSERT INTO messages (id, seq, conversation_id, user_id, role, content, created_at) "
        "VALUES ('m_common1', 100, 'c_chat1', 'u_local', 'user', 'common older chatter', "
        "'2026-12-20T10:00:00')"
    )
    conn.commit()
    conn.close()
    svc = _service(paths)
    messages = svc.list("message", query="common", conversation_id="c_chat1")
    assert [i["id"] for i in messages["items"]] == ["m_common1"]
    assert messages["total"] == 1
    retracted = svc.list("memory", query="Atlas", status="retracted")
    assert [i["id"] for i in retracted["items"]] == ["mem_retracted"]
    notes = svc.list("note", query="Atlas", status="confirmed", kind="voice")
    assert [i["id"] for i in notes["items"]] == ["note_atlas"]


def test_timeline_ascending_returns_oldest_events(tmp_path):
    paths = seed_workspace(tmp_path)
    conn = sqlite3.connect(paths["db_path"])
    for i in range(1100):
        conn.execute(
            "INSERT INTO journal_entries (id, user_id, device_id, session_id, captured_at, state, "
            "transcript_text) VALUES (?, 'u_local', 'd_j', ?, ?, 'server_verified', 'timeline bulk')",
            (
                f"jt_{i:04d}",
                f"sess-t-{i}",
                f"2025-01-01T00:{i // 60:02d}:{i % 60:02d}Z",
            ),
        )
    conn.commit()
    conn.close()
    svc = _service(paths)
    events = svc.timeline(
        since="2025-01-01", until="2025-01-02", sources=["journal"], limit=3, order="asc"
    )
    ids = [e["id"] for e in events["events"]]
    assert ids == ["jt_0000", "jt_0001", "jt_0002"]
    assert events["has_more"] is True
    assert events["total"] >= 1100


def test_get_max_chars_hard_cap(tmp_path):
    paths = seed_workspace(tmp_path)
    conn = sqlite3.connect(paths["db_path"])
    huge = "x" * 300_000
    conn.execute(
        "INSERT INTO journal_entries (id, user_id, device_id, session_id, captured_at, state, "
        "transcript_text) VALUES ('j_huge', 'u_local', 'd_journal', 'sess-huge', "
        "'2026-12-20T10:00:00Z', 'server_verified', ?)",
        (huge,),
    )
    conn.commit()
    conn.close()
    svc = _service(paths)
    got = svc.get("j_huge", max_chars=10**9)
    assert len(json.dumps(got, ensure_ascii=False)) <= 100_000

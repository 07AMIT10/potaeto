"""Agent-facing notes tools."""

from __future__ import annotations

import pytest

from app.modules.notes.repo import NoteRepo
from app.db.repositories.users import UserRepo
from app.modules.notes.tools import NoteTools


@pytest.fixture()
def tools(db):
    UserRepo(db).create("Alex", user_id="u1")
    UserRepo(db).create("Blair", user_id="u2")
    return NoteTools(db)


def test_capture_creates_a_draft(tools, db):
    result = tools.note_capture("u1", quote="the exact words", title="Idea")

    assert result["ok"] is True
    assert result["status"] == "draft"
    assert result["quote"] == "the exact words"
    assert result["title"] == "Idea"
    assert result["message"] == "Captured as a draft. Confirm it in Notes."

    stored = NoteRepo(db).get("u1", result["note_id"])
    assert stored.status == "draft"
    assert stored.source == "voice"


def test_capture_caps_the_returned_quote_only(tools, db):
    long_quote = "q" * 5_000
    result = tools.note_capture("u1", quote=long_quote)

    assert result["ok"] is True
    assert len(result["quote"]) == 2_000
    stored = NoteRepo(db).get("u1", result["note_id"])
    assert len(stored.quote) == 5_000


def test_capture_rejects_an_empty_quote(tools):
    result = tools.note_capture("u1", quote="   ")
    assert result["ok"] is False
    assert result["error"] == "invalid_argument"
    assert "quote" in result["message"]


def test_capture_rejects_an_unknown_source(tools):
    result = tools.note_capture("u1", quote="hello", source="email")
    assert result["ok"] is False
    assert result["error"] == "invalid_argument"


def test_confirm_and_archive(tools):
    captured = tools.note_capture("u1", quote="remember this")
    note_id = captured["note_id"]

    confirmed = tools.note_confirm("u1", note_id)
    assert confirmed == {
        "ok": True,
        "note_id": note_id,
        "status": "confirmed",
        "message": "Note confirmed.",
    }

    archived = tools.note_archive("u1", note_id)
    assert archived["ok"] is True
    assert archived["status"] == "archived"


def test_confirm_applies_corrections(tools):
    captured = tools.note_capture("u1", quote="their words")
    tools.note_confirm("u1", captured["note_id"], quote="their corrected words", tags=["quote"])
    fetched = tools.note_get("u1", captured["note_id"])
    assert fetched["note"]["quote"] == "their corrected words"
    assert fetched["note"]["tags"] == ["quote"]


def test_search_finds_matching_notes_and_caps_the_quote(tools):
    captured = tools.note_capture("u1", quote="the exact words about oat milk")
    tools.note_capture("u1", quote="unrelated", body="also about ferry tickets")

    result = tools.note_search("u1", "oat milk")
    assert result["ok"] is True
    assert result["count"] == 1
    row = result["notes"][0]
    assert row["id"] == captured["note_id"]
    assert row["quote"] == "the exact words about oat milk"
    assert row["status"] == "draft"
    assert set(row) == {"id", "title", "quote", "status", "captured_at", "anchor_label"}


def test_search_caps_a_long_quote(tools):
    tools.note_capture("u1", quote="word " * 200)
    result = tools.note_search("u1", "word")
    assert len(result["notes"][0]["quote"]) == 400


def test_search_rejects_an_empty_query(tools):
    result = tools.note_search("u1", "  ")
    assert result["ok"] is False
    assert result["error"] == "invalid_argument"


def test_list_defaults_to_drafts_and_caps_quotes(tools):
    tools.note_capture("u1", quote="draft one")
    confirmed = tools.note_capture("u1", quote="confirmed one")
    tools.note_confirm("u1", confirmed["note_id"])
    tools.note_capture("u1", quote="word " * 100)

    drafts = tools.note_list("u1")
    assert drafts["ok"] is True
    assert drafts["count"] == 2
    assert all(len(row["quote"]) <= 200 for row in drafts["notes"])
    assert {row["status"] for row in drafts["notes"]} == {"draft"}

    everything = tools.note_list("u1", status="all")
    assert everything["count"] == 3


def test_get_returns_the_full_note_and_caps_the_quote(tools):
    captured = tools.note_capture("u1", quote="word " * 2_000, anchor_label="Example")
    result = tools.note_get("u1", captured["note_id"])
    assert result["ok"] is True
    assert result["note"]["id"] == captured["note_id"]
    assert len(result["note"]["quote"]) == 4_000
    assert result["note"]["anchor_label"] == "Example"


def test_foreign_ids_are_not_found(tools):
    captured = tools.note_capture("u1", quote="private")

    assert tools.note_confirm("u2", captured["note_id"])["error"] == "not_found"
    assert tools.note_archive("u2", captured["note_id"])["error"] == "not_found"
    assert tools.note_get("u2", captured["note_id"])["error"] == "not_found"
    assert tools.note_search("u2", "private")["count"] == 0


def test_unknown_ids_are_not_found(tools):
    assert tools.note_confirm("u1", "note_missing")["ok"] is False
    assert tools.note_confirm("u1", "note_missing")["error"] == "not_found"
    assert tools.note_archive("u1", "note_missing")["error"] == "not_found"
    assert tools.note_get("u1", "note_missing")["error"] == "not_found"


def test_tool_map_exposes_the_six_note_tools(tools):
    tool_map = tools.as_tool_map()
    assert set(tool_map) == {
        "note_capture",
        "note_confirm",
        "note_archive",
        "note_search",
        "note_list",
        "note_get",
    }
    assert tool_map["note_capture"] == tools.note_capture


def test_capture_uses_the_users_exact_casing(tools, db):
    result = tools.note_capture(
        "u1",
        quote="Discipline is choosing what you want most.",
        user_message="Note that discipline is choosing what you want most.",
    )
    assert result["ok"] is True
    assert result["quote"] == "discipline is choosing what you want most."
    stored = NoteRepo(db).get("u1", result["note_id"])
    assert stored.quote == "discipline is choosing what you want most."


def test_capture_leaves_a_non_substring_correction_alone(tools, db):
    result = tools.note_capture(
        "u1",
        quote="I should ship on Monday",
        user_message="Change it to Monday",
    )
    assert result["ok"] is True
    stored = NoteRepo(db).get("u1", result["note_id"])
    assert stored.quote == "I should ship on Monday"


def test_tool_schema_exposes_enums_and_numeric_types(db):
    """The model sees valid lifecycle values, not free-form strings."""
    from app.agent.loop import AgentLoop

    tools = NoteTools(db)
    loop = AgentLoop(db, None)

    capture = loop._tool_schema("note_capture", tools.note_capture)
    capture_props = capture["function"]["parameters"]["properties"]
    assert capture_props["source"]["enum"] == [
        "voice",
        "chat",
        "manual",
        "kindle",
        "audio",
        "import",
    ]
    assert capture_props["source"]["type"] == "string"
    assert "one of" in capture_props["source"]["description"]
    assert capture_props["anchor_type"]["enum"] == [
        "none",
        "goal",
        "book",
        "audio",
        "day",
    ]

    listing = loop._tool_schema("note_list", tools.note_list)
    listing_props = listing["function"]["parameters"]["properties"]
    assert listing_props["status"]["enum"] == [
        "draft",
        "confirmed",
        "archived",
        "all",
    ]
    assert listing_props["limit"]["type"] == "integer"

    search = loop._tool_schema("note_search", tools.note_search)
    assert search["function"]["parameters"]["properties"]["limit"]["type"] == "integer"

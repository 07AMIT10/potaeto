"""Repository contract for user-facing notes."""

from __future__ import annotations

import pytest

from app.db.repositories.notes import NoteRepo
from app.db.repositories.users import UserRepo


@pytest.fixture()
def repo(db):
    UserRepo(db).create("Alex", user_id="u1")
    UserRepo(db).create("Blair", user_id="u2")
    return NoteRepo(db)


def test_create_draft_and_get(repo):
    note = repo.create_draft("u1", quote="the exact words")
    assert note.id.startswith("note_")
    assert note.user_id == "u1"
    assert note.quote == "the exact words"
    assert note.title == ""
    assert note.body == ""
    assert note.source == "manual"
    assert note.status == "draft"
    assert note.anchor_type == "none"
    assert note.anchor_id is None
    assert note.anchor_label is None
    assert note.tags == []
    assert note.confirmed_at is None
    assert note.deleted_at is None
    assert note.captured_at == note.created_at == note.updated_at

    fetched = repo.get("u1", note.id)
    assert fetched == note


def test_quote_is_required(repo):
    with pytest.raises(ValueError):
        repo.create_draft("u1", quote="")
    with pytest.raises(ValueError):
        repo.create_draft("u1", quote="   \n\t ")


def test_create_caps_text_fields(repo):
    note = repo.create_draft(
        "u1",
        quote="q" * 25_000,
        title="t" * 500,
        body="b" * 25_000,
        anchor_type="book",
        anchor_id="book_1",
        anchor_label="l" * 500,
        tags=[f"tag-{index}" for index in range(30)],
    )
    assert len(note.quote) == 20_000
    assert len(note.title) == 300
    assert len(note.body) == 20_000
    assert len(note.anchor_label) == 300
    assert len(note.tags) == 20


def test_create_caps_each_tag_and_ignores_blanks(repo):
    note = repo.create_draft(
        "u1",
        quote="quote",
        tags=["  focus  ", "", "x" * 100],
    )
    assert note.tags == ["focus", "x" * 60]


def test_create_rejects_unknown_source_and_anchor(repo):
    with pytest.raises(ValueError):
        repo.create_draft("u1", quote="quote", source="email")
    with pytest.raises(ValueError):
        repo.create_draft("u1", quote="quote", anchor_type="planet")


def test_list_filters_status_source_and_anchor(repo):
    draft = repo.create_draft("u1", quote="draft quote", captured_at="2026-11-20T10:00:00+00:00")
    confirmed = repo.create_draft(
        "u1",
        quote="confirmed quote",
        source="voice",
        anchor_type="goal",
        anchor_id="goal_1",
        captured_at="2026-11-21T10:00:00+00:00",
    )
    repo.confirm("u1", confirmed.id)
    archived = repo.create_draft("u1", quote="archived quote", captured_at="2026-11-22T10:00:00+00:00")
    repo.archive("u1", archived.id)

    assert [note.id for note in repo.list("u1")] == [archived.id, confirmed.id, draft.id]
    assert [note.id for note in repo.list("u1", status="draft")] == [draft.id]
    assert [note.id for note in repo.list("u1", status="all")] == [
        archived.id,
        confirmed.id,
        draft.id,
    ]
    assert [note.id for note in repo.list("u1", status="confirmed")] == [confirmed.id]
    assert [note.id for note in repo.list("u1", source="voice")] == [confirmed.id]
    assert [note.id for note in repo.list("u1", anchor_type="goal", anchor_id="goal_1")] == [
        confirmed.id
    ]
    assert repo.list("u1", anchor_id="missing") == []


def test_list_clamps_limit_and_offset(repo):
    for index in range(3):
        repo.create_draft("u1", quote=f"quote {index}", captured_at=f"2026-11-2{index}T10:00:00+00:00")

    assert len(repo.list("u1", limit=0)) == 1
    assert len(repo.list("u1", limit=500)) == 3
    assert repo.list("u1", offset=-1)  # negative offset is treated as zero
    assert repo.list("u1", offset=99) == []


def test_search_is_case_insensitive_across_fields(repo):
    title_hit = repo.create_draft("u1", quote="other", title="Quarterly Review")
    quote_hit = repo.create_draft("u1", quote="The exact words mattered")
    body_hit = repo.create_draft("u1", quote="other", body="context about the plan")

    assert [note.id for note in repo.list("u1", query="QUARTERLY")] == [title_hit.id]
    assert [note.id for note in repo.list("u1", query="exact")] == [quote_hit.id]
    assert [note.id for note in repo.list("u1", query="Context")] == [body_hit.id]


def test_search_escapes_like_wildcards(repo):
    percent = repo.create_draft("u1", quote="100% done")
    underscore = repo.create_draft("u1", quote="snake_case")
    repo.create_draft("u1", quote="100 percent done")

    assert [note.id for note in repo.list("u1", query="100%")] == [percent.id]
    assert [note.id for note in repo.list("u1", query="snake_case")] == [underscore.id]


def test_counts_excludes_deleted(repo):
    first = repo.create_draft("u1", quote="one")
    repo.create_draft("u1", quote="two")
    confirmed = repo.create_draft("u1", quote="three")
    repo.confirm("u1", confirmed.id)
    archived = repo.create_draft("u1", quote="four")
    repo.archive("u1", archived.id)
    repo.delete("u1", first.id)

    assert repo.counts("u1") == {"draft": 1, "confirmed": 1, "archived": 1}


def test_update_changes_only_named_fields(repo):
    note = repo.create_draft("u1", quote="old quote", title="old title", tags=["old"])

    updated = repo.update("u1", note.id, quote="new quote", tags=["new", "tags"])

    assert updated.quote == "new quote"
    assert updated.title == "old title"
    assert updated.tags == ["new", "tags"]
    assert updated.status == "draft"
    assert updated.updated_at >= note.updated_at


def test_update_rejects_blank_quote(repo):
    note = repo.create_draft("u1", quote="quote")
    with pytest.raises(ValueError):
        repo.update("u1", note.id, quote="  ")


def test_confirm_sets_status_and_is_idempotent(repo):
    note = repo.create_draft("u1", quote="quote")
    first = repo.confirm("u1", note.id, title="Final title")
    assert first.status == "confirmed"
    assert first.confirmed_at is not None
    assert first.title == "Final title"

    second = repo.confirm("u1", note.id)
    assert second.status == "confirmed"
    assert second.confirmed_at == first.confirmed_at
    assert second.title == "Final title"


def test_confirm_applies_corrected_quote(repo):
    note = repo.create_draft("u1", quote="their words")
    repo.confirm("u1", note.id)
    corrected = repo.confirm("u1", note.id, quote="their corrected words")
    assert corrected.quote == "their corrected words"
    assert corrected.status == "confirmed"


def test_archive_is_idempotent(repo):
    note = repo.create_draft("u1", quote="quote")
    first = repo.archive("u1", note.id)
    second = repo.archive("u1", note.id)
    assert first.status == "archived"
    assert second.status == "archived"
    assert second.id == note.id


def test_delete_is_soft_and_idempotent(repo):
    note = repo.create_draft("u1", quote="quote")
    repo.delete("u1", note.id)
    with pytest.raises(LookupError):
        repo.get("u1", note.id)
    assert repo.list("u1") == []

    repo.delete("u1", note.id)  # no error the second time
    with pytest.raises(LookupError):
        repo.get("u1", note.id)


def test_user_isolation(repo):
    note = repo.create_draft("u1", quote="private")

    with pytest.raises(LookupError):
        repo.get("u2", note.id)
    assert repo.list("u2") == []
    assert repo.counts("u2") == {"draft": 0, "confirmed": 0, "archived": 0}

    with pytest.raises(LookupError):
        repo.update("u2", note.id, title="stolen")
    with pytest.raises(LookupError):
        repo.confirm("u2", note.id)
    with pytest.raises(LookupError):
        repo.archive("u2", note.id)

    repo.delete("u2", note.id)
    assert repo.get("u1", note.id).quote == "private"
    assert repo.get("u1", note.id).title == ""


def test_foreign_and_missing_ids_raise_lookup(repo):
    with pytest.raises(LookupError):
        repo.get("u1", "note_missing")
    with pytest.raises(LookupError):
        repo.update("u1", "note_missing", title="x")
    with pytest.raises(LookupError):
        repo.confirm("u1", "note_missing")
    with pytest.raises(LookupError):
        repo.archive("u1", "note_missing")


def test_list_for_anchor_returns_drafts_and_confirmed(repo):
    draft = repo.create_draft(
        "u1", quote="draft", anchor_type="book", anchor_id="b1",
        captured_at="2026-11-21T10:00:00+00:00",
    )
    confirmed = repo.create_draft(
        "u1", quote="confirmed", anchor_type="book", anchor_id="b1",
        captured_at="2026-11-22T10:00:00+00:00",
    )
    repo.confirm("u1", confirmed.id)
    archived = repo.create_draft(
        "u1", quote="archived", anchor_type="book", anchor_id="b1",
        captured_at="2026-11-23T10:00:00+00:00",
    )
    repo.archive("u1", archived.id)
    repo.create_draft("u1", quote="other book", anchor_type="book", anchor_id="b2")

    rows = repo.list_for_anchor("u1", "book", "b1")
    assert [note.id for note in rows] == [confirmed.id, draft.id]

"""Unit tests for MCP query text/date helpers."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.modules.mcp.text import (
    build_fts_query,
    clip,
    date_matches,
    parse_bound,
    snippet,
    tokenize_query,
)


def test_tokenize_strips_conversational_filler_and_keeps_content_terms():
    tokens = tokenize_query("what did I tell Potaeto about the Atlas module?")
    assert tokens.terms == ["atlas", "module"]
    assert tokens.phrases == []


def test_tokenize_keeps_quoted_phrase_and_remaining_terms():
    tokens = tokenize_query('find the "watch voice note" plan')
    assert tokens.phrases == ["watch voice note"]
    assert tokens.terms == ["find", "plan"] or tokens.terms == ["plan"]


def test_tokenize_falls_back_to_original_words_when_all_are_stopwords():
    tokens = tokenize_query("what did I tell potaeto about the")
    assert tokens.terms == ["what", "did", "i", "tell", "potaeto", "about", "the"]


def test_tokenize_caps_terms_at_sixteen():
    raw = " ".join(f"term{i}" for i in range(40))
    tokens = tokenize_query(raw)
    assert len(tokens.terms) <= 16
    assert tokens.terms[0] == "term0"


@pytest.mark.parametrize(
    "raw",
    ['foo"bar', "OR", "NEAR(baz)", "a-b * c", "() AND", '"unclosed quote'],
)
def test_build_fts_query_never_emits_raw_fts_syntax(raw):
    tokens = tokenize_query(raw)
    expr = build_fts_query(tokens, "any")
    # Either empty (nothing searchable) or every token is quoted/escaped.
    if expr:
        assert "(" not in expr
        assert ")" not in expr
        assert "-" not in expr
        assert "*" not in expr.replace('"*', "")


def test_build_fts_query_modes_and_empty():
    any_tokens = tokenize_query('"watch note" atlas movement')
    q_any = build_fts_query(any_tokens, "any")
    q_all = build_fts_query(any_tokens, "all")
    assert '"watch note"' in q_any
    assert '"atlas"*' in q_any
    assert " OR " in q_any
    assert " AND " in q_all
    assert build_fts_query(tokenize_query("   ???   "), "any") == ""


def test_snippet_extracts_window_around_first_match():
    text = "prefix " * 40 + "the Atlas module plan matters here " + "suffix " * 40
    out = snippet(text, ["atlas"], width=80)
    assert "Atlas" in out
    assert len(out) <= 84
    assert out.startswith("…") or out.endswith("…")


def test_snippet_without_match_returns_clipped_prefix():
    out = snippet("abcdefghij " * 30, ["zzz"], width=40)
    assert len(out) <= 44
    assert out.startswith("abcdefghij")


def test_clip_bounds_and_handles_empty():
    assert clip("short", 10) == "short"
    long = clip("abcdefghij" * 5, 12)
    assert len(long) <= 12
    assert long.endswith("…")
    assert clip("", 10) == ""


def test_parse_bound_date_only_start_and_end_inclusive():
    assert parse_bound("2026-12-24") == "2026-12-24 00:00:00.000000"
    assert parse_bound("2026-12-24", end=True) == "2026-12-24 23:59:59.999999"
    assert parse_bound(None) is None
    assert parse_bound("") is None


def test_parse_bound_normalizes_offsets_to_utc():
    assert parse_bound("2026-12-24T05:30:00+05:30") == "2026-12-24 00:00:00.000000"
    assert parse_bound("2026-12-24T00:00:00Z") == "2026-12-24 00:00:00.000000"


def test_parse_bound_rejects_garbage():
    with pytest.raises(ValueError):
        parse_bound("not-a-date")


def test_date_matches_handles_stored_timestamp_variants():
    since = parse_bound("2026-12-24")
    until = parse_bound("2026-12-24", end=True)
    assert date_matches("2026-12-24T12:09:10+00:00", since, until)
    assert date_matches("2026-12-24 20:56:05", since, until)
    assert date_matches("2026-12-24T00:00:00.000Z", since, until)
    assert not date_matches("2026-12-23T23:59:59.999Z", since, until)
    assert not date_matches("2026-12-25T00:00:00.000Z", since, until)
    # epoch milliseconds (wearable clips)
    epoch = int(datetime(2026, 12, 24, 12, 0, tzinfo=UTC).timestamp() * 1000)
    assert date_matches(epoch, since, until, epoch_ms=True)
    assert not date_matches(epoch, parse_bound("2026-12-25"), until, epoch_ms=True)

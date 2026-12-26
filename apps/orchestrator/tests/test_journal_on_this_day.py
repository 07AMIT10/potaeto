"""On-this-day resurfacing + recent summary (Task 11).

All timestamps are synthetic fixtures. The tz cases pin the local-date
semantics: an entry's calendar day is computed in the capture timezone
(``tz_offset_min``), and "this year" is relative to the tz-supplied local
``today`` date — not the server's UTC clock — so an entry recorded just
after local midnight still matches its local calendar day.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.modules.journal.repo import JournalRepo
from app.db.repositories.users import UserRepo


@pytest.fixture()
def repo(db):
    UserRepo(db).create("Alex", user_id="u1")
    UserRepo(db).create("Blair", user_id="u2")
    return JournalRepo(db)


def make_entry(repo, user_id="u1", *, session_id, captured_at, tz_offset_min=0):
    return repo.create_entry(
        user_id,
        {
            "device_id": "dev-1",
            "session_id": session_id,
            "captured_at": captured_at,
            "tz_offset_min": tz_offset_min,
            "modality": "video",
            "prompt_text": "What happened today?",
        },
    )


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


# -- on_this_day ---------------------------------------------------------------


def test_on_this_day_excludes_same_year_and_today(repo):
    make_entry(repo, session_id="past", captured_at="2025-06-15T08:00:00+00:00")
    make_entry(repo, session_id="older", captured_at="2024-06-15T08:00:00+00:00")
    # Same month-day as the supplied today, but this year (i.e. today itself).
    make_entry(repo, session_id="today", captured_at="2026-06-15T08:00:00+00:00")
    make_entry(repo, session_id="other-day", captured_at="2025-06-16T08:00:00+00:00")
    make_entry(
        repo,
        user_id="u2",
        session_id="foreign",
        captured_at="2025-06-15T08:00:00+00:00",
    )

    hits = repo.on_this_day("u1", "06-15", today="2026-06-15")

    assert [row["session_id"] for row in hits] == ["past", "older"]


def test_on_this_day_without_today_falls_back_to_server_year(repo):
    year = datetime.now(UTC).year
    make_entry(
        repo, session_id="past", captured_at=f"{year - 1}-06-15T08:00:00+00:00"
    )
    make_entry(
        repo, session_id="this-year", captured_at=f"{year}-06-15T08:00:00+00:00"
    )

    hits = repo.on_this_day("u1", "06-15")

    assert [row["session_id"] for row in hits] == ["past"]


def test_on_this_day_respects_capture_tz_near_midnight(repo):
    # 01:00 at +05:30 is 19:30 UTC on the previous day; the local calendar
    # day (2025-06-15) is what must match.
    make_entry(
        repo,
        session_id="just-after-midnight-ist",
        captured_at="2025-06-15T01:00:00+05:30",
        tz_offset_min=330,
    )
    # The same instant stored as UTC Zulu with the capture offset recorded.
    make_entry(
        repo,
        session_id="same-instant-zulu",
        captured_at="2025-06-14T19:30:00+00:00",
        tz_offset_min=330,
    )
    # Local 2025-06-14: must not match a 06-15 query.
    make_entry(
        repo,
        session_id="previous-local-day",
        captured_at="2025-06-14T01:00:00+05:30",
        tz_offset_min=330,
    )

    hits = repo.on_this_day("u1", "06-15", today="2026-06-15")

    assert {row["session_id"] for row in hits} == {
        "just-after-midnight-ist",
        "same-instant-zulu",
    }


def test_on_this_day_year_boundary_uses_supplied_local_today(repo):
    # Local 2025-01-01 00:30 at +14:00 is still 2025-01-01 even though the
    # UTC instant falls on 2024-12-31; relative to a supplied local today
    # of 2026-01-01 it is a past-year entry and must be resurfaced.
    make_entry(
        repo,
        session_id="new-year-plus14",
        captured_at="2025-01-01T00:30:00+14:00",
        tz_offset_min=840,
    )
    make_entry(
        repo,
        session_id="this-new-year",
        captured_at="2026-01-01T00:30:00+14:00",
        tz_offset_min=840,
    )

    hits = repo.on_this_day("u1", "01-01", today="2026-01-01")

    assert [row["session_id"] for row in hits] == ["new-year-plus14"]


def test_on_this_day_today_must_be_a_full_local_date_matching_md(repo):
    with pytest.raises(ValueError):
        repo.on_this_day("u1", "06-15", today="2026-6-15")
    with pytest.raises(ValueError):
        repo.on_this_day("u1", "06-15", today="2026-02-30")
    with pytest.raises(ValueError):
        repo.on_this_day("u1", "06-15", today="2026-06-16")
    with pytest.raises(ValueError):
        repo.on_this_day("u1", "2026-06-15")


def test_on_this_day_api_accepts_tz_supplied_today(client, auth_headers, api_db):
    repo = JournalRepo(api_db)
    make_entry(
        repo,
        user_id="auth-user",
        session_id="past-instant",
        captured_at="2025-06-14T19:30:00+00:00",
        tz_offset_min=330,
    )
    make_entry(
        repo,
        user_id="auth-user",
        session_id="this-year-instant",
        captured_at="2026-06-14T19:30:00+00:00",
        tz_offset_min=330,
    )

    resp = client.get(
        "/v1/journal/on-this-day",
        params={"today": "2026-06-15"},
        headers=auth_headers,
    )
    assert resp.status_code == 200
    assert [row["session_id"] for row in resp.json()["sessions"]] == ["past-instant"]

    # The legacy month-day-only contract still works (server-year fallback).
    year = datetime.now(UTC).year
    legacy = client.get(
        "/v1/journal/on-this-day",
        params={"today_md": "06-15"},
        headers=auth_headers,
    )
    assert legacy.status_code == 200
    if year > 2026:
        assert "past-instant" in [row["session_id"] for row in legacy.json()["sessions"]]

    bad = client.get(
        "/v1/journal/on-this-day",
        params={"today": "2026-6-15"},
        headers=auth_headers,
    )
    assert bad.status_code == 400


# -- recent_summary --------------------------------------------------------------


def test_recent_summary_returns_latest_entry_within_eight_days(repo):
    now = datetime.now(UTC)
    make_entry(repo, session_id="nine-days", captured_at=iso(now - timedelta(days=9)))
    make_entry(
        repo, session_id="almost-window-edge", captured_at=iso(now - timedelta(days=7, hours=23))
    )
    latest = make_entry(
        repo, session_id="yesterday", captured_at=iso(now - timedelta(days=1))
    )
    repo.mark_summary(
        latest["id"], {"facts": ["a harbour walk"]}, "mem-fixture", False
    )

    hit = repo.recent_summary("u1")

    assert hit is not None
    assert hit["id"] == latest["id"]
    assert hit["session_id"] == "yesterday"
    assert "harbour" in hit["summary_json"]


def test_recent_summary_none_when_only_older_or_foreign_or_deleted(repo):
    now = datetime.now(UTC)
    # Just outside the 8-day window (1h margin avoids clock drift flakes).
    make_entry(
        repo,
        session_id="just-outside",
        captured_at=iso(now - timedelta(days=8, hours=1)),
    )
    make_entry(
        repo,
        user_id="u2",
        session_id="foreign-recent",
        captured_at=iso(now - timedelta(hours=1)),
    )
    deleted = make_entry(
        repo, session_id="deleted-recent", captured_at=iso(now - timedelta(hours=2))
    )
    repo.delete_entry("u1", deleted["id"])

    assert repo.recent_summary("u1") is None
    assert repo.recent_summary("u2")["session_id"] == "foreign-recent"


def test_recent_summary_includes_todays_entry(repo):
    now = datetime.now(UTC)
    today = make_entry(repo, session_id="today", captured_at=iso(now))

    hit = repo.recent_summary(user_id="u1")

    assert hit is not None and hit["id"] == today["id"]


def test_recent_summary_excludes_future_dated_entries(repo):
    now = datetime.now(UTC)
    past = make_entry(repo, session_id="past", captured_at=iso(now - timedelta(days=1)))
    make_entry(repo, session_id="future", captured_at=iso(now + timedelta(days=1)))

    hit = repo.recent_summary("u1")

    assert hit is not None
    assert hit["id"] == past["id"]


def test_recent_summary_none_when_only_future_dated(repo):
    now = datetime.now(UTC)
    make_entry(repo, session_id="future-only", captured_at=iso(now + timedelta(days=2)))

    assert repo.recent_summary("u1") is None


def test_recent_summary_signature_discipline(repo):
    make_entry(
        repo,
        session_id="only",
        captured_at=iso(datetime.now(UTC) - timedelta(days=2)),
    )
    # Positional and keyword user_id both work, mirroring on_this_day.
    assert repo.recent_summary("u1")["session_id"] == "only"
    assert repo.recent_summary(user_id="u1")["session_id"] == "only"
    with pytest.raises(TypeError):
        repo.recent_summary()
    with pytest.raises(TypeError):
        repo.recent_summary("u1", "extra")

"""Proactive notifier: quiet hours, daily cap, and atomic message append.

A note is only delivered when the match is strong, clean, and trusted, at a
civil local hour, and under the daily cap. Delivery is one transaction: the
assistant message, its sync change, and the episode's ``notified_at``.
"""

from __future__ import annotations

from datetime import UTC, datetime

from app.db.repositories.messages import MessageRepo
from app.modules.patterns.repo import EpisodeRepo, PatternRepo
from app.modules.patterns.notify import ProactiveNotifier

HOUR_MS = 3_600_000
NINETEEN_FORTY_TWO = datetime(2026, 12, 1, 19, 42, tzinfo=UTC)


def _pattern(db, *, name: str = "cleaner", occurrence_count: int = 1, confidence: float = 0.7):
    return PatternRepo(db).create(
        scope="room",
        kind="light_step",
        status="named",
        name=name,
        signature_json={"version": 1, "variants": []},
        schedule_json={},
        confidence=confidence,
        occurrence_count=occurrence_count,
        first_seen_ms=1,
        last_seen_ms=2,
        dedupe_key=f"p:{name}:{confidence}",
    )


def _episode(db, pattern, *, start_ms: int = 1_800_000_000_000, suffix: str = "e", score: float = 0.9, quality: float = 0.95):
    start_ms = start_ms or 1_800_000_000_000
    return EpisodeRepo(db).create(
        pattern_id=pattern.id,
        scope="room",
        kind="light_step",
        start_ms=start_ms,
        end_ms=start_ms + 92 * 60_000,
        score=score,
        quality=quality,
        signals_json={
            "light": {
                "before": 0.0,
                "during": 40.0,
                "delta": 40.0,
                "start_ms": start_ms,
                "end_ms": start_ms + 92 * 60_000,
            },
            "sound": {
                "before": 1.0,
                "during": 6.0,
                "delta": 5.0,
                "start_ms": start_ms + 5 * 60_000,
                "end_ms": start_ms + 30 * 60_000,
            },
        },
        evidence_json={"coverage": quality},
        dedupe_key=f"e:{suffix}:{start_ms}",
    )


def test_notify_appends_message_and_sync_change(db):
    pattern = _pattern(db)
    episode = _episode(db, pattern)
    notifier = ProactiveNotifier(db, user_id="u1", timezone="UTC")
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    message = notifier.notify(pattern, episode, now=now)

    assert message is not None and message.role == "assistant"
    assert message.channel == "proactive"
    assert "cleaner" in message.content.lower()
    assert message.meta_json["pattern_id"] == pattern.id
    assert message.meta_json["episode_id"] == episode.id
    assert (
        db.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE entity_type='message'"
        ).fetchone()[0]
        == 1
    )
    assert EpisodeRepo(db).get(episode.id).notified_at is not None
    conversation_id = db.execute("SELECT id FROM conversations").fetchone()[0]
    assert MessageRepo(db).list(conversation_id)[0].id == message.id


def test_one_note_per_pattern_per_local_day(db):
    pattern = _pattern(db, name="cleaner")
    other_pattern = _pattern(db, name="fan")
    notifier = ProactiveNotifier(db, user_id="u1", timezone="UTC")
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    first = _episode(db, pattern, suffix="cleaner-1")
    assert notifier.notify(pattern, first, now=now) is not None

    second = _episode(
        db, pattern, start_ms=1_800_000_000_000 + HOUR_MS, suffix="cleaner-2"
    )
    assert notifier.notify(pattern, second, now=now) is None

    other = _episode(
        db,
        other_pattern,
        start_ms=1_800_000_000_000 + 2 * HOUR_MS,
        suffix="fan-1",
    )
    assert notifier.notify(other_pattern, other, now=now) is not None


def test_global_daily_cap_counts_distinct_patterns(db):
    notifier = ProactiveNotifier(db, user_id="u1", timezone="UTC")
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    sent = []
    for index in range(3):
        pattern = _pattern(db, name=f"pattern-{index}")
        episode = _episode(
            db,
            pattern,
            start_ms=1_800_000_000_000 + index * HOUR_MS,
            suffix=f"global-{index}",
        )
        sent.append(notifier.notify(pattern, episode, now=now))
    assert all(message is not None for message in sent)

    fourth_pattern = _pattern(db, name="pattern-3")
    fourth = _episode(
        db,
        fourth_pattern,
        start_ms=1_800_000_000_000 + 4 * HOUR_MS,
        suffix="global-3",
    )
    assert notifier.notify(fourth_pattern, fourth, now=now) is None


def test_quiet_hours_suppress_a_note(db):
    pattern = _pattern(db, confidence=0.7)
    notifier = ProactiveNotifier(db, user_id="u1", timezone="UTC")
    quiet = datetime(2026, 12, 1, 23, 30, tzinfo=UTC)

    episode = _episode(db, pattern, suffix="quiet")

    assert notifier.notify(pattern, episode, now=quiet) is None


def test_service_claim_does_not_consume_its_own_daily_cap(db, monkeypatch):
    """The service claims ``notified_at`` before notify; that claim is not a note."""
    from app.modules.patterns.service import PatternService

    service = PatternService(db, timezone="UTC")
    notifier = ProactiveNotifier(
        db, user_id="u1", timezone="UTC", quiet_hours=("00:00", "00:00")
    )
    monkeypatch.setattr(service, "_build_notifier", lambda: notifier)
    matches = []
    for index in range(3):
        pattern = _pattern(db, name=f"service-{index}")
        episode = _episode(
            db,
            pattern,
            start_ms=1_800_000_000_000 + index * HOUR_MS,
            suffix=f"service-{index}",
        )
        matches.append((pattern, episode))

    sent = service._notify(
        matches, now_ms=int(datetime.now(UTC).timestamp() * 1000)
    )

    assert sent == 3
    assert (
        db.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE entity_type='message'"
        ).fetchone()[0]
        == 3
    )


def test_message_uses_hedged_phrasing_and_signal_details(db):
    pattern = _pattern(db, name="cleaner", occurrence_count=1)
    episode = _episode(db, pattern, start_ms=int(NINETEEN_FORTY_TWO.timestamp() * 1000))
    notifier = ProactiveNotifier(db, user_id="u1", timezone="UTC")

    message = notifier.notify(
        pattern, episode, now=datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    )

    assert message is not None
    content = message.content
    assert content.startswith("Looks like the cleaner pattern happened today")
    assert "around 19:42" in content
    assert "lights on 92 min" in content
    assert "fan noise up" in content
    assert "(Matched your 'cleaner' pattern.)" in content


def test_message_names_the_real_day_when_not_today(db):
    pattern = _pattern(db, name="cleaner", occurrence_count=1)
    start = int(datetime(2026, 12, 1, 19, 42, tzinfo=UTC).timestamp() * 1000)
    episode = _episode(db, pattern, start_ms=start, suffix="yesterday")
    notifier = ProactiveNotifier(db, user_id="u1", timezone="UTC")

    message = notifier.notify(
        pattern, episode, now=datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
    )

    assert message is not None
    assert "on Dec 1 around 19:42" in message.content
    assert "today" not in message.content


def test_message_drops_the_hedge_after_three_confirmations(db):
    pattern = _pattern(db, name="cleaner", occurrence_count=3)
    for index in range(3):
        confirmed = _episode(
            db,
            pattern,
            start_ms=1_800_000_000_000 + index * HOUR_MS,
            suffix=f"confirmed{index}",
        )
        EpisodeRepo(db).set_status(confirmed.id, "confirmed")
    episode = _episode(
        db,
        pattern,
        start_ms=int(NINETEEN_FORTY_TWO.timestamp() * 1000),
        suffix="new",
    )
    notifier = ProactiveNotifier(db, user_id="u1", timezone="UTC")

    message = notifier.notify(
        pattern, episode, now=datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    )

    assert message is not None
    assert message.content.startswith("Cleaner came today")
    assert "Looks like" not in message.content


def test_notify_skips_rejected_episodes_and_weak_matches(db):
    pattern = _pattern(db)
    notifier = ProactiveNotifier(db, user_id="u1", timezone="UTC")
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    rejected = _episode(db, pattern, suffix="rejected")
    EpisodeRepo(db).set_status(rejected.id, "rejected")
    assert notifier.notify(pattern, rejected, now=now) is None

    weak = _episode(db, pattern, suffix="weak", score=0.4)
    assert notifier.notify(pattern, weak, now=now) is None

    noisy = _episode(db, pattern, suffix="noisy", quality=0.3)
    assert notifier.notify(pattern, noisy, now=now) is None


def test_notify_skips_patterns_that_are_not_named(db):
    from app.modules.patterns.repo import PatternRepo

    candidate = PatternRepo(db).create(
        scope="room",
        kind="light_step",
        signature_json={"version": 1, "variants": []},
        schedule_json={},
        confidence=0.7,
        occurrence_count=1,
        first_seen_ms=1,
        last_seen_ms=2,
        dedupe_key="candidate",
    )
    episode = _episode(db, candidate, suffix="candidate")
    notifier = ProactiveNotifier(db, user_id="u1", timezone="UTC")

    assert notifier.notify(
        candidate, episode, now=datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    ) is None


def test_quiet_hours_respect_the_configured_timezone(db):
    pattern = _pattern(db)
    notifier = ProactiveNotifier(
        db, user_id="u1", timezone="America/New_York", quiet_hours=("22:00", "08:00")
    )
    # 03:30 UTC is 22:30 the previous day in New York: still quiet.
    episode = _episode(db, pattern, suffix="tz")

    assert notifier.notify(
        pattern, episode, now=datetime(2026, 12, 1, 3, 30, tzinfo=UTC)
    ) is None
    # 14:00 UTC is 09:00 in New York: awake.
    assert notifier.notify(
        pattern, episode, now=datetime(2026, 12, 1, 14, 0, tzinfo=UTC)
    ) is not None


def test_service_passes_custom_cap_and_quiet_hours_to_the_notifier(db):
    from app.modules.patterns.service import PatternService

    service = PatternService(
        db,
        timezone="UTC",
        max_notes_per_day=1,
        quiet_hours="03:00-04:00",
    )

    notifier = service._build_notifier()

    assert notifier is not None
    assert notifier.max_per_day == 1
    assert notifier.quiet_hours == (3 * 60, 4 * 60)


def test_custom_daily_cap_is_honored_across_patterns(db):
    from app.modules.patterns.service import PatternService

    service = PatternService(
        db,
        timezone="UTC",
        max_notes_per_day=1,
        quiet_hours=("00:00", "00:00"),
    )
    notifier = service._build_notifier()
    assert notifier is not None
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    first_pattern = _pattern(db, name="cleaner")
    first_episode = _episode(db, first_pattern, suffix="cap-first")
    assert notifier.notify(first_pattern, first_episode, now=now) is not None

    second_pattern = _pattern(db, name="fan")
    second_episode = _episode(db, second_pattern, suffix="cap-second")
    assert notifier.notify(second_pattern, second_episode, now=now) is None


def test_invalid_quiet_hours_fall_back_to_the_default(db, caplog):
    notifier = ProactiveNotifier(
        db, user_id="u1", timezone="UTC", quiet_hours="25:00-08:00"
    )

    assert notifier.quiet_hours == (22 * 60, 8 * 60)
    assert any(
        "invalid quiet hours" in record.getMessage() for record in caplog.records
    )

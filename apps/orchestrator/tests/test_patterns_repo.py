from datetime import UTC, datetime

import pytest

from app.db.repositories.patterns import EpisodeRepo, PatternRepo


def test_create_and_list_pattern(db):
    repo = PatternRepo(db)
    pattern = repo.create(
        scope="room", kind="light_step", status="candidate",
        signature_json={"version": 1, "variants": []},
        schedule_json={"timezone": "UTC"},
        confidence=0.5, occurrence_count=6,
        first_seen_ms=1, last_seen_ms=2, dedupe_key="room:light_step:evening",
    )
    assert pattern.name is None
    assert repo.get(pattern.id).occurrence_count == 6
    assert [p.id for p in repo.list(status="candidate", scope="room")] == [pattern.id]


def test_upsert_candidate_is_idempotent(db):
    repo = PatternRepo(db)
    first = repo.upsert_candidate(
        "room:light_step:evening", scope="room", kind="light_step",
        signature_json={"version": 1, "variants": []}, schedule_json={},
        confidence=0.5, occurrence_count=5, first_seen_ms=1, last_seen_ms=2,
    )
    second = repo.upsert_candidate(
        "room:light_step:evening", scope="room", kind="light_step",
        signature_json={"version": 1, "variants": []}, schedule_json={},
        confidence=0.5, occurrence_count=6, first_seen_ms=1, last_seen_ms=3,
    )
    assert first.id == second.id
    assert second.occurrence_count == 6


def test_episode_upsert_and_status(db):
    patterns = PatternRepo(db)
    episodes = EpisodeRepo(db)
    pattern = patterns.create(
        scope="room", kind="light_step", status="named", name="evening lights",
        signature_json={"version": 1, "variants": []}, schedule_json={},
        confidence=0.6, occurrence_count=1, first_seen_ms=1, last_seen_ms=2,
        dedupe_key="p1",
    )
    episode = episodes.upsert(
        "room:light_step:1800000000000:1800000030000",
        pattern_id=pattern.id, scope="room", kind="light_step",
        start_ms=1_800_000_000_000, end_ms=1_800_000_030_000,
        score=0.9, quality=0.95, signals_json={}, evidence_json={},
    )
    assert episodes.upsert(
        "room:light_step:1800000000000:1800000030000",
        pattern_id=pattern.id, scope="room", kind="light_step",
        start_ms=1_800_000_000_000, end_ms=1_800_000_030_000,
        score=0.9, quality=0.95, signals_json={}, evidence_json={},
    ).id == episode.id
    assert episodes.set_status(episode.id, "confirmed").status == "confirmed"
    assert episodes.list_for_pattern(pattern.id)[0].id == episode.id
    assert episodes.list_recent(limit=10)[0].id == episode.id


def test_link_pattern_only_claims_unlinked_or_same_pattern(db):
    patterns = PatternRepo(db)
    episodes = EpisodeRepo(db)
    pattern = patterns.create(
        scope="room", kind="light_step", status="candidate",
        signature_json={"version": 1}, first_seen_ms=1, last_seen_ms=2,
        dedupe_key="p-link",
    )
    other = patterns.create(
        scope="room", kind="light_step", status="candidate",
        signature_json={"version": 1}, first_seen_ms=1, last_seen_ms=2,
        dedupe_key="p-link-other",
    )
    unlinked = episodes.create(
        scope="room", kind="light_step", start_ms=1, end_ms=2,
        signals_json={}, evidence_json={}, dedupe_key="e-link-unlinked",
    )
    foreign = episodes.create(
        pattern_id=other.id, scope="room", kind="light_step",
        start_ms=3, end_ms=4, signals_json={}, evidence_json={},
        dedupe_key="e-link-foreign",
    )

    assert episodes.link_pattern(
        pattern.id, [unlinked.id, foreign.id, unlinked.id]
    ) == 1
    assert episodes.get(unlinked.id).pattern_id == pattern.id
    assert episodes.get(foreign.id).pattern_id == other.id
    # Repeating is harmless, and a different pattern cannot steal the row.
    assert episodes.link_pattern(pattern.id, [unlinked.id]) == 1
    assert episodes.link_pattern(other.id, [unlinked.id]) == 0
    assert episodes.get(unlinked.id).pattern_id == pattern.id
    assert episodes.link_pattern(pattern.id, []) == 0
    with pytest.raises(ValueError):
        episodes.link_pattern(pattern.id, [unlinked.id], chunk_size=0)


def test_upsert_candidate_keeps_first_seen_floor(db):
    repo = PatternRepo(db)
    repo.upsert_candidate(
        "room:light_step:evening", scope="room", kind="light_step",
        signature_json={"version": 1}, schedule_json={},
        confidence=0.5, occurrence_count=5, first_seen_ms=50, last_seen_ms=200,
    )
    updated = repo.upsert_candidate(
        "room:light_step:evening", scope="room", kind="light_step",
        signature_json={"version": 1}, schedule_json={},
        confidence=0.5, occurrence_count=6, first_seen_ms=100, last_seen_ms=300,
    )
    assert updated.first_seen_ms == 50
    assert updated.last_seen_ms == 300
    # A candidate older than the cap window must not count against it.
    assert repo.count_candidates_since(51) == 0
    assert repo.count_candidates_since(50) == 1


def test_count_candidates_since_only_candidates_in_window(db):
    repo = PatternRepo(db)
    repo.create(
        scope="room", kind="light_step", status="candidate",
        signature_json={"version": 1}, first_seen_ms=100, last_seen_ms=200,
        dedupe_key="candidate-in",
    )
    repo.create(
        scope="room", kind="light_step", status="named",
        signature_json={"version": 1}, first_seen_ms=100, last_seen_ms=200,
        dedupe_key="named-in",
    )
    repo.create(
        scope="room", kind="light_step", status="candidate",
        signature_json={"version": 1}, first_seen_ms=50, last_seen_ms=200,
        dedupe_key="candidate-out",
    )
    assert repo.count_candidates_since(100) == 1
    assert repo.count_candidates_since(101) == 0


def test_delete_pattern_deletes_episodes(db):
    patterns = PatternRepo(db)
    episodes = EpisodeRepo(db)
    pattern = patterns.create(
        scope="room", kind="light_step",
        signature_json={"version": 1}, first_seen_ms=1, last_seen_ms=2,
        dedupe_key="p-delete",
    )
    episode = episodes.create(
        pattern_id=pattern.id, scope="room", kind="light_step",
        start_ms=1, end_ms=2, signals_json={}, evidence_json={},
        dedupe_key="e-delete",
    )
    with patterns.write_transaction():
        assert episodes.delete_for_pattern(pattern.id) == 1
        patterns.delete(pattern.id)
    assert patterns.get(pattern.id) is None
    assert episodes.get(episode.id) is None


def test_episode_upsert_grows_end_and_preserves_user_state(db):
    patterns = PatternRepo(db)
    episodes = EpisodeRepo(db)
    pattern = patterns.create(
        scope="room", kind="light_step", status="named",
        signature_json={"version": 1}, first_seen_ms=1, last_seen_ms=2,
        dedupe_key="p-open",
    )
    key = "room:light_step:1800000000000"
    opened = episodes.upsert(
        key, pattern_id=pattern.id, scope="room", kind="light_step",
        start_ms=1_800_000_000_000, end_ms=1_800_000_060_000,
        score=0.7, quality=0.9, signals_json={}, evidence_json={},
        ended=False,
    )
    episodes.set_status(opened.id, "confirmed")
    episodes.mark_notified(opened.id, "2026-12-01T12:00:00+00:00")

    grown = episodes.upsert(
        key, pattern_id=pattern.id, scope="room", kind="light_step",
        start_ms=1_800_000_000_000, end_ms=1_800_000_120_000,
        score=0.9, quality=0.95, signals_json={}, evidence_json={},
        ended=True,
    )

    assert grown.id == opened.id
    assert grown.end_ms == 1_800_000_120_000
    assert grown.score == 0.9
    assert bool(grown.ended) is True
    assert bool(grown.truncated) is False
    assert grown.status == "confirmed"
    assert grown.notified_at == "2026-12-01T12:00:00+00:00"


def test_mark_notified_normalizes_and_counts_since(db):
    episodes = EpisodeRepo(db)
    marked = episodes.create(
        scope="room", kind="light_step", start_ms=1, end_ms=2,
        signals_json={}, evidence_json={}, dedupe_key="e-marked",
    )
    episodes.create(
        scope="room", kind="light_step", start_ms=3, end_ms=4,
        signals_json={}, evidence_json={}, dedupe_key="e-unmarked",
    )
    episodes.mark_notified(marked.id, "2026-12-01T17:30:00+05:30")
    assert episodes.get(marked.id).notified_at == "2026-12-01T12:00:00+00:00"
    assert episodes.count_notified_since("2026-12-01T00:00:00+00:00") == 1
    assert episodes.count_notified_since("2026-12-01T13:00:00+00:00") == 0


def test_upsert_candidate_preserves_user_fields(db):
    repo = PatternRepo(db)
    created = repo.upsert_candidate(
        "room:light_step:evening", scope="room", kind="light_step",
        signature_json={"version": 1}, schedule_json={},
        confidence=0.5, occurrence_count=5, first_seen_ms=1, last_seen_ms=2,
    )
    repo.update(
        created.id, name="evening lights", status="named", notes="desk lamp"
    )
    refreshed = repo.upsert_candidate(
        "room:light_step:evening", scope="room", kind="light_step",
        signature_json={"version": 1}, schedule_json={},
        confidence=0.6, occurrence_count=6, first_seen_ms=1, last_seen_ms=3,
    )
    assert refreshed.id == created.id
    assert refreshed.name == "evening lights"
    assert refreshed.status == "named"
    assert refreshed.notes == "desk lamp"
    assert refreshed.occurrence_count == 6


def test_update_and_delete_round_trip(db):
    repo = PatternRepo(db)
    pattern = repo.create(
        scope="room", kind="light_step",
        signature_json={"version": 1}, first_seen_ms=1, last_seen_ms=2,
        dedupe_key="p-update",
    )
    updated = repo.update(
        pattern.id, name="evening lights", status="named", notes="desk lamp"
    )
    assert (updated.name, updated.status, updated.notes) == (
        "evening lights",
        "named",
        "desk lamp",
    )
    cleared = repo.update(pattern.id, name=None)
    assert cleared.name is None
    repo.delete(pattern.id)
    assert repo.get(pattern.id) is None
    repo.delete(pattern.id)  # repeating a delete is a no-op success


def test_prune_before_deletes_only_old_episodes_in_batches(db):
    episodes = EpisodeRepo(db)
    old_ms = int(datetime(2026, 9, 1, tzinfo=UTC).timestamp() * 1000)
    new_ms = int(datetime(2026, 11, 1, tzinfo=UTC).timestamp() * 1000)
    for index in range(3):
        episodes.create(
            scope="room",
            kind="light_step",
            start_ms=old_ms + index * 60_000,
            end_ms=old_ms + (index + 1) * 60_000,
            signals_json={},
            evidence_json={},
            dedupe_key=f"ep:old:{index}",
        )
    for index in range(2):
        episodes.create(
            scope="room",
            kind="light_step",
            start_ms=new_ms + index * 60_000,
            end_ms=new_ms + (index + 1) * 60_000,
            signals_json={},
            evidence_json={},
            dedupe_key=f"ep:new:{index}",
        )

    cutoff = datetime(2026, 10, 1, tzinfo=UTC).isoformat()
    deleted = episodes.prune_before(cutoff, batch_size=1)

    assert deleted == 3
    remaining = episodes.list_recent(limit=100)
    assert len(remaining) == 2
    assert all(episode.start_ms >= new_ms for episode in remaining)
    # A second prune is a no-op rather than an error.
    assert episodes.prune_before(cutoff, batch_size=1) == 0
    with pytest.raises(ValueError):
        episodes.prune_before(cutoff, batch_size=0)


def test_json_columns_reject_none(db):
    patterns = PatternRepo(db)
    with pytest.raises(ValueError):
        patterns.create(
            scope="room", kind="light_step", signature_json=None,
            first_seen_ms=1, last_seen_ms=2, dedupe_key="p-null",
        )
    pattern = patterns.create(
        scope="room", kind="light_step", signature_json={"version": 1},
        first_seen_ms=1, last_seen_ms=2, dedupe_key="p-json",
    )
    with pytest.raises(ValueError):
        patterns.update(pattern.id, schedule_json=None)
    with pytest.raises(ValueError):
        patterns.upsert_candidate(
            "p-json", scope="room", kind="light_step", signature_json=None,
            schedule_json={}, first_seen_ms=1, last_seen_ms=2,
        )

    episodes = EpisodeRepo(db)
    with pytest.raises(ValueError):
        episodes.create(
            scope="room", kind="light_step", start_ms=1, end_ms=2,
            signals_json=None, evidence_json={}, dedupe_key="e-null",
        )
    with pytest.raises(ValueError):
        episodes.upsert(
            "e-null", scope="room", kind="light_step", start_ms=1, end_ms=2,
            signals_json={}, evidence_json=None,
        )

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

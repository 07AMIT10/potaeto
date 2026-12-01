"""Recurring episodes become candidates; scattered ones do not.

Every call pins ``timezone="UTC"`` so the local-time assertions do not depend
on the host timezone. ``BASE_MS`` is 2027-01-15T00:00:00Z, so
``BASE_MS + minute * 60_000`` is 00:00 UTC plus ``minute`` minutes: the local
minute of day equals ``minute`` in UTC and can be reasoned about directly.
(The brief's illustrative 1_800_000_000_000 ms is 08:00 UTC, not midnight,
which would make its own 19:40 assertion false once the zone is pinned.)
"""

from app.patterns.cluster import PatternDraft, cluster_episodes
from app.patterns.detect import EpisodeDraft

BASE_MS = 1_799_971_200_000
DAY_MS = 86_400_000
NOW_MS = BASE_MS + 10 * DAY_MS
EVENING_MINUTE = 19 * 60 + 40


def _episode(
    day,
    minute,
    kind="light_step",
    scope="room",
    quality=0.95,
    signals=None,
):
    start = BASE_MS + day * DAY_MS + minute * 60_000
    return EpisodeDraft(
        scope=scope,
        kind=kind,
        start_ms=start,
        end_ms=start + 90 * 60_000,
        signals=(
            signals
            if signals is not None
            else {"light": {"delta": 80, "before": 0, "during": 80}}
        ),
        evidence={"coverage": 0.98},
        score=0.9,
        quality=quality,
        dedupe_key=f"{scope}:{kind}:{start}:{start + 90 * 60_000}",
    )


def test_clusters_six_evening_episodes():
    episodes = [_episode(day, EVENING_MINUTE) for day in range(6)]
    drafts = cluster_episodes(episodes, now_ms=NOW_MS, timezone="UTC")
    assert len(drafts) == 1
    assert drafts[0].occurrence_count == 6
    assert drafts[0].signature["variants"][0]["time_of_day"]["median_local"] == (
        "19:40"
    )


def test_scattered_episodes_do_not_cluster():
    episodes = [
        _episode(day, hour * 60) for day, hour in enumerate([1, 5, 9, 13, 17, 21])
    ]
    assert cluster_episodes(episodes, now_ms=NOW_MS, timezone="UTC") == []


def test_low_quality_episodes_are_excluded():
    episodes = [_episode(day, EVENING_MINUTE, quality=0.5) for day in range(6)]
    assert cluster_episodes(episodes, now_ms=NOW_MS, timezone="UTC") == []


def test_candidate_cap_is_respected():
    episodes = []
    for hour in range(6):
        episodes.extend(
            _episode(day, hour * 60 + 30, kind=f"kind_{hour}") for day in range(6)
        )
    drafts = cluster_episodes(episodes, now_ms=NOW_MS, timezone="UTC", max_candidates=2)
    assert len(drafts) == 2
    assert all(isinstance(draft, PatternDraft) for draft in drafts)
    assert len({draft.dedupe_key for draft in drafts}) == 2


def test_fewer_than_min_occurrences_is_not_a_candidate():
    episodes = [_episode(day, EVENING_MINUTE) for day in range(4)]
    assert cluster_episodes(episodes, now_ms=NOW_MS, timezone="UTC") == []


def test_signature_schedule_and_provenance_are_populated():
    episodes = [_episode(day, EVENING_MINUTE) for day in range(6)]
    [draft] = cluster_episodes(episodes, now_ms=NOW_MS, timezone="UTC")

    assert draft.scope == "room"
    assert draft.kind == "light_step"
    assert draft.occurrence_count == 6
    assert len(draft.episodes) == 6
    assert [episode.start_ms for episode in draft.episodes] == sorted(
        episode.start_ms for episode in episodes
    )
    assert draft.first_seen_ms == BASE_MS + EVENING_MINUTE * 60_000
    assert draft.last_seen_ms == (BASE_MS + 5 * DAY_MS + EVENING_MINUTE * 60_000)
    assert draft.next_expected_ms == (BASE_MS + 10 * DAY_MS + EVENING_MINUTE * 60_000)

    variant = draft.signature["variants"][0]
    assert draft.signature["version"] == 1
    assert variant["signals"] == [
        {
            "metric": "light",
            "direction": "up",
            "delta": 80.0,
            "min_duration_s": 5400,
            "required": True,
        }
    ]
    assert variant["order"] == ["light"]
    assert variant["duration"] == {
        "median_s": 5400,
        "p25_s": 5400,
        "p75_s": 5400,
    }
    assert variant["time_of_day"] == {"median_local": "19:40", "mad_min": 0.0}
    assert len(variant["weekdays"]) == 6

    schedule = draft.schedule
    assert schedule["timezone"] == "UTC"
    assert schedule["expected_window"] == {
        "start_local": "19:40",
        "end_local": "19:40",
        "start_minute": 1180,
        "end_minute": 1180,
    }
    assert schedule["days"] == "mixed"
    assert schedule["jitter_min"] == 0.0
    assert schedule["typical_duration_min"] == 90.0
    assert schedule["coverage"] == 0.429
    assert draft.dedupe_key == "room:light_step:light:39"


def test_timezone_controls_local_time():
    episodes = [_episode(day, EVENING_MINUTE) for day in range(6)]
    # Etc/GMT-5 is UTC+5, so 19:40 UTC is 00:40 the next local day.
    [draft] = cluster_episodes(episodes, now_ms=NOW_MS, timezone="Etc/GMT-5")
    variant = draft.signature["variants"][0]
    assert variant["time_of_day"]["median_local"] == "00:40"
    assert draft.schedule["timezone"] == "Etc/GMT-5"

"""Recurring episodes become candidates; scattered ones do not.

Every call pins ``timezone="UTC"`` so the local-time assertions do not depend
on the host timezone. ``BASE_MS`` is 2027-01-15T00:00:00Z, so
``BASE_MS + minute * 60_000`` is 00:00 UTC plus ``minute`` minutes: the local
minute of day equals ``minute`` in UTC and can be reasoned about directly.
(The brief's illustrative 1_800_000_000_000 ms is 08:00 UTC, not midnight,
which would make its own 19:40 assertion false once the zone is pinned.)
"""

from app.modules.patterns.cluster import PatternDraft, cluster_episodes
from app.modules.patterns.detect import EpisodeDraft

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
    score=0.9,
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
        score=score,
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


def test_direction_is_part_of_the_group_identity():
    episodes = []
    for day in range(6):
        episodes.append(
            _episode(
                day,
                19 * 60,
                signals={"light": {"delta": 80, "before": 0, "during": 80}},
            )
        )
        episodes.append(
            _episode(
                day,
                23 * 60,
                signals={"light": {"delta": -80, "before": 80, "during": 0}},
            )
        )

    drafts = cluster_episodes(episodes, now_ms=NOW_MS, timezone="UTC")

    assert len(drafts) == 2
    by_direction = {
        draft.signature["variants"][0]["signals"][0]["direction"]: draft
        for draft in drafts
    }
    assert set(by_direction) == {"up", "down"}
    assert by_direction["up"].occurrence_count == 6
    assert by_direction["down"].occurrence_count == 6
    assert (
        by_direction["up"].signature["variants"][0]["time_of_day"]["median_local"]
        == "19:00"
    )
    assert (
        by_direction["down"].signature["variants"][0]["time_of_day"]["median_local"]
        == "23:00"
    )


def test_dedupe_key_folds_midnight_to_one_bucket():
    late = [_episode(day, 23 * 60 + 58) for day in range(6)]
    early = [_episode(day, 2) for day in range(6)]
    [late_draft] = cluster_episodes(late, now_ms=NOW_MS, timezone="UTC")
    [early_draft] = cluster_episodes(early, now_ms=NOW_MS, timezone="UTC")
    # 23:58 is bucket 48 and 00:02 is bucket 0; both fold to 0.
    assert late_draft.dedupe_key == early_draft.dedupe_key
    assert late_draft.dedupe_key == "room:light_step:light.up:0"


def test_weekly_gap_uses_the_relaxed_mad_limit():
    episodes = [
        _episode(day, 19 * 60 if index % 2 == 0 else 21 * 60 + 30)
        for index, day in enumerate(range(0, 50, 7))
    ]
    # 8 weekly occurrences, half at 19:00 and half at 21:30, so MAD is 75 min.
    # A 60-minute daily limit would reject this; the weekly limit accepts it.
    drafts = cluster_episodes(
        episodes,
        now_ms=BASE_MS + 56 * DAY_MS,
        timezone="UTC",
        window_days=90,
    )
    assert len(drafts) == 1
    assert drafts[0].signature["variants"][0]["time_of_day"]["mad_min"] == 75.0
    assert drafts[0].schedule["jitter_min"] == 75.0


def test_accepted_candidate_confidence_never_falls_below_half():
    episodes = [
        _episode(day, 19 * 60 if day % 2 == 0 else 19 * 60 + 118) for day in range(6)
    ]
    [draft] = cluster_episodes(episodes, now_ms=NOW_MS, timezone="UTC")
    assert draft.schedule["jitter_min"] == 59.0
    assert draft.confidence >= 0.5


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
    assert draft.confidence >= 0.5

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
    assert variant["preconditions"] == [
        {"metric": "light", "before_median": 0.0, "before_mad": 0.0}
    ]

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
    assert draft.dedupe_key == "room:light_step:light.up:39"


def test_timezone_controls_local_time():
    episodes = [_episode(day, EVENING_MINUTE) for day in range(6)]
    # Etc/GMT-5 is UTC+5, so 19:40 UTC is 00:40 the next local day.
    [draft] = cluster_episodes(episodes, now_ms=NOW_MS, timezone="Etc/GMT-5")
    variant = draft.signature["variants"][0]
    assert variant["time_of_day"]["median_local"] == "00:40"
    assert draft.schedule["timezone"] == "Etc/GMT-5"


def test_midnight_straddling_episodes_cluster():
    minutes = [23 * 60 + 55, 5, 23 * 60 + 55, 5, 23 * 60 + 55, 5]
    episodes = [_episode(day, minute) for day, minute in enumerate(minutes)]
    [draft] = cluster_episodes(episodes, now_ms=NOW_MS, timezone="UTC")
    variant = draft.signature["variants"][0]
    assert variant["time_of_day"]["mad_min"] <= 10.0


def test_episodes_outside_the_window_are_excluded():
    episodes = [_episode(day, EVENING_MINUTE) for day in range(6)]
    assert (
        cluster_episodes(episodes, now_ms=BASE_MS + 20 * DAY_MS, timezone="UTC") == []
    )


def test_five_episodes_on_one_day_are_not_recurring():
    episodes = [_episode(0, 19 * 60 + index) for index in range(5)]
    assert cluster_episodes(episodes, now_ms=NOW_MS, timezone="UTC") == []


def test_preconditions_require_a_clean_before_state():
    clean = [_episode(day, EVENING_MINUTE) for day in range(6)]
    [clean_draft] = cluster_episodes(clean, now_ms=NOW_MS, timezone="UTC")
    assert clean_draft.signature["variants"][0]["preconditions"] == [
        {"metric": "light", "before_median": 0.0, "before_mad": 0.0}
    ]

    noisy = [
        _episode(
            day,
            EVENING_MINUTE,
            signals={
                "light": {
                    "delta": 80,
                    "before": day * 20,
                    "during": day * 20 + 80,
                }
            },
        )
        for day in range(6)
    ]
    [noisy_draft] = cluster_episodes(noisy, now_ms=NOW_MS, timezone="UTC")
    assert "preconditions" not in noisy_draft.signature["variants"][0]


def test_candidates_rank_by_occurrence_score_and_quality():
    strong = [
        _episode(day, 8 * 60, kind="light_step", score=0.9, quality=0.95)
        for day in range(6)
    ]
    weak = [
        _episode(day, 12 * 60, kind="sound_episode", score=0.6, quality=0.85)
        for day in range(6)
    ]
    drafts = cluster_episodes(strong + weak, now_ms=NOW_MS, timezone="UTC")
    assert [draft.kind for draft in drafts] == ["light_step", "sound_episode"]


def test_expected_window_end_of_day_is_not_formatted_as_24_00():
    minutes = [1410, 1420, 1430, 1435, 1438, 1439]
    episodes = [_episode(day, minute) for day, minute in enumerate(minutes)]
    [draft] = cluster_episodes(episodes, now_ms=NOW_MS, timezone="UTC")
    window = draft.schedule["expected_window"]
    assert window["end_minute"] == 1440
    assert window["end_local"] == "00:00"

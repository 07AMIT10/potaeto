"""Episode-to-pattern matching, confidence movement, and notification gates.

Every call pins ``timezone="UTC"`` so local-time assertions do not depend on
the host zone. ``BASE_MS`` is 2027-01-15T00:00:00Z (a Friday), so
``BASE_MS + minute * 60_000`` is 00:00 UTC plus ``minute`` minutes and the
local minute of day equals ``minute`` in UTC. (The brief's illustrative
``1_800_000_000_000`` ms is 08:00 UTC — 11 h 40 min from its own 19:40 median —
which makes its ``>= 0.75`` assertion unreachable once the time-of-day weight
is applied. The cluster test notes the same trap; both tests start from
midnight instead.)
"""

from types import SimpleNamespace

import pytest

from app.modules.patterns.detect import EpisodeDraft
from app.modules.patterns.match import (
    apply_feedback,
    best_variant_score,
    pattern_status_after,
    score_episode,
    should_notify,
)

BASE_MS = 1_799_971_200_000
EVENING_MINUTE = 19 * 60 + 40

SIGNATURE = {
    "version": 1,
    "variants": [
        {
            "signals": [
                {"metric": "light", "direction": "up", "delta": 20, "required": True}
            ],
            "order": ["light"],
            "duration": {"median_s": 5400, "p25_s": 2400, "p75_s": 10200},
            "time_of_day": {"median_local": "19:40", "mad_min": 35},
            "weekdays": [0, 1, 2, 3, 4],
        }
    ],
}


def _pattern(**over):
    base: dict[str, object] = {
        "id": "p1",
        "name": "evening lights",
        "status": "named",
        "confidence": 0.6,
        "signature_json": SIGNATURE,
        "schedule_json": {"timezone": "UTC"},
    }
    base.update(over)
    return SimpleNamespace(**base)


def _episode(**over):
    start_ms = BASE_MS + EVENING_MINUTE * 60_000
    base: dict[str, object] = {
        "scope": "room",
        "kind": "light_step",
        "start_ms": start_ms,
        "end_ms": start_ms + 90 * 60_000,
        "signals": {"light": {"delta": 80}},
        "evidence": {"coverage": 0.98},
        "score": 0.9,
        "quality": 0.95,
    }
    base.update(over)
    return EpisodeDraft(**base, dedupe_key="e1")  # type: ignore[arg-type]


def test_exact_match_is_high():
    assert best_variant_score(_pattern(), _episode(), timezone="UTC") >= 0.75


def test_missing_required_signal_lowers_score():
    episode = _episode(signals={"sound": {"delta": 6}})
    assert score_episode(_pattern(), episode, timezone="UTC") < 0.5


def test_missing_required_signal_never_notifies():
    episode = _episode(signals={"sound": {"delta": 6}}, quality=0.95)
    score = score_episode(_pattern(), episode, timezone="UTC")
    assert not should_notify(score, episode.quality, 0.9)


def test_malformed_variants_fail_closed():
    for signature in (
        {"version": 1, "variants": [{}]},
        {"version": 1, "variants": []},
        {"version": 1, "variants": [{"signals": []}]},
    ):
        pattern = _pattern(signature_json=signature)
        assert score_episode(pattern, _episode(), timezone="UTC") == 0.0
        assert best_variant_score(pattern, _episode(), timezone="UTC") == 0.0


def test_feedback_rules():
    assert apply_feedback(0.5, "confirmed") == 0.6
    assert apply_feedback(0.5, "rejected") == 0.4
    assert apply_feedback(0.1, "rejected") == 0.0
    assert pattern_status_after(0.34) == "paused"
    assert pattern_status_after(0.35) == "named"


def test_feedback_clamps_at_one():
    assert apply_feedback(0.95, "confirmed") == 1.0
    assert apply_feedback(1.0, "confirmed") == 1.0


def test_notify_thresholds():
    assert should_notify(0.8, 0.9, 0.6) is True
    assert should_notify(0.74, 0.9, 0.6) is False
    assert should_notify(0.8, 0.79, 0.6) is False
    assert should_notify(0.8, 0.9, 0.49) is False
    assert should_notify(0.8, 0.9, 0.5) is True


def test_ideal_match_scores_one():
    episode = _episode(signals={"light": {"delta": 20}})
    assert score_episode(_pattern(), episode, timezone="UTC") == 1.0


def test_off_schedule_episode_is_penalised():
    early = _episode(start_ms=BASE_MS + (EVENING_MINUTE - 6 * 60) * 60_000)
    score = score_episode(_pattern(), early, timezone="UTC")
    assert 0.5 < score < 0.75


def test_best_variant_score_uses_the_best_variant():
    off_variant = dict(SIGNATURE["variants"][0])
    off_variant["signals"] = [
        {"metric": "sound", "direction": "up", "delta": 4, "required": True}
    ]
    off_variant["order"] = ["sound"]
    both = {"version": 1, "variants": [off_variant, SIGNATURE["variants"][0]]}
    best = best_variant_score(_pattern(signature_json=both), _episode(), timezone="UTC")
    single = best_variant_score(_pattern(), _episode(), timezone="UTC")
    assert best == pytest.approx(single)
    assert best == pytest.approx(
        score_episode(_pattern(signature_json=both), _episode(), timezone="UTC")
    )


def test_mixed_schedule_earns_partial_weekday_credit():
    saturday = _episode(start_ms=BASE_MS + 24 * 60 * 60_000 + EVENING_MINUTE * 60_000)
    strict = score_episode(
        _pattern(schedule_json={"timezone": "UTC", "days": "weekdays"}),
        saturday,
        timezone="UTC",
    )
    mixed = score_episode(
        _pattern(schedule_json={"timezone": "UTC", "days": "mixed"}),
        saturday,
        timezone="UTC",
    )
    assert mixed > strict
    assert mixed - strict == pytest.approx(0.05 * 0.5)


def test_empty_weekdays_means_never():
    no_claim = dict(SIGNATURE["variants"][0])
    del no_claim["weekdays"]
    never = dict(SIGNATURE["variants"][0])
    never["weekdays"] = []
    free = {"version": 1, "variants": [no_claim]}
    none = {"version": 1, "variants": [never]}
    episode = _episode(signals={"light": {"delta": 20}})

    assert score_episode(_pattern(signature_json=free), episode, timezone="UTC") == 1.0
    assert score_episode(
        _pattern(signature_json=none), episode, timezone="UTC"
    ) == pytest.approx(0.95)
    mixed = _pattern(
        signature_json=none, schedule_json={"timezone": "UTC", "days": "mixed"}
    )
    assert score_episode(mixed, episode, timezone="UTC") == pytest.approx(0.975)


def test_spec_without_delta_is_skipped_in_magnitude():
    variant = dict(SIGNATURE["variants"][0])
    variant["signals"] = [
        {"metric": "light", "direction": "up", "delta": 20, "required": True},
        {"metric": "sound", "direction": "up", "required": True},
    ]
    variant["order"] = ["light", "sound"]
    signature = {"version": 1, "variants": [variant]}
    episode = _episode(signals={"light": {"delta": 20}, "sound": {"delta": 6}})
    assert score_episode(
        _pattern(signature_json=signature), episode, timezone="UTC"
    ) == pytest.approx(1.0)


def test_opposite_direction_does_not_match():
    lights_off = _episode(signals={"light": {"delta": -80}})
    derived_off = _episode(signals={"light": {"before": 80, "during": 0}})
    for episode in (lights_off, derived_off):
        score = score_episode(_pattern(), episode, timezone="UTC")
        assert score < 0.75
        assert not should_notify(score, episode.quality, 0.9)
    matching = _episode()
    assert score_episode(_pattern(), matching, timezone="UTC") >= 0.75


def test_two_signal_variant_requires_every_direction():
    variant = dict(SIGNATURE["variants"][0])
    variant["signals"] = [
        {"metric": "light", "direction": "up", "delta": 20, "required": True},
        {"metric": "sound", "direction": "up", "delta": 6, "required": True},
    ]
    variant["order"] = ["light", "sound"]
    pattern = _pattern(signature_json={"version": 1, "variants": [variant]})

    matching = _episode(signals={"light": {"delta": 80}, "sound": {"delta": 6}})
    assert score_episode(pattern, matching, timezone="UTC") >= 0.75

    one_wrong = _episode(signals={"light": {"delta": 80}, "sound": {"delta": -6}})
    score = score_episode(pattern, one_wrong, timezone="UTC")
    assert score < 0.75
    assert not should_notify(score, one_wrong.quality, 0.9)


def test_unknown_direction_fails_closed():
    variant = dict(SIGNATURE["variants"][0])
    variant["signals"] = [
        {"metric": "light", "direction": "sideways", "delta": 20, "required": True}
    ]
    pattern = _pattern(signature_json={"version": 1, "variants": [variant]})
    score = score_episode(pattern, _episode(), timezone="UTC")
    assert score < 0.75
    assert not should_notify(score, 0.95, 0.9)

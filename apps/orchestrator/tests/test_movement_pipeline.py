"""Tests for the movement metrics pipeline.

The fixtures are synthetic and live around the origin. Each pinned case is
checked numerically: distances against the fixture's known geodesic length,
moving time against an explicit pause, elevation against a constructed climb,
and the outcome rule against the design's total order.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from geographiclib.geodesic import Geodesic

from app.modules.movement.importers import parse_gpx
from app.modules.movement.pipeline import MovementPipeline, compute, smooth_series
from app.modules.movement.types import Event, Point

FIXTURES = Path(__file__).parent / "fixtures" / "movement"
CLEAN_GPX = FIXTURES / "clean.gpx"
TWO_SEGMENTS_GPX = FIXTURES / "two_segments.gpx"
SPIKE_GPX = FIXTURES / "spike.gpx"

CLEAN_DISTANCE_M = 156.90347192691073
BASE_MS = 1_704_067_200_000
SECOND_MS = 1_000
WGS84 = Geodesic.WGS84


def _clean() -> list[Point]:
    return parse_gpx(CLEAN_GPX.read_bytes())


def straight_points(distance_m: float, speed_mps: float) -> list[Point]:
    """Build a northward straight track with a fixed sample speed."""
    intervals = max(1, round(distance_m / speed_mps))
    step = distance_m / intervals
    points: list[Point] = []
    for index in range(intervals + 1):
        position = WGS84.Direct(0.0, 0.0, 0.0, index * step)
        points.append(
            Point(
                t_ms=BASE_MS + index * SECOND_MS,
                lat=position["lat2"],
                lon=position["lon2"],
                ele_m=10.0,
            )
        )
    return points


def test_clean_fixture_metrics():
    points = _clean()
    derived = compute(points, [])

    assert derived.distance_m == pytest.approx(CLEAN_DISTANCE_M, rel=0.02)
    assert derived.duration_s == 119
    assert derived.moving_s == 119
    assert derived.point_count == 120
    assert derived.confidence == pytest.approx(1.0)
    assert derived.avg_speed_mps == pytest.approx(
        derived.distance_m / derived.moving_s
    )
    assert derived.avg_pace_s_km == pytest.approx(
        derived.moving_s / (derived.distance_m / 1000)
    )


def test_pipeline_handles_a_zero_epoch_timeline():
    points = [replace(point, t_ms=point.t_ms - BASE_MS) for point in _clean()]

    derived = compute(points, [])

    assert points[0].t_ms == 0
    assert derived.duration_s == 119
    assert derived.moving_s == 119
    assert derived.distance_m == pytest.approx(CLEAN_DISTANCE_M, rel=0.02)


def test_gap_is_not_bridged_but_counts_in_elapsed_time():
    points = parse_gpx(TWO_SEGMENTS_GPX.read_bytes())
    derived = compute(points, [])

    assert derived.duration_s == 179
    assert derived.moving_s == 118
    assert derived.distance_m == pytest.approx(CLEAN_DISTANCE_M, rel=0.02)
    assert derived.point_count == 120


def test_coordinate_spike_is_gated_out_of_distance():
    points = parse_gpx(SPIKE_GPX.read_bytes())
    derived = compute(points, [])

    assert derived.distance_m == pytest.approx(CLEAN_DISTANCE_M, rel=0.02)
    assert derived.point_count == 120
    assert derived.confidence == pytest.approx(119 / 120)


def test_poor_accuracy_sample_is_excluded_from_distance():
    points = _clean()
    clean_distance = compute(points, []).distance_m
    points[30] = replace(points[30], accuracy_m=50.0)

    derived = compute(points, [])

    assert derived.distance_m == pytest.approx(clean_distance, rel=0.02)
    assert derived.confidence == pytest.approx(119 / 120)


def test_moving_time_excludes_a_stationary_minute():
    clean = _clean()
    points = []
    for index, point in enumerate(clean):
        coordinate = index if index <= 10 else (10 if index < 70 else index - 60)
        points.append(replace(point, lat=clean[coordinate].lat, lon=clean[coordinate].lon))

    derived = compute(points, [])

    assert derived.duration_s == 119
    assert derived.moving_s == 59


def test_explicit_pause_events_win_over_motion_estimates():
    points = _clean()
    events = [
        Event(t_ms=BASE_MS + 10 * SECOND_MS, kind="pause"),
        Event(t_ms=BASE_MS + 70 * SECOND_MS, kind="resume"),
    ]

    derived = compute(points, events)

    assert derived.duration_s == 119
    assert derived.moving_s == 59


def test_explicit_pause_path_excludes_a_gps_gap():
    points = [
        replace(point, t_ms=point.t_ms + (59 * SECOND_MS if index >= 60 else 0))
        for index, point in enumerate(_clean())
    ]
    events = [
        Event(t_ms=BASE_MS + 10 * SECOND_MS, kind="pause"),
        Event(t_ms=BASE_MS + 20 * SECOND_MS, kind="resume"),
    ]

    derived = compute(points, events)

    # A 60 s gap (178 s elapsed, 118 s inside segments) and a 10 s pause that
    # falls inside the first segment: 118 - 10 = 108 moving seconds.
    assert points[60].t_ms - points[59].t_ms == 60 * SECOND_MS
    assert derived.duration_s == 178
    assert derived.moving_s == 108
    assert derived.distance_m == pytest.approx(CLEAN_DISTANCE_M, rel=0.02)


def test_elevation_sawtooth_does_not_accumulate_ascent():
    points = [
        replace(point, ele_m=10.0 + (index % 2))
        for index, point in enumerate(straight_points(143.0, 1.2))
    ]

    derived = compute(points, [])

    assert derived.ascent_m < 3.0
    assert derived.descent_m < 3.0


def test_elevation_climb_is_counted_once():
    points = []
    for index, point in enumerate(straight_points(155.0, 1.3)):
        if index < 10:
            elevation = 10.0
        elif index < 80:
            elevation = 10.0 + (index - 10) / 70.0 * 40.0
        else:
            elevation = 50.0
        points.append(replace(point, ele_m=elevation))

    derived = compute(points, [])

    assert 35.0 <= derived.ascent_m <= 45.0
    assert derived.descent_m < 3.0


def test_splits_interpolate_one_kilometre_boundaries():
    points = straight_points(2500.0, 1.4)
    derived = compute(points, [], source="tap")

    assert [lap.idx for lap in derived.laps] == [0, 1, 2]
    assert [lap.distance_m for lap in derived.laps] == pytest.approx(
        [1000.0, 1000.0, 500.0], abs=1.0
    )
    assert sum(lap.duration_s for lap in derived.laps) == pytest.approx(
        derived.moving_s, abs=1
    )
    assert derived.laps[0].start_ms == BASE_MS
    assert derived.laps[-1].end_ms == points[-1].t_ms


def test_classification_uses_sustained_smoothed_speed():
    run = compute(straight_points(480.0, 8.0), [], source="tap")
    walk = compute(straight_points(144.0, 1.2), [], source="tap")

    assert run.kind == "run"
    assert walk.kind == "walk"


def test_auto_discards_a_short_small_session():
    points = straight_points(200.0, 200.0 / 180.0)

    derived = compute(points, [], source="auto")

    assert derived.duration_s == 180
    assert derived.status == "discard"


def test_auto_candidate_when_confidence_is_low():
    points = straight_points(900.0, 1.5)
    points = [
        replace(point, accuracy_m=50.0) if index % 2 == 0 else point
        for index, point in enumerate(points)
    ]

    derived = compute(points, [], source="auto")

    assert derived.duration_s == 600
    assert derived.confidence == pytest.approx(300 / 601)
    assert derived.confidence < 0.6
    assert derived.status == "candidate"


def test_explicit_sessions_are_recorded_when_long_enough():
    clean = _clean()
    short_tap = straight_points(108.0, 1.2)

    assert compute(clean, [], source="tap").status == "recorded"
    assert compute(clean, [], source="import").status == "recorded"
    assert compute(short_tap, [], source="tap").status == "recorded"
    assert compute(clean, [], source="auto").status == "discard"


def test_a_backward_elapsed_clock_opens_a_gap_without_reordering_wall_time():
    points = [
        replace(point, elapsed_ns=index * 1_000_000_000)
        for index, point in enumerate(_clean())
    ]
    points[60] = replace(points[60], elapsed_ns=10 * 1_000_000_000)
    generated: list[Event] = []

    derived = compute(
        points, [], source="tap", generated_events=generated
    )

    gaps = [event for event in generated if event.kind == "gps_gap"]
    assert len(gaps) == 1
    assert gaps[0].t_ms == points[60].t_ms
    assert derived.duration_s == 119
    assert derived.distance_m == pytest.approx(CLEAN_DISTANCE_M, rel=0.02)


def test_smooth_series_keeps_length_and_timestamps_and_uses_21_seconds():
    series = [(index * SECOND_MS, 0.0) for index in range(41)]
    series[20] = (20 * SECOND_MS, 1.0)

    smoothed = smooth_series(series)

    assert len(smoothed) == len(series)
    assert [t_ms for t_ms, _ in smoothed] == [t_ms for t_ms, _ in series]
    # A 21 s triangular window has half-width 10 s: the impulse reaches the
    # sample 10 s away and not the one 11 s away.
    assert smoothed[10][1] > 0.0
    assert smoothed[9][1] == 0.0
    assert smoothed[20][1] == pytest.approx(11 / 121)
    assert smoothed[30][1] > 0.0
    assert smoothed[31][1] == 0.0


def test_pipeline_class_delegates_to_compute():
    points = _clean()

    assert MovementPipeline().compute(points, []) == compute(points, [])

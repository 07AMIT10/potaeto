"""Task 6 body analytics tests: sleep, activity, cardiac gating (synthetic)."""

from __future__ import annotations

import gzip
import hashlib
import json
import math
from datetime import UTC, datetime

import pytest

from app.db.repositories.devices import DeviceRepo
from app.db.repositories.users import UserRepo
from app.modules.wearables.repo import (
    WearableAnalyticsRepo,
    WearableBurstRollupRepo,
    WearableChunkRepo,
    WearableDailyRollupRepo,
    WearableSessionRepo,
)
from app.modules.wearables.body import (
    ALGORITHM_VERSION,
    CALIBRATION_MARKER_CODES,
    DBA_SLEEP_MAX_MG,
    FUSION_MARKER_PAUSE_CODES,
    FUSION_MARKER_RESUME_CODES,
    LIFESTYLE_MARKER_CODES,
    MARKER_LABELS,
    SLEEP_MIN_ACC_SAMPLES_PER_EPOCH,
    Epoch,
    EpochAccumulator,
    analyze_light_samples,
    analyze_pressure_samples,
    autocorr_hr_bpm,
    compute_body_by_date,
    detect_dark_windows,
    detect_sleep_by_wake_date,
    fft_hr_bpm,
    fusion_marker_intervals,
    gate_cardiac_burst,
    marker_label,
    nightly_log_rmssd_from_bursts,
    ppg_vs_pah_hr_mae,
    resting_hr_from_bursts,
    summarize_solo_hr,
)
from app.modules.wearables.processing import _to_burst_rows, merge_sums_from_ibis
from app.modules.wearables.rollups import analyze_and_persist, pooled_hrv, recompute_daily
from app.modules.wearables.store import WearablesStore


def _utc_ms(year, month, day, hour=0, minute=0):
    return int(datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp() * 1000)


# Justification for the dba_rms_mg default (body-v2): the DBA-RMS gate
# requires a known low DBA on a still epoch, so this helper's still epochs
# carry dba_rms_mg=5.0 mg (a still wrist). Fixtures that must fail the DBA
# gate pass dba_rms_mg explicitly. Awake fixtures (enmo=300) are unaffected:
# they fail the ENMO leg regardless of DBA.
def _epoch(
    start_ms,
    *,
    enmo=5.0,
    steps=0,
    wear_sec=30.0,
    known_sec=30.0,
    dba_rms_mg=5.0,
    acc_count=750,
):
    return Epoch(
        start_utc_ms=start_ms,
        enmo_mean_mg=enmo,
        acc_count=acc_count,
        mean_x=0.0,
        mean_y=0.0,
        mean_z=9.80665,
        steps=steps,
        wear_sec=wear_sec,
        wear_known_sec=known_sec,
        dba_rms_mg=dba_rms_mg,
    )


def _segments(start_ms, segments):
    """Epochs from (epoch_count, kwargs) segments at 30 s spacing."""
    epochs = []
    cur = start_ms
    for count, kwargs in segments:
        for _ in range(count):
            epochs.append(_epoch(cur, **kwargs))
            cur += 30_000
    return epochs


_G_MS2 = 9.80665


def _phone_vectors():
    """Alternating +/-0.4 g x-tilt vectors at magnitude 1.03 g.

    ENMO per sample is 30 mg; the epoch mean vector is (0, 0, z) with z
    constant across samples, so each sample's deviation from the epoch mean
    is exactly the +/-0.4 g x component: DBA-RMS = 400 mg. Arm-angle (epoch
    mean direction) is stable, so only the DBA gate can reject these epochs.
    """
    tilt = 0.4 * _G_MS2
    z = math.sqrt((1.03 * _G_MS2) ** 2 - tilt**2)
    return [(tilt, 0.0, z), (-tilt, 0.0, z)]


def _accumulator_epochs(start_ms, segments):
    """Epochs via EpochAccumulator from (epoch_count, kind) segments.

    kind "phone": alternating _phone_vectors samples (40 per epoch, above
    SLEEP_MIN_ACC_SAMPLES_PER_EPOCH so the epochs are sleep-eligible).
    kind "still": constant (0, 0, g) samples -- ENMO 0, DBA-RMS 0 (this is
    also the pinned-arm case: magnitude never exceeds 1 g).
    """
    acc = EpochAccumulator(start_ms)
    phone = _phone_vectors()
    cur = start_ms
    for count, kind in segments:
        for _ in range(count):
            if kind == "phone":
                samples = [phone[0], phone[1]] * 20
            else:
                samples = [(0.0, 0.0, _G_MS2)] * 40
            for j, (x, y, z) in enumerate(samples):
                acc.add_acc(cur + j * 750, x, y, z)
            cur += 30_000
    acc.add_worn_interval(start_ms, cur)
    return acc.finalize()


# (a) stationary 8 h night ----------------------------------------------------


def test_stationary_8h_night_tst_and_validity():
    start = _utc_ms(2026, 12, 8, 22)
    epochs = _segments(start, [(960, {})])
    sleep = detect_sleep_by_wake_date(epochs, 0)
    assert set(sleep) == {"2026-12-09"}
    night = sleep["2026-12-09"]
    assert night["sleep_validity"] == "ok"
    assert night["sleep_tst_min"] == pytest.approx(480.0, abs=5.0)
    assert night["sleep_spt_min"] == pytest.approx(480.0, abs=5.0)
    assert night["sleep_efficiency"] == pytest.approx(100.0)
    body = compute_body_by_date(epochs, tz_offset_min=0)
    assert body["2026-12-09"]["sleep_tst_min"] == pytest.approx(480.0, abs=5.0)
    assert body["2026-12-08"]["sleep_validity"] == "none"


# (a2) DBA-RMS gate: phone-in-bed vs true stillness (body-v2) -------------------
# Threshold evidence (DBA_SLEEP_MAX_MG = 80): phone-in-bed fixture ENMO
# ~30 mg / DBA-RMS 400 mg (fails DBA only); still/pinned fixture ENMO 0 /
# DBA-RMS 0 (passes). 80 mg sits between the classes with wide margin.


def test_epoch_accumulator_dba_rms_phone_vs_still_and_gap():
    start = _utc_ms(2026, 12, 8, 22)
    epochs = _accumulator_epochs(start, [(1, "phone"), (3, "still")])
    phone, still = epochs[0], epochs[1]
    # Phone-in-bed: passes the ENMO leg (< 50 mg) but DBA-RMS 400 mg >> 80.
    assert phone.enmo_mean_mg == pytest.approx(30.0, abs=1.0)
    assert phone.enmo_mean_mg < 50.0
    assert phone.dba_rms_mg == pytest.approx(400.0, abs=1.0)
    assert phone.dba_rms_mg > DBA_SLEEP_MAX_MG
    # True stillness: both legs low.
    assert still.enmo_mean_mg == pytest.approx(0.0, abs=1.0)
    assert still.dba_rms_mg == pytest.approx(0.0, abs=1.0)
    assert still.dba_rms_mg < DBA_SLEEP_MAX_MG

    # No accel samples -> DBA (and ENMO) unknown, acc_count 0.
    gap_acc = EpochAccumulator(start)
    gap_acc.add_worn_interval(start, start + 30_000)
    (gap,) = gap_acc.finalize()
    assert gap.acc_count == 0
    assert gap.enmo_mean_mg is None
    assert gap.dba_rms_mg is None


def test_epoch_accumulator_wear_intervals_union_no_double_count():
    # Overlapping feeds of the same span (off-body hold + fusion-marker
    # interval for the same period) must union, not sum: wear_sec and
    # known_sec can never exceed the 30 s epoch.
    start = _utc_ms(2026, 12, 8, 22)
    acc = EpochAccumulator(start)
    # Existing processing pattern: known + worn for the same span, twice.
    for _ in range(2):
        acc.add_known_interval(start, start + 30_000)
        acc.add_worn_interval(start, start + 30_000)
    (epoch,) = acc.finalize()
    assert epoch.wear_sec == pytest.approx(30.0)
    assert epoch.wear_known_sec == pytest.approx(30.0)
    assert epoch.wear_fraction == pytest.approx(1.0)

    # Partial overlap: known full epoch, worn half fed twice -> 15 s worn.
    acc2 = EpochAccumulator(start)
    acc2.add_known_interval(start, start + 30_000)
    acc2.add_worn_interval(start, start + 15_000)
    acc2.add_worn_interval(start, start + 15_000)
    (epoch2,) = acc2.finalize()
    assert epoch2.wear_sec == pytest.approx(15.0)
    assert epoch2.wear_known_sec == pytest.approx(30.0)
    assert epoch2.wear_fraction == pytest.approx(0.5)

    # Authoritative (fusion-marker) spans override held readings: a held
    # worn epoch with an authoritative known-off first half is 15 s worn.
    acc3 = EpochAccumulator(start)
    acc3.add_worn_interval(start, start + 30_000)
    acc3.add_known_interval(start, start + 15_000, authoritative=True)
    (epoch3,) = acc3.finalize()
    assert epoch3.wear_sec == pytest.approx(15.0)
    assert epoch3.wear_known_sec == pytest.approx(30.0)
    assert epoch3.wear_fraction == pytest.approx(0.5)


def test_phone_in_bed_not_sleep_then_true_stillness_onset():
    # 90 min phone-in-bed (ENMO ~30 mg, DBA-RMS ~400 mg, stable arm angle)
    # must not score sleep; onset is the true-stillness start, TST ~4 h.
    start = _utc_ms(2026, 12, 8, 22)
    epochs = _accumulator_epochs(start, [(180, "phone"), (480, "still")])
    assert epochs[0].enmo_mean_mg == pytest.approx(30.0, abs=1.0)
    assert epochs[0].dba_rms_mg == pytest.approx(400.0, abs=1.0)
    assert epochs[-1].dba_rms_mg == pytest.approx(0.0, abs=1.0)
    night = detect_sleep_by_wake_date(epochs, 0)["2026-12-09"]
    assert night["sleep_validity"] == "ok"
    assert night["sleep_tst_min"] == pytest.approx(240.0, abs=5.0)
    assert str(night["sleep_onset_local"]).startswith("2026-12-08T23:30:00")
    assert str(night["sleep_wake_local"]).startswith("2026-12-09T03:30:00")


def test_pinned_arm_hour_scored_sleep():
    # Pinned arm (ENMO exactly 0, DBA-RMS 0) inside a night scores sleep.
    start = _utc_ms(2026, 12, 8, 22)
    epochs = _segments(
        start,
        [
            (240, {}),  # 22:00-00:00 still
            (120, {"enmo": 0.0, "dba_rms_mg": 0.0}),  # 00:00-01:00 pinned
            (240, {}),  # 01:00-03:00 still
        ],
    )
    night = detect_sleep_by_wake_date(epochs, 0)["2026-12-09"]
    assert night["sleep_validity"] == "ok"
    assert night["sleep_tst_min"] == pytest.approx(300.0, abs=5.0)
    assert str(night["sleep_onset_local"]).startswith("2026-12-08T22:00:00")


def test_missing_dba_epochs_not_sleep():
    # Sensitivity guard: DBA unknown (None) -> never a sleep candidate,
    # even with low ENMO and a valid wear signal.
    start = _utc_ms(2026, 12, 8, 22)
    epochs = _segments(start, [(960, {"dba_rms_mg": None})])
    night = detect_sleep_by_wake_date(epochs, 0)["2026-12-09"]
    assert night["sleep_tst_min"] is None
    assert night["sleep_validity"] == "none"
    assert night["sleep_reason"] == "no_sustained_inactivity"


def test_below_min_acc_epochs_not_sleep_but_still_activity():
    # SLEEP_MIN_ACC_SAMPLES_PER_EPOCH=30 (real median 750, p10 ~360): an
    # epoch below the floor is not a sleep candidate even when still.
    assert SLEEP_MIN_ACC_SAMPLES_PER_EPOCH == 30
    start = _utc_ms(2026, 12, 8, 22)
    epochs = _segments(
        start, [(240, {"acc_count": SLEEP_MIN_ACC_SAMPLES_PER_EPOCH - 1})]
    )
    night = detect_sleep_by_wake_date(epochs, 0)["2026-12-09"]
    assert night["sleep_tst_min"] is None
    assert night["sleep_validity"] == "none"

    # Below-min epochs are still computed for activity exactly as before:
    # active (ENMO 200 mg) walking epochs with acc_count=10 still count.
    day = _utc_ms(2026, 12, 8, 12)
    walking = _segments(day, [(40, {"enmo": 200.0, "steps": 50, "acc_count": 10})])
    entry = compute_body_by_date(walking, tz_offset_min=0)["2026-12-08"]
    assert entry["activity_min"] == 20
    assert entry["moderate_min"] == 20
    assert entry["body_steps"] == 2000


def test_min_acc_boundary_counts_and_below_min_holes_cut_coverage():
    start = _utc_ms(2026, 12, 8, 23)
    # Exactly at the floor counts as sleep candidate + coverage.
    at_floor = _segments(
        start, [(240, {"acc_count": SLEEP_MIN_ACC_SAMPLES_PER_EPOCH})]
    )
    night = detect_sleep_by_wake_date(at_floor, 0)["2026-12-09"]
    assert night["sleep_validity"] == "ok"
    assert night["sleep_tst_min"] == pytest.approx(120.0)
    assert night["sleep_acc_coverage"] == pytest.approx(1.0)

    # A 5 min (10 epoch) below-min hole inside stillness: not sleep (and
    # not rescored -- a sparse epoch is a coverage hole, not a turn), so
    # TST loses the hole and acc coverage is 230/240, not 240/240.
    holed = _segments(
        start,
        [
            (115, {}),
            (10, {"acc_count": SLEEP_MIN_ACC_SAMPLES_PER_EPOCH - 1}),
            (115, {}),
        ],
    )
    night = detect_sleep_by_wake_date(holed, 0)["2026-12-09"]
    assert night["sleep_tst_min"] == pytest.approx(115.0)
    assert night["sleep_spt_min"] == pytest.approx(120.0)
    assert night["sleep_acc_coverage"] == pytest.approx(230 / 240, abs=1e-4)


def test_fusion_marker_intervals_mapping():
    # Collector.kt codes: 2 wrist-off, 4 wrist-off-still (fusion pause);
    # 3 wrist-on, 5 resume-steps, 6 resume-PPG, 7 resume-motion. 1 is a
    # user tag and unknown codes carry no wear evidence: both ignored.
    base = _utc_ms(2026, 12, 8, 22)
    markers = [
        (base, 1.0),  # user tag: must not open an interval
        (base + 60_000, 4.0),  # fusion pause -> known OFF
        (base + 120_000, 2.0),  # repeated pause collapses into the same OFF
        (base + 3_600_000, 42.0),  # unknown: ignored, does not close OFF
        (base + 3_660_000, 5.0),  # steps-resume -> known ON
        (base + 7_200_000, 6.0),  # repeated resume collapses
        (base + 10_800_000, 7.0),
        (base + 14_400_000, 3.0),
    ]
    # All resume codes (5, 6, 7, 3) are the same ON state: they collapse
    # into one interval from the first resume to the supplied end.
    assert fusion_marker_intervals(markers, end_utc_ms=base + 18_000_000) == [
        (base + 60_000, base + 3_660_000, False),
        (base + 3_660_000, base + 18_000_000, True),
    ]
    # Unsorted input is sorted; with no closing end the trailing interval
    # is open-ended and therefore omitted (the caller caps/closes holds).
    shuffled = list(reversed(markers))
    assert fusion_marker_intervals(shuffled) == [
        (base + 60_000, base + 3_660_000, False),
    ]
    # Pause (codes 2/4) alone: OFF until end, never worn.
    assert fusion_marker_intervals(
        [(base, 2), (base + 60_000, 4)], end_utc_ms=base + 3_600_000
    ) == [(base, base + 3_600_000, False)]


def _mixture_accumulator(scale_target: float, *, mixture_g=(0.95, 1.05)):
    """Accumulator whose stationary epochs force ``scale_target``.

    Stationary epochs sit at magnitude g/scale_target (constant vector), so
    calibrate_scale's median is g/scale_target and scale == scale_target.
    One mixture epoch follows: half samples at mixture_g[0], half at
    mixture_g[1], magnitudes along +z.
    """
    start = _utc_ms(2026, 12, 8, 12)
    acc = EpochAccumulator(start)
    stationary_mag = _G_MS2 / scale_target
    cur = start
    for _ in range(5):
        for j in range(40):
            acc.add_acc(cur + j * 750, 0.0, 0.0, stationary_mag)
        cur += 30_000
    lo, hi = mixture_g
    for j in range(40):
        mag_g = lo if j % 2 == 0 else hi
        acc.add_acc(cur + j * 750, 0.0, 0.0, mag_g * _G_MS2)
    return acc, start, cur


def test_calibration_mixture_clipped_of_mean_lower_bias_than_reconstruction():
    # Synthetic mixture: half 0.95 g / half 1.05 g samples, known scale 1.05.
    # True per-sample calibrated ENMO: 1.05*0.95g -> 0 mg (clipped),
    # 1.05*1.05g -> 102.5 mg; mean = 51.25 mg.
    # Current reconstruction (pre-fix): scale*(mean clipped ENMO + 1000)-1000
    #   = 1.05*(25+1000)-1000 = 76.25 mg  (bias +25 mg).
    # Clipped-of-mean: enmo_mg(mean_mag=1.0 g, 1.05) = 50 mg (bias -1.25 mg).
    acc, _start, mixture_start = _mixture_accumulator(1.05)
    epochs = acc.finalize()
    assert acc.scale == pytest.approx(1.05)
    mixture = epochs[-1]
    assert mixture.start_utc_ms == mixture_start
    true_calibrated_mean = 51.25
    old_reconstruction = 1.05 * (25.0 + 1000.0) - 1000.0
    clipped_of_mean = 50.0
    assert abs(clipped_of_mean - true_calibrated_mean) < abs(
        old_reconstruction - true_calibrated_mean
    )
    assert mixture.enmo_mean_mg == pytest.approx(clipped_of_mean, abs=0.01)
    # acc_stats_between (5 s buckets) uses the same scale!=1 estimator:
    # the mixture spans 30 s, pooled mean magnitude is 1.0 g.
    _rms, enmo_between = acc.acc_stats_between(
        mixture_start, mixture_start + 30_000
    )
    assert enmo_between == pytest.approx(clipped_of_mean, abs=0.01)


def test_calibration_scale_one_path_unchanged_exactly():
    # scale == 1.0: per-sample clipped mean is kept exactly (25 mg for the
    # half 0.95 g / half 1.05 g mixture), NOT clipped-of-mean (0 mg).
    # A floating-point median magnitude is never exactly 1 g, so force the
    # calibrated scale to exactly 1.0 to isolate the scale==1 branch.
    from app.modules.wearables.body import _calibrated_enmo_mean

    assert _calibrated_enmo_mean(_G_MS2, 25.0, 1.0) == 25.0
    assert _calibrated_enmo_mean(_G_MS2, 25.0, 1.05) == pytest.approx(50.0)
    acc, _start, _mixture_start = _mixture_accumulator(1.0)
    acc.calibrate_scale = lambda: 1.0  # instance override; see above
    epochs = acc.finalize()
    assert acc.scale == 1.0
    assert epochs[-1].enmo_mean_mg == pytest.approx(25.0, abs=0.01)
    _rms, enmo_between = acc.acc_stats_between(
        epochs[-1].start_utc_ms, epochs[-1].start_utc_ms + 30_000
    )
    assert enmo_between == pytest.approx(25.0, abs=0.01)


def test_calibration_scale_0992_night_shift_below_2mg_and_sleep_unchanged():
    # Night-session fixture reasoning for scale 0.992: still epochs whose
    # magnitudes alternate 0.999 g / 1.017 g (mean 1.008 g, the stationary
    # median implying scale g/1.008g ~= 0.992). Old reconstruction gives
    # ~0.5 mg vs clipped-of-mean ~0 mg: shift < 2 mg, far below the 50 mg
    # sleep ENMO gate, so onset/wake/TST are unchanged.
    start = _utc_ms(2026, 12, 8, 23)
    acc = EpochAccumulator(start)
    cur = start
    for _ in range(240):  # 2 h of still night epochs
        for j in range(40):
            mag_g = 0.999 if j % 2 == 0 else 1.017
            acc.add_acc(cur + j * 750, 0.0, 0.0, mag_g * _G_MS2)
        cur += 30_000
    acc.add_worn_interval(start, cur)
    epochs = acc.finalize()
    assert acc.scale == pytest.approx(9.80665 / (1.008 * 9.80665), abs=1e-6)
    # Old estimator on this mixture: raw clipped mean = (0 + 17)/2 = 8.5 mg.
    old_estimate = max(0.0, acc.scale * (8.5 + 1000.0) - 1000.0)
    new_estimate = epochs[0].enmo_mean_mg
    assert new_estimate is not None
    assert abs(new_estimate - old_estimate) < 2.0
    assert new_estimate < 50.0
    night = detect_sleep_by_wake_date(epochs, 0)["2026-12-09"]
    assert night["sleep_validity"] == "ok"
    assert night["sleep_tst_min"] == pytest.approx(120.0)
    assert str(night["sleep_onset_local"]).startswith("2026-12-08T23:00:00")
    assert str(night["sleep_wake_local"]).startswith("2026-12-09T01:00:00")


# (b) fragmented night --------------------------------------------------------


def test_fragmented_night_waso_awakenings_and_rescore():
    start = _utc_ms(2026, 12, 8, 22)
    awake = {"enmo": 300.0}
    epochs = _segments(
        start,
        [
            (300, {}),
            (12, awake),  # 6 min awakening (> 5 min rescore limit: stays wake)
            (200, {}),
            (12, awake),  # 6 min awakening
            (200, {}),
            (1, awake),  # isolated 30 s wake -> rescored to sleep
            (100, {}),
            (12, awake),  # 6 min awakening
            (123, {}),
        ],
    )
    assert len(epochs) == 960
    night = detect_sleep_by_wake_date(epochs, 0)["2026-12-09"]
    assert night["sleep_validity"] == "ok"
    # 3 awakenings of 6 min each (18 min WASO); the isolated 30 s wake
    # is rescored to sleep. TST = 480 - 18 = 462.
    assert night["awakenings"] == 3
    assert night["waso_min"] == pytest.approx(18.0)
    assert night["sleep_tst_min"] == pytest.approx(462.0)
    assert night["sleep_spt_min"] == pytest.approx(480.0)


def test_sedentary_longest_bout_split_across_midnight():
    # A sedentary run crossing local midnight credits each date with its
    # own segment length as longest bout (not the whole run to the
    # start date only). Use awake stillness (dba_rms_mg=100.0 > 80) so
    # the run is sedentary rather than scored as core-window sleep.
    start = _utc_ms(2026, 12, 8, 23, 30)
    epochs = _segments(start, [(120, {"dba_rms_mg": 100.0})])  # 23:30 -> 00:30
    body = compute_body_by_date(epochs, tz_offset_min=0)
    assert body["2026-12-08"]["sedentary_longest_bout_min"] == 30
    assert body["2026-12-09"]["sedentary_longest_bout_min"] == 30
    assert body["2026-12-09"]["sedentary_bout_min"] == 30


def test_rescore_skips_gap_with_steps_but_rescores_quiet_gap():
    # Body-v3 rescoring: a <=5 min wake gap flanked by >=5 min sleep runs
    # is rescored to sleep (turn smear), unless the gap contains step
    # increments -- genuine wake movement stays wake.
    start = _utc_ms(2026, 12, 8, 22)
    epochs = _segments(
        start,
        [
            (100, {}),
            (8, {"enmo": 300.0}),  # 4 min quiet gap -> rescored
            (200, {}),
            (8, {"enmo": 300.0, "steps": 2}),  # 4 min gap with steps -> wake
            (200, {}),
        ],
    )
    night = detect_sleep_by_wake_date(epochs, 0)["2026-12-09"]
    assert night["sleep_validity"] == "ok"
    # Still epochs 500 (250 min) + rescored quiet gap 8 epochs (4 min).
    assert night["sleep_tst_min"] == pytest.approx(254.0)
    assert night["waso_min"] == pytest.approx(4.0)
    assert night["awakenings"] == 1


def test_tst_below_30min_never_ok():
    # A 20 min core-window still bout keeps its metrics but validity is
    # 'partial' (reason 'tst_below_30min'), never 'ok'.
    start = _utc_ms(2026, 12, 8, 23)
    epochs = _segments(start, [(40, {})])  # 23:00-23:20 worn stillness
    night = detect_sleep_by_wake_date(epochs, 0)["2026-12-09"]
    assert night["sleep_validity"] == "partial"
    assert night["sleep_reason"] == "tst_below_30min"
    assert night["sleep_tst_min"] == pytest.approx(20.0)


# (c) off-wrist night is never sleep ------------------------------------------


def test_offwrist_still_night_is_invalid_never_sleep():
    start = _utc_ms(2026, 12, 8, 22)
    epochs = _segments(start, [(960, {"wear_sec": 0.0})])
    night = detect_sleep_by_wake_date(epochs, 0)["2026-12-09"]
    assert night["sleep_validity"] == "invalid"
    assert night["sleep_tst_min"] is None
    assert night["sleep_spt_min"] is None
    body = compute_body_by_date(epochs, tz_offset_min=0)
    assert body["2026-12-09"]["sleep_tst_min"] is None
    assert body["2026-12-09"]["sleep_validity"] == "invalid"


# (e) walking fixture ----------------------------------------------------------


def test_walking_activity_steps_cadence_and_bouts():
    start = _utc_ms(2026, 12, 8, 12)
    epochs = _segments(start, [(40, {"enmo": 200.0, "steps": 50})])
    entry = compute_body_by_date(epochs, tz_offset_min=0)["2026-12-08"]
    assert entry["activity_min"] == 20
    assert entry["moderate_min"] == 20
    assert entry["sedentary_min"] == 0
    assert entry["light_min"] == 0
    assert entry["body_steps"] == 2000
    assert entry["cadence_steps_min"] == pytest.approx(100.0)
    assert entry["mvpa_bout_min"] == 20


def test_unworn_still_epochs_do_not_count_as_sedentary():
    # Wear gate: only epochs with wear_fraction >= 0.5 count toward activity
    # minutes/bouts. Still-but-unworn time (watch on the table) must not
    # inflate sedentary totals or extend a sedentary bout.
    start = _utc_ms(2026, 12, 8, 12)
    epochs = _segments(
        start,
        [
            (60, {}),  # 30 min worn stillness
            (60, {"wear_sec": 0.0}),  # 30 min still but unworn
            (60, {}),  # 30 min worn stillness
        ],
    )
    entry = compute_body_by_date(epochs, tz_offset_min=0)["2026-12-08"]
    assert entry["sedentary_min"] == 60  # worn stillness only, not 90
    assert entry["sedentary_bout_min"] == 60
    assert entry["sedentary_longest_bout_min"] == 30  # unworn gap breaks the run
    assert entry["light_min"] == 0
    assert entry["activity_min"] == 0


def test_unworn_active_epochs_count_no_activity_minutes():
    start = _utc_ms(2026, 12, 8, 12)
    epochs = _segments(start, [(40, {"enmo": 200.0, "wear_sec": 0.0})])
    entry = compute_body_by_date(epochs, tz_offset_min=0)["2026-12-08"]
    assert entry["activity_min"] == 0
    assert entry["moderate_min"] == 0
    assert entry["mvpa_bout_min"] == 0
    assert entry["sedentary_min"] == 0


def test_evening_stillness_outside_core_window_is_partial_not_ok():
    # Core-window guard: a worn-still cluster entirely outside 23:00-07:00
    # local (evening desk stillness) keeps its metrics but validity is
    # 'partial' with reason 'outside_core_window' -- never 'ok'. This is the
    # documented choice (metrics kept, flagged untrusted) so the candidate
    # remains inspectable without masquerading as a validated night.
    start = _utc_ms(2026, 12, 8, 19)
    epochs = _segments(start, [(180, {})])  # 19:00-20:30 worn stillness
    night = detect_sleep_by_wake_date(epochs, 0)["2026-12-09"]
    assert night["sleep_validity"] == "partial"
    assert night["sleep_reason"] == "outside_core_window"
    assert night["sleep_tst_min"] == pytest.approx(90.0)


def test_night_stillness_overlapping_core_window_is_ok():
    start = _utc_ms(2026, 12, 8, 23)
    epochs = _segments(start, [(240, {})])  # 23:00-01:00, inside core window
    night = detect_sleep_by_wake_date(epochs, 0)["2026-12-09"]
    assert night["sleep_validity"] == "ok"
    assert night["sleep_tst_min"] == pytest.approx(120.0)


def test_core_overlapping_cluster_preferred_over_longer_evening_cluster():
    # Both an evening-stillness cluster and a core-window cluster exist in
    # the same search window; the core-overlapping candidate wins even
    # though the evening cluster is longer.
    start = _utc_ms(2026, 12, 8, 19)
    epochs = _segments(
        start,
        [
            (300, {}),  # 19:00-21:30 evening stillness (longer)
            (180, {"enmo": 300.0}),  # 21:30-23:00 awake
            (240, {}),  # 23:00-01:00 core-window stillness
        ],
    )
    night = detect_sleep_by_wake_date(epochs, 0)["2026-12-09"]
    assert night["sleep_validity"] == "ok"
    assert night["sleep_tst_min"] == pytest.approx(120.0)
    assert str(night["sleep_onset_local"]).startswith("2026-12-08T23:00:00")


def test_resting_hr_excludes_high_enmo_passing_burst():
    # Desk-typing class: the burst passes cardiac gating tier='pass' (low
    # accel RMS) but its overlapping epochs are active (mean ENMO >= 110 mg),
    # so it must not feed the resting-HR estimate.
    gate = gate_cardiac_burst(
        hr_bpm=157.0,
        ibi_count=30,
        ibi_count_raw=30,
        ppg_sqi=0.9,
        fft_hr=157.0,
        autocorr_hr=157.0,
        acc_rms_g=0.02,
        acc_enmo_mg=180.0,
    )
    assert gate["quality_tier"] == "pass"
    burst = {"hr_bpm": gate["hr_bpm_gated"], "merge_json": gate, "start_utc_ms": 0}
    assert resting_hr_from_bursts([burst]) == (None, 0)
    clean = {
        "hr_bpm": 62.0,
        "merge_json": {"quality_tier": "pass", "acc_enmo_mg": 40.0},
        "start_utc_ms": 60_000,
    }
    hr, n = resting_hr_from_bursts([burst, clean])
    assert (hr, n) == (62.0, 1)


def test_resting_hr_excludes_low_enmo_artifact_with_elevated_rms():
    # Periodic motion oscillating around 1 g has low mean ENMO but high RMS
    # variance: ENMO alone cannot exclude it, so the tier='pass' requirement
    # does (RMS 0.08..0.20 g demotes the gate to 'low'). Residual limitation:
    # such motion with RMS <= 0.08 g would still pass both guards.
    gate = gate_cardiac_burst(
        hr_bpm=157.0,
        ibi_count=30,
        ibi_count_raw=30,
        ppg_sqi=0.9,
        fft_hr=157.0,
        autocorr_hr=157.0,
        acc_rms_g=0.15,
        acc_enmo_mg=20.0,
    )
    assert gate["quality_tier"] == "low"
    assert gate["acc_enmo_mg"] < 110.0
    burst = {"hr_bpm": gate["hr_bpm_gated"], "merge_json": gate, "start_utc_ms": 0}
    assert resting_hr_from_bursts([burst]) == (None, 0)


def test_resting_hr_epoch_enmo_fallback_excludes_active_burst():
    # Bursts without a recorded acc_enmo_mg are gated on the mean ENMO of
    # their overlapping epochs when epochs are supplied (compute_body path).
    start = _utc_ms(2026, 12, 8, 12)
    epochs = _segments(start, [(4, {"enmo": 200.0})])
    bursts = [
        {
            "hr_bpm": 60.0,
            "merge_json": {"quality_tier": "pass"},
            "start_utc_ms": start,
            "end_utc_ms": start + 120_000,
        }
    ]
    body = compute_body_by_date(epochs, tz_offset_min=0, bursts=bursts)
    assert body["2026-12-08"]["resting_hr_bpm"] is None
    assert body["2026-12-08"]["resting_hr_n"] == 0


def test_step_reboot_reset_is_clamped_and_flagged():
    acc = EpochAccumulator(0)
    start = _utc_ms(2026, 12, 8, 12)
    acc.add_acc(start, 0.0, 0.0, 9.80665)
    acc.add_step_increment(start, 40)
    acc.add_step_increment(start + 30_000, 25, reboot_reset=True)
    epochs = acc.finalize()
    assert [e.steps for e in epochs] == [40, 25]
    assert sum(e.reboot_resets for e in epochs) == 1


# (f) RMSSD gating + consensus estimators --------------------------------------


def test_rmssd_null_below_15_ibis():
    gate = gate_cardiac_burst(
        hr_bpm=70.0,
        hrv_rmssd_ms=50.0,
        hrv_sdnn_ms=40.0,
        ibi_count=10,
        ibi_count_raw=12,
        ppg_sqi=0.9,
        fft_hr=70.0,
        autocorr_hr=70.0,
    )
    assert gate["hrv_rmssd_ms_gated"] is None
    assert gate["hrv_sdnn_ms_gated"] is None
    assert "insufficient_ibi_lt_15" in gate["rmssd_reasons"]
    assert gate["quality_tier"] == "low"


def test_fft_and_autocorr_agree_on_clean_sine():
    fs = 100.0
    sig75 = [math.sin(2 * math.pi * 1.25 * i / fs) for i in range(2000)]
    assert fft_hr_bpm(sig75, fs) == pytest.approx(75.0, abs=2.0)
    assert autocorr_hr_bpm(sig75, fs) == pytest.approx(75.0, abs=2.0)


def test_legacy_burst_without_tier_defaults_to_pass_for_resting():
    hr, n = resting_hr_from_bursts(
        [{"hr_bpm": 70.0, "merge_json": {}, "start_utc_ms": 0}]
    )
    assert (hr, n) == (70.0, 1)


def test_low_tier_burst_gated_null_and_excluded_from_resting_and_pooling():
    # (a) FFT/autocorr disagreement demotes to 'low' (HR <= 120 here, so the
    # stationary gate does not fire): gated HR/HRV must be null, raw values
    # survive only in *_raw, and the burst feeds neither resting HR nor the
    # pooled daily HRV.
    gate = gate_cardiac_burst(
        hr_bpm=95.0,
        hrv_rmssd_ms=42.0,
        hrv_sdnn_ms=31.0,
        ibi_count=30,
        ibi_count_raw=30,
        ppg_sqi=0.9,
        fft_hr=68.0,
        autocorr_hr=97.0,
        acc_rms_g=0.05,
        acc_enmo_mg=20.0,
    )
    assert gate["quality_tier"] == "low"
    assert "fft_autocorr_disagreement_gt_5bpm" in gate["quality_reasons"]
    assert gate["hr_bpm_gated"] is None
    assert gate["hrv_rmssd_ms_gated"] is None
    assert gate["hrv_sdnn_ms_gated"] is None
    assert "burst_low_quality" in gate["rmssd_reasons"]

    metrics = [
        {
            "start_t_s": 0.0,
            "end_t_s": 20.0,
            "hr_bpm": 95.0,
            "hrv_rmssd_ms": 42.0,
            "hrv_sdnn_ms": 31.0,
            "ibi_count": 30,
            "ibi_count_raw": 30,
            "ppg_sqi": 0.9,
            "fs_hz": 100.0,
            "n_samples": 2000,
            "fft_hr_bpm": 68.0,
            "autocorr_hr_bpm": 97.0,
            "merge_json": merge_sums_from_ibis([632.0] * 30),
        }
    ]
    rows = _to_burst_rows("ws_low", metrics, 0)
    assert rows[0]["quality_tier"] == "low"
    assert rows[0]["hr_bpm"] is None
    assert rows[0]["hrv_rmssd_ms"] is None
    assert rows[0]["hrv_sdnn_ms"] is None
    merge = rows[0]["merge_json"]
    assert merge["hr_bpm_raw"] == 95.0
    assert merge["hrv_rmssd_ms_raw"] == 42.0
    assert merge["hrv_sdnn_ms_raw"] == 31.0
    assert merge["hr_bpm_gated"] is None
    assert merge["hrv_rmssd_ms_gated"] is None
    assert merge["hrv_sdnn_ms_gated"] is None
    assert resting_hr_from_bursts(rows) == (None, 0)

    # A pre-fix stored row (leaked gated/top-level values, tier 'low') must
    # still be excluded on recompute -- the tier, not the gated field, rules.
    old_row = {
        "hr_bpm": 95.0,
        "hrv_rmssd_ms": 42.0,
        "merge_json": {
            **gate,
            "hr_bpm_raw": 95.0,
            "hr_bpm_gated": 95.0,
            "hrv_rmssd_ms_gated": 42.0,
        },
        "start_utc_ms": 0,
    }
    assert resting_hr_from_bursts([old_row]) == (None, 0)

    pass_merge = {
        "sum_ibi": 23200.0,
        "sum_succ_diff2": 0.0,
        "succ_n": 28,
        "sum_ibi2": 18560000.0,
        "ibi_count": 29,
        "quality_tier": "pass",
        "hrv_rmssd_ms_gated": 0.0,
        "acc_rms_g": 0.02,
        "acc_enmo_mg": 20.0,
        "hr_bpm_raw": 75.0,
    }
    low_merge = {
        "sum_ibi": 18328.0,
        "sum_succ_diff2": 1120000.0,
        "succ_n": 28,
        "sum_ibi2": 11582720.0,
        "ibi_count": 29,
        "quality_tier": "low",
        "hrv_rmssd_ms_gated": 200.0,
        "acc_rms_g": 0.05,
        "acc_enmo_mg": 20.0,
        "hr_bpm_raw": 95.0,
    }
    assert pooled_hrv([pass_merge]) == (0.0, 0.0)
    assert pooled_hrv([pass_merge, low_merge]) == pooled_hrv([pass_merge])
    assert pooled_hrv([low_merge]) == (None, None)


def test_stationary_high_hr_burst_rejected_gated_null():
    # (b) 150 bpm with a perfectly still wrist: reject, gated null -- even
    # though FFT/autocorr agree and every other quality leg passes.
    gate = gate_cardiac_burst(
        hr_bpm=150.0,
        hrv_rmssd_ms=30.0,
        hrv_sdnn_ms=20.0,
        ibi_count=30,
        ibi_count_raw=30,
        ppg_sqi=0.9,
        fft_hr=150.0,
        autocorr_hr=150.0,
        acc_rms_g=0.005,
        acc_enmo_mg=5.0,
    )
    assert gate["quality_tier"] == "reject"
    assert "stationary_high_hr" in gate["quality_reasons"]
    assert gate["hr_bpm_gated"] is None
    assert gate["hrv_rmssd_ms_gated"] is None
    assert gate["hrv_sdnn_ms_gated"] is None
    assert "burst_rejected" in gate["rmssd_reasons"]

    # Boundaries: every leg of the predicate is strict, and missing accel
    # evidence never triggers the gate.
    def _tier(**overrides):
        kwargs = {
            "hr_bpm": 150.0,
            "hrv_rmssd_ms": 30.0,
            "hrv_sdnn_ms": 20.0,
            "ibi_count": 30,
            "ibi_count_raw": 30,
            "ppg_sqi": 0.9,
            "fft_hr": 150.0,
            "autocorr_hr": 150.0,
            "acc_rms_g": 0.005,
            "acc_enmo_mg": 5.0,
        }
        kwargs.update(overrides)
        return gate_cardiac_burst(**kwargs)

    assert _tier(hr_bpm=120.0, fft_hr=120.0, autocorr_hr=120.0)["quality_tier"] == "pass"
    assert _tier(acc_rms_g=0.01)["quality_tier"] == "pass"
    assert _tier(acc_enmo_mg=10.0)["quality_tier"] == "pass"
    assert _tier(acc_rms_g=None)["quality_tier"] == "pass"
    assert _tier(acc_enmo_mg=None)["quality_tier"] == "pass"
    assert _tier(hr_bpm=151.0, acc_rms_g=0.009, acc_enmo_mg=9.9)["quality_tier"] == "reject"


def test_desk_like_fixture_resting_null_clean_still_resting_75():
    # (c) Live desk case: FFT 68.4 vs autocorr 96.8 disagree AND the wrist
    # is perfectly still at a raw 149.91 bpm -- stationary reject wins over
    # the disagreement 'low', and no resting estimate can come from it.
    desk_gate = gate_cardiac_burst(
        hr_bpm=149.91,
        hrv_rmssd_ms=25.0,
        hrv_sdnn_ms=18.0,
        ibi_count=40,
        ibi_count_raw=40,
        ppg_sqi=0.8,
        fft_hr=68.4,
        autocorr_hr=96.8,
        acc_rms_g=0.0008,
        acc_enmo_mg=0.2,
    )
    assert desk_gate["quality_tier"] == "reject"
    assert "stationary_high_hr" in desk_gate["quality_reasons"]
    assert "fft_autocorr_disagreement_gt_5bpm" in desk_gate["quality_reasons"]
    assert desk_gate["hr_bpm_gated"] is None
    assert desk_gate["hrv_rmssd_ms_gated"] is None
    assert desk_gate["hrv_sdnn_ms_gated"] is None

    start = _utc_ms(2026, 12, 8, 12)
    desk_burst = {
        "hr_bpm": desk_gate["hr_bpm_gated"],
        "hrv_rmssd_ms": desk_gate["hrv_rmssd_ms_gated"],
        "merge_json": {**desk_gate, "hr_bpm_raw": 149.91},
        "start_utc_ms": start,
        "end_utc_ms": start + 20_000,
        "ppg_sqi": 0.8,
    }
    assert resting_hr_from_bursts([desk_burst]) == (None, 0)
    assert nightly_log_rmssd_from_bursts(
        [desk_burst, {**desk_burst, "start_utc_ms": start + 60_000},
         {**desk_burst, "start_utc_ms": start + 120_000}],
        start,
        start + 180_000,
    ) == (None, 0, None)

    epochs = _segments(start, [(4, {})])
    body = compute_body_by_date(epochs, tz_offset_min=0, bursts=[desk_burst])
    assert body["2026-12-08"]["resting_hr_bpm"] is None
    assert body["2026-12-08"]["resting_hr_n"] == 0

    # Clean still burst at 75 bpm: stillness alone never rejects a
    # plausible resting rate.
    clean_gate = gate_cardiac_burst(
        hr_bpm=75.0,
        hrv_rmssd_ms=35.0,
        hrv_sdnn_ms=25.0,
        ibi_count=30,
        ibi_count_raw=30,
        ppg_sqi=0.9,
        fft_hr=75.0,
        autocorr_hr=75.0,
        acc_rms_g=0.001,
        acc_enmo_mg=2.0,
    )
    assert clean_gate["quality_tier"] == "pass"
    assert clean_gate["hr_bpm_gated"] == 75.0
    assert clean_gate["hrv_rmssd_ms_gated"] == 35.0
    assert clean_gate["hrv_sdnn_ms_gated"] == 25.0
    clean_burst = {
        "hr_bpm": clean_gate["hr_bpm_gated"],
        "merge_json": clean_gate,
        "start_utc_ms": start + 300_000,
    }
    assert resting_hr_from_bursts([clean_burst]) == (75.0, 1)
    assert resting_hr_from_bursts([desk_burst, clean_burst]) == (75.0, 1)


def test_pass_tier_pooled_hrv_unchanged():
    # (d) Pass-tier bursts pool exactly as before (sums pooled, then rooted).
    merge_a = {
        "sum_ibi": 24000.0,
        "sum_succ_diff2": 1160000.0,
        "succ_n": 29,
        "sum_ibi2": 19500000.0,
        "ibi_count": 30,
        "quality_tier": "pass",
        "hrv_rmssd_ms_gated": 200.0,
        "acc_rms_g": 0.02,
        "acc_enmo_mg": 20.0,
        "hr_bpm_raw": 75.0,
    }
    merge_b = {
        "sum_ibi": 23200.0,
        "sum_succ_diff2": 0.0,
        "succ_n": 28,
        "sum_ibi2": 18560000.0,
        "ibi_count": 29,
        "quality_tier": "pass",
        "hrv_rmssd_ms_gated": 0.0,
        "acc_rms_g": 0.02,
        "acc_enmo_mg": 20.0,
        "hr_bpm_raw": 75.0,
    }
    rmssd, sdnn = pooled_hrv([merge_a, merge_b])
    assert rmssd == round(math.sqrt(1160000.0 / 57), 2)
    expected_var = (38060000.0 - 47200.0**2 / 59) / 58
    assert sdnn == round(math.sqrt(expected_var), 2)
    # And pooling is still not the naive mean of the per-burst RMSSDs.
    assert rmssd != round((200.0 + 0.0) / 2, 2)


# (g) wake-date / noon-to-noon attribution across midnight ----------------------


def test_sleep_attributed_to_wake_date_across_midnight_pure():
    # 23:00 local (+05:30) Dec 8 = 17:30 UTC, 8 h still -> wake date Dec 9.
    start = _utc_ms(2026, 12, 8, 17, 30)
    epochs = _segments(start, [(960, {})])
    sleep = detect_sleep_by_wake_date(epochs, 330)
    assert set(sleep) == {"2026-12-09"}
    night = sleep["2026-12-09"]
    assert night["sleep_validity"] == "ok"
    assert str(night["sleep_onset_local"]).startswith("2026-12-08T23:00:00")
    assert str(night["sleep_onset_local"]).endswith("+05:30")
    assert str(night["sleep_wake_local"]).startswith("2026-12-09T07:00:00")


# -- migration 0030 -------------------------------------------------------------


def test_migration_0030_daily_body_columns(db):
    version = db.execute(
        "SELECT COUNT(*) FROM schema_version WHERE version = 30"
    ).fetchone()[0]
    assert version == 1
    cols = {r[1] for r in db.execute("PRAGMA table_info(wearable_daily_rollups)")}
    assert {
        "sleep_tst_min",
        "sleep_spt_min",
        "sleep_efficiency",
        "waso_min",
        "awakenings",
        "sleep_onset_local",
        "sleep_wake_local",
        "sleep_midpoint_local",
        "sleep_validity",
        "activity_min",
        "sedentary_min",
        "light_min",
        "resting_hr_bpm",
        "resting_hr_n",
        "quality_tier",
        "algorithm_version",
        "body_json",
    } <= cols


# -- integration helpers (mirroring test_wearables_rollups) ----------------------


def _gzip_samples(samples):
    return gzip.compress(
        ("\n".join(json.dumps(s) for s in samples) + "\n").encode(), mtime=0
    )


def _sample(stream, t_s, x, anchor_ns, anchor_utc):
    return {
        "v": 1,
        "s": stream,
        "t": anchor_ns + int(t_s * 1e9),
        "u": anchor_utc + round(t_s * 1000),
        "a": 3,
        "x": x,
        "q": 0,
    }


def _make_session(db, tmp_path, session_id, *, anchor_utc, chunks, started_at):
    UserRepo(db).create("u1", user_id="u1")
    DeviceRepo(db).create("u1", "hash", device_id="dev1")
    anchor_ns = 5_000_000_000
    WearableSessionRepo(db).create(
        session_id=session_id,
        user_id="u1",
        device_id="dev1",
        device_pseudonym="pseudo",
        schema_version=1,
        app_version="1",
        firmware_fingerprint="fp",
        os_sdk=28,
        profile="eco_continuous",
        started_at=started_at,
        tz_offset_min=0,
        anchor_utc_ms=anchor_utc,
        anchor_elapsed_ns=anchor_ns,
        streams=[],
        manifest={},
    )
    store_root = tmp_path / "store"
    for stream, chunk_id, seq, payload, n in chunks:
        rel = f"{stream}/{chunk_id}.ndjson.gz"
        path = store_root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        WearableChunkRepo(db).add(
            session_id=session_id,
            chunk_id=chunk_id,
            user_id="u1",
            stream=stream,
            sequence=seq,
            sample_count=n,
            byte_size=len(payload),
            uncompressed_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
            first_elapsed_ns=None,
            last_elapsed_ns=None,
            first_utc_ms=None,
            last_utc_ms=None,
            rel_path=rel,
        )
    db.commit()
    return store_root, anchor_ns


def test_integrated_night_daily_sleep_wake_date(db, tmp_path):
    anchor_utc = _utc_ms(2026, 12, 8, 22)
    anchor_ns = 5_000_000_000
    # 1 Hz still accel: exactly 30 samples per 30 s epoch (the sleep floor).
    acc = [
        _sample("accelerometer", float(t), [0.0, 0.0, 9.80665], anchor_ns, anchor_utc)
        for t in range(28_800)
    ]
    offbody = [
        _sample("offbody_detect", float(t), [1.0], anchor_ns, anchor_utc)
        for t in range(0, 28_801, 60)
    ]
    chunks = [
        ("accelerometer", "a1", 0, _gzip_samples(acc), len(acc)),
        ("offbody_detect", "o1", 0, _gzip_samples(offbody), len(offbody)),
    ]
    store_root, _ = _make_session(
        db,
        tmp_path,
        "ws_body_night",
        anchor_utc=anchor_utc,
        chunks=chunks,
        started_at="2026-12-08T22:00:00+00:00",
    )
    summary = analyze_and_persist(
        db, WearablesStore(store_root), session_id="ws_body_night", user_id="u1"
    )
    # Additive body keys mirrored in the session summary.
    # body-v4: sleep excluded from sedentary, 2x octave check, stepping cadence,
    # unknown-wear gap sleep guard, fusion-marker worn_min, walking PPG MC.
    assert summary["body_algorithm_version"] == "body-v5"
    wake_entry = summary["body_by_date"]["2026-12-09"]
    assert wake_entry["sleep_validity"] == "ok"
    assert wake_entry["sleep_tst_min"] == pytest.approx(480.0, abs=5.0)
    assert (
        summary["body"]["sleep_by_wake_date"]["2026-12-09"]["sleep_validity"] == "ok"
    )

    daily9 = WearableDailyRollupRepo(db).get("u1", "2026-12-09", "UTC+00:00")
    assert daily9 is not None
    assert daily9["sleep_validity"] == "ok"
    assert daily9["sleep_tst_min"] == pytest.approx(480.0, abs=5.0)
    assert daily9["sleep_onset_local"].startswith("2026-12-08T22:00:00")
    assert daily9["sleep_wake_local"].startswith("2026-12-09T06:00:00")
    assert daily9["algorithm_version"] == "body-v5"
    # 00:00..06:00 falls inside the scored sleep window so it is not sedentary.
    assert daily9["sedentary_min"] == pytest.approx(0.0)

    daily8 = WearableDailyRollupRepo(db).get("u1", "2026-12-08", "UTC+00:00")
    assert daily8 is not None
    assert daily8["sleep_validity"] == "none"
    assert daily8["sleep_tst_min"] is None


def test_fusion_pause_marker_gap_is_known_off_not_worn_sleep(db, tmp_path):
    # Marker codes 4 (fusion pause) at +30m and 5 (steps resume) at +90m
    # inside a 2 h still night. Accel is present throughout this synthetic
    # fixture to isolate the wear mapping: the paused stretch must become
    # known-OFF (not worn-but-empty stillness), splitting the night.
    # Without marker feeding the same fixture scores the full 120 min.
    anchor_utc = _utc_ms(2026, 12, 8, 23)
    anchor_ns = 5_000_000_000
    acc = [
        _sample("accelerometer", float(t), [0.0, 0.0, 9.80665], anchor_ns, anchor_utc)
        for t in range(7_200)
    ]
    offbody = [
        _sample("offbody_detect", float(t), [1.0], anchor_ns, anchor_utc)
        for t in range(0, 7_201, 60)
    ]
    markers = [
        _sample("event_marker", 1_800.0, [1, 4.0], anchor_ns, anchor_utc),
        _sample("event_marker", 5_400.0, [2, 5.0], anchor_ns, anchor_utc),
        _sample("event_marker", 100.0, [3, 1.0], anchor_ns, anchor_utc),
    ]
    chunks = [
        ("accelerometer", "a1", 0, _gzip_samples(acc), len(acc)),
        ("offbody_detect", "o1", 0, _gzip_samples(offbody), len(offbody)),
        ("event_marker", "m1", 0, _gzip_samples(markers), len(markers)),
    ]
    store_root, _ = _make_session(
        db,
        tmp_path,
        "ws_fusion_pause",
        anchor_utc=anchor_utc,
        chunks=chunks,
        started_at="2026-12-08T23:00:00+00:00",
    )
    summary = analyze_and_persist(
        db, WearablesStore(store_root), session_id="ws_fusion_pause", user_id="u1"
    )
    night = summary["body_by_date"]["2026-12-09"]
    # Two 30 min still runs flank the known-off hour; the longest cluster
    # is one flank (30 min), not the full 2 h.
    assert night["sleep_tst_min"] == pytest.approx(30.0)
    assert str(night["sleep_onset_local"]).startswith("2026-12-08T23:00:00")
    assert str(night["sleep_wake_local"]).startswith("2026-12-08T23:30:00")


def test_offbody_hold_capped_at_30min_in_sleep_wear_fraction(db, tmp_path):
    # A single on-body sample at session start must not hold worn state
    # for the whole 2 h night: wear accrues only for the 30 min hold cap,
    # so sleep wear fraction is 1800/7200 = 0.25 (invalid), not 1.0.
    anchor_utc = _utc_ms(2026, 12, 8, 23)
    anchor_ns = 5_000_000_000
    acc = [
        _sample("accelerometer", float(t), [0.0, 0.0, 9.80665], anchor_ns, anchor_utc)
        for t in range(7_200)
    ]
    offbody = [_sample("offbody_detect", 0.0, [1.0], anchor_ns, anchor_utc)]
    chunks = [
        ("accelerometer", "a1", 0, _gzip_samples(acc), len(acc)),
        ("offbody_detect", "o1", 0, _gzip_samples(offbody), len(offbody)),
    ]
    store_root, _ = _make_session(
        db,
        tmp_path,
        "ws_offbody_cap",
        anchor_utc=anchor_utc,
        chunks=chunks,
        started_at="2026-12-08T23:00:00+00:00",
    )
    summary = analyze_and_persist(
        db, WearablesStore(store_root), session_id="ws_offbody_cap", user_id="u1"
    )
    night = summary["body_by_date"]["2026-12-09"]
    assert night["sleep_validity"] == "invalid"
    assert night["sleep_wear_fraction"] == pytest.approx(0.25)
    # Activity worn minutes carry the same capped hold.
    assert summary["worn_min"] == pytest.approx(30.0)


def _sine_ppg(anchor_ns, anchor_utc, *, n, t0, bpm):
    out = []
    for i in range(n):
        ts = t0 + i * 0.01
        val = 520_000.0 + 3500.0 * math.sin(2 * math.pi * (bpm / 60.0) * (ts - t0))
        out.append(_sample("ppg_raw", ts, [round(val, 2)], anchor_ns, anchor_utc))
    return out


def test_desk_motion_burst_rejected_clean_burst_passes(db, tmp_path):
    anchor_utc = _utc_ms(2026, 12, 8, 12)
    anchor_ns = 5_000_000_000
    clean = _sine_ppg(anchor_ns, anchor_utc, n=2400, t0=0.0, bpm=75.0)
    desk = _sine_ppg(anchor_ns, anchor_utc, n=2000, t0=100.0, bpm=157.0)
    acc = []
    for i in range(241):  # still acc during the clean burst (0..24 s)
        acc.append(
            _sample(
                "accelerometer", i * 0.1, [0.0, 0.0, 9.80665], anchor_ns, anchor_utc
            )
        )
    for i in range(201):  # periodic churn during the desk burst (100..120 s)
        ts = 100.0 + i * 0.1
        churn = 3.0 * math.sin(2 * math.pi * (157.0 / 60.0) * (ts - 100.0))
        acc.append(
            _sample(
                "accelerometer",
                ts,
                [churn, 0.0, 9.80665 + churn],
                anchor_ns,
                anchor_utc,
            )
        )
    offbody = [
        _sample("offbody_detect", 0.0, [1.0], anchor_ns, anchor_utc),
        _sample("offbody_detect", 120.0, [1.0], anchor_ns, anchor_utc),
    ]
    chunks = [
        ("ppg_raw", "p1", 0, _gzip_samples(clean + desk), len(clean) + len(desk)),
        ("accelerometer", "a1", 0, _gzip_samples(acc), len(acc)),
        ("offbody_detect", "o1", 0, _gzip_samples(offbody), len(offbody)),
    ]
    store_root, _ = _make_session(
        db,
        tmp_path,
        "ws_body_desk",
        anchor_utc=anchor_utc,
        chunks=chunks,
        started_at="2026-12-08T12:00:00+00:00",
    )
    desk_summary = analyze_and_persist(
        db, WearablesStore(store_root), session_id="ws_body_desk", user_id="u1"
    )
    bursts = WearableBurstRollupRepo(db).list_for_session("ws_body_desk", "u1")
    assert len(bursts) == 2
    clean_burst, desk_burst = bursts[0], bursts[1]

    assert clean_burst["merge_json"]["quality_tier"] == "pass"
    assert clean_burst["hr_bpm"] == pytest.approx(75.0, abs=3.0)

    # (d) desk-motion artifact: high accel RMS -> rejected, HR not trusted.
    assert desk_burst["merge_json"]["quality_tier"] == "reject"
    assert "accel_rms_high" in desk_burst["merge_json"]["quality_reasons"]
    assert desk_burst["merge_json"]["acc_rms_g"] > 0.20
    assert desk_burst["hr_bpm"] is None
    assert desk_burst["hrv_rmssd_ms"] is None
    # The raw false HR is preserved only as an untrusted artifact record.
    assert desk_burst["merge_json"]["hr_bpm_raw"] == pytest.approx(157.0, abs=5.0)
    # Session hr_bpm_est is gated: median of tier-pass bursts only (the
    # clean 75 bpm burst), never the rejected desk artifact.
    assert desk_summary["hr_bpm_est"] == pytest.approx(75.0, abs=3.0)
    # The ungated global PPG median (dominated by the desk burst's IBIs)
    # survives only in the clearly-named raw field.
    assert desk_summary["hr_bpm_est_ppg_raw"] == pytest.approx(157.0, abs=5.0)

    daily = WearableDailyRollupRepo(db).get("u1", "2026-12-08", "UTC+00:00")
    assert daily is not None
    assert daily["resting_hr_bpm"] == pytest.approx(75.0, abs=3.0)
    assert daily["resting_hr_n"] == 1
    assert daily["body"]["nightly_log_rmssd"] is None
    # Daily pooled HRV excludes the rejected desk burst's merge sums.
    assert daily["hrv_rmssd_ms"] == pytest.approx(
        clean_burst["hrv_rmssd_ms"], abs=0.011
    )


def test_stationary_sine_150_rejected_daily_resting_null_despite_hw_hr(db, tmp_path):
    # (b)/(c) end-to-end: a perfectly still wrist reading ~150 bpm (with the
    # watch's own hardware HR also fooled to ~157) is a stationary artifact:
    # tier-rejected with gated fields null, and daily resting stays null
    # even though session-level hw aggregates exist separately.
    anchor_utc = _utc_ms(2026, 12, 8, 12)
    anchor_ns = 5_000_000_000
    ppg = _sine_ppg(anchor_ns, anchor_utc, n=2000, t0=0.0, bpm=150.0)
    acc = [
        _sample("accelerometer", i * 0.1, [0.0, 0.0, 9.80665], anchor_ns, anchor_utc)
        for i in range(201)
    ]
    hw_hr = [
        _sample("heart_rate_bpm", float(t), [157.0], anchor_ns, anchor_utc)
        for t in range(21)
    ]
    offbody = [
        _sample("offbody_detect", 0.0, [1.0], anchor_ns, anchor_utc),
        _sample("offbody_detect", 20.0, [1.0], anchor_ns, anchor_utc),
    ]
    chunks = [
        ("ppg_raw", "p1", 0, _gzip_samples(ppg), len(ppg)),
        ("accelerometer", "a1", 0, _gzip_samples(acc), len(acc)),
        ("heart_rate_bpm", "h1", 0, _gzip_samples(hw_hr), len(hw_hr)),
        ("offbody_detect", "o1", 0, _gzip_samples(offbody), len(offbody)),
    ]
    store_root, _ = _make_session(
        db,
        tmp_path,
        "ws_stationary_150",
        anchor_utc=anchor_utc,
        chunks=chunks,
        started_at="2026-12-08T12:00:00+00:00",
    )
    summary = analyze_and_persist(
        db, WearablesStore(store_root), session_id="ws_stationary_150", user_id="u1"
    )
    # Session hr_bpm_est is gated: the sole burst is tier-reject, so there
    # is no tier-pass HR to report. The ungated PPG value survives only in
    # the clearly-named raw field; hardware aggregates are unchanged.
    assert summary["hr_bpm_est"] is None
    assert summary["hr_bpm_est_ppg_raw"] == pytest.approx(150.0, abs=5.0)
    assert summary["hw_hr_mean_bpm"] == pytest.approx(157.0, abs=0.01)
    assert summary["hw_hr_n"] == len(hw_hr)

    bursts = WearableBurstRollupRepo(db).list_for_session("ws_stationary_150", "u1")
    assert len(bursts) == 1
    burst = bursts[0]
    assert burst["merge_json"]["quality_tier"] == "reject"
    assert "stationary_high_hr" in burst["merge_json"]["quality_reasons"]
    assert burst["merge_json"]["acc_rms_g"] < 0.01
    assert burst["merge_json"]["acc_enmo_mg"] < 10.0
    assert burst["hr_bpm"] is None
    assert burst["hrv_rmssd_ms"] is None
    assert burst["hrv_sdnn_ms"] is None
    assert burst["merge_json"]["hr_bpm_gated"] is None
    assert burst["merge_json"]["hrv_rmssd_ms_gated"] is None
    assert burst["merge_json"]["hrv_sdnn_ms_gated"] is None
    assert burst["merge_json"]["hr_bpm_raw"] == pytest.approx(150.0, abs=5.0)

    daily = WearableDailyRollupRepo(db).get("u1", "2026-12-08", "UTC+00:00")
    assert daily is not None
    # No hw/session fallback for resting: null with n=0 despite hw HR ~157.
    assert daily["resting_hr_bpm"] is None
    assert daily["resting_hr_n"] == 0
    assert daily["hrv_rmssd_ms"] is None
    assert daily["body"]["nightly_log_rmssd"] is None
    assert daily["body"]["nightly_n"] == 0


def test_recompute_daily_ignores_stored_leaked_low_and_bogus_summary_hr(db, tmp_path):
    # Recompute over rows stored before pass-only gating: a 'low' burst with
    # leaked gated/top-level HR values, plus a session summary carrying
    # bogus resting/nightly/hr_bpm_est values. Daily resting, pooled HRV,
    # hr_median and nightly must derive from tier-pass burst rows only.
    anchor_utc = _utc_ms(2026, 12, 8, 12)
    store_root, _ = _make_session(
        db,
        tmp_path,
        "ws_old_leak",
        anchor_utc=anchor_utc,
        chunks=[],
        started_at="2026-12-08T12:00:00+00:00",
    )
    assert store_root is not None
    pass_merge = {
        **merge_sums_from_ibis([700.0, 900.0] * 15),
        "quality_tier": "pass",
        "quality_reasons": [],
        "hr_bpm_raw": 75.0,
        "hr_bpm_gated": 75.0,
        "hrv_rmssd_ms_raw": 200.0,
        "hrv_rmssd_ms_gated": 200.0,
        "hrv_sdnn_ms_raw": 100.0,
        "hrv_sdnn_ms_gated": 100.0,
        "acc_rms_g": 0.02,
        "acc_enmo_mg": 20.0,
    }
    low_merge = {
        **merge_sums_from_ibis([400.0] * 39),
        "quality_tier": "low",
        "quality_reasons": ["fft_autocorr_disagreement_gt_5bpm"],
        "hr_bpm_raw": 149.91,
        # Pre-fix leaked gated values stored on the row:
        "hr_bpm_gated": 149.91,
        "hrv_rmssd_ms_raw": 12.0,
        "hrv_rmssd_ms_gated": 12.0,
        "hrv_sdnn_ms_raw": 8.0,
        "hrv_sdnn_ms_gated": 8.0,
        "acc_rms_g": 0.0008,
        "acc_enmo_mg": 0.2,
    }

    def _row(start_ms, hr, rmssd, merge, ibis):
        return {
            "session_id": "ws_old_leak",
            "start_utc_ms": start_ms,
            "end_utc_ms": start_ms + 20_000,
            "hr_bpm": hr,
            "hrv_rmssd_ms": rmssd,
            "hrv_sdnn_ms": 100.0 if merge is pass_merge else 8.0,
            "ibi_count": ibis,
            "ibi_count_raw": ibis,
            "ppg_sqi": 0.9,
            "fs_hz": 100.0,
            "n_samples": 2000,
            "source": "ppg",
            "merge_json": merge,
            "pipeline_ver": "rollup-v1",
        }

    WearableBurstRollupRepo(db).upsert_many(
        [
            _row(anchor_utc, 75.0, 200.0, pass_merge, 30),
            _row(anchor_utc + 60_000, 149.91, 12.0, low_merge, 39),
        ],
        user_id="u1",
        device_id="dev1",
    )
    # Bogus precomputed session-summary HR values must never be consumed.
    summary = {
        "session_id": "ws_old_leak",
        "computed_at": "2026-12-08T12:05:00+00:00",
        "chunk_count": 0,
        "hr_bpm_est": 157.92,
        "body_by_date": {
            "2026-12-08": {
                "sleep_validity": "ok",
                "sleep_spt_min": 480.0,
                "sleep_onset_utc_ms": anchor_utc,
                "sleep_wake_utc_ms": anchor_utc + 120_000,
                "resting_hr_bpm": 157.92,
                "resting_hr_n": 38,
                "nightly_log_rmssd": 6.9,
                "nightly_rmssd_ms": 999.0,
                "nightly_n": 38,
            }
        },
    }
    assert WearableAnalyticsRepo(db).upsert(user_id="u1", analysis=summary)
    db.commit()

    daily = recompute_daily(
        db, user_id="u1", local_date="2026-12-08", tz_name="UTC+00:00"
    )
    assert daily is not None
    assert daily["resting_hr_bpm"] == pytest.approx(75.0)
    assert daily["resting_hr_n"] == 1
    # Pooled HRV is the pass burst alone (RMSSD 200), not diluted by the
    # stored low burst's sums.
    assert daily["hrv_rmssd_ms"] == pytest.approx(200.0, abs=0.011)
    assert daily["hr_median"] == pytest.approx(75.0)
    # Nightly recomputed from burst rows in the window: only the single
    # pass burst qualifies (< 3), so no nightly value -- not the bogus 999.
    assert daily["body"]["nightly_log_rmssd"] is None
    assert daily["body"]["nightly_rmssd_ms"] is None
    assert daily["body"]["nightly_n"] == 1


def test_body_by_date_sedentary_longest_zero_when_activity_present():
    # Session level: body data exists (moderate walking minutes) but no
    # sedentary run reaches 30 min -> measured 0, not null.
    start = _utc_ms(2026, 12, 8, 12)
    epochs = _segments(start, [(40, {"enmo": 200.0, "steps": 50})])
    entry = compute_body_by_date(epochs, tz_offset_min=0)["2026-12-08"]
    assert entry["sedentary_longest_bout_min"] == 0
    # Session level: a burst-only date has no activity data -> null.
    burst_only = compute_body_by_date(
        [], tz_offset_min=0, bursts=[{"start_utc_ms": _utc_ms(2026, 12, 8, 12)}]
    )
    assert burst_only["2026-12-08"]["sedentary_longest_bout_min"] is None


def test_recompute_daily_sedentary_longest_zero_vs_null(db, tmp_path):
    anchor_utc = _utc_ms(2026, 12, 8, 12)
    _make_session(
        db,
        tmp_path,
        "ws_sedentary_zero",
        anchor_utc=anchor_utc,
        chunks=[],
        started_at="2026-12-08T12:00:00+00:00",
    )
    # No body data for the date -> null.
    daily = recompute_daily(
        db, user_id="u1", local_date="2026-12-08", tz_name="UTC+00:00"
    )
    assert daily is not None
    assert daily["body"]["sedentary_longest_bout_min"] is None

    # Body data present but no bout >= 30 min (longest recorded as 0) -> 0.
    summary = {
        "session_id": "ws_sedentary_zero",
        "computed_at": "2026-12-08T12:05:00+00:00",
        "chunk_count": 0,
        "body_by_date": {
            "2026-12-08": {
                "activity_min": 20.0,
                "sedentary_min": 5.0,
                "sedentary_longest_bout_min": 0,
                "sleep_validity": "none",
            }
        },
    }
    assert WearableAnalyticsRepo(db).upsert(user_id="u1", analysis=summary)
    db.commit()
    daily = recompute_daily(
        db, user_id="u1", local_date="2026-12-08", tz_name="UTC+00:00"
    )
    assert daily is not None
    assert daily["body"]["sedentary_longest_bout_min"] == 0


# -- body-v4 regressions ------------------------------------------------------


def test_gate_2x_subharmonic_octave_check_post_walk_002024_and_guards():
    # Live regression (post-walk cooldown burst 00:20:24): stationary high-SQI
    # burst where autocorr locked onto the 2x subharmonic (50.6 bpm vs FFT 99.4,
    # raw HR 100.4, RMSSD 38.5 ms). Must resolve to 'pass' with informational
    # reason while leaving raw fft_hr_bpm / autocorr_hr_bpm untouched.
    gate = gate_cardiac_burst(
        hr_bpm=100.4,
        hrv_rmssd_ms=38.5,
        hrv_sdnn_ms=31.0,
        ibi_count=33,
        ibi_count_raw=34,
        ppg_sqi=0.820,
        fft_hr=99.4,
        autocorr_hr=50.6,
        acc_rms_g=0.007,
        acc_enmo_mg=2.0,
    )
    assert gate["quality_tier"] == "pass"
    assert "fft_autocorr_2x_octave_resolved" in gate["quality_reasons"]
    assert "fft_autocorr_disagreement_gt_5bpm" not in gate["quality_reasons"]
    assert gate["hr_bpm_gated"] == 100.4
    assert gate["hrv_rmssd_ms_gated"] == 38.5
    assert gate["fft_hr_bpm"] == 99.4
    assert gate["autocorr_hr_bpm"] == 50.6

    # Symmetric case (autocorr at hi, fft at lo) + agreeing hw_hr_bpm passes.
    sym = gate_cardiac_burst(
        hr_bpm=100.4,
        hrv_rmssd_ms=38.5,
        ibi_count=33,
        ibi_count_raw=34,
        ppg_sqi=0.82,
        fft_hr=50.6,
        autocorr_hr=99.4,
        acc_rms_g=0.007,
        hw_hr_bpm=99.0,
    )
    assert sym["quality_tier"] == "pass"
    assert "fft_autocorr_2x_octave_resolved" in sym["quality_reasons"]

    # Guards: any violated precondition keeps fft_autocorr_disagreement_gt_5bpm.
    def _bad(**overrides):
        kw = {
            "hr_bpm": 100.4,
            "hrv_rmssd_ms": 38.5,
            "ibi_count": 33,
            "ibi_count_raw": 34,
            "ppg_sqi": 0.82,
            "fft_hr": 99.4,
            "autocorr_hr": 50.6,
            "acc_rms_g": 0.007,
        }
        kw.update(overrides)
        return gate_cardiac_burst(**kw)

    for case in (
        {"acc_rms_g": 0.05},
        {"acc_rms_g": None},
        {"ppg_sqi": 0.69},
        {"ibi_count": 27, "ibi_count_raw": 30},  # cFrac == 0.10
        {"hr_bpm": 50.6},  # locked onto subharmonic instead of hi
        {"hw_hr_bpm": 80.0},  # diverges > 15 bpm from hr_bpm
    ):
        res = _bad(**case)
        assert res["quality_tier"] == "low", case
        assert "fft_autocorr_disagreement_gt_5bpm" in res["quality_reasons"], case
        assert "fft_autocorr_2x_octave_resolved" not in res["quality_reasons"], case


def test_cadence_steps_min_ignores_zero_step_sitting_minutes():
    # Live regression (daily rollup 2026-12-23): 14 zero-step sitting min +
    # 10 walking min totaling 1,039 steps (~104 spm). Must report ~104 spm,
    # never diluted to ~1.75 spm by zero-step minutes.
    start = _utc_ms(2026, 12, 23, 14, 0)
    per_min_steps = [100, 104, 105, 104, 106, 103, 104, 105, 104, 104]
    assert sum(per_min_steps) == 1039
    seg_specs: list[tuple[int, dict]] = [(28, {"dba_rms_mg": 100.0})]
    for s in per_min_steps:
        seg_specs.append((1, {"enmo": 200.0, "steps": s}))
        seg_specs.append((1, {"enmo": 200.0, "steps": 0}))
    # Better: split steps evenly across the two 30s epochs per walking minute.
    seg_specs = [(28, {"dba_rms_mg": 100.0})]
    for s in per_min_steps:
        first_half = s // 2
        second_half = s - first_half
        seg_specs.append((1, {"enmo": 200.0, "steps": first_half}))
        seg_specs.append((1, {"enmo": 200.0, "steps": second_half}))
    epochs = _segments(start, seg_specs)
    entry = compute_body_by_date(epochs, tz_offset_min=0)["2026-12-23"]
    assert entry["body_steps"] == 1039
    assert entry["cadence_steps_min"] == pytest.approx(104.0, abs=1.0)

    # Zero-step day reports None cadence; isolated 1-min walk keeps its rate.
    still_only = compute_body_by_date(
        _segments(start, [(20, {"dba_rms_mg": 100.0})]), tz_offset_min=0
    )["2026-12-23"]
    assert still_only["cadence_steps_min"] is None

    one_min_walk = compute_body_by_date(
        _segments(
            start,
            [
                (10, {"dba_rms_mg": 100.0}),
                (2, {"enmo": 200.0, "steps": 45}),
                (10, {"dba_rms_mg": 100.0}),
            ],
        ),
        tz_offset_min=0,
    )["2026-12-23"]
    assert one_min_walk["cadence_steps_min"] == pytest.approx(90.0)


def test_sleep_window_excluded_from_sedentary_minutes_and_bouts():
    # Pre-sleep 45 min awake sitting (22:00..22:45, dba=100) + 15 min light
    # activity (22:45..23:00) + 8 h core sleep (23:00..07:00) -> sleep epochs
    # never count toward sedentary_min, sedentary_bout_min, or longest bout.
    start = _utc_ms(2026, 12, 8, 22, 0)
    epochs = _segments(
        start,
        [
            (90, {"dba_rms_mg": 100.0}),  # 45 min awake sedentary
            (30, {"enmo": 70.0}),  # 15 min light activity
            (960, {}),  # 8 h sleep (23:00 -> 07:00)
        ],
    )
    body = compute_body_by_date(epochs, tz_offset_min=0)
    dec8 = body["2026-12-08"]
    dec9 = body["2026-12-09"]
    assert dec9["sleep_validity"] == "ok"
    assert dec9["sleep_tst_min"] == pytest.approx(480.0)
    assert dec8["sedentary_min"] == 45
    assert dec8["sedentary_bout_min"] == 45
    assert dec8["sedentary_longest_bout_min"] == 45
    assert dec9["sedentary_min"] == 0
    assert dec9["sedentary_bout_min"] == 0
    assert dec9["sedentary_longest_bout_min"] == 0

    # Partial sleep (wear_below_90pct, e.g. ~83% worn with <=15 min off gaps)
    # is also excluded from sedentary_min / bouts.
    partial_start = _utc_ms(2026, 12, 9, 23, 0)
    partial_epochs = _segments(
        partial_start,
        [
            (200, {}),  # 100 min worn stillness
            (20, {"wear_sec": 0.0}),  # 10 min known off (<= 15 min cluster gap)
            (100, {}),  # 50 min worn stillness
            (20, {"wear_sec": 0.0}),  # 10 min known off
            (100, {}),  # 50 min worn stillness
            (20, {"wear_sec": 0.0}),  # 10 min known off
            (100, {}),  # 50 min worn stillness
        ],
    )
    # 500/560 = 0.8929 < 0.90 -> partial, wear_below_90pct
    p_body = compute_body_by_date(partial_epochs, tz_offset_min=0)
    assert p_body["2026-12-10"]["sleep_validity"] == "partial"
    assert p_body["2026-12-10"]["sedentary_min"] == 0
    assert p_body["2026-12-10"]["sedentary_bout_min"] == 0
    assert p_body["2026-12-10"]["sedentary_longest_bout_min"] == 0


def test_unknown_wear_gap_flagged_only_when_session_has_wear_data():
    start = _utc_ms(2026, 12, 8, 23, 0)
    # Session has wear data + 45 min unknown-wear gap (wear_known_sec=0),
    # wear_known_fraction >= 0.50 -> partial with unknown_wear_gap_gt_30min.
    partial_gap = _segments(
        start,
        [
            (360, {}),  # 3 h known worn
            (90, {"wear_sec": 0.0, "known_sec": 0.0}),  # 45 min unknown gap
            (360, {}),  # 3 h known worn (720/810 = 88.9% known)
        ],
    )
    night_partial = detect_sleep_by_wake_date(partial_gap, 0)["2026-12-09"]
    assert night_partial["sleep_validity"] == "partial"
    assert "unknown_wear_gap_gt_30min" in night_partial["sleep_reason"]

    # Session has wear data elsewhere, but >50% of SPT is unknown wear -> invalid.
    mostly_unknown = _segments(
        start,
        [
            (120, {}),  # 1 h known worn
            (600, {"wear_sec": 0.0, "known_sec": 0.0}),  # 5 h unknown gap
        ],
    )
    night_invalid = detect_sleep_by_wake_date(mostly_unknown, 0)["2026-12-09"]
    assert night_invalid["sleep_validity"] == "invalid"
    assert "unknown_wear_gap_gt_30min" in night_invalid["sleep_reason"]
    assert night_invalid["sleep_tst_min"] is None

    # Accel-only session with NO wear sensor data at all -> legacy behavior
    # preserved (partial wear_unknown, NOT unknown_wear_gap_gt_30min or invalid).
    accel_only = _segments(
        start, [(480, {"wear_sec": 0.0, "known_sec": 0.0})]
    )
    night_legacy = detect_sleep_by_wake_date(accel_only, 0)["2026-12-09"]
    assert night_legacy["sleep_validity"] == "partial"
    assert night_legacy["sleep_reason"] == "wear_unknown"
    assert night_legacy["sleep_tst_min"] == pytest.approx(240.0)


# -- body-v5 marker taxonomy ---------------------------------------------------


def test_marker_labels_and_lifestyle_codes_isolated_from_fusion():
    assert ALGORITHM_VERSION == "body-v5"
    assert MARKER_LABELS[10.0] == "meal"
    assert MARKER_LABELS[11.0] == "caffeine"
    assert MARKER_LABELS[12.0] == "sleep_start"
    assert MARKER_LABELS[13.0] == "wake_up"
    assert MARKER_LABELS[14.0] == "walk_start"
    assert MARKER_LABELS[15.0] == "walk_end"
    assert MARKER_LABELS[16.0] == "stressed"
    assert MARKER_LABELS[17.0] == "headache"
    assert MARKER_LABELS[18.0] == "meds"
    assert MARKER_LABELS[19.0] == "voice_note"
    assert MARKER_LABELS[90.0] == "calib_tight_wrist"
    assert MARKER_LABELS[91.0] == "calib_loose_wrist"
    assert MARKER_LABELS[92.0] == "calib_desk_flat"
    assert MARKER_LABELS[93.0] == "calib_air"
    assert MARKER_LABELS[94.0] == "calib_stationary"
    assert marker_label(10.0) == "meal"
    assert marker_label(42.0) == "unknown_42"

    assert LIFESTYLE_MARKER_CODES.isdisjoint(FUSION_MARKER_PAUSE_CODES)
    assert LIFESTYLE_MARKER_CODES.isdisjoint(FUSION_MARKER_RESUME_CODES)
    assert CALIBRATION_MARKER_CODES.isdisjoint(FUSION_MARKER_PAUSE_CODES)
    assert CALIBRATION_MARKER_CODES.isdisjoint(FUSION_MARKER_RESUME_CODES)
    for code in MARKER_LABELS:
        if code >= 10.0:
            assert code not in FUSION_MARKER_PAUSE_CODES
            assert code not in FUSION_MARKER_RESUME_CODES

    base = _utc_ms(2026, 12, 8, 22)
    markers = [(base + 60_000, 4.0)]
    markers.extend((base + 120_000 + i * 1000, code) for i, code in enumerate(
        sorted(LIFESTYLE_MARKER_CODES)
    ))
    markers.extend((base + 180_000 + i * 1000, code) for i, code in enumerate(
        sorted(CALIBRATION_MARKER_CODES)
    ))
    markers.append((base + 3_600_000, 5.0))
    assert fusion_marker_intervals(markers, end_utc_ms=base + 7_200_000) == [
        (base + 60_000, base + 3_600_000, False),
        (base + 3_600_000, base + 7_200_000, True),
    ]


def test_lifestyle_tags_in_body_v5_counts_and_timestamps():
    base = _utc_ms(2026, 12, 8, 12)
    markers = [
        {"u_ms": base, "code": 10.0},
        {"u_ms": base + 60_000, "code": 19.0},
        {"u_ms": base + 120_000, "code": 10.0},
        {"u_ms": base + 180_000, "code": 4.0},  # fusion pause: not a tag
        {"u_ms": base + 240_000, "code": 42.0},  # unknown: not a tag
    ]
    body = compute_body_by_date([], tz_offset_min=0, markers=markers)
    entry = body["2026-12-08"]
    assert entry["tags"]["meal"]["count"] == 2
    assert entry["tags"]["meal"]["timestamps_utc_ms"] == [
        base,
        base + 120_000,
    ]
    assert entry["tags"]["voice_note"]["count"] == 1
    assert "wrist_off_still" not in entry["tags"]
    assert "unknown_42" not in entry["tags"]


# -- body-v5 solo HR / ambient light / pressure --------------------------------


def test_solo_hr_summary_and_ppg_crosscheck_helpers():
    base = _utc_ms(2026, 12, 8, 12)
    samples = [
        (base, 72.0),
        (base + 1000, 74.0),
        (base + 2000, 70.0),
        (base + 3000, 300.0),  # implausible: ignored
        (base + 4000, 10.0),  # implausible: ignored
        (base + 600_000, 90.0),
    ]
    summary = summarize_solo_hr(samples)
    assert summary["count"] == 4
    assert summary["median_bpm"] == pytest.approx(73.0)
    assert summary["min_bpm"] == 70.0
    assert summary["max_bpm"] == 90.0
    assert len(summary["bursts"]) == 2
    assert summary["bursts"][0]["count"] == 3
    assert summary["bursts"][0]["median_bpm"] == pytest.approx(72.0)
    assert summary["bursts"][1]["median_bpm"] == 90.0

    bursts = [
        {
            "start_utc_ms": base,
            "end_utc_ms": base + 20_000,
            "hr_bpm": 78.0,
            "quality_tier": "pass",
            "merge_json": {"quality_tier": "pass"},
        },
        {
            "start_utc_ms": base + 500_000,
            "end_utc_ms": base + 520_000,
            "hr_bpm": 85.0,
            "quality_tier": "low",
            "merge_json": {"quality_tier": "low"},
        },
        {
            "start_utc_ms": base + 800_000,
            "end_utc_ms": base + 820_000,
            "hr_bpm": 60.0,
            "quality_tier": "pass",
            "merge_json": {"quality_tier": "pass"},
        },
    ]
    # First solo burst pairs with nearest pass burst (78) => |72-78| = 6;
    # second (90 at +600s) pairs with nearest pass burst (60 at +800s,
    # 200s gap > 120s) => no pair; low-tier 85 never qualifies.
    assert ppg_vs_pah_hr_mae(summary["bursts"], bursts) == pytest.approx(6.0)

    nearby = {
        **bursts[0],
        "start_utc_ms": base + 690_000,
        "end_utc_ms": base + 710_000,
        "hr_bpm": 84.0,
    }
    assert ppg_vs_pah_hr_mae(summary["bursts"], [bursts[0], nearby]) == pytest.approx(
        6.0  # (|72-78| + |90-84|) / 2
    )
    assert ppg_vs_pah_hr_mae(summary["bursts"], []) is None


def test_ambient_light_forward_fill_dark_windows_and_sleep_evidence():
    base = _utc_ms(2026, 12, 8, 12)
    # On-change bright state holds until the next sample (1 h later): the
    # daylight duration is the real span, not capped at 60 s.
    samples = [
        (base, 1500.0),
        (base + 3_600_000, 2.0),
    ]
    # 15 min of dark samples (1/min) then bright -> one dark window.
    for i in range(1, 16):
        samples.append((base + 3_600_000 + i * 60_000, 2.0))
    samples.append((base + 4_500_001, 2000.0))
    light = analyze_light_samples(samples, tz_offset_min=0)
    assert light["sample_count"] == 18
    assert light["min"] == 2.0
    assert light["max"] == 2000.0
    assert light["daylight_min"] == pytest.approx(60.0)
    assert light["dark_fraction"] == pytest.approx(16 / 18, abs=1e-3)
    windows = detect_dark_windows(samples)
    assert len(windows) == 1
    assert windows[0]["start_utc_ms"] == base + 3_600_000
    assert windows[0]["end_utc_ms"] == base + 4_500_001
    assert windows[0]["duration_min"] == pytest.approx(15.0, abs=0.01)
    by_date = light["by_date"]["2026-12-08"]
    assert by_date["daylight_min"] == pytest.approx(60.0)
    assert len(by_date["dark_windows"]) == 1

    # Body-v5 lights-out sleep evidence (never overriding wear gates).
    night_start = _utc_ms(2026, 12, 8, 22)
    epochs = _segments(night_start, [(960, {})])  # 22:00 -> 06:00 still
    light_samples = [
        (_utc_ms(2026, 12, 8, 21), 1500.0),
        (_utc_ms(2026, 12, 8, 23), 0.0),
        (_utc_ms(2026, 12, 9, 6), 1500.0),
    ]
    body = compute_body_by_date(
        epochs,
        tz_offset_min=0,
        light_samples=light_samples,
        session_end_utc_ms=_utc_ms(2026, 12, 9, 6),
    )
    night = body["2026-12-09"]
    assert night["sleep_validity"] == "ok"
    assert night["light_confirmed_sleep"] is True
    assert night["lights_out_utc_ms"] == _utc_ms(2026, 12, 8, 23)
    assert night["lights_on_utc_ms"] == _utc_ms(2026, 12, 9, 6)
    # Bright at 21:00 holds until lights-out at 23:00 (2 h).
    assert body["2026-12-08"]["daylight_min"] == pytest.approx(120.0)
    # Overnight dark window 23:00..06:00 splits across both local dates.
    assert len(night["dark_windows"]) == 1
    assert night["dark_windows"][0]["start_utc_ms"] == _utc_ms(2026, 12, 9, 0)
    assert night["dark_windows"][0]["end_utc_ms"] == _utc_ms(2026, 12, 9, 6)
    assert night["dark_windows"][0]["duration_min"] == pytest.approx(360.0)
    pre_midnight = body["2026-12-08"]["dark_windows"]
    assert len(pre_midnight) == 1
    assert pre_midnight[0]["start_utc_ms"] == _utc_ms(2026, 12, 8, 23)
    assert pre_midnight[0]["end_utc_ms"] == _utc_ms(2026, 12, 9, 0)
    assert pre_midnight[0]["duration_min"] == pytest.approx(60.0)

    # Same dark night with an off-wrist still wrist: invalid stays invalid.
    off_epochs = _segments(night_start, [(960, {"wear_sec": 0.0})])
    off_night = detect_sleep_by_wake_date(
        off_epochs,
        0,
        light_samples=light_samples,
        session_end_utc_ms=_utc_ms(2026, 12, 9, 6),
    )["2026-12-09"]
    assert off_night["sleep_validity"] == "invalid"
    assert off_night["sleep_tst_min"] is None
    assert off_night["light_confirmed_sleep"] is None


def test_ambient_light_forward_fill_constant_daylight_and_session_end():
    day_start = _utc_ms(2026, 12, 8, 8)
    # One on-change bright sample held across a 10 h daytime span.
    samples = [
        (day_start, 1200.0),
        (day_start + 10 * 3_600_000, 2.0),
    ]
    light = analyze_light_samples(samples, tz_offset_min=0)
    assert light["daylight_min"] == pytest.approx(600.0)
    assert light["dark_windows"] == []

    # Final bright sample forward-fills to session_end_utc_ms (4 h).
    short = [(day_start, 1500.0)]
    ended = analyze_light_samples(
        short,
        tz_offset_min=0,
        session_end_utc_ms=day_start + 4 * 3_600_000,
    )
    assert ended["daylight_min"] == pytest.approx(240.0)
    # No next sample and no session end: duration is unknown, not invented.
    assert analyze_light_samples(short, tz_offset_min=0)["daylight_min"] == 0.0

    # Multi-day gap sanity cap keeps a bogus gap from becoming unbounded.
    capped = analyze_light_samples(
        [(day_start, 1500.0), (day_start + 72 * 3_600_000, 2.0)],
        tz_offset_min=0,
    )
    assert capped["daylight_min"] == pytest.approx(24 * 60.0)


def test_ambient_light_overnight_dark_window_split_across_midnight():
    dark_start = _utc_ms(2026, 12, 8, 22)
    dark_end = _utc_ms(2026, 12, 9, 6)
    samples = [(dark_start, 2.0), (dark_end, 2000.0)]
    windows = detect_dark_windows(
        samples, session_end_utc_ms=dark_end + 3_600_000
    )
    assert len(windows) == 1
    assert windows[0]["start_utc_ms"] == dark_start
    assert windows[0]["end_utc_ms"] == dark_end
    assert windows[0]["duration_min"] == pytest.approx(480.0)

    light = analyze_light_samples(
        samples,
        tz_offset_min=0,
        session_end_utc_ms=dark_end + 3_600_000,
    )
    dec8 = light["by_date"]["2026-12-08"]
    dec9 = light["by_date"]["2026-12-09"]
    assert len(dec8["dark_windows"]) == 1
    assert dec8["dark_windows"][0]["start_utc_ms"] == dark_start
    assert dec8["dark_windows"][0]["end_utc_ms"] == _utc_ms(2026, 12, 9)
    assert dec8["dark_windows"][0]["duration_min"] == pytest.approx(120.0)
    assert len(dec9["dark_windows"]) == 1
    assert dec9["dark_windows"][0]["start_utc_ms"] == _utc_ms(2026, 12, 9)
    assert dec9["dark_windows"][0]["end_utc_ms"] == dark_end
    assert dec9["dark_windows"][0]["duration_min"] == pytest.approx(360.0)
    assert dec8["daylight_min"] == pytest.approx(0.0)
    assert dec9["daylight_min"] == pytest.approx(60.0)


def test_ambient_light_does_not_bridge_known_off_wrist_gap():
    dark_start = _utc_ms(2026, 12, 8, 22)
    bright_at = _utc_ms(2026, 12, 9, 6)
    samples = [(dark_start, 2.0), (bright_at, 1500.0)]
    # Without wear info the on-change dark state spans 22:00..06:00 (8 h).
    raw = analyze_light_samples(samples, tz_offset_min=0)
    assert len(raw["dark_windows"]) == 1
    assert raw["dark_windows"][0]["duration_min"] == pytest.approx(480.0)

    # Known off-wrist epochs 22:02..05:58 leave only <10 min dark pieces, so
    # no sustained dark window is invented across the off-wrist gap.
    off_start = dark_start + 2 * 60_000
    off_end = bright_at - 2 * 60_000
    epochs = []
    cur = off_start
    while cur < off_end:
        epochs.append(_epoch(cur, wear_sec=0.0, known_sec=30.0))
        cur += 30_000
    body = compute_body_by_date(
        epochs,
        tz_offset_min=0,
        light_samples=samples,
        session_end_utc_ms=bright_at,
    )
    assert all(
        not (entry.get("dark_windows") or []) for entry in body.values()
    )


def test_pressure_hypsometric_weather_drift_floors_and_spike_rejection():
    # Slow weather drift (~1 hPa/h) must never count as floors/elevation.
    slow = [
        (i * 60_000.0, 1013.25 - i / 60.0) for i in range(181)
    ]
    slow_res = analyze_pressure_samples(slow)
    assert slow_res["floors_est"] == 0
    assert slow_res["elevation_gain_m"] == 0.0
    assert slow_res["elevation_loss_m"] == 0.0

    # Rapid -1.2 hPa / 40 s (~+10 m) -> ~3 floors at 3.0 m/floor.
    rapid = [(i * 1000.0, 1013.25) for i in range(5)]
    for i in range(1, 41):
        rapid.append(
            ((4 + i) * 1000.0, 1013.25 - 1.2 * i / 40.0)
        )
    rapid_res = analyze_pressure_samples(rapid)
    assert rapid_res["floors_est"] == 3
    assert rapid_res["elevation_gain_m"] == pytest.approx(10.0, abs=1.0)
    assert rapid_res["elevation_loss_m"] == 0.0
    assert rapid_res["pressure_hpa_median"] == pytest.approx(1012.7, abs=0.5)

    # Implausible pressure spike is ignored, not treated as a floor/window.
    spike = [
        (0.0, 1013.0),
        (1000.0, 5000.0),
        (2000.0, 1013.0),
        (3000.0, 10.0),
    ]
    spike_res = analyze_pressure_samples(spike)
    assert spike_res["pressure_hpa_median"] == pytest.approx(1013.0)
    assert spike_res["floors_est"] == 0
    assert spike_res["elevation_gain_m"] == 0.0
    only_bad = analyze_pressure_samples([(0.0, 5000.0), (1000.0, 10.0)])
    assert only_bad["pressure_hpa_median"] is None
    assert only_bad["floors_est"] is None

    # Daily body-v5 fields carry pressure/elevation/floors per date.
    date_ms = _utc_ms(2026, 12, 8, 12)
    points = [
        (date_ms + t_ms, p_hpa) for t_ms, p_hpa in rapid
    ]
    body = compute_body_by_date([], tz_offset_min=0, pressure_samples=points)
    day = body["2026-12-08"]
    assert day["floors_est"] == 3
    assert day["elevation_gain_m"] == pytest.approx(10.0, abs=1.0)
    assert day["elevation_loss_m"] == 0.0
    assert day["pressure_hpa_median"] == pytest.approx(1012.7, abs=0.5)


def _pressure_at_altitude(alt_m: float, p0: float = 1013.25) -> float:
    return p0 * (1.0 - alt_m / 44330.0) ** (1.0 / 0.190295)


def test_pressure_floor_hysteresis_resets_on_slow_descent():
    # Smooth pressure trace: partial ascent credit (2.89 m) followed by a run
    # of accepted slow descent steps (<1 m each) and then further ascent.
    # Partial floor credit must reset on the first accepted descent; leaking
    # it across the descent would fabricate a floor on the later ascent.
    alts = [
        3.0 * math.sin(2.0 * math.pi * i / 15.0)
        + 2.0 * math.sin(2.0 * math.pi * i / 30.0 + 2.0)
        for i in range(50)
    ]
    res = analyze_pressure_samples(
        [(i * 1000.0, _pressure_at_altitude(alt)) for i, alt in enumerate(alts)]
    )
    assert res["floors_est"] == 0
    assert res["elevation_gain_m"] > 4.0
    assert res["elevation_loss_m"] > 3.0


def test_pressure_floor_progress_clears_on_gap_reanchor():
    samples: list[tuple[float, float]] = []
    t_s = 0.0

    def _add(duration_s: int, alt0: float, alt1: float) -> None:
        nonlocal t_s
        for i in range(duration_s):
            frac = (i + 1) / duration_s
            alt = alt0 + (alt1 - alt0) * frac
            samples.append((t_s * 1000.0, _pressure_at_altitude(alt)))
            t_s += 1.0

    _add(10, 0.0, 0.0)
    _add(8, 0.0, 2.5)
    _add(10, 2.5, 2.5)
    t_s += 120.0  # > PRESSURE_MAX_LOOKBACK_S: re-anchor clears partial credit
    _add(10, 2.5, 2.5)
    _add(8, 2.5, 5.0)
    _add(20, 5.0, 5.0)
    res = analyze_pressure_samples(samples)
    assert res["floors_est"] == 0
    assert res["elevation_gain_m"] == pytest.approx(4.69, abs=0.5)
    assert res["elevation_loss_m"] == 0.0

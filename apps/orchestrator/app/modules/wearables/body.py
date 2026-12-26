"""Body analytics v5: ENMO epochs, HDCZA-style sleep/wake, activity, cardiac gating.

Pure functions over per-30s ``Epoch`` records built by ``EpochAccumulator``
during the streaming scan (see ``app.modules.wearables.processing``). Parameters are
the frozen research set for Task 6 -- do not re-tune here:

* ENMO (Euclidean norm minus 1g, clipped >= 0 mg); 5 s epochs are not kept,
  30 s epochs feed sleep and are paired into 60 s epochs for activity.
  Scale is auto-calibrated to 1 g from low-variance (stationary) epochs when
  the implied scale is within +/-10%, otherwise the raw scale is used. When
  scale != 1, calibrated ENMO is rebuilt as clipped-of-mean
  (``enmo_mg(mean magnitude, scale)`` from the retained magnitude sum), not
  by rescaling the already per-sample-clipped ENMO mean -- the latter is
  biased when samples straddle 1 g (see ``_calibrated_enmo_mean``). Scale
  == 1 keeps the per-sample clipped mean exactly.
* Wear also comes from fusion-gate ``event_marker`` codes (Collector.kt):
  pause codes 2/4 open known-OFF intervals and resume codes 3/5/6/7 open
  known-ON intervals (``fusion_marker_intervals``); code 1 (user tag) and
  unknown codes are ignored. Pause-bracketed gaps are known state from the
  on-watch state machine, so they are not subject to the offbody hold cap
  applied to sparse offbody readings in ``processing``.
* Per-epoch dynamic body acceleration, RMS form (``dba_rms_mg``): the RMS
  deviation of samples from their epoch mean accel vector,
  ``sqrt(mean(|a - epoch_mean|^2))`` in mg (``x1000/9.80665``, auto-scale
  applied), computed in ``finalize`` from per-axis sums and sums of squares
  -- samples are never retained. RMS deviation is >= the classic
  mean-|a-mean| DBA (Jensen), so the 80 mg RMS threshold below is stricter
  than an 80 mg mean-DBA threshold; synthetic fixtures separate the classes
  by an order of magnitude (phone-in-bed ~400 mg vs still/pinned ~0 mg).
* Sleep/wake, HDCZA-style (van Hees): a 30 s epoch is sustained inactivity
  when the rolling 5-min arm-angle range is < 5 degrees AND its mean ENMO is
  < 50 mg AND its DBA-RMS is < 80 mg (``DBA_SLEEP_MAX_MG``) AND it carries at
  least ``SLEEP_MIN_ACC_SAMPLES_PER_EPOCH`` (30) accelerometer samples -- a
  sparse epoch (real median 750, p10 ~360) is not sleep evidence and does
  not count toward sleep acc coverage, though it still feeds activity. The
  DBA gate rejects awake-in-bed epochs (phone use, turning) whose magnitude stays
  near 1 g (low ENMO, stable epoch-mean arm angle) while per-axis variance
  is high -- motion ENMO/arm-angle alone miss. All three conditions stay
  conjunctive: wake remains the end of the ENMO/arm-angle/DBA candidate
  segment, never a DBA-only threshold (DBA alone overruns wake into quiet
  morning stillness). An epoch with no DBA data (``dba_rms_mg is None``,
  i.e. no accel samples) is not sleep. The sleep-period-time (SPT) window
  is the longest inactivity
  cluster in the 18:00-14:00 local search window (clusters bridge wake gaps
  of <= 15 min so fragmented nights stay one period; shorter gaps are the
  WASO/awakenings inside it). Wake gaps of <= 10 epochs (<= 5 min, the
  arm-angle window width -- a single turn smears into at most this much
  flagged wake) flanked by >= 5 min of sleep runs on both sides are
  rescored to sleep, unless the gap contains step-counter increments
  (genuine wake movement). Onset is
  the first sleep epoch of the first >= 10 min sleep run. Hard wear gate:
  epochs known off-body (wear == 0) can never be sleep, the SPT breaks on
  off-body gaps > 15 min, and a night is 'invalid' when worn time is
  < 50% of the SPT window or an internal off-body gap exceeds 30 min (or
  when a session has wear data elsewhere and < 50% of the SPT window has
  known wear). A night is 'partial' when worn time is 50%-90% of the SPT
  window or an internal unknown-wear gap exceeds 30 min when the session
  has wear data elsewhere. Core-window
  guard: a core-overlapping (23:00-07:00 local) candidate cluster is
  preferred when one exists; a cluster lying entirely outside the core
  window (e.g. evening desk stillness before the watch was removed for the
  night) keeps its metrics but validity is 'partial' with reason
  'outside_core_window' -- the metrics stay inspectable, flagged untrusted,
  rather than masquerading as a validated night or being discarded. A
  scored period with TST < 30 min is likewise never 'ok' (validity
  'partial', reason 'tst_below_30min'): a brief still bout is not a
  validated night. No sleep staging is produced.
* Activity (Migueles dominant-wrist, 60 s ENMO): sedentary < 50 mg,
  light 50-110, moderate 110-440, vigorous >= 440. Wear gate: an epoch
  counts toward activity minutes/bouts only when its known wear fraction
  is >= 0.5 (``ACTIVITY_WEAR_MIN_FRACTION``; unknown wear -- the offbody
  stream never reported -- is retained, mirroring the sleep gate, since
  absent offbody data is not evidence of being off-body). Known-unworn
  epochs contribute nothing to the 60 s minute (ENMO, steps, cadence), so
  still-but-unworn time never inflates sedentary totals. Steps come from
  step-counter deltas (a decreasing counter is a reboot reset: the current
  reading is the increment and the reset is flagged); cadence is the
  3-min rolling median of steps/min. MVPA bouts are >= 10 active minutes
  allowing <= 2 min below threshold between active minutes; sedentary
  bouts are >= 30 min runs.
* Cardiac gating: see ``gate_cardiac_burst`` (accel-RMS gate rejecting the
  desk-motion ~157 bpm artifact class, FFT/autocorrelation consensus
  <= 5 bpm, hardware-HR divergence, RMSSD only with >= 15 IBIs, < 20%
  corrected/removed and HR 40..180; never LF/HF, no SDNN-as-5-min claim).
  Gated HR/HRV fields are reported only for ``pass``-tier bursts (raw values
  stay in the ``*_raw`` fields). A stationary high-HR artifact gate rejects
  HR > 120 bpm with a perfectly still wrist (see ``STATIONARY_HIGH_HR_BPM``).
  The daily resting-HR estimate additionally requires passing bursts to
  overlap low-activity epochs (mean ENMO < 110 mg over the burst span);
  see ``resting_hr_from_bursts``.

Sleep is attributed to the wake local date (noon-to-noon bucketing).
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

ALGORITHM_VERSION = "body-v5"

# Marker taxonomy shared with the watch (MarkerTaxonomy.kt). Fusion pause/resume
# codes stay isolated from lifestyle/calibration tags: 10+ never open/close a
# wear-state interval.
MARKER_LABELS: dict[float, str] = {
    1.0: "user_tag",
    2.0: "wrist_off",
    3.0: "wrist_on",
    4.0: "wrist_off_still",
    5.0: "wrist_on_steps",
    6.0: "wrist_on_ppg",
    7.0: "fusion_reserved",
    10.0: "meal",
    11.0: "caffeine",
    12.0: "sleep_start",
    13.0: "wake_up",
    14.0: "walk_start",
    15.0: "walk_end",
    16.0: "stressed",
    17.0: "headache",
    18.0: "meds",
    19.0: "voice_note",
    90.0: "calib_tight_wrist",
    91.0: "calib_loose_wrist",
    92.0: "calib_desk_flat",
    93.0: "calib_air",
    94.0: "calib_stationary",
}
LIFESTYLE_MARKER_CODES = frozenset(
    {10.0, 11.0, 12.0, 13.0, 14.0, 15.0, 16.0, 17.0, 18.0, 19.0}
)
CALIBRATION_MARKER_CODES = frozenset({90.0, 91.0, 92.0, 93.0, 94.0})
TAG_MARKER_CODES = LIFESTYLE_MARKER_CODES | CALIBRATION_MARKER_CODES

# Ambient-light analytics (body-v5). Ambient light is an on-change stream
# (no periodic heartbeat): each sample's state is forward-filled to the next
# sample / session end. LIGHT_MAX_INTERVAL_S is only a sanity bound against
# multi-day gaps; it must not truncate normal constant-daylight or overnight
# dark spans. Known off-wrist epochs are subtracted so state is never
# invented across an off-wrist gap.
LIGHT_DARK_LUX = 10.0
LIGHT_DAYLIGHT_LUX = 1000.0
LIGHT_MAX_INTERVAL_S = 24 * 3600.0
DARK_WINDOW_MIN_MIN = 10.0

# Barometer/floor analytics (body-v5).
PRESSURE_MIN_HPA = 300.0
PRESSURE_MAX_HPA = 1200.0
PRESSURE_SMOOTH_WINDOW_S = 15.0
PRESSURE_MAX_LOOKBACK_S = 60.0
FLOOR_HEIGHT_M = 3.0
ELEVATION_MIN_RATE_MPS = 0.15
ELEVATION_MIN_CLIMB_M = 2.0
HYPSOMETRIC_SCALE_M = 44330.0
HYPSOMETRIC_EXPONENT = 0.190295

# Solo heart_rate_bpm analytics (body-v5).
SOLO_HR_MIN_BPM = 35.0
SOLO_HR_MAX_BPM = 200.0
SOLO_HR_BURST_GAP_MS = 60_000.0
PPG_PAH_HR_MAX_GAP_MS = 120_000.0

_EPOCH30_MS = 30_000
_EPOCH60_MS = 60_000
_G_MS2 = 9.80665
_MG_PER_G = 1000.0

# Sleep (HDCZA-style, van Hees).
SLEEP_ENMO_MAX_MG = 50.0
# DBA-RMS gate (mg): RMS deviation from the epoch mean vector. Calibrated on
# synthetic fixtures -- phone-in-bed alternating-axis epochs score ~400 mg
# RMS at ENMO ~30 mg, true stillness/pinned-arm epochs score ~0 mg -- so
# 80 mg separates the classes with wide margin on both sides.
DBA_SLEEP_MAX_MG = 80.0
DBA_SLEEP_MAX = DBA_SLEEP_MAX_MG
SLEEP_ANGLE_RANGE_MAX_DEG = 5.0
SLEEP_WINDOW_MIN = 10  # rolling arm-angle window, epochs (5 min)
SLEEP_MIN_RUN_EPOCHS = 20  # >= 10 min run to anchor onset
# Rescoring (separate from onset anchoring): wake gaps <= 5 min (the
# arm-angle window width) flanked by >= 5 min sleep runs are rescored to
# sleep -- a single in-sleep turn smears into at most this much flagged
# wake. Gaps containing step increments are genuine wake and stay wake.
SLEEP_RESCORE_MAX_WAKE_EPOCHS = 10  # <= 5 min wake gap rescored to sleep
SLEEP_RESCORE_MIN_FLANK_EPOCHS = 10  # >= 5 min sleep runs on both sides
SLEEP_MIN_TST_FOR_OK_MIN = 30.0  # TST below this is never validity 'ok'
SLEEP_CLUSTER_MAX_GAP_EPOCHS = 30  # <= 15 min wake gap bridged inside one SPT
SLEEP_WEAR_MIN_FRACTION = 0.90
SLEEP_INTERNAL_OFF_GAP_MAX_MIN = 30.0
# Minimum accelerometer samples in a 30 s epoch for sleep candidacy and
# sleep acc coverage. Real epochs carry a median ~750 samples (p10 ~360),
# so 30 (1 s at 30 Hz) is a sparse-data floor, not a typicality cut:
# below-min epochs still feed activity exactly as before, but are never
# sleep candidates/coverage and are never rescored into sleep.
SLEEP_MIN_ACC_SAMPLES_PER_EPOCH = 30
# Fusion-gate event_marker codes (Collector.kt MARKER_*; second value of
# the marker vector): 2 = wrist off (optical fast-off pause), 4 = wrist
# off-still (fusion pause); 3 = wrist on, 5 = resume-by-steps,
# 6 = resume-by-PPG, 7 = resume-by-motion. Code 1 (user tag), lifestyle tags
# 10..19, calibration tags 90..94 and any unknown code carry no wear evidence
# and are ignored by ``fusion_marker_intervals``.
FUSION_MARKER_PAUSE_CODES = frozenset({2.0, 4.0})
FUSION_MARKER_RESUME_CODES = frozenset({3.0, 5.0, 6.0, 7.0})
AWAKE_MIN_EPOCHS_FOR_AWAKENING = 2  # wake >= 1 min after onset
# Core sleep window (local time-of-day seconds): [23:00, 07:00). A candidate
# cluster must overlap it to be scored 'ok'; see _score_window.
SLEEP_CORE_START_SEC = 23 * 3600
SLEEP_CORE_END_SEC = 7 * 3600

# Activity (Migueles wrist thresholds, 60 s ENMO mg).
# Wear gate for activity minutes/bouts: a 30 s epoch counts only when its
# known wear fraction is >= 0.5 (unknown wear is retained; see module docs).
ACTIVITY_WEAR_MIN_FRACTION = 0.5
ACTIVITY_SEDENTARY_MAX_MG = 50.0
ACTIVITY_LIGHT_MAX_MG = 110.0
ACTIVITY_MODERATE_MAX_MG = 440.0
MVPA_BOUT_MIN_ACTIVE = 10
MVPA_BOUT_MAX_INACTIVE_GAP_MIN = 2
SEDENTARY_BOUT_MIN = 30

# Cardiac gating.
ACC_RMS_LOW_G = 0.08
ACC_RMS_REJECT_G = 0.20
FFT_AUTOCORR_MAX_DIFF_BPM = 5.0
HW_HR_DIVERGENCE_BPM = 15.0
HW_HR_DIVERGENCE_REJECT_BPM = 30.0
PPG_SQI_REJECT = 0.30
PPG_SQI_LOW = 0.50
HR_MIN_BPM = 40.0
HR_MAX_BPM = 180.0
RMSSD_MIN_IBIS = 15
RMSSD_MAX_CORRECTED_FRACTION = 0.20  # strictly less than 20% required
# Resting HR: only passing bursts overlapping low-activity epochs (mean
# ENMO over the burst span strictly below the 110 mg light/moderate
# boundary) feed the daily estimate; see resting_hr_from_bursts.
RESTING_HR_MAX_ENMO_MG = 110.0
# Stationary high-HR artifact gate: sustained tachycardia with a perfectly
# still wrist is physiologically implausible as a genuine reading in this
# capture context and matches the observed ambient-light desk artifact
# class (stationary bursts reading > 140 bpm while acc_rms_g ~ 0.001 and
# ENMO ~ 0 mg). Reject (winning over 'low') when HR > 120 bpm AND the wrist
# is essentially motionless: acc_rms_g < 0.01 g (an order of magnitude below
# the 0.08 g 'low' RMS threshold -- no periodic motion to explain a high
# rate) AND mean ENMO < 10 mg (sedentary floor is 50 mg; < 10 mg is a
# desk-still wrist). All three conditions are required, and both accel
# stats must be known: genuine exertion moves the wrist, and
# missing accel evidence is not evidence of stillness. A clean resting
# burst (e.g. 75 bpm, still) is unaffected because HR <= 120 bpm.
STATIONARY_HIGH_HR_BPM = 120.0
STATIONARY_MAX_ACC_RMS_G = 0.01
STATIONARY_MAX_ENMO_MG = 10.0

__all__ = [
    "ALGORITHM_VERSION",
    "CALIBRATION_MARKER_CODES",
    "FUSION_MARKER_PAUSE_CODES",
    "FUSION_MARKER_RESUME_CODES",
    "LIFESTYLE_MARKER_CODES",
    "MARKER_LABELS",
    "SLEEP_MIN_ACC_SAMPLES_PER_EPOCH",
    "TAG_MARKER_CODES",
    "Epoch",
    "EpochAccumulator",
    "activity_by_date",
    "analyze_light_samples",
    "analyze_pressure_samples",
    "autocorr_hr_bpm",
    "compute_body_by_date",
    "detect_dark_windows",
    "detect_sleep_by_wake_date",
    "enmo_mg",
    "fft_hr_bpm",
    "fusion_marker_intervals",
    "gate_cardiac_burst",
    "marker_label",
    "nightly_log_rmssd_from_bursts",
    "ppg_vs_pah_hr_mae",
    "resting_hr_from_bursts",
    "summarize_solo_hr",
    "weighted_median",
]


def enmo_mg(magnitude_ms2: float, scale: float = 1.0) -> float:
    """ENMO (mg) of one accel magnitude in m/s^2: ``|a| - 1g`` clipped >= 0."""
    return max(0.0, magnitude_ms2 * scale * _MG_PER_G / _G_MS2 - _MG_PER_G)


def _calibrated_enmo_mean(
    mean_mag_ms2: float, clipped_enmo_mean_mg: float, scale: float
) -> float:
    """Calibrated mean ENMO from retained sums (``mag_sum`` + clipped sum).

    Scale == 1 keeps the per-sample clipped ENMO mean exactly. For
    scale != 1 the estimator is clipped-of-mean,
    ``enmo_mg(mean_mag, scale)``, rather than rescaling the already
    clipped mean (``scale*(clipped_mean+1000)-1000``): the rescaled form
    double-counts the 1 g offset removed by per-sample clipping. On the
    synthetic straddling mixture (half 0.95 g / half 1.05 g, scale 1.05)
    the true per-sample calibrated mean is 51.25 mg; rescaling gives
    76.25 mg (+25 mg bias) while clipped-of-mean gives 50 mg (-1.25 mg).
    When no sample clips, the two forms are algebraically identical.
    """
    if scale == 1.0:
        return clipped_enmo_mean_mg
    return enmo_mg(mean_mag_ms2, scale)


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for s, e in sorted(spans):
        if e <= s:
            continue
        if merged and s <= merged[-1][1]:
            if e > merged[-1][1]:
                merged[-1] = (merged[-1][0], e)
        else:
            merged.append((s, e))
    return merged


def _spans_seconds(spans: list[tuple[int, int]]) -> float:
    return sum(e - s for s, e in spans) / 1000.0


def _subtract_spans(
    spans: list[tuple[int, int]], cutters: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Pieces of ``spans`` not covered by merged ``cutters``."""
    out: list[tuple[int, int]] = []
    for s, e in spans:
        pieces = [(s, e)]
        for cs, ce in cutters:
            rest: list[tuple[int, int]] = []
            for ps, pe in pieces:
                if ce <= ps or cs >= pe:
                    rest.append((ps, pe))
                    continue
                if ps < cs:
                    rest.append((ps, cs))
                if ce < pe:
                    rest.append((ce, pe))
            pieces = rest
            if not pieces:
                break
        out.extend(pieces)
    return out


def _union_span_seconds(
    segments: list[tuple[int, int, bool, bool]], *, worn_only: bool
) -> float:
    """Seconds covered by (start_ms, end_ms, worn, authoritative) spans.

    Overlapping feeds of the same period count once. Authoritative
    spans (fusion-marker intervals: on-watch state-machine truth)
    override non-authoritative ones (held off-body readings) where
    they overlap: inside an authoritative span only authoritative
    worn segments count as worn.
    """
    all_spans = _merge_spans([(s, e) for s, e, _w, _a in segments])
    if not worn_only:
        return _spans_seconds(all_spans)
    auth_spans = _merge_spans(
        [(s, e) for s, e, _w, a in segments if a]
    )
    auth_worn = _merge_spans(
        [(s, e) for s, e, w, a in segments if a and w]
    )
    plain_worn = _merge_spans(
        [(s, e) for s, e, w, a in segments if w and not a]
    )
    plain_outside = _subtract_spans(plain_worn, auth_spans)
    return _spans_seconds(auth_worn) + _spans_seconds(plain_outside)


@dataclass
class Epoch:
    """One 30 s epoch of body features.

    ``enmo_mean_mg`` is ``None`` when the epoch has no accelerometer samples
    (a data gap, distinct from a worn-but-still epoch). ``dba_rms_mg`` is the
    RMS deviation of samples from the epoch mean accel vector (mg; ``None``
    exactly when there are no samples). ``mean_x/y/z`` is the
    mean accel vector (m/s^2) used for the arm-angle range. Wear is
    time-weighted from the offbody stream: ``wear_sec`` worn seconds inside
    ``wear_known_sec`` seconds of known on/off state (both 0 when the
    offbody stream never reported).
    """

    start_utc_ms: int
    enmo_mean_mg: float | None = None
    acc_count: int = 0
    mean_x: float | None = None
    mean_y: float | None = None
    mean_z: float | None = None
    steps: int = 0
    reboot_resets: int = 0
    wear_sec: float = 0.0
    wear_known_sec: float = 0.0
    hw_hr_mean_bpm: float | None = None
    hw_hr_n: int = 0
    acc_rms_g: float | None = None
    dba_rms_mg: float | None = None

    @property
    def wear_fraction(self) -> float | None:
        """Worn fraction of the *known* part of this epoch (None = unknown)."""
        if self.wear_known_sec <= 0:
            return None
        return min(1.0, max(0.0, self.wear_sec / self.wear_known_sec))


@dataclass
class _Record:
    start_utc_ms: int
    enmo_sum: float = 0.0
    acc_n: int = 0
    sx: float = 0.0
    sy: float = 0.0
    sz: float = 0.0
    sx2: float = 0.0
    sy2: float = 0.0
    sz2: float = 0.0
    mag_sum: float = 0.0
    mag_sumsq: float = 0.0
    steps: int = 0
    reboot_resets: int = 0
    # (seg_start_ms, seg_end_ms, worn, authoritative) spans clipped to
    # this epoch. Spans may overlap (off-body holds and fusion-marker
    # intervals describing the same period are both fed); finalize
    # unions them so wear_sec / known_sec never exceed the epoch
    # length, with authoritative (marker) spans overriding held
    # off-body readings where they overlap.
    wear_segments: list[tuple[int, int, bool, bool]] = field(default_factory=list)
    hw_sum: float = 0.0
    hw_n: int = 0


class EpochAccumulator:
    """Streaming accumulator for 30 s epochs plus 5 s accel buckets.

    Fed sample-by-sample during the scan pass (one record per 30 s epoch and
    one per 5 s bucket: O(hours) small, independent of sample count). The
    5 s buckets pool into per-burst accel RMS/ENMO for cardiac gating.
    """

    def __init__(self, anchor_utc_ms: int = 0) -> None:
        # anchor is informational (all fed times are already UTC ms).
        self.anchor_utc_ms = int(anchor_utc_ms)
        self._records: dict[int, _Record] = {}
        self._buckets5: dict[int, list[float]] = {}
        self.scale: float = 1.0

    def _record(self, epoch_start_ms: int) -> _Record:
        rec = self._records.get(epoch_start_ms)
        if rec is None:
            rec = _Record(start_utc_ms=epoch_start_ms)
            self._records[epoch_start_ms] = rec
        return rec

    @staticmethod
    def _epoch30(utc_ms: float) -> int:
        return (round(float(utc_ms)) // _EPOCH30_MS) * _EPOCH30_MS

    def add_acc(self, utc_ms: float, x: float, y: float, z: float) -> None:
        """Fold one accelerometer sample (m/s^2 vector) into its epochs."""
        mag = math.sqrt(x * x + y * y + z * z)
        if not math.isfinite(mag):
            return
        rec = self._record(self._epoch30(utc_ms))
        rec.enmo_sum += enmo_mg(mag)
        rec.acc_n += 1
        rec.sx += float(x)
        rec.sy += float(y)
        rec.sz += float(z)
        rec.sx2 += float(x) * float(x)
        rec.sy2 += float(y) * float(y)
        rec.sz2 += float(z) * float(z)
        rec.mag_sum += mag
        rec.mag_sumsq += mag * mag
        bucket = (round(float(utc_ms)) // 5_000) * 5_000
        b = self._buckets5.get(bucket)
        if b is None:
            self._buckets5[bucket] = [mag, mag * mag, 1.0, enmo_mg(mag)]
        else:
            b[0] += mag
            b[1] += mag * mag
            b[2] += 1.0
            b[3] += enmo_mg(mag)

    def add_step_increment(
        self, utc_ms: float, steps: int, *, reboot_reset: bool = False
    ) -> None:
        """Add a (already reboot-clamped) step delta to its 30 s epoch."""
        if steps <= 0 and not reboot_reset:
            return
        rec = self._record(self._epoch30(utc_ms))
        rec.steps += max(0, int(steps))
        if reboot_reset:
            rec.reboot_resets += 1

    def add_hw_hr(self, utc_ms: float, hr_bpm: float) -> None:
        """Fold one hardware HR sample into its 30 s epoch."""
        if not math.isfinite(hr_bpm) or hr_bpm <= 0:
            return
        rec = self._record(self._epoch30(utc_ms))
        rec.hw_sum += float(hr_bpm)
        rec.hw_n += 1

    def _add_interval(
        self,
        start_utc_ms: float,
        end_utc_ms: float,
        *,
        worn: bool,
        authoritative: bool = False,
    ) -> None:
        start = round(float(start_utc_ms))
        end = round(float(end_utc_ms))
        cur = start
        while cur < end:
            epoch_start = (cur // _EPOCH30_MS) * _EPOCH30_MS
            seg_end = min(end, epoch_start + _EPOCH30_MS)
            rec = self._record(epoch_start)
            rec.wear_segments.append((cur, seg_end, worn, authoritative))
            cur = seg_end

    def add_known_interval(
        self, start_utc_ms: float, end_utc_ms: float, *, authoritative: bool = False
    ) -> None:
        """Record offbody-state-known span ``[start, end]`` (state held).

        ``authoritative=True`` marks state-machine truth (fusion
        markers) that overrides held readings where spans overlap.
        """
        self._add_interval(
            start_utc_ms, end_utc_ms, worn=False, authoritative=authoritative
        )

    def add_worn_interval(
        self, start_utc_ms: float, end_utc_ms: float, *, authoritative: bool = False
    ) -> None:
        """Record a worn span (also known); split at 30 s epoch boundaries."""
        self._add_interval(
            start_utc_ms, end_utc_ms, worn=True, authoritative=authoritative
        )

    def calibrate_scale(self) -> float:
        """Auto-calibrate to 1 g from stationary epochs (within +/-10%).

        Stationary epochs are low-variance ones (within-epoch magnitude RMS
        deviation < 0.05 g); the median of their mean magnitudes should be
        1 g. Outside +/-10% (or no stationary epochs) the raw scale is kept.
        """
        candidates: list[float] = []
        for rec in self._records.values():
            if rec.acc_n < 3:
                continue
            mean_mag = rec.mag_sum / rec.acc_n
            if mean_mag <= 0:
                continue
            var = rec.mag_sumsq / rec.acc_n - mean_mag * mean_mag
            if math.sqrt(max(0.0, var)) < 0.05 * _G_MS2:
                candidates.append(mean_mag)
        if not candidates:
            return 1.0
        median_mag = statistics.median(candidates)
        if median_mag <= 0:
            return 1.0
        scale = _G_MS2 / median_mag
        return scale if 0.90 <= scale <= 1.10 else 1.0

    def finalize(self) -> list[Epoch]:
        """Snapshot calibrated 30 s epochs, sorted by start time."""
        self.scale = self.calibrate_scale()
        out: list[Epoch] = []
        for start in sorted(self._records):
            rec = self._records[start]
            enmo_mean: float | None = None
            mean_x = mean_y = mean_z = None
            acc_rms_g = None
            dba_rms_mg = None
            if rec.acc_n > 0:
                raw_mean = rec.enmo_sum / rec.acc_n
                enmo_mean = _calibrated_enmo_mean(
                    rec.mag_sum / rec.acc_n, raw_mean, self.scale
                )
                mean_x = rec.sx / rec.acc_n
                mean_y = rec.sy / rec.acc_n
                mean_z = rec.sz / rec.acc_n
                mean_mag = rec.mag_sum / rec.acc_n
                var = rec.mag_sumsq / rec.acc_n - mean_mag * mean_mag
                acc_rms_g = round(
                    math.sqrt(max(0.0, var)) * self.scale / _G_MS2, 4
                )
                # DBA-RMS: sqrt(mean |a - epoch_mean|^2) from per-axis sums
                # of squares (mean of squares minus squared mean, per axis,
                # summed over axes), converted m/s^2 -> mg, auto-scaled.
                mean_sq_dev = (
                    (rec.sx2 / rec.acc_n - mean_x * mean_x)
                    + (rec.sy2 / rec.acc_n - mean_y * mean_y)
                    + (rec.sz2 / rec.acc_n - mean_z * mean_z)
                )
                dba_rms_mg = round(
                    math.sqrt(max(0.0, mean_sq_dev))
                    * self.scale
                    * _MG_PER_G
                    / _G_MS2,
                    4,
                )
            out.append(
                Epoch(
                    start_utc_ms=start,
                    enmo_mean_mg=(
                        round(enmo_mean, 4) if enmo_mean is not None else None
                    ),
                    acc_count=rec.acc_n,
                    mean_x=mean_x,
                    mean_y=mean_y,
                    mean_z=mean_z,
                    steps=rec.steps,
                    reboot_resets=rec.reboot_resets,
                    wear_sec=round(
                        _union_span_seconds(rec.wear_segments, worn_only=True), 4
                    ),
                    wear_known_sec=round(
                        _union_span_seconds(rec.wear_segments, worn_only=False), 4
                    ),
                    hw_hr_mean_bpm=(
                        round(rec.hw_sum / rec.hw_n, 4) if rec.hw_n else None
                    ),
                    hw_hr_n=rec.hw_n,
                    acc_rms_g=acc_rms_g,
                    dba_rms_mg=dba_rms_mg,
                )
            )
        return out

    def acc_stats_between(
        self, start_utc_ms: float, end_utc_ms: float
    ) -> tuple[float | None, float | None]:
        """Pooled (accel RMS g, ENMO mg) over 5 s buckets overlapping a span."""
        start = round(float(start_utc_ms))
        end = round(float(end_utc_ms))
        if end <= start:
            end = start + 1
        first = (start // 5_000) * 5_000
        last = ((end - 1) // 5_000) * 5_000
        mag_sum = mag_sumsq = enmo_sum = n = 0.0
        bucket = first
        while bucket <= last:
            b = self._buckets5.get(bucket)
            if b is not None:
                mag_sum += b[0]
                mag_sumsq += b[1]
                n += b[2]
                enmo_sum += b[3]
            bucket += 5_000
        if n <= 0:
            return None, None
        mean_mag = mag_sum / n
        var = mag_sumsq / n - mean_mag * mean_mag
        rms_g = round(math.sqrt(max(0.0, var)) * self.scale / _G_MS2, 4)
        enmo_mean = _calibrated_enmo_mean(mean_mag, enmo_sum / n, self.scale)
        return rms_g, round(enmo_mean, 4)

    def hw_hr_between(self, start_utc_ms: float, end_utc_ms: float) -> float | None:
        """Mean hardware HR over 30 s epochs overlapping a span, if any."""
        start = round(float(start_utc_ms))
        end = round(float(end_utc_ms))
        total = 0.0
        n = 0
        for rec in self._records.values():
            if rec.hw_n == 0:
                continue
            if rec.start_utc_ms < end and rec.start_utc_ms + _EPOCH30_MS > start:
                total += rec.hw_sum
                n += rec.hw_n
        return round(total / n, 4) if n else None


def fusion_marker_intervals(
    markers: Any, end_utc_ms: float | None = None
) -> list[tuple[int, int, bool]]:
    """Map fusion-gate ``event_marker`` points to known-wear intervals.

    ``markers`` is an iterable of ``(utc_ms, code)`` pairs (any order;
    sorted here). Pause codes (2, 4) open a known-OFF interval and resume
    codes (3, 5, 6, 7) open a known-ON interval, each closing at the next
    wear-state marker; consecutive same-state markers collapse. Code 1
    (user tag in Collector.kt) and unknown codes are ambiguous as wear
    evidence and are ignored -- they neither open nor close an interval.
    The trailing interval closes at ``end_utc_ms`` when supplied (callers
    cap that hold; see ``processing``) and is omitted when it is not, so
    no unbounded hold is ever invented. Returns ``(start_ms, end_ms,
    worn)`` triples with ``end_ms > start_ms``.
    """
    points: list[tuple[int, bool]] = []
    for utc_ms, code in markers:
        try:
            code_f = float(code)
            t_ms = round(float(utc_ms))
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(code_f):
            continue
        if code_f in FUSION_MARKER_PAUSE_CODES:
            points.append((t_ms, False))
        elif code_f in FUSION_MARKER_RESUME_CODES:
            points.append((t_ms, True))
    points.sort(key=lambda point: point[0])
    collapsed: list[tuple[int, bool]] = []
    for t_ms, worn in points:
        if collapsed and collapsed[-1][1] == worn:
            continue
        collapsed.append((t_ms, worn))
    out: list[tuple[int, int, bool]] = []
    for idx, (t_ms, worn) in enumerate(collapsed):
        if idx + 1 < len(collapsed):
            end_ms = collapsed[idx + 1][0]
        elif end_utc_ms is not None:
            try:
                end_ms = round(float(end_utc_ms))
            except (TypeError, ValueError, OverflowError):
                continue
        else:
            continue
        if end_ms > t_ms:
            out.append((t_ms, end_ms, worn))
    return out


# ---------------------------------------------------------------------------
# Local-time helpers (fixed offsets, as stored on sessions)
# ---------------------------------------------------------------------------


def _local_dt(utc_ms: float, tz_offset_min: int) -> datetime:
    base = datetime.fromtimestamp(float(utc_ms) / 1000.0, tz=UTC) + timedelta(
        minutes=int(tz_offset_min)
    )
    return base.replace(tzinfo=None)


def _local_date_str(utc_ms: float, tz_offset_min: int) -> str:
    return _local_dt(utc_ms, tz_offset_min).date().isoformat()


def _offset_str(tz_offset_min: int) -> str:
    sign = "+" if tz_offset_min >= 0 else "-"
    total = abs(int(tz_offset_min))
    return f"{sign}{total // 60:02d}:{total % 60:02d}"


def _local_iso(utc_ms: float, tz_offset_min: int) -> str:
    return f"{_local_dt(utc_ms, tz_offset_min):%Y-%m-%dT%H:%M:%S}{_offset_str(tz_offset_min)}"


def _wall_local_ms(wall: datetime, tz_offset_min: int) -> int:
    """UTC ms of a naive local wall time at a fixed offset."""
    aware_utc = wall.replace(tzinfo=UTC)
    return int(aware_utc.timestamp() * 1000) - int(tz_offset_min) * 60_000


def _round(value: float | None, ndigits: int = 4) -> float | None:
    return None if value is None else round(float(value), ndigits)


# ---------------------------------------------------------------------------
# Marker taxonomy (body-v5)
# ---------------------------------------------------------------------------


def marker_label(code: Any) -> str:
    """Human-readable label for one event-marker code (unknown_<n> fallback)."""
    try:
        code_f = float(code)
    except (TypeError, ValueError):
        return "unknown"
    if not math.isfinite(code_f):
        return "unknown"
    if code_f in MARKER_LABELS:
        return MARKER_LABELS[code_f]
    return f"unknown_{int(code_f)}"


def _marker_point(entry: Any) -> tuple[float, float] | None:
    """Extract ``(utc_ms, code)`` from a marker dict or tuple."""
    if isinstance(entry, dict):
        raw_code = entry.get("code")
        raw_t = entry.get("utc_ms", entry.get("u_ms"))
        if raw_t is None:
            # Session-relative marker with a known session anchor only.
            anchor = entry.get("anchor_utc_ms")
            t_s = entry.get("t_s")
            if anchor is not None and t_s is not None:
                try:
                    raw_t = float(anchor) + float(t_s) * 1000.0
                except (TypeError, ValueError):
                    return None
        try:
            code = float(raw_code)
            t_ms = float(raw_t)
        except (TypeError, ValueError):
            return None
    elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
        try:
            t_ms = float(entry[0])
            code = float(entry[1])
        except (TypeError, ValueError):
            return None
    else:
        return None
    if not (math.isfinite(t_ms) and math.isfinite(code)):
        return None
    return t_ms, code


def lifestyle_tags_by_date(
    markers: list[Any] | None, tz_offset_min: int
) -> dict[str, dict[str, dict[str, Any]]]:
    """Daily lifestyle/calibration tag counts + timestamps from markers.

    Only codes in ``TAG_MARKER_CODES`` (10..19, 90..94) are collected; fusion
    wear-state codes and unknown codes are never treated as lifestyle tags.
    """
    out: dict[str, dict[str, dict[str, Any]]] = {}
    if not markers:
        return out
    for entry in markers:
        point = _marker_point(entry)
        if point is None:
            continue
        t_ms, code = point
        if code not in TAG_MARKER_CODES:
            continue
        date_str = _local_date_str(t_ms, tz_offset_min)
        label = MARKER_LABELS.get(code, marker_label(code))
        day_tags = out.setdefault(date_str, {})
        tag = day_tags.setdefault(
            label, {"count": 0, "timestamps_utc_ms": []}
        )
        tag["count"] = int(tag["count"]) + 1
        tag["timestamps_utc_ms"].append(round(t_ms))
    for day_tags in out.values():
        for tag in day_tags.values():
            tag["timestamps_utc_ms"].sort()
    return out


# ---------------------------------------------------------------------------
# Solo heart_rate_bpm summary & PPG cross-check (body-v5)
# ---------------------------------------------------------------------------


def _clean_solo_hr_samples(
    samples: list[tuple[float, float]] | None,
) -> list[tuple[float, float]]:
    clean: list[tuple[float, float]] = []
    for item in samples or []:
        try:
            t_ms = float(item[0])
            bpm = float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if (
            math.isfinite(t_ms)
            and math.isfinite(bpm)
            and SOLO_HR_MIN_BPM <= bpm <= SOLO_HR_MAX_BPM
        ):
            clean.append((t_ms, bpm))
    clean.sort(key=lambda pair: pair[0])
    return clean


def summarize_solo_hr(
    samples: list[tuple[float, float]] | None,
) -> dict[str, Any]:
    """Filter plausible solo HR (35..200 bpm) and summarize per burst."""
    clean = _clean_solo_hr_samples(samples)
    if not clean:
        return {
            "count": 0,
            "median_bpm": None,
            "min_bpm": None,
            "max_bpm": None,
            "bursts": [],
        }
    values = [bpm for _, bpm in clean]
    bursts: list[dict[str, Any]] = []
    cur = [clean[0]]
    for point in clean[1:]:
        if point[0] - cur[-1][0] > SOLO_HR_BURST_GAP_MS:
            bursts.append(_solo_hr_burst_summary(cur))
            cur = [point]
        else:
            cur.append(point)
    bursts.append(_solo_hr_burst_summary(cur))
    return {
        "count": len(values),
        "median_bpm": round(float(statistics.median(values)), 2),
        "min_bpm": round(min(values), 2),
        "max_bpm": round(max(values), 2),
        "bursts": bursts,
    }


def _solo_hr_burst_summary(
    points: list[tuple[float, float]],
) -> dict[str, Any]:
    vals = [bpm for _, bpm in points]
    return {
        "start_utc_ms": round(points[0][0]),
        "end_utc_ms": round(points[-1][0]),
        "count": len(vals),
        "median_bpm": round(float(statistics.median(vals)), 2),
        "min_bpm": round(min(vals), 2),
        "max_bpm": round(max(vals), 2),
    }


def _ppg_burst_span_hr(burst: dict) -> tuple[float, float, float] | None:
    if _burst_tier(burst) != "pass":
        return None
    hr = _burst_hr_value(burst)
    if hr is None or not math.isfinite(hr):
        return None
    try:
        start = float(burst.get("start_utc_ms"))
    except (TypeError, ValueError):
        return None
    end_raw = burst.get("end_utc_ms")
    try:
        end = float(end_raw) if end_raw is not None else start
    except (TypeError, ValueError):
        end = start
    end = max(end, start)
    return start, end, hr


def ppg_vs_pah_hr_mae(
    solo_bursts: list[dict[str, Any]],
    bursts: list[dict],
    *,
    max_gap_ms: float = PPG_PAH_HR_MAX_GAP_MS,
) -> float | None:
    """Mean abs error pairing solo-HR bursts with nearest pass-tier PPG HR."""
    ppg = [
        parsed
        for burst in bursts
        if (parsed := _ppg_burst_span_hr(burst)) is not None
    ]
    if not ppg or not solo_bursts:
        return None
    errors: list[float] = []
    for solo in solo_bursts:
        try:
            s_start = float(solo["start_utc_ms"])
            s_end = float(solo["end_utc_ms"])
            solo_med = float(solo["median_bpm"])
        except (KeyError, TypeError, ValueError):
            continue
        if s_end < s_start:
            s_start, s_end = s_end, s_start
        s_mid = (s_start + s_end) / 2.0
        best: tuple[float, float, float] | None = None
        best_key: tuple[float, float] | None = None
        for p_start, p_end, p_hr in ppg:
            if p_end < s_start:
                gap = s_start - p_end
            elif p_start > s_end:
                gap = p_start - s_end
            else:
                gap = 0.0
            if gap > max_gap_ms:
                continue
            p_mid = (p_start + p_end) / 2.0
            key = (gap, abs(s_mid - p_mid))
            if best_key is None or key < best_key:
                best_key = key
                best = (p_start, p_end, p_hr)
        if best is not None:
            errors.append(abs(solo_med - best[2]))
    if not errors:
        return None
    return round(sum(errors) / len(errors), 2)


# ---------------------------------------------------------------------------
# Ambient-light analytics (body-v5)
# ---------------------------------------------------------------------------


def _clean_light_samples(
    samples: list[tuple[float, float]] | None,
) -> list[tuple[float, float]]:
    clean: list[tuple[float, float]] = []
    for item in samples or []:
        try:
            t_ms = float(item[0])
            lux = float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if math.isfinite(t_ms) and math.isfinite(lux) and lux >= 0.0:
            clean.append((t_ms, lux))
    clean.sort(key=lambda pair: pair[0])
    deduped: list[tuple[float, float]] = []
    for point in clean:
        if deduped and deduped[-1][0] == point[0]:
            deduped[-1] = point
        else:
            deduped.append(point)
    return deduped


def _percentile_95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return ordered[min(idx, len(ordered) - 1)]


def _add_interval_seconds_by_date(
    out: dict[str, float],
    start_ms: float,
    end_ms: float,
    tz_offset_min: int,
) -> None:
    if end_ms <= start_ms:
        return
    offset_ms = int(tz_offset_min) * 60_000
    local_start = start_ms + offset_ms
    local_end = end_ms + offset_ms
    while local_start < local_end:
        day_start = math.floor(local_start / 86_400_000) * 86_400_000
        seg_end = min(local_end, day_start + 86_400_000)
        date_str = datetime.fromtimestamp(
            local_start / 1000.0, tz=UTC
        ).date().isoformat()
        out[date_str] = out.get(date_str, 0.0) + (seg_end - local_start) / 1000.0
        local_start = seg_end


def _known_off_intervals(epochs: list[Epoch] | None) -> list[tuple[int, int]]:
    """Known fully off-wrist 30 s epochs as merged ``[start, end)`` ms spans."""
    if not epochs:
        return []
    spans: list[tuple[int, int]] = []
    for epoch in epochs:
        if epoch.wear_known_sec <= 0:
            continue
        if (epoch.wear_fraction or 0.0) > 0.0:
            continue
        start = round(float(epoch.start_utc_ms))
        spans.append((start, start + _EPOCH30_MS))
    return _merge_spans(spans)


def _forward_filled_state_segments(
    clean: list[tuple[float, float]],
    session_end_utc_ms: float | None = None,
    *,
    exclude_intervals: list[tuple[float, float]] | None = None,
) -> list[tuple[float, float, float]]:
    """Forward-fill on-change light state into ``(start_ms, end_ms, lux)``.

    Each sample holds until the next sample, or ``session_end_utc_ms`` for the
    final sample, capped only by ``LIGHT_MAX_INTERVAL_S``. Known off-wrist
    spans are subtracted so state is not invented across an off-wrist gap.
    """
    cutters = _merge_spans(
        [
            (round(float(s)), round(float(e)))
            for s, e in (exclude_intervals or [])
            if float(e) > float(s)
        ]
    )
    max_interval_ms = LIGHT_MAX_INTERVAL_S * 1000.0
    out: list[tuple[float, float, float]] = []
    n = len(clean)
    for i, (t_ms, lux) in enumerate(clean):
        if i + 1 < n:
            next_t = clean[i + 1][0]
        elif session_end_utc_ms is not None and session_end_utc_ms > t_ms:
            next_t = float(session_end_utc_ms)
        else:
            continue
        end_t = min(next_t, t_ms + max_interval_ms)
        if end_t <= t_ms:
            continue
        pieces = [(float(t_ms), float(end_t))]
        if cutters:
            pieces = _subtract_spans(pieces, cutters)
        for start_ms, end_ms in pieces:
            if end_ms > start_ms:
                out.append((start_ms, end_ms, lux))
    return out


def _split_window_by_local_date(
    start_ms: float, end_ms: float, tz_offset_min: int
) -> list[tuple[str, float, float]]:
    """Split ``[start_ms, end_ms)`` at local midnights into date-labelled pieces."""
    if end_ms <= start_ms:
        return []
    offset_ms = int(tz_offset_min) * 60_000
    pieces: list[tuple[str, float, float]] = []
    cur = float(start_ms)
    while cur < end_ms:
        day_idx = math.floor((cur + offset_ms) / 86_400_000)
        day_end_utc = (day_idx + 1) * 86_400_000 - offset_ms
        seg_end = min(float(end_ms), float(day_end_utc))
        if seg_end <= cur:
            seg_end = float(end_ms)
        date_str = datetime.fromtimestamp(
            (day_idx * 86_400_000) / 1000.0, tz=UTC
        ).date().isoformat()
        pieces.append((date_str, cur, seg_end))
        cur = seg_end
    return pieces


def detect_dark_windows(
    samples: list[tuple[float, float]] | None,
    session_end_utc_ms: float | None = None,
    *,
    exclude_intervals: list[tuple[float, float]] | None = None,
) -> list[dict[str, Any]]:
    """Sustained <10 lux windows (>=10 min) from forward-filled light state."""
    clean = _clean_light_samples(samples)
    if not clean:
        return []
    segments = [
        (start_ms, end_ms)
        for start_ms, end_ms, lux in _forward_filled_state_segments(
            clean,
            session_end_utc_ms,
            exclude_intervals=exclude_intervals,
        )
        if lux < LIGHT_DARK_LUX
    ]
    merged = _merge_spans(
        [(round(start), round(end)) for start, end in segments]
    )
    min_ms = DARK_WINDOW_MIN_MIN * 60_000.0
    out: list[dict[str, Any]] = []
    for start, end in merged:
        if end - start < min_ms:
            continue
        out.append(
            {
                "start_utc_ms": round(start),
                "end_utc_ms": round(end),
                "duration_min": round((end - start) / 60_000.0, 4),
            }
        )
    return out


def analyze_light_samples(
    samples: list[tuple[float, float]] | None,
    *,
    tz_offset_min: int = 0,
    session_end_utc_ms: float | None = None,
    exclude_intervals: list[tuple[float, float]] | None = None,
) -> dict[str, Any]:
    """Session lux stats, forward-filled daylight minutes and dark windows."""
    clean = _clean_light_samples(samples)
    if not clean:
        return {
            "sample_count": 0,
            "min": None,
            "median": None,
            "p95": None,
            "max": None,
            "dark_fraction": None,
            "daylight_min": None,
            "dark_windows": [],
            "by_date": {},
        }
    lux_values = [lux for _, lux in clean]
    n = len(clean)
    dark_count = sum(1 for lux in lux_values if lux < LIGHT_DARK_LUX)
    daylight_sec_by_date: dict[str, float] = {}
    for start_ms, end_ms, lux in _forward_filled_state_segments(
        clean,
        session_end_utc_ms,
        exclude_intervals=exclude_intervals,
    ):
        if lux < LIGHT_DAYLIGHT_LUX:
            continue
        _add_interval_seconds_by_date(
            daylight_sec_by_date, start_ms, end_ms, tz_offset_min
        )
    daylight_total_sec = sum(daylight_sec_by_date.values())
    dark_windows = detect_dark_windows(
        clean,
        session_end_utc_ms,
        exclude_intervals=exclude_intervals,
    )
    windows_by_date: dict[str, list[dict[str, Any]]] = {}
    for window in dark_windows:
        for date_str, seg_start, seg_end in _split_window_by_local_date(
            float(window["start_utc_ms"]),
            float(window["end_utc_ms"]),
            tz_offset_min,
        ):
            windows_by_date.setdefault(date_str, []).append(
                {
                    "start_utc_ms": round(seg_start),
                    "end_utc_ms": round(seg_end),
                    "duration_min": round(
                        (seg_end - seg_start) / 60_000.0, 4
                    ),
                }
            )
    by_date: dict[str, dict[str, Any]] = {}
    sample_dates = {
        _local_date_str(t_ms, tz_offset_min) for t_ms, _ in clean
    }
    for date_str in sorted(
        sample_dates | set(windows_by_date) | set(daylight_sec_by_date)
    ):
        by_date[date_str] = {
            "daylight_min": round(
                daylight_sec_by_date.get(date_str, 0.0) / 60.0, 4
            ),
            "dark_windows": windows_by_date.get(date_str, []),
        }
    return {
        "sample_count": n,
        "min": round(min(lux_values), 2),
        "median": round(float(statistics.median(lux_values)), 2),
        "p95": round(float(_percentile_95(lux_values) or 0.0), 2),
        "max": round(max(lux_values), 2),
        "dark_fraction": round(dark_count / n, 4),
        "daylight_min": round(daylight_total_sec / 60.0, 4),
        "dark_windows": dark_windows,
        "by_date": by_date,
    }


# ---------------------------------------------------------------------------
# Barometer elevation & weather-drift-filtered floors (body-v5)
# ---------------------------------------------------------------------------


def hypsometric_altitude_m(p_hpa: float, p0_hpa: float) -> float:
    """Hypsometric altitude (m) relative to reference pressure ``p0_hpa``."""
    if p_hpa <= 0 or p0_hpa <= 0:
        return 0.0
    return HYPSOMETRIC_SCALE_M * (
        1.0 - (p_hpa / p0_hpa) ** HYPSOMETRIC_EXPONENT
    )


def _median_smooth_times(
    times_ms: list[float], values: list[float], window_ms: float
) -> list[float]:
    if len(values) <= 1:
        return list(values)
    deltas = [
        times_ms[i] - times_ms[i - 1]
        for i in range(1, len(times_ms))
        if times_ms[i] > times_ms[i - 1]
    ]
    median_dt = float(statistics.median(deltas)) if deltas else window_ms
    half_n = max(1, round((window_ms / 2.0) / max(median_dt, 1e-6)))
    n = len(values)
    out: list[float] = []
    for i in range(n):
        lo = i - half_n
        hi = i + half_n
        window: list[float] = []
        if lo < 0:
            window.extend([values[0]] * (-lo))
        window.extend(values[max(0, lo) : min(n, hi + 1)])
        if hi >= n:
            window.extend([values[-1]] * (hi - n + 1))
        out.append(float(statistics.median(window)))
    return out


def analyze_pressure_samples(
    samples: list[tuple[float, float]] | None,
    *,
    tz_offset_min: int = 0,
) -> dict[str, Any]:
    """Hypsometric elevation gain/loss + drift-filtered floors (3.0 m/floor).

    Pressures outside 300..1200 hPa are ignored. A centered 15 s median
    smooth removes spike/noise; movement is accepted only when the smoothed
    altitude changes at >= 0.15 m/s or >= 2.0 m within a <= 60 s lookback, so
    weather drift (~1 hPa/h == 8 m/h) yields zero floors/elevation while a
    rapid -1.2 hPa / 40 s climb (~+10 m) yields ~3 floors.
    """
    clean: list[tuple[float, float]] = []
    for item in samples or []:
        try:
            t_ms = float(item[0])
            p_hpa = float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if (
            math.isfinite(t_ms)
            and math.isfinite(p_hpa)
            and PRESSURE_MIN_HPA <= p_hpa <= PRESSURE_MAX_HPA
        ):
            clean.append((t_ms, p_hpa))
    clean.sort(key=lambda pair: pair[0])
    deduped: list[tuple[float, float]] = []
    for point in clean:
        if deduped and deduped[-1][0] == point[0]:
            deduped[-1] = point
        else:
            deduped.append(point)
    if not deduped:
        return {
            "pressure_hpa_median": None,
            "elevation_gain_m": None,
            "elevation_loss_m": None,
            "floors_est": None,
            "by_date": {},
        }
    times_ms = [t for t, _ in deduped]
    pressures = [p for _, p in deduped]
    p0 = float(statistics.median(pressures))
    smoothed = _median_smooth_times(
        times_ms, pressures, PRESSURE_SMOOTH_WINDOW_S * 1000.0
    )
    alts = [hypsometric_altitude_m(p, p0) for p in smoothed]

    date_pressures: dict[str, list[float]] = {}
    for t_ms, p_hpa in deduped:
        date_pressures.setdefault(
            _local_date_str(t_ms, tz_offset_min), []
        ).append(p_hpa)

    gain_total = 0.0
    loss_total = 0.0
    floors_total = 0
    floor_progress = 0.0
    last_accepted_dir = 0
    gain_by_date: dict[str, float] = {}
    loss_by_date: dict[str, float] = {}
    floors_by_date: dict[str, int] = {}
    anchor_t_ms = times_ms[0]
    anchor_alt = alts[0]
    max_lookback_ms = PRESSURE_MAX_LOOKBACK_S * 1000.0
    for i in range(1, len(times_ms)):
        t_ms = times_ms[i]
        alt = alts[i]
        dt_ms = t_ms - anchor_t_ms
        if dt_ms <= 0:
            continue
        dt_s = dt_ms / 1000.0
        if dt_ms > max_lookback_ms:
            # Slow drift (or a long gap) is discarded: re-anchor without
            # crediting any altitude change across the wide interval, and
            # clear partial floor credit so it cannot leak across the gap.
            anchor_t_ms = t_ms
            anchor_alt = alt
            floor_progress = 0.0
            last_accepted_dir = 0
            continue
        delta = alt - anchor_alt
        if delta > 0 and (
            delta / dt_s >= ELEVATION_MIN_RATE_MPS
            or delta >= ELEVATION_MIN_CLIMB_M
        ):
            if last_accepted_dir < 0:
                floor_progress = 0.0
            last_accepted_dir = 1
            date_str = _local_date_str(t_ms, tz_offset_min)
            gain_total += delta
            gain_by_date[date_str] = gain_by_date.get(date_str, 0.0) + delta
            floor_progress += delta
            while floor_progress >= FLOOR_HEIGHT_M:
                floors_total += 1
                floors_by_date[date_str] = floors_by_date.get(date_str, 0) + 1
                floor_progress -= FLOOR_HEIGHT_M
            anchor_t_ms = t_ms
            anchor_alt = alt
        elif delta < 0 and (
            (-delta) / dt_s >= ELEVATION_MIN_RATE_MPS
            or (-delta) >= ELEVATION_MIN_CLIMB_M
        ):
            # Hysteresis: ANY accepted descent resets partial floor credit
            # (not only descents >= 1 m) so ascent progress never leaks
            # across a step down / direction reversal.
            floor_progress = 0.0
            last_accepted_dir = -1
            date_str = _local_date_str(t_ms, tz_offset_min)
            loss_total += -delta
            loss_by_date[date_str] = loss_by_date.get(date_str, 0.0) + (-delta)
            anchor_t_ms = t_ms
            anchor_alt = alt

    by_date: dict[str, dict[str, Any]] = {}
    for date_str in sorted(
        set(date_pressures) | set(gain_by_date) | set(loss_by_date)
    ):
        day_pressures = date_pressures.get(date_str, [])
        by_date[date_str] = {
            "pressure_hpa_median": (
                round(float(statistics.median(day_pressures)), 2)
                if day_pressures
                else round(p0, 2)
            ),
            "elevation_gain_m": round(gain_by_date.get(date_str, 0.0), 2),
            "elevation_loss_m": round(loss_by_date.get(date_str, 0.0), 2),
            "floors_est": int(floors_by_date.get(date_str, 0)),
        }
    return {
        "pressure_hpa_median": round(p0, 2),
        "elevation_gain_m": round(gain_total, 2),
        "elevation_loss_m": round(loss_total, 2),
        "floors_est": int(floors_total),
        "by_date": by_date,
    }


# ---------------------------------------------------------------------------
# Sleep / wake (HDCZA-style)
# ---------------------------------------------------------------------------


def _contiguous_epochs(epochs: list[Epoch]) -> list[Epoch]:
    """Fill missing 30 s epochs between first and last (gaps stay explicit)."""
    if not epochs:
        return []
    ordered = sorted(epochs, key=lambda e: e.start_utc_ms)
    by_start = {e.start_utc_ms: e for e in ordered}
    first = ordered[0].start_utc_ms
    last = ordered[-1].start_utc_ms
    out: list[Epoch] = []
    cur = first
    while cur <= last:
        existing = by_start.get(cur)
        out.append(existing if existing is not None else Epoch(start_utc_ms=cur))
        cur += _EPOCH30_MS
    return out


def _unit_vector(epoch: Epoch) -> tuple[float, float, float] | None:
    if epoch.mean_x is None or epoch.mean_y is None or epoch.mean_z is None:
        return None
    norm = math.sqrt(epoch.mean_x**2 + epoch.mean_y**2 + epoch.mean_z**2)
    if norm <= 0:
        return None
    return (epoch.mean_x / norm, epoch.mean_y / norm, epoch.mean_z / norm)


def _angle_ranges(epochs: list[Epoch]) -> list[float | None]:
    """Rolling 5-min arm-angle range (deg) per epoch, centered 10-epoch window.

    The range is the largest angle between any pair of epoch mean accel
    vectors in the window (orientation stability of the arm), computed via
    the minimum pairwise dot product. Epochs without a vector break pairs;
    a window with < 2 vectors yields ``None``.
    """
    vectors = [_unit_vector(e) for e in epochs]
    n = len(epochs)
    out: list[float | None] = []
    half = SLEEP_WINDOW_MIN // 2
    for i in range(n):
        window = [
            vectors[j]
            for j in range(max(0, i - half), min(n, i + half))
            if vectors[j] is not None
        ]
        if len(window) < 2:
            out.append(None)
            continue
        min_dot = 1.0
        for a in range(len(window)):
            for b in range(a + 1, len(window)):
                dot = sum(x * y for x, y in zip(window[a], window[b], strict=True))
                min_dot = min(min_dot, dot)
        out.append(math.degrees(math.acos(max(-1.0, min(1.0, min_dot)))))
    return out


def _runs(flags: list[bool]) -> list[tuple[bool, int, int]]:
    """Run-length encode booleans as (value, start_idx, end_idx_exclusive)."""
    out: list[tuple[bool, int, int]] = []
    i = 0
    while i < len(flags):
        j = i + 1
        while j < len(flags) and flags[j] == flags[i]:
            j += 1
        out.append((flags[i], i, j))
        i = j
    return out


def _rescore_isolated_wake(
    inactive: list[bool], epochs: list[Epoch] | None = None
) -> list[bool]:
    """Rescore wake gaps flanked by sleep runs on both sides.

    A wake gap of <= ``SLEEP_RESCORE_MAX_WAKE_EPOCHS`` (5 min, the arm-angle
    window width) flanked by >= ``SLEEP_RESCORE_MIN_FLANK_EPOCHS`` (5 min)
    sleep runs becomes sleep -- a single in-sleep turn otherwise smears
    into up to 5 min of flagged wake. When ``epochs`` is given (aligned
    with ``inactive``), a gap containing any step-counter increments is
    genuine wake movement and is never rescored, and neither is a gap
    containing a below-minimum-acc epoch (see
    ``SLEEP_MIN_ACC_SAMPLES_PER_EPOCH``).
    """
    out = list(inactive)
    runs = _runs(inactive)
    for idx, (value, start, end) in enumerate(runs):
        if value or end - start > SLEEP_RESCORE_MAX_WAKE_EPOCHS:
            continue
        if idx == 0 or idx == len(runs) - 1:
            continue
        prev_len = runs[idx - 1][2] - runs[idx - 1][1]
        next_len = runs[idx + 1][2] - runs[idx + 1][1]
        if (
            prev_len < SLEEP_RESCORE_MIN_FLANK_EPOCHS
            or next_len < SLEEP_RESCORE_MIN_FLANK_EPOCHS
        ):
            continue
        if epochs is not None and any(
            epochs[k].steps > 0 for k in range(start, end)
        ):
            continue
        if epochs is not None and any(
            epochs[k].acc_count < SLEEP_MIN_ACC_SAMPLES_PER_EPOCH
            for k in range(start, end)
        ):
            # A sparse epoch is a coverage hole, not a turn smear: it is
            # never rescored into sleep (activity still counts it).
            continue
        for k in range(start, end):
            out[k] = True
    return out


def _empty_sleep(validity: str, reason: str) -> dict[str, object]:
    return {
        "sleep_tst_min": None,
        "sleep_spt_min": None,
        "sleep_efficiency": None,
        "waso_min": None,
        "awakenings": None,
        "sleep_onset_local": None,
        "sleep_wake_local": None,
        "sleep_midpoint_local": None,
        "sleep_validity": validity,
        "sleep_reason": reason,
        "sleep_onset_utc_ms": None,
        "sleep_wake_utc_ms": None,
        "sleep_wear_fraction": None,
        "sleep_acc_coverage": None,
        "light_confirmed_sleep": None,
        "lights_out_utc_ms": None,
        "lights_on_utc_ms": None,
    }


def _sleep_light_evidence(
    onset_ms: float,
    wake_ms: float,
    dark_windows: list[dict[str, Any]] | None,
    has_light: bool,
) -> dict[str, object]:
    """Supporting dark-window evidence for a scored sleep period.

    Dark windows only annotate a scored night; they never alter validity or
    override wear_fraction / unknown-wear safety gates.
    """
    if not has_light or not dark_windows:
        return {
            "light_confirmed_sleep": None if not has_light else False,
            "lights_out_utc_ms": None,
            "lights_on_utc_ms": None,
        }
    overlapping = [
        window
        for window in dark_windows
        if float(window["start_utc_ms"]) < wake_ms
        and float(window["end_utc_ms"]) > onset_ms
    ]
    if not overlapping:
        return {
            "light_confirmed_sleep": False,
            "lights_out_utc_ms": None,
            "lights_on_utc_ms": None,
        }
    return {
        "light_confirmed_sleep": True,
        "lights_out_utc_ms": round(
            min(float(w["start_utc_ms"]) for w in overlapping)
        ),
        "lights_on_utc_ms": round(
            max(float(w["end_utc_ms"]) for w in overlapping)
        ),
    }


def _in_sleep_core_window(epoch_start_ms: int, tz_offset_min: int) -> bool:
    """True when the epoch starts in the 23:00-07:00 local core window."""
    local = _local_dt(epoch_start_ms, tz_offset_min)
    secs = local.hour * 3600 + local.minute * 60 + local.second
    return secs >= SLEEP_CORE_START_SEC or secs < SLEEP_CORE_END_SEC


def _score_window(
    epochs: list[Epoch],
    sleep_flags: list[bool],
    start_idx: int,
    end_idx: int,
    tz_offset_min: int,
    *,
    session_has_wear: bool = False,
    dark_windows: list[dict[str, Any]] | None = None,
    has_light: bool = False,
) -> dict[str, object]:
    """Score one 18:00-14:00 search window [start_idx, end_idx) of a timeline."""
    window_epochs = epochs[start_idx:end_idx]
    if not window_epochs:
        return _empty_sleep("none", "no_data_in_search_window")
    flags = sleep_flags[start_idx:end_idx]
    # Clusters of sleep runs bridged over wake gaps <= 15 min.
    true_runs = [(s, e) for v, s, e in _runs(flags) if v]
    clusters: list[list[tuple[int, int]]] = []
    for run in true_runs:
        if clusters and run[0] - clusters[-1][-1][1] <= SLEEP_CLUSTER_MAX_GAP_EPOCHS:
            clusters[-1].append(run)
        else:
            clusters.append([run])

    def _cluster_sleep_count(cluster: list[tuple[int, int]]) -> int:
        return sum(e - s for s, e in cluster)

    def _cluster_overlaps_core(cluster: list[tuple[int, int]]) -> bool:
        return any(
            _in_sleep_core_window(
                epochs[start_idx + k].start_utc_ms, tz_offset_min
            )
            for s, e in cluster
            for k in range(s, e)
        )

    # Core-window guard: prefer a core-overlapping (23:00-07:00 local)
    # candidate when one exists; only when every cluster lies outside the
    # core is the longest outside cluster scored, flagged 'partial' below.
    core_clusters = [c for c in clusters if _cluster_overlaps_core(c)]
    outside_core_window = bool(clusters) and not core_clusters
    chosen: list[tuple[int, int]] | None = None
    if clusters:
        chosen = max(
            core_clusters or clusters,
            key=lambda c: (_cluster_sleep_count(c), c[-1][1] - c[0][0]),
        )
    long_runs = (
        [(s, e) for s, e in chosen if e - s >= SLEEP_MIN_RUN_EPOCHS]
        if chosen
        else []
    )
    if not chosen or not long_runs:
        # No >= 10 min sleep run: validity from wear over the observed window.
        known = sum(e.wear_known_sec for e in window_epochs)
        worn = sum(e.wear_sec for e in window_epochs)
        if known > 0 and worn / known < SLEEP_WEAR_MIN_FRACTION:
            return _empty_sleep("invalid", "wear_below_90pct")
        return _empty_sleep("none", "no_sustained_inactivity")

    onset_rel = long_runs[0][0]
    wake_rel = chosen[-1][1]  # exclusive end of the last sleep run
    onset_idx = start_idx + onset_rel
    wake_idx = start_idx + wake_rel
    spt_epochs = wake_idx - onset_idx
    sleep_epochs = sum(1 for k in range(onset_idx, wake_idx) if sleep_flags[k])
    tst_min = sleep_epochs * 0.5
    spt_min = spt_epochs * 0.5
    waso_min = spt_min - tst_min
    awakenings = 0
    for value, s, e in _runs(sleep_flags[onset_idx:wake_idx]):
        if not value and (e - s) >= AWAKE_MIN_EPOCHS_FOR_AWAKENING:
            awakenings += 1

    window = epochs[onset_idx:wake_idx]
    wear_known = sum(e.wear_known_sec for e in window)
    wear_worn = sum(e.wear_sec for e in window)
    window_sec = spt_epochs * 30.0
    wear_fraction = (wear_worn / window_sec) if wear_known > 0 else None
    acc_coverage = (
        sum(1 for e in window if e.acc_count >= SLEEP_MIN_ACC_SAMPLES_PER_EPOCH)
        / spt_epochs
        if spt_epochs
        else 0.0
    )
    # Longest run of known-off epochs inside the SPT window, plus longest
    # run of unknown-wear epochs when the session has wear data elsewhere
    # (distinguishing accel-only sessions with no wear stream at all from
    # sessions whose offbody/marker hold expired to unknown).
    max_off_epochs = 0
    cur_off = 0
    max_unknown_epochs = 0
    cur_unknown = 0
    for e in window:
        off = e.wear_known_sec > 0 and (e.wear_fraction or 0.0) == 0.0
        cur_off = cur_off + 1 if off else 0
        max_off_epochs = max(max_off_epochs, cur_off)
        unknown = e.wear_known_sec <= 0
        cur_unknown = cur_unknown + 1 if unknown else 0
        max_unknown_epochs = max(max_unknown_epochs, cur_unknown)
    max_off_min = max_off_epochs * 0.5
    max_unknown_min = max_unknown_epochs * 0.5
    wear_known_fraction = (wear_known / window_sec) if window_sec > 0 else 0.0

    reasons: list[str] = []
    if wear_fraction is None:
        reasons.append("wear_unknown")
    elif wear_fraction < SLEEP_WEAR_MIN_FRACTION:
        reasons.append("wear_below_90pct")
    if session_has_wear and max_unknown_min > SLEEP_INTERNAL_OFF_GAP_MAX_MIN:
        reasons.append("unknown_wear_gap_gt_30min")
    if max_off_min > SLEEP_INTERNAL_OFF_GAP_MAX_MIN:
        reasons.append("internal_off_gap_gt_30min")
    if acc_coverage < SLEEP_WEAR_MIN_FRACTION:
        reasons.append("window_coverage_below_90pct")
    if outside_core_window:
        # Metrics kept, validity downgraded to 'partial' (documented choice
        # in the module docstring): evening stillness is a real candidate
        # period, just not a plausible sleep period.
        reasons.append("outside_core_window")
    if tst_min < SLEEP_MIN_TST_FOR_OK_MIN:
        # A brief still bout is a candidate period, not a validated night.
        reasons.append("tst_below_30min")

    invalid = (
        max_off_min > SLEEP_INTERNAL_OFF_GAP_MAX_MIN
        or (wear_fraction is not None and wear_fraction < 0.50)
        or (session_has_wear and wear_known_fraction < 0.50)
    )
    if invalid:
        result = _empty_sleep(
            "invalid", ";".join(reasons) if reasons else "invalid_night"
        )
        result["sleep_wear_fraction"] = _round(wear_fraction)
        result["sleep_acc_coverage"] = _round(acc_coverage)
        return result

    onset_ms = epochs[onset_idx].start_utc_ms
    wake_ms = epochs[wake_idx - 1].start_utc_ms + _EPOCH30_MS
    midpoint_ms = onset_ms + (wake_ms - onset_ms) // 2
    light_evidence = _sleep_light_evidence(
        float(onset_ms), float(wake_ms), dark_windows, has_light
    )
    return {
        "sleep_tst_min": round(tst_min, 4),
        "sleep_spt_min": round(spt_min, 4),
        "sleep_efficiency": round(100.0 * tst_min / spt_min, 4) if spt_min else None,
        "waso_min": round(waso_min, 4),
        "awakenings": awakenings,
        "sleep_onset_local": _local_iso(onset_ms, tz_offset_min),
        "sleep_wake_local": _local_iso(wake_ms, tz_offset_min),
        "sleep_midpoint_local": _local_iso(midpoint_ms, tz_offset_min),
        "sleep_validity": "partial" if reasons else "ok",
        "sleep_reason": ";".join(reasons) if reasons else "ok",
        "sleep_onset_utc_ms": onset_ms,
        "sleep_wake_utc_ms": wake_ms,
        "sleep_wear_fraction": _round(wear_fraction),
        "sleep_acc_coverage": _round(acc_coverage),
        **light_evidence,
    }


def detect_sleep_by_wake_date(
    epochs: list[Epoch],
    tz_offset_min: int,
    *,
    light_samples: list[tuple[float, float]] | None = None,
    session_end_utc_ms: float | None = None,
) -> dict[str, dict[str, object]]:
    """HDCZA-style sleep per wake local date (noon-to-noon attribution).

    For every wake date ``D`` whose 18:00 (D-1) to 14:00 (D) local search
    window overlaps the epoch timeline, score that window (see module
    docstring). Returns ``{wake_local_date: sleep_dict}``; dates with data
    but no scorable night carry ``sleep_validity`` ``none``/``invalid`` and
    null metrics -- off-wrist stillness is never scored as sleep. When
    ``light_samples`` are supplied, sustained dark windows (>=10 min <10 lux)
    annotate ``light_confirmed_sleep`` / ``lights_out_utc_ms`` /
    ``lights_on_utc_ms`` as supporting evidence only.
    """
    timeline = _contiguous_epochs(epochs)
    if not timeline:
        return {}
    clean_light = _clean_light_samples(light_samples)
    has_light = bool(clean_light)
    dark_windows = detect_dark_windows(
        clean_light,
        session_end_utc_ms,
        exclude_intervals=_known_off_intervals(epochs),
    )
    session_has_wear = any(e.wear_known_sec > 0 for e in timeline)
    angle_ranges = _angle_ranges(timeline)
    inactive: list[bool] = []
    for epoch, angle_range in zip(timeline, angle_ranges, strict=True):
        wear = epoch.wear_fraction
        worn_ok = wear is None or wear >= 0.5
        # Conjunctive candidate: ENMO + arm-angle + DBA-RMS. The DBA leg
        # rejects awake-in-bed motion at ~1 g magnitude; wake stays the end
        # of this conjunctive segment (never DBA alone, which overruns wake
        # into quiet morning stillness). Missing DBA (no accel samples in
        # the epoch) is not sleep.
        inactive.append(
            bool(
                epoch.acc_count >= SLEEP_MIN_ACC_SAMPLES_PER_EPOCH
                and epoch.enmo_mean_mg is not None
                and epoch.enmo_mean_mg < SLEEP_ENMO_MAX_MG
                and epoch.dba_rms_mg is not None
                and epoch.dba_rms_mg < DBA_SLEEP_MAX_MG
                and angle_range is not None
                and angle_range < SLEEP_ANGLE_RANGE_MAX_DEG
                and worn_ok
            )
        )
    sleep_flags = _rescore_isolated_wake(inactive, timeline)

    first_ms = timeline[0].start_utc_ms
    last_ms = timeline[-1].start_utc_ms + _EPOCH30_MS
    first_date = _local_dt(first_ms, tz_offset_min).date()
    last_date = _local_dt(last_ms - 1, tz_offset_min).date()
    out: dict[str, dict[str, object]] = {}
    cur_date = first_date - timedelta(days=1)
    end_date = last_date + timedelta(days=1)
    while cur_date <= end_date:
        window_start_wall = datetime(
            cur_date.year, cur_date.month, cur_date.day, 18, 0
        ) - timedelta(days=1)
        window_end_wall = datetime(cur_date.year, cur_date.month, cur_date.day, 14, 0)
        win_start_ms = _wall_local_ms(window_start_wall, tz_offset_min)
        win_end_ms = _wall_local_ms(window_end_wall, tz_offset_min)
        if win_end_ms > first_ms and win_start_ms < last_ms:
            start_idx = max(
                0, math.ceil((win_start_ms - first_ms) / _EPOCH30_MS)
            )
            end_idx = min(
                len(timeline), math.ceil((win_end_ms - first_ms) / _EPOCH30_MS)
            )
            if end_idx > start_idx:
                out[cur_date.isoformat()] = _score_window(
                    timeline,
                    sleep_flags,
                    start_idx,
                    end_idx,
                    tz_offset_min,
                    session_has_wear=session_has_wear,
                    dark_windows=dark_windows,
                    has_light=has_light,
                )
        cur_date += timedelta(days=1)
    return out


# ---------------------------------------------------------------------------
# Activity (Migueles thresholds on 60 s ENMO)
# ---------------------------------------------------------------------------


@dataclass
class _Minute60:
    minute_idx: int
    enmo_sum_weighted: float = 0.0
    acc_n: int = 0
    steps: int = 0
    reboot_resets: int = 0
    # 30 s epochs passing the wear gate (>= 0.5 known wear fraction, or
    # unknown wear retained); only their samples reach the fields above.
    wear_ok_epochs: int = 0
    sleep_epochs: int = 0
    awake_epochs: int = 0

    @property
    def enmo_mean_mg(self) -> float | None:
        return self.enmo_sum_weighted / self.acc_n if self.acc_n else None

    @property
    def in_sleep(self) -> bool:
        return self.sleep_epochs > 0 and self.awake_epochs == 0


def _activity_wear_ok(epoch: Epoch) -> bool:
    """Wear gate for activity: known wear fraction >= 0.5 (threshold
    ``ACTIVITY_WEAR_MIN_FRACTION``). Unknown wear (offbody stream never
    reported, ``wear_fraction is None``) is retained -- absent offbody data
    is not evidence of being off-body, mirroring the sleep gate."""
    wear = epoch.wear_fraction
    return wear is None or wear >= ACTIVITY_WEAR_MIN_FRACTION


def _sleep_spans(
    sleep_by_wake_date: dict[str, dict[str, object]] | None,
) -> list[tuple[int, int]]:
    """Extract valid/partial ``(onset_utc_ms, wake_utc_ms)`` sleep intervals.

    Clusters flagged ``outside_core_window`` (e.g. daytime or evening desk
    stillness outside 23:00-07:00) remain inspectable as untrusted
    candidates on the sleep object, but are not treated as sleep when
    filtering sedentary time.
    """
    if not sleep_by_wake_date:
        return []
    spans: list[tuple[int, int]] = []
    for sleep in sleep_by_wake_date.values():
        if not isinstance(sleep, dict):
            continue
        if sleep.get("sleep_validity") not in ("ok", "partial"):
            continue
        reason = str(sleep.get("sleep_reason") or "")
        if "outside_core_window" in reason:
            continue
        onset = sleep.get("sleep_onset_utc_ms")
        wake = sleep.get("sleep_wake_utc_ms")
        if onset is None or wake is None:
            continue
        onset_i, wake_i = round(float(onset)), round(float(wake))
        if wake_i > onset_i:
            spans.append((onset_i, wake_i))
    return _merge_spans(spans)


def _epoch_in_spans(epoch: Epoch, spans: list[tuple[int, int]]) -> bool:
    if not spans:
        return False
    e_start = epoch.start_utc_ms
    e_end = e_start + _EPOCH30_MS
    return any(s < e_end and e > e_start for s, e in spans)


def _epoch60_minutes(
    epochs: list[Epoch],
    *,
    sleep_spans: list[tuple[int, int]] | None = None,
) -> dict[int, _Minute60]:
    minutes: dict[int, _Minute60] = {}
    spans = sleep_spans or []
    for epoch in epochs:
        idx = epoch.start_utc_ms // _EPOCH60_MS
        minute = minutes.get(idx)
        if minute is None:
            minute = _Minute60(minute_idx=idx)
            minutes[idx] = minute
        if not _activity_wear_ok(epoch):
            # Known-unworn epoch: the minute still exists (date presence,
            # bout/run breaking) but contributes no ENMO, steps or cadence.
            continue
        minute.wear_ok_epochs += 1
        if _epoch_in_spans(epoch, spans):
            minute.sleep_epochs += 1
        else:
            minute.awake_epochs += 1
        if epoch.acc_count > 0 and epoch.enmo_mean_mg is not None:
            minute.enmo_sum_weighted += epoch.enmo_mean_mg * epoch.acc_count
            minute.acc_n += epoch.acc_count
        minute.steps += epoch.steps
        minute.reboot_resets += epoch.reboot_resets
    return minutes


def _category(enmo_mg_value: float) -> str:
    if enmo_mg_value < ACTIVITY_SEDENTARY_MAX_MG:
        return "sedentary"
    if enmo_mg_value < ACTIVITY_LIGHT_MAX_MG:
        return "light"
    if enmo_mg_value < ACTIVITY_MODERATE_MAX_MG:
        return "moderate"
    return "vigorous"


def activity_by_date(
    epochs: list[Epoch],
    tz_offset_min: int,
    *,
    sleep_by_wake_date: dict[str, dict[str, object]] | None = None,
) -> dict[str, dict[str, object]]:
    """Per-calendar-local-date activity minutes, steps and cadence.

    30 s epochs pair into 60 s ENMO minutes classified by the Migueles
    wrist thresholds. Only wear-qualifying epochs (known wear fraction
    >= 0.5, or unknown wear) feed a minute: known-unworn epochs count
    toward neither activity nor sedentary minutes/bouts. When
    ``sleep_by_wake_date`` is supplied, minutes inside a valid or partial
    sleep window are excluded from ``sedentary_min``,
    ``sedentary_bout_min``, and ``sedentary_longest_bout_min``. Cadence
    is the median of 3-min rolling medians of steps/min over stepping
    minutes only (``steps > 0``). Bouts: MVPA groups chaining active
    minutes with <= 2 inactive minutes between actives, credited when the
    group holds >= 10 active minutes; sedentary runs of >= 30
    consecutive non-sleep sedentary minutes.
    """
    minutes = _epoch60_minutes(epochs, sleep_spans=_sleep_spans(sleep_by_wake_date))
    categories: dict[int, str] = {}
    for idx, minute in minutes.items():
        if minute.enmo_mean_mg is not None:
            categories[idx] = _category(minute.enmo_mean_mg)

    # 3-min rolling median cadence (steps/min) over stepping minutes only.
    # Zero-step sitting minutes never dilute walking cadence.
    cadence_by_idx: dict[int, float] = {}
    for idx in sorted(minutes):
        if minutes[idx].wear_ok_epochs <= 0 or minutes[idx].steps <= 0:
            continue
        vals = [
            float(minutes[j].steps)
            for j in (idx - 1, idx, idx + 1)
            if j in minutes
            and minutes[j].wear_ok_epochs > 0
            and minutes[j].steps > 0
        ]
        if vals:
            cadence_by_idx[idx] = float(statistics.median(vals))

    mvpa_bout_credit: dict[int, int] = {}
    active_idxs = sorted(
        idx for idx, cat in categories.items() if cat in ("moderate", "vigorous")
    )
    groups: list[list[int]] = []
    for idx in active_idxs:
        if groups and idx - groups[-1][-1] <= MVPA_BOUT_MAX_INACTIVE_GAP_MIN + 1:
            groups[-1].append(idx)
        else:
            groups.append([idx])
    for group in groups:
        if len(group) >= MVPA_BOUT_MIN_ACTIVE and (
            group[-1] - group[0] + 1
        ) >= MVPA_BOUT_MIN_ACTIVE:
            for idx in group:
                mvpa_bout_credit[idx] = mvpa_bout_credit.get(idx, 0) + 1

    sedentary_credit: dict[int, int] = {}
    sedentary_longest: dict[str, int] = {}
    sedentary_run: list[int] = []

    def _flush_sedentary(run: list[int]) -> None:
        if len(run) < SEDENTARY_BOUT_MIN:
            return
        for idx in run:
            sedentary_credit[idx] = sedentary_credit.get(idx, 0) + 1
        # Credit longest-bout length per local date segment of the run: a
        # run crossing midnight must not credit its whole length to the
        # start date and leave the continuation date at 0.
        segment_date: str | None = None
        segment_len = 0
        for idx in run:
            d = _local_date_str(idx * _EPOCH60_MS, tz_offset_min)
            if d == segment_date:
                segment_len += 1
            else:
                if segment_date is not None:
                    sedentary_longest[segment_date] = max(
                        sedentary_longest.get(segment_date, 0), segment_len
                    )
                segment_date, segment_len = d, 1
        if segment_date is not None:
            sedentary_longest[segment_date] = max(
                sedentary_longest.get(segment_date, 0), segment_len
            )

    for idx in sorted(minutes):
        is_non_sleep_sedentary = (
            categories.get(idx) == "sedentary" and not minutes[idx].in_sleep
        )
        if is_non_sleep_sedentary and (
            not sedentary_run or idx == sedentary_run[-1] + 1
        ):
            sedentary_run.append(idx)
        else:
            _flush_sedentary(sedentary_run)
            sedentary_run = [idx] if is_non_sleep_sedentary else []
    _flush_sedentary(sedentary_run)

    out: dict[str, dict[str, object]] = {}
    for idx in sorted(minutes):
        minute = minutes[idx]
        date_str = _local_date_str(idx * _EPOCH60_MS, tz_offset_min)
        entry = out.setdefault(
            date_str,
            {
                "activity_min": 0,
                "sedentary_min": 0,
                "light_min": 0,
                "moderate_min": 0,
                "vigorous_min": 0,
                "acc_min": 0,
                "body_steps": 0,
                "steps_reboot_resets": 0,
                "cadence_values": [],
                "mvpa_bout_min": 0,
                "sedentary_bout_min": 0,
            },
        )
        assert isinstance(entry, dict)
        if minute.acc_n > 0:
            entry["acc_min"] = int(entry["acc_min"]) + 1
            cat = categories.get(idx)
            if cat is not None:
                if not (cat == "sedentary" and minute.in_sleep):
                    entry[f"{cat}_min"] = int(entry[f"{cat}_min"]) + 1
                if cat in ("moderate", "vigorous"):
                    entry["activity_min"] = int(entry["activity_min"]) + 1
        entry["body_steps"] = int(entry["body_steps"]) + minute.steps
        entry["steps_reboot_resets"] = int(entry["steps_reboot_resets"]) + (
            minute.reboot_resets
        )
        if idx in cadence_by_idx and minute.steps > 0 and cadence_by_idx[idx] > 0:
            cast_vals = entry["cadence_values"]
            assert isinstance(cast_vals, list)
            cast_vals.append(cadence_by_idx[idx])
        entry["mvpa_bout_min"] = int(entry["mvpa_bout_min"]) + mvpa_bout_credit.get(
            idx, 0
        )
        entry["sedentary_bout_min"] = int(entry["sedentary_bout_min"]) + (
            sedentary_credit.get(idx, 0)
        )

    result: dict[str, dict[str, object]] = {}
    for date_str, entry in out.items():
        cadence_values = entry.pop("cadence_values")
        entry["cadence_steps_min"] = (
            round(float(statistics.median(cadence_values)), 4)
            if isinstance(cadence_values, list) and cadence_values
            else None
        )
        entry["sedentary_longest_bout_min"] = sedentary_longest.get(date_str, 0)
        result[date_str] = entry
    return result


# ---------------------------------------------------------------------------
# Cardiac gating (FFT/autocorrelation consensus, accel RMS, RMSSD gate)
# ---------------------------------------------------------------------------


def _decimate(values: list[float], target_fs: float, fs_hz: float) -> tuple[list[float], float]:
    if fs_hz <= target_fs or len(values) < 2:
        return list(values), float(fs_hz)
    step = max(1, round(fs_hz / target_fs))
    return list(values[::step]), fs_hz / step


def _fft_inplace(a: list[complex]) -> list[complex]:
    """Iterative radix-2 FFT (len(a) must be a power of two)."""
    n = len(a)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j |= bit
        if i < j:
            a[i], a[j] = a[j], a[i]
    length = 2
    while length <= n:
        ang = -2.0 * math.pi / length
        wlen = complex(math.cos(ang), math.sin(ang))
        for i in range(0, n, length):
            w = 1.0 + 0.0j
            half = length // 2
            for k in range(half):
                u = a[i + k]
                v = a[i + k + half] * w
                a[i + k] = u + v
                a[i + k + half] = u - v
                w *= wlen
        length <<= 1
    return a


def fft_hr_bpm(filtered: list[float], fs_hz: float) -> float | None:
    """Spectral-peak HR (40..180 bpm) of a filtered PPG burst, FFT consensus leg."""
    if not filtered or fs_hz <= 0 or not all(math.isfinite(v) for v in filtered[:8]):
        return None
    sig, fs2 = _decimate([float(v) for v in filtered], 25.0, float(fs_hz))
    if len(sig) < 32:
        return None
    mean = sum(sig) / len(sig)
    windowed = [
        (v - mean) * (0.5 - 0.5 * math.cos(2 * math.pi * i / (len(sig) - 1)))
        for i, v in enumerate(sig)
    ]
    nfft = 1024
    while nfft < len(windowed):
        nfft <<= 1
    spectrum = _fft_inplace(
        [complex(v, 0.0) for v in windowed] + [0.0j] * (nfft - len(windowed))
    )
    lo_hz, hi_hz = HR_MIN_BPM / 60.0, HR_MAX_BPM / 60.0
    best_bin: int | None = None
    best_mag = -1.0
    for k in range(1, nfft // 2):
        freq = k * fs2 / nfft
        if freq < lo_hz or freq > hi_hz:
            continue
        mag = abs(spectrum[k])
        if mag > best_mag:
            best_mag = mag
            best_bin = k
    if best_bin is None or best_mag <= 0:
        return None
    offset = 0.0
    if 0 < best_bin < nfft // 2 - 1:
        a_mag = abs(spectrum[best_bin - 1])
        b_mag = abs(spectrum[best_bin])
        c_mag = abs(spectrum[best_bin + 1])
        denom = a_mag - 2 * b_mag + c_mag
        if denom != 0:
            offset = 0.5 * (a_mag - c_mag) / denom
            offset = max(-0.5, min(0.5, offset))
    return round((best_bin + offset) * fs2 / nfft * 60.0, 4)


def autocorr_hr_bpm(filtered: list[float], fs_hz: float) -> float | None:
    """Autocorrelation-peak HR (40..180 bpm), consensus second leg.

    Picks the smallest lag local peak reaching >= 90% of the global peak
    (avoiding the double-period lag at high HR), with parabolic refinement.
    """
    if not filtered or fs_hz <= 0:
        return None
    sig, fs2 = _decimate([float(v) for v in filtered], 50.0, float(fs_hz))
    if len(sig) < 32:
        return None
    mean = sum(sig) / len(sig)
    x = [v - mean for v in sig]
    min_lag = max(1, math.floor((60.0 / HR_MAX_BPM) * fs2))
    max_lag = min(len(x) - 2, math.ceil((60.0 / HR_MIN_BPM) * fs2))
    if max_lag <= min_lag:
        return None
    prefix_sq = [0.0]
    for v in x:
        prefix_sq.append(prefix_sq[-1] + v * v)

    def _corr(lag: int) -> float:
        num = 0.0
        for i in range(len(x) - lag):
            num += x[i] * x[i + lag]
        left = prefix_sq[len(x) - lag]
        right = prefix_sq[len(x)] - prefix_sq[lag]
        denom = math.sqrt(left * right)
        return num / denom if denom > 0 else 0.0

    corrs = {lag: _corr(lag) for lag in range(min_lag, max_lag + 1)}
    best_lag = max(corrs, key=lambda lag: corrs[lag])
    best_corr = corrs[best_lag]
    if best_corr <= 0.05:
        return None
    chosen = best_lag
    for lag in range(min_lag, max_lag + 1):
        prev_corr = corrs.get(lag - 1, -math.inf)
        next_corr = corrs.get(lag + 1, -math.inf)
        if corrs[lag] >= prev_corr and corrs[lag] >= next_corr and corrs[lag] >= 0.9 * best_corr:
            chosen = lag
            break
    offset = 0.0
    if chosen - 1 in corrs and chosen + 1 in corrs:
        a_v, b_v, c_v = corrs[chosen - 1], corrs[chosen], corrs[chosen + 1]
        denom = a_v - 2 * b_v + c_v
        if denom != 0:
            offset = max(-0.5, min(0.5, 0.5 * (a_v - c_v) / denom))
    period_s = (chosen + offset) / fs2
    if period_s <= 0:
        return None
    return round(60.0 / period_s, 4)


def _is_stationary_high_hr(
    *,
    hr_bpm: float | None,
    acc_rms_g: float | None,
    acc_enmo_mg: float | None,
) -> bool:
    """Stationary high-HR artifact predicate (see ``STATIONARY_HIGH_HR_BPM``).

    True only when HR is known and > 120 bpm and *both* accel stats are
    known and below their stillness thresholds. Missing accel evidence
    never triggers the gate.
    """
    return bool(
        hr_bpm is not None
        and float(hr_bpm) > STATIONARY_HIGH_HR_BPM
        and acc_rms_g is not None
        and float(acc_rms_g) < STATIONARY_MAX_ACC_RMS_G
        and acc_enmo_mg is not None
        and float(acc_enmo_mg) < STATIONARY_MAX_ENMO_MG
    )


def gate_cardiac_burst(
    *,
    hr_bpm: float | None,
    hrv_rmssd_ms: float | None = None,
    hrv_sdnn_ms: float | None = None,
    ibi_count: int = 0,
    ibi_count_raw: int = 0,
    ppg_sqi: float | None = None,
    fft_hr: float | None = None,
    autocorr_hr: float | None = None,
    acc_rms_g: float | None = None,
    acc_enmo_mg: float | None = None,
    hw_hr_bpm: float | None = None,
) -> dict[str, object]:
    """Quality gate for one PPG burst (frozen Task 6 parameters).

    Tiers: ``pass`` / ``low`` / ``reject`` with machine-readable reasons.
    Accel RMS above ``ACC_RMS_REJECT_G`` rejects (the desk-motion artifact
    class: periodic accel churn driving a false ~157 bpm). FFT vs
    autocorrelation disagreement > 5 bpm or hardware-HR divergence > 15 bpm
    demote to ``low``. The stationary high-HR artifact gate (see
    ``STATIONARY_HIGH_HR_BPM``) rejects HR > 120 bpm with a perfectly still
    wrist and wins over ``low``. Gated HR/HRV fields are null unless the
    tier is ``pass`` -- a ``low``/``reject`` burst's raw values are preserved
    by the caller in ``*_raw`` fields only. RMSSD (and the kept SDNN field,
    gated identically -- never an SDNN-as-5-min claim, never LF/HF) is
    *reported* only on a ``pass`` burst with >= 15 IBIs after correction,
    < 20% corrected/removed and HR 40..180; otherwise the gated value is
    null with a reason.
    """
    raw = int(ibi_count_raw or 0)
    valid = int(ibi_count or 0)
    corrected_fraction = (
        round(max(0.0, (raw - valid) / raw), 4) if raw > 0 else 0.0
    )
    reasons: list[str] = []
    reject = False
    low = False
    if hr_bpm is None:
        reasons.append("no_hr_estimate")
        reject = True
    elif not (HR_MIN_BPM <= float(hr_bpm) <= HR_MAX_BPM):
        reasons.append("hr_out_of_range_40_180")
        reject = True
    if _is_stationary_high_hr(
        hr_bpm=hr_bpm, acc_rms_g=acc_rms_g, acc_enmo_mg=acc_enmo_mg
    ):
        # Reject wins over 'low': even a consensus-disagreeing burst is an
        # artifact record, never a trusted (or merely demoted) reading.
        reasons.append("stationary_high_hr")
        reject = True
    if acc_rms_g is not None:
        if acc_rms_g > ACC_RMS_REJECT_G:
            reasons.append("accel_rms_high")
            reject = True
        elif acc_rms_g > ACC_RMS_LOW_G:
            reasons.append("accel_rms_elevated")
            low = True
    if (
        fft_hr is not None
        and autocorr_hr is not None
        and abs(float(fft_hr) - float(autocorr_hr)) > FFT_AUTOCORR_MAX_DIFF_BPM
    ):
        lo, hi = sorted((float(fft_hr), float(autocorr_hr)))
        octave_resolved = (
            hr_bpm is not None
            and acc_rms_g is not None
            and acc_rms_g < 0.05
            and ppg_sqi is not None
            and ppg_sqi >= 0.7
            and corrected_fraction < 0.1
            and lo > 0
            and abs(hi - 2.0 * lo) <= max(8.0, 0.08 * hi)
            and abs(float(hr_bpm) - hi) <= FFT_AUTOCORR_MAX_DIFF_BPM
            and (
                hw_hr_bpm is None
                or abs(float(hw_hr_bpm) - float(hr_bpm)) <= HW_HR_DIVERGENCE_BPM
            )
        )
        if octave_resolved:
            reasons.append("fft_autocorr_2x_octave_resolved")
        else:
            reasons.append("fft_autocorr_disagreement_gt_5bpm")
            low = True
    if hw_hr_bpm is not None and hr_bpm is not None:
        divergence = abs(float(hw_hr_bpm) - float(hr_bpm))
        if divergence > HW_HR_DIVERGENCE_REJECT_BPM:
            reasons.append("hw_hr_divergence_gt_30bpm")
            reject = True
        elif divergence > HW_HR_DIVERGENCE_BPM:
            reasons.append("hw_hr_divergence_gt_15bpm")
            low = True
    if ppg_sqi is not None:
        if ppg_sqi < PPG_SQI_REJECT:
            reasons.append("low_ppg_sqi")
            reject = True
        elif ppg_sqi < PPG_SQI_LOW:
            reasons.append("low_ppg_sqi")
            low = True
    if valid < RMSSD_MIN_IBIS:
        reasons.append("insufficient_ibi_for_rmssd")
        low = True
    if corrected_fraction >= RMSSD_MAX_CORRECTED_FRACTION:
        reasons.append("excessive_ibi_correction")
        low = True

    tier = "reject" if reject else ("low" if low else "pass")

    rmssd_reasons: list[str] = []
    if hrv_rmssd_ms is None:
        rmssd_reasons.append("no_rmssd_estimate")
    if valid < RMSSD_MIN_IBIS:
        rmssd_reasons.append("insufficient_ibi_lt_15")
    if corrected_fraction >= RMSSD_MAX_CORRECTED_FRACTION:
        rmssd_reasons.append("corrected_fraction_ge_20pct")
    if hr_bpm is None or not (HR_MIN_BPM <= float(hr_bpm) <= HR_MAX_BPM):
        rmssd_reasons.append("hr_out_of_range_40_180")
    if tier == "reject":
        rmssd_reasons.append("burst_rejected")
    elif tier != "pass":
        # Gated fields are pass-only: a 'low' burst never reports gated
        # HR/HRV, even when its IBI/RMSSD arithmetic is otherwise usable.
        rmssd_reasons.append("burst_low_quality")
    rmssd_ok = tier == "pass" and not rmssd_reasons and hrv_rmssd_ms is not None

    return {
        "quality_tier": tier,
        "quality_reasons": reasons,
        "corrected_fraction": corrected_fraction,
        "acc_rms_g": _round(acc_rms_g),
        "acc_enmo_mg": _round(acc_enmo_mg),
        "fft_hr_bpm": _round(fft_hr),
        "autocorr_hr_bpm": _round(autocorr_hr),
        "hw_hr_bpm": _round(hw_hr_bpm),
        # Pass-only gated semantics: raw values live in the caller's *_raw
        # fields; 'low' bursts carry no trusted HR/HRV here.
        "hr_bpm_gated": hr_bpm if tier == "pass" else None,
        "hrv_rmssd_ms_gated": round(float(hrv_rmssd_ms), 4) if rmssd_ok else None,
        "hrv_sdnn_ms_gated": (
            round(float(hrv_sdnn_ms), 4)
            if rmssd_ok and hrv_sdnn_ms is not None
            else None
        ),
        "rmssd_reasons": rmssd_reasons,
    }


def weighted_median(pairs: list[tuple[float, float]]) -> float | None:
    """Weighted median of (value, weight) pairs; None when empty."""
    clean = [(float(v), float(w)) for v, w in pairs if w > 0 and math.isfinite(v)]
    if not clean:
        return None
    clean.sort(key=lambda item: item[0])
    total = sum(w for _, w in clean)
    threshold = total / 2.0
    running = 0.0
    for value, weight in clean:
        running += weight
        if running >= threshold:
            return value
    return clean[-1][0]


def _burst_tier(burst: dict) -> str:
    merge = burst.get("merge_json") if isinstance(burst, dict) else None
    if isinstance(merge, dict) and merge.get("quality_tier"):
        return str(merge["quality_tier"])
    if isinstance(burst, dict) and burst.get("quality_tier"):
        return str(burst["quality_tier"])
    # Backfilled pre-Task-6 rows: no tier recorded -> treated as pass.
    return "pass"


def _burst_acc_rms(burst: dict) -> float | None:
    merge = burst.get("merge_json") or {}
    if isinstance(merge, dict) and merge.get("acc_rms_g") is not None:
        return float(merge["acc_rms_g"])
    if burst.get("acc_rms_g") is not None:
        return float(burst["acc_rms_g"])
    return None


def _burst_acc_enmo(burst: dict) -> float | None:
    """Recorded mean ENMO (mg) over the burst span, when the row carries it.

    Burst rows built by ``_to_burst_rows`` store it in ``merge_json`` (the
    pooled 5 s-bucket mean over the burst span); pre-gating rows have
    neither field and yield ``None``.
    """
    merge = burst.get("merge_json") or {}
    if isinstance(merge, dict) and merge.get("acc_enmo_mg") is not None:
        return float(merge["acc_enmo_mg"])
    if burst.get("acc_enmo_mg") is not None:
        return float(burst["acc_enmo_mg"])
    return None


def _burst_is_stationary_high_hr(burst: dict) -> bool:
    """Stored-row re-check of the stationary high-HR artifact predicate.

    Uses the raw HR when recorded (the reading that triggered the artifact
    class), else the gated/top-level HR, with the recorded accel stats.
    Fresh rows are already rejected by ``gate_cardiac_burst``; this guards
    recomputes over rows stored before that gate existed.
    """
    merge = burst.get("merge_json") if isinstance(burst, dict) else None
    hr: float | None = None
    if isinstance(merge, dict):
        for key in ("hr_bpm_raw", "hr_bpm_gated"):
            if merge.get(key) is not None:
                hr = float(merge[key])
                break
    if hr is None and isinstance(burst, dict) and burst.get("hr_bpm") is not None:
        hr = float(burst["hr_bpm"])
    return _is_stationary_high_hr(
        hr_bpm=hr,
        acc_rms_g=_burst_acc_rms(burst),
        acc_enmo_mg=_burst_acc_enmo(burst),
    )


def _burst_hr_value(burst: dict) -> float | None:
    """Trusted HR for a burst row: the gated value for tiered rows.

    Tiered rows (``merge_json`` carries ``hr_bpm_gated``) report that field
    -- null for low/reject bursts -- instead of a possibly leaked top-level
    HR. Legacy rows without a gated field fall back to the top-level HR,
    then the gated field, preserving pre-gating behaviour. Tier filtering
    itself is the caller's job (see ``_burst_tier``).
    """
    merge = burst.get("merge_json") if isinstance(burst, dict) else None
    if isinstance(merge, dict) and "hr_bpm_gated" in merge and (
        merge.get("quality_tier") is not None or burst.get("quality_tier") is not None
    ):
        gated = merge.get("hr_bpm_gated")
        return float(gated) if gated is not None else None
    hr = burst.get("hr_bpm") if isinstance(burst, dict) else None
    if hr is None and isinstance(merge, dict):
        hr = merge.get("hr_bpm_gated")
    return float(hr) if hr is not None else None


def _epoch_enmo_between(
    epochs: list[Epoch], start_utc_ms: float, end_utc_ms: float
) -> float | None:
    """Sample-weighted mean ENMO of epochs overlapping ``[start, end)``."""
    total = 0.0
    weight = 0
    for epoch in epochs:
        if epoch.enmo_mean_mg is None or epoch.acc_count <= 0:
            continue
        if (
            epoch.start_utc_ms < end_utc_ms
            and epoch.start_utc_ms + _EPOCH30_MS > start_utc_ms
        ):
            total += epoch.enmo_mean_mg * epoch.acc_count
            weight += epoch.acc_count
    return total / weight if weight else None


def resting_hr_from_bursts(
    bursts: list[dict], epochs: list[Epoch] | None = None
) -> tuple[float | None, int]:
    """Resting HR: median HR of quality-passed bursts in the lowest RMS quartile.

    Passing (tier ``pass``) is necessary but not sufficient: the burst must
    also overlap low-activity epochs -- mean ENMO strictly below
    ``RESTING_HR_MAX_ENMO_MG`` (110 mg) over its span. The recorded
    ``acc_enmo_mg`` is used when present; otherwise, when ``epochs`` are
    supplied (the ``compute_body_by_date`` path), the mean ENMO of the
    overlapping epochs is computed directly. Bursts with no ENMO evidence
    at all (pre-gating rows) keep the historical pass-only behaviour. When
    no burst qualifies, the estimate is ``None`` with ``n == 0`` -- there is
    no hardware-HR or session-summary fallback for this field (those
    aggregates are reported separately, e.g. ``hw_hr_mean_bpm``, and are
    never consulted here). The stationary high-HR predicate is also
    re-checked against recorded accel stats so rows stored before that
    gate existed cannot leak a still-wrist tachycardia artifact in.

    Residual limitation: mean ENMO cannot exclude periodic motion that
    oscillates around 1 g (low mean ENMO, high RMS variance). That class
    is excluded here by the tier='pass' requirement instead -- the cardiac
    gate demotes RMS > 0.08 g to 'low' and rejects > 0.20 g -- but motion
    with RMS <= 0.08 g would pass both guards and could still contaminate
    the estimate.
    """
    passed: list[tuple[dict, float]] = []
    for burst in bursts:
        if _burst_tier(burst) != "pass":
            continue
        hr = _burst_hr_value(burst)
        if hr is None:
            continue
        if _burst_is_stationary_high_hr(burst):
            continue
        enmo_mg = _burst_acc_enmo(burst)
        if enmo_mg is None and epochs:
            start = burst.get("start_utc_ms")
            if start is not None:
                end = burst.get("end_utc_ms")
                end_ms = float(end) if end is not None else float(start) + _EPOCH30_MS
                enmo_mg = _epoch_enmo_between(epochs, float(start), end_ms)
        if enmo_mg is not None and enmo_mg >= RESTING_HR_MAX_ENMO_MG:
            continue
        passed.append((burst, hr))
    if not passed:
        return None, 0
    ordered = sorted(
        passed,
        key=lambda item: (
            _burst_acc_rms(item[0]) is None,
            _burst_acc_rms(item[0]) if _burst_acc_rms(item[0]) is not None else 0.0,
        ),
    )
    n_quartile = max(1, math.ceil(len(ordered) / 4))
    selected = ordered[:n_quartile]
    hrs = [hr for _burst, hr in selected]
    if not hrs:
        return None, 0
    return round(float(statistics.median(hrs)), 4), len(hrs)


def nightly_log_rmssd_from_bursts(
    bursts: list[dict], start_utc_ms: float, end_utc_ms: float
) -> tuple[float | None, int, float | None]:
    """Nightly log-RMSSD: quality-weighted median log-RMSSD, >= 3 passing bursts.

    Only tier-``pass`` bursts contribute, using their gated RMSSD (null for
    low/reject bursts, including rows stored before gated semantics were
    pass-only -- the tier check excludes those regardless of the stored
    gated value). Weights are the per-burst PPG SQI clamped to a small
    floor. Returns ``(log_rmssd, n, rmssd_ms)``; nulls when fewer than 3
    bursts pass.
    """
    pairs: list[tuple[float, float]] = []
    for burst in bursts:
        start = burst.get("start_utc_ms")
        if start is None or not (start_utc_ms <= float(start) < end_utc_ms):
            continue
        if _burst_tier(burst) != "pass":
            continue
        if _burst_is_stationary_high_hr(burst):
            continue
        merge = burst.get("merge_json") or {}
        rmssd = None
        if isinstance(merge, dict) and "hrv_rmssd_ms_gated" in merge:
            # Gated field is authoritative for tiered rows (null unless the
            # burst passed); never fall back to a stored top-level value.
            gated = merge.get("hrv_rmssd_ms_gated")
            rmssd = float(gated) if gated is not None else None
        else:
            # Pre-gating rows: the stored burst RMSSD is the gated value.
            rmssd = burst.get("hrv_rmssd_ms")
        if rmssd is None or float(rmssd) <= 0:
            continue
        sqi = burst.get("ppg_sqi")
        weight = max(0.05, float(sqi)) if sqi is not None else 1.0
        pairs.append((math.log(float(rmssd)), weight))
    if len(pairs) < 3:
        return None, len(pairs), None
    log_value = weighted_median(pairs)
    if log_value is None:
        return None, len(pairs), None
    return round(log_value, 4), len(pairs), round(math.exp(log_value), 4)


def compute_body_by_date(
    epochs: list[Epoch],
    *,
    tz_offset_min: int,
    bursts: list[dict] | None = None,
    markers: list[Any] | None = None,
    solo_hr_samples: list[tuple[float, float]] | None = None,
    light_samples: list[tuple[float, float]] | None = None,
    pressure_samples: list[tuple[float, float]] | None = None,
    session_end_utc_ms: float | None = None,
) -> dict[str, dict[str, object]]:
    """Merge sleep (wake-date) + activity (calendar-date) + cardiac per-date fields.

    Every date in the union gets the full field set with ``None`` metrics
    where not applicable; sleep-only dates are wake dates whose 18:00-14:00
    search window overlapped the timeline. ``bursts`` are DB-ready burst
    rows (or metrics with ``merge_json`` quality entries) used for resting
    HR (calendar date of burst start) and nightly log-RMSSD (bursts inside
    the scored sleep period, attributed to its wake date). Body-v5 adds
    per-date light/pressure/solo-HR analytics and lifestyle ``tags``.
    """
    sleep_by_date = detect_sleep_by_wake_date(
        epochs,
        tz_offset_min,
        light_samples=light_samples,
        session_end_utc_ms=session_end_utc_ms,
    )
    activity = activity_by_date(
        epochs, tz_offset_min, sleep_by_wake_date=sleep_by_date
    )
    burst_list = list(bursts or [])
    tags_by_date = lifestyle_tags_by_date(markers, tz_offset_min)
    light_result = analyze_light_samples(
        light_samples,
        tz_offset_min=tz_offset_min,
        session_end_utc_ms=session_end_utc_ms,
        exclude_intervals=_known_off_intervals(epochs),
    )
    pressure_result = analyze_pressure_samples(
        pressure_samples, tz_offset_min=tz_offset_min
    )

    clean_solo = _clean_solo_hr_samples(solo_hr_samples)
    solo_summary = summarize_solo_hr(clean_solo)
    solo_samples_by_date: dict[str, list[tuple[float, float]]] = {}
    for t_ms, bpm in clean_solo:
        solo_samples_by_date.setdefault(
            _local_date_str(t_ms, tz_offset_min), []
        ).append((t_ms, bpm))
    solo_by_date: dict[str, dict[str, object]] = {}
    solo_bursts_by_date: dict[str, list[dict[str, Any]]] = {}
    for burst in solo_summary["bursts"]:
        solo_bursts_by_date.setdefault(
            _local_date_str(float(burst["start_utc_ms"]), tz_offset_min), []
        ).append(burst)
    for date_str in set(solo_samples_by_date) | set(solo_bursts_by_date):
        day_summary = summarize_solo_hr(
            solo_samples_by_date.get(date_str, [])
        )
        solo_by_date[date_str] = {
            "solo_hr_bpm_median": day_summary["median_bpm"],
            "solo_hr_sample_count": day_summary["count"],
            "solo_hr_bpm_min": day_summary["min_bpm"],
            "solo_hr_bpm_max": day_summary["max_bpm"],
            "ppg_vs_pah_hr_mae_bpm": ppg_vs_pah_hr_mae(
                solo_bursts_by_date.get(date_str, []), burst_list
            ),
        }

    resting_by_date: dict[str, tuple[float | None, int]] = {}
    dates_with_bursts: set[str] = set()
    for burst in burst_list:
        start = burst.get("start_utc_ms")
        if start is not None:
            dates_with_bursts.add(_local_date_str(float(start), tz_offset_min))
    for date_str in dates_with_bursts:
        day_bursts = [
            b
            for b in burst_list
            if b.get("start_utc_ms") is not None
            and _local_date_str(float(b["start_utc_ms"]), tz_offset_min) == date_str
        ]
        resting_by_date[date_str] = resting_hr_from_bursts(day_bursts, epochs=epochs)

    nightly_by_date: dict[str, tuple[float | None, int, float | None]] = {}
    for date_str, sleep in sleep_by_date.items():
        onset = sleep.get("sleep_onset_utc_ms")
        wake = sleep.get("sleep_wake_utc_ms")
        if onset is not None and wake is not None:
            nightly_by_date[date_str] = nightly_log_rmssd_from_bursts(
                burst_list, float(onset), float(wake)
            )

    all_dates = (
        set(sleep_by_date)
        | set(activity)
        | dates_with_bursts
        | set(tags_by_date)
        | set(light_result["by_date"])
        | set(pressure_result["by_date"])
        | set(solo_by_date)
    )
    out: dict[str, dict[str, object]] = {}
    for date_str in sorted(all_dates):
        entry: dict[str, object] = {"local_date": date_str}
        sleep = sleep_by_date.get(date_str)
        if sleep is not None:
            entry.update(sleep)
        else:
            entry.update(_empty_sleep("none", "no_sleep_window"))
        act = activity.get(date_str)
        if act is not None:
            entry.update(act)
        else:
            entry.update(
                {
                    "activity_min": None,
                    "sedentary_min": None,
                    "light_min": None,
                    "moderate_min": None,
                    "vigorous_min": None,
                    "acc_min": None,
                    "body_steps": None,
                    "steps_reboot_resets": 0,
                    "cadence_steps_min": None,
                    "mvpa_bout_min": None,
                    "sedentary_bout_min": None,
                    "sedentary_longest_bout_min": None,
                }
            )
        light_day = light_result["by_date"].get(date_str)
        entry["daylight_min"] = (
            light_day["daylight_min"] if light_day is not None else None
        )
        entry["dark_windows"] = (
            light_day["dark_windows"] if light_day is not None else None
        )
        pressure_day = pressure_result["by_date"].get(date_str)
        entry["floors_est"] = (
            pressure_day["floors_est"] if pressure_day is not None else None
        )
        entry["elevation_gain_m"] = (
            pressure_day["elevation_gain_m"] if pressure_day is not None else None
        )
        entry["elevation_loss_m"] = (
            pressure_day["elevation_loss_m"] if pressure_day is not None else None
        )
        entry["pressure_hpa_median"] = (
            pressure_day["pressure_hpa_median"]
            if pressure_day is not None
            else None
        )
        solo_day = solo_by_date.get(date_str, {})
        entry["solo_hr_bpm_median"] = solo_day.get("solo_hr_bpm_median")
        entry["solo_hr_sample_count"] = int(
            solo_day.get("solo_hr_sample_count") or 0
        )
        entry["solo_hr_bpm_min"] = solo_day.get("solo_hr_bpm_min")
        entry["solo_hr_bpm_max"] = solo_day.get("solo_hr_bpm_max")
        entry["ppg_vs_pah_hr_mae_bpm"] = solo_day.get("ppg_vs_pah_hr_mae_bpm")
        entry["tags"] = tags_by_date.get(date_str, {})
        resting_hr, resting_n = resting_by_date.get(date_str, (None, 0))
        entry["resting_hr_bpm"] = resting_hr
        entry["resting_hr_n"] = resting_n
        log_rmssd, nightly_n, nightly_ms = nightly_by_date.get(
            date_str, (None, 0, None)
        )
        entry["nightly_log_rmssd"] = log_rmssd
        entry["nightly_rmssd_ms"] = nightly_ms
        entry["nightly_n"] = nightly_n
        entry["algorithm_version"] = ALGORITHM_VERSION
        out[date_str] = entry
    return out


def body_summary_dict(body_by_date: dict[str, dict[str, object]]) -> dict[str, Any]:
    """Session-summary ``body`` payload: per-date fields plus keyed subsets."""
    sleep_by_date: dict[str, dict[str, object]] = {}
    for date_str, entry in body_by_date.items():
        sleep_by_date[date_str] = {
            key: entry.get(key)
            for key in (
                "sleep_tst_min",
                "sleep_spt_min",
                "sleep_efficiency",
                "waso_min",
                "awakenings",
                "sleep_onset_local",
                "sleep_wake_local",
                "sleep_midpoint_local",
                "sleep_validity",
                "sleep_reason",
                "sleep_onset_utc_ms",
                "sleep_wake_utc_ms",
                "light_confirmed_sleep",
                "lights_out_utc_ms",
                "lights_on_utc_ms",
            )
        }
    latest_sleep: dict[str, object] | None = None
    for date_str in sorted(sleep_by_date, reverse=True):
        if sleep_by_date[date_str].get("sleep_tst_min") is not None:
            latest_sleep = {"local_date": date_str, **sleep_by_date[date_str]}
            break
    return {
        "algorithm_version": ALGORITHM_VERSION,
        "by_date": body_by_date,
        "sleep_by_wake_date": sleep_by_date,
        "latest_sleep": latest_sleep,
    }

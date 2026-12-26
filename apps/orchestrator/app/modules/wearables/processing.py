"""Server-side DSP, PPG pulse/HRV estimation, motion artifact & chart series builder."""

from __future__ import annotations

import gzip
import hashlib
import itertools
import json
import logging
import math
import sqlite3
import statistics
import zlib
from array import array
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.modules.wearables.repo import WearableChunkRepo, WearableSessionRepo
from app.modules.wearables.body import (
    ACC_RMS_REJECT_G,
    FUSION_MARKER_PAUSE_CODES,
    FUSION_MARKER_RESUME_CODES,
    SLEEP_INTERNAL_OFF_GAP_MAX_MIN,
    EpochAccumulator,
    _fft_inplace,
    _known_off_intervals,
    _merge_spans,
    _subtract_spans,
    analyze_light_samples,
    analyze_pressure_samples,
    autocorr_hr_bpm,
    body_summary_dict,
    compute_body_by_date,
    fft_hr_bpm,
    fusion_marker_intervals,
    gate_cardiac_burst,
    marker_label,
    ppg_vs_pah_hr_mae,
    summarize_solo_hr,
)
from app.modules.wearables.body import (
    ALGORITHM_VERSION as BODY_ALGORITHM_VERSION,
)
from app.modules.wearables.store import WearablesStore

logger = logging.getLogger(__name__)


def _moving_avg(values: list[float], half_win: int) -> list[float]:
    n = len(values)
    if n == 0 or half_win <= 0:
        return list(values)
    prefix = [0.0] * (n + 1)
    for i, v in enumerate(values):
        prefix[i + 1] = prefix[i] + v
    out = [0.0] * n
    for i in range(n):
        lo = max(0, i - half_win)
        hi = min(n, i + half_win + 1)
        out[i] = (prefix[hi] - prefix[lo]) / (hi - lo)
    return out


def _downsample_xy(
    times_s: list[float], vals: list[float], max_points: int = 360
) -> list[list[float]]:
    n = min(len(times_s), len(vals))
    if n == 0:
        return []
    if n <= max_points:
        return [[round(times_s[i], 3), round(vals[i], 4)] for i in range(n)]
    step = n / max_points
    out: list[list[float]] = []
    idx = 0.0
    while int(idx) < n and len(out) < max_points:
        i = int(idx)
        out.append([round(times_s[i], 3), round(vals[i], 4)])
        idx += step
    return out


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


#: Plausible optical PPG sampling rates; anything outside is a timestamp artifact.
MIN_PPG_FS_HZ = 1.0
MAX_PPG_FS_HZ = 250.0
#: Fragments shorter than this are detected as bursts but not analyzed for HR/HRV.
MIN_BURST_SAMPLES = 60
#: A timestamp jump larger than this separates duty-cycled optical bursts.
BURST_GAP_S = 2.0

#: Version stamped on burst/daily rollup rows (Task 5).
ROLLUP_PIPELINE_VER = "rollup-v1"

#: ENMO (in mg) at or above this mean level makes a minute "active" (Migueles
#: wrist moderate threshold, cheap per-minute form used by the rollups).
ENMO_ACTIVE_MG = 110.0
_G_MG = 1000.0 / 9.80665  # m/s^2 -> mg

#: Maximum seconds a single off-body reading's state is held (30 min,
#: aligned with ``SLEEP_INTERNAL_OFF_GAP_MAX_MIN`` in body.py). Past the
#: cap the state is unknown -- known/worn seconds stop accruing -- instead
#: of extrapolating one sparse reading across a multi-hour gap (including
#: the tail hold from the last reading to the session end).
OFFBODY_STATE_HOLD_MAX_SEC = SLEEP_INTERNAL_OFF_GAP_MAX_MIN * 60.0


def _capped_hold_end_s(start_s: float, end_s: float) -> float:
    """End of a held off-body state interval, capped at the hold maximum."""
    return min(end_s, start_s + OFFBODY_STATE_HOLD_MAX_SEC)


def _feed_epoch_known_interval(
    epoch_acc: EpochAccumulator,
    anchor_utc_ms: int,
    start_s: float,
    end_s: float,
    *,
    worn: bool,
) -> None:
    """Feed one held off-body interval (seconds, session-relative).

    Known always; worn additionally when the held reading was on-body.
    This is the existing offbody feeding pattern (a worn span is fed as
    both a known and a worn interval), kept identical here and for
    fusion-marker intervals in ``_feed_fusion_marker_intervals``.
    """
    start_ms = anchor_utc_ms + start_s * 1000.0
    end_ms = anchor_utc_ms + end_s * 1000.0
    epoch_acc.add_known_interval(start_ms, end_ms)
    if worn:
        epoch_acc.add_worn_interval(start_ms, end_ms)


def _feed_fusion_marker_intervals(
    epoch_acc: EpochAccumulator,
    markers: list[tuple[float, float]],
    end_utc_ms: float | None,
) -> None:
    """Feed fusion-marker wear intervals (bounded ones uncapped).

    Intervals bracketed by pause/resume markers are on-watch state-machine
    truth, not a held sparse reading, so the offbody hold cap does not
    truncate them; only the trailing open interval is closed by the
    caller at a capped end (see ``_fusion_tail_end_ms``).
    """
    for start_ms, end_ms, worn in fusion_marker_intervals(markers, end_utc_ms):
        # Authoritative: marker brackets are on-watch state-machine truth
        # and override held off-body readings where spans overlap.
        epoch_acc.add_known_interval(start_ms, end_ms, authoritative=True)
        if worn:
            epoch_acc.add_worn_interval(start_ms, end_ms, authoritative=True)


def _fusion_tail_end_ms(
    markers: list[tuple[float, float]], session_end_utc_ms: float | None
) -> float | None:
    """Capped closing end for the trailing fusion-marker interval."""
    if session_end_utc_ms is None:
        return None
    state_times = [
        t_ms
        for t_ms, code in markers
        if code in FUSION_MARKER_PAUSE_CODES or code in FUSION_MARKER_RESUME_CODES
    ]
    if not state_times:
        return None
    return min(
        session_end_utc_ms,
        max(state_times) + OFFBODY_STATE_HOLD_MAX_SEC * 1000.0,
    )


def _gated_session_hr_bpm_est(burst_rows: list[dict[str, Any]]) -> float | None:
    """Session HR from tier-pass bursts only (median of gated HRs).

    Gated-out (low/reject) bursts and the hardware-HR stream never produce
    a plausible session ``hr_bpm_est``; with no tier-pass burst the result
    is ``None``. Raw values remain available in ``hr_bpm_est_ppg_raw``,
    ``hw_hr_median_bpm``/``hw_hr_mean_bpm`` and per-burst ``*_raw`` fields.
    """
    vals = [
        float(row["hr_bpm"])
        for row in burst_rows
        if row.get("quality_tier") == "pass" and row.get("hr_bpm") is not None
    ]
    return round(statistics.median(vals), 2) if vals else None


def _gated_session_hrv_fields(
    burst_rows: list[dict[str, Any]],
) -> tuple[float | None, float | None, int]:
    """Pool session HRV (RMSSD ms, SDNN ms, IBI count) from tier-pass bursts only.

    Pools ``merge_json`` sums across ``quality_tier == "pass"`` bursts (never
    averaging per-burst RMSSDs); returns ``(None, None, 0)`` when no burst
    passed. Raw PPG values stay in ``*_ppg_raw`` summary fields.
    """
    sum_ibi = 0.0
    sum_succ2 = 0.0
    succ_n = 0
    sum_ibi2 = 0.0
    ibi_n = 0
    passed_any = False
    for row in burst_rows:
        merge = (
            row.get("merge_json")
            if isinstance(row.get("merge_json"), dict)
            else {}
        )
        tier = row.get("quality_tier") or merge.get("quality_tier")
        if tier != "pass":
            continue
        if (
            "quality_tier" in merge
            and "hrv_rmssd_ms_gated" in merge
            and merge.get("hrv_rmssd_ms_gated") is None
        ):
            continue
        passed_any = True
        sum_ibi += float(merge.get("sum_ibi") or 0.0)
        sum_succ2 += float(merge.get("sum_succ_diff2") or 0.0)
        row_succ_n = int(merge.get("succ_n") or 0)
        succ_n += row_succ_n
        sum_ibi2 += float(merge.get("sum_ibi2") or 0.0)
        if merge.get("ibi_count") is not None:
            ibi_n += int(merge["ibi_count"])
        elif merge.get("ibi_n") is not None:
            ibi_n += int(merge["ibi_n"])
        elif row.get("ibi_count") is not None:
            ibi_n += int(row["ibi_count"])
        elif row_succ_n > 0:
            ibi_n += row_succ_n + 1
    if not passed_any:
        return None, None, 0
    rmssd = round(math.sqrt(sum_succ2 / succ_n), 2) if succ_n > 0 else None
    sdnn: float | None = None
    if ibi_n >= 2:
        var = (sum_ibi2 - (sum_ibi * sum_ibi) / ibi_n) / (ibi_n - 1)
        sdnn = round(math.sqrt(max(0.0, var)), 2)
    return rmssd, sdnn, ibi_n


def estimate_sample_rate(times_s: list[float]) -> float:
    """Estimate the sampling rate from the median positive timestamp delta.

    ``(n - 1) / (t[-1] - t[0])`` assumes uniform sampling: clustered or
    duplicated timestamps collapse the span and inflate the rate, which then
    distorts the filter windows (and the resulting HR). The median delta is
    robust to those outliers. The result is clamped to a plausible PPG range so
    degenerate timestamps can never produce absurd filter lengths.
    """
    deltas = [b - a for a, b in itertools.pairwise(times_s) if b > a]
    if not deltas:
        return MIN_PPG_FS_HZ
    median_dt = statistics.median(deltas)
    if median_dt <= 0:
        return MIN_PPG_FS_HZ
    return min(MAX_PPG_FS_HZ, max(MIN_PPG_FS_HZ, 1.0 / median_dt))


def _burst_segments(times_s: list[float]) -> list[tuple[int, int]]:
    """Split (sorted) samples into contiguous bursts at gaps > ``BURST_GAP_S``.

    Non-positive deltas (duplicate timestamps) never start a new burst; callers
    that cannot guarantee ordering should sort first.
    """
    bursts: list[tuple[int, int]] = []
    start = 0
    for i in range(1, len(times_s)):
        if (times_s[i] - times_s[i - 1]) > BURST_GAP_S:
            bursts.append((start, i))
            start = i
    if times_s:
        bursts.append((start, len(times_s)))
    return bursts


def _clean_ibis(raw_ibis_ms: list[float]) -> list[float]:
    """Drop ectopic IBIs that deviate >35% from the median (shared by all paths)."""
    if not raw_ibis_ms:
        return []
    med = statistics.median(raw_ibis_ms)
    valid = [ibi for ibi in raw_ibis_ms if abs(ibi - med) <= 0.35 * med]
    return valid if len(valid) >= 2 else list(raw_ibis_ms)


def merge_sums_from_ibis(valid_ibis_ms: list[float]) -> dict[str, Any]:
    """Mergeable sums for one cleaned IBI set (pooling never averages RMSSDs)."""
    succ = [
        (valid_ibis_ms[i] - valid_ibis_ms[i - 1]) ** 2
        for i in range(1, len(valid_ibis_ms))
    ]
    return {
        "sum_ibi": round(sum(valid_ibis_ms), 4),
        "sum_succ_diff2": round(sum(succ), 4),
        "succ_n": len(succ),
        "sum_ibi2": round(sum(v * v for v in valid_ibis_ms), 4),
    }


def _extract_ppg_peaks_ibis(
    filtered: list[float], fs_hz: float
) -> tuple[list[float], list[float]]:
    """Detect PPG systolic peaks and valid-range raw IBIs (ms) on uniform samples."""
    n = len(filtered)
    std_val = statistics.pstdev(filtered) if n > 1 else 0.0
    if std_val <= 1.0 or fs_hz <= 0:
        return [], []
    min_thresh = 0.25 * std_val
    min_peak_dist_s = 0.34  # <= 176 BPM
    peak_times: list[float] = []
    last_peak_t = -1e9
    for i in range(1, n - 1):
        v = filtered[i]
        if v >= filtered[i - 1] and v > filtered[i + 1] and v >= min_thresh:
            t = i / fs_hz
            if (t - last_peak_t) >= min_peak_dist_s:
                peak_times.append(t)
                last_peak_t = t
    raw_ibis_ms = [
        (peak_times[i] - peak_times[i - 1]) * 1000.0
        for i in range(1, len(peak_times))
        if 340.0 <= (peak_times[i] - peak_times[i - 1]) * 1000.0 <= 1800.0
    ]
    return peak_times, raw_ibis_ms


def _subtract_harmonic_basis(
    values: list[float], fs_hz: float, freqs_hz: list[float]
) -> list[float]:
    """Subtract least-squares DC + sinusoids at ``freqs_hz`` to prevent FFT leakage."""
    n = len(values)
    if n < 8 or fs_hz <= 0:
        return list(values)
    cols: list[list[float]] = [[1.0] * n]
    for f in freqs_hz:
        if f > 0:
            w = 2.0 * math.pi * f / fs_hz
            cols.append([math.cos(w * i) for i in range(n)])
            cols.append([math.sin(w * i) for i in range(n)])
    m = len(cols)
    # Normal equations A * coeff = b (m <= 5).
    mat = [
        [sum(cols[r][i] * cols[c][i] for i in range(n)) for c in range(m)]
        + [sum(cols[r][i] * values[i] for i in range(n))]
        for r in range(m)
    ]
    for p in range(m):
        pivot = max(range(p, m), key=lambda r: abs(mat[r][p]))
        mat[p], mat[pivot] = mat[pivot], mat[p]
        diag = mat[p][p]
        if abs(diag) <= 1e-12:
            continue
        for c in range(p, m + 1):
            mat[p][c] /= diag
        for r in range(m):
            if r == p:
                continue
            factor = mat[r][p]
            if factor != 0.0:
                for c in range(p, m + 1):
                    mat[r][c] -= factor * mat[p][c]
    coeffs = [mat[r][m] if abs(mat[r][r]) > 1e-12 else 0.0 for r in range(m)]
    return [
        values[i] - sum(coeffs[c] * cols[c][i] for c in range(m))
        for i in range(n)
    ]


def motion_cancel_ppg_spectral_notch(
    ppg_values: list[float],
    fs_hz: float,
    acc_samples: list[Any],
    acc_fs_hz: float,
) -> dict[str, Any]:
    """Diagnostic motion cancellation for walking PPG using accel-derived FFT notch.

    Finds the dominant accelerometer frequency ``f_motion`` in ``0.5..3.0 Hz``,
    removes exact harmonic projections + zero-phase FFT notch (±0.08 Hz) at
    ``f_motion / 2`` (when >= 0.45 Hz, capturing full L+R arm-swing stride
    cycles), ``f_motion`` (step rate), and ``2 * f_motion`` on the detrended
    PPG burst, and computes diagnostic ``mc_fft_hr_bpm``,
    ``mc_autocorr_hr_bpm``, and ``mc_ppg_sqi``. Never modifies or promotes
    raw/gated burst tiers.
    """
    empty: dict[str, Any] = {
        "motion_cancelled": False,
        "motion_freq_hz": None,
        "mc_fft_hr_bpm": None,
        "mc_autocorr_hr_bpm": None,
        "mc_ppg_sqi": None,
    }
    fs = float(fs_hz)
    acc_fs = float(acc_fs_hz)
    if (
        not math.isfinite(fs)
        or fs <= 0
        or not math.isfinite(acc_fs)
        or acc_fs < 15.0
    ):
        return empty
    ppg = [float(v) for v in ppg_values if math.isfinite(float(v))]
    acc_mag: list[float] = []
    for sample in acc_samples:
        if isinstance(sample, (list, tuple)):
            if len(sample) >= 3:
                v = math.sqrt(
                    float(sample[0]) ** 2
                    + float(sample[1]) ** 2
                    + float(sample[2]) ** 2
                )
                if math.isfinite(v):
                    acc_mag.append(v)
        else:
            v = float(sample)
            if math.isfinite(v):
                acc_mag.append(v)
    if (
        len(ppg) < 32
        or len(ppg) / fs < 10.0
        or len(acc_mag) < 32
        or len(acc_mag) / acc_fs < 10.0
    ):
        return empty

    acc_mean = sum(acc_mag) / len(acc_mag)
    n_acc = len(acc_mag)
    acc_ac = [
        (v - acc_mean) * (0.5 - 0.5 * math.cos(2.0 * math.pi * i / (n_acc - 1)))
        for i, v in enumerate(acc_mag)
    ]
    nfft_acc = 1024
    while nfft_acc < n_acc:
        nfft_acc <<= 1
    acc_spec = _fft_inplace(
        [complex(v, 0.0) for v in acc_ac] + [0.0j] * (nfft_acc - n_acc)
    )
    best_bin: int | None = None
    best_mag = -1.0
    for k in range(1, nfft_acc // 2):
        freq = k * acc_fs / nfft_acc
        if 0.5 <= freq <= 3.0:
            mag = abs(acc_spec[k])
            if mag > best_mag:
                best_mag = mag
                best_bin = k
    if best_bin is None or best_mag <= 1e-9:
        return empty
    offset = 0.0
    if 0 < best_bin < nfft_acc // 2 - 1:
        a_mag = abs(acc_spec[best_bin - 1])
        b_mag = abs(acc_spec[best_bin])
        c_mag = abs(acc_spec[best_bin + 1])
        denom = a_mag - 2.0 * b_mag + c_mag
        if denom != 0.0:
            offset = max(-0.5, min(0.5, 0.5 * (a_mag - c_mag) / denom))
    motion_freq_hz = round((best_bin + offset) * acc_fs / nfft_acc, 4)

    # Remove exact harmonic projections at f_motion/2 (full L+R stride/arm-swing
    # cycle when >= 0.45 Hz), f_motion (step rate), and 2*f_motion first so
    # non-integer-cycle motion components do not leak across FFT bins or distort
    # moving-average detrending at the edges, then apply HP/LP + zero-phase FFT
    # notch (±0.08 Hz) for broadband motion residuals.
    notch_freqs = [motion_freq_hz, 2.0 * motion_freq_hz]
    stride_hz = 0.5 * motion_freq_hz
    if stride_hz >= 0.45:
        notch_freqs.insert(0, stride_hz)
    dehummed = _subtract_harmonic_basis(ppg, fs, notch_freqs)
    hp_half = max(4, round(fs * 0.45))
    lp_half = max(1, round(fs * 0.045))
    baseline = _moving_avg(dehummed, hp_half)
    detrended = [dehummed[i] - baseline[i] for i in range(len(dehummed))]
    bp = _moving_avg(detrended, lp_half)
    bp_mean = sum(bp) / len(bp)
    sig = [v - bp_mean for v in bp]

    nfft_p = 1024
    while nfft_p < len(sig):
        nfft_p <<= 1
    spec = _fft_inplace(
        [complex(v, 0.0) for v in sig] + [0.0j] * (nfft_p - len(sig))
    )
    notch_half_bw = 0.08
    for k in range(nfft_p):
        freq = (k if k <= nfft_p // 2 else nfft_p - k) * fs / nfft_p
        if any(abs(freq - f0) <= notch_half_bw for f0 in notch_freqs):
            spec[k] = 0.0j
    conj_spec = [c.conjugate() for c in spec]
    _fft_inplace(conj_spec)
    cleaned = [conj_spec[i].real / nfft_p for i in range(len(sig))]

    mc_fft = fft_hr_bpm(cleaned, fs)
    mc_autocorr = autocorr_hr_bpm(cleaned, fs)
    _peaks, raw_ibis_ms = _extract_ppg_peaks_ibis(cleaned, fs)
    valid = _clean_ibis(raw_ibis_ms)
    mc_sqi = 0.0
    if len(raw_ibis_ms) >= 3 and valid:
        hr_mc = 60_000.0 / statistics.median(valid)
        span_s = max(0.001, (len(cleaned) - 1) / fs)
        expected = max(1.0, span_s * (hr_mc / 60.0))
        mc_sqi = round(min(1.0, max(0.0, len(valid) / expected)), 3)
    return {
        "motion_cancelled": True,
        "motion_freq_hz": motion_freq_hz,
        "mc_fft_hr_bpm": mc_fft,
        "mc_autocorr_hr_bpm": mc_autocorr,
        "mc_ppg_sqi": mc_sqi,
    }


def _burst_metrics(
    start_t_s: float,
    end_t_s: float,
    res: dict[str, Any],
    n_samples: int,
    times_s: list[float] | None = None,
    *,
    acc_rms_g: float | None = None,
    acc_samples: list[Any] | None = None,
    acc_fs_hz: float | None = None,
    acc_span_s: float | None = None,
) -> dict[str, Any]:
    """Per-burst HR/HRV/SQI plus merge sums, from one ``_analyze_ppg_burst``."""
    raw_ibis: list[float] = res["ibis_ms"]
    valid = _clean_ibis(raw_ibis)
    hr_bpm: float | None = None
    rmssd: float | None = None
    sdnn: float | None = None
    sqi = 0.0
    if valid:
        succ = [
            (valid[i] - valid[i - 1]) ** 2 for i in range(1, len(valid))
        ]
        if succ:
            rmssd = round(math.sqrt(sum(succ) / len(succ)), 2)
        if len(valid) >= 2:
            sdnn = round(statistics.stdev(valid), 2)
    if len(raw_ibis) >= 3 and valid:
        hr_bpm = round(60_000.0 / statistics.median(valid), 2)
        expected = max(1.0, float(res["span_s"]) * (hr_bpm / 60.0))
        sqi = round(min(1.0, max(0.0, len(valid) / expected)), 3)
    # Cardiac consensus legs (Task 6): computed from the filtered burst so
    # gating in _to_burst_rows can apply the <=5 bpm agreement rule. The
    # times argument is accepted for provenance; the estimators only need
    # the filtered samples and the estimated sample rate.
    _ = times_s
    fft_hr = autocorr_hr_val = None
    filtered_vals = res.get("filtered") or []
    if filtered_vals and len(filtered_vals) >= 32:
        fft_hr = fft_hr_bpm(list(filtered_vals), float(res["fs_hz"]))
        autocorr_hr_val = autocorr_hr_bpm(list(filtered_vals), float(res["fs_hz"]))

    mc_fields: dict[str, Any] = {
        "motion_cancelled": False,
        "motion_freq_hz": None,
        "mc_fft_hr_bpm": None,
        "mc_autocorr_hr_bpm": None,
        "mc_ppg_sqi": None,
    }
    burst_span_s = float(end_t_s) - float(start_t_s)
    cov_span_s = (
        float(acc_span_s)
        if acc_span_s is not None
        else (
            len(acc_samples) / float(acc_fs_hz)
            if acc_samples is not None and acc_fs_hz is not None and acc_fs_hz > 0
            else 0.0
        )
    )
    if (
        acc_rms_g is not None
        and acc_rms_g > ACC_RMS_REJECT_G
        and burst_span_s >= 10.0
        and acc_samples is not None
        and acc_fs_hz is not None
        and acc_fs_hz >= 15.0
        and cov_span_s >= 10.0
        and filtered_vals
    ):
        mc_fields = motion_cancel_ppg_spectral_notch(
            list(filtered_vals),
            float(res["fs_hz"]),
            list(acc_samples),
            float(acc_fs_hz),
        )

    merge_json = merge_sums_from_ibis(valid)
    merge_json.update(mc_fields)
    return {
        "start_t_s": float(start_t_s),
        "end_t_s": float(end_t_s),
        "hr_bpm": hr_bpm,
        "hrv_rmssd_ms": rmssd,
        "hrv_sdnn_ms": sdnn,
        "ibi_count": len(valid),
        "ibi_count_raw": len(raw_ibis),
        "ppg_sqi": sqi,
        "fs_hz": float(res["fs_hz"]),
        "n_samples": int(n_samples),
        "fft_hr_bpm": fft_hr,
        "autocorr_hr_bpm": autocorr_hr_val,
        "merge_json": merge_json,
    }


def tz_name_for_offset(tz_offset_min: int) -> str:
    """Canonical daily-rollup tz name for a fixed minute offset."""
    sign = "+" if tz_offset_min >= 0 else "-"
    total = abs(int(tz_offset_min))
    return f"UTC{sign}{total // 60:02d}:{total % 60:02d}"


def local_date_str(utc_ms: float, tz_offset_min: int) -> str:
    """Calendar local date (ISO) of a UTC instant at a fixed minute offset."""
    dt = datetime.fromtimestamp(utc_ms / 1000.0, tz=UTC) + timedelta(
        minutes=int(tz_offset_min)
    )
    return dt.date().isoformat()


def _add_worn_seconds(
    worn_sec_by_date: dict[str, float],
    start_utc_ms: float,
    end_utc_ms: float,
    tz_offset_min: int,
) -> None:
    """Add the worn interval ``[start, end]`` split at local midnights."""
    if end_utc_ms <= start_utc_ms:
        return
    offset_ms = int(tz_offset_min) * 60_000
    local_start = start_utc_ms + offset_ms
    local_end = end_utc_ms + offset_ms
    while local_start < local_end:
        day_start = math.floor(local_start / 86_400_000) * 86_400_000
        seg_end = min(local_end, day_start + 86_400_000)
        date = datetime.fromtimestamp(local_start / 1000.0, tz=UTC).date().isoformat()
        worn_sec_by_date[date] = worn_sec_by_date.get(date, 0.0) + (seg_end - local_start) / 1000.0
        local_start = seg_end


def _compute_worn_sec_by_date(
    segments: list[tuple[float, float, bool, bool]],
    tz_offset_min: int,
) -> dict[str, float]:
    """Compute per-date worn seconds by unioning offbody and fusion-marker spans.

    ``segments`` holds ``(start_utc_ms, end_utc_ms, worn, authoritative)``
    tuples. Authoritative spans (fusion markers) override held off-body
    readings where they overlap, matching ``EpochAccumulator``.
    """
    int_segs = [
        (round(float(s)), round(float(e)), bool(w), bool(a))
        for s, e, w, a in segments
        if e > s
    ]
    if not int_segs:
        return {}
    auth_spans = _merge_spans([(s, e) for s, e, _w, a in int_segs if a])
    auth_worn = _merge_spans([(s, e) for s, e, w, a in int_segs if a and w])
    plain_worn = _merge_spans([(s, e) for s, e, w, a in int_segs if w and not a])
    worn_spans = _merge_spans(
        auth_worn + _subtract_spans(plain_worn, auth_spans)
    )
    worn_sec_by_date: dict[str, float] = {}
    for s_ms, e_ms in worn_spans:
        _add_worn_seconds(
            worn_sec_by_date, float(s_ms), float(e_ms), tz_offset_min
        )
    return worn_sec_by_date


def _collapse_activity(
    minute_enmo: dict[int, tuple[float, int]],
    worn_sec_by_date: dict[str, float],
    steps_by_date: dict[str, int],
    gps_by_date: dict[str, float],
    tz_offset_min: int,
) -> dict[str, dict[str, Any]]:
    """Collapse cheap per-minute/per-interval accumulators to per-date totals.

    ``minute_enmo`` maps epoch-minute -> (ENMO mg sum, sample count). A minute
    is active when its mean ENMO reaches ``ENMO_ACTIVE_MG``.
    """
    active: dict[str, int] = {}
    acc_min: dict[str, int] = {}
    for minute, (total, count) in minute_enmo.items():
        if count <= 0:
            continue
        date = local_date_str(minute * 60_000, tz_offset_min)
        acc_min[date] = acc_min.get(date, 0) + 1
        if total / count >= ENMO_ACTIVE_MG:
            active[date] = active.get(date, 0) + 1
    dates = sorted(set(acc_min) | set(worn_sec_by_date) | set(steps_by_date) | set(gps_by_date))
    out: dict[str, dict[str, Any]] = {}
    for date in dates:
        out[date] = {
            "active_min": active.get(date, 0) if date in acc_min else None,
            "worn_min": (
                round(worn_sec_by_date[date] / 60.0, 4) if date in worn_sec_by_date else None
            ),
            "steps_delta": steps_by_date.get(date),
            "gps_distance_m": round(gps_by_date[date], 2) if date in gps_by_date else None,
            "acc_min": acc_min.get(date, 0) if date in acc_min else None,
        }
    return out


def _activity_summary_fields(
    activity_by_date: dict[str, dict[str, Any]],
    *,
    burst_count: int,
    hw_hr_mean_bpm: float | None,
    hw_hr_n: int,
    acc_sample_count: int,
) -> dict[str, Any]:
    """Additive summary keys shared identically by streaming and legacy paths."""
    active_vals = [v["active_min"] for v in activity_by_date.values() if v.get("active_min") is not None]
    worn_vals = [v["worn_min"] for v in activity_by_date.values() if v.get("worn_min") is not None]
    return {
        "burst_rollup_count": int(burst_count),
        "pipeline_ver": ROLLUP_PIPELINE_VER,
        "active_min": sum(active_vals) if active_vals else None,
        "worn_min": round(sum(worn_vals), 4) if worn_vals else None,
        "activity_by_date": activity_by_date,
        "hw_hr_mean_bpm": hw_hr_mean_bpm,
        "hw_hr_n": int(hw_hr_n),
        "acc_sample_count": int(acc_sample_count),
    }


def _analyze_ppg_burst(
    times_s: list[float], raw_vals: list[float]
) -> dict[str, Any]:
    n = len(times_s)
    span_s = max(0.001, times_s[n - 1] - times_s[0])
    fs = estimate_sample_rate(times_s)
    # Remove slow DC/baseline (< ~0.55 Hz) and smooth HF noise (> ~4 Hz)
    hp_half = max(4, round(fs * 0.45))
    lp_half = max(1, round(fs * 0.045))
    baseline = _moving_avg(raw_vals, hp_half)
    detrended = [raw_vals[i] - baseline[i] for i in range(n)]
    filtered = _moving_avg(detrended, lp_half)

    std_val = statistics.pstdev(filtered) if n > 1 else 0.0
    if std_val <= 1.0:
        return {
            "filtered": filtered,
            "ibis_ms": [],
            "peak_times_s": [],
            "span_s": span_s,
            "fs_hz": round(fs, 3),
        }

    min_thresh = 0.25 * std_val
    min_peak_dist_s = 0.34  # <= 176 BPM
    peak_times: list[float] = []
    last_peak_t = -1e9
    for i in range(1, n - 1):
        v = filtered[i]
        if v >= filtered[i - 1] and v > filtered[i + 1] and v >= min_thresh:
            t = times_s[i]
            if (t - last_peak_t) >= min_peak_dist_s:
                peak_times.append(t)
                last_peak_t = t

    raw_ibis_ms = [
        (peak_times[i] - peak_times[i - 1]) * 1000.0
        for i in range(1, len(peak_times))
        if 340.0 <= (peak_times[i] - peak_times[i - 1]) * 1000.0 <= 1800.0
    ]
    return {
        "filtered": filtered,
        "ibis_ms": raw_ibis_ms,
        "peak_times_s": peak_times,
        "span_s": span_s,
        "fs_hz": round(fs, 3),
    }


def analyze_ppg_signal(
    times_s: list[float],
    raw_vals: list[float],
    *,
    burst_acc_provider: Callable[
        [float, float], tuple[float | None, list[float], float, float] | None
    ]
    | None = None,
) -> dict[str, Any]:
    """Filter primary optical PPG channel across contiguous bursts and estimate BPM, HRV & SQI.

    Samples with non-finite timestamps or values are dropped and counted in
    ``nonfinite_samples``; the remaining samples are sorted before burst
    segmentation. ``ppg_bursts`` counts every detected burst, including short
    fragments that are not analyzed; ``ppg_bursts_analyzed`` counts the subset
    (>= 60 samples) that contributed filtered data and peaks. ``ibi_count`` is
    the number of median-filtered inter-beat intervals used for the reported
    HRV metrics on every return path (``ibi_count_raw`` keeps the unfiltered
    count), and ``filtered_times_s`` carries the timestamps of ``filtered`` so
    unanalyzed fragments are simply absent instead of zero-filled.
    """
    n_in = min(len(times_s), len(raw_vals))
    clean: list[tuple[float, float]] = []
    nonfinite_samples = 0
    for i in range(n_in):
        t = float(times_s[i])
        v = float(raw_vals[i])
        if math.isfinite(t) and math.isfinite(v):
            clean.append((t, v))
        else:
            nonfinite_samples += 1
    clean.sort(key=lambda item: item[0])
    n = len(clean)
    ordered_times = [item[0] for item in clean]
    ordered_vals = [item[1] for item in clean]

    bursts = _burst_segments(ordered_times)

    if n < MIN_BURST_SAMPLES:
        return {
            "hr_bpm_est": None,
            "hrv_rmssd_ms": None,
            "hrv_sdnn_ms": None,
            "ibi_count": 0,
            "ibi_count_raw": 0,
            "ppg_sqi": 0.0 if n > 0 else None,
            "ppg_bursts": len(bursts),
            "ppg_bursts_analyzed": 0,
            "nonfinite_samples": nonfinite_samples,
            "filtered": [],
            "filtered_times_s": [],
            "peak_times_s": [],
            "bursts": [],
        }

    filtered_vals: list[float] = []
    filtered_times: list[float] = []
    all_peaks: list[float] = []
    raw_ibis_ms: list[float] = []
    active_span_s = 0.0
    analyzed_bursts = 0
    burst_metrics: list[dict[str, Any]] = []

    for lo, hi in bursts:
        if (hi - lo) < MIN_BURST_SAMPLES:
            continue
        analyzed_bursts += 1
        res = _analyze_ppg_burst(ordered_times[lo:hi], ordered_vals[lo:hi])
        acc_rms_g = acc_fs_hz = acc_span_s = None
        acc_samples: list[float] | None = None
        if burst_acc_provider is not None:
            provided = burst_acc_provider(ordered_times[lo], ordered_times[hi - 1])
            if provided is not None:
                acc_rms_g, acc_samples, acc_fs_hz, acc_span_s = provided
        burst_metrics.append(
            _burst_metrics(
                ordered_times[lo],
                ordered_times[hi - 1],
                res,
                hi - lo,
                ordered_times[lo:hi],
                acc_rms_g=acc_rms_g,
                acc_samples=acc_samples,
                acc_fs_hz=acc_fs_hz,
                acc_span_s=acc_span_s,
            )
        )
        filtered_times.extend(ordered_times[lo:hi])
        filtered_vals.extend(res["filtered"])
        all_peaks.extend(res["peak_times_s"])
        raw_ibis_ms.extend(res["ibis_ms"])
        active_span_s += res["span_s"]

    # Same IBI cleanup on the low-data path and the full path, so ibi_count has
    # one meaning everywhere: the IBIs that fed the HRV statistics.
    valid_ibis = _clean_ibis(raw_ibis_ms)

    if len(raw_ibis_ms) < 3:
        return {
            "hr_bpm_est": None,
            "hrv_rmssd_ms": None,
            "hrv_sdnn_ms": None,
            "ibi_count": len(valid_ibis),
            "ibi_count_raw": len(raw_ibis_ms),
            "ppg_sqi": 0.1 if analyzed_bursts > 0 else 0.0,
            "ppg_bursts": len(bursts),
            "ppg_bursts_analyzed": analyzed_bursts,
            "nonfinite_samples": nonfinite_samples,
            "filtered": filtered_vals,
            "filtered_times_s": filtered_times,
            "peak_times_s": all_peaks,
            "bursts": burst_metrics,
        }

    hr_bpm = 60_000.0 / statistics.median(valid_ibis)
    succ_diffs = [
        (valid_ibis[i] - valid_ibis[i - 1]) ** 2
        for i in range(1, len(valid_ibis))
    ]
    rmssd = math.sqrt(sum(succ_diffs) / len(succ_diffs)) if succ_diffs else None
    sdnn = statistics.stdev(valid_ibis) if len(valid_ibis) >= 2 else None
    expected_beats = max(1.0, active_span_s * (hr_bpm / 60.0))
    sqi = min(1.0, max(0.0, len(valid_ibis) / expected_beats))

    return {
        "hr_bpm_est": round(hr_bpm, 2),
        "hrv_rmssd_ms": round(rmssd, 2) if rmssd is not None else None,
        "hrv_sdnn_ms": round(sdnn, 2) if sdnn is not None else None,
        "ibi_count": len(valid_ibis),
        "ibi_count_raw": len(raw_ibis_ms),
        "ppg_sqi": round(sqi, 3),
        "ppg_bursts": len(bursts),
        "ppg_bursts_analyzed": analyzed_bursts,
        "nonfinite_samples": nonfinite_samples,
        "filtered": filtered_vals,
        "filtered_times_s": filtered_times,
        "peak_times_s": all_peaks,
        "bursts": burst_metrics,
    }


# ---------------------------------------------------------------------------
# Streaming session processing (bounded memory)
#
# Memory bound: at any moment the streaming path holds (a) one chunk's
# extracted ``(t, x[, u])`` tuples for a retained stream (ignored streams are
# validated line-by-line and dropped immediately), (b) the current PPG burst
# in two ``array('d')`` buffers, and (c) O(1) accumulators plus bounded
# outputs (downsampled series of at most 400/360/200 points, the marker list,
# and -- during the scan pass only -- HR values in an ``array('d')`` (8 bytes
# per value) that exists solely to compute the exact median and is freed
# before the processing pass). Chunk files are read twice (a scan pass that
# totals valid-sample counts / burst segmentation / the HR median, then a
# processing pass) so the whole-session downsampling stride and the PPG
# raw-vs-filtered series choice match the old whole-session computation
# exactly, without retaining whole-session sample lists. Per-chunk buffers
# are committed to accumulators only after the whole chunk validated, so a
# corrupt chunk contributes nothing -- the same isolation the old loader had.
# ---------------------------------------------------------------------------

#: Streams whose samples feed the summary. Every other stream is counted in
#: ``stream_counts`` but its samples are never retained. ``offbody_detect`` is
#: retained (one chunk at a time) only so the scan pass can accumulate worn
#: intervals cheaply. Body-v5 adds ambient light (plus legacy ``light`` alias),
#: barometer pressure summaries, and Tier B motion-gated IMU streams.
_RETAINED_STREAMS = frozenset(
    {
        "accelerometer",
        "ambient_light",
        "event_marker",
        "game_rotation_vector",
        "gyroscope",
        "heart_rate_bpm",
        "light",
        "location",
        "magnetometer",
        "offbody_detect",
        "ppg_raw",
        "pressure",
        "step_counter",
    }
)

#: Sentinel distinguishing a missing ``u`` field from an explicit JSON null.
_MISSING: Any = object()

#: Exceptions that mark a whole chunk as failed (identical to the old loader).
_CHUNK_ERRORS = (
    OSError,
    EOFError,
    UnicodeDecodeError,
    ValueError,
    TypeError,
    zlib.error,
)

#: Sessions whose per-stream chunks arrive out of capture order are outside
#: the streaming assumption (the chunk repo orders by stream/sequence, which
#: is capture order for watch-written chunks). For those pathological inputs
#: only, and only while the session is small, fall back to the legacy loader.
_LEGACY_REORDER_FALLBACK_MAX_SAMPLES = 50_000


def iter_chunk_samples(path: Path) -> Iterator[tuple[int, Any, Any]]:
    """Yield ``(t_ns, x, u)`` per non-blank NDJSON line of a gzip chunk.

    Only the fields the DSP consumes are yielded; the rest of each parsed
    object is freed line by line. ``u`` is the ``_MISSING`` sentinel when the
    line has no ``u`` field. Raises the same exceptions the old whole-chunk
    loader caught (``OSError``/``EOFError``/``UnicodeDecodeError``/
    ``ValueError``/``TypeError``/``zlib.error``) on a corrupt stream, bad
    UTF-8, bad JSON, a non-object line, or a missing/non-integer ``t`` --
    callers must buffer one chunk before committing it so a failure midway
    discards the whole chunk.
    """
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            item = json.loads(line)
            if not isinstance(item, dict) or "t" not in item:
                raise ValueError("chunk sample is not an object with a timestamp")
            yield int(item["t"]), item.get("x"), item.get("u", _MISSING)


def _read_chunk(
    root_dir: Path, chunk: Any
) -> tuple[str, list[tuple[Any, ...]], int]:
    """Read one chunk into a per-chunk buffer, isolating failures.

    Returns ``(status, buffer, sample_count)`` where status is ``"used"``,
    ``"missing"`` or ``"failed"`` with the old loader's semantics: a failed
    chunk yields an empty buffer and a zero count (nothing is committed).
    Retained-stream buffers hold ``(t_ns, x)`` (``event_marker`` also ``u``),
    sorted by ``t_ns``; ignored streams yield an empty buffer but still
    report their validated sample count.
    """
    path = root_dir / chunk.rel_path
    if not path.is_file():
        return "missing", [], 0
    retained = chunk.stream in _RETAINED_STREAMS
    buffer: list[tuple[Any, ...]] = []
    count = 0
    try:
        for t_ns, x_val, u_val in iter_chunk_samples(path):
            count += 1
            if not retained:
                continue
            if chunk.stream == "event_marker":
                buffer.append((t_ns, x_val, u_val))
            else:
                buffer.append((t_ns, x_val))
    except _CHUNK_ERRORS:
        return "failed", [], 0
    buffer.sort(key=lambda entry: entry[0])
    return "used", buffer, count


class _DownsamplePicker:
    """Streaming equivalent of ``_downsample_xy`` once the total is known.

    Picks exactly the indices the old loop picked (same float-step
    accumulation), emitting at most ``max_points`` ``[t, v]`` pairs.
    """

    __slots__ = ("out", "picks", "pos", "seen")

    def __init__(self, total: int, max_points: int) -> None:
        self.out: list[list[float]] = []
        self.seen = 0
        self.pos = 0
        if total <= max_points:
            self.picks: list[int] | None = None
        else:
            picks: list[int] = []
            step = total / max_points
            idx = 0.0
            while int(idx) < total and len(picks) < max_points:
                picks.append(int(idx))
                idx += step
            self.picks = picks

    def feed(self, t_s: float, val: float) -> None:
        if self.picks is None:
            self.out.append([round(t_s, 3), round(val, 4)])
        elif self.pos < len(self.picks) and self.seen == self.picks[self.pos]:
            self.out.append([round(t_s, 3), round(val, 4)])
            self.pos += 1
        self.seen += 1


#: Tier B motion-gated IMU constants (body-v5).
ROT_ACTIVE_ANGLE_RAD = 0.02
ROT_ACTIVE_MAX_DT_S = 5.0


def _vector_magnitude(vec: Any) -> float | None:
    if not isinstance(vec, (list, tuple)) or len(vec) < 3:
        return None
    try:
        x, y, z = float(vec[0]), float(vec[1]), float(vec[2])
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
        return None
    return math.sqrt(x * x + y * y + z * z)


def _rotation_delta_rad(prev: list[float], curr: list[float]) -> float | None:
    if len(prev) >= 4 and len(curr) >= 4:
        try:
            n1 = math.sqrt(sum(float(v) * float(v) for v in prev[:4]))
            n2 = math.sqrt(sum(float(v) * float(v) for v in curr[:4]))
            if n1 <= 0 or n2 <= 0:
                return None
            dot = sum(
                float(prev[k]) * float(curr[k]) for k in range(4)
            ) / (n1 * n2)
            dot = max(-1.0, min(1.0, abs(dot)))
            return 2.0 * math.acos(dot)
        except (TypeError, ValueError):
            return None
    try:
        diff = math.sqrt(
            sum(
                (float(curr[k]) - float(prev[k])) ** 2
                for k in range(min(len(prev), len(curr), 3))
            )
        )
    except (TypeError, ValueError):
        return None
    return diff if math.isfinite(diff) else None


class _RotationActivityAccumulator:
    __slots__ = (
        "active_s",
        "count",
        "first_t_s",
        "last_t_s",
        "prev_t_s",
        "prev_vec",
    )

    def __init__(self) -> None:
        self.count = 0
        self.first_t_s: float | None = None
        self.last_t_s: float | None = None
        self.active_s = 0.0
        self.prev_t_s: float | None = None
        self.prev_vec: list[float] | None = None

    def feed(self, t_s: float, vec: Any) -> None:
        if not isinstance(vec, (list, tuple)) or len(vec) < 3:
            return
        try:
            clean = [float(v) for v in vec]
        except (TypeError, ValueError):
            return
        if not all(math.isfinite(v) for v in clean):
            return
        self.count += 1
        if self.first_t_s is None:
            self.first_t_s = t_s
        self.last_t_s = t_s
        if self.prev_t_s is not None and self.prev_vec is not None:
            dt = t_s - self.prev_t_s
            if 0 < dt <= ROT_ACTIVE_MAX_DT_S:
                delta = _rotation_delta_rad(self.prev_vec, clean)
                if delta is not None and delta > ROT_ACTIVE_ANGLE_RAD:
                    self.active_s += dt
        self.prev_t_s = t_s
        self.prev_vec = clean

    def duration_s(self) -> float | None:
        if self.count == 0 or self.first_t_s is None or self.last_t_s is None:
            return None
        return round(max(0.0, self.last_t_s - self.first_t_s), 3)


class _TierBAccumulator:
    """Streaming Tier B gyro/magnetometer/rotation-vector summary stats."""

    __slots__ = (
        "gyro_first_t_s",
        "gyro_last_t_s",
        "gyro_mags",
        "mag_first_t_s",
        "mag_last_t_s",
        "mag_vals",
        "rotation",
    )

    def __init__(self) -> None:
        self.gyro_mags: array[float] = array("d")
        self.gyro_first_t_s: float | None = None
        self.gyro_last_t_s: float | None = None
        self.mag_vals: array[float] = array("d")
        self.mag_first_t_s: float | None = None
        self.mag_last_t_s: float | None = None
        self.rotation = _RotationActivityAccumulator()

    @staticmethod
    def _span(
        first: float | None, last: float | None
    ) -> float | None:
        if first is None or last is None:
            return None
        return round(max(0.0, last - first), 3)

    def feed_gyro(self, t_s: float, vec: Any) -> None:
        mag = _vector_magnitude(vec)
        if mag is None:
            return
        if self.gyro_first_t_s is None:
            self.gyro_first_t_s = t_s
        self.gyro_last_t_s = t_s
        self.gyro_mags.append(mag)

    def feed_mag(self, t_s: float, vec: Any) -> None:
        mag = _vector_magnitude(vec)
        if mag is None:
            return
        if self.mag_first_t_s is None:
            self.mag_first_t_s = t_s
        self.mag_last_t_s = t_s
        self.mag_vals.append(mag)

    def feed_rotation(self, t_s: float, vec: Any) -> None:
        self.rotation.feed(t_s, vec)

    def summary(self) -> dict[str, Any]:
        n_g = len(self.gyro_mags)
        gyro_rms = gyro_p95 = None
        if n_g:
            gyro_rms = round(
                math.sqrt(sum(v * v for v in self.gyro_mags) / n_g), 4
            )
            ordered = sorted(self.gyro_mags)
            idx = max(0, math.ceil(0.95 * n_g) - 1)
            gyro_p95 = round(float(ordered[min(idx, n_g - 1)]), 4)
        n_m = len(self.mag_vals)
        mag_median = mag_std = None
        if n_m:
            mag_median = round(float(statistics.median(self.mag_vals)), 4)
            mag_std = round(
                float(statistics.pstdev(self.mag_vals)) if n_m > 1 else 0.0,
                4,
            )
        rot = self.rotation
        return {
            "gyro_sample_count": n_g,
            "gyro_duration_s": self._span(
                self.gyro_first_t_s, self.gyro_last_t_s
            ),
            "gyro_rms_rad_s": gyro_rms,
            "gyro_p95_rad_s": gyro_p95,
            "mag_sample_count": n_m,
            "mag_duration_s": self._span(
                self.mag_first_t_s, self.mag_last_t_s
            ),
            "mag_ut_median": mag_median,
            "mag_ut_std": mag_std,
            "rot_sample_count": rot.count,
            "rot_duration_s": rot.duration_s(),
            "rot_active_min": (
                round(rot.active_s / 60.0, 4) if rot.count else None
            ),
        }


def _body_v5_sensor_fields(
    *,
    solo_hr_points: list[tuple[float, float]],
    burst_rows: list[dict[str, Any]],
    light_points: list[tuple[float, float]],
    pressure_points: list[tuple[float, float]],
    tier_b: _TierBAccumulator,
    tz_offset_min: int,
    session_end_utc_ms: float | None,
    light_exclude_intervals: list[tuple[float, float]] | None = None,
) -> dict[str, Any]:
    """Additive body-v5 session summary fields shared by both paths."""
    solo = summarize_solo_hr(solo_hr_points)
    light = analyze_light_samples(
        light_points,
        tz_offset_min=tz_offset_min,
        session_end_utc_ms=session_end_utc_ms,
        exclude_intervals=light_exclude_intervals,
    )
    pressure = analyze_pressure_samples(
        pressure_points, tz_offset_min=tz_offset_min
    )
    return {
        "solo_hr_count": solo["count"],
        "solo_hr_sample_count": solo["count"],
        "solo_hr_bpm_median": solo["median_bpm"],
        "solo_hr_bpm_min": solo["min_bpm"],
        "solo_hr_bpm_max": solo["max_bpm"],
        "solo_hr": solo["bursts"],
        "ppg_vs_pah_hr_mae_bpm": ppg_vs_pah_hr_mae(
            solo["bursts"], burst_rows
        ),
        "ambient_light": {
            "sample_count": light["sample_count"],
            "min": light["min"],
            "median": light["median"],
            "p95": light["p95"],
            "max": light["max"],
            "dark_fraction": light["dark_fraction"],
            "daylight_min": light["daylight_min"],
            "dark_windows": light["dark_windows"],
        },
        "daylight_min": light["daylight_min"],
        "pressure_hpa_median": pressure["pressure_hpa_median"],
        "elevation_gain_m": pressure["elevation_gain_m"],
        "elevation_loss_m": pressure["elevation_loss_m"],
        "floors_est": pressure["floors_est"],
        **tier_b.summary(),
    }


@dataclass
class _ScanStats:
    """Whole-session totals gathered by the (first) scan pass."""

    chunks_used: int = 0
    chunks_missing: int = 0
    chunks_failed: int = 0
    stream_counts: dict[str, int] = field(default_factory=dict)
    total_samples: int = 0
    out_of_order: bool = False
    acc_count: int = 0
    acc_sum: float = 0.0
    hr_count: int = 0
    hr_sum: float = 0.0
    hr_median: float | None = None
    # Cheap per-minute / per-interval accumulators for daily rollups.
    minute_enmo: dict[int, tuple[float, int]] = field(default_factory=dict)
    worn_sec_by_date: dict[str, float] = field(default_factory=dict)
    steps_by_date: dict[str, int] = field(default_factory=dict)
    gps_by_date: dict[str, float] = field(default_factory=dict)
    session_max_t_s: float | None = None
    pressure_count: int = 0
    # Body-v5 raw sensor points (1 Hz / on-change / 1 Hz baro are all small).
    solo_hr_points: list[tuple[float, float]] = field(default_factory=list)
    light_points: list[tuple[float, float]] = field(default_factory=list)
    pressure_points: list[tuple[float, float]] = field(default_factory=list)
    tier_b: _TierBAccumulator = field(default_factory=_TierBAccumulator)
    ppg_candidate_count: int = 0
    ppg_finite_count: int = 0
    ppg_nonfinite: int = 0
    ppg_bursts: int = 0
    ppg_bursts_analyzed: int = 0
    ppg_filtered_total: int = 0
    step_count: int = 0
    step_first_x: Any = None
    step_last_x: Any = None
    # Task 6 body epochs (30 s features + 5 s accel buckets), fed alongside
    # the cheap rollup state above; O(hours) records, not O(samples).
    epochs: EpochAccumulator | None = None
    # Fusion-gate marker points (utc_ms, code), fed as wear intervals
    # after the scan (markers are inherently few, like the summary list).
    fusion_markers: list[tuple[float, float]] = field(default_factory=list)
    # Analyzed PPG burst spans (start_t_s, end_t_s) for Pass 2 accel slicing.
    ppg_burst_spans: list[tuple[float, float]] = field(default_factory=list)


def _scan_chunks(
    root_dir: Path,
    chunk_rows: list[Any],
    anchor_ns: int,
    anchor_utc_ms: int = 0,
    tz_offset_min: int = 0,
) -> _ScanStats:
    """First streaming pass: chunk stats and order-sensitive totals.

    Counts valid (post-filter) samples per series, PPG burst segmentation
    over finite samples, the accelerometer magnitude sum (for the RMS mean),
    the exact HR median, and the first/last step vectors. Also accumulates
    the cheap rollup state: per-minute ENMO sums, worn seconds from the
    offbody stream (time-weighted state, split at local midnights),
    reboot-aware per-date step increments, and per-date GPS distance. All in
    chunk (stream, sequence) order with per-chunk ``t`` sorting, matching the
    old globally-sorted order for capture-ordered chunks.
    """
    stats = _ScanStats()
    stats.epochs = EpochAccumulator(anchor_utc_ms)
    epoch_acc = stats.epochs
    hr_values: array[float] = array("d")
    last_max_t: dict[str, int] = {}
    # PPG burst-segmentation state across chunks.
    ppg_prev_t: float | None = None
    ppg_cur_start_t: float | None = None
    ppg_cur_len = 0
    # Rollup state across chunks (per stream, capture order).
    prev_step_val: float | None = None
    prev_gps: tuple[float, float] | None = None
    offbody_prev_t_s: float | None = None
    offbody_prev_on = False
    offbody_seen = False
    wear_segments: list[tuple[float, float, bool, bool]] = []
    for chunk in chunk_rows:
        status, buffer, count = _read_chunk(root_dir, chunk)
        if status == "missing":
            stats.chunks_missing += 1
            continue
        if status == "failed":
            stats.chunks_failed += 1
            continue
        stats.chunks_used += 1
        if count == 0:
            continue
        stats.stream_counts[chunk.stream] = (
            stats.stream_counts.get(chunk.stream, 0) + count
        )
        stats.total_samples += count
        if not buffer:
            continue  # ignored stream: counted above, never retained
        stream = chunk.stream
        if stream in last_max_t and int(buffer[0][0]) < last_max_t[stream]:
            stats.out_of_order = True
        last_max_t[stream] = int(buffer[-1][0])
        last_t_s = (int(buffer[-1][0]) - anchor_ns) / 1e9
        if stats.session_max_t_s is None or last_t_s > stats.session_max_t_s:
            stats.session_max_t_s = last_t_s
        if stream == "accelerometer":
            for t_ns, x_val in buffer:
                vec = x_val or []
                if len(vec) >= 3:
                    mag = math.sqrt(vec[0] ** 2 + vec[1] ** 2 + vec[2] ** 2)
                    stats.acc_count += 1
                    stats.acc_sum += mag
                    enmo_mg = max(0.0, mag * _G_MG - 1000.0)
                    t_s = (int(t_ns) - anchor_ns) / 1e9
                    epoch_acc.add_acc(
                        anchor_utc_ms + t_s * 1000.0,
                        float(vec[0]),
                        float(vec[1]),
                        float(vec[2]),
                    )
                    minute = math.floor((anchor_utc_ms + t_s * 1000.0) / 60_000)
                    prev_sum, prev_n = stats.minute_enmo.get(minute, (0.0, 0))
                    stats.minute_enmo[minute] = (prev_sum + enmo_mg, prev_n + 1)
        elif stream == "ppg_raw":
            for t_ns, x_val in buffer:
                vec = x_val or []
                if not vec:
                    continue
                stats.ppg_candidate_count += 1
                t_s = (int(t_ns) - anchor_ns) / 1e9
                val = float(vec[0])
                if math.isfinite(t_s) and math.isfinite(val):
                    stats.ppg_finite_count += 1
                    if ppg_prev_t is None or (t_s - ppg_prev_t) > BURST_GAP_S:
                        if (
                            ppg_cur_len >= MIN_BURST_SAMPLES
                            and ppg_cur_start_t is not None
                            and ppg_prev_t is not None
                        ):
                            stats.ppg_bursts_analyzed += 1
                            stats.ppg_filtered_total += ppg_cur_len
                            stats.ppg_burst_spans.append(
                                (ppg_cur_start_t, ppg_prev_t)
                            )
                        stats.ppg_bursts += 1
                        ppg_cur_start_t = t_s
                        ppg_cur_len = 1
                    else:
                        ppg_cur_len += 1
                    ppg_prev_t = t_s
                else:
                    stats.ppg_nonfinite += 1
        elif stream == "heart_rate_bpm":
            for t_ns, x_val in buffer:
                vec = x_val or []
                if vec:
                    try:
                        hr_val = float(vec[0])
                    except (TypeError, ValueError):
                        continue
                    utc_ms = (
                        anchor_utc_ms
                        + (int(t_ns) - anchor_ns) / 1e9 * 1000.0
                    )
                    if hr_val > 0:
                        stats.hr_count += 1
                        stats.hr_sum += hr_val
                        hr_values.append(hr_val)
                        epoch_acc.add_hw_hr(utc_ms, hr_val)
                    if (
                        math.isfinite(hr_val)
                        and 35.0 <= hr_val <= 200.0
                    ):
                        stats.solo_hr_points.append((utc_ms, hr_val))
        elif stream == "pressure":
            for t_ns, x_val in buffer:
                if not x_val:
                    continue
                try:
                    p_hpa = float(x_val[0])
                except (TypeError, ValueError, IndexError, KeyError):
                    continue
                if math.isfinite(p_hpa):
                    stats.pressure_count += 1
                    stats.pressure_points.append(
                        (
                            anchor_utc_ms
                            + (int(t_ns) - anchor_ns) / 1e9 * 1000.0,
                            p_hpa,
                        )
                    )
        elif stream in ("ambient_light", "light"):
            for t_ns, x_val in buffer:
                vec = x_val or []
                if not vec:
                    continue
                try:
                    lux = float(vec[0])
                except (TypeError, ValueError):
                    continue
                if math.isfinite(lux):
                    stats.light_points.append(
                        (
                            anchor_utc_ms
                            + (int(t_ns) - anchor_ns) / 1e9 * 1000.0,
                            lux,
                        )
                    )
        elif stream == "gyroscope":
            for t_ns, x_val in buffer:
                stats.tier_b.feed_gyro(
                    (int(t_ns) - anchor_ns) / 1e9, x_val
                )
        elif stream == "magnetometer":
            for t_ns, x_val in buffer:
                stats.tier_b.feed_mag(
                    (int(t_ns) - anchor_ns) / 1e9, x_val
                )
        elif stream == "game_rotation_vector":
            for t_ns, x_val in buffer:
                stats.tier_b.feed_rotation(
                    (int(t_ns) - anchor_ns) / 1e9, x_val
                )
        elif stream == "step_counter":
            for t_ns, x_val in buffer:
                if stats.step_count == 0:
                    stats.step_first_x = x_val
                stats.step_last_x = x_val
                stats.step_count += 1
                vec = x_val or []
                if vec:
                    curr = float(vec[0])
                    if prev_step_val is not None:
                        # Reboot-aware: a backwards counter restarted at 0, so
                        # the current reading itself is the increment.
                        inc = curr - prev_step_val if curr >= prev_step_val else curr
                        reboot = curr < prev_step_val
                        if inc > 0:
                            t_s = (int(t_ns) - anchor_ns) / 1e9
                            date = local_date_str(
                                anchor_utc_ms + t_s * 1000.0, tz_offset_min
                            )
                            stats.steps_by_date[date] = (
                                stats.steps_by_date.get(date, 0) + round(inc)
                            )
                            epoch_acc.add_step_increment(
                                anchor_utc_ms + t_s * 1000.0,
                                round(inc),
                                reboot_reset=reboot,
                            )
                        elif reboot:
                            epoch_acc.add_step_increment(
                                anchor_utc_ms
                                + (int(t_ns) - anchor_ns) / 1e9 * 1000.0,
                                0,
                                reboot_reset=True,
                            )
                    prev_step_val = curr
        elif stream == "location":
            for t_ns, x_val in buffer:
                vec = x_val or []
                if len(vec) >= 2:
                    lat, lon = float(vec[0]), float(vec[1])
                    if prev_gps is not None:
                        seg = _haversine_m(prev_gps[0], prev_gps[1], lat, lon)
                        t_s = (int(t_ns) - anchor_ns) / 1e9
                        date = local_date_str(
                            anchor_utc_ms + t_s * 1000.0, tz_offset_min
                        )
                        stats.gps_by_date[date] = stats.gps_by_date.get(date, 0.0) + seg
                    prev_gps = (lat, lon)
        elif stream == "event_marker":
            for t_ns, x_val, _u_val in buffer:
                vec = x_val or []
                code_raw = vec[1] if len(vec) > 1 else 1.0
                try:
                    code = float(code_raw)
                except (TypeError, ValueError):
                    continue
                t_s = (int(t_ns) - anchor_ns) / 1e9
                stats.fusion_markers.append((anchor_utc_ms + t_s * 1000.0, code))
        elif stream == "offbody_detect":
            for t_ns, x_val in buffer:
                vec = x_val or []
                if not vec:
                    continue
                offbody_seen = True
                t_s = (int(t_ns) - anchor_ns) / 1e9
                if offbody_prev_t_s is not None:
                    capped_end_s = _capped_hold_end_s(offbody_prev_t_s, t_s)
                    _feed_epoch_known_interval(
                        epoch_acc,
                        anchor_utc_ms,
                        offbody_prev_t_s,
                        capped_end_s,
                        worn=offbody_prev_on,
                    )
                    wear_segments.append(
                        (
                            anchor_utc_ms + offbody_prev_t_s * 1000.0,
                            anchor_utc_ms + capped_end_s * 1000.0,
                            offbody_prev_on,
                            False,
                        )
                    )
                offbody_prev_on = float(vec[0]) > 0.5
                offbody_prev_t_s = t_s
    if offbody_seen and offbody_prev_t_s is not None:
        end_t_s = stats.session_max_t_s
        if end_t_s is not None and end_t_s > offbody_prev_t_s:
            capped_end_s = _capped_hold_end_s(offbody_prev_t_s, end_t_s)
            _feed_epoch_known_interval(
                epoch_acc,
                anchor_utc_ms,
                offbody_prev_t_s,
                capped_end_s,
                worn=offbody_prev_on,
            )
            wear_segments.append(
                (
                    anchor_utc_ms + offbody_prev_t_s * 1000.0,
                    anchor_utc_ms + capped_end_s * 1000.0,
                    offbody_prev_on,
                    False,
                )
            )
    if stats.fusion_markers:
        session_end_ms = (
            None
            if stats.session_max_t_s is None
            else anchor_utc_ms + stats.session_max_t_s * 1000.0
        )
        tail_end_ms = _fusion_tail_end_ms(stats.fusion_markers, session_end_ms)
        _feed_fusion_marker_intervals(
            epoch_acc,
            stats.fusion_markers,
            tail_end_ms,
        )
        for start_ms, end_ms, worn in fusion_marker_intervals(
            stats.fusion_markers, tail_end_ms
        ):
            wear_segments.append((start_ms, end_ms, worn, True))
    stats.worn_sec_by_date = _compute_worn_sec_by_date(
        wear_segments, tz_offset_min
    )
    if (
        ppg_cur_len >= MIN_BURST_SAMPLES
        and ppg_cur_start_t is not None
        and ppg_prev_t is not None
    ):
        stats.ppg_bursts_analyzed += 1
        stats.ppg_filtered_total += ppg_cur_len
        stats.ppg_burst_spans.append((ppg_cur_start_t, ppg_prev_t))
    if hr_values:
        stats.hr_median = statistics.median(hr_values)
    return stats


class _PpgBurstAccumulator:
    """Streaming equivalent of ``analyze_ppg_signal`` over sorted samples.

    Finite samples accumulate into the current burst (two ``array('d')``
    buffers); a gap > ``BURST_GAP_S`` (or the end of input) flushes the burst
    through ``_analyze_ppg_burst``. Filtered values are fed to the series
    picker at flush time, or -- when no burst will be analyzed, matching the
    old raw fallback -- every raw candidate is fed to the picker instead.
    """

    __slots__ = (
        "active_span_s",
        "analyzed",
        "burst_acc_provider",
        "burst_t",
        "burst_v",
        "bursts",
        "detected",
        "emit_filtered",
        "finite",
        "nonfinite",
        "picker",
        "prev_t",
        "raw_ibis",
    )

    def __init__(
        self,
        picker: Any,
        *,
        emit_filtered: bool,
        burst_acc_provider: Callable[
            [float, float], tuple[float | None, list[float], float, float] | None
        ]
        | None = None,
    ) -> None:
        self.picker = picker
        self.emit_filtered = emit_filtered
        self.burst_acc_provider = burst_acc_provider
        self.burst_t: array[float] = array("d")
        self.burst_v: array[float] = array("d")
        self.prev_t: float | None = None
        self.detected = 0
        self.analyzed = 0
        self.finite = 0
        self.nonfinite = 0
        self.raw_ibis: list[float] = []
        self.active_span_s = 0.0
        # One small metrics dict per analyzed burst (rollup capture).
        self.bursts: list[dict[str, Any]] = []

    def feed(self, t_s: float, val: float) -> None:
        if not self.emit_filtered:
            self.picker.feed(t_s, val)
        if not (math.isfinite(t_s) and math.isfinite(val)):
            self.nonfinite += 1
            return
        self.finite += 1
        if self.prev_t is not None and (t_s - self.prev_t) > BURST_GAP_S:
            self._flush()
        self.burst_t.append(t_s)
        self.burst_v.append(val)
        self.prev_t = t_s

    def _flush(self) -> None:
        n = len(self.burst_t)
        if n == 0:
            return
        self.detected += 1
        if n >= MIN_BURST_SAMPLES:
            self.analyzed += 1
            times = list(self.burst_t)
            vals = list(self.burst_v)
            res = _analyze_ppg_burst(times, vals)
            acc_rms_g = acc_fs_hz = acc_span_s = None
            acc_samples: list[float] | None = None
            if self.burst_acc_provider is not None:
                provided = self.burst_acc_provider(times[0], times[-1])
                if provided is not None:
                    acc_rms_g, acc_samples, acc_fs_hz, acc_span_s = provided
            self.bursts.append(
                _burst_metrics(
                    times[0],
                    times[-1],
                    res,
                    n,
                    times,
                    acc_rms_g=acc_rms_g,
                    acc_samples=acc_samples,
                    acc_fs_hz=acc_fs_hz,
                    acc_span_s=acc_span_s,
                )
            )
            self.raw_ibis.extend(res["ibis_ms"])
            self.active_span_s += res["span_s"]
            if self.emit_filtered:
                for ft, fv in zip(times, res["filtered"], strict=True):
                    self.picker.feed(ft, fv)
        self.burst_t = array("d")
        self.burst_v = array("d")

    def finalize(self) -> dict[str, Any]:
        """Flush the last burst and apply the old ``analyze_ppg_signal`` tail."""
        self._flush()
        base: dict[str, Any] = {
            "hr_bpm_est": None,
            "hrv_rmssd_ms": None,
            "hrv_sdnn_ms": None,
            "ppg_bursts": self.detected,
            "ppg_bursts_analyzed": self.analyzed,
            "nonfinite_samples": self.nonfinite,
        }
        if self.finite < MIN_BURST_SAMPLES:
            return {
                **base,
                "ibi_count": 0,
                "ibi_count_raw": 0,
                "ppg_sqi": 0.0 if self.finite > 0 else None,
                "ppg_bursts_analyzed": 0,
            }
        valid_ibis = _clean_ibis(self.raw_ibis)
        if len(self.raw_ibis) < 3:
            return {
                **base,
                "ibi_count": len(valid_ibis),
                "ibi_count_raw": len(self.raw_ibis),
                "ppg_sqi": 0.1 if self.analyzed > 0 else 0.0,
            }
        hr_bpm = 60_000.0 / statistics.median(valid_ibis)
        succ_diffs = [
            (valid_ibis[i] - valid_ibis[i - 1]) ** 2
            for i in range(1, len(valid_ibis))
        ]
        rmssd = math.sqrt(sum(succ_diffs) / len(succ_diffs)) if succ_diffs else None
        sdnn = statistics.stdev(valid_ibis) if len(valid_ibis) >= 2 else None
        expected_beats = max(1.0, self.active_span_s * (hr_bpm / 60.0))
        sqi = min(1.0, max(0.0, len(valid_ibis) / expected_beats))
        return {
            **base,
            "hr_bpm_est": round(hr_bpm, 2),
            "hrv_rmssd_ms": round(rmssd, 2) if rmssd is not None else None,
            "hrv_sdnn_ms": round(sdnn, 2) if sdnn is not None else None,
            "ibi_count": len(valid_ibis),
            "ibi_count_raw": len(self.raw_ibis),
            "ppg_sqi": round(sqi, 3),
        }


def _load_stream_samples(
    root_dir: Path, chunk_rows: list[Any]
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
    """Load chunk NDJSON per stream, isolating missing or corrupt chunks.

    Returns ``(samples_by_stream, stats)`` with ``chunks_used``,
    ``chunks_missing`` (DB receipt but no file) and ``chunks_failed``
    (unreadable gzip/UTF-8/JSON). A bad chunk is recorded and skipped so one
    corrupt file cannot make every analysis request fail forever.

    Retained only for the small out-of-capture-order fallback in
    ``_compute_summary_legacy``; the normal path streams via
    ``iter_chunk_samples``/``_read_chunk`` and never materializes this.
    """
    by_stream: dict[str, list[dict[str, Any]]] = {}
    chunks_used = chunks_missing = chunks_failed = 0
    for chunk in chunk_rows:
        path = root_dir / chunk.rel_path
        if not path.is_file():
            chunks_missing += 1
            continue
        try:
            text = gzip.decompress(path.read_bytes()).decode("utf-8")
            parsed: list[dict[str, Any]] = []
            for line in text.splitlines():
                if not line.strip():
                    continue
                item = json.loads(line)
                if not isinstance(item, dict) or "t" not in item:
                    raise ValueError("chunk sample is not an object with a timestamp")
                int(item["t"])
                parsed.append(item)
        except (
            OSError,
            EOFError,
            UnicodeDecodeError,
            ValueError,
            TypeError,
            zlib.error,
        ):
            chunks_failed += 1
            continue
        chunks_used += 1
        if parsed:
            by_stream.setdefault(chunk.stream, []).extend(parsed)
    for samples in by_stream.values():
        samples.sort(key=lambda item: int(item["t"]))
    return by_stream, {
        "chunks_used": chunks_used,
        "chunks_missing": chunks_missing,
        "chunks_failed": chunks_failed,
    }


def chunk_fingerprint(root_dir: Path, chunk_rows: list[Any]) -> str:
    """Digest of chunk receipts plus on-disk file identity for cache invalidation.

    Chunk ids/hashes catch DB-level changes (new, replaced or removed chunks)
    while size+mtime catch a file that was replaced or removed on disk without
    a receipt change, so a cached analysis can never outlive its inputs.
    """
    parts: list[str] = []
    for chunk in sorted(chunk_rows, key=lambda c: (c.stream, c.sequence, c.chunk_id)):
        path = root_dir / chunk.rel_path
        try:
            stat = path.stat()
            file_sig = f"{stat.st_size}:{stat.st_mtime_ns}"
        except OSError:
            file_sig = "missing"
        parts.append(f"{chunk.chunk_id}:{chunk.sha256}:{file_sig}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _compute_summary_legacy(
    root_dir: Path,
    chunks: list[Any],
    *,
    session_id: str,
    anchor_ns: int,
    anchor_utc_ms: int | None = None,
    tz_offset_min: int = 0,
) -> dict[str, Any]:
    summary, _bursts = _compute_summary_legacy_with_bursts(
        root_dir,
        chunks,
        session_id=session_id,
        anchor_ns=anchor_ns,
        anchor_utc_ms=anchor_utc_ms,
        tz_offset_min=tz_offset_min,
    )
    return summary


def _to_burst_rows(
    session_id: str,
    burst_metrics: list[dict[str, Any]],
    anchor_utc_ms: int,
    epoch_accumulator: EpochAccumulator | None = None,
) -> list[dict[str, Any]]:
    """Convert relative-time burst metrics to DB-ready burst dicts.

    Task 6 cardiac gating is applied here: accel RMS/ENMO come from the
    scan's 5 s buckets overlapping the burst and hardware HR from its
    30 s epochs. The gated HR/RMSSD/SDNN land in the row (null unless the
    burst tier is ``pass`` -- including the stationary high-HR artifact
    gate, which sees the same accel stats); the tier, reasons and raw
    values ride in ``merge_json`` so pre-Task-6 rows need no migration.
    Merge sums still ride along for every burst as raw evidence, but
    pooling excludes non-pass bursts entirely (see ``rollups.pooled_hrv``).
    Session-level ``hr_bpm_est`` is the median gated HR over tier-pass
    bursts only (see ``_gated_session_hr_bpm_est``; raw PPG/hardware
    values stay in clearly-named raw fields) and never feeds burst rows
    or daily resting/nightly.
    """
    rows: list[dict[str, Any]] = []
    for b in burst_metrics:
        start_ms = anchor_utc_ms + round(b["start_t_s"] * 1000)
        end_ms = anchor_utc_ms + round(b["end_t_s"] * 1000)
        acc_rms_g = acc_enmo_mg = hw_hr_bpm = None
        if epoch_accumulator is not None:
            acc_rms_g, acc_enmo_mg = epoch_accumulator.acc_stats_between(
                start_ms, end_ms
            )
            hw_hr_bpm = epoch_accumulator.hw_hr_between(start_ms, end_ms)
        gate = gate_cardiac_burst(
            hr_bpm=b["hr_bpm"],
            hrv_rmssd_ms=b["hrv_rmssd_ms"],
            hrv_sdnn_ms=b["hrv_sdnn_ms"],
            ibi_count=int(b["ibi_count"]),
            ibi_count_raw=int(b["ibi_count_raw"]),
            ppg_sqi=b["ppg_sqi"],
            fft_hr=b.get("fft_hr_bpm"),
            autocorr_hr=b.get("autocorr_hr_bpm"),
            acc_rms_g=acc_rms_g,
            acc_enmo_mg=acc_enmo_mg,
            hw_hr_bpm=hw_hr_bpm,
        )
        merge = dict(b["merge_json"])
        merge.update(
            {
                "ibi_count": b["ibi_count"],
                "quality_tier": gate["quality_tier"],
                "quality_reasons": gate["quality_reasons"],
                "acc_rms_g": gate["acc_rms_g"],
                "acc_enmo_mg": gate["acc_enmo_mg"],
                "fft_hr_bpm": gate["fft_hr_bpm"],
                "autocorr_hr_bpm": gate["autocorr_hr_bpm"],
                "hw_hr_bpm": gate["hw_hr_bpm"],
                "corrected_fraction": gate["corrected_fraction"],
                "hr_bpm_raw": b["hr_bpm"],
                "hrv_rmssd_ms_raw": b["hrv_rmssd_ms"],
                "hrv_sdnn_ms_raw": b["hrv_sdnn_ms"],
                "hr_bpm_gated": gate["hr_bpm_gated"],
                "hrv_rmssd_ms_gated": gate["hrv_rmssd_ms_gated"],
                "hrv_sdnn_ms_gated": gate["hrv_sdnn_ms_gated"],
                "rmssd_reasons": gate["rmssd_reasons"],
            }
        )
        rows.append(
            {
                "session_id": session_id,
                "start_utc_ms": start_ms,
                "end_utc_ms": end_ms,
                "hr_bpm": gate["hr_bpm_gated"],
                "hrv_rmssd_ms": gate["hrv_rmssd_ms_gated"],
                "hrv_sdnn_ms": gate["hrv_sdnn_ms_gated"],
                "ibi_count": b["ibi_count"],
                "ibi_count_raw": b["ibi_count_raw"],
                "ppg_sqi": b["ppg_sqi"],
                "fs_hz": b["fs_hz"],
                "n_samples": b["n_samples"],
                "source": "ppg",
                "merge_json": merge,
                "pipeline_ver": ROLLUP_PIPELINE_VER,
                "quality_tier": gate["quality_tier"],
                "acc_rms_g": gate["acc_rms_g"],
            }
        )
    return rows


def _aligned_burst_acc(
    acc_rms_g: float | None,
    win_t: list[float],
    win_mag: list[float],
    start_t_s: float,
    end_t_s: float,
) -> tuple[float | None, list[float], float, float] | None:
    """Validate aligned accel slice covering a burst (>= 10 s at >= 15 Hz)."""
    if acc_rms_g is None or acc_rms_g <= ACC_RMS_REJECT_G:
        return None
    if (end_t_s - start_t_s) < 10.0 or len(win_t) < 2:
        return None
    if win_t[0] > start_t_s + 1.0 or win_t[-1] < end_t_s - 1.0:
        return None
    acc_span_s = win_t[-1] - win_t[0]
    if acc_span_s < 10.0:
        return None
    acc_fs_hz = estimate_sample_rate(win_t)
    if acc_fs_hz < 15.0:
        return None
    return acc_rms_g, win_mag, acc_fs_hz, acc_span_s


def _compute_summary_legacy_with_bursts(
    root_dir: Path,
    chunks: list[Any],
    *,
    session_id: str,
    anchor_ns: int,
    anchor_utc_ms: int | None = None,
    tz_offset_min: int = 0,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Original whole-session computation, retained only as a fallback.

    Used solely for small sessions whose chunks arrive out of capture order
    (outside the streaming assumption; see ``_scan_chunks``). The streaming
    path in ``compute_session_analysis`` produces identical summaries for
    capture-ordered sessions without retaining whole-session samples.
    """
    samples_by_stream, chunk_stats = _load_stream_samples(root_dir, chunks)

    # Accelerometer dynamic RMS & downsampled magnitude
    acc_samples = samples_by_stream.get("accelerometer", [])
    acc_t: list[float] = []
    acc_mag: list[float] = []
    acc_vecs: list[list[float]] = []
    for s in acc_samples:
        vec = s.get("x") or []
        if len(vec) >= 3:
            acc_t.append((int(s["t"]) - anchor_ns) / 1e9)
            acc_mag.append(math.sqrt(vec[0] ** 2 + vec[1] ** 2 + vec[2] ** 2))
            acc_vecs.append([float(vec[0]), float(vec[1]), float(vec[2])])
    motion_rms: float | None = None
    if acc_mag:
        mean_g = sum(acc_mag) / len(acc_mag)
        dyn = [(v - mean_g) ** 2 for v in acc_mag]
        motion_rms = round(math.sqrt(sum(dyn) / len(dyn)), 4)

    # Hardware processed HR stream
    hr_samples = samples_by_stream.get("heart_rate_bpm", [])
    hr_t: list[float] = []
    hr_vals: list[float] = []
    for s in hr_samples:
        vec = s.get("x") or []
        if vec and float(vec[0]) > 0:
            hr_t.append((int(s["t"]) - anchor_ns) / 1e9)
            hr_vals.append(float(vec[0]))

    # Step counter delta: reboot-aware increment sum, assigned below from
    # the same increments as the per-date path (never naive last-first).
    step_samples = samples_by_stream.get("step_counter", [])
    steps_delta: int | None = None

    # GPS distance
    loc_samples = samples_by_stream.get("location", [])
    gps_distance_m: float | None = None
    loc_points: list[list[float]] = []
    if loc_samples:
        total_m = 0.0
        prev_ll: tuple[float, float] | None = None
        for s in loc_samples:
            vec = s.get("x") or []
            if len(vec) >= 2:
                lat, lon = float(vec[0]), float(vec[1])
                loc_points.append([round(lat, 6), round(lon, 6)])
                if prev_ll is not None:
                    total_m += _haversine_m(prev_ll[0], prev_ll[1], lat, lon)
                prev_ll = (lat, lon)
        gps_distance_m = round(total_m, 2)

    # Event markers
    marker_samples = samples_by_stream.get("event_marker", [])
    markers = []
    for s in marker_samples:
        marker_x = s.get("x") or []
        marker_code = marker_x[1] if len(marker_x) > 1 else 1.0
        markers.append(
            {
                "t_s": round((int(s["t"]) - anchor_ns) / 1e9, 3),
                "u_ms": int(s["u"]),
                "seq": marker_x[0] if marker_x else 0,
                "code": marker_code,
                "label": marker_label(marker_code),
            }
        )

    ppg_samples = samples_by_stream.get("ppg_raw", [])
    ppg_t: list[float] = []
    ppg_raw_ch0: list[float] = []
    for s in ppg_samples:
        vec = s.get("x") or []
        if vec:
            ppg_t.append((int(s["t"]) - anchor_ns) / 1e9)
            ppg_raw_ch0.append(float(vec[0]))
    pressure_samples = samples_by_stream.get("pressure", [])
    press_t: list[float] = []
    press_v: list[float] = []
    for s in pressure_samples:
        vec = s.get("x") or []
        if not vec:
            continue
        try:
            p_hpa = float(vec[0])
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        if not math.isfinite(p_hpa):
            continue
        t_s = (int(s["t"]) - anchor_ns) / 1e9
        if not math.isfinite(t_s):
            continue
        press_t.append(t_s)
        press_v.append(p_hpa)

    # Rollup activity: identical construction to the streaming scan pass.
    if anchor_utc_ms is None:
        # Direct legacy calls (tests) omit the session anchor: recover it from
        # any sample's utc field — every stream's ``u`` encodes the same anchor.
        anchor_utc_est = 0
        for cand in samples_by_stream.values():
            if cand and cand[0].get("u") is not None:
                anchor_utc_est = int(cand[0]["u"]) - int(
                    (int(cand[0]["t"]) - anchor_ns) / 1e6
                )
                break
    else:
        anchor_utc_est = int(anchor_utc_ms)
    solo_hr_points = [
        (anchor_utc_est + t_s * 1000.0, val)
        for t_s, val in zip(hr_t, hr_vals, strict=True)
        if math.isfinite(val) and 35.0 <= val <= 200.0
    ]
    pressure_points = [
        (anchor_utc_est + t_s * 1000.0, val)
        for t_s, val in zip(press_t, press_v, strict=True)
        if math.isfinite(val)
    ]
    light_points: list[tuple[float, float]] = []
    light_t_list: list[float] = []
    for light_stream in ("ambient_light", "light"):
        for s in samples_by_stream.get(light_stream, []):
            t_s = (int(s["t"]) - anchor_ns) / 1e9
            light_t_list.append(t_s)
            vec = s.get("x") or []
            if not vec:
                continue
            try:
                lux = float(vec[0])
            except (TypeError, ValueError):
                continue
            if math.isfinite(lux):
                light_points.append((anchor_utc_est + t_s * 1000.0, lux))
    legacy_tier_b = _TierBAccumulator()
    tier_b_t_list: list[float] = []
    for s in samples_by_stream.get("gyroscope", []):
        t_s = (int(s["t"]) - anchor_ns) / 1e9
        tier_b_t_list.append(t_s)
        legacy_tier_b.feed_gyro(t_s, s.get("x"))
    for s in samples_by_stream.get("magnetometer", []):
        t_s = (int(s["t"]) - anchor_ns) / 1e9
        tier_b_t_list.append(t_s)
        legacy_tier_b.feed_mag(t_s, s.get("x"))
    for s in samples_by_stream.get("game_rotation_vector", []):
        t_s = (int(s["t"]) - anchor_ns) / 1e9
        tier_b_t_list.append(t_s)
        legacy_tier_b.feed_rotation(t_s, s.get("x"))
    minute_enmo: dict[int, tuple[float, int]] = {}
    for t_s, mag in zip(acc_t, acc_mag, strict=True):
        enmo_mg = max(0.0, mag * _G_MG - 1000.0)
        minute = math.floor((anchor_utc_est + t_s * 1000.0) / 60_000)
        prev_sum, prev_n = minute_enmo.get(minute, (0.0, 0))
        minute_enmo[minute] = (prev_sum + enmo_mg, prev_n + 1)
    step_t_list = [
        (int(s["t"]) - anchor_ns) / 1e9 for s in step_samples if s.get("x")
    ]
    loc_t_list = [
        (int(s["t"]) - anchor_ns) / 1e9
        for s in samples_by_stream.get("location", [])
        if len(s.get("x") or []) >= 2
    ]
    offbody_samples = samples_by_stream.get("offbody_detect", [])
    offbody_t_list = [(int(s["t"]) - anchor_ns) / 1e9 for s in offbody_samples if s.get("x")]
    marker_t_list = [m["t_s"] for m in markers]
    max_candidates = [
        v
        for v in (
            acc_t,
            ppg_t,
            hr_t,
            press_t,
            step_t_list,
            loc_t_list,
            offbody_t_list,
            marker_t_list,
            light_t_list,
            tier_b_t_list,
        )
        if v
    ]
    legacy_max_t_s = max(max(v) for v in max_candidates) if max_candidates else None
    legacy_end_ms = (
        None
        if legacy_max_t_s is None
        else anchor_utc_est + legacy_max_t_s * 1000.0
    )
    wear_segments: list[tuple[float, float, bool, bool]] = []
    offbody_prev_t: float | None = None
    offbody_prev_on = False
    offbody_seen = False
    for s in offbody_samples:
        vec = s.get("x") or []
        if not vec:
            continue
        offbody_seen = True
        t_s = (int(s["t"]) - anchor_ns) / 1e9
        if offbody_prev_t is not None:
            capped_end_s = _capped_hold_end_s(offbody_prev_t, t_s)
            wear_segments.append(
                (
                    anchor_utc_est + offbody_prev_t * 1000.0,
                    anchor_utc_est + capped_end_s * 1000.0,
                    offbody_prev_on,
                    False,
                )
            )
        offbody_prev_on = float(vec[0]) > 0.5
        offbody_prev_t = t_s
    if (
        offbody_seen
        and offbody_prev_t is not None
        and legacy_max_t_s is not None
        and legacy_max_t_s > offbody_prev_t
    ):
        capped_end_s = _capped_hold_end_s(offbody_prev_t, legacy_max_t_s)
        wear_segments.append(
            (
                anchor_utc_est + offbody_prev_t * 1000.0,
                anchor_utc_est + capped_end_s * 1000.0,
                offbody_prev_on,
                False,
            )
        )
    steps_by_date: dict[str, int] = {}
    prev_step_val: float | None = None
    for s in step_samples:
        vec = s.get("x") or []
        if not vec:
            continue
        curr = float(vec[0])
        if prev_step_val is not None:
            inc = curr - prev_step_val if curr >= prev_step_val else curr
            if inc > 0:
                t_s = (int(s["t"]) - anchor_ns) / 1e9
                date = local_date_str(anchor_utc_est + t_s * 1000.0, tz_offset_min)
                steps_by_date[date] = steps_by_date.get(date, 0) + round(inc)
        prev_step_val = curr
    if len(step_samples) >= 2:
        s0 = step_samples[0].get("x") or []
        s1 = step_samples[-1].get("x") or []
        if s0 and s1:
            steps_delta = sum(steps_by_date.values())
    gps_by_date: dict[str, float] = {}
    gps_prev2: tuple[float, float] | None = None
    for s in samples_by_stream.get("location", []):
        vec = s.get("x") or []
        if len(vec) >= 2:
            lat, lon = float(vec[0]), float(vec[1])
            if gps_prev2 is not None:
                seg = _haversine_m(gps_prev2[0], gps_prev2[1], lat, lon)
                t_s = (int(s["t"]) - anchor_ns) / 1e9
                date = local_date_str(anchor_utc_est + t_s * 1000.0, tz_offset_min)
                gps_by_date[date] = gps_by_date.get(date, 0.0) + seg
            gps_prev2 = (lat, lon)
    # Task 6 body epochs: same accumulator the streaming scan feeds, built
    # here from the retained small-session lists (identical per-stream logic).
    legacy_epoch_acc = EpochAccumulator(anchor_utc_est)
    for t_s, vec in zip(acc_t, acc_vecs, strict=True):
        legacy_epoch_acc.add_acc(anchor_utc_est + t_s * 1000.0, vec[0], vec[1], vec[2])
    for t_s, val in zip(hr_t, hr_vals, strict=True):
        legacy_epoch_acc.add_hw_hr(anchor_utc_est + t_s * 1000.0, val)
    prev_step_epoch: float | None = None
    for s in step_samples:
        vec = s.get("x") or []
        if not vec:
            continue
        curr = float(vec[0])
        if prev_step_epoch is not None:
            inc = curr - prev_step_epoch if curr >= prev_step_epoch else curr
            reboot = curr < prev_step_epoch
            t_s = (int(s["t"]) - anchor_ns) / 1e9
            if inc > 0:
                legacy_epoch_acc.add_step_increment(
                    anchor_utc_est + t_s * 1000.0, round(inc), reboot_reset=reboot
                )
            elif reboot:
                legacy_epoch_acc.add_step_increment(
                    anchor_utc_est + t_s * 1000.0, 0, reboot_reset=True
                )
        prev_step_epoch = curr
    epoch_off_prev_t: float | None = None
    epoch_off_prev_on = False
    epoch_off_seen = False
    for s in offbody_samples:
        vec = s.get("x") or []
        if not vec:
            continue
        epoch_off_seen = True
        t_s = (int(s["t"]) - anchor_ns) / 1e9
        if epoch_off_prev_t is not None:
            _feed_epoch_known_interval(
                legacy_epoch_acc,
                anchor_utc_est,
                epoch_off_prev_t,
                _capped_hold_end_s(epoch_off_prev_t, t_s),
                worn=epoch_off_prev_on,
            )
        epoch_off_prev_on = float(vec[0]) > 0.5
        epoch_off_prev_t = t_s
    if (
        epoch_off_seen
        and epoch_off_prev_t is not None
        and legacy_max_t_s is not None
        and legacy_max_t_s > epoch_off_prev_t
    ):
        _feed_epoch_known_interval(
            legacy_epoch_acc,
            anchor_utc_est,
            epoch_off_prev_t,
            _capped_hold_end_s(epoch_off_prev_t, legacy_max_t_s),
            worn=epoch_off_prev_on,
        )
    fusion_points: list[tuple[float, float]] = []
    for m in markers:
        try:
            fusion_points.append(
                (anchor_utc_est + float(m["t_s"]) * 1000.0, float(m["code"]))
            )
        except (TypeError, ValueError):
            continue
    if fusion_points:
        tail_end_ms = _fusion_tail_end_ms(fusion_points, legacy_end_ms)
        _feed_fusion_marker_intervals(
            legacy_epoch_acc,
            fusion_points,
            tail_end_ms,
        )
        for start_ms, end_ms, worn in fusion_marker_intervals(
            fusion_points, tail_end_ms
        ):
            wear_segments.append((start_ms, end_ms, worn, True))
    worn_sec = _compute_worn_sec_by_date(wear_segments, tz_offset_min)
    activity_by_date = _collapse_activity(
        minute_enmo, worn_sec, steps_by_date, gps_by_date, tz_offset_min
    )
    # Calibrate scale before acc_stats_between so legacy and streaming see
    # identical burst accel RMS for motion-cancellation gating.
    legacy_epochs = legacy_epoch_acc.finalize()

    def _legacy_burst_acc(
        start_t_s: float, end_t_s: float
    ) -> tuple[float | None, list[float], float, float] | None:
        start_ms = anchor_utc_est + round(start_t_s * 1000)
        end_ms = anchor_utc_est + round(end_t_s * 1000)
        acc_rms_g, _ = legacy_epoch_acc.acc_stats_between(start_ms, end_ms)
        if acc_rms_g is None or acc_rms_g <= ACC_RMS_REJECT_G:
            return None
        lo = bisect_left(acc_t, start_t_s)
        hi = bisect_right(acc_t, end_t_s)
        return _aligned_burst_acc(
            acc_rms_g, acc_t[lo:hi], acc_mag[lo:hi], start_t_s, end_t_s
        )

    # Raw PPG primary waveform & HRV metrics (with motion-cancellation diagnostic)
    ppg_res = analyze_ppg_signal(
        ppg_t, ppg_raw_ch0, burst_acc_provider=_legacy_burst_acc
    )
    filtered_ppg = ppg_res["filtered"] if ppg_res["filtered"] else ppg_raw_ch0
    filtered_ppg_t = (
        ppg_res["filtered_times_s"] if ppg_res["filtered"] else ppg_t
    )

    burst_rows = _to_burst_rows(
        session_id, ppg_res.get("bursts", []), anchor_utc_est, legacy_epoch_acc
    )
    hr_bpm_est = _gated_session_hr_bpm_est(burst_rows)
    hrv_rmssd_ms, hrv_sdnn_ms, gated_ibi_count = _gated_session_hrv_fields(
        burst_rows
    )
    legacy_body_by_date = compute_body_by_date(
        legacy_epochs,
        tz_offset_min=tz_offset_min,
        bursts=burst_rows,
        markers=markers,
        solo_hr_samples=solo_hr_points,
        light_samples=light_points,
        pressure_samples=pressure_points,
        session_end_utc_ms=legacy_end_ms,
    )
    body_v5_fields = _body_v5_sensor_fields(
        solo_hr_points=solo_hr_points,
        burst_rows=burst_rows,
        light_points=light_points,
        pressure_points=pressure_points,
        tier_b=legacy_tier_b,
        tz_offset_min=tz_offset_min,
        session_end_utc_ms=legacy_end_ms,
        light_exclude_intervals=_known_off_intervals(legacy_epochs),
    )

    summary = {
        "session_id": session_id,
        "computed_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "chunk_count": len(chunks),
        "chunk_fingerprint": chunk_fingerprint(root_dir, chunks),
        "chunks_used": chunk_stats["chunks_used"],
        "chunks_missing": chunk_stats["chunks_missing"],
        "chunks_failed": chunk_stats["chunks_failed"],
        "hr_bpm_est": hr_bpm_est,
        "hr_bpm_est_ppg_raw": ppg_res["hr_bpm_est"],
        "hw_hr_median_bpm": round(statistics.median(hr_vals), 2) if hr_vals else None,
        "hrv_rmssd_ms": hrv_rmssd_ms,
        "hrv_sdnn_ms": hrv_sdnn_ms,
        "ibi_count": gated_ibi_count,
        "hrv_rmssd_ms_ppg_raw": ppg_res["hrv_rmssd_ms"],
        "hrv_sdnn_ms_ppg_raw": ppg_res["hrv_sdnn_ms"],
        "ibi_count_ppg_raw": ppg_res["ibi_count"],
        "ibi_count_raw": ppg_res["ibi_count_raw"],
        "ppg_sqi": ppg_res["ppg_sqi"],
        "ppg_bursts": ppg_res["ppg_bursts"],
        "ppg_bursts_analyzed": ppg_res["ppg_bursts_analyzed"],
        "ppg_nonfinite_samples": ppg_res["nonfinite_samples"],
        "motion_rms": motion_rms,
        "gps_distance_m": gps_distance_m,
        "steps_delta": steps_delta,
        "marker_count": len(markers),
        "markers": markers,
        **_activity_summary_fields(
            activity_by_date,
            burst_count=len(burst_rows),
            hw_hr_mean_bpm=round(sum(hr_vals) / len(hr_vals), 2) if hr_vals else None,
            hw_hr_n=len(hr_vals),
            acc_sample_count=len(acc_mag),
        ),
        **body_v5_fields,
        "body_algorithm_version": BODY_ALGORITHM_VERSION,
        "body": body_summary_dict(legacy_body_by_date),
        "body_by_date": legacy_body_by_date,
        "stream_counts": {k: len(v) for k, v in samples_by_stream.items()},
        "series": {
            "ppg_filtered": _downsample_xy(filtered_ppg_t, filtered_ppg, 400),
            "hr_bpm": _downsample_xy(hr_t, hr_vals, 200),
            "acc_mag": _downsample_xy(acc_t, acc_mag, 360),
            "pressure": _downsample_xy(press_t, press_v, 200),
            "markers": markers,
            "location": loc_points[:200],
        },
    }
    return summary, burst_rows


def _compute_summary_streaming(
    root_dir: Path,
    chunk_rows: list[Any],
    *,
    session_id: str,
    anchor_ns: int,
    scan: _ScanStats,
    anchor_utc_ms: int = 0,
    tz_offset_min: int = 0,
) -> dict[str, Any]:
    summary, _bursts = _compute_summary_streaming_with_bursts(
        root_dir,
        chunk_rows,
        session_id=session_id,
        anchor_ns=anchor_ns,
        scan=scan,
        anchor_utc_ms=anchor_utc_ms,
        tz_offset_min=tz_offset_min,
    )
    return summary


def _compute_summary_streaming_with_bursts(
    root_dir: Path,
    chunk_rows: list[Any],
    *,
    session_id: str,
    anchor_ns: int,
    scan: _ScanStats,
    anchor_utc_ms: int = 0,
    tz_offset_min: int = 0,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Second streaming pass: accumulators and downsampled series only.

    Accelerometer magnitudes fold into a running deviation sum around the
    scan-pass mean (population RMS, as before); HR/pressure/accelerometer
    series feed stride pickers pre-sized from the scan totals; PPG folds
    into per-burst buffers; GPS haversine runs sequentially with the first
    200 points kept; markers (inherently small, and emitted uncapped) are
    collected. Ignored streams contribute only their scan-pass counts.
    """
    acc_picker = _DownsamplePicker(scan.acc_count, 360)
    hr_picker = _DownsamplePicker(scan.hr_count, 200)
    press_picker = _DownsamplePicker(scan.pressure_count, 200)
    emit_filtered = scan.ppg_bursts_analyzed > 0
    ppg_picker = _DownsamplePicker(
        scan.ppg_filtered_total if emit_filtered else scan.ppg_candidate_count,
        400,
    )

    # Calibrate epochs once so acc_stats_between matches legacy exactly,
    # and identify PPG bursts with acc_rms_g > ACC_RMS_REJECT_G (>= 10 s)
    # so Pass 2 only buffers accel samples inside those flagged windows.
    finalized_epochs = (
        scan.epochs.finalize() if scan.epochs is not None else []
    )
    flagged_windows: list[tuple[float, float, float]] = []
    if scan.epochs is not None and scan.ppg_burst_spans:
        for b_start, b_end in scan.ppg_burst_spans:
            if (b_end - b_start) < 10.0:
                continue
            start_ms = anchor_utc_ms + round(b_start * 1000)
            end_ms = anchor_utc_ms + round(b_end * 1000)
            acc_rms_g, _ = scan.epochs.acc_stats_between(start_ms, end_ms)
            if acc_rms_g is not None and acc_rms_g > ACC_RMS_REJECT_G:
                flagged_windows.append((b_start, b_end, acc_rms_g))
    flagged_starts = [w[0] for w in flagged_windows]
    flagged_by_span: dict[tuple[float, float], tuple[int, float]] = {
        (w[0], w[1]): (idx, w[2]) for idx, w in enumerate(flagged_windows)
    }
    acc_t_by_burst: list[array[float]] = [
        array("d") for _ in flagged_windows
    ]
    acc_mag_by_burst: list[array[float]] = [
        array("d") for _ in flagged_windows
    ]

    def _streaming_burst_acc(
        start_t_s: float, end_t_s: float
    ) -> tuple[float | None, list[float], float, float] | None:
        entry = flagged_by_span.get((start_t_s, end_t_s))
        if entry is None:
            return None
        w_idx, acc_rms_g = entry
        win_t = list(acc_t_by_burst[w_idx])
        win_mag = list(acc_mag_by_burst[w_idx])
        acc_t_by_burst[w_idx] = array("d")
        acc_mag_by_burst[w_idx] = array("d")
        return _aligned_burst_acc(
            acc_rms_g, win_t, win_mag, start_t_s, end_t_s
        )

    ppg_acc = _PpgBurstAccumulator(
        ppg_picker,
        emit_filtered=emit_filtered,
        burst_acc_provider=_streaming_burst_acc if flagged_windows else None,
    )

    mean_g = scan.acc_sum / scan.acc_count if scan.acc_count else 0.0
    acc_dev_sumsq = 0.0
    acc_seen = 0
    gps_total_m = 0.0
    gps_prev: tuple[float, float] | None = None
    loc_points: list[list[float]] = []
    markers: list[dict[str, Any]] = []

    # Process accelerometer chunks before ppg_raw so flagged burst accel
    # windows are ready when _PpgBurstAccumulator flushes each PPG burst.
    ordered_chunks = [
        c for c in chunk_rows if c.stream == "accelerometer"
    ] + [c for c in chunk_rows if c.stream != "accelerometer"]

    for chunk in ordered_chunks:
        status, buffer, _count = _read_chunk(root_dir, chunk)
        if status != "used" or not buffer:
            continue
        stream = chunk.stream
        if stream == "accelerometer":
            for t_ns, x_val in buffer:
                vec = x_val or []
                if len(vec) >= 3:
                    mag = math.sqrt(vec[0] ** 2 + vec[1] ** 2 + vec[2] ** 2)
                    acc_seen += 1
                    dev = mag - mean_g
                    acc_dev_sumsq += dev * dev
                    t_s = (int(t_ns) - anchor_ns) / 1e9
                    acc_picker.feed(t_s, mag)
                    if flagged_windows:
                        w_idx = bisect_right(flagged_starts, t_s) - 1
                        if (
                            w_idx >= 0
                            and flagged_windows[w_idx][0]
                            <= t_s
                            <= flagged_windows[w_idx][1]
                        ):
                            acc_t_by_burst[w_idx].append(t_s)
                            acc_mag_by_burst[w_idx].append(mag)
        elif stream == "ppg_raw":
            for t_ns, x_val in buffer:
                vec = x_val or []
                if vec:
                    ppg_acc.feed((int(t_ns) - anchor_ns) / 1e9, float(vec[0]))
        elif stream == "heart_rate_bpm":
            for t_ns, x_val in buffer:
                vec = x_val or []
                if vec and float(vec[0]) > 0:
                    hr_picker.feed(
                        (int(t_ns) - anchor_ns) / 1e9, float(vec[0])
                    )
        elif stream == "location":
            for _t_ns, x_val in buffer:
                vec = x_val or []
                if len(vec) >= 2:
                    lat, lon = float(vec[0]), float(vec[1])
                    if len(loc_points) < 200:
                        loc_points.append([round(lat, 6), round(lon, 6)])
                    if gps_prev is not None:
                        gps_total_m += _haversine_m(gps_prev[0], gps_prev[1], lat, lon)
                    gps_prev = (lat, lon)
        elif stream == "event_marker":
            for t_ns, x_val, u_val in buffer:
                if u_val is _MISSING:
                    raise KeyError("u")
                marker_x = x_val or []
                marker_code = (
                    marker_x[1] if len(marker_x) > 1 else 1.0
                )
                markers.append(
                    {
                        "t_s": round((int(t_ns) - anchor_ns) / 1e9, 3),
                        "u_ms": int(u_val),
                        "seq": marker_x[0] if marker_x else 0,
                        "code": marker_code,
                        "label": marker_label(marker_code),
                    }
                )
        elif stream == "pressure":
            for t_ns, x_val in buffer:
                vec = x_val or []
                if not vec:
                    continue
                try:
                    p_hpa = float(vec[0])
                except (TypeError, ValueError, IndexError, KeyError):
                    continue
                if not math.isfinite(p_hpa):
                    continue
                press_picker.feed(
                    (int(t_ns) - anchor_ns) / 1e9, p_hpa
                )
        # step_counter folds into scan scalars; all other streams are ignored.

    ppg_res = ppg_acc.finalize()
    motion_rms: float | None = None
    if acc_seen:
        motion_rms = round(math.sqrt(acc_dev_sumsq / acc_seen), 4)

    # Session steps are the reboot-aware increment sum -- the same
    # increments the per-date path recorded in scan.steps_by_date.
    steps_delta: int | None = None
    if scan.step_count >= 2 and scan.step_first_x and scan.step_last_x:
        steps_delta = sum(scan.steps_by_date.values())

    activity_by_date = _collapse_activity(
        scan.minute_enmo,
        scan.worn_sec_by_date,
        scan.steps_by_date,
        scan.gps_by_date,
        tz_offset_min,
    )
    burst_rows = _to_burst_rows(
        session_id, ppg_acc.bursts, anchor_utc_ms, scan.epochs
    )
    hr_bpm_est = _gated_session_hr_bpm_est(burst_rows)
    hrv_rmssd_ms, hrv_sdnn_ms, gated_ibi_count = _gated_session_hrv_fields(
        burst_rows
    )
    session_end_ms = (
        None
        if scan.session_max_t_s is None
        else anchor_utc_ms + scan.session_max_t_s * 1000.0
    )
    body_by_date = compute_body_by_date(
        finalized_epochs,
        tz_offset_min=tz_offset_min,
        bursts=burst_rows,
        markers=markers,
        solo_hr_samples=scan.solo_hr_points,
        light_samples=scan.light_points,
        pressure_samples=scan.pressure_points,
        session_end_utc_ms=session_end_ms,
    )
    body_v5_fields = _body_v5_sensor_fields(
        solo_hr_points=scan.solo_hr_points,
        burst_rows=burst_rows,
        light_points=scan.light_points,
        pressure_points=scan.pressure_points,
        tier_b=scan.tier_b,
        tz_offset_min=tz_offset_min,
        session_end_utc_ms=session_end_ms,
        light_exclude_intervals=_known_off_intervals(finalized_epochs),
    )

    summary = {
        "session_id": session_id,
        "computed_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "chunk_count": len(chunk_rows),
        "chunk_fingerprint": chunk_fingerprint(root_dir, chunk_rows),
        "chunks_used": scan.chunks_used,
        "chunks_missing": scan.chunks_missing,
        "chunks_failed": scan.chunks_failed,
        "hr_bpm_est": hr_bpm_est,
        "hr_bpm_est_ppg_raw": ppg_res["hr_bpm_est"],
        "hw_hr_median_bpm": (
            round(scan.hr_median, 2) if scan.hr_count and scan.hr_median is not None else None
        ),
        "hrv_rmssd_ms": hrv_rmssd_ms,
        "hrv_sdnn_ms": hrv_sdnn_ms,
        "ibi_count": gated_ibi_count,
        "hrv_rmssd_ms_ppg_raw": ppg_res["hrv_rmssd_ms"],
        "hrv_sdnn_ms_ppg_raw": ppg_res["hrv_sdnn_ms"],
        "ibi_count_ppg_raw": ppg_res["ibi_count"],
        "ibi_count_raw": ppg_res["ibi_count_raw"],
        "ppg_sqi": ppg_res["ppg_sqi"],
        "ppg_bursts": ppg_res["ppg_bursts"],
        "ppg_bursts_analyzed": ppg_res["ppg_bursts_analyzed"],
        "ppg_nonfinite_samples": ppg_res["nonfinite_samples"],
        "motion_rms": motion_rms,
        "gps_distance_m": (
            round(gps_total_m, 2) if scan.stream_counts.get("location") else None
        ),
        "steps_delta": steps_delta,
        "marker_count": len(markers),
        "markers": markers,
        **_activity_summary_fields(
            activity_by_date,
            burst_count=len(burst_rows),
            hw_hr_mean_bpm=(
                round(scan.hr_sum / scan.hr_count, 2) if scan.hr_count else None
            ),
            hw_hr_n=scan.hr_count,
            acc_sample_count=scan.acc_count,
        ),
        **body_v5_fields,
        "body_algorithm_version": BODY_ALGORITHM_VERSION,
        "body": body_summary_dict(body_by_date),
        "body_by_date": body_by_date,
        "stream_counts": dict(scan.stream_counts),
        "series": {
            "ppg_filtered": ppg_picker.out,
            "hr_bpm": hr_picker.out,
            "acc_mag": acc_picker.out,
            "pressure": press_picker.out,
            "markers": markers,
            "location": loc_points,
        },
    }
    return summary, burst_rows


def compute_session_analysis(
    db: sqlite3.Connection,
    store: WearablesStore,
    *,
    session_id: str,
    user_id: str,
) -> dict[str, Any] | None:
    result = compute_session_analysis_with_rollups(
        db, store, session_id=session_id, user_id=user_id
    )
    return None if result is None else result[0]


def compute_session_analysis_with_rollups(
    db: sqlite3.Connection,
    store: WearablesStore,
    *,
    session_id: str,
    user_id: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """Summary plus DB-ready per-burst rows (user/device filled by the caller)."""
    session = WearableSessionRepo(db).get(session_id, user_id)
    if session is None:
        return None
    chunks = WearableChunkRepo(db).list(session_id, user_id)
    anchor_ns = int(session.anchor_elapsed_ns)
    anchor_utc_ms = int(session.anchor_utc_ms)
    tz_offset_min = int(session.tz_offset_min)
    scan = _scan_chunks(
        store.root_dir, chunks, anchor_ns, anchor_utc_ms, tz_offset_min
    )
    if (
        scan.out_of_order
        and scan.total_samples <= _LEGACY_REORDER_FALLBACK_MAX_SAMPLES
    ):
        return _compute_summary_legacy_with_bursts(
            store.root_dir,
            chunks,
            session_id=session_id,
            anchor_ns=anchor_ns,
            anchor_utc_ms=anchor_utc_ms,
            tz_offset_min=tz_offset_min,
        )
    if scan.out_of_order:
        logger.warning(
            "wearables: session %s has out-of-order samples (%s samples exceeds "
            "legacy reorder fallback limit %s); using streaming path without "
            "legacy reorder fallback",
            session_id,
            scan.total_samples,
            _LEGACY_REORDER_FALLBACK_MAX_SAMPLES,
        )
    return _compute_summary_streaming_with_bursts(
        store.root_dir,
        chunks,
        session_id=session_id,
        anchor_ns=anchor_ns,
        scan=scan,
        anchor_utc_ms=anchor_utc_ms,
        tz_offset_min=tz_offset_min,
    )

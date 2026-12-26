package com.potaeto.wear.acquisition

import kotlin.math.acos
import kotlin.math.sqrt

/**
 * Per-epoch stillness features from raw accelerometer vectors, used by the
 * fusion worn gate ([WornFusionGate]).
 *
 * A desk is *perfectly* still: gravity vector frozen, per-axis range at the
 * sensor noise floor. A worn wrist — even reading, even asleep — shows
 * micro-adjustments (angle drift, axis range) and periodic repositioning.
 * Stillness alone NEVER pauses capture (sleep is still too); it only arms a
 * PPG confirmation burst. See research: shipped wearables never use
 * stillness as an off-wrist criterion by itself.
 */
object StillnessDetector {

    data class EpochFeatures(
        /** RMS deviation from per-subwindow gravity means (m/s²). */
        val stillRms: Float,
        /** Max angle (deg) between consecutive subwindow gravity means. */
        val angleDriftMaxDeg: Float,
        /** Max per-axis (max-min) over the epoch (m/s²). */
        val axisRangeMax: Float,
        val sampleCount: Int,
        /** Max per-axis (p95 - p5) percentile range over the epoch (m/s²). */
        val axisP95RangeMax: Float = axisRangeMax,
    ) {
        fun isPerfectStill(): Boolean =
            sampleCount >= MIN_SAMPLES &&
                stillRms < RMS_MAX &&
                angleDriftMaxDeg < ANGLE_MAX_DEG &&
                axisP95RangeMax < P95_RANGE_MAX
    }

    /** Thresholds calibrated from on-device desk vs worn distributions. */
    const val RMS_MAX = 0.035f
    const val ANGLE_MAX_DEG = 1.0f
    const val RANGE_MAX = 0.06f
    const val P95_RANGE_MAX = 0.08f
    private const val MIN_SAMPLES = 100

    /**
     * Computes epoch features from already-drained accelerometer samples
     * (xyz triples in m/s²). [subwindow] samples form each gravity mean.
     */
    fun compute(samples: List<FloatArray>, subwindow: Int = 250): EpochFeatures {
        if (samples.isEmpty()) {
            return EpochFeatures(Float.MAX_VALUE, 180f, Float.MAX_VALUE, 0, Float.MAX_VALUE)
        }
        val means = mutableListOf<FloatArray>()
        var i = 0
        while (i < samples.size) {
            val end = minOf(i + subwindow, samples.size)
            var sx = 0.0; var sy = 0.0; var sz = 0.0
            for (j in i until end) {
                sx += samples[j][0].toDouble(); sy += samples[j][1].toDouble(); sz += samples[j][2].toDouble()
            }
            val n = (end - i).toDouble()
            means += floatArrayOf((sx / n).toFloat(), (sy / n).toFloat(), (sz / n).toFloat())
            i = end
        }
        if (means.isEmpty()) {
            return EpochFeatures(Float.MAX_VALUE, 180f, Float.MAX_VALUE, samples.size, Float.MAX_VALUE)
        }

        // still RMS: deviation from the sample's own subwindow gravity mean.
        var sqSum = 0.0
        var idx = 0
        for (mean in means) {
            var j = 0
            while (j < subwindow && idx < samples.size) {
                val s = samples[idx]
                val dx = (s[0] - mean[0]).toDouble()
                val dy = (s[1] - mean[1]).toDouble()
                val dz = (s[2] - mean[2]).toDouble()
                sqSum += dx * dx + dy * dy + dz * dz
                idx++; j++
            }
        }
        val stillRms = sqrt(sqSum / samples.size).toFloat()

        var angleMax = 0f
        for (k in 1 until means.size) {
            angleMax = maxOf(angleMax, angleDeg(means[k - 1], means[k]))
        }
        val n = samples.size
        val xs = FloatArray(n)
        val ys = FloatArray(n)
        val zs = FloatArray(n)
        var maxX = -Float.MAX_VALUE; var maxY = -Float.MAX_VALUE; var maxZ = -Float.MAX_VALUE
        var minX = Float.MAX_VALUE; var minY = Float.MAX_VALUE; var minZ = Float.MAX_VALUE
        for (k in 0 until n) {
            val s = samples[k]
            val x = s[0]; val y = s[1]; val z = s[2]
            xs[k] = x; ys[k] = y; zs[k] = z
            if (x > maxX) maxX = x; if (x < minX) minX = x
            if (y > maxY) maxY = y; if (y < minY) minY = y
            if (z > maxZ) maxZ = z; if (z < minZ) minZ = z
        }
        val axisRange = maxOf(maxX - minX, maxY - minY, maxZ - minZ)
        xs.sort(); ys.sort(); zs.sort()
        val axisP95Range = maxOf(
            percentile(xs, 0.95) - percentile(xs, 0.05),
            percentile(ys, 0.95) - percentile(ys, 0.05),
            percentile(zs, 0.95) - percentile(zs, 0.05),
        )
        return EpochFeatures(stillRms, angleMax, axisRange, n, axisP95Range)
    }

    private fun percentile(sorted: FloatArray, q: Double): Float {
        if (sorted.isEmpty()) return 0f
        if (sorted.size == 1) return sorted[0]
        val pos = q * (sorted.size - 1)
        val lo = pos.toInt()
        val hi = minOf(lo + 1, sorted.size - 1)
        val frac = (pos - lo).toFloat()
        return sorted[lo] + (sorted[hi] - sorted[lo]) * frac
    }

    private fun angleDeg(a: FloatArray, b: FloatArray): Float {
        val na = sqrt((a[0] * a[0] + a[1] * a[1] + a[2] * a[2]).toDouble())
        val nb = sqrt((b[0] * b[0] + b[1] * b[1] + b[2] * b[2]).toDouble())
        if (na < 1e-6 || nb < 1e-6) return 0f
        val dot = (a[0] * b[0] + a[1] * b[1] + a[2] * b[2]) / (na * nb)
        return Math.toDegrees(acos(dot.coerceIn(-1.0, 1.0))).toFloat()
    }
}

/**
 * Verdict of one confirmatory PPG burst for worn detection.
 *
 * [NO_VERDICT] means the burst never ran (refused/skipped before or during
 * registration, or produced no PPG samples at all): it carries no evidence
 * either way and must leave the gate unchanged - feeding it as NEGATIVE was
 * the overnight false-pause bug class.
 */
enum class PpgVerdict { POSITIVE, NEGATIVE, INCONCLUSIVE, NO_VERDICT }

/**
 * Production on-watch judge for a confirmation burst (the cheap gate).
 *
 * Why not the full IBI-based judge: the watch has no inter-beat-interval
 * source - the HAL exposes raw PPG plus a hardware HR estimate, and deriving
 * IBIs needs on-watch peak detection/filtering that does not exist here.
 * Analyzing burst pulsatility in full stays server-side on the uploaded
 * chunks; on-watch we confirm/refute cheaply from what is actually
 * measurable: a full window of samples, DC in the plausible skin range
 * (air reads ~0, saturated desk reflection pins high; skin DC on this HAL
 * measured in the 100k-900k window), and a fresh plausible hardware HR lock
 * collected during the burst window (the Collector clears its last-HR at
 * burst start, so a stale pre-burst HR can never validate the burst).
 */
object CheapPpgJudge {

    /** A 20 s burst at FASTEST sampling yields far more; below this it produced nothing usable. */
    const val MIN_SAMPLES = 100

    fun judge(
        sampleCount: Int,
        dcMean: Double,
        hrBpm: Float?,
        routine: Boolean = false,
    ): PpgVerdict {
        if (sampleCount <= 0) return PpgVerdict.NO_VERDICT
        if (sampleCount < MIN_SAMPLES) {
            return if (routine) PpgVerdict.INCONCLUSIVE else PpgVerdict.NEGATIVE
        }
        if (dcMean < 1_000.0 || dcMean > 5_000_000.0) return PpgVerdict.NEGATIVE
        val hr = hrBpm ?: return PpgVerdict.INCONCLUSIVE
        if (hr <= 0f) return PpgVerdict.INCONCLUSIVE
        return if (hr in 35f..200f) PpgVerdict.POSITIVE else PpgVerdict.INCONCLUSIVE
    }
}

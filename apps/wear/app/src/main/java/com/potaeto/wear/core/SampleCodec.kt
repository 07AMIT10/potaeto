package com.potaeto.wear.core

import kotlin.math.ceil

/**
 * Pure JVM sample encoder and per-stream data-quality monitor.
 *
 * Preserves the full [values] vector (`x: [v0, v1, ...]`) and monotonic
 * `SensorEvent.timestamp` (`t`) alongside an anchor-derived UTC timestamp (`u`).
 */
object SampleCodec {

    const val SCHEMA_VERSION = 1

    /** Compute UTC epoch ms from a session-start `(anchorUtcMs, anchorElapsedNs)` pair. */
    fun deriveUtcMs(anchorUtcMs: Long, anchorElapsedNs: Long, eventElapsedNs: Long): Long {
        val deltaNs = eventElapsedNs - anchorElapsedNs
        return anchorUtcMs + (deltaNs / 1_000_000L)
    }

    /** Encode one sample as a compact NDJSON line, preserving every element of [values]. */
    fun encode(
        stream: String,
        elapsedNs: Long,
        utcMs: Long,
        accuracy: Int,
        values: FloatArray,
        sequence: Long,
    ): String {
        require(values.isNotEmpty()) { "sample values vector must not be empty" }
        val sb = StringBuilder(96 + values.size * 12)
        sb.append("{\"v\":").append(SCHEMA_VERSION)
        sb.append(",\"s\":\"").append(escapeJson(stream))
        sb.append("\",\"t\":").append(elapsedNs)
        sb.append(",\"u\":").append(utcMs)
        sb.append(",\"a\":").append(accuracy)
        sb.append(",\"x\":[")
        for (i in values.indices) {
            if (i > 0) sb.append(',')
            val v = values[i]
            require(v.isFinite()) { "non-finite sample value at index $i" }
            sb.append(formatFloat(v))
        }
        sb.append("],\"q\":").append(sequence).append('}')
        return sb.toString()
    }

    private fun formatFloat(v: Float): String {
        // Float.toString is the shortest representation that round-trips exactly and
        // is valid JSON (including exponent form). String.format("%.6f") parsed a
        // format spec on every value and dominated writer CPU at 25 Hz.
        return v.toString()
    }

    private fun escapeJson(raw: String): String {
        val sb = StringBuilder(raw.length)
        for (ch in raw) {
            when (ch) {
                '\\' -> sb.append("\\\\")
                '"' -> sb.append("\\\"")
                '\n' -> sb.append("\\n")
                '\r' -> sb.append("\\r")
                '\t' -> sb.append("\\t")
                else -> sb.append(ch)
            }
        }
        return sb.toString()
    }
}

/** Bounded streaming quality summary for one sensor stream. */
class DataQualityTracker(
    private val expectedPeriodUs: Int = 0,
    private val maxStoredDeltas: Int = 4096,
) {
    var count: Long = 0L
        private set
    var firstElapsedNs: Long? = null
        private set
    var lastElapsedNs: Long? = null
        private set
    var duplicateTimestamps: Long = 0L
        private set
    var regressingTimestamps: Long = 0L
        private set
    var gapCount: Long = 0L
        private set
    var nonFiniteCount: Long = 0L
        private set
    var maxVectorLength: Int = 0
        private set
    var minVectorLength: Int = Int.MAX_VALUE
        private set

    private val accuracyCounts = LinkedHashMap<Int, Long>()
    private val deltasMs = DoubleArray(maxStoredDeltas)
    private var deltaCount = 0
    private var deltaWriteIndex = 0
    private var minDtMs = Double.POSITIVE_INFINITY
    private var maxDtMs = 0.0

    fun record(elapsedNs: Long, accuracy: Int, values: FloatArray): Boolean {
        if (values.isEmpty() || values.any { !it.isFinite() }) {
            nonFiniteCount += 1L
            return false
        }
        if (values.size > maxVectorLength) maxVectorLength = values.size
        if (values.size < minVectorLength) minVectorLength = values.size

        val prev = lastElapsedNs
        if (firstElapsedNs == null) {
            firstElapsedNs = elapsedNs
        }
        if (prev != null) {
            val dtNs = elapsedNs - prev
            when {
                dtNs == 0L -> duplicateTimestamps += 1L
                dtNs < 0L -> regressingTimestamps += 1L
                else -> {
                    val dtMs = dtNs / 1_000_000.0
                    if (dtMs < minDtMs) minDtMs = dtMs
                    if (dtMs > maxDtMs) maxDtMs = dtMs
                    deltasMs[deltaWriteIndex] = dtMs
                    deltaWriteIndex = (deltaWriteIndex + 1) % maxStoredDeltas
                    if (deltaCount < maxStoredDeltas) deltaCount += 1

                    val gapThresholdMs = if (expectedPeriodUs > 0) {
                        maxOf(50.0, (expectedPeriodUs / 1000.0) * 2.5)
                    } else {
                        500.0
                    }
                    if (dtMs > gapThresholdMs) {
                        gapCount += 1L
                    }
                }
            }
        }
        if (prev == null || elapsedNs >= prev) {
            lastElapsedNs = elapsedNs
        }
        count += 1L
        accuracyCounts[accuracy] = (accuracyCounts[accuracy] ?: 0L) + 1L
        return true
    }

    fun observedHz(): Double {
        val start = firstElapsedNs ?: return 0.0
        val end = lastElapsedNs ?: return 0.0
        val spanNs = end - start
        if (count < 2L || spanNs <= 0L) return 0.0
        return (count - 1).toDouble() / (spanNs / 1_000_000_000.0)
    }

    fun summary(): QualitySummary {
        val sorted = if (deltaCount == 0) {
            DoubleArray(0)
        } else {
            deltasMs.copyOfRange(0, deltaCount).apply { sort() }
        }
        return QualitySummary(
            count = count,
            observedHz = observedHz(),
            minDtMs = if (sorted.isEmpty()) 0.0 else minDtMs,
            medianDtMs = percentile(sorted, 0.50),
            p95DtMs = percentile(sorted, 0.95),
            p99DtMs = percentile(sorted, 0.99),
            maxDtMs = if (sorted.isEmpty()) 0.0 else maxDtMs,
            duplicateTimestamps = duplicateTimestamps,
            regressingTimestamps = regressingTimestamps,
            gapCount = gapCount,
            nonFiniteCount = nonFiniteCount,
            minVectorLength = if (minVectorLength == Int.MAX_VALUE) 0 else minVectorLength,
            maxVectorLength = maxVectorLength,
            accuracyCounts = accuracyCounts.toMap(),
        )
    }

    private fun percentile(sorted: DoubleArray, p: Double): Double {
        if (sorted.isEmpty()) return 0.0
        val idx = ceil(p * sorted.size).toInt().coerceIn(1, sorted.size) - 1
        return sorted[idx]
    }
}

data class QualitySummary(
    val count: Long,
    val observedHz: Double,
    val minDtMs: Double,
    val medianDtMs: Double,
    val p95DtMs: Double,
    val p99DtMs: Double,
    val maxDtMs: Double,
    val duplicateTimestamps: Long,
    val regressingTimestamps: Long,
    val gapCount: Long,
    val nonFiniteCount: Long,
    val minVectorLength: Int,
    val maxVectorLength: Int,
    val accuracyCounts: Map<Int, Long>,
)

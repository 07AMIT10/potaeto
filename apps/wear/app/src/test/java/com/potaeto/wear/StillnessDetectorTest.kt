package com.potaeto.wear

import com.potaeto.wear.acquisition.CheapPpgJudge
import com.potaeto.wear.acquisition.PpgVerdict
import com.potaeto.wear.acquisition.StillnessDetector
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.cos
import kotlin.math.sin

class StillnessDetectorTest {

    @Test
    fun `desk epoch with single bump or noise spike still counts as perfect still`() {
        // 60 s @ 25 Hz on a flat desk: tiny sensor floor noise plus isolated
        // bump/noise spikes (0.064, 0.085, 0.132, 0.740 m/s^2) that used to
        // blow past raw max-min RANGE_MAX = 0.06.
        val spikes = mapOf(
            200 to 0.064f,
            500 to 0.085f,
            900 to 0.132f,
            1200 to 0.740f,
        )
        val samples = List(1500) { i ->
            val floor = ((i % 5) - 2) * 0.002f
            val spike = spikes[i] ?: 0f
            floatArrayOf(floor + spike, -floor, 9.80665f + floor)
        }
        val f = StillnessDetector.compute(samples)
        assertTrue("Expected raw axisRangeMax > 0.7, got ${f.axisRangeMax}", f.axisRangeMax > 0.7f)
        assertTrue("Expected axisP95RangeMax < 0.08, got ${f.axisP95RangeMax}", f.axisP95RangeMax < StillnessDetector.P95_RANGE_MAX)
        assertTrue("Expected stillRms < 0.035, got ${f.stillRms}", f.stillRms < StillnessDetector.RMS_MAX)
        assertTrue("Expected angleDriftMaxDeg < 1.0, got ${f.angleDriftMaxDeg}", f.angleDriftMaxDeg < StillnessDetector.ANGLE_MAX_DEG)
        assertTrue("Desk epoch with isolated noise spikes must be perfect-still", f.isPerfectStill())
    }

    @Test
    fun `desk epoch with single 0_15 spike counts as still`() {
        val samples = MutableList(1500) { i ->
            val jitter = if (i % 2 == 0) 0.003f else -0.003f
            floatArrayOf(jitter, jitter, 9.80665f)
        }
        samples[750] = floatArrayOf(0.15f, 0f, 9.80665f)
        val f = StillnessDetector.compute(samples)
        assertTrue(f.axisRangeMax >= 0.15f)
        assertTrue(f.axisP95RangeMax < StillnessDetector.P95_RANGE_MAX)
        assertTrue(f.isPerfectStill())
    }

    @Test
    fun `worn moving epoch does not count as still`() {
        // Continuous wrist micro-movements above noise floor across the epoch.
        val samples = List(1500) { i ->
            val t = i * 0.04f
            floatArrayOf(sin(t) * 0.18f, cos(t * 1.3f) * 0.14f, 9.80665f + sin(t * 0.5f) * 0.08f)
        }
        val f = StillnessDetector.compute(samples)
        assertTrue(f.axisP95RangeMax >= StillnessDetector.P95_RANGE_MAX)
        assertFalse(f.isPerfectStill())
    }

    @Test
    fun `wrist lift epoch breaks stillness via angle drift`() {
        // Stationary for 30 s, then rotated by ~10 deg and stationary for 30 s.
        val rad = Math.toRadians(10.0)
        val g = 9.80665
        val gx = (g * sin(rad)).toFloat()
        val gz = (g * cos(rad)).toFloat()
        val samples = List(1500) { i ->
            if (i < 750) floatArrayOf(0f, 0f, g.toFloat()) else floatArrayOf(gx, 0f, gz)
        }
        val f = StillnessDetector.compute(samples)
        assertTrue(f.angleDriftMaxDeg > 5f)
        assertFalse(f.isPerfectStill())
    }

    @Test
    fun `negative gravity values compute accurate range`() {
        // Watch lying face down (-Z gravity): verifies max initialization uses -Float.MAX_VALUE.
        val samples = List(1500) { i ->
            val noise = if (i % 2 == 0) 0.002f else -0.002f
            floatArrayOf(noise, noise, -9.80665f + noise)
        }
        val f = StillnessDetector.compute(samples)
        assertTrue(f.axisRangeMax < 0.01f)
        assertTrue(f.axisP95RangeMax < 0.01f)
        assertTrue(f.isPerfectStill())
    }

    @Test
    fun `too few samples never counts as still`() {
        val samples = List(50) { floatArrayOf(0f, 0f, 9.80665f) }
        val f = StillnessDetector.compute(samples)
        assertFalse(f.isPerfectStill())
    }

    // ---- CheapPpgJudge with live measured the target watch distributions ------------

    @Test
    fun `on-wrist 476k DC with HR lock is positive and without HR lock is inconclusive`() {
        assertEquals(
            PpgVerdict.POSITIVE,
            CheapPpgJudge.judge(sampleCount = 600, dcMean = 475_555.0, hrBpm = 72f, routine = false),
        )
        assertEquals(
            PpgVerdict.POSITIVE,
            CheapPpgJudge.judge(sampleCount = 600, dcMean = 475_555.0, hrBpm = 72f, routine = true),
        )
        assertEquals(
            PpgVerdict.INCONCLUSIVE,
            CheapPpgJudge.judge(sampleCount = 600, dcMean = 475_555.0, hrBpm = null, routine = false),
        )
        assertEquals(
            PpgVerdict.INCONCLUSIVE,
            CheapPpgJudge.judge(sampleCount = 600, dcMean = 475_555.0, hrBpm = null, routine = true),
        )
    }

    @Test
    fun `flat desk 15_2M rail DC is negative for both confirmation and routine bursts`() {
        assertEquals(
            PpgVerdict.NEGATIVE,
            CheapPpgJudge.judge(sampleCount = 600, dcMean = 15_214_565.0, hrBpm = null, routine = false),
        )
        assertEquals(
            PpgVerdict.NEGATIVE,
            CheapPpgJudge.judge(sampleCount = 600, dcMean = 15_214_565.0, hrBpm = null, routine = true),
        )
        // Even if a stale/bogus HR were somehow present, 15.2M saturated DC is still NEGATIVE.
        assertEquals(
            PpgVerdict.NEGATIVE,
            CheapPpgJudge.judge(sampleCount = 600, dcMean = 15_214_565.0, hrBpm = 72f, routine = true),
        )
    }

    @Test
    fun `routine burst with too few samples is inconclusive not negative`() {
        // Guards against an early-aborted or unpopulated routine burst falsely pausing capture.
        assertEquals(
            PpgVerdict.INCONCLUSIVE,
            CheapPpgJudge.judge(sampleCount = 40, dcMean = 15_214_565.0, hrBpm = null, routine = true),
        )
        assertEquals(
            PpgVerdict.NO_VERDICT,
            CheapPpgJudge.judge(sampleCount = 0, dcMean = 0.0, hrBpm = null, routine = true),
        )
    }
}

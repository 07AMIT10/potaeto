package com.potaeto.wear

import com.potaeto.wear.core.DataQualityTracker
import com.potaeto.wear.core.SampleCodec
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class SampleCodecTest {

    @Test
    fun `encode preserves all channels without aliasing gyro y axis`() {
        val values = floatArrayOf(1.25f, -2.5f, 3.75f, 4.5f)
        val utc = SampleCodec.deriveUtcMs(
            anchorUtcMs = 1_765_195_200_000L,
            anchorElapsedNs = 1_000_000_000L,
            eventElapsedNs = 1_020_000_000L,
        )
        assertEquals(1_765_195_200_020L, utc)

        val line = SampleCodec.encode(
            stream = "gyroscope",
            elapsedNs = 1_020_000_000L,
            utcMs = utc,
            accuracy = 3,
            values = values,
            sequence = 7L,
        )
        val obj = JSONObject(line)
        assertEquals(1, obj.getInt("v"))
        assertEquals("gyroscope", obj.getString("s"))
        assertEquals(1_020_000_000L, obj.getLong("t"))
        assertEquals(1_765_195_200_020L, obj.getLong("u"))
        assertEquals(3, obj.getInt("a"))
        assertEquals(7L, obj.getLong("q"))
        val arr = obj.getJSONArray("x")
        assertEquals(4, arr.length())
        assertEquals(1.25, arr.getDouble(0), 1e-5)
        assertEquals(-2.5, arr.getDouble(1), 1e-5)
        assertEquals(3.75, arr.getDouble(2), 1e-5)
        assertEquals(4.5, arr.getDouble(3), 1e-5)
    }

    @Test
    fun `encoded floats are valid json for extreme values`() {
        val values = floatArrayOf(1e-9f, -0f, 3.4028235e38f, 1.0E-5f, 123456.78f)
        val line = SampleCodec.encode(
            stream = "accelerometer",
            elapsedNs = 1L,
            utcMs = 2L,
            accuracy = 0,
            values = values,
            sequence = 0L,
        )
        val arr = JSONObject(line).getJSONArray("x")
        assertEquals(values.size, arr.length())
        for (i in values.indices) {
            // Float.toString is the shortest string that round-trips to the same Float,
            // so compare after narrowing the parsed double back to Float.
            assertEquals(values[i], arr.getDouble(i).toFloat(), 0.0f)
        }
    }

    @Test
    fun `quality tracker records intervals gaps regressions and non-finite values`() {
        val tracker = DataQualityTracker(expectedPeriodUs = 20_000)
        assertTrue(tracker.record(100_000_000L, 3, floatArrayOf(0.1f, 0.2f)))
        assertTrue(tracker.record(120_000_000L, 3, floatArrayOf(0.2f, 0.3f)))
        assertTrue(tracker.record(140_000_000L, 3, floatArrayOf(0.3f, 0.4f)))
        // Duplicate timestamp
        assertTrue(tracker.record(140_000_000L, 3, floatArrayOf(0.3f, 0.4f)))
        // Regressing timestamp
        assertTrue(tracker.record(130_000_000L, 3, floatArrayOf(0.3f, 0.4f)))
        // Large gap (100 ms > 50 ms threshold)
        assertTrue(tracker.record(240_000_000L, 2, floatArrayOf(0.4f, 0.5f)))
        // Non-finite rejected
        assertFalse(tracker.record(260_000_000L, 2, floatArrayOf(Float.NaN, 0.5f)))

        val s = tracker.summary()
        assertEquals(6L, s.count)
        assertEquals(1L, s.duplicateTimestamps)
        assertEquals(1L, s.regressingTimestamps)
        assertEquals(1L, s.gapCount)
        assertEquals(1L, s.nonFiniteCount)
        assertEquals(2, s.minVectorLength)
        assertEquals(2, s.maxVectorLength)
        assertEquals(20.0, s.medianDtMs, 0.1)
        assertEquals(100.0, s.maxDtMs, 0.1)
    }
}

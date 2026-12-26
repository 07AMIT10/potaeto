package com.potaeto.wear

import com.potaeto.wear.acquisition.WristHysteresis
import com.potaeto.wear.acquisition.WristTransition
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class WristHysteresisTest {

    private fun feed(h: WristHysteresis, onWrist: Boolean, elapsedMs: Long): WristTransition =
        h.onReading(onWrist = onWrist, elapsedMs = elapsedMs)

    @Test
    fun `single off reading is not trusted`() {
        val h = WristHysteresis()
        assertEquals(WristTransition.NONE, feed(h, onWrist = false, elapsedMs = 1_000))
    }

    @Test
    fun `two consecutive off readings pause capture`() {
        val h = WristHysteresis()
        assertEquals(WristTransition.NONE, feed(h, false, 1_000))
        assertEquals(WristTransition.WENT_OFF, feed(h, false, 1_200))
    }

    @Test
    fun `an on reading resets the off streak`() {
        val h = WristHysteresis()
        assertEquals(WristTransition.NONE, feed(h, false, 1_000))
        assertEquals(WristTransition.NONE, feed(h, true, 1_100))
        assertEquals(WristTransition.NONE, feed(h, false, 1_200))
        assertEquals(WristTransition.WENT_OFF, feed(h, false, 1_300))
    }

    @Test
    fun `sixty seconds off confirms even with a single slow reading`() {
        val h = WristHysteresis(offReadingsToConfirm = Int.MAX_VALUE, offDurationMsToConfirm = 60_000)
        assertEquals(WristTransition.NONE, feed(h, false, 10_000))
        assertEquals(WristTransition.NONE, feed(h, false, 69_999))
        assertEquals(WristTransition.WENT_OFF, feed(h, false, 70_000))
    }

    @Test
    fun `back on wrist resumes on the first on reading when confirm is one`() {
        val h = WristHysteresis(onReadingsToConfirm = 1)
        feed(h, false, 1_000)
        assertEquals(WristTransition.WENT_OFF, feed(h, false, 1_100))
        assertEquals(WristTransition.WENT_ON, feed(h, true, 2_000))
    }

    @Test
    fun `single stray on reading does not resume at default confirm of three`() {
        val h = WristHysteresis()
        feed(h, false, 1_000)
        assertEquals(WristTransition.WENT_OFF, feed(h, false, 1_100))
        assertEquals(WristTransition.NONE, feed(h, true, 2_000))
        assertEquals(WristTransition.NONE, feed(h, true, 2_100))
        assertEquals(WristTransition.WENT_ON, feed(h, true, 2_200))
    }

    @Test
    fun `on confirmation streak is configurable`() {
        val h = WristHysteresis(onReadingsToConfirm = 2)
        feed(h, false, 1_000)
        assertEquals(WristTransition.WENT_OFF, feed(h, false, 1_100))
        assertEquals(WristTransition.NONE, feed(h, true, 2_000))
        assertEquals(WristTransition.WENT_ON, feed(h, true, 2_100))
    }

    @Test
    fun `stale off timestamp does not confirm while readings keep arriving on wrist`() {
        val h = WristHysteresis(offReadingsToConfirm = Int.MAX_VALUE, offDurationMsToConfirm = 60_000)
        assertEquals(WristTransition.NONE, feed(h, false, 0))
        assertEquals(WristTransition.NONE, feed(h, true, 100))
        // The off window restarted: 60s counted from the next off reading, not from 0.
        assertEquals(WristTransition.NONE, feed(h, false, 59_999))
        assertEquals(WristTransition.NONE, feed(h, false, 119_998))
        assertEquals(WristTransition.WENT_OFF, feed(h, false, 119_999))
    }

    @Test
    fun `timer backstop confirms after sixty seconds without another reading`() {
        val h = WristHysteresis(offReadingsToConfirm = Int.MAX_VALUE, offDurationMsToConfirm = 60_000)
        assertEquals(WristTransition.NONE, feed(h, false, 5_000))
        assertTrue(h.offPending)
        assertEquals(WristTransition.NONE, h.onElapsed(64_999))
        assertEquals(WristTransition.WENT_OFF, h.onElapsed(65_000))
        assertFalse(h.offPending)
    }

    @Test
    fun `single on reading confirms after duration even without more readings`() {
        // Sparse change-only HAL (live overnight evidence): one 1.0 then silence.
        val h = WristHysteresis(onReadingsToConfirm = Int.MAX_VALUE, onDurationMsToConfirm = 60_000)
        feed(h, false, 1_000)
        assertEquals(WristTransition.WENT_OFF, feed(h, false, 1_100))
        assertEquals(WristTransition.NONE, feed(h, true, 10_000))
        assertTrue(h.onPending)
        assertEquals(WristTransition.NONE, feed(h, true, 69_999))
        assertEquals(WristTransition.WENT_ON, feed(h, true, 70_000))
        assertFalse(h.onPending)
    }

    @Test
    fun `timer backstop confirms pending on streak without another reading`() {
        val h = WristHysteresis(onReadingsToConfirm = Int.MAX_VALUE, onDurationMsToConfirm = 60_000)
        feed(h, false, 1_000)
        assertEquals(WristTransition.WENT_OFF, feed(h, false, 1_100))
        assertEquals(WristTransition.NONE, feed(h, true, 10_000))
        assertTrue(h.onPending)
        assertEquals(WristTransition.NONE, h.onElapsed(69_999))
        assertEquals(WristTransition.WENT_ON, h.onElapsed(70_000))
        assertFalse(h.onPending)
    }

    @Test
    fun `an off reading clears a pending on streak`() {
        val h = WristHysteresis(onReadingsToConfirm = Int.MAX_VALUE, onDurationMsToConfirm = 60_000)
        feed(h, false, 1_000)
        assertEquals(WristTransition.WENT_OFF, feed(h, false, 1_100))
        assertEquals(WristTransition.NONE, feed(h, true, 10_000))
        assertTrue(h.onPending)
        assertEquals(WristTransition.NONE, feed(h, false, 20_000))
        assertFalse(h.onPending)
        assertEquals(WristTransition.NONE, h.onElapsed(120_000))
    }

    @Test
    fun `timer backstop does nothing once an on reading cleared the off streak`() {
        val h = WristHysteresis(offReadingsToConfirm = Int.MAX_VALUE, offDurationMsToConfirm = 60_000)
        feed(h, false, 5_000)
        feed(h, true, 6_000)
        assertFalse(h.offPending)
        assertEquals(WristTransition.NONE, h.onElapsed(120_000))
    }

    @Test
    fun `confirmed off state is exposed for fusion wiring`() {
        val h = WristHysteresis()
        assertFalse(h.isConfirmedOff)
        feed(h, false, 1_000)
        assertFalse(h.isConfirmedOff)
        feed(h, false, 1_100)
        assertTrue(h.isConfirmedOff)
        feed(h, true, 2_000)
        feed(h, true, 2_100)
        feed(h, true, 2_200)
        assertFalse(h.isConfirmedOff)
    }

    @Test
    fun `force confirmed off makes optical on readings the resume authority`() {
        // Fusion pause forces the hysteresis off so debounced on readings can
        // produce WENT_ON (and thus resume) even though optical never confirmed off.
        val h = WristHysteresis()
        h.forceConfirmedOff()
        assertTrue(h.isConfirmedOff)
        assertEquals(WristTransition.NONE, feed(h, true, 2_000))
        assertEquals(WristTransition.NONE, feed(h, true, 2_100))
        assertEquals(WristTransition.WENT_ON, feed(h, true, 2_200))
    }

    @Test
    fun `force confirmed off clears a pending on streak`() {
        val h = WristHysteresis()
        feed(h, false, 1_000)
        assertEquals(WristTransition.WENT_OFF, feed(h, false, 1_100))
        assertEquals(WristTransition.NONE, feed(h, true, 2_000))
        assertTrue(h.onPending)
        h.forceConfirmedOff()
        assertFalse(h.onPending)
        // The stale on reading no longer counts: three fresh readings are needed.
        assertEquals(WristTransition.NONE, feed(h, true, 3_000))
        assertEquals(WristTransition.NONE, feed(h, true, 3_100))
        assertEquals(WristTransition.WENT_ON, feed(h, true, 3_200))
    }

    @Test
    fun `force confirmed on clears off state so future off readings count fresh`() {
        val h = WristHysteresis()
        feed(h, false, 1_000)
        assertEquals(WristTransition.WENT_OFF, feed(h, false, 1_100))
        h.forceConfirmedOn()
        assertFalse(h.isConfirmedOff)
        assertEquals(WristTransition.NONE, feed(h, false, 5_000))
        assertEquals(WristTransition.WENT_OFF, feed(h, false, 5_100))
    }

    @Test
    fun `reset forgets an active off state so a new session starts on wrist`() {
        val h = WristHysteresis()
        feed(h, false, 1_000)
        assertEquals(WristTransition.WENT_OFF, feed(h, false, 1_100))
        h.reset()
        assertEquals(WristTransition.NONE, feed(h, false, 2_000))
        assertEquals(WristTransition.WENT_OFF, feed(h, false, 2_100))
    }
}

package com.potaeto.wear

import com.potaeto.wear.acquisition.PressureMotionGate
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class PressureMotionGateTest {

    @Test
    fun `starts on and turns off only after the still timeout`() {
        val gate = PressureMotionGate(stillTimeoutMs = 180_000L)
        gate.configure(enabled = true, nowMs = 1_000L)
        assertTrue(gate.isOn)

        // Still, but not yet past the timeout: no transition.
        assertNull(gate.evaluate(nowMs = 60_000L, motionNow = false))
        assertTrue(gate.isOn)

        // Reaching the timeout parks the barometer.
        assertEquals(false, gate.evaluate(nowMs = 181_000L, motionNow = false))
        assertFalse(gate.isOn)
        assertNull(gate.evaluate(nowMs = 400_000L, motionNow = false))
        assertFalse(gate.isOn)
    }

    @Test
    fun `motion wakes the gate immediately and resets the still timer`() {
        val gate = PressureMotionGate(stillTimeoutMs = 180_000L)
        gate.configure(enabled = true, nowMs = 0L)
        assertEquals(false, gate.evaluate(nowMs = 180_000L, motionNow = false))
        assertFalse(gate.isOn)

        // A step/motion epoch turns it back on.
        assertEquals(true, gate.evaluate(nowMs = 200_000L, motionNow = true))
        assertTrue(gate.isOn)
        // Already on: motion causes no extra transition.
        assertNull(gate.evaluate(nowMs = 201_000L, motionNow = true))

        // Timer was reset at 201_000; still off-boundary is now 381_000.
        assertNull(gate.evaluate(nowMs = 380_999L, motionNow = false))
        assertEquals(false, gate.evaluate(nowMs = 381_000L, motionNow = false))
    }

    @Test
    fun `disabled gate stays on and never transitions`() {
        val gate = PressureMotionGate(stillTimeoutMs = 1_000L)
        gate.configure(enabled = false, nowMs = 0L)
        assertTrue(gate.isOn)
        assertNull(gate.evaluate(nowMs = 999_999L, motionNow = false))
        assertNull(gate.evaluate(nowMs = 1_000_000L, motionNow = true))
        assertTrue(gate.isOn)
    }

    @Test
    fun `wrist resume restarts the still window and turns the gate on`() {
        val gate = PressureMotionGate(stillTimeoutMs = 180_000L)
        gate.configure(enabled = true, nowMs = 0L)
        assertEquals(false, gate.evaluate(nowMs = 180_000L, motionNow = false))
        assertFalse(gate.isOn)

        gate.onResume(nowMs = 500_000L)
        assertTrue(gate.isOn)
        assertNull(gate.evaluate(nowMs = 679_999L, motionNow = false))
        assertEquals(false, gate.evaluate(nowMs = 680_000L, motionNow = false))
    }
}

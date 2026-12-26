package com.potaeto.wear

import com.potaeto.wear.core.ClockHealth
import com.potaeto.wear.core.ClockSource
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ClockHealthTest {

    private val rtc2021Ms = 1_615_234_178_000L // 2021-03-08T20:09:38Z
    private val server2026Ms = 1_797_960_445_000L // 2026-12-22T17:27:25Z

    @Test
    fun `detects implausible pre-2025 RTC clock`() {
        assertFalse(ClockHealth.isClockSane(rtc2021Ms))
        assertFalse(ClockHealth.isClockSane(0L))
        assertTrue(ClockHealth.isClockSane(server2026Ms))
    }

    @Test
    fun `returns UNTRUSTED when clock is 2021 and no server ref exists`() {
        val res = ClockHealth.resolve(
            rawNowUtcMs = rtc2021Ms,
            nowElapsedMs = 60_000L,
            bootCount = 7,
            refServerUtcMs = 0L,
            refServerElapsedMs = -1L,
            refBootCount = -1,
        )
        assertEquals(ClockSource.UNTRUSTED, res.source)
        assertFalse(res.isTrusted)
        assertEquals(rtc2021Ms, res.utcMs)
    }

    @Test
    fun `corrects 2021 clock using same-boot monotonic server reference`() {
        val res = ClockHealth.resolve(
            rawNowUtcMs = rtc2021Ms + 120_000L,
            nowElapsedMs = 180_000L,
            bootCount = 7,
            refServerUtcMs = server2026Ms,
            refServerElapsedMs = 60_000L,
            refBootCount = 7,
        )
        assertEquals(ClockSource.SERVER_CORRECTED, res.source)
        assertTrue(res.isTrusted)
        assertEquals(server2026Ms + 120_000L, res.utcMs)
    }

    @Test
    fun `ignores server reference from a different boot`() {
        val res = ClockHealth.resolve(
            rawNowUtcMs = rtc2021Ms,
            nowElapsedMs = 180_000L,
            bootCount = 8,
            refServerUtcMs = server2026Ms,
            refServerElapsedMs = 60_000L,
            refBootCount = 7,
        )
        assertEquals(ClockSource.UNTRUSTED, res.source)
        assertEquals(rtc2021Ms, res.utcMs)
    }

    @Test
    fun `ignores server reference when elapsed clock went backwards`() {
        val res = ClockHealth.resolve(
            rawNowUtcMs = rtc2021Ms,
            nowElapsedMs = 10_000L,
            bootCount = 7,
            refServerUtcMs = server2026Ms,
            refServerElapsedMs = 60_000L,
            refBootCount = 7,
        )
        assertEquals(ClockSource.UNTRUSTED, res.source)
    }

    @Test
    fun `keeps SYSTEM source when skew is within tolerance`() {
        val res = ClockHealth.resolve(
            rawNowUtcMs = server2026Ms + 5_000L,
            nowElapsedMs = 90_000L,
            bootCount = 7,
            refServerUtcMs = server2026Ms,
            refServerElapsedMs = 60_000L,
            refBootCount = 7,
        )
        assertEquals(ClockSource.SYSTEM, res.source)
        assertEquals(server2026Ms + 5_000L, res.utcMs)
    }

    @Test
    fun `corrects sane clock when drifted beyond 60s from server`() {
        val res = ClockHealth.resolve(
            rawNowUtcMs = server2026Ms + 600_000L,
            nowElapsedMs = 60_000L,
            bootCount = 7,
            refServerUtcMs = server2026Ms,
            refServerElapsedMs = 60_000L,
            refBootCount = 7,
        )
        assertEquals(ClockSource.SERVER_CORRECTED, res.source)
        assertEquals(server2026Ms, res.utcMs)
    }
}

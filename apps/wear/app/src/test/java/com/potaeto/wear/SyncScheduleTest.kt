package com.potaeto.wear

import com.potaeto.wear.transport.CommandPollWorker
import com.potaeto.wear.transport.Prefs
import com.potaeto.wear.transport.WearSyncWorker
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class SyncScheduleTest {

    @Test
    fun `first schedule has nothing to cancel`() {
        val plan = WearSyncWorker.planSchedule(currentScheduledMinutes = 0, requestedMinutes = 30)
        assertEquals(30, plan.intervalMinutes)
        assertTrue(plan.changed)
    }

    @Test
    fun `same interval keeps existing periodic work`() {
        val plan = WearSyncWorker.planSchedule(currentScheduledMinutes = 60, requestedMinutes = 60)
        assertEquals(60, plan.intervalMinutes)
        assertFalse(plan.changed)
    }

    @Test
    fun `changed interval forces cancel and re-enqueue`() {
        val plan = WearSyncWorker.planSchedule(currentScheduledMinutes = 60, requestedMinutes = 15)
        assertEquals(15, plan.intervalMinutes)
        assertTrue(plan.changed)
    }

    @Test
    fun `interval is clamped to work manager friendly bounds`() {
        assertEquals(0, WearSyncWorker.planSchedule(0, -5).intervalMinutes)
        assertEquals(1, WearSyncWorker.planSchedule(0, 1).intervalMinutes)
        assertEquals(180, WearSyncWorker.planSchedule(0, 999).intervalMinutes)
    }

    @Test
    fun `zero means manual and cancels an existing periodic schedule`() {
        val plan = WearSyncWorker.planSchedule(currentScheduledMinutes = 30, requestedMinutes = 0)
        assertEquals(0, plan.intervalMinutes)
        assertTrue(plan.changed)
        assertTrue(plan.cancels)
    }

    @Test
    fun `positive interval enqueues instead of cancelling`() {
        assertFalse(WearSyncWorker.planSchedule(currentScheduledMinutes = 0, requestedMinutes = 30).cancels)
    }

    @Test
    fun `already manual schedule has nothing to cancel`() {
        val plan = WearSyncWorker.planSchedule(currentScheduledMinutes = 0, requestedMinutes = 0)
        assertEquals(0, plan.intervalMinutes)
        assertFalse(plan.changed)
    }

    // --- CommandPollWorker plan (poll plan 0 cancels) ---

    @Test
    fun `poll zero cancels an existing periodic schedule`() {
        val plan = CommandPollWorker.planSchedule(currentScheduledMinutes = 30, requestedMinutes = 0)
        assertEquals(0, plan.intervalMinutes)
        assertTrue(plan.changed)
        assertTrue(plan.cancels)
    }

    @Test
    fun `poll already-manual schedule has nothing to cancel`() {
        val plan = CommandPollWorker.planSchedule(currentScheduledMinutes = 0, requestedMinutes = 0)
        assertFalse(plan.changed)
        assertTrue(plan.cancels)
    }

    @Test
    fun `poll plan clamps radio intervals 1 to 14 up to 15 and caps at 180`() {
        assertEquals(15, CommandPollWorker.planSchedule(0, 1).intervalMinutes)
        assertEquals(15, CommandPollWorker.planSchedule(0, 14).intervalMinutes)
        assertEquals(30, CommandPollWorker.planSchedule(0, 30).intervalMinutes)
        assertEquals(180, CommandPollWorker.planSchedule(0, 999).intervalMinutes)
        assertFalse(CommandPollWorker.planSchedule(30, 30).changed)
        assertTrue(CommandPollWorker.planSchedule(30, 60).changed)
    }

    @Test
    fun `poll coalesce skips inside half the interval`() {
        val interval = 60
        val halfMs = interval * 60_000L / 2
        assertTrue(CommandPollWorker.shouldSkipForCoalesce(nowMs = 1_000L + halfMs - 1, lastSyncUtcMs = 1_000L, intervalMinutes = interval))
        assertFalse(CommandPollWorker.shouldSkipForCoalesce(nowMs = 1_000L + halfMs, lastSyncUtcMs = 1_000L, intervalMinutes = interval))
        assertFalse(CommandPollWorker.shouldSkipForCoalesce(nowMs = 2_000L, lastSyncUtcMs = 0L, intervalMinutes = interval))
        assertFalse(CommandPollWorker.shouldSkipForCoalesce(nowMs = 2_000L, lastSyncUtcMs = 1_000L, intervalMinutes = 0))
    }

    @Test
    fun `battery saver gate skips standalone poll below low pct unless charging`() {
        assertTrue(CommandPollWorker.isBatterySaverSkip(nowMs = 0L, batteryPct = 10, charging = false, saverEnabled = true, lowPct = 15))
        assertFalse(CommandPollWorker.isBatterySaverSkip(nowMs = 0L, batteryPct = 10, charging = true, saverEnabled = true, lowPct = 15))
        assertFalse(CommandPollWorker.isBatterySaverSkip(nowMs = 0L, batteryPct = 10, charging = false, saverEnabled = false, lowPct = 15))
        assertFalse(CommandPollWorker.isBatterySaverSkip(nowMs = 0L, batteryPct = -1, charging = false, saverEnabled = true, lowPct = 15))
        assertFalse(CommandPollWorker.isBatterySaverSkip(nowMs = 0L, batteryPct = 15, charging = false, saverEnabled = true, lowPct = 15))
    }

    @Test
    fun `prefs clamp keeps manual zero and caps at 180`() {
        assertEquals(0, Prefs.clampSyncInterval(0))
        assertEquals(0, Prefs.clampSyncInterval(-1))
        assertEquals(15, Prefs.clampSyncInterval(15))
        assertEquals(180, Prefs.clampSyncInterval(181))
    }
}

package com.potaeto.wear

import com.potaeto.wear.acquisition.OpticalModeCoordinator
import com.potaeto.wear.acquisition.OpticalModeCoordinator.OpticalMode
import com.potaeto.wear.acquisition.PpgVerdict
import com.potaeto.wear.acquisition.SoloHrSchedulePolicy
import com.potaeto.wear.transport.WatchConfig
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class OpticalModeCoordinatorTest {

    @Test
    fun `ppg raw and solo hr never overlap`() {
        val c = OpticalModeCoordinator()
        assertEquals(OpticalMode.IDLE, c.mode)
        assertTrue(c.tryEnter(OpticalMode.PPG_RAW, 1_000L))
        assertEquals(OpticalMode.PPG_RAW, c.mode)
        // While raw PPG is active, solo HR is refused.
        assertFalse(c.tryEnter(OpticalMode.SOLO_HR, 1_500L))
        assertEquals(OpticalMode.PPG_RAW, c.mode)

        assertTrue(c.exit(OpticalMode.PPG_RAW, 2_000L))
        assertEquals(OpticalMode.IDLE, c.mode)
        // Inside the 5 s optical reset cooldown the next mode is refused.
        assertFalse(c.tryEnter(OpticalMode.SOLO_HR, 6_999L))
        assertTrue(c.tryEnter(OpticalMode.SOLO_HR, 7_000L))
        assertEquals(OpticalMode.SOLO_HR, c.mode)
        // And raw PPG cannot overlap solo HR either.
        assertFalse(c.tryEnter(OpticalMode.PPG_RAW, 8_000L))
        assertEquals(OpticalMode.SOLO_HR, c.mode)
    }

    @Test
    fun `cooldown applies after either mode exits`() {
        val c = OpticalModeCoordinator()
        assertTrue(c.tryEnter(OpticalMode.SOLO_HR, 0L))
        assertTrue(c.exit(OpticalMode.SOLO_HR, 1_000L))
        assertEquals(4_300L, c.cooldownRemainingMs(1_700L))
        assertFalse(c.tryEnter(OpticalMode.PPG_RAW, 5_999L))
        assertEquals(OpticalMode.IDLE, c.mode)
        assertTrue(c.tryEnter(OpticalMode.PPG_RAW, 6_000L))
        assertEquals(OpticalMode.PPG_RAW, c.mode)
        assertEquals(0L, c.cooldownRemainingMs(7_700L))
        assertEquals(0L, c.cooldownRemainingMs(20_000L))
    }

    @Test
    fun `exit from wrong mode does not change active mode`() {
        val c = OpticalModeCoordinator()
        assertTrue(c.tryEnter(OpticalMode.PPG_RAW, 100L))
        assertFalse(c.exit(OpticalMode.SOLO_HR, 200L))
        assertEquals(OpticalMode.PPG_RAW, c.mode)
        assertTrue(c.exit(OpticalMode.PPG_RAW, 300L))
    }

    @Test
    fun `pause cancels pending solo hr and blocks routine optical entries`() {
        val c = OpticalModeCoordinator()
        assertTrue(c.markSoloHrPending())
        assertTrue(c.isSoloHrPending)
        c.pause(10_000L)
        assertEquals(OpticalMode.PAUSED, c.mode)
        assertFalse(c.isSoloHrPending)

        assertFalse(c.tryEnter(OpticalMode.PPG_RAW, 20_000L))
        assertFalse(c.tryEnter(OpticalMode.SOLO_HR, 20_000L))
        // Only an explicit paused confirmation probe may run while PAUSED,
        // and it returns to PAUSED when it exits.
        assertTrue(c.tryEnter(OpticalMode.PPG_RAW, 20_000L, allowWhilePaused = true))
        assertEquals(OpticalMode.PPG_RAW, c.mode)
        assertTrue(c.exit(OpticalMode.PPG_RAW, 25_000L))
        assertEquals(OpticalMode.PAUSED, c.mode)

        c.resume()
        assertEquals(OpticalMode.IDLE, c.mode)
        assertTrue(c.tryEnter(OpticalMode.SOLO_HR, 30_000L))
    }

    @Test
    fun `pause cancels pending and records cooldown for active optical mode`() {
        val c = OpticalModeCoordinator()
        assertTrue(c.tryEnter(OpticalMode.PPG_RAW, 1_000L))
        assertTrue(c.markSoloHrPending())
        c.pause(2_000L)
        assertEquals(OpticalMode.PAUSED, c.mode)
        assertFalse(c.isSoloHrPending)
        // The burst finalizer running after the pause sees the wrong mode.
        assertFalse(c.exit(OpticalMode.PPG_RAW, 2_100L))
        c.resume()
        assertFalse(c.tryEnter(OpticalMode.SOLO_HR, 6_999L))
        assertTrue(c.tryEnter(OpticalMode.SOLO_HR, 7_000L))
    }

    @Test
    fun `pending flag is not armed while paused and consume clears it`() {
        val c = OpticalModeCoordinator()
        c.pause(0L)
        assertFalse(c.markSoloHrPending())
        assertFalse(c.isSoloHrPending)
        c.resume()
        assertTrue(c.markSoloHrPending())
        assertTrue(c.consumeSoloHrPending())
        assertFalse(c.isSoloHrPending)
        assertFalse(c.consumeSoloHrPending())
    }

    @Test
    fun `pause cancels pending flag helper`() {
        val c = OpticalModeCoordinator()
        assertTrue(c.markSoloHrPending())
        c.cancelSoloHrPending()
        assertFalse(c.isSoloHrPending)
        c.reset()
        assertEquals(OpticalMode.IDLE, c.mode)
    }

    // ---- Solo HR verdict semantics -------------------------------------------

    @Test
    fun `zero solo hr samples is no verdict never negative`() {
        assertEquals(PpgVerdict.NO_VERDICT, OpticalModeCoordinator.evaluateSoloHrVerdict(emptyList()))
    }

    @Test
    fun `three valid solo hr samples confirm positive`() {
        assertEquals(
            PpgVerdict.POSITIVE,
            OpticalModeCoordinator.evaluateSoloHrVerdict(listOf(60f, 72f, 80f)),
        )
        // Values outside [35, 200] or non-finite do not count.
        assertEquals(
            PpgVerdict.POSITIVE,
            OpticalModeCoordinator.evaluateSoloHrVerdict(listOf(35f, 200f, 120f, 20f, 250f, Float.NaN)),
        )
    }

    @Test
    fun `fewer than three valid solo hr samples is inconclusive not negative`() {
        assertEquals(PpgVerdict.INCONCLUSIVE, OpticalModeCoordinator.evaluateSoloHrVerdict(listOf(70f)))
        assertEquals(PpgVerdict.INCONCLUSIVE, OpticalModeCoordinator.evaluateSoloHrVerdict(listOf(70f, 75f)))
        assertEquals(PpgVerdict.INCONCLUSIVE, OpticalModeCoordinator.evaluateSoloHrVerdict(listOf(10f, 300f, Float.POSITIVE_INFINITY)))
    }

    // ---- Solo HR cadence config semantics -------------------------------------

    @Test
    fun `zero solo hr interval disables every solo hr cadence`() {
        val cfg = WatchConfig.DEFAULTS.copy(soloHrBurstIntervalMin = 0)
        assertFalse(SoloHrSchedulePolicy.isEnabled(cfg))
        assertFalse(SoloHrSchedulePolicy.isStandaloneEnabled(cfg))
        assertFalse(SoloHrSchedulePolicy.isInterleavedEnabled(cfg))
    }

    @Test
    fun `interleave off with ppg enabled still runs standalone cadence`() {
        val cfg = WatchConfig.DEFAULTS.copy(
            ppgBurstEnabled = true,
            soloHrBurstEnabled = true,
            soloHrBurstIntervalMin = 15,
            soloHrInterleaveAfterPpg = false,
        )
        assertTrue(SoloHrSchedulePolicy.isEnabled(cfg))
        assertTrue(SoloHrSchedulePolicy.isStandaloneEnabled(cfg))
        assertFalse(SoloHrSchedulePolicy.isInterleavedEnabled(cfg))
    }

    @Test
    fun `ppg disabled runs standalone never interleaved`() {
        val cfg = WatchConfig.DEFAULTS.copy(
            ppgBurstEnabled = false,
            soloHrBurstEnabled = true,
            soloHrBurstIntervalMin = 5,
            soloHrInterleaveAfterPpg = true,
        )
        assertTrue(SoloHrSchedulePolicy.isStandaloneEnabled(cfg))
        assertFalse(SoloHrSchedulePolicy.isInterleavedEnabled(cfg))
    }

    @Test
    fun `ppg enabled with zero ppg interval falls back to standalone solo hr`() {
        val cfg = WatchConfig.DEFAULTS.copy(
            ppgBurstEnabled = true,
            soloHrBurstEnabled = true,
            soloHrBurstIntervalMin = 5,
            soloHrInterleaveAfterPpg = true,
        )
        assertTrue(SoloHrSchedulePolicy.isStandaloneEnabled(cfg, ppgIntervalMin = 0))
        assertFalse(SoloHrSchedulePolicy.isInterleavedEnabled(cfg, ppgIntervalMin = 0))
    }

    @Test
    fun `both enabled with interleave uses interleaved follow-up only`() {
        val cfg = WatchConfig.DEFAULTS.copy(
            ppgBurstEnabled = true,
            soloHrBurstEnabled = true,
            soloHrBurstIntervalMin = 5,
            soloHrInterleaveAfterPpg = true,
        )
        assertFalse(SoloHrSchedulePolicy.isStandaloneEnabled(cfg))
        assertTrue(SoloHrSchedulePolicy.isInterleavedEnabled(cfg))
        assertFalse(SoloHrSchedulePolicy.isEnabled(cfg.copy(soloHrBurstEnabled = false)))
    }
}

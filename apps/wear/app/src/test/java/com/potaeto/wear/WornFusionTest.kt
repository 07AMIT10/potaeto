package com.potaeto.wear

import com.potaeto.wear.acquisition.CheapPpgJudge
import com.potaeto.wear.acquisition.PpgVerdict
import com.potaeto.wear.acquisition.StillnessDetector
import com.potaeto.wear.acquisition.WornFusionGate
import com.potaeto.wear.acquisition.WornGateAction
import com.potaeto.wear.acquisition.WornGateReason
import com.potaeto.wear.acquisition.WornGateState
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class WornFusionTest {

    // ---- StillnessDetector -------------------------------------------------

    @Test
    fun `perfectly still samples are perfect-still`() {
        val samples = List(1500) { floatArrayOf(0f, 0f, 9.80665f) }
        val f = StillnessDetector.compute(samples)
        assertTrue(f.isPerfectStill())
        assertEquals(0f, f.stillRms, 1e-4f)
    }

    @Test
    fun `worn micro-motion breaks perfect stillness`() {
        val samples = List(1500) { i ->
            val a = i * 0.02f
            floatArrayOf(kotlin.math.sin(a) * 0.3f, kotlin.math.cos(a * 0.7f) * 0.2f, 9.80665f)
        }
        val f = StillnessDetector.compute(samples)
        assertFalse(f.isPerfectStill())
    }

    @Test
    fun `angle drift from repositioning breaks stillness`() {
        // First half gravity +z, second half gravity +x (90 deg reposition).
        val samples = List(1500) { i ->
            if (i < 750) floatArrayOf(0f, 0f, 9.80665f) else floatArrayOf(9.80665f, 0f, 0f)
        }
        val f = StillnessDetector.compute(samples)
        assertTrue(f.angleDriftMaxDeg > 45f)
        assertFalse(f.isPerfectStill())
    }

    // ---- CheapPpgJudge (production on-watch judge) -------------------------

    @Test
    fun `skin-range DC with plausible HR lock confirms positive`() {
        assertEquals(PpgVerdict.POSITIVE, CheapPpgJudge.judge(sampleCount = 500, dcMean = 500_000.0, hrBpm = 75f))
    }

    @Test
    fun `no samples at all is no-verdict not negative`() {
        // A refused/skipped burst produced no evidence; it must not feed NEGATIVE.
        assertEquals(PpgVerdict.NO_VERDICT, CheapPpgJudge.judge(sampleCount = 0, dcMean = 0.0, hrBpm = null))
    }

    @Test
    fun `cleared stale HR cannot validate a burst`() {
        // Collector clears lastHrBpm at burst start, so a burst with no fresh HR
        // lock is inconclusive even with a full window of skin-range samples.
        assertEquals(PpgVerdict.INCONCLUSIVE, CheapPpgJudge.judge(sampleCount = 500, dcMean = 500_000.0, hrBpm = null))
        assertEquals(PpgVerdict.INCONCLUSIVE, CheapPpgJudge.judge(sampleCount = 500, dcMean = 500_000.0, hrBpm = 0f))
    }

    @Test
    fun `burst that ran but produced almost nothing is negative`() {
        assertEquals(PpgVerdict.NEGATIVE, CheapPpgJudge.judge(sampleCount = 10, dcMean = 500_000.0, hrBpm = 75f))
    }

    @Test
    fun `air DC near zero is negative`() {
        assertEquals(PpgVerdict.NEGATIVE, CheapPpgJudge.judge(sampleCount = 500, dcMean = 10.0, hrBpm = 75f))
    }

    @Test
    fun `saturated desk DC is negative`() {
        assertEquals(PpgVerdict.NEGATIVE, CheapPpgJudge.judge(sampleCount = 500, dcMean = 9_000_000.0, hrBpm = 75f))
    }

    @Test
    fun `implausible HR is inconclusive`() {
        assertEquals(PpgVerdict.INCONCLUSIVE, CheapPpgJudge.judge(sampleCount = 500, dcMean = 500_000.0, hrBpm = 250f))
        assertEquals(PpgVerdict.INCONCLUSIVE, CheapPpgJudge.judge(sampleCount = 500, dcMean = 500_000.0, hrBpm = 20f))
    }

    // ---- WornFusionGate ----------------------------------------------------

    @Test
    fun `stillness alone never pauses without burst confirmation`() {
        val g = WornFusionGate()
        // 2 perfect-still epochs: suspect only, still capturing.
        assertTrue(g.onEpoch(60_000, perfectStill = true, stepsDelta = 0, offbodyConfirmedOff = false) is WornGateAction.None)
        assertEquals(WornGateState.SUSPECT_OFF, g.state)
        assertTrue(g.onEpoch(120_000, true, 0, false) is WornGateAction.None)
        // 3rd still epoch arms the confirmation burst - still not paused.
        assertEquals(WornGateAction.FireBurst, g.onEpoch(180_000, true, 0, false))
        assertEquals(WornGateState.CONFIRMING, g.state)
    }

    @Test
    fun `ppg positive overrides everything and resumes`() {
        val g = WornFusionGate()
        g.onEpoch(60_000, true, 0, false)
        g.onEpoch(120_000, true, 0, false)
        g.onEpoch(180_000, true, 0, false) // FireBurst
        val a = g.onBurstVerdict(200_000, PpgVerdict.POSITIVE)
        assertEquals(WornGateAction.None, a)
        assertEquals(WornGateState.WORN, g.state)
    }

    @Test
    fun `steps resume a paused gate immediately`() {
        val g = wornPausedGate()
        assertEquals(WornGateState.PAUSED, g.state)
        val a = g.onSteps(400_000, cumulativeSteps = 102)
        assertTrue(a is WornGateAction.Resume)
        assertEquals(WornGateReason.RESUMED_STEPS, (a as WornGateAction.Resume).reason)
        assertEquals(WornGateState.WORN, g.state)
    }

    @Test
    fun `single step does not resume`() {
        val g = wornPausedGate()
        assertEquals(WornGateAction.None, g.onSteps(400_000, cumulativeSteps = 101))
        assertEquals(WornGateState.PAUSED, g.state)
    }

    @Test
    fun `ppg positive resumes from paused even with ob off`() {
        val g = wornPausedGate()
        val a = g.onBurstVerdict(400_000, PpgVerdict.POSITIVE)
        assertTrue(a is WornGateAction.Resume)
        assertEquals(WornGateReason.RESUMED_PPG_POS, (a as WornGateAction.Resume).reason)
    }

    @Test
    fun `ob fast-off pauses immediately when no steps`() {
        val g = WornFusionGate()
        val a = g.onEpoch(60_000, perfectStill = false, stepsDelta = 0, offbodyConfirmedOff = true)
        assertTrue(a is WornGateAction.Pause)
        assertEquals(WornGateReason.OB_FAST_OFF, (a as WornGateAction.Pause).reason)
        assertEquals(WornGateState.PAUSED, g.state)
    }

    @Test
    fun `steps during stillness reset the suspect clock`() {
        val g = WornFusionGate()
        g.onEpoch(60_000, true, 0, false)
        g.onEpoch(120_000, true, 0, false)
        assertEquals(WornGateState.SUSPECT_OFF, g.state)
        g.onEpoch(180_000, perfectStill = true, stepsDelta = 5, offbodyConfirmedOff = false)
        assertEquals(WornGateState.WORN, g.state)
    }

    @Test
    fun `sleep protect suppresses stillness bursts after ppg positive`() {
        val g = WornFusionGate()
        g.onEpoch(60_000, true, 0, false)
        g.onEpoch(120_000, true, 0, false)
        g.onEpoch(180_000, true, 0, false)
        g.onBurstVerdict(200_000, PpgVerdict.POSITIVE) // sleep-protect until 200k+30min
        // Still epochs during protection never arm a burst.
        repeat(4) {
            val a = g.onEpoch(300_000L + it * 60_000L, true, 0, false)
            assertEquals(WornGateAction.None, a)
        }
        assertEquals(WornGateState.WORN, g.state)
    }

    // ---- Verdict semantics ---------------------------------------------------

    @Test
    fun `ppg negative from confirming pauses`() {
        val g = WornFusionGate()
        g.onEpoch(60_000, true, 0, false)
        g.onEpoch(120_000, true, 0, false)
        assertEquals(WornGateAction.FireBurst, g.onEpoch(180_000, true, 0, false))
        val a = g.onBurstVerdict(200_000, PpgVerdict.NEGATIVE)
        assertTrue(a is WornGateAction.Pause)
        assertEquals(WornGateReason.STILL_AND_PPG_NEG, (a as WornGateAction.Pause).reason)
        assertEquals(WornGateState.PAUSED, g.state)
    }

    @Test
    fun `ppg negative from suspect-off pauses`() {
        val g = WornFusionGate()
        g.onEpoch(60_000, true, 0, false)
        assertEquals(WornGateState.SUSPECT_OFF, g.state)
        val a = g.onBurstVerdict(120_000, PpgVerdict.NEGATIVE)
        assertTrue(a is WornGateAction.Pause)
        assertEquals(WornGateState.PAUSED, g.state)
    }

    @Test
    fun `inconclusive retries are bounded by degraded stillness then pause`() {
        val g = WornFusionGate()
        g.onEpoch(60_000, true, 0, false)
        g.onEpoch(120_000, true, 0, false)
        assertEquals(WornGateAction.FireBurst, g.onEpoch(180_000, true, 0, false))
        assertEquals(WornGateAction.None, g.onBurstVerdict(200_000, PpgVerdict.INCONCLUSIVE))
        assertEquals(WornGateAction.None, g.onEpoch(240_000, true, 0, false))
        assertEquals(WornGateAction.None, g.onEpoch(300_000, true, 0, false))
        assertEquals(WornGateAction.FireBurst, g.onEpoch(360_000, true, 0, false))
        assertEquals(WornGateAction.None, g.onBurstVerdict(380_000, PpgVerdict.INCONCLUSIVE))
        assertEquals(WornGateAction.FireBurst, g.onEpoch(420_000, true, 0, false))
        val a = g.onBurstVerdict(440_000, PpgVerdict.INCONCLUSIVE)
        assertTrue(a is WornGateAction.Pause)
        assertEquals(WornGateReason.STILL_DEGRADED_TIMEOUT, (a as WornGateAction.Pause).reason)
        assertEquals(WornGateState.PAUSED, g.state)
    }

    @Test
    fun `inconclusive retries exhausted without degraded stillness returns to worn`() {
        val g = WornFusionGate(stillEpochsToConfirmPause = 3, degradedStillEpochs = 100, maxInconclusiveRetries = 2)
        g.onEpoch(60_000, true, 0, false)
        g.onEpoch(120_000, true, 0, false)
        assertEquals(WornGateAction.FireBurst, g.onEpoch(180_000, true, 0, false))
        assertEquals(WornGateAction.None, g.onBurstVerdict(200_000, PpgVerdict.INCONCLUSIVE))
        assertEquals(WornGateAction.None, g.onEpoch(240_000, true, 0, false))
        assertEquals(WornGateAction.FireBurst, g.onEpoch(560_000, true, 0, false))
        val a = g.onBurstVerdict(580_000, PpgVerdict.INCONCLUSIVE)
        assertEquals(WornGateAction.None, a)
        // Stillness alone never pauses: bounded probing gives up back to WORN.
        assertEquals(WornGateState.WORN, g.state)
    }

    @Test
    fun `no-verdict burst refusal leaves gate state unchanged`() {
        val g = WornFusionGate()
        assertEquals(WornGateAction.None, g.onBurstVerdict(10_000, PpgVerdict.NO_VERDICT))
        assertEquals(WornGateState.WORN, g.state)
        g.onEpoch(60_000, true, 0, false)
        assertEquals(WornGateState.SUSPECT_OFF, g.state)
        assertEquals(WornGateAction.None, g.onBurstVerdict(70_000, PpgVerdict.NO_VERDICT))
        assertEquals(WornGateState.SUSPECT_OFF, g.state)
        g.onEpoch(120_000, true, 0, false)
        g.onEpoch(180_000, true, 0, false)
        // The refusal moved only the burst-rate timestamp: the next probe is
        // rate-limited (>=5 min), but stillness suspicion itself is untouched.
        assertEquals(WornGateState.SUSPECT_OFF, g.state)
        assertEquals(WornGateAction.FireBurst, g.onEpoch(480_000, true, 0, false))
        assertEquals(WornGateAction.None, g.onBurstVerdict(500_000, PpgVerdict.NO_VERDICT))
        assertEquals(WornGateState.CONFIRMING, g.state)
        // Repeated refusals never accumulate into a pause.
        repeat(3) {
            assertEquals(WornGateAction.None, g.onBurstVerdict(600_000L + it * 60_000L, PpgVerdict.NO_VERDICT))
            assertEquals(WornGateState.CONFIRMING, g.state)
        }
    }

    // ---- Optical pause/resume unification ------------------------------------

    @Test
    fun `optical pause arms step resume`() {
        val g = WornFusionGate()
        val a = g.onOpticalOff(cumulativeSteps = 100L, nowMs = 100_000)
        assertTrue(a is WornGateAction.Pause)
        assertEquals(WornGateReason.OB_FAST_OFF, (a as WornGateAction.Pause).reason)
        assertEquals(WornGateState.PAUSED, g.state)
        assertEquals(WornGateAction.None, g.onSteps(160_000, 101))
        val r = g.onSteps(220_000, 102)
        assertTrue(r is WornGateAction.Resume)
        assertEquals(WornGateReason.RESUMED_STEPS, (r as WornGateAction.Resume).reason)
    }

    @Test
    fun `optical pause without a step baseline arms on first step reading`() {
        val g = WornFusionGate()
        g.onOpticalOff(cumulativeSteps = null, nowMs = 100_000)
        assertEquals(WornGateState.PAUSED, g.state)
        assertEquals(WornGateAction.None, g.onSteps(160_000, 500))
        assertTrue(g.onSteps(220_000, 502) is WornGateAction.Resume)
    }

    @Test
    fun `optical on resumes a fusion-paused gate`() {
        val g = wornPausedGate()
        val a = g.onOpticalOn()
        assertTrue(a is WornGateAction.Resume)
        assertEquals(WornGateReason.RESUMED_OB_ON, (a as WornGateAction.Resume).reason)
        assertEquals(WornGateState.WORN, g.state)
    }

    @Test
    fun `optical on clears suspicion when not paused`() {
        val g = WornFusionGate()
        g.onEpoch(60_000, true, 0, false)
        assertEquals(WornGateState.SUSPECT_OFF, g.state)
        assertEquals(WornGateAction.None, g.onOpticalOn())
        assertEquals(WornGateState.WORN, g.state)
    }

    @Test
    fun `fast-off does not re-pause an already paused gate`() {
        val g = wornPausedGate()
        assertEquals(WornGateAction.None, g.onEpoch(120_000, true, 0, offbodyConfirmedOff = true))
        assertEquals(WornGateState.PAUSED, g.state)
    }

    @Test
    fun `steps veto the optical fast-off epoch`() {
        val g = WornFusionGate()
        val a = g.onEpoch(60_000, perfectStill = false, stepsDelta = 3, offbodyConfirmedOff = true)
        assertFalse(a is WornGateAction.Pause)
        assertEquals(WornGateState.WORN, g.state)
    }

    @Test
    fun `confirmation burst is due while paused after the retry pause and can resume`() {
        val g = WornFusionGate()
        g.onOpticalOff(cumulativeSteps = 100L, nowMs = 100_000)
        assertEquals(WornGateAction.None, g.onPausedConfirmationDue(200_000))
        assertEquals(WornGateAction.FireBurst, g.onPausedConfirmationDue(400_000))
        assertEquals(WornGateState.PAUSED, g.state)
        // In-flight: no second burst.
        assertEquals(WornGateAction.None, g.onPausedConfirmationDue(700_000))
        // Negative while paused stays paused and re-arms the retry pause.
        assertEquals(WornGateAction.None, g.onBurstVerdict(800_000, PpgVerdict.NEGATIVE))
        assertEquals(WornGateState.PAUSED, g.state)
        assertEquals(WornGateAction.None, g.onPausedConfirmationDue(900_000))
        assertEquals(WornGateAction.FireBurst, g.onPausedConfirmationDue(1_100_000))
        val a = g.onBurstVerdict(1_200_000, PpgVerdict.POSITIVE)
        assertTrue(a is WornGateAction.Resume)
        assertEquals(WornGateReason.RESUMED_PPG_POS, (a as WornGateAction.Resume).reason)
    }

    // ---- Routine PPG burst gating ------------------------------------------

    @Test
    fun `routine burst negative desk DC pauses cleanly even from WORN`() {
        val g = WornFusionGate()
        assertEquals(WornGateState.WORN, g.state)
        val a = g.onRoutineBurstVerdict(300_000, PpgVerdict.NEGATIVE)
        assertTrue(a is WornGateAction.Pause)
        assertEquals(WornGateReason.STILL_AND_PPG_NEG, (a as WornGateAction.Pause).reason)
        assertEquals(WornGateState.PAUSED, g.state)
    }

    @Test
    fun `routine burst inconclusive and no-verdict never pause`() {
        val g = WornFusionGate()
        repeat(10) { i ->
            val t = 300_000L + i * 300_000L
            assertEquals(WornGateAction.None, g.onRoutineBurstVerdict(t, PpgVerdict.INCONCLUSIVE))
            assertEquals(WornGateState.WORN, g.state)
            assertEquals(WornGateAction.None, g.onRoutineBurstVerdict(t + 1_000L, PpgVerdict.NO_VERDICT))
            assertEquals(WornGateState.WORN, g.state)
        }
        // Also never pauses from SUSPECT_OFF and never consumes inconclusive retries.
        g.onEpoch(4_000_000, perfectStill = true, stepsDelta = 0, offbodyConfirmedOff = false)
        assertEquals(WornGateState.SUSPECT_OFF, g.state)
        repeat(5) { i ->
            assertEquals(
                WornGateAction.None,
                g.onRoutineBurstVerdict(4_100_000L + i * 60_000L, PpgVerdict.INCONCLUSIVE),
            )
            assertEquals(WornGateState.SUSPECT_OFF, g.state)
        }
    }

    @Test
    fun `routine burst negative does not double-pause an already paused gate`() {
        val g = wornPausedGate()
        assertEquals(WornGateAction.None, g.onRoutineBurstVerdict(500_000, PpgVerdict.NEGATIVE))
        assertEquals(WornGateState.PAUSED, g.state)
    }

    @Test
    fun `routine burst positive clears suspicion and arms sleep protection`() {
        val g = WornFusionGate()
        g.onEpoch(60_000, perfectStill = true, stepsDelta = 0, offbodyConfirmedOff = false)
        assertEquals(WornGateState.SUSPECT_OFF, g.state)
        assertEquals(WornGateAction.None, g.onRoutineBurstVerdict(100_000, PpgVerdict.POSITIVE))
        assertEquals(WornGateState.WORN, g.state)
        // Sleep protection suppresses stillness bursts for 30 min.
        repeat(4) { i ->
            assertEquals(
                WornGateAction.None,
                g.onEpoch(200_000L + i * 60_000L, perfectStill = true, stepsDelta = 0, offbodyConfirmedOff = false),
            )
        }
        assertEquals(WornGateState.WORN, g.state)
    }

    private fun wornPausedGate(): WornFusionGate {
        val g = WornFusionGate()
        g.onEpoch(60_000, perfectStill = false, stepsDelta = 0, offbodyConfirmedOff = true)
        g.notePausedAt(100L)
        return g
    }
}

package com.potaeto.wear.acquisition

/** Wear-gate states. SUSPECT/CONFIRMING still capture; only PAUSED parks sensors. */
enum class WornGateState { WORN, SUSPECT_OFF, CONFIRMING, PAUSED }

/** Why the gate paused/resumed - stamped into event markers for server audit. */
enum class WornGateReason {
    OB_FAST_OFF,
    STILL_AND_PPG_NEG,
    STILL_DEGRADED_TIMEOUT,
    RESUMED_STEPS,
    RESUMED_PPG_POS,
    RESUMED_OB_ON,
}

/**
 * Fusion worn gate: optical off-body (cheap, fast when it says 0) + accel
 * stillness epochs (trigger only) + step-counter increments (zero-cost worn
 * proof while paused) + rate-limited PPG confirmation bursts (the only true
 * skin-vs-desk discriminator on this hardware).
 *
 * Invariants (the overnight bug class must be structurally impossible):
 *  - OB=1 alone NEVER confirms worn (desk false-1 is systematic) - a single
 *    reading; the debounced confirmed-on transition may resume a pause.
 *  - Stillness alone NEVER pauses (sleep is still; PPG decides): stillness
 *    arms probes, a NEGATIVE verdict pauses, INCONCLUSIVE retries are
 *    bounded by [maxInconclusiveRetries] (degraded-timeout pause only with
 *    degraded stillness, else probing gives up back to WORN), and a refused
 *    burst (NO_VERDICT) changes nothing.
 *  - A positive PPG burst overrides everything and resumes.
 *  - While PAUSED, steps >= threshold resume immediately with no burst.
 *  - Confirmation bursts are rate-limited (>=5 min apart while paused).
 *
 * Pure logic (no Android types): the Collector feeds it epoch features,
 * off-body readings and burst verdicts; the Collector/Service execute the
 * returned [WornGateAction]s (park/resume sensors, fire burst).
 */
class WornFusionGate(
    private val stillEpochsToConfirmPause: Int = 3,
    private val degradedStillEpochs: Int = 6,
    private val maxInconclusiveRetries: Int = 3,
    private val stepsToResume: Long = 2L,
    private val ppgRetryPauseMs: Long = 5L * 60_000L,
    private val sleepProtectMs: Long = 30L * 60_000L,
) {
    var state: WornGateState = WornGateState.WORN
        private set

    private var stillEpochs = 0
    private var inconclusiveRetries = 0
    private var lastBurstAtMs = Long.MIN_VALUE / 2
    private var sleepProtectUntilMs = Long.MIN_VALUE / 2
    private var stepsAtPause: Long? = null
    private var burstInFlight = false

    /** Feed one 60 s epoch (called from the capturing flush path). */
    fun onEpoch(
        nowMs: Long,
        perfectStill: Boolean,
        stepsDelta: Long,
        offbodyConfirmedOff: Boolean,
    ): WornGateAction {
        if (state != WornGateState.PAUSED && offbodyConfirmedOff && stepsDelta <= 0L) {
            // Fast path: optical sensor firmly says off-wrist (watch lifted
            // into air). Steps veto: any steps in the epoch suppress it. The
            // caller feeds the hysteresis confirmed-off state (never a
            // hard-coded false), so this is a belt-and-suspenders arm behind
            // the direct onOpticalOff() transition in the Collector.
            lastBurstAtMs = nowMs
            return pause(WornGateReason.OB_FAST_OFF)
        }
        return when (state) {
            WornGateState.PAUSED -> {
                // Epochs shouldn't normally arrive while paused (accel parked);
                // steps-based resume is handled in onSteps(). Stay parked.
                WornGateAction.None
            }
            WornGateState.CONFIRMING -> {
                if (burstInFlight) WornGateAction.None
                else if (perfectStill) {
                    stillEpochs += 1
                    maybeConfirm(nowMs, stillEpochs)
                } else {
                    val a = backToWorn()
                    a
                }
            }
            WornGateState.WORN, WornGateState.SUSPECT_OFF -> {
                when {
                    stepsDelta > 0 || !perfectStill -> {
                        stillEpochs = 0
                        inconclusiveRetries = 0
                        if (state == WornGateState.SUSPECT_OFF) state = WornGateState.WORN
                        WornGateAction.None
                    }
                    nowMs < sleepProtectUntilMs -> {
                        // Recently PPG-confirmed worn + still = asleep/reading.
                        // Stillness must not even schedule bursts during protection.
                        stillEpochs = 0
                        WornGateAction.None
                    }
                    else -> {
                        stillEpochs += 1
                        if (stillEpochs == 1) state = WornGateState.SUSPECT_OFF
                        maybeConfirm(nowMs, stillEpochs)
                    }
                }
            }
        }
    }

    /** Feed current cumulative step counter while PAUSED (or any state). */
    fun onSteps(nowMs: Long, cumulativeSteps: Long): WornGateAction {
        if (state != WornGateState.PAUSED) return WornGateAction.None
        val base = stepsAtPause
        if (base == null) {
            // Paused before any step reading existed: this reading becomes the
            // baseline so step-resume still arms from here.
            stepsAtPause = cumulativeSteps
            return WornGateAction.None
        }
        val delta = cumulativeSteps - base
        return if (delta >= stepsToResume) {
            resume(WornGateReason.RESUMED_STEPS)
        } else {
            WornGateAction.None
        }
    }

    /**
     * Optical confirmed-off transition: put the gate into PAUSED with the
     * step baseline armed, so steps resume an optically-paused capture too
     * (previously the gate never heard about optical pauses and step-resume
     * was dead on that path). [nowMs] starts the paused-probe retry pause.
     */
    fun onOpticalOff(cumulativeSteps: Long?, nowMs: Long): WornGateAction {
        if (state == WornGateState.PAUSED) {
            if (stepsAtPause == null) stepsAtPause = cumulativeSteps
            return WornGateAction.None
        }
        stepsAtPause = cumulativeSteps
        lastBurstAtMs = nowMs
        return pause(WornGateReason.OB_FAST_OFF)
    }

    /**
     * Optical confirmed-on transition (debounced by the hysteresis, never a
     * single reading). Resumes a PAUSED gate - including fusion-paused ones,
     * whose hysteresis the Collector forces off so this reading can arrive.
     * When not paused it only clears stillness suspicion, unless a burst is
     * in flight whose verdict must still be honored.
     */
    fun onOpticalOn(): WornGateAction {
        if (state == WornGateState.PAUSED) return resume(WornGateReason.RESUMED_OB_ON)
        stillEpochs = 0
        inconclusiveRetries = 0
        if (!burstInFlight) state = WornGateState.WORN
        return WornGateAction.None
    }

    /**
     * Rate-limited confirmation probe while PAUSED: the step sentinel (and
     * the wear-check drain) asks here; a due probe fires one burst whose
     * POSITIVE verdict resumes. State stays PAUSED while it runs.
     */
    fun onPausedConfirmationDue(nowMs: Long): WornGateAction {
        if (state != WornGateState.PAUSED || burstInFlight) return WornGateAction.None
        if (lastBurstAtMs >= 0 && nowMs - lastBurstAtMs < ppgRetryPauseMs) return WornGateAction.None
        burstInFlight = true
        return WornGateAction.FireBurst
    }

    /** Feed a completed confirmation burst verdict. */
    fun onBurstVerdict(nowMs: Long, verdict: PpgVerdict): WornGateAction {
        burstInFlight = false
        lastBurstAtMs = nowMs
        return when (verdict) {
            PpgVerdict.POSITIVE -> {
                sleepProtectUntilMs = nowMs + sleepProtectMs
                stillEpochs = 0
                inconclusiveRetries = 0
                if (state == WornGateState.PAUSED) resume(WornGateReason.RESUMED_PPG_POS)
                else {
                    state = WornGateState.WORN
                    WornGateAction.None
                }
            }
            PpgVerdict.NEGATIVE -> {
                if (state == WornGateState.PAUSED) {
                    WornGateAction.None // stay paused; heartbeat/burst backoff applies
                } else {
                    // PPG says off-body/desk and stillness armed this burst:
                    // that combination pauses. (resetting the stillness clock
                    // and requiring a second negative left desk watches
                    // capturing forever on a systematic sensor lie.)
                    inconclusiveRetries = 0
                    pause(WornGateReason.STILL_AND_PPG_NEG)
                }
            }
            PpgVerdict.INCONCLUSIVE -> {
                inconclusiveRetries += 1
                when {
                    state == WornGateState.PAUSED -> WornGateAction.None
                    inconclusiveRetries >= maxInconclusiveRetries && stillEpochs >= degradedStillEpochs ->
                        pause(WornGateReason.STILL_DEGRADED_TIMEOUT)
                    inconclusiveRetries >= maxInconclusiveRetries ->
                        // Bounded probing exhausted without degraded stillness:
                        // stillness alone never pauses, so give up back to WORN.
                        backToWorn()
                    else -> WornGateAction.None
                }
            }
            PpgVerdict.NO_VERDICT -> {
                // Burst refused/skipped: no evidence either way. Gate state,
                // stillness and retry counters are unchanged (only the
                // burst-rate timestamp above moved, which rate-limits the
                // next probe instead of feeding a false NEGATIVE).
                WornGateAction.None
            }
        }
    }

    /**
     * Feed a completed routine duty-cycled PPG burst verdict.
     *
     * Unlike [onBurstVerdict] for stillness-triggered confirmation bursts,
     * routine bursts also run while worn: INCONCLUSIVE (e.g. skin-range DC
     * without an HR lock in 25 s) and NO_VERDICT never increment retry
     * counters or pause. Only an unmistakable NEGATIVE (saturated desk rail
     * or air DC with a full sample window) pauses immediately, even from WORN.
     */
    fun onRoutineBurstVerdict(nowMs: Long, verdict: PpgVerdict): WornGateAction {
        return when (verdict) {
            PpgVerdict.NEGATIVE -> {
                if (state == WornGateState.PAUSED) {
                    WornGateAction.None
                } else {
                    burstInFlight = false
                    lastBurstAtMs = nowMs
                    inconclusiveRetries = 0
                    pause(WornGateReason.STILL_AND_PPG_NEG)
                }
            }
            PpgVerdict.POSITIVE -> {
                burstInFlight = false
                lastBurstAtMs = nowMs
                sleepProtectUntilMs = nowMs + sleepProtectMs
                stillEpochs = 0
                inconclusiveRetries = 0
                if (state == WornGateState.PAUSED) {
                    resume(WornGateReason.RESUMED_PPG_POS)
                } else {
                    state = WornGateState.WORN
                    WornGateAction.None
                }
            }
            PpgVerdict.INCONCLUSIVE, PpgVerdict.NO_VERDICT -> WornGateAction.None
        }
    }

    /** Mark pause baseline for step-delta resume accounting. */
    fun notePausedAt(cumulativeSteps: Long) {
        stepsAtPause = cumulativeSteps
    }

    /** Forget all state (session start/stop). */
    fun reset() {
        state = WornGateState.WORN
        stillEpochs = 0
        inconclusiveRetries = 0
        stepsAtPause = null
        burstInFlight = false
        sleepProtectUntilMs = Long.MIN_VALUE / 2
    }

    private fun maybeConfirm(nowMs: Long, epochs: Int): WornGateAction {
        val due = epochs >= stillEpochsToConfirmPause || epochs >= degradedStillEpochs
        val rateOk = nowMs - lastBurstAtMs >= ppgRetryPauseMs || lastBurstAtMs < 0
        if (!due) return WornGateAction.None
        if (burstInFlight) return WornGateAction.None
        if (!rateOk && epochs < degradedStillEpochs) return WornGateAction.None
        state = WornGateState.CONFIRMING
        burstInFlight = true
        return WornGateAction.FireBurst
    }

    private fun backToWorn(): WornGateAction {
        state = WornGateState.WORN
        stillEpochs = 0
        inconclusiveRetries = 0
        return WornGateAction.None
    }

    private fun pause(reason: WornGateReason): WornGateAction {
        state = WornGateState.PAUSED
        stillEpochs = 0
        return WornGateAction.Pause(reason)
    }

    private fun resume(reason: WornGateReason): WornGateAction {
        state = WornGateState.WORN
        stepsAtPause = null
        stillEpochs = 0
        inconclusiveRetries = 0
        return WornGateAction.Resume(reason)
    }
}

sealed interface WornGateAction {
    data object None : WornGateAction
    data object FireBurst : WornGateAction
    data class Pause(val reason: WornGateReason) : WornGateAction
    data class Resume(val reason: WornGateReason) : WornGateAction
}

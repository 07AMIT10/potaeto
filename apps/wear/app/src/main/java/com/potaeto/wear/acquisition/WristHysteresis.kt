package com.potaeto.wear.acquisition

/** Outcome of feeding one raw on-body reading into [WristHysteresis]. */
enum class WristTransition { NONE, WENT_OFF, WENT_ON }

/**
 * Debounces the raw `offbody_detect` readings (1 = on wrist, 0 = off wrist).
 *
 * A single spurious reading must never pause capture, so:
 *  - going OFF needs [offReadingsToConfirm] consecutive off readings **or**
 *    [offDurationMsToConfirm] ms since the first off reading (slow/batched sensors);
 *  - going ON needs [onReadingsToConfirm] on readings (default 3, mirroring
 *    WatchConfig.DEFAULTS: a single stray on-reading must not resume capture and
 *    flap suspend/resume; symmetry with the off side) **or** [onDurationMsToConfirm]
 *    since the first on reading. The duration arm is essential on this HAL:
 *    the off-body/optical sensor emits very sparse change-only events (observed
 *    overnight: single 1.0 samples minutes apart), so a readings-only rule can
 *    leave the wrist pending forever while the watch is worn.
 *
 * Pure (no Android imports) so the decision is covered by JVM unit tests.
 */
class WristHysteresis(
    private var offReadingsToConfirm: Int = 2,
    var offDurationMsToConfirm: Long = 60_000L,
    private var onReadingsToConfirm: Int = 3,
    var onDurationMsToConfirm: Long = 60_000L,
) {
    private var confirmedOff = false
    private var offReadings = 0
    private var onReadings = 0
    private var firstOffElapsedMs: Long? = null
    private var firstOnElapsedMs: Long? = null

    /** True while an off streak is open but not yet confirmed (a timer may still confirm it). */
    val offPending: Boolean
        get() = !confirmedOff && firstOffElapsedMs != null

    /** True while an on streak is open but not yet confirmed (a timer may still confirm it). */
    val onPending: Boolean
        get() = confirmedOff && firstOnElapsedMs != null

    /** Confirmed off-wrist state, for fusion-gate wiring (never set by a single reading). */
    val isConfirmedOff: Boolean
        get() = confirmedOff

    /**
     * Force the confirmed-off state (fusion gate paused without optical
     * confirmation). Clears any pending on streak so only fresh debounced on
     * readings can produce WENT_ON as the resume authority.
     */
    fun forceConfirmedOff() {
        confirmedOff = true
        offReadings = 0
        onReadings = 0
        firstOffElapsedMs = null
        firstOnElapsedMs = null
    }

    /**
     * Force the confirmed-on state (fusion gate resumed via steps/PPG).
     * Clears both streaks so future off readings count fresh from zero.
     */
    fun forceConfirmedOn() {
        confirmedOff = false
        offReadings = 0
        onReadings = 0
        firstOffElapsedMs = null
        firstOnElapsedMs = null
    }

    /**
     * Live threshold update from a server config: the pending (unconfirmed)
     * streak is forgotten so the new readings/duration start counting fresh,
     * but a confirmed off/on state is preserved.
     */
    fun updateThresholds(newOffReadings: Int, offDurationMs: Long, newOnReadings: Int) {
        offReadingsToConfirm = newOffReadings.coerceAtLeast(1)
        offDurationMsToConfirm = offDurationMs.coerceAtLeast(0L)
        onReadingsToConfirm = newOnReadings.coerceAtLeast(1)
        offReadings = 0
        onReadings = 0
        firstOffElapsedMs = null
        firstOnElapsedMs = null
    }

    /** Forget all history: the next off reading starts a fresh 60 s window. */
    fun reset() {
        confirmedOff = false
        offReadings = 0
        onReadings = 0
        firstOffElapsedMs = null
        firstOnElapsedMs = null
    }

    fun onReading(onWrist: Boolean, elapsedMs: Long): WristTransition {
        if (onWrist) {
            offReadings = 0
            firstOffElapsedMs = null
            if (!confirmedOff) {
                onReadings = 0
                firstOnElapsedMs = null
                return WristTransition.NONE
            }
            onReadings += 1
            val firstOn = firstOnElapsedMs ?: elapsedMs.also { firstOnElapsedMs = it }
            val onForMs = (elapsedMs - firstOn).coerceAtLeast(0L)
            return if (onReadings >= onReadingsToConfirm || onForMs >= onDurationMsToConfirm) {
                confirmedOff = false
                onReadings = 0
                firstOnElapsedMs = null
                WristTransition.WENT_ON
            } else {
                WristTransition.NONE
            }
        }

        onReadings = 0
        firstOnElapsedMs = null
        if (confirmedOff) return WristTransition.NONE
        offReadings += 1
        val first = firstOffElapsedMs ?: elapsedMs.also { firstOffElapsedMs = it }
        val offForMs = (elapsedMs - first).coerceAtLeast(0L)
        if (offReadings >= offReadingsToConfirm || offForMs >= offDurationMsToConfirm) {
            confirmedOff = true
            offReadings = 0
            firstOffElapsedMs = null
            return WristTransition.WENT_OFF
        }
        return WristTransition.NONE
    }

    /**
     * Timer backstop for sensors that only emit one event per state change: the
     * duration branches of [onReading] would otherwise never be evaluated.
     * Symmetric: confirms a pending off streak OR a pending on streak.
     */
    fun onElapsed(elapsedMs: Long): WristTransition {
        if (confirmedOff) {
            val firstOn = firstOnElapsedMs ?: return WristTransition.NONE
            if ((elapsedMs - firstOn).coerceAtLeast(0L) < onDurationMsToConfirm) return WristTransition.NONE
            confirmedOff = false
            onReadings = 0
            firstOnElapsedMs = null
            return WristTransition.WENT_ON
        }
        val first = firstOffElapsedMs ?: return WristTransition.NONE
        if ((elapsedMs - first).coerceAtLeast(0L) < offDurationMsToConfirm) return WristTransition.NONE
        confirmedOff = true
        offReadings = 0
        firstOffElapsedMs = null
        return WristTransition.WENT_OFF
    }
}

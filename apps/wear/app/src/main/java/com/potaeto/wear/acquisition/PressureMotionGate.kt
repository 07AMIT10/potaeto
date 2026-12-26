package com.potaeto.wear.acquisition

/**
 * Motion gate for the barometric pressure stream.
 *
 * The BMP280 HAL clamps sampling periods slower than 1 Hz back to 1 Hz
 * (minRate = 1.00 Hz), so asking for 0.2-0.5 Hz cannot reduce its active time.
 * Instead keep 1 Hz only while the watch is moving and park the stream after
 * [stillTimeoutMs] without motion (accelerometer variance or steps).
 *
 * Pure JVM (no Android imports) so every transition is covered by unit tests.
 */
class PressureMotionGate(
    private val stillTimeoutMs: Long = DEFAULT_STILL_TIMEOUT_MS,
) {
    @Volatile
    var enabled: Boolean = false
        private set

    @Volatile
    private var on: Boolean = true

    private var lastMotionMs: Long = -1L

    val isOn: Boolean
        @Synchronized get() = !enabled || on

    /** Arm the gate for a new capture; starts ON with the still window at [nowMs]. */
    @Synchronized
    fun configure(enabled: Boolean, nowMs: Long) {
        this.enabled = enabled
        on = true
        lastMotionMs = nowMs
    }

    /**
     * Evaluate one motion-gate epoch. Returns the new desired state when it
     * changed (true = resume pressure, false = park pressure), else null.
     */
    @Synchronized
    fun evaluate(nowMs: Long, motionNow: Boolean): Boolean? {
        if (!enabled) return null
        if (motionNow) {
            lastMotionMs = nowMs
            return if (!on) {
                on = true
                true
            } else {
                null
            }
        }
        if (on && lastMotionMs >= 0L && nowMs - lastMotionMs >= stillTimeoutMs) {
            on = false
            return false
        }
        return null
    }

    /** Wrist resumed: restart the still window and make sure pressure resumes. */
    @Synchronized
    fun onResume(nowMs: Long) {
        if (!enabled) return
        lastMotionMs = nowMs
        on = true
    }

    companion object {
        const val DEFAULT_STILL_TIMEOUT_MS = 3 * 60_000L
    }
}

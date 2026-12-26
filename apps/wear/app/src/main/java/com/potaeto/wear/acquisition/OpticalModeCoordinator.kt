package com.potaeto.wear.acquisition

import com.potaeto.wear.transport.WatchConfig

/**
 * Pure solo-HR cadence rules shared by [Collector] and [CollectionService].
 *
 * - `solo_hr_burst_interval_min == 0` disables ALL solo HR (interleaved + standalone).
 * - Standalone cadence runs when PPG bursts are disabled OR when the config asks
 *   for no interleaving after PPG.
 * - Interleaved follow-ups only run when both PPG bursts and interleaving are on.
 */
object SoloHrSchedulePolicy {
    fun isEnabled(cfg: WatchConfig): Boolean =
        cfg.soloHrBurstEnabled && cfg.soloHrBurstIntervalMin > 0

    fun isStandaloneEnabled(cfg: WatchConfig, ppgIntervalMin: Int = 1): Boolean =
        isEnabled(cfg) &&
            (!cfg.ppgBurstEnabled || ppgIntervalMin <= 0 || !cfg.soloHrInterleaveAfterPpg)

    fun isInterleavedEnabled(cfg: WatchConfig, ppgIntervalMin: Int = 1): Boolean =
        isEnabled(cfg) &&
            cfg.ppgBurstEnabled && ppgIntervalMin > 0 && cfg.soloHrInterleaveAfterPpg
}

/**
 * Thread-safe mutual-exclusion and cooldown coordinator for PixArt PAH8011 optical modes.
 *
 * Measured on the target watch: registering `TYPE_HEART_RATE` (21) concurrently with
 * `ppg_raw` (65572) yields 0 HR samples (HAL suppression). Only one optical mode
 * may run at a time, with a mandatory [COOLDOWN_MS] hardware reset window after
 * either mode exits before the next may start.
 */
class OpticalModeCoordinator(
    private val cooldownMs: Long = COOLDOWN_MS,
) {
    enum class OpticalMode {
        IDLE,
        PPG_RAW,
        SOLO_HR,
        PAUSED,
    }

    private val lock = Any()
    private var currentMode: OpticalMode = OpticalMode.IDLE
    private var lastExitMs: Long? = null
    private var returnToPausedOnExit: Boolean = false
    private var soloHrPendingFlag: Boolean = false

    val mode: OpticalMode
        get() = synchronized(lock) { currentMode }

    val isSoloHrPending: Boolean
        get() = synchronized(lock) { soloHrPendingFlag }

    /**
     * Attempt to enter [target] (`PPG_RAW` or `SOLO_HR`).
     *
     * Returns false if another optical mode is active, if paused (unless
     * [allowWhilePaused] is set for off-wrist confirmation probes), or if
     * the post-exit optical reset cooldown has not elapsed.
     */
    fun tryEnter(
        target: OpticalMode,
        nowMs: Long,
        allowWhilePaused: Boolean = false,
    ): Boolean {
        if (target != OpticalMode.PPG_RAW && target != OpticalMode.SOLO_HR) return false
        synchronized(lock) {
            val canEnterFromState = when (currentMode) {
                OpticalMode.IDLE -> true
                OpticalMode.PAUSED -> allowWhilePaused
                OpticalMode.PPG_RAW, OpticalMode.SOLO_HR -> false
            }
            if (!canEnterFromState) return false
            val exitedAt = lastExitMs
            if (exitedAt != null) {
                val elapsed = nowMs - exitedAt
                if (elapsed in 0L until cooldownMs) return false
            }
            returnToPausedOnExit = currentMode == OpticalMode.PAUSED
            currentMode = target
            if (target == OpticalMode.SOLO_HR) {
                soloHrPendingFlag = false
            }
            return true
        }
    }

    /**
     * Exit [expectedMode] and record [nowMs] for the optical reset cooldown.
     * Returns false if the coordinator was already in a different mode (e.g.
     * interrupted by [pause]).
     */
    fun exit(expectedMode: OpticalMode, nowMs: Long): Boolean {
        if (expectedMode != OpticalMode.PPG_RAW && expectedMode != OpticalMode.SOLO_HR) return false
        synchronized(lock) {
            if (currentMode != expectedMode) return false
            lastExitMs = nowMs
            currentMode = if (returnToPausedOnExit) OpticalMode.PAUSED else OpticalMode.IDLE
            returnToPausedOnExit = false
            return true
        }
    }

    /**
     * Transition to [OpticalMode.PAUSED] and cancel any queued interleaved
     * `solo_hr` follow-up. Records cooldown timestamp if an optical burst was active.
     */
    fun pause(nowMs: Long) {
        synchronized(lock) {
            if (currentMode == OpticalMode.PPG_RAW || currentMode == OpticalMode.SOLO_HR) {
                lastExitMs = nowMs
            }
            currentMode = OpticalMode.PAUSED
            returnToPausedOnExit = false
            soloHrPendingFlag = false
        }
    }

    /** Exit [OpticalMode.PAUSED] back to [OpticalMode.IDLE]. */
    fun resume() {
        synchronized(lock) {
            returnToPausedOnExit = false
            if (currentMode == OpticalMode.PAUSED) {
                currentMode = OpticalMode.IDLE
            }
        }
    }

    fun markSoloHrPending(): Boolean {
        synchronized(lock) {
            if (currentMode == OpticalMode.PAUSED) return false
            soloHrPendingFlag = true
            return true
        }
    }

    fun consumeSoloHrPending(): Boolean {
        synchronized(lock) {
            val wasPending = soloHrPendingFlag
            soloHrPendingFlag = false
            return wasPending
        }
    }

    fun cancelSoloHrPending() {
        synchronized(lock) {
            soloHrPendingFlag = false
        }
    }

    fun cooldownRemainingMs(nowMs: Long): Long {
        synchronized(lock) {
            val exitedAt = lastExitMs ?: return 0L
            val elapsed = nowMs - exitedAt
            return if (elapsed in 0L until cooldownMs) cooldownMs - elapsed else 0L
        }
    }

    fun reset() {
        synchronized(lock) {
            currentMode = OpticalMode.IDLE
            lastExitMs = null
            returnToPausedOnExit = false
            soloHrPendingFlag = false
        }
    }

    companion object {
        const val COOLDOWN_MS = 5_000L
        const val SOLO_HR_MIN_VALID_SAMPLES = 3
        const val HR_MIN_BPM = 35f
        const val HR_MAX_BPM = 200f

        /**
         * Judge a solo `TYPE_HEART_RATE` burst for the worn fusion gate.
         *
         * Solo HR emits `>= 3` plausible BPM readings on skin (`POSITIVE`).
         * Zero samples returns `NO_VERDICT` (never `NEGATIVE`, because a loose
         * strap or motion can suppress HAL HR locks even while worn).
         */
        fun evaluateSoloHrVerdict(samples: List<Float>): PpgVerdict {
            if (samples.isEmpty()) return PpgVerdict.NO_VERDICT
            val validCount = samples.count { it.isFinite() && it in HR_MIN_BPM..HR_MAX_BPM }
            return if (validCount >= SOLO_HR_MIN_VALID_SAMPLES) {
                PpgVerdict.POSITIVE
            } else {
                PpgVerdict.INCONCLUSIVE
            }
        }
    }
}

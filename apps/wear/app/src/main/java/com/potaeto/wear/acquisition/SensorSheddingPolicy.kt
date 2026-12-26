package com.potaeto.wear.acquisition

import com.potaeto.wear.transport.WatchConfig

/**
 * Progressive battery-shedding tier for optional sensor streams.
 *
 * Ordered from least-restricted (`FULL`) to most-restricted (`CORE_ONLY`).
 */
enum class ShedTier {
    FULL,
    NO_TIER_B,
    NO_TIER_A,
    CORE_ONLY,
    ;

    fun allowTierB(): Boolean = this == FULL

    fun allowTierA(): Boolean = this == FULL || this == NO_TIER_B

    fun allowOpticalBursts(): Boolean = this != CORE_ONLY
}

/** Config-derived shedding thresholds (all percentages). */
data class SheddingThresholds(
    val tierBDropPct: Int,
    val tierADropPct: Int,
    val coreOnlyDropPct: Int,
    val coreRecoverPct: Int,
    val fullRecoverPct: Int,
)

/**
 * Pure hysteresis battery-shedding state machine (no Android dependencies).
 *
 * Thresholds derive from [WatchConfig.batteryLowPct] / [WatchConfig.batteryCriticalPct]:
 * - tierB drop = low + 5 (default 20%)
 * - tierA drop = low (default 15%)
 * - coreOnly drop = critical + 2 (default 10%)
 * - recovery = low + 5 (core) / low + 10 (full), clamped to 100%
 *
 * - While charging (`isCharging == true`) or when battery saver is disabled,
 *   always returns [ShedTier.FULL].
 * - Falling thresholds:
 *   - `< tierB` -> [ShedTier.NO_TIER_B] (drop gyro / rotation vector / mag)
 *   - `< tierA` -> [ShedTier.NO_TIER_A] (also drop pressure & ambient light)
 *   - `< coreOnly` -> [ShedTier.CORE_ONLY] (also skip `solo_hr` & `ppg_burst`; keep
 *     only `accelerometer`, `step_counter`, and `offbody_detect`)
 * - Rising hysteresis (`low + 10%` before full recovery, `low + 5%` from
 *   CORE_ONLY to NO_TIER_A) prevents oscillation near threshold boundaries.
 */
class SensorSheddingPolicy(
    tierBDropPct: Int = TIER_B_DROP_PCT,
    tierADropPct: Int = TIER_A_DROP_PCT,
    coreOnlyDropPct: Int = CORE_ONLY_DROP_PCT,
    coreRecoverPct: Int = RECOVER_CORE_PCT,
    fullRecoverPct: Int = RECOVER_FULL_PCT,
) {
    @Volatile
    private var tierBDropPct: Int = tierBDropPct.coerceIn(0, 100)
    @Volatile
    private var tierADropPct: Int = tierADropPct.coerceIn(0, 100)
    @Volatile
    private var coreOnlyDropPct: Int = coreOnlyDropPct.coerceIn(0, 100)
    @Volatile
    private var coreRecoverPct: Int = coreRecoverPct.coerceIn(0, 100)
    @Volatile
    private var fullRecoverPct: Int = fullRecoverPct.coerceIn(0, 100)

    @Volatile
    var tier: ShedTier = ShedTier.FULL
        private set

    /** Reconfigures thresholds from live config (battery_low_pct / battery_critical_pct). */
    @Synchronized
    fun configure(lowPct: Int, criticalPct: Int) {
        val t = thresholdsFor(lowPct, criticalPct)
        tierBDropPct = t.tierBDropPct
        tierADropPct = t.tierADropPct
        coreOnlyDropPct = t.coreOnlyDropPct
        coreRecoverPct = t.coreRecoverPct
        fullRecoverPct = t.fullRecoverPct
    }

    @Synchronized
    fun update(
        batteryPct: Int,
        isCharging: Boolean,
        batterySaverEnabled: Boolean = true,
    ): ShedTier {
        if (isCharging || !batterySaverEnabled) {
            tier = ShedTier.FULL
            return tier
        }
        if (batteryPct < 0) {
            return tier
        }

        val fallingTier = when {
            batteryPct < coreOnlyDropPct -> ShedTier.CORE_ONLY
            batteryPct < tierADropPct -> ShedTier.NO_TIER_A
            batteryPct < tierBDropPct -> ShedTier.NO_TIER_B
            else -> ShedTier.FULL
        }

        tier = when {
            // Immediate downward shed on battery drop.
            fallingTier.ordinal > tier.ordinal -> fallingTier
            // Full recovery once battery rises past the upper hysteresis band.
            batteryPct >= fullRecoverPct -> ShedTier.FULL
            // Stepwise recovery from CORE_ONLY back to NO_TIER_A at low + 5%.
            tier == ShedTier.CORE_ONLY && batteryPct >= coreRecoverPct -> ShedTier.NO_TIER_A
            // Otherwise hold current tier to prevent flapping.
            else -> tier
        }
        return tier
    }

    fun allowTierB(): Boolean = tier.allowTierB()

    fun allowTierA(): Boolean = tier.allowTierA()

    fun allowOpticalBursts(): Boolean = tier.allowOpticalBursts()

    @Synchronized
    fun reset() {
        tier = ShedTier.FULL
    }

    companion object {
        const val TIER_B_DROP_PCT = 20
        const val TIER_A_DROP_PCT = 15
        const val CORE_ONLY_DROP_PCT = 10
        const val RECOVER_CORE_PCT = 20
        const val RECOVER_FULL_PCT = 25

        const val LOW_OFFSET_PCT = 5
        const val CORE_OFFSET_PCT = 2
        const val RECOVER_CORE_OFFSET_PCT = 5
        const val RECOVER_FULL_OFFSET_PCT = 10

        fun thresholdsFor(lowPct: Int, criticalPct: Int): SheddingThresholds {
            val low = lowPct.coerceIn(0, 100)
            val critical = criticalPct.coerceIn(0, low)
            val tierA = low
            val tierB = (low + LOW_OFFSET_PCT).coerceIn(0, 100)
            val core = (critical + CORE_OFFSET_PCT).coerceIn(0, tierA)
            val recoverCore = tierB.coerceIn(core, 100)
            val recoverFull = (low + RECOVER_FULL_OFFSET_PCT).coerceIn(recoverCore, 100)
            return SheddingThresholds(
                tierBDropPct = tierB,
                tierADropPct = tierA,
                coreOnlyDropPct = core,
                coreRecoverPct = recoverCore,
                fullRecoverPct = recoverFull,
            )
        }

        fun fromConfig(cfg: WatchConfig): SensorSheddingPolicy {
            val t = thresholdsFor(cfg.batteryLowPct, cfg.batteryCriticalPct)
            return SensorSheddingPolicy(
                tierBDropPct = t.tierBDropPct,
                tierADropPct = t.tierADropPct,
                coreOnlyDropPct = t.coreOnlyDropPct,
                coreRecoverPct = t.coreRecoverPct,
                fullRecoverPct = t.fullRecoverPct,
            )
        }

        /**
         * Shared optical gate used by both CollectionService and Collector:
         * CORE_ONLY always blocks optical; battery saver also blocks below
         * `battery_low_pct` while not charging.
         */
        fun isOpticalBatteryBlocked(
            tier: ShedTier,
            batteryPct: Int,
            charging: Boolean,
            batterySaverEnabled: Boolean,
            batteryLowPct: Int,
        ): Boolean {
            if (!tier.allowOpticalBursts()) return true
            return batterySaverEnabled && !charging &&
                batteryPct >= 0 && batteryPct < batteryLowPct
        }
    }
}

package com.potaeto.wear

import com.potaeto.wear.acquisition.SensorSheddingPolicy
import com.potaeto.wear.acquisition.ShedTier
import com.potaeto.wear.transport.WatchConfig
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class SensorSheddingPolicyTest {

    @Test
    fun `charging always returns full even at critical battery`() {
        val p = SensorSheddingPolicy()
        assertEquals(ShedTier.FULL, p.update(5, isCharging = true))
        assertEquals(ShedTier.FULL, p.update(0, isCharging = true))
        assertEquals(ShedTier.FULL, p.update(100, isCharging = true))
        assertEquals(ShedTier.FULL, p.tier)
    }

    @Test
    fun `disabled battery saver returns full`() {
        val p = SensorSheddingPolicy()
        assertEquals(ShedTier.FULL, p.update(5, isCharging = false, batterySaverEnabled = false))
        assertEquals(ShedTier.FULL, p.tier)
    }

    @Test
    fun `thresholds shed tier b then tier a then core only`() {
        val p = SensorSheddingPolicy()
        assertEquals(ShedTier.FULL, p.update(100, false))
        assertTrue(p.allowTierB() && p.allowTierA() && p.allowOpticalBursts())

        assertEquals(ShedTier.NO_TIER_B, p.update(19, false))
        assertFalse(p.allowTierB())
        assertTrue(p.allowTierA())
        assertTrue(p.allowOpticalBursts())

        assertEquals(ShedTier.NO_TIER_A, p.update(14, false))
        assertFalse(p.allowTierB())
        assertFalse(p.allowTierA())
        assertTrue(p.allowOpticalBursts())

        assertEquals(ShedTier.CORE_ONLY, p.update(9, false))
        assertFalse(p.allowTierB())
        assertFalse(p.allowTierA())
        assertFalse(p.allowOpticalBursts())
    }

    @Test
    fun `exact threshold boundaries`() {
        val p = SensorSheddingPolicy()
        assertEquals(ShedTier.FULL, p.update(20, false))
        assertEquals(ShedTier.NO_TIER_B, p.update(15, false))
        assertEquals(ShedTier.NO_TIER_A, p.update(10, false))
        assertEquals(ShedTier.CORE_ONLY, p.update(9, false))
    }

    @Test
    fun `no tier b does not flap at 20 percent until 25 percent`() {
        val p = SensorSheddingPolicy()
        assertEquals(ShedTier.NO_TIER_B, p.update(19, false))
        assertEquals(ShedTier.NO_TIER_B, p.update(21, false))
        assertEquals(ShedTier.NO_TIER_B, p.update(24, false))
        assertEquals(ShedTier.FULL, p.update(25, false))
        // From FULL, a small dip to 24 does not shed until below 20%.
        assertEquals(ShedTier.FULL, p.update(24, false))
        assertEquals(ShedTier.NO_TIER_B, p.update(19, false))
    }

    @Test
    fun `core only recovers to no tier a at plus ten then full at 25`() {
        val p = SensorSheddingPolicy()
        assertEquals(ShedTier.CORE_ONLY, p.update(9, false))
        assertEquals(ShedTier.CORE_ONLY, p.update(19, false))
        assertEquals(ShedTier.NO_TIER_A, p.update(20, false))
        assertEquals(ShedTier.NO_TIER_A, p.update(24, false))
        assertEquals(ShedTier.FULL, p.update(25, false))
    }

    @Test
    fun `charging recovers core only to full immediately`() {
        val p = SensorSheddingPolicy()
        assertEquals(ShedTier.CORE_ONLY, p.update(8, false))
        assertEquals(ShedTier.FULL, p.update(8, true))
        // Unplugging at low battery sheds immediately again.
        assertEquals(ShedTier.CORE_ONLY, p.update(8, false))
    }

    @Test
    fun `negative battery reading holds the current tier`() {
        val p = SensorSheddingPolicy()
        assertEquals(ShedTier.NO_TIER_A, p.update(12, false))
        assertEquals(ShedTier.NO_TIER_A, p.update(-1, false))
    }

    @Test
    fun `reset returns full`() {
        val p = SensorSheddingPolicy()
        p.update(5, false)
        assertEquals(ShedTier.CORE_ONLY, p.tier)
        p.reset()
        assertEquals(ShedTier.FULL, p.tier)
    }

    @Test
    fun `default config thresholds match staged 20 15 10 behavior`() {
        val t = SensorSheddingPolicy.thresholdsFor(
            lowPct = WatchConfig.DEFAULTS.batteryLowPct,
            criticalPct = WatchConfig.DEFAULTS.batteryCriticalPct,
        )
        assertEquals(20, t.tierBDropPct)
        assertEquals(15, t.tierADropPct)
        assertEquals(10, t.coreOnlyDropPct)
        assertEquals(20, t.coreRecoverPct)
        assertEquals(25, t.fullRecoverPct)
    }

    @Test
    fun `custom config low and critical percentages derive all thresholds`() {
        val t = SensorSheddingPolicy.thresholdsFor(lowPct = 30, criticalPct = 12)
        assertEquals(35, t.tierBDropPct)
        assertEquals(30, t.tierADropPct)
        assertEquals(14, t.coreOnlyDropPct)
        assertEquals(35, t.coreRecoverPct)
        assertEquals(40, t.fullRecoverPct)

        val p = SensorSheddingPolicy.fromConfig(
            WatchConfig.DEFAULTS.copy(batteryLowPct = 30, batteryCriticalPct = 12),
        )
        assertEquals(ShedTier.FULL, p.update(100, false))
        assertEquals(ShedTier.NO_TIER_B, p.update(34, false))
        assertEquals(ShedTier.NO_TIER_A, p.update(29, false))
        assertEquals(ShedTier.CORE_ONLY, p.update(13, false))
        // Recovery uses the config-derived hysteresis bands.
        assertEquals(ShedTier.NO_TIER_A, p.update(35, false))
        assertEquals(ShedTier.FULL, p.update(40, false))
    }

    @Test
    fun `thresholds clamp and stay ordered near 100 percent`() {
        val t = SensorSheddingPolicy.thresholdsFor(lowPct = 95, criticalPct = 90)
        assertEquals(100, t.tierBDropPct)
        assertEquals(95, t.tierADropPct)
        assertEquals(92, t.coreOnlyDropPct)
        assertEquals(100, t.coreRecoverPct)
        assertEquals(100, t.fullRecoverPct)
        assertTrue(t.coreOnlyDropPct <= t.tierADropPct)
        assertTrue(t.tierADropPct <= t.tierBDropPct)
        assertTrue(t.coreRecoverPct <= t.fullRecoverPct)

        val p = SensorSheddingPolicy()
        p.configure(lowPct = 30, criticalPct = 12)
        assertEquals(ShedTier.NO_TIER_B, p.update(33, false))
        assertEquals(ShedTier.NO_TIER_A, p.update(29, false))
        assertEquals(ShedTier.CORE_ONLY, p.update(13, false))
    }

    @Test
    fun `optical gate combines shedding tier and configured low pct`() {
        assertTrue(
            SensorSheddingPolicy.isOpticalBatteryBlocked(
                tier = ShedTier.CORE_ONLY, batteryPct = 80, charging = false,
                batterySaverEnabled = true, batteryLowPct = 15,
            ),
        )
        assertTrue(
            SensorSheddingPolicy.isOpticalBatteryBlocked(
                tier = ShedTier.NO_TIER_A, batteryPct = 10, charging = false,
                batterySaverEnabled = true, batteryLowPct = 15,
            ),
        )
        assertFalse(
            SensorSheddingPolicy.isOpticalBatteryBlocked(
                tier = ShedTier.NO_TIER_A, batteryPct = 15, charging = false,
                batterySaverEnabled = true, batteryLowPct = 15,
            ),
        )
        assertFalse(
            SensorSheddingPolicy.isOpticalBatteryBlocked(
                tier = ShedTier.NO_TIER_A, batteryPct = 10, charging = true,
                batterySaverEnabled = true, batteryLowPct = 15,
            ),
        )
        assertFalse(
            SensorSheddingPolicy.isOpticalBatteryBlocked(
                tier = ShedTier.NO_TIER_A, batteryPct = 10, charging = false,
                batterySaverEnabled = false, batteryLowPct = 15,
            ),
        )
        // Custom low threshold is honored by the shared gate.
        assertTrue(
            SensorSheddingPolicy.isOpticalBatteryBlocked(
                tier = ShedTier.NO_TIER_A, batteryPct = 25, charging = false,
                batterySaverEnabled = true, batteryLowPct = 30,
            ),
        )
    }
}

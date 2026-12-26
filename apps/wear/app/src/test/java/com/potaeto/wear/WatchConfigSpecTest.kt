package com.potaeto.wear

import com.potaeto.wear.acquisition.Collector
import com.potaeto.wear.acquisition.SensorSheddingPolicy
import com.potaeto.wear.transport.WatchConfig
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.nio.charset.StandardCharsets
import java.security.MessageDigest

class WatchConfigSpecTest {

    @Test
    fun `defaults equal current behaviour and round-trip through canonical json`() {
        val d = WatchConfig.DEFAULTS
        assertEquals("eco_continuous", d.profile)
        assertEquals(0, d.syncIntervalMin)
        assertEquals(15, d.ppgBurstIntervalMin)
        assertEquals(15, d.ppgBurstDurationSec)
        assertTrue(d.heartRateEnabled && d.ppgRawEnabled && d.fifoBatchingEnabled)
        assertEquals(40_000, d.accelPeriodUs)
        assertEquals(120_000_000L, d.accelFifoLatencyUs)
        assertEquals(60, d.wristOffConfirmSec)
        assertEquals(3, d.wristOnReadingsToConfirm)
        assertEquals(0, d.commandPollIntervalMin)
        assertEquals(15, d.batteryLowPct)
        assertEquals(8, d.batteryCriticalPct)
        assertEquals(50, d.storageMinFreeMb)
        assertEquals(0, d.chunkMaxDurationSec)
        assertEquals(1_000L, d.locationIntervalMs)
        assertEquals(20_000, d.ppgPeriodUs)
        assertEquals(1_000_000, d.lightPeriodUs)
        assertEquals(120, d.soloHrBurstIntervalMin)
        assertEquals(15, d.soloHrBurstDurationSec)
        assertFalse(d.soloHrInterleaveAfterPpg)
        assertEquals(2_000_000, d.pressurePeriodUs)
        assertTrue(d.pressureMotionGated)

        val parsed = WatchConfig.parse(d.toJson())
        assertEquals(d, parsed.config)
        assertTrue(parsed.rejectedKeys.isEmpty())
        assertEquals(WatchConfig.ALL_KEYS.sorted(), parsed.presentKeys.sorted())
    }

    @Test
    fun `canonical json is sorted compact and sha256 matches a manual digest`() {
        val cfg = WatchConfig.DEFAULTS.copy(syncIntervalMin = 30, profile = "imu_hr")
        val canonical = cfg.canonicalJson()
        assertTrue(canonical.startsWith("{\"accel_enabled\":true,\"accel_fifo_latency_us\":120000000"))
        assertFalse(canonical.contains(" "))
        val manual = MessageDigest.getInstance("SHA-256")
            .digest(canonical.toByteArray(StandardCharsets.UTF_8))
            .joinToString("") { "%02x".format(it) }
        assertEquals(manual, cfg.sha256())
        // Envelope verification path computes the same digest over the raw object.
        assertEquals(cfg.sha256(), WatchConfig.sha256OfJsonObject(cfg.toJson()))
    }

    @Test
    fun `every numeric bound clamps like the server spec`() {
        val result = WatchConfig.parse(
            JSONObject()
                .put("sync_interval_min", 10)
                .put("command_poll_interval_min", 999)
                .put("ppg_burst_interval_min", 999)
                .put("ppg_burst_duration_sec", 300)
                .put("accel_period_us", 1)
                .put("wrist_off_readings_to_confirm", 0)
                .put("wrist_on_readings_to_confirm", 99)
                .put("wrist_off_confirm_sec", 99_999)
                .put("wrist_check_interval_min", 0)
                .put("battery_low_pct", 0)
                .put("battery_critical_pct", 55)
                .put("storage_min_free_mb", 9_999)
                .put("chunk_max_duration_sec", 5)
                .put("location_interval_ms", 10),
        )
        val c = result.config
        assertEquals(15, c.syncIntervalMin) // radio 1..14 reports as 15
        assertEquals(180, c.commandPollIntervalMin)
        assertEquals(120, c.ppgBurstIntervalMin)
        assertEquals(60, c.ppgBurstDurationSec) // watch clamp 5..60
        assertEquals(10_000, c.accelPeriodUs)
        assertEquals(1, c.wristOffReadingsToConfirm)
        assertEquals(10, c.wristOnReadingsToConfirm)
        assertEquals(3600, c.wristOffConfirmSec)
        assertEquals(1, c.wristCheckIntervalMin)
        assertEquals(1, c.batteryLowPct)
        assertEquals(0, c.batteryCriticalPct) // cross-field: critical < low
        assertEquals(500, c.storageMinFreeMb)
        assertEquals(10, c.chunkMaxDurationSec)
        assertEquals(1_000L, c.locationIntervalMs)
        assertTrue(result.clampedKeys.map { it.key }.containsAll(
            listOf("sync_interval_min", "ppg_burst_duration_sec", "storage_min_free_mb", "chunk_max_duration_sec"),
        ))
        assertTrue(result.rejectedKeys.isEmpty())
    }

    @Test
    fun `upper and zero bounds clamp in the other direction`() {
        assertEquals(1_000_000, WatchConfig.parse(JSONObject().put("accel_period_us", 9_999_999)).config.accelPeriodUs)
        assertEquals(50, WatchConfig.parse(JSONObject().put("storage_min_free_mb", 1)).config.storageMinFreeMb)
        assertEquals(600, WatchConfig.parse(JSONObject().put("chunk_max_duration_sec", 99_999)).config.chunkMaxDurationSec)
        assertEquals(0, WatchConfig.parse(JSONObject().put("chunk_max_duration_sec", 0)).config.chunkMaxDurationSec)
        assertEquals(60_000L, WatchConfig.parse(JSONObject().put("location_interval_ms", 999_999)).config.locationIntervalMs)
        assertEquals(5, WatchConfig.parse(JSONObject().put("ppg_burst_duration_sec", 0)).config.ppgBurstDurationSec)
        assertEquals(0, WatchConfig.parse(JSONObject().put("sync_interval_min", -5)).config.syncIntervalMin)
        assertEquals(0, WatchConfig.parse(JSONObject().put("ppg_burst_interval_min", -1)).config.ppgBurstIntervalMin)
    }

    @Test
    fun `fifo latencies clamp to 3000 events and step range`() {
        val accel = WatchConfig.parse(
            JSONObject().put("accel_period_us", 40_000).put("accel_fifo_latency_us", 600_000_000),
        )
        assertEquals(3000L * 40_000L, accel.config.accelFifoLatencyUs)
        assertTrue(accel.clampedKeys.any { it.key == "accel_fifo_latency_us" })

        val step = WatchConfig.parse(JSONObject().put("step_fifo_latency_us", 4_000_000_000L))
        assertEquals(3_000_000_000L, step.config.stepFifoLatencyUs)
    }

    @Test
    fun `at least one imu stream is forced back on`() {
        val result = WatchConfig.parse(
            JSONObject().put("accel_enabled", false).put("step_counter_enabled", false),
        )
        assertTrue(result.config.accelEnabled)
        assertFalse(result.config.stepCounterEnabled)
        assertTrue(result.clampedKeys.any { it.key == "accel_enabled" })
    }

    @Test
    fun `wrong types and invalid profiles are rejected per key`() {
        val base = WatchConfig.DEFAULTS.copy(syncIntervalMin = 30)
        val result = WatchConfig.parse(
            JSONObject()
                .put("sync_interval_min", "30")
                .put("heart_rate_enabled", 1)
                .put("ppg_burst_interval_min", true)
                .put("accel_period_us", 40_000.5)
                .put("profile", "hovercraft")
                .put("location_enabled", "yes"),
            base = base,
        )
        assertEquals(30, result.config.syncIntervalMin) // base stands on rejection
        assertTrue(result.config.heartRateEnabled)
        assertEquals("eco_continuous", result.config.profile)
        val rejected = result.rejectedKeys.map { it.key }.toSet()
        assertEquals(
            setOf("sync_interval_min", "heart_rate_enabled", "ppg_burst_interval_min", "accel_period_us", "profile", "location_enabled"),
            rejected,
        )
        assertTrue(result.rejectedKeys.first { it.key == "profile" }.reason.startsWith("invalid_profile"))
    }

    @Test
    fun `unknown keys are ignored, not rejected`() {
        val result = WatchConfig.parse(
            JSONObject().put("future_key", true).put("another_new_key", 3).put("sync_interval_min", 30),
        )
        assertEquals(listOf("another_new_key", "future_key"), result.ignoredKeys)
        assertTrue(result.rejectedKeys.isEmpty())
        assertEquals(30, result.config.syncIntervalMin)
        assertEquals(listOf("sync_interval_min"), result.presentKeys)
    }

    @Test
    fun `schema above supported is rejected whole`() {
        val result = WatchConfig.parse(JSONObject().put("sync_interval_min", 30), schema = 99)
        assertTrue(result.schemaRejected)
        assertEquals(WatchConfig.DEFAULTS, result.config)
        assertEquals("unsupported_schema:99", result.rejectedKeys.single().reason)

        val envelope = WatchConfig.parseEnvelope(
            JSONObject()
                .put("config_schema", 99)
                .put("config_revision", 7)
                .put("config", JSONObject().put("sync_interval_min", 30)),
        )
        assertTrue(envelope.parse!!.schemaRejected)
        assertEquals(7, envelope.revision)
    }

    @Test
    fun `envelope unchanged carries no config`() {
        val envelope = WatchConfig.parseEnvelope(
            JSONObject()
                .put("unchanged", true)
                .put("config_revision", 14)
                .put("desired_revision", 14)
                .put("config_schema", 1)
                .put("unsupported_keys", JSONObject.NULL),
        )
        assertTrue(envelope.unchanged)
        assertEquals(null, envelope.parse)
    }

    @Test
    fun `live and restart keys partition every capture key`() {
        assertEquals(WatchConfig.ALL_KEYS.toSet(), WatchConfig.LIVE_KEYS + WatchConfig.RESTART_KEYS)
        assertTrue(WatchConfig.LIVE_KEYS.intersect(WatchConfig.RESTART_KEYS).isEmpty())
        assertEquals(WatchConfig.ALL_KEYS.size, WatchConfig.ALL_KEYS.toSet().size)
        assertEquals(WatchConfig.ALL_KEYS.size, WatchConfig.DEFAULTS.valuesMap().size)
    }

    @Test
    fun `collector fifo clamp honours sensor capacity`() {
        // 40ms period * 3000 events = 120s cap; a 600s request clamps to it.
        assertEquals(120_000_000, Collector.clampFifoLatencyUs(600_000_000, 40_000, 3000))
        // Under the cap passes through untouched.
        assertEquals(60_000_000, Collector.clampFifoLatencyUs(60_000_000, 40_000, 3000))
        // Sentinel period (step counter) assumes ~1 event/s: cap is 3000s, request passes.
        assertEquals(2_000_000_000, Collector.clampFifoLatencyUs(2_000_000_000, 3, 3000))
        assertEquals(0, Collector.clampFifoLatencyUs(0, 40_000, 3000))
        assertEquals(5_000_000, Collector.clampFifoLatencyUs(5_000_000, 20_000, 0)) // unknown capacity: untouched
    }

    @Test
    fun `eco offbody 60s fifo clamps to sensor capacity at normal period`() {
        // offbody_detect runs at SENSOR_DELAY_NORMAL (200ms); eco requests 60s FIFO.
        // 3000-event buffer holds 600s at that period, so 60s passes through.
        assertEquals(60_000_000, Collector.clampFifoLatencyUs(60_000_000, 200_000, 3000))
        // A small off-body FIFO (100 events) caps the effective latency at 20s.
        assertEquals(20_000_000, Collector.clampFifoLatencyUs(60_000_000, 200_000, 100))
        // Unknown capacity (0) leaves the request untouched, as for accel.
        assertEquals(60_000_000, Collector.clampFifoLatencyUs(60_000_000, 200_000, 0))
    }

    @Test
    fun `solo hr and tier sensor defaults match locked values`() {
        val d = WatchConfig.DEFAULTS
        assertTrue(d.soloHrBurstEnabled)
        assertEquals(120, d.soloHrBurstIntervalMin)
        assertEquals(15, d.soloHrBurstDurationSec)
        assertFalse(d.soloHrInterleaveAfterPpg)
        assertFalse(d.ppgBurstIncludeHr)
        assertTrue(d.lightEnabled)
        assertEquals(60_000_000L, d.lightFifoLatencyUs)
        assertTrue(d.pressureEnabled)
        assertEquals(2_000_000, d.pressurePeriodUs)
        assertTrue(d.pressureMotionGated)
        assertEquals(1_000_000, d.lightPeriodUs)
        assertEquals(20_000, d.ppgPeriodUs)
        assertEquals(60_000_000L, d.pressureFifoLatencyUs)
        assertFalse(d.motionGatedImuEnabled)
        assertEquals(40_000, d.gyroPeriodUs)
        assertFalse(d.rotationVectorEnabled)
        assertFalse(d.magnetometerEnabled)
        assertFalse(d.syncWifiPromptMode)

        val parsed = WatchConfig.parse(d.toJson())
        assertEquals(d, parsed.config)
        assertTrue(parsed.rejectedKeys.isEmpty())
        assertTrue(parsed.clampedKeys.isEmpty())
    }

    @Test
    fun `new sensor and solo hr keys parse and clamp`() {
        val result = WatchConfig.parse(
            JSONObject()
                .put("solo_hr_burst_interval_min", 999)
                .put("solo_hr_burst_duration_sec", 1)
                .put("light_fifo_latency_us", 999_999_999)
                .put("pressure_period_us", 99_999_999)
                .put("pressure_fifo_latency_us", -5)
                .put("gyro_period_us", 1),
        )
        val c = result.config
        assertEquals(120, c.soloHrBurstIntervalMin)
        assertEquals(15, c.soloHrBurstDurationSec)
        assertEquals(600_000_000L, c.lightFifoLatencyUs)
        assertEquals(10_000_000, c.pressurePeriodUs)
        assertEquals(0L, c.pressureFifoLatencyUs)
        assertEquals(10_000, c.gyroPeriodUs)
        val clamped = result.clampedKeys.map { it.key }.toSet()
        assertTrue(
            clamped.containsAll(
                setOf(
                    "solo_hr_burst_interval_min", "solo_hr_burst_duration_sec",
                    "light_fifo_latency_us", "pressure_period_us",
                    "pressure_fifo_latency_us", "gyro_period_us",
                ),
            ),
        )
        assertTrue(result.rejectedKeys.isEmpty())

        // Lower bounds.
        val low = WatchConfig.parse(
            JSONObject()
                .put("solo_hr_burst_interval_min", -1)
                .put("solo_hr_burst_duration_sec", 999)
                .put("pressure_period_us", 1)
                .put("gyro_period_us", 9_999_999),
        ).config
        assertEquals(0, low.soloHrBurstIntervalMin)
        assertEquals(60, low.soloHrBurstDurationSec)
        assertEquals(100_000, low.pressurePeriodUs)
        assertEquals(1_000_000, low.gyroPeriodUs)
    }

    @Test
    fun `pressure fifo latency clamps to 3000 events at pressure period`() {
        val parsed = WatchConfig.parse(
            JSONObject().put("pressure_period_us", 100_000).put("pressure_fifo_latency_us", 600_000_000),
        )
        assertEquals(3000L * 100_000L, parsed.config.pressureFifoLatencyUs)
        assertTrue(parsed.clampedKeys.any { it.key == "pressure_fifo_latency_us" })
    }

    @Test
    fun `battery low and critical config values drive shedding thresholds`() {
        val defaults = WatchConfig.DEFAULTS
        val t0 = SensorSheddingPolicy.thresholdsFor(defaults.batteryLowPct, defaults.batteryCriticalPct)
        assertEquals(20, t0.tierBDropPct)
        assertEquals(15, t0.tierADropPct)
        assertEquals(10, t0.coreOnlyDropPct)
        assertEquals(20, t0.coreRecoverPct)
        assertEquals(25, t0.fullRecoverPct)

        val parsed = WatchConfig.parse(
            JSONObject().put("battery_low_pct", 30).put("battery_critical_pct", 12),
        ).config
        val t1 = SensorSheddingPolicy.thresholdsFor(parsed.batteryLowPct, parsed.batteryCriticalPct)
        assertEquals(35, t1.tierBDropPct)
        assertEquals(30, t1.tierADropPct)
        assertEquals(14, t1.coreOnlyDropPct)
        assertEquals(35, t1.coreRecoverPct)
        assertEquals(40, t1.fullRecoverPct)
        assertTrue("battery saver toggle remains part of live config", parsed.batterySaverEnabled)
    }

    @Test
    fun `new live and restart key partition matches the brief`() {
        val liveSolo = setOf(
            "solo_hr_burst_enabled", "solo_hr_burst_interval_min",
            "solo_hr_burst_duration_sec", "solo_hr_interleave_after_ppg",
            "sync_wifi_prompt_mode",
        )
        assertTrue(WatchConfig.LIVE_KEYS.containsAll(liveSolo))
        val restartSensors = setOf(
            "light_enabled", "light_fifo_latency_us",
            "pressure_enabled", "pressure_period_us", "pressure_fifo_latency_us",
            "motion_gated_imu_enabled", "gyro_period_us",
            "rotation_vector_enabled", "magnetometer_enabled",
        )
        assertTrue(WatchConfig.RESTART_KEYS.containsAll(restartSensors))
        assertTrue(liveSolo.intersect(restartSensors).isEmpty())
        assertEquals(WatchConfig.ALL_KEYS.toSet(), WatchConfig.LIVE_KEYS + WatchConfig.RESTART_KEYS)
    }
    @Test
    fun `ppg and light period keys parse and clamp`() {
        val hi = WatchConfig.parse(
            JSONObject().put("ppg_period_us", 9_999_999).put("light_period_us", 999_999_999),
        ).config
        assertEquals(1_000_000, hi.ppgPeriodUs)
        assertEquals(60_000_000, hi.lightPeriodUs)

        val lo = WatchConfig.parse(
            JSONObject().put("ppg_period_us", 1).put("light_period_us", 1),
        ).config
        assertEquals(10_000, lo.ppgPeriodUs)
        assertEquals(100_000, lo.lightPeriodUs)

        val rejected = WatchConfig.parse(
            JSONObject().put("ppg_period_us", "fast").put("light_period_us", true),
        )
        assertTrue(rejected.rejectedKeys.map { it.key }.containsAll(listOf("ppg_period_us", "light_period_us")))
        assertEquals(20_000, rejected.config.ppgPeriodUs)
        assertEquals(1_000_000, rejected.config.lightPeriodUs)
    }

    @Test
    fun `eco stream requests use non wakeup low power settings`() {
        val reqs = Collector.buildStreamRequests(
            profile = "eco_continuous",
            useFifo = true,
            includeHr = true,
            includeExpPpg = true,
            cfg = WatchConfig.DEFAULTS,
        ).associateBy { it.stream }

        val accel = reqs.getValue("accelerometer")
        assertEquals(40_000, accel.periodUs)
        assertEquals(120_000_000, accel.maxLatencyUs)
        assertFalse(accel.preferWakeUp)

        val step = reqs.getValue("step_counter")
        assertFalse(step.preferWakeUp)
        assertEquals(60_000_000, step.maxLatencyUs)

        val offbody = reqs.getValue("offbody_detect")
        assertFalse(offbody.preferWakeUp)
        assertEquals(1_000_000, offbody.periodUs)
        assertEquals(60_000_000, offbody.maxLatencyUs)

        val light = reqs.getValue("ambient_light")
        assertFalse(light.preferWakeUp)
        assertEquals(1_000_000, light.periodUs)
        assertEquals(60_000_000, light.maxLatencyUs)

        val pressure = reqs.getValue("pressure")
        assertFalse(pressure.preferWakeUp)
        assertEquals(2_000_000, pressure.periodUs)
        assertEquals(60_000_000, pressure.maxLatencyUs)
    }

    @Test
    fun `ppg experiment profile uses configured ppg period`() {
        val reqs = Collector.buildStreamRequests(
            profile = "ppg_exp_65572",
            useFifo = false,
            includeHr = true,
            includeExpPpg = true,
            cfg = WatchConfig.DEFAULTS.copy(ppgPeriodUs = 50_000),
        )
        val ppg = reqs.first { it.stream == "ppg_raw" }
        assertEquals(50_000, ppg.periodUs)
        assertEquals(0, ppg.maxLatencyUs)
        assertFalse(ppg.preferWakeUp)
    }
}

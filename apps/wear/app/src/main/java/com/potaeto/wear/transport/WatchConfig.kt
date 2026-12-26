package com.potaeto.wear.transport

import org.json.JSONObject
import java.nio.charset.StandardCharsets
import java.security.MessageDigest

/** One config key that was rejected (wrong type / invalid value) with the reason. */
data class KeyRejection(val key: String, val reason: String)

/**
 * Result of strictly parsing one server config object.
 *
 * Unknown keys are ignored (forward compatibility), wrong-typed or invalid-enum
 * values are rejected per key (the base value stands), and in-type but
 * out-of-range numbers are clamped to the mirrored server bounds and reported
 * in [clampedKeys] so the ack can show the adjustment.
 */
data class ParseResult(
    val config: WatchConfig,
    val ignoredKeys: List<String> = emptyList(),
    val rejectedKeys: List<KeyRejection> = emptyList(),
    val clampedKeys: List<KeyRejection> = emptyList(),
    val schema: Int = WatchConfig.SUPPORTED_SCHEMA,
    val schemaRejected: Boolean = false,
    /** Capture keys actually present in the parsed object. */
    val presentKeys: List<String> = emptyList(),
)

/** Parsed `/v1/wearables/config` envelope. */
data class ConfigEnvelope(
    val deviceId: String?,
    val revision: Int,
    val schema: Int,
    val sha256: String?,
    val minAppVersionCode: Int?,
    val unchanged: Boolean,
    val unsupportedKeys: List<String>,
    val parse: ParseResult?,
)

/**
 * Mirror of `app/wearables/config.py` CONFIG_SPEC (capture scope only).
 *
 * Defaults equal the pre-generic-config watch behaviour, so a seeded device
 * behaves exactly as an unconfigured one. Bounds mirror the server table,
 * with the tighter watch-side clamps from the 0.4.0 spec: radio intervals are
 * 0 (manual) or 15..180, the PPG burst duration clamps to 5..60 s locally,
 * storage clamps to 50..500 MB, chunk duration is 0 (profile default) or
 * 10..600 s, and `location_interval_ms` (1000..60000) is the one capture key
 * this build adds ahead of the server table.
 *
 * Pure JVM (org.json + java.security only) like WristHysteresis, so the whole
 * spec is covered by unit tests. LIVE_KEYS can change behaviour without a
 * capture restart; RESTART_KEYS are deferred to cfg_pending and only become
 * effective when the next capture starts.
 */
data class WatchConfig(
    val profile: String = DEFAULT_PROFILE,
    val syncIntervalMin: Int = 0,
    val ppgBurstIntervalMin: Int = 15,
    val ppgBurstDurationSec: Int = 15,
    val heartRateEnabled: Boolean = true,
    val ppgRawEnabled: Boolean = true,
    val ppgBurstEnabled: Boolean = true,
    val ppgPeriodUs: Int = 20_000,
    // Default off: registering TYPE_HEART_RATE concurrently with raw PPG
    // suppresses firmware HR events on PixArt PAH8011 (solo locks in ~14s).
    val ppgBurstIncludeHr: Boolean = false,
    val soloHrBurstEnabled: Boolean = true,
    val soloHrBurstIntervalMin: Int = 120,
    val soloHrBurstDurationSec: Int = 15,
    val soloHrInterleaveAfterPpg: Boolean = false,
    val fifoBatchingEnabled: Boolean = true,
    val accelEnabled: Boolean = true,
    val accelPeriodUs: Int = 40_000,
    val accelFifoLatencyUs: Long = 120_000_000L,
    val stepCounterEnabled: Boolean = true,
    val stepFifoLatencyUs: Long = 60_000_000L,
    val offbodyEnabled: Boolean = true,
    val lightEnabled: Boolean = true,
    val lightPeriodUs: Int = 1_000_000,
    val lightFifoLatencyUs: Long = 60_000_000L,
    val pressureEnabled: Boolean = true,
    val pressurePeriodUs: Int = 2_000_000,
    val pressureFifoLatencyUs: Long = 60_000_000L,
    val pressureMotionGated: Boolean = true,
    val motionGatedImuEnabled: Boolean = false,
    val gyroPeriodUs: Int = 40_000,
    val rotationVectorEnabled: Boolean = false,
    val magnetometerEnabled: Boolean = false,
    val syncWifiPromptMode: Boolean = false,
    val wristGatingEnabled: Boolean = true,
    val wristOffReadingsToConfirm: Int = 2,
    val wristOffConfirmSec: Int = 60,
    val wristOnReadingsToConfirm: Int = 3,
    val wristCheckIntervalMin: Int = 10,
    val commandPollIntervalMin: Int = 0,
    val ecoStoreAndForward: Boolean = true,
    val activePollEnabled: Boolean = false,
    val hapticsMuted: Boolean = false,
    val locationEnabled: Boolean = false,
    val locationIntervalMs: Long = 1_000L,
    val batterySaverEnabled: Boolean = true,
    val batteryLowPct: Int = 15,
    val batteryCriticalPct: Int = 8,
    val storageMinFreeMb: Int = 50,
    val chunkMaxDurationSec: Int = 0,
) {
    fun valuesMap(): Map<String, Any> = linkedMapOf(
        "profile" to profile,
        "sync_interval_min" to syncIntervalMin,
        "ppg_burst_interval_min" to ppgBurstIntervalMin,
        "ppg_burst_duration_sec" to ppgBurstDurationSec,
        "heart_rate_enabled" to heartRateEnabled,
        "ppg_raw_enabled" to ppgRawEnabled,
        "ppg_burst_enabled" to ppgBurstEnabled,
        "ppg_period_us" to ppgPeriodUs,
        "ppg_burst_include_hr" to ppgBurstIncludeHr,
        "solo_hr_burst_enabled" to soloHrBurstEnabled,
        "solo_hr_burst_interval_min" to soloHrBurstIntervalMin,
        "solo_hr_burst_duration_sec" to soloHrBurstDurationSec,
        "solo_hr_interleave_after_ppg" to soloHrInterleaveAfterPpg,
        "fifo_batching_enabled" to fifoBatchingEnabled,
        "accel_enabled" to accelEnabled,
        "accel_period_us" to accelPeriodUs,
        "accel_fifo_latency_us" to accelFifoLatencyUs,
        "step_counter_enabled" to stepCounterEnabled,
        "step_fifo_latency_us" to stepFifoLatencyUs,
        "offbody_enabled" to offbodyEnabled,
        "light_enabled" to lightEnabled,
        "light_period_us" to lightPeriodUs,
        "light_fifo_latency_us" to lightFifoLatencyUs,
        "pressure_enabled" to pressureEnabled,
        "pressure_period_us" to pressurePeriodUs,
        "pressure_fifo_latency_us" to pressureFifoLatencyUs,
        "pressure_motion_gated" to pressureMotionGated,
        "motion_gated_imu_enabled" to motionGatedImuEnabled,
        "gyro_period_us" to gyroPeriodUs,
        "rotation_vector_enabled" to rotationVectorEnabled,
        "magnetometer_enabled" to magnetometerEnabled,
        "sync_wifi_prompt_mode" to syncWifiPromptMode,
        "wrist_gating_enabled" to wristGatingEnabled,
        "wrist_off_readings_to_confirm" to wristOffReadingsToConfirm,
        "wrist_off_confirm_sec" to wristOffConfirmSec,
        "wrist_on_readings_to_confirm" to wristOnReadingsToConfirm,
        "wrist_check_interval_min" to wristCheckIntervalMin,
        "command_poll_interval_min" to commandPollIntervalMin,
        "eco_store_and_forward" to ecoStoreAndForward,
        "active_poll_enabled" to activePollEnabled,
        "haptics_muted" to hapticsMuted,
        "location_enabled" to locationEnabled,
        "location_interval_ms" to locationIntervalMs,
        "battery_saver_enabled" to batterySaverEnabled,
        "battery_low_pct" to batteryLowPct,
        "battery_critical_pct" to batteryCriticalPct,
        "storage_min_free_mb" to storageMinFreeMb,
        "chunk_max_duration_sec" to chunkMaxDurationSec,
    )

    fun toJson(): JSONObject {
        val out = JSONObject()
        for ((key, value) in valuesMap()) out.put(key, value)
        return out
    }

    /** Canonical JSON exactly like the server: sorted keys, compact separators. */
    fun canonicalJson(): String = canonicalJsonOf(valuesMap())

    fun sha256(): String = sha256Hex(canonicalJson())

    /** Materialise the keys that have a legacy Prefs slot onto prefs. */
    fun materialize(prefs: Prefs, keys: Set<String>) {
        if ("profile" in keys) prefs.profile = profile
        if ("heart_rate_enabled" in keys) prefs.heartRateEnabled = heartRateEnabled
        if ("ppg_raw_enabled" in keys) prefs.experimentalPpgEnabled = ppgRawEnabled
        if ("fifo_batching_enabled" in keys) prefs.fifoBatchingEnabled = fifoBatchingEnabled
        if ("location_enabled" in keys) prefs.locationEnabled = locationEnabled
        if ("eco_store_and_forward" in keys) prefs.ecoStoreAndForward = ecoStoreAndForward
        if ("sync_interval_min" in keys) prefs.syncIntervalMinutes = syncIntervalMin
        if ("ppg_burst_interval_min" in keys) prefs.ppgBurstIntervalMinutes = ppgBurstIntervalMin
        if ("ppg_burst_duration_sec" in keys) prefs.ppgBurstDurationSec = ppgBurstDurationSec
        if ("ppg_burst_enabled" in keys) prefs.ppgBurstEnabled = ppgBurstEnabled
        if ("command_poll_interval_min" in keys) prefs.commandPollIntervalMinutes = commandPollIntervalMin
        if ("active_poll_enabled" in keys) prefs.activePollEnabled = activePollEnabled
        if ("haptics_muted" in keys) prefs.hapticsMuted = hapticsMuted
        if ("sync_wifi_prompt_mode" in keys) prefs.syncWifiPromptMode = syncWifiPromptMode
    }

    companion object {
        const val DEFAULT_PROFILE = "eco_continuous"

        /** Mirrors Collector.PROFILE_VALUES / the server ALLOWED_CAPTURE_PROFILES. */
        val PROFILE_VALUES: Set<String> = setOf(
            "eco_continuous", "imu_50hz", "imu_hr", "ppg_exp_65572", "multimodal_exp", "gps_imu",
        )

        /** Server sends schema 1 today; this build also understands 2 (location_interval_ms). */
        const val SUPPORTED_SCHEMA = 2

        const val RADIO_MIN_ACTIVE = 15
        const val RADIO_MAX = 180
        const val PPG_DURATION_MIN_SEC = 5
        const val PPG_DURATION_MAX_SEC = 60
        const val SOLO_HR_DURATION_MIN_SEC = 15
        const val SOLO_HR_DURATION_MAX_SEC = 60
        const val FIFO_MAX_EVENTS = 3000
        const val STEP_EVENT_PERIOD_US = 1_000_000L

        val ALL_KEYS: List<String> = listOf(
            "profile", "sync_interval_min", "ppg_burst_interval_min", "ppg_burst_duration_sec",
            "heart_rate_enabled", "ppg_raw_enabled", "ppg_burst_enabled", "ppg_burst_include_hr",
            "ppg_period_us",
            "solo_hr_burst_enabled", "solo_hr_burst_interval_min", "solo_hr_burst_duration_sec",
            "solo_hr_interleave_after_ppg",
            "fifo_batching_enabled", "accel_enabled", "accel_period_us", "accel_fifo_latency_us",
            "step_counter_enabled", "step_fifo_latency_us", "offbody_enabled",
            "light_enabled", "light_period_us", "light_fifo_latency_us", "pressure_enabled", "pressure_period_us",
            "pressure_fifo_latency_us", "pressure_motion_gated", "motion_gated_imu_enabled", "gyro_period_us",
            "rotation_vector_enabled", "magnetometer_enabled", "sync_wifi_prompt_mode",
            "wrist_gating_enabled",
            "wrist_off_readings_to_confirm", "wrist_off_confirm_sec", "wrist_on_readings_to_confirm",
            "wrist_check_interval_min", "command_poll_interval_min", "eco_store_and_forward",
            "active_poll_enabled", "haptics_muted", "location_enabled", "location_interval_ms",
            "battery_saver_enabled", "battery_low_pct", "battery_critical_pct",
            "storage_min_free_mb", "chunk_max_duration_sec",
        )

        /** Keys that take effect immediately, without restarting capture. */
        val LIVE_KEYS: Set<String> = setOf(
            "sync_interval_min", "command_poll_interval_min", "ppg_burst_interval_min",
            "ppg_burst_duration_sec", "ppg_burst_enabled", "ppg_burst_include_hr", "ppg_period_us",
            "solo_hr_burst_enabled", "solo_hr_burst_interval_min", "solo_hr_burst_duration_sec",
            "solo_hr_interleave_after_ppg", "sync_wifi_prompt_mode",
            "eco_store_and_forward", "active_poll_enabled", "haptics_muted",
            "wrist_gating_enabled", "wrist_off_readings_to_confirm", "wrist_off_confirm_sec",
            "wrist_on_readings_to_confirm", "wrist_check_interval_min",
            "battery_saver_enabled", "battery_low_pct", "battery_critical_pct",
            "storage_min_free_mb",
        )

        /** Keys that only become effective at the next capture start (cfg_pending). */
        val RESTART_KEYS: Set<String> = setOf(
            "profile", "heart_rate_enabled", "ppg_raw_enabled", "fifo_batching_enabled",
            "accel_enabled", "accel_period_us", "accel_fifo_latency_us",
            "step_counter_enabled", "step_fifo_latency_us", "offbody_enabled",
            "light_enabled", "light_period_us", "light_fifo_latency_us", "pressure_enabled", "pressure_period_us",
            "pressure_fifo_latency_us", "pressure_motion_gated", "motion_gated_imu_enabled", "gyro_period_us",
            "rotation_vector_enabled", "magnetometer_enabled",
            "location_enabled", "location_interval_ms", "chunk_max_duration_sec",
        )

        val DEFAULTS = WatchConfig()

        /** Radio guardrail shared by sync/poll: 0 = manual, else 15..180 (1..14 reports as 15). */
        fun clampRadioInterval(value: Long): Int = when {
            value <= 0L -> 0
            value < RADIO_MIN_ACTIVE -> RADIO_MIN_ACTIVE
            value > RADIO_MAX -> RADIO_MAX
            else -> value.toInt()
        }

        fun canonicalJsonOf(values: Map<String, Any>): String =
            values.entries.sortedBy { it.key }.joinToString(separator = ",", prefix = "{", postfix = "}") { (key, value) ->
                "${JSONObject.quote(key)}:${jsonValue(value)}"
            }

        private fun jsonValue(value: Any): String = when (value) {
            is Boolean -> value.toString()
            is Number -> value.toString()
            else -> JSONObject.quote(value.toString())
        }

        fun sha256Hex(text: String): String =
            MessageDigest.getInstance("SHA-256")
                .digest(text.toByteArray(StandardCharsets.UTF_8))
                .joinToString("") { "%02x".format(it) }

        /** SHA-256 of the canonical form of a raw config object (envelope verification). */
        fun sha256OfJsonObject(obj: JSONObject): String {
            val values = linkedMapOf<String, Any>()
            val keys = obj.keys()
            while (keys.hasNext()) {
                val key = keys.next()
                val raw = obj.opt(key)
                if (raw != null && raw != JSONObject.NULL) values[key] = raw
            }
            return sha256Hex(canonicalJsonOf(values))
        }

        fun fromValues(values: Map<String, Any>, base: WatchConfig = DEFAULTS): WatchConfig {
            fun boolAt(key: String, fallback: Boolean): Boolean =
                (values[key] as? Boolean) ?: fallback

            fun intAt(key: String, fallback: Int): Int =
                ((values[key] as? Number)?.toLong())?.toInt() ?: fallback

            fun longAt(key: String, fallback: Long): Long =
                (values[key] as? Number)?.toLong() ?: fallback

            return WatchConfig(
                profile = values["profile"] as? String ?: base.profile,
                syncIntervalMin = intAt("sync_interval_min", base.syncIntervalMin),
                ppgBurstIntervalMin = intAt("ppg_burst_interval_min", base.ppgBurstIntervalMin),
                ppgBurstDurationSec = intAt("ppg_burst_duration_sec", base.ppgBurstDurationSec),
                heartRateEnabled = boolAt("heart_rate_enabled", base.heartRateEnabled),
                ppgRawEnabled = boolAt("ppg_raw_enabled", base.ppgRawEnabled),
                ppgBurstEnabled = boolAt("ppg_burst_enabled", base.ppgBurstEnabled),
                ppgPeriodUs = intAt("ppg_period_us", base.ppgPeriodUs),
                ppgBurstIncludeHr = boolAt("ppg_burst_include_hr", base.ppgBurstIncludeHr),
                soloHrBurstEnabled = boolAt("solo_hr_burst_enabled", base.soloHrBurstEnabled),
                soloHrBurstIntervalMin = intAt("solo_hr_burst_interval_min", base.soloHrBurstIntervalMin),
                soloHrBurstDurationSec = intAt("solo_hr_burst_duration_sec", base.soloHrBurstDurationSec),
                soloHrInterleaveAfterPpg = boolAt("solo_hr_interleave_after_ppg", base.soloHrInterleaveAfterPpg),
                fifoBatchingEnabled = boolAt("fifo_batching_enabled", base.fifoBatchingEnabled),
                accelEnabled = boolAt("accel_enabled", base.accelEnabled),
                accelPeriodUs = intAt("accel_period_us", base.accelPeriodUs),
                accelFifoLatencyUs = longAt("accel_fifo_latency_us", base.accelFifoLatencyUs),
                stepCounterEnabled = boolAt("step_counter_enabled", base.stepCounterEnabled),
                stepFifoLatencyUs = longAt("step_fifo_latency_us", base.stepFifoLatencyUs),
                offbodyEnabled = boolAt("offbody_enabled", base.offbodyEnabled),
                lightEnabled = boolAt("light_enabled", base.lightEnabled),
                lightPeriodUs = intAt("light_period_us", base.lightPeriodUs),
                lightFifoLatencyUs = longAt("light_fifo_latency_us", base.lightFifoLatencyUs),
                pressureEnabled = boolAt("pressure_enabled", base.pressureEnabled),
                pressurePeriodUs = intAt("pressure_period_us", base.pressurePeriodUs),
                pressureFifoLatencyUs = longAt("pressure_fifo_latency_us", base.pressureFifoLatencyUs),
                pressureMotionGated = boolAt("pressure_motion_gated", base.pressureMotionGated),
                motionGatedImuEnabled = boolAt("motion_gated_imu_enabled", base.motionGatedImuEnabled),
                gyroPeriodUs = intAt("gyro_period_us", base.gyroPeriodUs),
                rotationVectorEnabled = boolAt("rotation_vector_enabled", base.rotationVectorEnabled),
                magnetometerEnabled = boolAt("magnetometer_enabled", base.magnetometerEnabled),
                syncWifiPromptMode = boolAt("sync_wifi_prompt_mode", base.syncWifiPromptMode),
                wristGatingEnabled = boolAt("wrist_gating_enabled", base.wristGatingEnabled),
                wristOffReadingsToConfirm = intAt("wrist_off_readings_to_confirm", base.wristOffReadingsToConfirm),
                wristOffConfirmSec = intAt("wrist_off_confirm_sec", base.wristOffConfirmSec),
                wristOnReadingsToConfirm = intAt("wrist_on_readings_to_confirm", base.wristOnReadingsToConfirm),
                wristCheckIntervalMin = intAt("wrist_check_interval_min", base.wristCheckIntervalMin),
                commandPollIntervalMin = intAt("command_poll_interval_min", base.commandPollIntervalMin),
                ecoStoreAndForward = boolAt("eco_store_and_forward", base.ecoStoreAndForward),
                activePollEnabled = boolAt("active_poll_enabled", base.activePollEnabled),
                hapticsMuted = boolAt("haptics_muted", base.hapticsMuted),
                locationEnabled = boolAt("location_enabled", base.locationEnabled),
                locationIntervalMs = longAt("location_interval_ms", base.locationIntervalMs),
                batterySaverEnabled = boolAt("battery_saver_enabled", base.batterySaverEnabled),
                batteryLowPct = intAt("battery_low_pct", base.batteryLowPct),
                batteryCriticalPct = intAt("battery_critical_pct", base.batteryCriticalPct),
                storageMinFreeMb = intAt("storage_min_free_mb", base.storageMinFreeMb),
                chunkMaxDurationSec = intAt("chunk_max_duration_sec", base.chunkMaxDurationSec),
            )
        }

        fun parse(
            json: JSONObject,
            base: WatchConfig = DEFAULTS,
            schema: Int = SUPPORTED_SCHEMA,
        ): ParseResult {
            if (schema > SUPPORTED_SCHEMA) {
                return ParseResult(
                    config = base,
                    rejectedKeys = listOf(KeyRejection("config_schema", "unsupported_schema:$schema")),
                    schema = schema,
                    schemaRejected = true,
                )
            }
            val values = base.valuesMap().toMutableMap()
            val ignored = mutableListOf<String>()
            val rejected = mutableListOf<KeyRejection>()
            val clamped = mutableListOf<KeyRejection>()

            fun integral(raw: Any?): Long? = when (raw) {
                is Byte, is Short, is Int, is Long -> (raw as Number).toLong()
                is Float -> if (raw.isFinite() && raw % 1f == 0f) raw.toLong() else null
                is Double -> if (raw.isFinite() && raw % 1.0 == 0.0) raw.toLong() else null
                else -> null
            }

            fun putInt(key: String, raw: Long, lo: Int, hi: Int) {
                val v = raw.toInt().coerceIn(lo, hi)
                if (v.toLong() != raw) clamped += KeyRejection(key, "clamped_from_$raw")
                values[key] = v
            }

            fun putLong(key: String, raw: Long, lo: Long, hi: Long) {
                val v = raw.coerceIn(lo, hi)
                if (v != raw) clamped += KeyRejection(key, "clamped_from_$raw")
                values[key] = v
            }

            fun putRadio(key: String, raw: Long) {
                val v = clampRadioInterval(raw)
                if (v.toLong() != raw) clamped += KeyRejection(key, "clamped_from_$raw")
                values[key] = v
            }

            fun putBool(key: String, raw: Any) {
                if (raw is Boolean) values[key] = raw
                else rejected += KeyRejection(key, "type_expected_boolean")
            }

            val present = mutableListOf<String>()
            val keys = json.keys()
            while (keys.hasNext()) {
                val key = keys.next()
                if (key !in ALL_KEYS) {
                    ignored += key
                    continue
                }
                present += key
                val raw: Any? = json.opt(key)
                if (raw == null || raw == JSONObject.NULL) {
                    rejected += KeyRejection(key, "null_value")
                    continue
                }
                when (key) {
                    "profile" -> {
                        val v = raw as? String
                        if (v != null && v in PROFILE_VALUES) {
                            values[key] = v
                        } else {
                            rejected += KeyRejection(key, "invalid_profile:${raw}")
                        }
                    }
                    "sync_interval_min", "command_poll_interval_min" -> {
                        val v = integral(raw)
                        if (v == null) rejected += KeyRejection(key, "type_expected_integer") else putRadio(key, v)
                    }
                    "ppg_burst_interval_min", "solo_hr_burst_interval_min" -> {
                        val v = integral(raw)
                        if (v == null) rejected += KeyRejection(key, "type_expected_integer") else putInt(key, v, 0, 120)
                    }
                    "ppg_burst_duration_sec" -> {
                        val v = integral(raw)
                        if (v == null) {
                            rejected += KeyRejection(key, "type_expected_integer")
                        } else {
                            putInt(key, v.coerceIn(0L, 300L), PPG_DURATION_MIN_SEC, PPG_DURATION_MAX_SEC)
                            if (v < 0L || v > 300L) clamped += KeyRejection(key, "outside_server_range_0_300")
                        }
                    }
                    "solo_hr_burst_duration_sec" -> {
                        val v = integral(raw)
                        if (v == null) rejected += KeyRejection(key, "type_expected_integer") else putInt(key, v, SOLO_HR_DURATION_MIN_SEC, SOLO_HR_DURATION_MAX_SEC)
                    }
                    "accel_period_us", "gyro_period_us" -> {
                        val v = integral(raw)
                        if (v == null) rejected += KeyRejection(key, "type_expected_integer") else putInt(key, v, 10_000, 1_000_000)
                    }
                    "pressure_period_us" -> {
                        val v = integral(raw)
                        if (v == null) rejected += KeyRejection(key, "type_expected_integer") else putInt(key, v, 100_000, 10_000_000)
                    }
                    "ppg_period_us" -> {
                        val v = integral(raw)
                        if (v == null) rejected += KeyRejection(key, "type_expected_integer") else putInt(key, v, 10_000, 1_000_000)
                    }
                    "light_period_us" -> {
                        val v = integral(raw)
                        if (v == null) rejected += KeyRejection(key, "type_expected_integer") else putInt(key, v, 100_000, 60_000_000)
                    }
                    "accel_fifo_latency_us", "light_fifo_latency_us", "pressure_fifo_latency_us" -> {
                        val v = integral(raw)
                        if (v == null) rejected += KeyRejection(key, "type_expected_integer") else putLong(key, v, 0L, 600_000_000L)
                    }
                    "step_fifo_latency_us" -> {
                        val v = integral(raw)
                        if (v == null) rejected += KeyRejection(key, "type_expected_integer") else putLong(key, v, 0L, FIFO_MAX_EVENTS * STEP_EVENT_PERIOD_US)
                    }
                    "wrist_off_readings_to_confirm", "wrist_on_readings_to_confirm" -> {
                        val v = integral(raw)
                        if (v == null) rejected += KeyRejection(key, "type_expected_integer") else putInt(key, v, 1, 10)
                    }
                    "wrist_off_confirm_sec" -> {
                        val v = integral(raw)
                        if (v == null) rejected += KeyRejection(key, "type_expected_integer") else putInt(key, v, 0, 3600)
                    }
                    "wrist_check_interval_min" -> {
                        val v = integral(raw)
                        if (v == null) rejected += KeyRejection(key, "type_expected_integer") else putInt(key, v, 1, 180)
                    }
                    "location_interval_ms" -> {
                        val v = integral(raw)
                        if (v == null) rejected += KeyRejection(key, "type_expected_integer") else putLong(key, v, 1_000L, 60_000L)
                    }
                    "battery_low_pct" -> {
                        val v = integral(raw)
                        if (v == null) rejected += KeyRejection(key, "type_expected_integer") else putInt(key, v, 1, 100)
                    }
                    "battery_critical_pct" -> {
                        val v = integral(raw)
                        if (v == null) rejected += KeyRejection(key, "type_expected_integer") else putInt(key, v, 0, 100)
                    }
                    "storage_min_free_mb" -> {
                        val v = integral(raw)
                        if (v == null) rejected += KeyRejection(key, "type_expected_integer") else putInt(key, v, 50, 500)
                    }
                    "chunk_max_duration_sec" -> {
                        val v = integral(raw)
                        if (v == null) {
                            rejected += KeyRejection(key, "type_expected_integer")
                        } else if (v == 0L) {
                            values[key] = 0
                        } else {
                            putInt(key, v, 10, 600)
                        }
                    }
                    else -> putBool(key, raw) // remaining capture keys are all booleans
                }
            }

            // Cross-field guardrails, mirrored from validate_effective_config (clamp, never brick).
            val merged = fromValues(values, base)
            val fixed = values.toMutableMap()
            val accelCap = FIFO_MAX_EVENTS * merged.accelPeriodUs.toLong()
            if (merged.accelFifoLatencyUs > accelCap) {
                fixed["accel_fifo_latency_us"] = accelCap
                clamped += KeyRejection("accel_fifo_latency_us", "fifo_events_clamped_to_$FIFO_MAX_EVENTS")
            }
            val pressureCap = FIFO_MAX_EVENTS * merged.pressurePeriodUs.toLong()
            if (merged.pressureFifoLatencyUs > pressureCap) {
                fixed["pressure_fifo_latency_us"] = pressureCap
                clamped += KeyRejection("pressure_fifo_latency_us", "fifo_events_clamped_to_$FIFO_MAX_EVENTS")
            }
            if (merged.batteryCriticalPct >= merged.batteryLowPct) {
                val v = (merged.batteryLowPct - 1).coerceAtLeast(0)
                fixed["battery_critical_pct"] = v
                clamped += KeyRejection("battery_critical_pct", "below_battery_low_pct")
            }
            if (!merged.accelEnabled && !merged.stepCounterEnabled) {
                fixed["accel_enabled"] = true
                clamped += KeyRejection("accel_enabled", "at_least_one_imu_required")
            }
            return ParseResult(
                config = fromValues(fixed, base),
                ignoredKeys = ignored.sorted(),
                rejectedKeys = rejected.sortedBy { it.key },
                clampedKeys = clamped.sortedBy { it.key },
                schema = schema,
                presentKeys = present.sorted(),
            )
        }

        /** Parse a full GET envelope; `unchanged` envelopes carry no config object. */
        fun parseEnvelope(envelope: JSONObject, base: WatchConfig = DEFAULTS): ConfigEnvelope {
            val schema = envelope.optInt("config_schema", envelope.optInt("desired_schema", 1))
            val revision = envelope.optInt(
                "config_revision",
                envelope.optInt("desired_revision", 0),
            )
            val unsupported = buildList {
                val arr = envelope.optJSONArray("unsupported_keys") ?: return@buildList
                for (i in 0 until arr.length()) add(arr.optString(i))
            }
            val configObj = envelope.optJSONObject("config")
            return ConfigEnvelope(
                deviceId = envelope.optString("device_id").takeIf { it.isNotEmpty() },
                revision = revision,
                schema = schema,
                sha256 = envelope.optString("config_sha256").takeIf { it.isNotEmpty() },
                minAppVersionCode = if (envelope.has("min_app_version_code")) {
                    envelope.optInt("min_app_version_code")
                } else {
                    null
                },
                unchanged = envelope.optBoolean("unchanged", false) || configObj == null,
                unsupportedKeys = unsupported,
                parse = configObj?.let { parse(it, base, schema) },
            )
        }
    }
}

package com.potaeto.wear.transport

import android.content.Context
import android.content.pm.ApplicationInfo
import com.potaeto.wear.acquisition.Collector
import com.potaeto.wear.core.ClockHealth
import com.potaeto.wear.core.ClockResolution
import com.potaeto.wear.core.UrlValidation
import org.json.JSONObject

/** Non-secret watch preferences stored in app-private SharedPreferences. */
class Prefs(context: Context) {

    companion object {
        /**
         * 0 means MANUAL sync (no periodic work). Positive values are 1..180; WorkManager
         * itself enforces a 15 min minimum for periodic work. Every layer (prefs,
         * scheduler, server set_config) shares these bounds so they cannot disagree.
         */
        const val MIN_SYNC_INTERVAL_MINUTES = 0
        const val MAX_SYNC_INTERVAL_MINUTES = 180

        fun clampSyncInterval(minutes: Int): Int =
            minutes.coerceIn(MIN_SYNC_INTERVAL_MINUTES, MAX_SYNC_INTERVAL_MINUTES)
    }

    private val appContext = context.applicationContext
    private val prefs = appContext.getSharedPreferences("potaeto_wear_prefs", Context.MODE_PRIVATE)

    val isDebuggable: Boolean
        get() = (appContext.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) != 0

    var baseUrl: String?
        get() = prefs.getString("base_url", null)?.trim()?.ifEmpty { null }
        set(value) {
            if (value.isNullOrBlank()) {
                prefs.edit().remove("base_url").apply()
            } else {
                val normalized = UrlValidation.normalizeBaseUrl(value, allowHttp = isDebuggable)
                prefs.edit().putString("base_url", normalized).apply()
            }
        }

    var deviceId: String?
        get() = prefs.getString("device_id", null)
        set(value) = prefs.edit().putString("device_id", value).apply()

    var deviceName: String
        get() = prefs.getString("device_name", "wear-edge-01") ?: "wear-edge-01"
        set(value) = prefs.edit().putString("device_name", value.trim().ifEmpty { "wear-edge-01" }).apply()

    var profile: String
        get() = prefs.getString("capture_profile", Collector.PROFILE_ECO) ?: Collector.PROFILE_ECO
        set(value) = prefs.edit().putString("capture_profile", value).apply()

    /**
     * Persisted capture intent: true only while a capture the user (or server)
     * asked for is supposed to be running. The in-memory CollectionState
     * snapshot is always inactive after process death, so eco-alarm recovery
     * keys off this flag instead. Committed (not applied) so it survives an
     * immediate process kill after capture start/stop.
     */
    var captureWanted: Boolean
        get() = prefs.getBoolean("capture_wanted", false)
        set(value) = prefs.edit().putBoolean("capture_wanted", value).commit().let { }

    var heartRateEnabled: Boolean
        get() = prefs.getBoolean("hr_enabled", true)
        set(value) = prefs.edit().putBoolean("hr_enabled", value).apply()

    var experimentalPpgEnabled: Boolean
        get() = prefs.getBoolean("exp_ppg_enabled", true)
        set(value) = prefs.edit().putBoolean("exp_ppg_enabled", value).apply()

    var locationEnabled: Boolean
        get() = prefs.getBoolean("location_enabled", false)
        set(value) = prefs.edit().putBoolean("location_enabled", value).apply()

    var fifoBatchingEnabled: Boolean
        get() = prefs.getBoolean("fifo_batching_enabled", true)
        set(value) = prefs.edit().putBoolean("fifo_batching_enabled", value).apply()

    var ecoStoreAndForward: Boolean
        get() = prefs.getBoolean("eco_store_and_forward", true)
        set(value) = prefs.edit().putBoolean("eco_store_and_forward", value).apply()

    /** 0 = manual sync only; existing stored values are respected (only a missing key defaults to 0). */
    var syncIntervalMinutes: Int
        get() = clampSyncInterval(prefs.getInt("sync_interval_min", 0))
        set(value) = prefs.edit().putInt("sync_interval_min", clampSyncInterval(value)).apply()

    var ppgBurstIntervalMinutes: Int
        get() = prefs.getInt("ppg_burst_interval_min", 15).coerceIn(0, 120)
        set(value) = prefs.edit().putInt("ppg_burst_interval_min", value.coerceIn(0, 120)).apply()

    var lastSyncUtcMs: Long
        get() = prefs.getLong("last_sync_utc_ms", 0L)
        set(value) = prefs.edit().putLong("last_sync_utc_ms", value).apply()

    /** Human-readable outcome of the last upload attempt, e.g. "ok: 34 chunks". */
    var lastSyncResult: String
        get() = prefs.getString("last_sync_result", "") ?: ""
        set(value) = prefs.edit().putString("last_sync_result", value).apply()

    var lastSyncResultUtcMs: Long
        get() = prefs.getLong("last_sync_result_utc_ms", 0L)
        set(value) = prefs.edit().putLong("last_sync_result_utc_ms", value).apply()

    var lastCommandPollUtcMs: Long
        get() = prefs.getLong("last_cmd_poll_utc_ms", 0L)
        set(value) = prefs.edit().putLong("last_cmd_poll_utc_ms", value).apply()

    /** Interval the periodic sync work was last enqueued with (0 = not scheduled). */
    var scheduledSyncIntervalMinutes: Int
        get() = prefs.getInt("scheduled_sync_interval_min", 0)
        set(value) = prefs.edit().putInt("scheduled_sync_interval_min", value).apply()

    var nextSyncUtcMs: Long
        get() = prefs.getLong("next_sync_utc_ms", 0L)
        set(value) = prefs.edit().putLong("next_sync_utc_ms", value).apply()

    var hapticsMuted: Boolean
        get() = prefs.getBoolean("haptics_muted", false)
        set(value) = prefs.edit().putBoolean("haptics_muted", value).apply()

    /**
     * Button-sync Wi-Fi restore mode:
     * false (default) = auto-OFF immediately after sync (~2 s dismiss);
     * true = 5 s "Keep On / Off Now" prompt (defaults to OFF on timeout).
     */
    var syncWifiPromptMode: Boolean
        get() = prefs.getBoolean("sync_wifi_prompt_mode", false)
        set(value) = prefs.edit().putBoolean("sync_wifi_prompt_mode", value).apply()

    /**
     * Durable pending Wi-Fi restore across process death during the 5 s
     * prompt. Committed so a crash/kill cannot leave `clockwork_wifi_setting`
     * stuck ON after a session we powered on.
     */
    var wifiRestorePending: Boolean
        get() = prefs.getBoolean("wifi_restore_pending", false)
        private set(value) {
            prefs.edit().putBoolean("wifi_restore_pending", value).apply()
        }

    var wifiRestorePreviousSetting: String?
        get() = prefs.getString("wifi_restore_previous_setting", null)
        private set(value) {
            val edit = prefs.edit()
            if (value == null) edit.remove("wifi_restore_previous_setting")
            else edit.putString("wifi_restore_previous_setting", value)
            edit.apply()
        }

    fun persistWifiPendingRestore(previousSetting: String?) {
        val edit = prefs.edit().putBoolean("wifi_restore_pending", true)
        if (previousSetting == null) edit.remove("wifi_restore_previous_setting")
        else edit.putString("wifi_restore_previous_setting", previousSetting)
        edit.commit()
    }

    fun clearWifiPendingRestore() {
        prefs.edit()
            .remove("wifi_restore_pending")
            .remove("wifi_restore_previous_setting")
            .commit()
    }

    var activePollEnabled: Boolean
        get() = prefs.getBoolean("active_poll_enabled", false)
        set(value) = prefs.edit().putBoolean("active_poll_enabled", value).apply()

    var lastCommandSeq: Int
        get() = prefs.getInt("last_cmd_seq", 0)
        set(value) = prefs.edit().putInt("last_cmd_seq", value).apply()

    // --- Monotonic server-time anchor (survives Wear OS 2 RTC resets without companion app) ---

    var serverRefUtcMs: Long
        get() = prefs.getLong("server_ref_utc_ms", 0L)
        set(value) = prefs.edit().putLong("server_ref_utc_ms", value).apply()

    var serverRefElapsedMs: Long
        get() = prefs.getLong("server_ref_elapsed_ms", -1L)
        set(value) = prefs.edit().putLong("server_ref_elapsed_ms", value).apply()

    var serverRefBootCount: Int
        get() = prefs.getInt("server_ref_boot_count", -1)
        set(value) = prefs.edit().putInt("server_ref_boot_count", value).apply()

    fun recordServerTime(serverUtcMs: Long, elapsedMs: Long, bootCount: Int) {
        if (!ClockHealth.isServerTimePlausible(serverUtcMs) || elapsedMs < 0L) return
        prefs.edit()
            .putLong("server_ref_utc_ms", serverUtcMs)
            .putLong("server_ref_elapsed_ms", elapsedMs)
            .putInt("server_ref_boot_count", bootCount)
            .apply()
    }

    fun resolveClockNow(rawNowUtcMs: Long, elapsedMs: Long, bootCount: Int): ClockResolution =
        ClockHealth.resolve(
            rawNowUtcMs = rawNowUtcMs,
            nowElapsedMs = elapsedMs,
            bootCount = bootCount,
            refServerUtcMs = serverRefUtcMs,
            refServerElapsedMs = serverRefElapsedMs,
            refBootCount = serverRefBootCount,
        )

    // --- Materialised view of capture keys that postdate the legacy prefs ---

    var ppgBurstDurationSec: Int
        get() = prefs.getInt("ppg_burst_duration_sec", 20).coerceIn(5, 60)
        set(value) = prefs.edit().putInt("ppg_burst_duration_sec", value.coerceIn(5, 60)).apply()

    var ppgBurstEnabled: Boolean
        get() = prefs.getBoolean("ppg_burst_enabled", true)
        set(value) = prefs.edit().putBoolean("ppg_burst_enabled", value).apply()

    /** Desired standalone poll interval (0 = manual); scheduled* tracks what is enqueued. */
    var commandPollIntervalMinutes: Int
        get() = WatchConfig.clampRadioInterval(prefs.getInt("command_poll_interval_min", 0).toLong())
        set(value) = prefs.edit().putInt("command_poll_interval_min", WatchConfig.clampRadioInterval(value.toLong())).apply()

    // --- Generic backend config state (all writes commit: a lost ack must never lose the bundle) ---

    /** Highest desired revision fetched and persisted (the `since_revision` cursor). */
    var cfgRevision: Int
        get() = prefs.getInt("cfg_revision", 0)
        set(value) = prefs.edit().putInt("cfg_revision", value).commit().let { }

    var cfgSchema: Int
        get() = prefs.getInt("cfg_schema", 0)
        set(value) = prefs.edit().putInt("cfg_schema", value).commit().let { }

    var cfgAppliedJson: String?
        get() = prefs.getString("cfg_applied_json", null)
        set(value) = prefs.edit().putString("cfg_applied_json", value).commit().let { }

    var cfgPendingJson: String?
        get() = prefs.getString("cfg_pending_json", null)
        set(value) = prefs.edit().putString("cfg_pending_json", value).commit().let { }

    var cfgPendingRevision: Int
        get() = prefs.getInt("cfg_pending_revision", 0)
        set(value) = prefs.edit().putInt("cfg_pending_revision", value).commit().let { }

    var cfgDeviceId: String?
        get() = prefs.getString("cfg_device_id", null)
        set(value) = prefs.edit().putString("cfg_device_id", value).commit().let { }

    var cfgLastFetchUtcMs: Long
        get() = prefs.getLong("cfg_last_fetch_utc_ms", 0L)
        set(value) = prefs.edit().putLong("cfg_last_fetch_utc_ms", value).commit().let { }

    var cfgLastAckUtcMs: Long
        get() = prefs.getLong("cfg_last_ack_utc_ms", 0L)
        set(value) = prefs.edit().putLong("cfg_last_ack_utc_ms", value).commit().let { }

    var cfgPollFailures: Int
        get() = prefs.getInt("cfg_poll_failures", 0)
        set(value) = prefs.edit().putInt("cfg_poll_failures", value.coerceAtLeast(0)).commit().let { }

    var cfgLastResult: String
        get() = prefs.getString("cfg_last_result", "") ?: ""
        set(value) = prefs.edit().putString("cfg_last_result", value).commit().let { }

    /** Interval the periodic command-poll work was last enqueued with (0 = not scheduled). */
    var scheduledCommandPollIntervalMinutes: Int
        get() = prefs.getInt("scheduled_command_poll_interval_min", 0)
        set(value) = prefs.edit().putInt("scheduled_command_poll_interval_min", value).apply()

    /** Ack payload persisted before its POST; retried until the server confirms. */
    var cfgPendingAckJson: String
        get() = prefs.getString("cfg_pending_ack_json", "") ?: ""
        set(value) = prefs.edit().putString("cfg_pending_ack_json", value).commit().let { }

    /** JSON object of keys flipped locally in Settings since the last successful ack. */
    var cfgLocalOverrideJson: String
        get() = prefs.getString("cfg_local_override", "") ?: ""
        set(value) = prefs.edit().putString("cfg_local_override", value).commit().let { }

    fun localOverrideObject(): JSONObject =
        runCatching { JSONObject(cfgLocalOverrideJson.ifBlank { "{}" }) }.getOrDefault(JSONObject())

    fun putLocalOverride(key: String, value: Boolean) {
        cfgLocalOverrideJson = localOverrideObject().put(key, value).toString()
    }

    fun putLocalOverride(key: String, value: Int) {
        cfgLocalOverrideJson = localOverrideObject().put(key, value).toString()
    }

    fun putLocalOverride(key: String, value: String) {
        cfgLocalOverrideJson = localOverrideObject().put(key, value).toString()
    }

    /** Effective (applied) config bundle, or the defaults before the first server fetch. */
    fun appliedConfig(): WatchConfig {
        val stored = cfgAppliedJson?.takeIf { it.isNotBlank() } ?: return WatchConfig.DEFAULTS
        return runCatching {
            WatchConfig.parse(JSONObject(stored)).config
        }.getOrDefault(WatchConfig.DEFAULTS)
    }

    fun pendingConfig(): WatchConfig? {
        val stored = cfgPendingJson?.takeIf { it.isNotBlank() } ?: return null
        return runCatching { WatchConfig.parse(JSONObject(stored)).config }.getOrNull()
    }

    /**
     * Promotes cfg_pending to applied (called at capture start) and materialises
     * the legacy prefs keys. Returns the now-effective config.
     */
    fun consumePendingConfig(): WatchConfig {
        val pending = pendingConfig() ?: return appliedConfig()
        val edit = prefs.edit()
            .putString("cfg_applied_json", pending.canonicalJson())
            .remove("cfg_pending_json")
            .putInt("cfg_pending_revision", 0)
        edit.commit()
        pending.materialize(this, WatchConfig.ALL_KEYS.toSet())
        return pending
    }

    /** Single-commit persist of a fetched bundle, executed BEFORE its ack is POSTed. */
    fun persistConfigBundle(
        applied: WatchConfig,
        pending: WatchConfig?,
        pendingRevision: Int,
        revision: Int,
        schema: Int,
        deviceId: String?,
        lastResult: String,
        pendingAckJson: String,
        fetchUtcMs: Long,
    ) {
        val edit = prefs.edit()
            .putString("cfg_applied_json", applied.canonicalJson())
            .putInt("cfg_revision", revision)
            .putInt("cfg_schema", schema)
            .putInt("cfg_pending_revision", if (pending == null) 0 else pendingRevision)
            .putString("cfg_last_result", lastResult)
            .putString("cfg_pending_ack_json", pendingAckJson)
            .putLong("cfg_last_fetch_utc_ms", fetchUtcMs)
            .putInt("cfg_poll_failures", 0)
        if (pending == null) edit.remove("cfg_pending_json") else edit.putString("cfg_pending_json", pending.canonicalJson())
        if (!deviceId.isNullOrBlank()) edit.putString("cfg_device_id", deviceId)
        edit.commit()
    }

    fun recordConfigResult(result: String, success: Boolean) {
        val edit = prefs.edit().putString("cfg_last_result", result)
        if (success) edit.putInt("cfg_poll_failures", 0)
        else edit.putInt("cfg_poll_failures", cfgPollFailures + 1)
        edit.commit()
    }

    /** Wholesale config reset for a (re-)paired device: cursors and bundles must not leak across devices. */
    fun resetConfigState(deviceId: String? = null) {
        val edit = prefs.edit()
            .putInt("cfg_revision", 0)
            .putInt("cfg_schema", 0)
            .putInt("cfg_pending_revision", 0)
            .putInt("cfg_poll_failures", 0)
            .putString("cfg_last_result", "")
            .putString("cfg_pending_ack_json", "")
            .putString("cfg_local_override", "")
            .putLong("cfg_last_fetch_utc_ms", 0L)
            .putLong("cfg_last_ack_utc_ms", 0L)
            .remove("cfg_applied_json")
            .remove("cfg_pending_json")
        if (deviceId == null) edit.remove("cfg_device_id") else edit.putString("cfg_device_id", deviceId)
        edit.commit()
    }
}

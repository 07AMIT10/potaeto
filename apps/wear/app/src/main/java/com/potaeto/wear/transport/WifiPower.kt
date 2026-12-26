package com.potaeto.wear.transport

import android.content.Context
import android.net.wifi.WifiManager
import android.os.PowerManager
import android.provider.Settings
import android.util.Log

/** Policy governing whether a sync session restores Wi-Fi off when done. */
enum class WifiKeepPolicy {
    /** Restore `clockwork_wifi_setting` to its previous value ("off") only if we turned it on. */
    RESTORE_PREVIOUS,
    /** Leave Wi-Fi on when the session exits cleanly so the user prompt can decide. */
    KEEP_ON_IF_OPENED,
}

/** Pure exit decision produced by [WifiSessionPolicy.decideExitAction]. */
enum class WifiExitAction {
    NOOP_INNER,
    RESTORE_OFF,
    DEFER_RESTORE,
    LEAVE_AS_IS,
}

/**
 * Pure JVM-testable refcounting and power-restore policy for [WifiRequester].
 */
object WifiSessionPolicy {

    fun canAttemptPowerOn(
        isWifiEnabled: Boolean,
        airplaneOn: Boolean,
        powerSaveOn: Boolean,
    ): WifiPowerController.EnsureResult? = when {
        isWifiEnabled -> WifiPowerController.EnsureResult.READY
        airplaneOn -> WifiPowerController.EnsureResult.AIRPLANE
        powerSaveOn -> WifiPowerController.EnsureResult.POWER_SAVE
        else -> null
    }

    fun decideExitAction(
        depthAfterExit: Int,
        threw: Boolean,
        poweredByUs: Boolean,
        keepPolicy: WifiKeepPolicy,
    ): WifiExitAction {
        if (depthAfterExit > 0) return WifiExitAction.NOOP_INNER
        if (!poweredByUs) return WifiExitAction.LEAVE_AS_IS
        if (threw) return WifiExitAction.RESTORE_OFF
        return when (keepPolicy) {
            WifiKeepPolicy.RESTORE_PREVIOUS -> WifiExitAction.RESTORE_OFF
            WifiKeepPolicy.KEEP_ON_IF_OPENED -> WifiExitAction.DEFER_RESTORE
        }
    }

    fun decideDeferredAction(
        userChoseKeepOn: Boolean,
        timedOut: Boolean,
        poweredByUs: Boolean,
    ): Boolean = poweredByUs && (!userChoseKeepOn || timedOut)

    /** A coalesced interactive prompt upgrades an auto-restore session to keep-on. */
    fun upgradeKeepPolicy(
        current: WifiKeepPolicy,
        promptRequested: Boolean,
    ): WifiKeepPolicy = if (promptRequested) WifiKeepPolicy.KEEP_ON_IF_OPENED else current

    /** Previous Wear Wi-Fi setting to restore; missing/blank fails safe to OFF. */
    fun restoreSettingOrDefault(previousSetting: String?): String =
        previousSetting?.takeIf { it.isNotBlank() } ?: WifiPowerController.WEAR_SETTING_OFF

    /**
     * True when [currentSetting] causes WearWifiMediator to flip the radio
     * right back ON after `setWifiEnabled(false)`, causing a pointless flap.
     */
    fun shouldSkipRadioFallback(currentSetting: String?): Boolean =
        currentSetting == WifiPowerController.WEAR_SETTING_ON

    /**
     * True only when `Settings.System.putString` confirmed the Wear setting was
     * restored (when [canRestoreSetting] is true), or when Wi-Fi is actually
     * disabled after best-effort fallback without the permission.
     */
    fun isRestoreSuccess(
        putStringSucceeded: Boolean,
        currentSetting: String?,
        targetSetting: String,
        canRestoreSetting: Boolean,
        wifiEnabledAfterFallback: Boolean,
    ): Boolean = if (canRestoreSetting) {
        putStringSucceeded && currentSetting == targetSetting
    } else {
        !wifiEnabledAfterFallback
    }

    /**
     * True when we turned Wi-Fi on, restoring it back off failed/was blocked,
     * and the user did not explicitly choose to keep Wi-Fi on.
     */
    fun shouldOfferWifiSettings(
        poweredByUs: Boolean,
        restoreFailed: Boolean,
        userChoseKeepOn: Boolean = false,
    ): Boolean = poweredByUs && restoreFailed && !userChoseKeepOn

    /** Concise terminal label describing the final Wi-Fi restore outcome. */
    fun formatRestoreResult(poweredByUs: Boolean, restoreFailed: Boolean): String = when {
        !poweredByUs -> "Wi-Fi left on (was on)"
        restoreFailed -> "Tap to turn Wi-Fi off"
        else -> "Wi-Fi OFF ✓"
    }
}

/** Thread-safe refcounter for nested [WifiRequester.withSyncSession] calls. */
class WifiRefCounter {
    private var depth = 0

    @Synchronized
    fun acquire(): Int {
        depth += 1
        return depth
    }

    @Synchronized
    fun release(): Int {
        if (depth > 0) depth -= 1
        return depth
    }

    @Synchronized
    fun currentDepth(): Int = depth
}

/**
 * One-shot Wi-Fi power control for sync windows (API 28 / Wear OS 2.19).
 *
 * Why this exists: Wear's WearWifiMediator only honours network requests when
 * the user setting (`clockwork_wifi_setting`) is "on". With the toggle OFF,
 * `requestNetwork` never fires `onAvailable` - the radio stays dead and sync
 * silently fails. Since the app targets SDK 28, `WifiManager.setWifiEnabled`
 * is still honoured (deprecated/ignored from API 29 for targetSdk>=29 apps).
 *
 * Mediator caveat (researched): `setWifiEnabled(true)` flips the persisted
 * Wear setting to "on" (Automatic) and the mediator will NOT restore "off"
 * from `setWifiEnabled(false)` - it deliberately re-enables the radio when a
 * network is requested or the BT proxy is disconnected (BT off = always).
 * True off-after-sync therefore requires restoring the setting directly:
 * `Settings.System.putString("clockwork_wifi_setting", "off")`, which needs
 * WRITE_SECURE_SETTINGS granted via adb once (`pm grant`). Without the grant
 * every call fails closed and we fall back to requestNetwork-only behaviour
 * (user enables Automatic once; radio idles on with BT off - their choice).
 *
 * This controller only ever touches state it changed itself, and leaves the
 * radio exactly as found when the user had Wi-Fi on/Automatic already.
 */
class WifiPowerController(private val context: Context) {

    /** Outcome of a [ensureWifiOn] attempt. */
    enum class EnsureResult {
        /** Wi-Fi already usable (was on, or powered on by us). */
        READY,
        /** Airplane mode forbids Wi-Fi; caller should surface the settings path. */
        AIRPLANE,
        /** Battery saver forces the radio off above the request branch. */
        POWER_SAVE,
        /** Could not power on (no grant/API refusal/timeout). */
        UNAVAILABLE,
    }

    private val wm: WifiManager? =
        context.applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager
    private val pm: PowerManager? =
        context.applicationContext.getSystemService(Context.POWER_SERVICE) as? PowerManager

    /** True when this controller turned Wi-Fi on and should restore it. */
    @Volatile
    private var poweredByUs = false

    val wasPoweredByUs: Boolean
        get() = poweredByUs

    /** Exact pre-sync Wear Wi-Fi setting captured before we powered the radio on. */
    val previousSettingForRestore: String?
        get() = previousSetting

    @Volatile
    private var previousSetting: String? = null

    @Volatile
    private var _lastRestoreSucceeded: Boolean? = null

    /** Outcome of the most recent restore attempt, or null if none ran yet. */
    val lastRestoreSucceeded: Boolean?
        get() = _lastRestoreSucceeded

    fun isWifiEnabled(): Boolean = wm?.isWifiEnabled == true

    fun airplaneOn(): Boolean =
        Settings.Global.getInt(context.contentResolver, Settings.Global.AIRPLANE_MODE_ON, 0) == 1

    fun powerSaveOn(): Boolean = pm?.isPowerSaveMode == true

    /** Wear user setting: "on" (Automatic) / "off" / "off_airplane" / null. */
    fun wearWifiSetting(): String? =
        Settings.System.getString(context.contentResolver, CLOCKWORK_WIFI_SETTING)

    /** True when the WRITE_SECURE_SETTINGS grant (adb, one-time) is present. */
    fun canRestoreSetting(): Boolean =
        context.checkCallingOrSelfPermission(
            android.Manifest.permission.WRITE_SECURE_SETTINGS,
        ) == android.content.pm.PackageManager.PERMISSION_GRANTED

    /**
     * Makes Wi-Fi usable for a sync window. No-op success when already on.
     * Never throws; check the result to pick the honest failure UX.
     */
    fun ensureWifiOn(timeoutMs: Long = 10_000L): EnsureResult {
        val mgr = wm ?: return EnsureResult.UNAVAILABLE
        val preflight = WifiSessionPolicy.canAttemptPowerOn(
            isWifiEnabled = isWifiEnabled(),
            airplaneOn = airplaneOn(),
            powerSaveOn = powerSaveOn(),
        )
        if (preflight != null) return preflight

        previousSetting = wearWifiSetting()
        Log.i(TAG, "ensureWifiOn: prevSetting=$previousSetting canRestore=${canRestoreSetting()}")
        val requested = runCatching { mgr.setWifiEnabled(true) }
            .onFailure { Log.w(TAG, "setWifiEnabled(true) threw: ${it.javaClass.simpleName}: ${it.message}") }
            .getOrDefault(false)
        Log.i(TAG, "ensureWifiOn: setWifiEnabled(true)=$requested state=${mgr.wifiState}")
        if (!requested && !mgr.isWifiEnabled) return EnsureResult.UNAVAILABLE
        val deadline = System.currentTimeMillis() + timeoutMs
        while (System.currentTimeMillis() < deadline) {
            if (mgr.isWifiEnabled) {
                poweredByUs = true
                _lastRestoreSucceeded = null
                return EnsureResult.READY
            }
            Thread.sleep(250L)
        }
        return if (mgr.isWifiEnabled) {
            poweredByUs = true
            _lastRestoreSucceeded = null
            EnsureResult.READY
        } else {
            EnsureResult.UNAVAILABLE
        }
    }

    /**
     * Restores the pre-sync state IF this controller powered Wi-Fi on.
     * Returns `true` when nothing needed restoring or the Wear setting was
     * confirmed restored (or radio disabled without the settings grant);
     * returns `false` when Wear OS blocked restoring `clockwork_wifi_setting`.
     */
    fun restoreIfPoweredByUs(): Boolean {
        if (!poweredByUs) return true
        poweredByUs = false
        val prev = previousSetting
        previousSetting = null
        return restoreWearSetting(prev)
    }

    /** Restores a persisted pending restore in a fresh process (after death during prompt). */
    fun restorePersisted(previousSetting: String?): Boolean {
        poweredByUs = false
        this.previousSetting = null
        return restoreWearSetting(previousSetting)
    }

    private fun restoreWearSetting(prev: String?): Boolean {
        val restoreSetting = WifiSessionPolicy.restoreSettingOrDefault(prev)
        val canRestore = canRestoreSetting()
        var putOk = false
        if (canRestore) {
            putOk = runCatching {
                Settings.System.putString(
                    context.contentResolver,
                    CLOCKWORK_WIFI_SETTING,
                    restoreSetting,
                )
            }.onFailure {
                Log.w(TAG, "restore putString threw: ${it.javaClass.simpleName}: ${it.message}")
            }.getOrDefault(false)
        }
        val nowSetting = runCatching { wearWifiSetting() }.getOrNull()
        Log.i(TAG, "restore: canRestore=$canRestore putString($restoreSetting)=$putOk now=$nowSetting")

        if (canRestore && putOk && nowSetting == restoreSetting) {
            _lastRestoreSucceeded = true
            return true
        }

        if (WifiSessionPolicy.shouldSkipRadioFallback(nowSetting)) {
            Log.i(TAG, "restore: skipping setWifiEnabled(false) because $CLOCKWORK_WIFI_SETTING=$nowSetting")
        } else {
            Log.i(TAG, "restore: falling back to setWifiEnabled(false)")
            runCatching { wm?.setWifiEnabled(false) }
                .onFailure { Log.w(TAG, "setWifiEnabled(false) threw: ${it.javaClass.simpleName}: ${it.message}") }
        }

        val restored = WifiSessionPolicy.isRestoreSuccess(
            putStringSucceeded = putOk,
            currentSetting = nowSetting,
            targetSetting = restoreSetting,
            canRestoreSetting = canRestore,
            wifiEnabledAfterFallback = isWifiEnabled(),
        )
        _lastRestoreSucceeded = restored
        return restored
    }

    companion object {
        private const val TAG = "WifiPower"
        const val CLOCKWORK_WIFI_SETTING = "clockwork_wifi_setting"
        const val WEAR_SETTING_ON = "on"
        const val WEAR_SETTING_OFF = "off"
    }
}

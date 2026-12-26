package com.potaeto.wear.transport

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import com.potaeto.wear.core.ConnectionOpener
import com.potaeto.wear.core.UrlValidation
import java.net.HttpURLConnection
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

/**
 * Thrown when a sync window cannot obtain Wi-Fi. [reason] is stable machine
 * text persisted into the last-sync result so the watch UI can show exactly
 * why ("wifi_off", "wifi_airplane", "wifi_powersave", "wifi_unavailable").
 */
class WifiUnavailableException(val reason: String) : Exception(reason)

/**
 * Handle for an active refcounted Wi-Fi sync window. Nested callers share the
 * underlying [opener] without flapping the radio; [deferredRestore] allows the
 * shortcut UI to hold Wi-Fi open for a short confirmation prompt and then
 * restore it OFF on timeout or tap.
 */
class WifiSession internal constructor(
    val opener: ConnectionOpener,
    val wasPoweredByUs: Boolean,
    private val onDeferredRestore: () -> Unit,
    private val onKeepOn: () -> Unit,
) {
    fun deferredRestore() = onDeferredRestore()

    fun keepOn() = onKeepOn()
}

/**
 * Brings up Wi-Fi explicitly when uploading to a local LAN host while BT-tethered,
 * and shares a single refcounted [WifiSession] across nested operations so
 * chunk upload, audio upload, config pull, and command poll never flap Wi-Fi.
 */
object WifiRequester {

    private data class ActiveSessionState(
        val appContext: Context,
        val session: WifiSession,
        val cm: ConnectivityManager?,
        val callback: ConnectivityManager.NetworkCallback?,
        val power: WifiPowerController?,
        var keepPolicy: WifiKeepPolicy,
    )

    private val stateLock = Any()
    private val setupLock = Any()
    private val refCounter = WifiRefCounter()
    private var activeState: ActiveSessionState? = null
    private var deferredPower: WifiPowerController? = null

    @Volatile
    private var lastRestoreFailedFlag = false

    /** True when the most recent restore attempt could not turn Wi-Fi back off. */
    fun lastRestoreFailed(): Boolean = lastRestoreFailedFlag

    fun <T> withAppropriateNetwork(
        context: Context,
        baseUrl: String,
        block: (ConnectionOpener) -> T,
    ): T = withSyncSession(context, baseUrl, WifiKeepPolicy.RESTORE_PREVIOUS) { session ->
        block(session.opener)
    }

    fun <T> withSyncSession(
        context: Context,
        baseUrl: String,
        keepPolicy: WifiKeepPolicy = WifiKeepPolicy.RESTORE_PREVIOUS,
        block: (WifiSession) -> T,
    ): T {
        val appContext = context.applicationContext
        recoverPersistedRestore(appContext)
        val acquiredSession = acquireOrCreateSession(appContext, baseUrl, keepPolicy)
        var threw = false
        try {
            return block(acquiredSession)
        } catch (t: Throwable) {
            threw = true
            throw t
        } finally {
            releaseSession(threw)
        }
    }

    private fun acquireOrCreateSession(
        appContext: Context,
        baseUrl: String,
        keepPolicy: WifiKeepPolicy,
    ): WifiSession {
        synchronized(stateLock) {
            val existing = activeState
            if (existing != null) {
                existing.keepPolicy = WifiSessionPolicy.upgradeKeepPolicy(
                    current = existing.keepPolicy,
                    promptRequested = keepPolicy == WifiKeepPolicy.KEEP_ON_IF_OPENED,
                )
                refCounter.acquire()
                return existing.session
            }
        }

        synchronized(setupLock) {
            synchronized(stateLock) {
                val existing = activeState
                if (existing != null) {
                    existing.keepPolicy = WifiSessionPolicy.upgradeKeepPolicy(
                        current = existing.keepPolicy,
                        promptRequested = keepPolicy == WifiKeepPolicy.KEEP_ON_IF_OPENED,
                    )
                    refCounter.acquire()
                    return existing.session
                }
            }

            if (!UrlValidation.isPrivateLanHost(baseUrl)) {
                lastRestoreFailedFlag = false
                val session = WifiSession(
                    opener = ConnectionOpener { it.openConnection() as HttpURLConnection },
                    wasPoweredByUs = false,
                    onDeferredRestore = { restoreDeferred(appContext) },
                    onKeepOn = { cancelDeferredRestore(appContext) },
                )
                synchronized(stateLock) {
                    refCounter.acquire()
                    activeState = ActiveSessionState(
                        appContext = appContext,
                        session = session,
                        cm = null,
                        callback = null,
                        power = null,
                        keepPolicy = keepPolicy,
                    )
                }
                return session
            }

            lastRestoreFailedFlag = false
            val cm = appContext.getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
            val inheritedPower = synchronized(stateLock) {
                val pending = deferredPower
                deferredPower = null
                if (pending != null && pending.wasPoweredByUs && pending.isWifiEnabled()) {
                    pending
                } else {
                    if (pending != null) {
                        runCatching { Prefs(appContext).clearWifiPendingRestore() }
                    }
                    null
                }
            }
            val power = inheritedPower ?: WifiPowerController(appContext)

            val active = cm.activeNetwork
            val activeCaps = if (active != null) cm.getNetworkCapabilities(active) else null
            if (activeCaps?.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) == true) {
                val session = WifiSession(
                    opener = ConnectionOpener { active!!.openConnection(it) as HttpURLConnection },
                    wasPoweredByUs = power.wasPoweredByUs,
                    onDeferredRestore = { restoreDeferred(appContext) },
                    onKeepOn = { cancelDeferredRestore(appContext) },
                )
                synchronized(stateLock) {
                    refCounter.acquire()
                    activeState = ActiveSessionState(
                        appContext = appContext,
                        session = session,
                        cm = cm,
                        callback = null,
                        power = if (power.wasPoweredByUs) power else null,
                        keepPolicy = keepPolicy,
                    )
                }
                return session
            }

            val coldPower = !power.isWifiEnabled()
            if (coldPower) {
                when (power.ensureWifiOn()) {
                    WifiPowerController.EnsureResult.READY -> Unit
                    WifiPowerController.EnsureResult.AIRPLANE -> throw WifiUnavailableException("wifi_airplane")
                    WifiPowerController.EnsureResult.POWER_SAVE -> throw WifiUnavailableException("wifi_powersave")
                    WifiPowerController.EnsureResult.UNAVAILABLE -> throw WifiUnavailableException("wifi_off")
                }
            }

            val acquired = AtomicReference<Network?>(null)
            val latch = CountDownLatch(1)
            val callback = object : ConnectivityManager.NetworkCallback() {
                override fun onAvailable(network: Network) {
                    acquired.compareAndSet(null, network)
                    latch.countDown()
                }

                override fun onUnavailable() {
                    latch.countDown()
                }
            }

            val request = NetworkRequest.Builder()
                .addTransportType(NetworkCapabilities.TRANSPORT_WIFI)
                .build()

            var registered = false
            try {
                cm.requestNetwork(request, callback)
                registered = true
                val waitSec = if (coldPower) COLD_LATCH_SECONDS else WARM_LATCH_SECONDS
                latch.await(waitSec, TimeUnit.SECONDS)
                val wifiNet = acquired.get()
                if (wifiNet == null) {
                    throw WifiUnavailableException("wifi_unavailable")
                }
                val session = WifiSession(
                    opener = ConnectionOpener { wifiNet.openConnection(it) as HttpURLConnection },
                    wasPoweredByUs = power.wasPoweredByUs,
                    onDeferredRestore = { restoreDeferred(appContext) },
                    onKeepOn = { cancelDeferredRestore(appContext) },
                )
                synchronized(stateLock) {
                    refCounter.acquire()
                    activeState = ActiveSessionState(
                        appContext = appContext,
                        session = session,
                        cm = cm,
                        callback = callback,
                        power = power,
                        keepPolicy = keepPolicy,
                    )
                }
                return session
            } catch (t: Throwable) {
                if (registered) {
                    runCatching { cm.unregisterNetworkCallback(callback) }
                }
                val restored = power.restoreIfPoweredByUs()
                lastRestoreFailedFlag = !restored
                throw t
            }
        }
    }

    private fun releaseSession(threw: Boolean) {
        var exitedState: ActiveSessionState? = null
        var action = WifiExitAction.NOOP_INNER
        synchronized(stateLock) {
            val depthAfter = refCounter.release()
            val current = activeState
            if (depthAfter == 0 && current != null) {
                exitedState = current
                activeState = null
                action = WifiSessionPolicy.decideExitAction(
                    depthAfterExit = depthAfter,
                    threw = threw,
                    poweredByUs = current.power?.wasPoweredByUs == true,
                    keepPolicy = current.keepPolicy,
                )
                if (action == WifiExitAction.DEFER_RESTORE) {
                    deferredPower = current.power
                    runCatching {
                        Prefs(current.appContext).persistWifiPendingRestore(
                            current.power?.previousSettingForRestore,
                        )
                    }
                }
            }
        }

        val state = exitedState ?: return
        if (state.callback != null && state.cm != null) {
            runCatching { state.cm.unregisterNetworkCallback(state.callback) }
        }
        if (action == WifiExitAction.RESTORE_OFF) {
            val restored = state.power?.restoreIfPoweredByUs() ?: true
            lastRestoreFailedFlag = !restored
            runCatching { Prefs(state.appContext).clearWifiPendingRestore() }
        }
    }

    /**
     * Upgrades a currently active session to keep Wi-Fi open at exit when a
     * prompt-mode interactive sync coalesces onto a background upload.
     */
    fun upgradeActiveSessionToKeepOpen(): Boolean = synchronized(stateLock) {
        val current = activeState ?: return false
        current.keepPolicy = WifiSessionPolicy.upgradeKeepPolicy(
            current = current.keepPolicy,
            promptRequested = true,
        )
        true
    }

    /**
     * Downgrades a currently active session back to [WifiKeepPolicy.RESTORE_PREVIOUS]
     * (used when a prompt-mode activity is dismissed before sync finishes so Wi-Fi
     * is never stranded ON with no UI to run the countdown).
     */
    fun downgradeActiveSessionToRestore(): Boolean = synchronized(stateLock) {
        val current = activeState ?: return false
        current.keepPolicy = WifiKeepPolicy.RESTORE_PREVIOUS
        true
    }

    /**
     * Restores a persisted pending restore after a process death during the
     * 5 s prompt (or drops it if already restored). Never touches an in-flight
     * session or an in-memory deferred controller.
     */
    fun recoverPersistedRestore(context: Context): Boolean {
        val appContext = context.applicationContext
        val prefs = runCatching { Prefs(appContext) }.getOrNull() ?: return true
        val shouldRestore = synchronized(stateLock) {
            if (activeState != null || deferredPower != null || refCounter.currentDepth() > 0) {
                return true
            }
            prefs.wifiRestorePending
        }
        if (!shouldRestore) return true
        val previous = prefs.wifiRestorePreviousSetting
        runCatching { prefs.clearWifiPendingRestore() }
        val restored = runCatching { WifiPowerController(appContext).restorePersisted(previous) }
            .getOrDefault(false)
        lastRestoreFailedFlag = !restored
        return restored
    }

    /** Restores Wi-Fi OFF if a prior `KEEP_ON_IF_OPENED` session turned it on. */
    fun restoreDeferred(): Boolean = restoreDeferred(null)

    /**
     * Restores Wi-Fi OFF, clearing both in-memory deferred state and the
     * persisted pending-restore marker when [context] is provided.
     * Returns `true` if restored or nothing was deferred, `false` if blocked.
     */
    fun restoreDeferred(context: Context?): Boolean {
        val appContext = context?.applicationContext
        val power = synchronized(stateLock) {
            if (refCounter.currentDepth() > 0) return true
            val p = deferredPower
            deferredPower = null
            p
        }
        return if (power != null) {
            val restored = power.restoreIfPoweredByUs()
            lastRestoreFailedFlag = !restored
            if (appContext != null) {
                runCatching { Prefs(appContext).clearWifiPendingRestore() }
            }
            restored
        } else if (appContext != null) {
            recoverPersistedRestore(appContext)
        } else {
            true
        }
    }

    /** Cancels any pending deferred restore because the user explicitly chose Keep On. */
    fun cancelDeferredRestore() = cancelDeferredRestore(null)

    fun cancelDeferredRestore(context: Context?) {
        synchronized(stateLock) {
            deferredPower = null
            lastRestoreFailedFlag = false
        }
        if (context != null) {
            runCatching { Prefs(context.applicationContext).clearWifiPendingRestore() }
        }
    }

    fun hasDeferredRestore(): Boolean = synchronized(stateLock) {
        deferredPower?.wasPoweredByUs == true
    }

    fun hasDeferredRestore(context: Context): Boolean =
        hasDeferredRestore() ||
            runCatching { Prefs(context.applicationContext).wifiRestorePending }.getOrDefault(false)

    private const val WARM_LATCH_SECONDS = 12L
    private const val COLD_LATCH_SECONDS = 45L
}

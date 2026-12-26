package com.potaeto.wear

import com.potaeto.wear.core.ConnectionOpener
import com.potaeto.wear.transport.WifiExitAction
import com.potaeto.wear.transport.WifiKeepPolicy
import com.potaeto.wear.transport.WifiPowerController
import com.potaeto.wear.transport.WifiRefCounter
import com.potaeto.wear.transport.WifiRequester
import com.potaeto.wear.transport.WifiSession
import com.potaeto.wear.transport.WifiSessionPolicy
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

class WifiSessionTest {

    private fun unusedOpener(): ConnectionOpener = object : ConnectionOpener {
        override fun open(url: URL): HttpURLConnection = throw UnsupportedOperationException("unused")
    }

    // --- refcount / nested session lifetime ---

    @Test
    fun `nested acquire and release only reaches zero at the outermost exit`() {
        val counter = WifiRefCounter()
        assertEquals(0, counter.currentDepth())

        assertEquals(1, counter.acquire())
        assertEquals(2, counter.acquire())
        assertEquals(3, counter.acquire())
        assertEquals(3, counter.currentDepth())

        assertEquals(2, counter.release())
        assertEquals(1, counter.release())
        assertEquals(0, counter.release())
        assertEquals(0, counter.release()) // never goes negative
        assertEquals(0, counter.currentDepth())
    }

    @Test
    fun `refcounter is thread safe for concurrent nested sessions`() {
        val counter = WifiRefCounter()
        val threads = 8
        val iterations = 250
        val pool = Executors.newFixedThreadPool(threads)
        val start = CountDownLatch(1)
        val done = CountDownLatch(threads)
        repeat(threads) {
            pool.execute {
                start.await()
                repeat(iterations) {
                    counter.acquire()
                    counter.release()
                }
                done.countDown()
            }
        }
        start.countDown()
        assertTrue("workers did not finish", done.await(10, TimeUnit.SECONDS))
        pool.shutdownNow()
        assertEquals(0, counter.currentDepth())
    }

    @Test
    fun `nested session exit is noop and only outermost exit decides restore`() {
        val counter = WifiRefCounter()
        assertEquals(1, counter.acquire())
        val innerDepth = counter.acquire()
        assertEquals(
            WifiExitAction.NOOP_INNER,
            WifiSessionPolicy.decideExitAction(
                depthAfterExit = innerDepth,
                threw = false,
                poweredByUs = true,
                keepPolicy = WifiKeepPolicy.RESTORE_PREVIOUS,
            ),
        )
        // Even an inner failure must not flap Wi-Fi while an outer session is active.
        assertEquals(
            WifiExitAction.NOOP_INNER,
            WifiSessionPolicy.decideExitAction(
                depthAfterExit = 2,
                threw = true,
                poweredByUs = true,
                keepPolicy = WifiKeepPolicy.KEEP_ON_IF_OPENED,
            ),
        )
        val innerReleasedDepth = counter.release()
        assertEquals(1, innerReleasedDepth)
        assertEquals(
            WifiExitAction.NOOP_INNER,
            WifiSessionPolicy.decideExitAction(
                depthAfterExit = innerReleasedDepth,
                threw = false,
                poweredByUs = true,
                keepPolicy = WifiKeepPolicy.RESTORE_PREVIOUS,
            ),
        )
        val outerDepth = counter.release()
        assertEquals(0, outerDepth)
        assertEquals(
            WifiExitAction.RESTORE_OFF,
            WifiSessionPolicy.decideExitAction(
                depthAfterExit = outerDepth,
                threw = false,
                poweredByUs = true,
                keepPolicy = WifiKeepPolicy.RESTORE_PREVIOUS,
            ),
        )
    }

    // --- restore policies ---

    @Test
    fun `restore previous policy turns wifi off only when we powered it on`() {
        assertEquals(
            WifiExitAction.RESTORE_OFF,
            WifiSessionPolicy.decideExitAction(
                depthAfterExit = 0,
                threw = false,
                poweredByUs = true,
                keepPolicy = WifiKeepPolicy.RESTORE_PREVIOUS,
            ),
        )
        assertEquals(
            WifiExitAction.LEAVE_AS_IS,
            WifiSessionPolicy.decideExitAction(
                depthAfterExit = 0,
                threw = false,
                poweredByUs = false,
                keepPolicy = WifiKeepPolicy.RESTORE_PREVIOUS,
            ),
        )
    }

    @Test
    fun `already on wifi is never disabled even on error or prompt policy`() {
        for (policy in WifiKeepPolicy.values()) {
            for (threw in listOf(false, true)) {
                assertEquals(
                    WifiExitAction.LEAVE_AS_IS,
                    WifiSessionPolicy.decideExitAction(
                        depthAfterExit = 0,
                        threw = threw,
                        poweredByUs = false,
                        keepPolicy = policy,
                    ),
                )
            }
        }
    }

    @Test
    fun `keep on if opened defers restore on clean exit but restores on thrown error`() {
        assertEquals(
            WifiExitAction.DEFER_RESTORE,
            WifiSessionPolicy.decideExitAction(
                depthAfterExit = 0,
                threw = false,
                poweredByUs = true,
                keepPolicy = WifiKeepPolicy.KEEP_ON_IF_OPENED,
            ),
        )
        assertEquals(
            WifiExitAction.RESTORE_OFF,
            WifiSessionPolicy.decideExitAction(
                depthAfterExit = 0,
                threw = true,
                poweredByUs = true,
                keepPolicy = WifiKeepPolicy.KEEP_ON_IF_OPENED,
            ),
        )
    }

    @Test
    fun `deferred prompt action fails safe to off on timeout`() {
        // Timeout with no explicit keep => restore OFF if we powered it on.
        assertTrue(
            WifiSessionPolicy.decideDeferredAction(
                userChoseKeepOn = false,
                timedOut = true,
                poweredByUs = true,
            ),
        )
        // Explicit Keep On => leave Wi-Fi alone.
        assertFalse(
            WifiSessionPolicy.decideDeferredAction(
                userChoseKeepOn = true,
                timedOut = false,
                poweredByUs = true,
            ),
        )
        // Explicit Off Now => restore OFF.
        assertTrue(
            WifiSessionPolicy.decideDeferredAction(
                userChoseKeepOn = false,
                timedOut = false,
                poweredByUs = true,
            ),
        )
        // Never restore if Wi-Fi was already ON before the session.
        assertFalse(
            WifiSessionPolicy.decideDeferredAction(
                userChoseKeepOn = false,
                timedOut = true,
                poweredByUs = false,
            ),
        )
    }

    // --- fast-fail preflight ---

    @Test
    fun `already enabled wifi is ready even in airplane mode or power saver`() {
        assertEquals(
            WifiPowerController.EnsureResult.READY,
            WifiSessionPolicy.canAttemptPowerOn(
                isWifiEnabled = true,
                airplaneOn = true,
                powerSaveOn = true,
            ),
        )
    }

    @Test
    fun `airplane and battery saver fail fast without touching wifi state`() {
        assertEquals(
            WifiPowerController.EnsureResult.AIRPLANE,
            WifiSessionPolicy.canAttemptPowerOn(
                isWifiEnabled = false,
                airplaneOn = true,
                powerSaveOn = true,
            ),
        )
        assertEquals(
            WifiPowerController.EnsureResult.POWER_SAVE,
            WifiSessionPolicy.canAttemptPowerOn(
                isWifiEnabled = false,
                airplaneOn = false,
                powerSaveOn = true,
            ),
        )
        // null means "go ahead and power on" (with the settings grant).
        assertNull(
            WifiSessionPolicy.canAttemptPowerOn(
                isWifiEnabled = false,
                airplaneOn = false,
                powerSaveOn = false,
            ),
        )
    }

    // --- session handle + requester deferred state ---

    @Test
    fun `session handle exposes powered-by-us flag and delegates deferred callbacks`() {
        var deferredCalls = 0
        var keepCalls = 0
        val session = WifiSession(
            opener = unusedOpener(),
            wasPoweredByUs = true,
            onDeferredRestore = { deferredCalls += 1 },
            onKeepOn = { keepCalls += 1 },
        )
        assertTrue(session.wasPoweredByUs)
        session.deferredRestore()
        session.keepOn()
        assertEquals(1, deferredCalls)
        assertEquals(1, keepCalls)
    }

    @Test
    fun `requester deferred restore flags start empty and tolerate repeated calls`() {
        assertFalse(WifiRequester.hasDeferredRestore())
        assertFalse(WifiRequester.lastRestoreFailed())
        assertTrue(WifiRequester.restoreDeferred())
        assertTrue(WifiRequester.restoreDeferred())
        WifiRequester.cancelDeferredRestore()
        assertFalse(WifiRequester.hasDeferredRestore())
        assertFalse(WifiRequester.lastRestoreFailed())
    }

    // --- prompt-mode persistence + coalesced press helpers ---

    @Test
    fun `coalesced interactive prompt upgrades an auto restore policy`() {
        assertEquals(
            WifiKeepPolicy.KEEP_ON_IF_OPENED,
            WifiSessionPolicy.upgradeKeepPolicy(
                current = WifiKeepPolicy.RESTORE_PREVIOUS,
                promptRequested = true,
            ),
        )
        assertEquals(
            WifiKeepPolicy.RESTORE_PREVIOUS,
            WifiSessionPolicy.upgradeKeepPolicy(
                current = WifiKeepPolicy.RESTORE_PREVIOUS,
                promptRequested = false,
            ),
        )
        assertEquals(
            WifiKeepPolicy.KEEP_ON_IF_OPENED,
            WifiSessionPolicy.upgradeKeepPolicy(
                current = WifiKeepPolicy.KEEP_ON_IF_OPENED,
                promptRequested = false,
            ),
        )
    }

    @Test
    fun `persisted restore fails safe to off when previous setting is missing`() {
        assertEquals("off", WifiSessionPolicy.restoreSettingOrDefault(null))
        assertEquals("off", WifiSessionPolicy.restoreSettingOrDefault(""))
        assertEquals("off", WifiSessionPolicy.restoreSettingOrDefault("   "))
        assertEquals("off", WifiSessionPolicy.restoreSettingOrDefault("off"))
        assertEquals("on", WifiSessionPolicy.restoreSettingOrDefault("on"))
    }

    // --- honest restore status + Wi-Fi Settings fallback UX ---

    @Test
    fun `shouldOfferWifiSettings only triggers when we powered wifi on and restore failed`() {
        // Already-on Wi-Fi: never offer Wi-Fi settings to turn it off.
        assertFalse(WifiSessionPolicy.shouldOfferWifiSettings(poweredByUs = false, restoreFailed = false))
        assertFalse(WifiSessionPolicy.shouldOfferWifiSettings(poweredByUs = false, restoreFailed = true))

        // Restore succeeded after we turned Wi-Fi on: no settings button needed.
        assertFalse(WifiSessionPolicy.shouldOfferWifiSettings(poweredByUs = true, restoreFailed = false))

        // Restore failed/blocked after we turned Wi-Fi on: offer 1-tap Wi-Fi settings.
        assertTrue(WifiSessionPolicy.shouldOfferWifiSettings(poweredByUs = true, restoreFailed = true))

        // Prompt mode: Off Now (or timeout) with failed restore offers Wi-Fi settings.
        assertTrue(
            WifiSessionPolicy.shouldOfferWifiSettings(
                poweredByUs = true,
                restoreFailed = true,
                userChoseKeepOn = false,
            ),
        )

        // Prompt mode: Keep On never offers "turn Wi-Fi off" settings prompt.
        assertFalse(
            WifiSessionPolicy.shouldOfferWifiSettings(
                poweredByUs = true,
                restoreFailed = false,
                userChoseKeepOn = true,
            ),
        )
        assertFalse(
            WifiSessionPolicy.shouldOfferWifiSettings(
                poweredByUs = true,
                restoreFailed = true,
                userChoseKeepOn = true,
            ),
        )
    }

    @Test
    fun `isRestoreSuccess requires confirmed putString when WRITE_SECURE_SETTINGS is granted`() {
        // Confirmed putString("off") -> clockwork_wifi_setting == "off": success.
        assertTrue(
            WifiSessionPolicy.isRestoreSuccess(
                putStringSucceeded = true,
                currentSetting = "off",
                targetSetting = "off",
                canRestoreSetting = true,
                wifiEnabledAfterFallback = false,
            ),
        )
        // putString threw / returned false on Wear OS 2.19: never falsely report success.
        assertFalse(
            WifiSessionPolicy.isRestoreSuccess(
                putStringSucceeded = false,
                currentSetting = "on",
                targetSetting = "off",
                canRestoreSetting = true,
                wifiEnabledAfterFallback = false,
            ),
        )
        // putString returned true but setting stayed "on": still failed.
        assertFalse(
            WifiSessionPolicy.isRestoreSuccess(
                putStringSucceeded = true,
                currentSetting = "on",
                targetSetting = "off",
                canRestoreSetting = true,
                wifiEnabledAfterFallback = false,
            ),
        )
        // Without WRITE_SECURE_SETTINGS, success depends on whether radio is disabled.
        assertTrue(
            WifiSessionPolicy.isRestoreSuccess(
                putStringSucceeded = false,
                currentSetting = "off",
                targetSetting = "off",
                canRestoreSetting = false,
                wifiEnabledAfterFallback = false,
            ),
        )
        assertFalse(
            WifiSessionPolicy.isRestoreSuccess(
                putStringSucceeded = false,
                currentSetting = "on",
                targetSetting = "off",
                canRestoreSetting = false,
                wifiEnabledAfterFallback = true,
            ),
        )
    }

    @Test
    fun `shouldSkipRadioFallback avoids 1_4s flap when wear setting is already promoted to on`() {
        assertTrue(WifiSessionPolicy.shouldSkipRadioFallback("on"))
        assertFalse(WifiSessionPolicy.shouldSkipRadioFallback("off"))
        assertFalse(WifiSessionPolicy.shouldSkipRadioFallback("off_airplane"))
        assertFalse(WifiSessionPolicy.shouldSkipRadioFallback(null))
    }

    @Test
    fun `formatRestoreResult reports honest status for all outcomes`() {
        assertEquals("Wi-Fi left on (was on)", WifiSessionPolicy.formatRestoreResult(poweredByUs = false, restoreFailed = false))
        assertEquals("Wi-Fi OFF ✓", WifiSessionPolicy.formatRestoreResult(poweredByUs = true, restoreFailed = false))
        assertEquals("Tap to turn Wi-Fi off", WifiSessionPolicy.formatRestoreResult(poweredByUs = true, restoreFailed = true))
    }
}

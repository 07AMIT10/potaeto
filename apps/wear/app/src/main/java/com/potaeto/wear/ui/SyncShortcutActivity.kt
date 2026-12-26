package com.potaeto.wear.ui

import android.content.Intent
import android.graphics.Color
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.Button
import android.widget.LinearLayout
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.wear.widget.BoxInsetLayout
import com.potaeto.wear.actuators.HapticController
import com.potaeto.wear.transport.Prefs
import com.potaeto.wear.transport.SyncProgress
import com.potaeto.wear.transport.SyncStage
import com.potaeto.wear.transport.Uploader
import com.potaeto.wear.transport.WifiRequester
import com.potaeto.wear.transport.WifiSessionPolicy

/**
 * 1-click hardware-button sync target ("Potaeto Sync").
 *
 * Opens a single refcounted Wi-Fi session for chunks, voice notes, config pull,
 * and command poll. Respects [Prefs.syncWifiPromptMode]:
 * - false (default): auto-restores Wi-Fi OFF (only if we turned it on) and
 *   dismisses in ~2 s.
 * - true: shows a 5 s countdown with [Off Now] and [Keep On] buttons, failing
 *   safe to OFF on timeout.
 * Never disables Wi-Fi if it was already ON beforehand (e.g. ADB debugging).
 */
class SyncShortcutActivity : AppCompatActivity() {

    companion object {
        private const val AUTO_CLOSE_OK_MS = 2_000L
        private const val AUTO_CLOSE_ERR_MS = 4_000L
        private const val AUTO_CLOSE_WIFI_SETTINGS_MS = 10_000L
        private const val PROMPT_SECONDS = 5
    }

    private lateinit var prefs: Prefs
    private lateinit var titleView: TextView
    private lateinit var detailView: TextView
    private lateinit var promptRow: LinearLayout
    private lateinit var offNowBtn: Button
    private lateinit var keepOnBtn: Button
    private lateinit var wifiSettingsRow: LinearLayout
    private lateinit var wifiSettingsBtn: Button
    private lateinit var closeBtn: Button

    private val mainHandler = Handler(Looper.getMainLooper())
    private var promptCountdownSec = PROMPT_SECONDS
    private var promptSummaryText = ""
    private var promptActive = false
    private var userChoseKeepOn = false
    private var wifiPoweredByUs = false
    private var terminalProgressHandled = false

    private val listener: (SyncProgress) -> Unit = { progress ->
        runOnUiThread {
            if (!isFinishing && !isDestroyed) {
                renderProgress(progress)
            }
        }
    }

    private val countdownTick = object : Runnable {
        override fun run() {
            if (!promptActive || isFinishing || isDestroyed) return
            if (promptCountdownSec <= 0) {
                applyDeferredAction(keepOn = false, timedOut = true)
                return
            }
            detailView.text = if (promptSummaryText.isNotBlank()) {
                "$promptSummaryText\nWi-Fi off in ${promptCountdownSec}s"
            } else {
                "Wi-Fi off in ${promptCountdownSec}s"
            }
            promptCountdownSec -= 1
            mainHandler.postDelayed(this, 1_000L)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        prefs = Prefs(this)
        buildUi()
        startOrAttachSync()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        // Double-press while already syncing coalesces onto the live listener;
        // once a terminal screen (DONE/ERROR) is showing, allow a fresh run/attach.
        if (terminalProgressHandled || (!Uploader.isSyncInFlight() && !promptActive)) {
            startOrAttachSync()
        }
    }

    private fun buildUi() {
        val root = BoxInsetLayout(this).apply {
            setBackgroundColor(Color.BLACK)
            setOnClickListener {
                if (!Uploader.isSyncInFlight() && !promptActive) {
                    finish()
                }
            }
        }
        val col = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setPadding(12, 16, 12, 16)
            layoutParams = BoxInsetLayout.LayoutParams(
                BoxInsetLayout.LayoutParams.MATCH_PARENT,
                BoxInsetLayout.LayoutParams.MATCH_PARENT,
            ).apply { boxedEdges = BoxInsetLayout.LayoutParams.BOX_ALL }
        }

        titleView = TextView(this).apply {
            text = "Wi-Fi ON…"
            setTextColor(Color.parseColor("#ED751A"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            gravity = Gravity.CENTER
            setPadding(4, 4, 4, 8)
        }
        col.addView(titleView)

        detailView = TextView(this).apply {
            text = "Preparing sync…"
            setTextColor(Color.WHITE)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            gravity = Gravity.CENTER
            setPadding(4, 2, 4, 10)
        }
        col.addView(detailView)

        promptRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER
            visibility = View.GONE
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            )
        }

        offNowBtn = Button(this).apply {
            text = "Off Now"
            isAllCaps = false
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            setTextColor(Color.WHITE)
            setBackgroundColor(Color.parseColor("#B91C1C"))
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginEnd = 4
            }
            setOnClickListener { applyDeferredAction(keepOn = false, timedOut = false) }
        }
        promptRow.addView(offNowBtn)

        keepOnBtn = Button(this).apply {
            text = "Keep On"
            isAllCaps = false
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            setTextColor(Color.WHITE)
            setBackgroundColor(Color.parseColor("#1D4ED8"))
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginStart = 4
            }
            setOnClickListener { applyDeferredAction(keepOn = true, timedOut = false) }
        }
        promptRow.addView(keepOnBtn)

        col.addView(promptRow)

        wifiSettingsRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER
            visibility = View.GONE
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            )
        }

        wifiSettingsBtn = Button(this).apply {
            text = "Wi-Fi Settings"
            isAllCaps = false
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            setTextColor(Color.WHITE)
            setBackgroundColor(Color.parseColor("#ED751A"))
            setPadding(8, 6, 8, 6)
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1.4f).apply {
                marginEnd = 4
            }
            setOnClickListener { openWifiSettings() }
        }
        wifiSettingsRow.addView(wifiSettingsBtn)

        closeBtn = Button(this).apply {
            text = "Close"
            isAllCaps = false
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            setTextColor(Color.WHITE)
            setBackgroundColor(Color.parseColor("#374151"))
            setPadding(8, 6, 8, 6)
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginStart = 4
            }
            setOnClickListener { finish() }
        }
        wifiSettingsRow.addView(closeBtn)

        col.addView(wifiSettingsRow)
        root.addView(col)
        setContentView(root)
    }

    private fun startOrAttachSync() {
        promptActive = false
        promptSummaryText = ""
        userChoseKeepOn = false
        terminalProgressHandled = false
        promptRow.visibility = View.GONE
        wifiSettingsRow.visibility = View.GONE
        wifiSettingsBtn.visibility = View.VISIBLE
        mainHandler.removeCallbacksAndMessages(null)
        HapticController.trigger(this, "ack_short", bypassCooldown = true)
        Uploader.addSyncListener(listener)
        Uploader.enqueueInteractive(
            context = applicationContext,
            keepWifiSessionOpen = prefs.syncWifiPromptMode,
        )
    }

    private fun renderProgress(p: SyncProgress) {
        when (p.stage) {
            SyncStage.WIFI_ON -> {
                titleView.setTextColor(Color.parseColor("#ED751A"))
                titleView.text = "Wi-Fi ON…"
                detailView.text = "${p.chunksTotal} chunks · ${p.notesTotal} notes"
            }
            SyncStage.SYNCING -> {
                titleView.setTextColor(Color.parseColor("#ED751A"))
                titleView.text = "Syncing…"
                detailView.text = "${p.chunksDone}/${p.chunksTotal} chunks · ${p.notesDone}/${p.notesTotal} notes"
            }
            SyncStage.DONE -> {
                if (terminalProgressHandled) return
                terminalProgressHandled = true
                val sum = p.summary
                wifiPoweredByUs = p.wifiWasPoweredByUs
                val restoreFailed = p.wifiRestoreFailed
                val promptMode = prefs.syncWifiPromptMode
                HapticController.trigger(this, "marker_added", bypassCooldown = true)

                val countsText = buildString {
                    if (sum != null) {
                        append("${sum.uploadedChunks} chunks · ${sum.uploadedNotes} notes")
                        if (sum.failedNotes > 0 || sum.remainingNotes > 0) {
                            append("\n${sum.remainingNotes} note retry")
                        }
                        if (sum.failedChunks > 0 || sum.remainingChunks > 0) {
                            append("\n${sum.remainingChunks} chunk retry")
                        }
                    }
                }

                if (wifiPoweredByUs && promptMode && WifiRequester.hasDeferredRestore(this)) {
                    titleView.setTextColor(Color.parseColor("#22C55E"))
                    titleView.text = "Done ✓"
                    promptActive = true
                    promptSummaryText = countsText
                    promptCountdownSec = PROMPT_SECONDS
                    detailView.text = countsText
                    promptRow.visibility = View.VISIBLE
                    mainHandler.post(countdownTick)
                } else if (WifiSessionPolicy.shouldOfferWifiSettings(wifiPoweredByUs, restoreFailed)) {
                    showWifiSettingsPrompt(
                        title = "Synced · Wi-Fi ON",
                        titleColor = Color.parseColor("#F59E0B"),
                        detail = buildString {
                            if (countsText.isNotEmpty()) {
                                append(countsText)
                                append("\n")
                            }
                            append(WifiSessionPolicy.formatRestoreResult(wifiPoweredByUs, restoreFailed))
                        },
                    )
                } else {
                    titleView.setTextColor(Color.parseColor("#22C55E"))
                    titleView.text = "Done ✓"
                    val restoreLine = WifiSessionPolicy.formatRestoreResult(wifiPoweredByUs, restoreFailed)
                    detailView.text = buildString {
                        if (countsText.isNotEmpty()) {
                            append(countsText)
                            append("\n")
                        }
                        append(restoreLine)
                    }
                    mainHandler.postDelayed({ finish() }, AUTO_CLOSE_OK_MS)
                }
            }
            SyncStage.ERROR -> {
                if (terminalProgressHandled) return
                terminalProgressHandled = true
                wifiPoweredByUs = p.wifiWasPoweredByUs
                val deferredRestored = WifiRequester.restoreDeferred(this)
                val restoreFailed = p.wifiRestoreFailed || !deferredRestored
                val errCode = p.summary?.error
                val errText = formatErrorReason(errCode)
                HapticController.trigger(this, "urgent", bypassCooldown = true)
                if (WifiSessionPolicy.shouldOfferWifiSettings(
                        poweredByUs = wifiPoweredByUs || !deferredRestored,
                        restoreFailed = restoreFailed,
                    )
                ) {
                    showWifiSettingsPrompt(
                        title = "Sync Failed · Wi-Fi ON",
                        titleColor = Color.parseColor("#EF4444"),
                        detail = "$errText\n${WifiSessionPolicy.formatRestoreResult(true, true)}",
                    )
                } else {
                    titleView.setTextColor(Color.parseColor("#EF4444"))
                    titleView.text = "Sync Failed"
                    detailView.text = errText
                    mainHandler.postDelayed({ finish() }, AUTO_CLOSE_ERR_MS)
                }
            }
        }
    }

    private fun applyDeferredAction(keepOn: Boolean, timedOut: Boolean) {
        promptActive = false
        mainHandler.removeCallbacks(countdownTick)
        promptRow.visibility = View.GONE
        val shouldRestore = WifiSessionPolicy.decideDeferredAction(
            userChoseKeepOn = keepOn,
            timedOut = timedOut,
            poweredByUs = wifiPoweredByUs,
        )
        if (shouldRestore) {
            val restored = WifiRequester.restoreDeferred(this)
            if (restored) {
                detailView.text = WifiSessionPolicy.formatRestoreResult(wifiPoweredByUs, restoreFailed = false)
                HapticController.trigger(this, "ack_short", bypassCooldown = true)
                mainHandler.postDelayed({ finish() }, 900L)
            } else {
                showWifiSettingsPrompt(
                    title = "Synced · Wi-Fi ON",
                    titleColor = Color.parseColor("#F59E0B"),
                    detail = buildString {
                        if (promptSummaryText.isNotBlank()) {
                            append(promptSummaryText)
                            append("\n")
                        }
                        append(WifiSessionPolicy.formatRestoreResult(wifiPoweredByUs, restoreFailed = true))
                    },
                )
                HapticController.trigger(this, "ack_short", bypassCooldown = true)
            }
        } else {
            userChoseKeepOn = true
            WifiRequester.cancelDeferredRestore(this)
            detailView.text = "Wi-Fi kept ON"
            HapticController.trigger(this, "ack_short", bypassCooldown = true)
            mainHandler.postDelayed({ finish() }, 900L)
        }
    }

    private fun showWifiSettingsPrompt(title: String, titleColor: Int, detail: String) {
        titleView.setTextColor(titleColor)
        titleView.text = title
        detailView.text = detail
        wifiSettingsBtn.visibility = View.VISIBLE
        wifiSettingsRow.visibility = View.VISIBLE
        mainHandler.removeCallbacksAndMessages(null)
        mainHandler.postDelayed({ finish() }, AUTO_CLOSE_WIFI_SETTINGS_MS)
    }

    private fun openWifiSettings() {
        mainHandler.removeCallbacksAndMessages(null)
        val opened = runCatching {
            startActivity(Intent(Settings.ACTION_WIFI_SETTINGS))
        }.isSuccess
        if (opened) {
            finish()
        } else {
            wifiSettingsBtn.visibility = View.GONE
            detailView.text = "Open Settings → Connectivity → Wi-Fi"
            mainHandler.postDelayed({ finish() }, AUTO_CLOSE_ERR_MS)
        }
    }

    private fun formatErrorReason(err: String?): String = when {
        err == "wifi_airplane" -> "Airplane mode on"
        err == "wifi_powersave" -> "Battery saver on"
        err == "wifi_off" -> "Wi-Fi off"
        err == "wifi_unavailable" -> "No Wi-Fi"
        err == "re-pair_needed" -> "Auth 401 — re-pair"
        err == "not_paired" -> "Not paired"
        err != null && err.startsWith("HTTP 5") -> "Server error ($err)"
        err != null && err.startsWith("HTTP 401") -> "Auth 401 — re-pair"
        err == "UnknownHostException" || err == "ConnectException" ||
            err == "SocketTimeoutException" || err == "NoRouteToHostException" -> "Server unreachable"
        err != null -> err
        else -> "Sync error"
    }

    override fun onDestroy() {
        Uploader.removeSyncListener(listener)
        mainHandler.removeCallbacksAndMessages(null)
        if (!terminalProgressHandled) {
            // Activity dismissed while sync is still running: downgrade any
            // keep-open prompt request so Wi-Fi restores OFF when upload ends.
            Uploader.cancelPendingKeepWifiOpen()
            WifiRequester.downgradeActiveSessionToRestore()
        }
        if (!userChoseKeepOn && WifiRequester.hasDeferredRestore(this)) {
            WifiRequester.restoreDeferred(this)
        }
        super.onDestroy()
    }
}

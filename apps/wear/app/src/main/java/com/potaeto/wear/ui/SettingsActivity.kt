package com.potaeto.wear.ui

import android.app.WallpaperManager
import android.content.ComponentName
import android.content.Intent
import android.graphics.Color
import android.os.Bundle
import android.os.SystemClock
import android.util.TypedValue
import android.view.Gravity
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.wear.widget.BoxInsetLayout
import com.potaeto.wear.actuators.HapticController
import com.potaeto.wear.core.ClockHealth
import com.potaeto.wear.core.ClockSource
import com.potaeto.wear.core.UploadClient
import com.potaeto.wear.core.UrlValidation
import com.potaeto.wear.transport.CommandPollWorker
import com.potaeto.wear.transport.Prefs
import com.potaeto.wear.transport.TokenVault
import com.potaeto.wear.transport.Uploader
import com.potaeto.wear.transport.WearSyncWorker
import com.potaeto.wear.transport.WifiRequester
import java.util.concurrent.Executors

class SettingsActivity : AppCompatActivity() {

    private lateinit var prefs: Prefs
    private val vault by lazy { TokenVault(applicationContext) }
    private val executor = Executors.newSingleThreadExecutor()

    private lateinit var urlInput: EditText
    private lateinit var nameInput: EditText
    private lateinit var codeInput: EditText
    private lateinit var hrCheck: CheckBox
    private lateinit var expPpgCheck: CheckBox
    private lateinit var fifoCheck: CheckBox
    private lateinit var locCheck: CheckBox
    private lateinit var pollCheck: CheckBox
    private lateinit var ecoSyncCheck: CheckBox
    private lateinit var muteCheck: CheckBox
    private lateinit var syncIntButton: Button
    private lateinit var ppgBurstButton: Button
    private lateinit var statusLabel: TextView
    private lateinit var cfgStatusLabel: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        prefs = Prefs(this)

        buildUi()

        intent?.getStringExtra("base_url")?.let { urlInput.setText(it) }
        intent?.getStringExtra("device_name")?.let { nameInput.setText(it) }
        intent?.getStringExtra("code")?.let { codeInput.setText(it) }
        if (intent?.getBooleanExtra("auto_pair", false) == true) {
            pairNow()
        }
    }

    private fun buildUi() {
        val root = BoxInsetLayout(this).apply { setBackgroundColor(Color.BLACK) }
        val scroll = ScrollView(this).apply {
            layoutParams = BoxInsetLayout.LayoutParams(
                BoxInsetLayout.LayoutParams.MATCH_PARENT,
                BoxInsetLayout.LayoutParams.MATCH_PARENT,
            ).apply { boxedEdges = BoxInsetLayout.LayoutParams.BOX_ALL }
        }
        val col = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            setPadding(8, 8, 8, 24)
        }

        statusLabel = TextView(this).apply {
            setTextColor(Color.parseColor("#ED751A"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            text = if (prefs.deviceId != null) {
                "Paired (${prefs.deviceId})"
            } else {
                "Not paired"
            }
        }
        col.addView(statusLabel)

        urlInput = EditText(this).apply {
            hint = "https://potaeto.example.com"
            setText(prefs.baseUrl ?: "")
            setTextColor(Color.WHITE)
            setHintTextColor(Color.GRAY)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
        }
        col.addView(urlInput)

        nameInput = EditText(this).apply {
            hint = "wear-edge-01"
            setText(prefs.deviceName)
            setTextColor(Color.WHITE)
            setHintTextColor(Color.GRAY)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
        }
        col.addView(nameInput)

        codeInput = EditText(this).apply {
            hint = "One-time pairing code"
            setTextColor(Color.WHITE)
            setHintTextColor(Color.GRAY)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
        }
        col.addView(codeInput)

        col.addView(Button(this).apply {
            text = "Pair Device"
            isAllCaps = false
            setBackgroundColor(Color.parseColor("#ED751A"))
            setTextColor(Color.WHITE)
            setOnClickListener { pairNow() }
        })

        col.addView(Button(this).apply {
            text = "Save URL & Test Health"
            isAllCaps = false
            setOnClickListener { testHealth() }
        })

        col.addView(Button(this).apply {
            text = "Poll Commands"
            isAllCaps = false
            setOnClickListener { pollCommands() }
        })

        // Capture is server-managed (generic config). Rows below are status rows:
        // flipping one records a local override reported in the next config ack,
        // it does not change capture behaviour locally.
        cfgStatusLabel = TextView(this).apply {
            setTextColor(Color.parseColor("#F59E0B"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            val override = prefs.localOverrideObject()
            val clockRes = prefs.resolveClockNow(
                System.currentTimeMillis(),
                SystemClock.elapsedRealtime(),
                ClockHealth.bootCount(this@SettingsActivity),
            )
            text = buildString {
                if (clockRes.source == ClockSource.UNTRUSTED) {
                    append("⚠ Clock off — sync or set time\n")
                } else if (clockRes.source == ClockSource.SERVER_CORRECTED) {
                    append("Clock: server-corrected\n")
                }
                append("Server cfg v${prefs.cfgRevision} applied")
                if (prefs.cfgPendingRevision > 0) append(" · pending v${prefs.cfgPendingRevision}")
                if (override.length() > 0) append(" · local override: $override")
                append("\nToggle = local override (acked next sync), not applied here")
            }
        }
        col.addView(cfgStatusLabel)

        hrCheck = CheckBox(this).apply {
            text = "Heart Rate (BODY_SENSORS)"
            setTextColor(Color.WHITE)
            isChecked = prefs.heartRateEnabled
            setOnCheckedChangeListener { _, checked -> prefs.putLocalOverride("heart_rate_enabled", checked) }
        }
        col.addView(hrCheck)

        expPpgCheck = CheckBox(this).apply {
            text = "Exp: Raw PPG (65572)"
            setTextColor(Color.WHITE)
            isChecked = prefs.experimentalPpgEnabled
            setOnCheckedChangeListener { _, checked -> prefs.putLocalOverride("ppg_raw_enabled", checked) }
        }
        col.addView(expPpgCheck)

        fifoCheck = CheckBox(this).apply {
            text = "FIFO Batching (5s)"
            setTextColor(Color.WHITE)
            isChecked = prefs.fifoBatchingEnabled
            setOnCheckedChangeListener { _, checked -> prefs.putLocalOverride("fifo_batching_enabled", checked) }
        }
        col.addView(fifoCheck)

        locCheck = CheckBox(this).apply {
            text = "GPS Location (opt-in)"
            setTextColor(Color.WHITE)
            isChecked = prefs.locationEnabled
            setOnCheckedChangeListener { _, checked -> prefs.putLocalOverride("location_enabled", checked) }
        }
        col.addView(locCheck)

        col.addView(Button(this).apply {
            text = "Set Potaeto Watch Face"
            isAllCaps = false
            setBackgroundColor(Color.parseColor("#1E3A8A"))
            setTextColor(Color.WHITE)
            setOnClickListener {
                runCatching {
                    startActivity(
                        Intent(WallpaperManager.ACTION_CHANGE_LIVE_WALLPAPER).apply {
                            putExtra(
                                WallpaperManager.EXTRA_LIVE_WALLPAPER_COMPONENT,
                                ComponentName(this@SettingsActivity, PotaetoWatchFaceService::class.java),
                            )
                        }
                    )
                }
            }
        })

        ecoSyncCheck = CheckBox(this).apply {
            text = "Eco Store-Forward"
            setTextColor(Color.WHITE)
            isChecked = prefs.ecoStoreAndForward
            setOnCheckedChangeListener { _, checked -> prefs.putLocalOverride("eco_store_and_forward", checked) }
        }
        col.addView(ecoSyncCheck)

        syncIntButton = Button(this).apply {
            // Read-only status row: cadence is server-managed (cfg vN).
            text = syncIntervalLabel(prefs.appliedConfig().syncIntervalMin)
            isAllCaps = false
            isEnabled = false
        }
        col.addView(syncIntButton)

        ppgBurstButton = Button(this).apply {
            val cfg = prefs.appliedConfig()
            text = if (!cfg.ppgBurstEnabled || cfg.ppgBurstIntervalMin <= 0) {
                "PPG Burst: Off (server cfg)"
            } else {
                "PPG Burst: ${cfg.ppgBurstDurationSec}s/${cfg.ppgBurstIntervalMin}m (server cfg)"
            }
            isAllCaps = false
            isEnabled = false
        }
        col.addView(ppgBurstButton)

        pollCheck = CheckBox(this).apply {
            text = "Live cmd poll (20s)"
            setTextColor(Color.WHITE)
            isChecked = prefs.activePollEnabled
            setOnCheckedChangeListener { _, checked -> prefs.putLocalOverride("active_poll_enabled", checked) }
        }
        col.addView(pollCheck)

        muteCheck = CheckBox(this).apply {
            text = "Mute Haptics"
            setTextColor(Color.WHITE)
            isChecked = prefs.hapticsMuted
            setOnCheckedChangeListener { _, checked -> prefs.putLocalOverride("haptics_muted", checked) }
        }
        col.addView(muteCheck)

        col.addView(CheckBox(this).apply {
            text = "Button Sync: 5s Keep-On Prompt (off = auto-OFF)"
            setTextColor(Color.WHITE)
            isChecked = prefs.syncWifiPromptMode
            setOnCheckedChangeListener { _, checked ->
                prefs.syncWifiPromptMode = checked
                prefs.putLocalOverride("sync_wifi_prompt_mode", checked)
            }
        })

        col.addView(Button(this).apply {
            text = "Voice Note (Potaeto Note)"
            isAllCaps = false
            setBackgroundColor(Color.parseColor("#ED751A"))
            setTextColor(Color.WHITE)
            setOnClickListener { startActivity(Intent(this@SettingsActivity, AudioActivity::class.java)) }
        })

        col.addView(Button(this).apply {
            text = "Quick Tag (Potaeto Tag)"
            isAllCaps = false
            setBackgroundColor(Color.parseColor("#1F2937"))
            setTextColor(Color.WHITE)
            setOnClickListener { startActivity(Intent(this@SettingsActivity, MarkerShortcutActivity::class.java)) }
        })

        col.addView(Button(this).apply {
            text = "Button Sync (Potaeto Sync)"
            isAllCaps = false
            setBackgroundColor(Color.parseColor("#1D4ED8"))
            setTextColor(Color.WHITE)
            setOnClickListener { startActivity(Intent(this@SettingsActivity, SyncShortcutActivity::class.java)) }
        })

        scroll.addView(col)
        root.addView(scroll)
        setContentView(root)
        RotaryScrollHelper.attach(scroll)
    }

    private fun syncIntervalLabel(minutes: Int): String =
        if (minutes <= 0) "Sync: Manual (tap to enable)" else "Sync Interval: ${minutes}m"

    private fun pairNow() {
        val rawUrl = urlInput.text.toString()
        val devName = nameInput.text.toString().trim().ifEmpty { "wear-edge-01" }
        val code = codeInput.text.toString().trim()
        if (code.isEmpty()) {
            statusLabel.text = "Enter pairing code"
            return
        }
        val normalizedUrl = runCatching {
            UrlValidation.normalizeBaseUrl(rawUrl, allowHttp = prefs.isDebuggable)
        }.getOrElse {
            statusLabel.text = it.message ?: "Bad URL"
            return
        }

        statusLabel.text = "Pairing…"
        executor.execute {
            val bootCount = ClockHealth.bootCount(applicationContext)
            val outcome = runCatching {
                WifiRequester.withAppropriateNetwork(this, normalizedUrl) { opener ->
                    val client = UploadClient(
                        baseUrl = normalizedUrl,
                        opener = opener,
                        onServerTimeMs = { serverMs ->
                            prefs.recordServerTime(serverMs, SystemClock.elapsedRealtime(), bootCount)
                        },
                    )
                    val reply = client.pair(code, devName)
                    vault.saveToken(reply.token)
                    prefs.baseUrl = normalizedUrl
                    prefs.deviceName = devName
                    prefs.deviceId = reply.deviceId
                    // Command sequences are per device: a re-pair starts them over,
                    // so the old cursor would silently ignore every new command.
                    prefs.lastCommandSeq = 0
                    // Same trap for config: reset the revision cursor and clear bundles.
                    prefs.resetConfigState(reply.deviceId)
                    reply.deviceId
                }
            }
            runOnUiThread {
                outcome.onSuccess { devId ->
                    codeInput.setText("")
                    statusLabel.text = "Paired ✓ ($devId)"
                    WearSyncWorker.schedulePeriodic(applicationContext, prefs.syncIntervalMinutes)
                    CommandPollWorker.schedulePeriodic(applicationContext)
                    HapticController.trigger(this, "ack_short", bypassCooldown = true)
                }.onFailure { err ->
                    statusLabel.text = "Pair failed: ${err.message ?: err.javaClass.simpleName}"
                }
            }
        }
    }

    private fun testHealth() {
        val normalizedUrl = runCatching {
            UrlValidation.normalizeBaseUrl(urlInput.text.toString(), allowHttp = prefs.isDebuggable)
        }.getOrElse {
            statusLabel.text = it.message ?: "Bad URL"
            return
        }
        prefs.baseUrl = normalizedUrl
        val token = vault.loadToken()
        if (token.isNullOrBlank()) {
            statusLabel.text = "URL saved; pair first"
            return
        }
        statusLabel.text = "Testing health…"
        executor.execute {
            val bootCount = ClockHealth.bootCount(applicationContext)
            val outcome = runCatching {
                WifiRequester.withAppropriateNetwork(this, normalizedUrl) { opener ->
                    UploadClient(
                        baseUrl = normalizedUrl,
                        token = token,
                        opener = opener,
                        onServerTimeMs = { serverMs ->
                            prefs.recordServerTime(serverMs, SystemClock.elapsedRealtime(), bootCount)
                        },
                    ).health()
                }
            }
            runOnUiThread {
                outcome.onSuccess {
                    statusLabel.text = "Health OK ✓ (${it.optString("device_id")})"
                }.onFailure { err ->
                    statusLabel.text = "Health err: ${err.message ?: err.javaClass.simpleName}"
                }
            }
        }
    }

    private fun pollCommands() {
        val baseUrl = prefs.baseUrl
        val token = vault.loadToken()
        if (baseUrl.isNullOrBlank() || token.isNullOrBlank()) {
            statusLabel.text = "Pair first"
            return
        }
        statusLabel.text = "Polling commands…"
        executor.execute {
            val bootCount = ClockHealth.bootCount(applicationContext)
            val outcome = runCatching {
                WifiRequester.withAppropriateNetwork(this, baseUrl) { opener ->
                    val client = UploadClient(
                        baseUrl = baseUrl,
                        token = token,
                        opener = opener,
                        onServerTimeMs = { serverMs ->
                            prefs.recordServerTime(serverMs, SystemClock.elapsedRealtime(), bootCount)
                        },
                    )
                    Uploader.pollAndExecuteCommands(this, prefs, client)
                    // Manual poll always opens the radio: fetch config in the same window.
                    Uploader.fetchAndApplyConfig(this, prefs, client)
                }
            }
            runOnUiThread {
                outcome.onSuccess { count ->
                    statusLabel.text = "Executed $count cmd(s)"
                }.onFailure { err ->
                    statusLabel.text = "Poll err: ${err.message ?: err.javaClass.simpleName}"
                }
            }
        }
    }

    override fun onDestroy() {
        executor.shutdownNow()
        super.onDestroy()
    }
}

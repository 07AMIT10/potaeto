package com.potaeto.wear.ui

import android.Manifest
import android.app.WallpaperManager
import android.content.ComponentName
import android.content.Intent
import android.content.IntentFilter
import android.os.BatteryManager
import android.os.SystemClock
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Typeface
import android.os.Bundle
import android.util.TypedValue
import android.view.Gravity
import android.view.KeyEvent
import android.view.View
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import androidx.wear.ambient.AmbientModeSupport
import androidx.wear.widget.BoxInsetLayout
import com.potaeto.wear.acquisition.CaptureSnapshot
import com.potaeto.wear.acquisition.CollectionService
import com.potaeto.wear.acquisition.CollectionState
import com.potaeto.wear.acquisition.Collector
import com.potaeto.wear.actuators.HapticController
import com.potaeto.wear.core.ClockHealth
import com.potaeto.wear.core.ClockSource
import com.potaeto.wear.storage.SessionStore
import com.potaeto.wear.transport.Prefs
import com.potaeto.wear.transport.Uploader
import java.util.Locale

class MainActivity : AppCompatActivity(), AmbientModeSupport.AmbientCallbackProvider {

    companion object {
        private const val REQ_BODY_SENSORS = 1001
        private const val REQ_FINE_LOCATION = 1002
        private val PROFILES = listOf(
            Collector.PROFILE_ECO,
            Collector.PROFILE_IMU_50HZ,
            Collector.PROFILE_IMU_HR,
            Collector.PROFILE_PPG_EXP,
            Collector.PROFILE_MULTIMODAL_EXP,
            Collector.PROFILE_GPS_IMU,
        )

        private fun shortProfile(profile: String): String = when (profile) {
            Collector.PROFILE_ECO -> "Eco"
            Collector.PROFILE_IMU_50HZ -> "IMU50"
            Collector.PROFILE_IMU_HR -> "IMU+HR"
            Collector.PROFILE_PPG_EXP -> "PPG"
            Collector.PROFILE_MULTIMODAL_EXP -> "Multi"
            Collector.PROFILE_GPS_IMU -> "GPS"
            else -> "Profile"
        }
    }

    private lateinit var prefs: Prefs
    private lateinit var store: SessionStore
    private lateinit var ambientController: AmbientModeSupport.AmbientController

    private lateinit var rootLayout: BoxInsetLayout
    private lateinit var scrollView: ScrollView
    private lateinit var statusText: TextView
    private lateinit var metaText: TextView
    private lateinit var syncInfoText: TextView
    private lateinit var streamsText: TextView
    private lateinit var promptBanner: TextView
    private lateinit var profileButton: Button
    private lateinit var startStopButton: Button
    private lateinit var markButton: Button
    private lateinit var syncButton: Button
    private lateinit var navRow: LinearLayout
    private lateinit var navRow2: LinearLayout

    private var pendingStartProfile: String? = null
    private var isAmbient = false
    private var detailsVisible = false

    private val stateListener: (CaptureSnapshot) -> Unit = { snap ->
        runOnUiThread { render(snap) }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        prefs = Prefs(this)
        store = SessionStore(this)
        ambientController = AmbientModeSupport.attach(this)

        buildUi()
        store.recoverStaleSessions(SessionStore.activeSessionId)
        CollectionState.update {
            it.copy(
                profile = prefs.profile,
                freeMb = store.availableStorageMb(),
                pendingChunks = store.pendingChunkCount(it.sessionId),
            )
        }
        handleIntentAction(intent)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        handleIntentAction(intent)
    }

    private fun handleIntentAction(intent: Intent?) {
        val action = intent?.getStringExtra("auto_action") ?: return
        intent.getStringExtra("profile")?.let { requested ->
            if (requested in PROFILES && !CollectionState.snapshot.active) {
                prefs.profile = requested
                CollectionState.update { it.copy(profile = requested) }
            }
        }
        when (action) {
            "start" -> if (!CollectionState.snapshot.active) toggleStartStop()
            "stop" -> if (CollectionState.snapshot.active) toggleStartStop()
            "mark" -> if (CollectionState.snapshot.active) sendMarker()
            "sync" -> triggerSyncNow()
            "flush" -> if (CollectionState.snapshot.active) {
                ContextCompat.startForegroundService(
                    this,
                    Intent(this, CollectionService::class.java).apply {
                        setAction(CollectionService.ACTION_FIFO_FLUSH)
                    },
                )
            }
            "ppg_burst" -> if (CollectionState.snapshot.active) {
                ContextCompat.startForegroundService(
                    this,
                    Intent(this, CollectionService::class.java).apply {
                        setAction(CollectionService.ACTION_PPG_BURST)
                    },
                )
            }
            "watchface" -> openWatchFaceChooser()
        }
    }

    private fun triggerSyncNow() {
        if (CollectionState.snapshot.active) {
            ContextCompat.startForegroundService(
                this,
                Intent(this, CollectionService::class.java).apply {
                    action = CollectionService.ACTION_SYNC
                    putExtra(CollectionService.EXTRA_FORCE_RADIO, true)
                },
            )
        } else {
            Uploader.enqueue(this, forceRadio = true)
        }
    }

    private fun openWatchFaceChooser() {
        val intent = Intent(WallpaperManager.ACTION_CHANGE_LIVE_WALLPAPER).apply {
            putExtra(
                WallpaperManager.EXTRA_LIVE_WALLPAPER_COMPONENT,
                ComponentName(this@MainActivity, PotaetoWatchFaceService::class.java),
            )
        }
        runCatching { startActivity(intent) }
    }

    private fun sendMarker() {
        startService(
            Intent(this, CollectionService::class.java).apply {
                action = CollectionService.ACTION_MARK
                putExtra(CollectionService.EXTRA_MARKER_CODE, Collector.MARKER_USER_TAG)
            }
        )
    }

    override fun onStart() {
        super.onStart()
        CollectionState.addListener(stateListener)
    }

    override fun onStop() {
        CollectionState.removeListener(stateListener)
        super.onStop()
    }

    override fun onKeyDown(keyCode: Int, event: KeyEvent?): Boolean {
        when (keyCode) {
            KeyEvent.KEYCODE_STEM_1 -> {
                toggleStartStop()
                return true
            }
            KeyEvent.KEYCODE_STEM_2 -> {
                if (CollectionState.snapshot.active) {
                    sendMarker()
                } else {
                    HapticController.trigger(this, "ack_short", bypassCooldown = true)
                    Uploader.enqueue(this, forceRadio = true)
                }
                return true
            }
        }
        return super.onKeyDown(keyCode, event)
    }

    override fun getAmbientCallback(): AmbientModeSupport.AmbientCallback =
        object : AmbientModeSupport.AmbientCallback() {
            override fun onEnterAmbient(ambientDetails: Bundle?) {
                isAmbient = true
                render(CollectionState.snapshot)
            }

            override fun onExitAmbient() {
                isAmbient = false
                render(CollectionState.snapshot)
            }

            override fun onUpdateAmbient() {
                render(CollectionState.snapshot)
            }
        }

    private fun buildUi() {
        rootLayout = BoxInsetLayout(this).apply {
            setBackgroundColor(Color.BLACK)
        }
        scrollView = ScrollView(this).apply {
            layoutParams = BoxInsetLayout.LayoutParams(
                BoxInsetLayout.LayoutParams.MATCH_PARENT,
                BoxInsetLayout.LayoutParams.MATCH_PARENT,
            ).apply {
                boxedEdges = BoxInsetLayout.LayoutParams.BOX_ALL
            }
            isFocusable = true
            isFocusableInTouchMode = true
        }

        val container = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            setPadding(8, 8, 8, 24)
        }

        val title = TextView(this).apply {
            text = "Potaeto Watch"
            setTextColor(Color.parseColor("#ED751A"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            gravity = Gravity.CENTER
        }
        container.addView(title)

        // The three things that matter: state, backlog/last sync, sync button.
        statusText = TextView(this).apply {
            setTextColor(Color.parseColor("#EF4444"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 20f)
            setTypeface(typeface, Typeface.BOLD)
            gravity = Gravity.CENTER
            setPadding(0, 10, 0, 2)
        }
        container.addView(statusText)

        metaText = TextView(this).apply {
            setTextColor(Color.LTGRAY)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            gravity = Gravity.CENTER
        }
        container.addView(metaText)

        syncInfoText = TextView(this).apply {
            setTextColor(Color.parseColor("#D1D5DB"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            gravity = Gravity.CENTER
            setPadding(0, 2, 0, 8)
        }
        container.addView(syncInfoText)

        promptBanner = TextView(this).apply {
            setTextColor(Color.BLACK)
            setBackgroundColor(Color.parseColor("#FDE68A"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setPadding(8, 6, 8, 6)
            visibility = View.GONE
            setOnClickListener {
                startActivity(Intent(this@MainActivity, PromptActivity::class.java))
            }
        }
        container.addView(promptBanner)

        startStopButton = makeButton("START", bgHex = "#ED751A", textSizeSp = 17f) {
            toggleStartStop()
        }
        container.addView(startStopButton)

        syncButton = makeButton("SYNC NOW", bgHex = "#1E3A8A", textSizeSp = 17f) {
            triggerSyncNow()
        }
        container.addView(syncButton)

        markButton = makeButton("+ TAG EVENT", bgHex = "#374151", textSizeSp = 13f) {
            sendMarker()
        }.apply {
            visibility = View.GONE
        }
        container.addView(markButton)

        navRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER
            addView(makeSmallButton("Settings") {
                startActivity(Intent(this@MainActivity, SettingsActivity::class.java))
            })
            addView(makeSmallButton("Sensors") {
                startActivity(Intent(this@MainActivity, SensorListActivity::class.java))
            })
            addView(makeSmallButton("Probe") {
                startActivity(Intent(this@MainActivity, ProbeActivity::class.java))
            })
        }
        container.addView(navRow)

        profileButton = makeSmallButton("P: Eco") {
            if (!CollectionState.snapshot.active) {
                val idx = PROFILES.indexOf(prefs.profile)
                val next = PROFILES[(idx + 1) % PROFILES.size]
                if (prefs.cfgRevision > 0) {
                    // Server-managed profile: a local tap is reported as an override, not applied.
                    prefs.putLocalOverride("profile", next)
                    HapticController.trigger(this@MainActivity, "ack_short", bypassCooldown = true)
                } else {
                    prefs.profile = next
                    if (next == Collector.PROFILE_PPG_EXP || next == Collector.PROFILE_MULTIMODAL_EXP) {
                        prefs.experimentalPpgEnabled = true
                    }
                    CollectionState.update { it.copy(profile = next) }
                }
            }
        }
        navRow2 = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER
            addView(profileButton)
            addView(makeSmallButton("Voice") {
                startActivity(Intent(this@MainActivity, AudioActivity::class.java))
            })
            addView(makeSmallButton("Face") {
                openWatchFaceChooser()
            })
            addView(makeSmallButton("Details") {
                detailsVisible = !detailsVisible
                streamsText.visibility = if (detailsVisible) View.VISIBLE else View.GONE
            })
        }
        container.addView(navRow2)

        streamsText = TextView(this).apply {
            setTextColor(Color.parseColor("#9CA3AF"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 10f)
            setPadding(4, 6, 4, 6)
            visibility = View.GONE
        }
        container.addView(streamsText)

        scrollView.addView(container)
        rootLayout.addView(scrollView)
        setContentView(rootLayout)
        RotaryScrollHelper.attach(scrollView)
    }

    private fun toggleStartStop() {
        val snap = CollectionState.snapshot
        if (snap.active) {
            startService(
                Intent(this, CollectionService::class.java).apply {
                    action = CollectionService.ACTION_STOP
                }
            )
            HapticController.trigger(this, "ack_short")
            return
        }

        val profile = prefs.profile
        val needsBodySensors = prefs.heartRateEnabled || profile == Collector.PROFILE_IMU_HR
        if (
            needsBodySensors &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.BODY_SENSORS) != PackageManager.PERMISSION_GRANTED
        ) {
            pendingStartProfile = profile
            ActivityCompat.requestPermissions(this, arrayOf(Manifest.permission.BODY_SENSORS), REQ_BODY_SENSORS)
            return
        }
        val needsLoc = profile == Collector.PROFILE_GPS_IMU || prefs.locationEnabled
        if (
            needsLoc &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED
        ) {
            pendingStartProfile = profile
            ActivityCompat.requestPermissions(this, arrayOf(Manifest.permission.ACCESS_FINE_LOCATION), REQ_FINE_LOCATION)
            return
        }
        startCaptureService(profile)
    }

    private fun startCaptureService(profile: String) {
        HapticController.trigger(this, "ack_short")
        val intent = Intent(this, CollectionService::class.java).apply {
            action = CollectionService.ACTION_START
            putExtra(CollectionService.EXTRA_PROFILE, profile)
        }
        ContextCompat.startForegroundService(this, intent)
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray,
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == REQ_BODY_SENSORS || requestCode == REQ_FINE_LOCATION) {
            val profile = pendingStartProfile
            pendingStartProfile = null
            if (profile != null) {
                val granted = grantResults.isNotEmpty() &&
                    grantResults.all { it == PackageManager.PERMISSION_GRANTED }
                if (granted) {
                    startCaptureService(profile)
                } else {
                    Toast.makeText(this, "Permission denied - capture not started", Toast.LENGTH_SHORT).show()
                }
            }
        }
    }

    /** Live sticky-broadcast battery %, or -1 when unavailable. Same source the face uses. */
    private fun liveBatteryPct(): Int {
        val intent = registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        val lvl = intent?.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) ?: -1
        val scale = intent?.getIntExtra(BatteryManager.EXTRA_SCALE, 100) ?: 100
        return if (lvl >= 0 && scale > 0) (lvl * 100) / scale else -1
    }

    private fun render(snap: CaptureSnapshot) {
        val rawNowMs = System.currentTimeMillis()
        val clockRes = prefs.resolveClockNow(rawNowMs, SystemClock.elapsedRealtime(), ClockHealth.bootCount(this))
        val nowMs = clockRes.utcMs
        val lastSync = prefs.lastSyncResult
        val syncAge = Uploader.formatSyncAge(nowMs, prefs.lastSyncResultUtcMs)

        if (isAmbient) {
            val mins = (snap.elapsedMs / 1000L) / 60L
            val secs = (snap.elapsedMs / 1000L) % 60L
            when {
                snap.active && snap.wristOn -> {
                    statusText.text = String.format(Locale.US, "● REC %02d:%02d", mins, secs)
                    statusText.setTextColor(Color.parseColor("#10B981"))
                }
                snap.active -> {
                    statusText.text = "○ PAUSED"
                    statusText.setTextColor(Color.parseColor("#F59E0B"))
                }
                else -> {
                    statusText.text = "■ IDLE · ${snap.pendingChunks} queued"
                    statusText.setTextColor(Color.parseColor("#EF4444"))
                }
            }
            val liveBatt = if (snap.batteryPct >= 0) snap.batteryPct else liveBatteryPct()
            metaText.text = if (liveBatt >= 0) "Bat $liveBatt%" else "Bat --%"
            // Bright banner would burn into the OLED panel in ambient: hide it.
            promptBanner.visibility = View.GONE
            syncInfoText.visibility = View.GONE
            profileButton.visibility = View.GONE
            syncButton.visibility = View.GONE
            markButton.visibility = View.GONE
            navRow.visibility = View.GONE
            navRow2.visibility = View.GONE
            streamsText.visibility = View.GONE
            startStopButton.visibility = View.VISIBLE
            startStopButton.text = if (snap.active) "Stop" else "Start"
            return
        }

        syncInfoText.visibility = View.VISIBLE
        navRow.visibility = View.VISIBLE
        navRow2.visibility = View.VISIBLE
        syncButton.visibility = View.VISIBLE
        streamsText.visibility = if (detailsVisible) View.VISIBLE else View.GONE
        markButton.visibility = if (snap.active) View.VISIBLE else View.GONE
        markButton.text = if (snap.markerCount > 0) "+ TAG (${snap.markerCount})" else "+ TAG EVENT"

        when {
            snap.active && snap.wristOn -> {
                statusText.text = "● CAPTURING"
                statusText.setTextColor(Color.parseColor("#10B981"))
            }
            snap.active -> {
                statusText.text = "○ PAUSED - not worn"
                statusText.setTextColor(Color.parseColor("#F59E0B"))
            }
            else -> {
                statusText.text = "■ STOPPED"
                statusText.setTextColor(Color.parseColor("#EF4444"))
            }
        }

        val elapsedSec = snap.elapsedMs / 1000L
        val tempC = if (snap.batteryTempTenthsC > 0) {
            String.format(Locale.US, "%.1f°C", snap.batteryTempTenthsC / 10.0)
        } else {
            "—"
        }
        val hrPart = snap.lastHrBpm?.let { String.format(Locale.US, " · %.0f bpm", it) } ?: ""
        // Battery: snapshot may be the -1 sentinel when capture is stopped
        // (no publisher refreshes it). The face reads the sticky intent live;
        // the app must do the same instead of rendering "-1%". Same source,
        // same value as the system/notification surfaces.
        val liveBatt = if (snap.batteryPct >= 0) snap.batteryPct else liveBatteryPct()
        val battLabel = if (liveBatt >= 0) "$liveBatt%" else "--%"
        metaText.text = if (snap.active) {
            "${elapsedSec / 60}m ${elapsedSec % 60}s · Bat $battLabel ($tempC)$hrPart"
        } else {
            "Bat $battLabel ($tempC) · ${snap.freeMb}MB free"
        }

        val syncLine = if (lastSync.isNotBlank()) {
            "Last sync: $lastSync${if (syncAge.isNotBlank()) ", $syncAge" else ""}"
        } else {
            "Sync: ${snap.uploadState}"
        }
        val cfg = prefs.appliedConfig()
        val cfgLine = buildString {
            append(if (prefs.cfgRevision > 0) "Cfg v${prefs.cfgRevision}" else "Cfg local")
            append(" · PPG ")
            if (cfg.ppgBurstEnabled) {
                append("${cfg.ppgBurstDurationSec}s/${cfg.ppgBurstIntervalMin}m")
            } else {
                append("off")
            }
            append(" · Sync ")
            append(if (cfg.syncIntervalMin <= 0) "manual" else "${cfg.syncIntervalMin}m")
            if (prefs.cfgPendingRevision > 0) append(" · pending v${prefs.cfgPendingRevision}")
        }
        val clockLine = when (clockRes.source) {
            ClockSource.UNTRUSTED -> "\n⚠ Clock off — sync or set time"
            ClockSource.SERVER_CORRECTED -> "\nClock: server-corrected (~clk)"
            ClockSource.SYSTEM -> ""
        }
        syncInfoText.text =
            "Pending: ${snap.pendingChunks} chunk${if (snap.pendingChunks == 1) "" else "s"}\n$syncLine\n$cfgLine$clockLine"

        if (!snap.activePrompt.isNullOrBlank()) {
            promptBanner.text = "Prompt: ${snap.activePrompt} (tap)"
            promptBanner.visibility = View.VISIBLE
        } else {
            promptBanner.visibility = View.GONE
        }

        startStopButton.text = if (snap.active) "STOP" else "START"
        startStopButton.setBackgroundColor(
            Color.parseColor(if (snap.active) "#B91C1C" else "#ED751A")
        )
        profileButton.text = "P: ${shortProfile(snap.profile)}"
        profileButton.isEnabled = !snap.active

        val sb = StringBuilder()
        sb.append("profile: ${snap.profile} · wrist: ${if (snap.wristOn) "on" else "off"}\n")
        sb.append("upload: ${snap.uploadState}\n")
        sb.append(
            "cfg applied v${prefs.cfgRevision}: profile=${cfg.profile} sync=${cfg.syncIntervalMin}m " +
                "ppg=${cfg.ppgBurstDurationSec}s/${cfg.ppgBurstIntervalMin}m poll=${cfg.commandPollIntervalMin}m\n",
        )
        prefs.pendingConfig()?.let { pendingCfg ->
            sb.append(
                "cfg pending v${prefs.cfgPendingRevision}: profile=${pendingCfg.profile} " +
                    "accel=${pendingCfg.accelPeriodUs}us chunk=${pendingCfg.chunkMaxDurationSec}s " +
                    "loc=${pendingCfg.locationEnabled}\n",
            )
        }
        if (prefs.cfgLastResult.isNotBlank()) {
            sb.append("cfg result: ${prefs.cfgLastResult}\n")
        }
        if (prefs.cfgLocalOverrideJson.isNotBlank() && prefs.localOverrideObject().length() > 0) {
            sb.append("local override (unacked): ${prefs.cfgLocalOverrideJson}\n")
        }
        for (st in snap.streams) {
            sb.append(
                String.format(
                    Locale.US,
                    "%s: %d (%.1fHz, %dch) [%s]\n",
                    st.stream,
                    st.count,
                    st.observedHz,
                    st.vectorLength,
                    st.lastValuesPreview,
                )
            )
        }
        if (!snap.lastError.isNullOrBlank()) {
            sb.append("Err: ${snap.lastError}")
        }
        streamsText.text = sb.toString().trim()
    }

    private fun makeButton(
        label: String,
        bgHex: String = "#262626",
        textSizeSp: Float = 12f,
        onClick: () -> Unit,
    ): Button =
        Button(this).apply {
            text = label
            setTextColor(Color.WHITE)
            setBackgroundColor(Color.parseColor(bgHex))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, textSizeSp)
            isAllCaps = false
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply {
                setMargins(0, 5, 0, 5)
            }
            setOnClickListener { onClick() }
        }

    private fun makeSmallButton(label: String, onClick: () -> Unit): Button =
        Button(this).apply {
            text = label
            setTextColor(Color.WHITE)
            setBackgroundColor(Color.parseColor("#1F2937"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 10f)
            isAllCaps = false
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply {
                setMargins(2, 4, 2, 4)
            }
            setOnClickListener { onClick() }
        }
}

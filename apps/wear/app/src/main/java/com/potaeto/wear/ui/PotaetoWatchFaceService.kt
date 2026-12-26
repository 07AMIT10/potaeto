package com.potaeto.wear.ui

import android.content.Intent
import android.content.IntentFilter
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.Rect
import android.graphics.RectF
import android.graphics.Typeface
import android.os.BatteryManager
import android.os.Handler
import android.os.Looper
import android.os.Message
import android.os.SystemClock
import android.support.wearable.watchface.CanvasWatchFaceService
import android.support.wearable.watchface.WatchFaceStyle
import android.view.SurfaceHolder
import com.potaeto.wear.acquisition.CaptureSnapshot
import com.potaeto.wear.acquisition.CollectionState
import com.potaeto.wear.acquisition.Collector
import com.potaeto.wear.actuators.HapticController
import com.potaeto.wear.core.ClockHealth
import com.potaeto.wear.core.ClockSource
import com.potaeto.wear.transport.Prefs
import com.potaeto.wear.transport.Uploader
import java.lang.ref.WeakReference
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import kotlin.math.cos
import kotlin.math.sin

/**
 * Minimalist true-black OLED Watch Face (`Potaeto Edge`).
 *
 * Interactive mode (button-wake only) draws crisp digital time, battery radial arc,
 * live sensor/sync status, and opens [MainActivity] on tap.
 * Ambient mode renders literal pure `#000000` black (zero lit pixels, zero redraws)
 * so the screen draws 0 mW whenever not woken explicitly by a physical button press.
 */
@Suppress("DEPRECATION")
class PotaetoWatchFaceService : CanvasWatchFaceService() {

    companion object {
        private const val MSG_UPDATE_TIME = 0
        private const val INTERACTIVE_UPDATE_MS = 1000L

        // Battery level changes slowly; the sticky-broadcast fallback is a binder
        // round trip, so re-read it at most once a minute instead of every frame.
        private const val BATTERY_CACHE_MS = 60_000L
    }

    override fun onCreateEngine(): Engine = Engine()

    private class EngineHandler(reference: Engine) : Handler(Looper.getMainLooper()) {
        private val weakRef = WeakReference(reference)
        override fun handleMessage(msg: Message) {
            weakRef.get()?.let {
                if (msg.what == MSG_UPDATE_TIME) {
                    it.invalidate()
                    if (it.shouldTimerRun()) {
                        val delay = INTERACTIVE_UPDATE_MS - (System.currentTimeMillis() % INTERACTIVE_UPDATE_MS)
                        sendEmptyMessageDelayed(MSG_UPDATE_TIME, delay)
                    }
                }
            }
        }
    }

    inner class Engine : CanvasWatchFaceService.Engine() {

        private val updateHandler = EngineHandler(this)
        private lateinit var prefs: Prefs
        private lateinit var bgPaint: Paint
        private lateinit var trackPaint: Paint
        private lateinit var battArcPaint: Paint
        private lateinit var statusArcPaint: Paint
        private lateinit var tickPaint: Paint
        private lateinit var datePaint: Paint
        private lateinit var hourMinPaint: Paint
        private lateinit var secPaint: Paint
        private lateinit var badgePaint: Paint
        private lateinit var footerPaint: Paint
        private lateinit var dotPaint: Paint

        private val arcBounds = RectF()
        private val innerArcBounds = RectF()

        // Written from the main thread (ambient mode / state listener), read from the
        // draw and listener threads.
        @Volatile
        private var ambient = false
        private val hmFmt = SimpleDateFormat("HH:mm", Locale.US)
        private val secFmt = SimpleDateFormat("ss", Locale.US)
        private val dateFmt = SimpleDateFormat("EEE · dd MMM", Locale.US)

        // Precomputed at onCreate: Color.parseColor must never run per frame.
        private var batteryLowColor = 0
        private var batteryMidColor = 0
        private var batteryOkColor = 0
        private var recordingColor = 0
        private var accentColor = 0

        // The face redraws once a second; only re-format when the second actually ticks.
        private var cachedSecond = Long.MIN_VALUE
        private var cachedHm = ""
        private var cachedSec = ""
        private var cachedDate = ""

        private var fallbackBatteryValid = false
        private var fallbackBatteryPct = -1
        private var fallbackBatteryAtMs = 0L

        private var cachedClockSource: ClockSource = ClockSource.SYSTEM
        private var cachedClockAtMs = Long.MIN_VALUE
        private var cachedClockSkewMs = 0L

        private val stateListener: (CaptureSnapshot) -> Unit = {
            if (isVisible && !ambient) postInvalidate()
        }

        override fun onCreate(holder: SurfaceHolder) {
            super.onCreate(holder)
            prefs = Prefs(this@PotaetoWatchFaceService)
            batteryLowColor = Color.parseColor("#EF4444")
            batteryMidColor = Color.parseColor("#F59E0B")
            batteryOkColor = Color.parseColor("#10B981")
            recordingColor = Color.parseColor("#EF4444")
            accentColor = Color.parseColor("#ED751A")
            setWatchFaceStyle(
                WatchFaceStyle.Builder(this@PotaetoWatchFaceService)
                    .setAcceptsTapEvents(true)
                    .setShowSystemUiTime(false)
                    .build()
            )
            bgPaint = Paint().apply { color = Color.BLACK }
            trackPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
                style = Paint.Style.STROKE
                strokeWidth = 5f
                strokeCap = Paint.Cap.ROUND
                color = Color.parseColor("#18181B")
            }
            battArcPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
                style = Paint.Style.STROKE
                strokeWidth = 5f
                strokeCap = Paint.Cap.ROUND
                color = Color.parseColor("#10B981")
            }
            statusArcPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
                style = Paint.Style.STROKE
                strokeWidth = 3f
                strokeCap = Paint.Cap.ROUND
                color = Color.parseColor("#ED751A")
            }
            tickPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
                style = Paint.Style.STROKE
                strokeWidth = 2f
                color = Color.parseColor("#27272A")
            }
            datePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
                color = Color.parseColor("#A1A1AA")
                textSize = 18f
                textAlign = Paint.Align.CENTER
                letterSpacing = 0.08f
                typeface = Typeface.create(Typeface.SANS_SERIF, Typeface.NORMAL)
            }
            hourMinPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
                color = Color.parseColor("#FAFAFA")
                textSize = 84f
                textAlign = Paint.Align.CENTER
                typeface = Typeface.create(Typeface.MONOSPACE, Typeface.BOLD)
            }
            secPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
                color = Color.parseColor("#ED751A")
                textSize = 23f
                textAlign = Paint.Align.LEFT
                typeface = Typeface.create(Typeface.MONOSPACE, Typeface.BOLD)
            }
            badgePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
                color = Color.parseColor("#ED751A")
                textSize = 19f
                textAlign = Paint.Align.CENTER
                typeface = Typeface.create(Typeface.SANS_SERIF, Typeface.BOLD)
            }
            footerPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
                color = Color.parseColor("#71717A")
                textSize = 17f
                textAlign = Paint.Align.CENTER
            }
            dotPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
                style = Paint.Style.FILL
                color = Color.parseColor("#10B981")
            }
            CollectionState.addListener(stateListener)
        }

        override fun onDestroy() {
            CollectionState.removeListener(stateListener)
            updateHandler.removeMessages(MSG_UPDATE_TIME)
            super.onDestroy()
        }

        override fun onAmbientModeChanged(inAmbientMode: Boolean) {
            super.onAmbientModeChanged(inAmbientMode)
            ambient = inAmbientMode
            invalidate()
            updateTimer()
        }

        override fun onTimeTick() {
            super.onTimeTick()
            if (!ambient) invalidate()
        }

        override fun onVisibilityChanged(visible: Boolean) {
            super.onVisibilityChanged(visible)
            updateTimer()
        }

        override fun onTapCommand(tapType: Int, x: Int, y: Int, eventTime: Long) {
            if (tapType == TAP_TYPE_TAP && !ambient) {
                // Footer zone = one-tap sync: opens MainActivity with auto_action=sync,
                // which powers Wi-Fi on (if needed), uploads, and restores the prior
                // Wi-Fi setting. The rest of the face opens controls as before so a
                // casual tap never burns a radio cycle by accident.
                val h = surfaceHolder?.surfaceFrame?.height() ?: 0
                val isSyncZone = h > 0 && y > h * 0.72f
                val intent = Intent(this@PotaetoWatchFaceService, MainActivity::class.java).apply {
                    flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP
                    if (isSyncZone) putExtra("auto_action", "sync")
                }
                runCatching { HapticController.trigger(this@PotaetoWatchFaceService, "ack_short", bypassCooldown = true) }
                startActivity(intent)
            }
        }

        override fun onDraw(canvas: Canvas, bounds: Rect) {
            // Strict shut-display invariant: render zero pixels whenever non-interactive.
            canvas.drawColor(Color.BLACK)
            if (ambient) {
                return
            }

            val cx = bounds.exactCenterX()
            val cy = bounds.exactCenterY()
            val radius = (bounds.width().coerceAtMost(bounds.height()) / 2f) - 10f
            val rawNowMs = System.currentTimeMillis()
            val clockRes = cachedClock(rawNowMs)
            val nowMs = if (clockRes == ClockSource.SERVER_CORRECTED) rawNowMs + cachedClockSkewMs else rawNowMs
            val snap = CollectionState.snapshot

            arcBounds.set(cx - radius, cy - radius, cx + radius, cy + radius)
            innerArcBounds.set(cx - radius + 10f, cy - radius + 10f, cx + radius - 10f, cy + radius - 10f)

            // Subtle 12-hour cardinal ticks along outer AMOLED rim
            for (i in 0 until 12) {
                val ang = Math.toRadians((i * 30.0) - 90.0)
                val outerR = radius - 1f
                val innerR = if (i % 3 == 0) radius - 11f else radius - 6f
                canvas.drawLine(
                    (cx + outerR * cos(ang)).toFloat(),
                    (cy + outerR * sin(ang)).toFloat(),
                    (cx + innerR * cos(ang)).toFloat(),
                    (cy + innerR * sin(ang)).toFloat(),
                    tickPaint,
                )
            }

            // Battery sweep along upper rim (-210 deg .. +60 deg -> 240 deg arc)
            val battPct = if (snap.batteryPct >= 0) snap.batteryPct else fallbackBatteryPct(nowMs)
            val clampedBatt = battPct.coerceIn(0, 100)
            battArcPaint.color = when {
                clampedBatt <= 20 -> batteryLowColor
                clampedBatt <= 45 -> batteryMidColor
                else -> batteryOkColor
            }
            canvas.drawArc(arcBounds, 150f, 240f, false, trackPaint)
            canvas.drawArc(arcBounds, 150f, 2.4f * clampedBatt, false, battArcPaint)

            // Recording / Sync activity arc at bottom (60 deg .. 120 deg)
            if (snap.active || snap.pendingChunks > 0) {
                statusArcPaint.color = when {
                    snap.active && snap.profile == Collector.PROFILE_ECO -> batteryOkColor
                    snap.active -> recordingColor
                    else -> accentColor
                }
                canvas.drawArc(innerArcBounds, 55f, 70f, false, statusArcPaint)
            }

            // Format time only when the displayed second changes (draw runs every second
            // but may also be triggered by state changes within the same second).
            val nowSecond = nowMs / 1000L
            if (nowSecond != cachedSecond) {
                cachedSecond = nowSecond
                val now = Date(nowMs)
                cachedHm = hmFmt.format(now)
                cachedSec = secFmt.format(now)
                cachedDate = dateFmt.format(now).uppercase(Locale.US)
            }

            // Top pill: date + battery
            val battLabel = if (battPct >= 0) "$battPct%" else "--%"
            canvas.drawText("$cachedDate  $battLabel", cx, cy - 66f, datePaint)

            // Hero Time (HH:mm + seconds accent)
            canvas.drawText(cachedHm, cx - 15f, cy + 16f, hourMinPaint)
            canvas.drawText(cachedSec, cx + 108f, cy + 12f, secPaint)

            // Middle Status Line
            val (badgeText, badgeColor, showDot) = when {
                clockRes == ClockSource.UNTRUSTED && !snap.active ->
                    Triple("CLOCK OFF · SYNC", batteryMidColor, false)
                snap.active && !snap.wristOn -> Triple("PAUSED · off wrist", batteryMidColor, false)
                snap.active && snap.profile == Collector.PROFILE_ECO -> {
                    val min = snap.elapsedMs / 60_000L
                    val total = snap.streams.sumOf { it.count }
                    Triple("ECO · ${min}m · $total", batteryOkColor, true)
                }
                snap.active -> {
                    val sec = snap.elapsedMs / 1000L
                    val total = snap.streams.sumOf { it.count }
                    Triple("REC ${sec / 60}m${sec % 60}s · $total", recordingColor, true)
                }
                snap.pendingChunks > 0 -> Triple("QUEUED · ${snap.pendingChunks}", batteryMidColor, false)
                else -> Triple("POTAETO · READY", accentColor, false)
            }
            badgePaint.color = badgeColor
            if (showDot) {
                dotPaint.color = badgeColor
                val textHalf = badgePaint.measureText(badgeText) / 2f
                canvas.drawCircle(cx - textHalf - 12f, cy + 52f, 4.5f, dotPaint)
            }
            canvas.drawText(badgeText, cx + (if (showDot) 6f else 0f), cy + 58f, badgePaint)

            // Bottom telemetry / sync countdown hint
            val interval = prefs.syncIntervalMinutes
            val intervalLabel = if (interval <= 0) "manual" else "every ${interval}m"
            val lastResult = prefs.lastSyncResult
            val footer = when {
                clockRes == ClockSource.UNTRUSTED -> "Clock off — tap to sync"
                !snap.activePrompt.isNullOrBlank() -> "! Prompt waiting — tap"
                lastResult.isNotBlank() -> {
                    val age = Uploader.formatSyncAge(nowMs, prefs.lastSyncResultUtcMs)
                    "$lastResult${if (age.isNotBlank()) " · $age" else ""}"
                }
                snap.lastHrBpm != null -> String.format(Locale.US, "HR %.0f bpm", snap.lastHrBpm) + " · $intervalLabel"
                snap.active && prefs.lastSyncUtcMs > 0L -> {
                    val ageMin = ((nowMs - prefs.lastSyncUtcMs).coerceAtLeast(0L)) / 60_000L
                    "Synced ${ageMin}m ago · $intervalLabel"
                }
                snap.active -> "Local store · $intervalLabel sync"
                else -> "Tap for Potaeto controls"
            }
            val cfgSuffix = if (prefs.cfgRevision > 0) " · cfg v${prefs.cfgRevision}" else ""
            val footerWithCfg = footer + cfgSuffix
            // Keep the footer inside the circular display even for long error strings.
            canvas.drawText(
                if (footerWithCfg.length > 34) footerWithCfg.take(33) + "…" else footerWithCfg,
                cx,
                cy + 88f,
                footerPaint,
            )
        }

        /**
         * Sticky-broadcast battery read, cached for [BATTERY_CACHE_MS]: onDraw runs every
         * second and a binder round trip per frame is wasteful when the level barely moves.
         */
        /**
         * Cache clock resolution for [BATTERY_CACHE_MS] so onDraw avoids reading
         * Settings.Global.BOOT_COUNT every second while still flagging RTC resets.
         */
        private fun cachedClock(rawNowMs: Long): ClockSource {
            val elapsed = SystemClock.elapsedRealtime()
            val rawSane = ClockHealth.isClockSane(rawNowMs)
            val cacheStale = cachedClockAtMs == Long.MIN_VALUE ||
                elapsed - cachedClockAtMs >= BATTERY_CACHE_MS ||
                (rawSane && cachedClockSource == ClockSource.UNTRUSTED) ||
                (!rawSane && cachedClockSource == ClockSource.SYSTEM)
            if (!cacheStale) {
                return cachedClockSource
            }
            val res = prefs.resolveClockNow(rawNowMs, elapsed, ClockHealth.bootCount(this@PotaetoWatchFaceService))
            cachedClockSource = res.source
            cachedClockSkewMs = res.skewMs ?: 0L
            cachedClockAtMs = elapsed
            return cachedClockSource
        }

        private fun fallbackBatteryPct(nowMs: Long): Int {
            if (fallbackBatteryValid && nowMs - fallbackBatteryAtMs < BATTERY_CACHE_MS) {
                return fallbackBatteryPct
            }
            val intent = registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
            val lvl = intent?.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) ?: -1
            val scale = intent?.getIntExtra(BatteryManager.EXTRA_SCALE, 100) ?: 100
            fallbackBatteryPct = if (lvl >= 0 && scale > 0) (lvl * 100) / scale else -1
            fallbackBatteryAtMs = nowMs
            fallbackBatteryValid = true
            return fallbackBatteryPct
        }

        fun shouldTimerRun(): Boolean = isVisible && !ambient

        private fun updateTimer() {
            updateHandler.removeMessages(MSG_UPDATE_TIME)
            if (shouldTimerRun()) {
                updateHandler.sendEmptyMessage(MSG_UPDATE_TIME)
            }
        }
    }
}

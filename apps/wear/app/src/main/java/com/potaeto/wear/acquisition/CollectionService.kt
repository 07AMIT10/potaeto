package com.potaeto.wear.acquisition

import android.app.AlarmManager
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.BatteryManager
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import com.potaeto.wear.actuators.HapticController
import com.potaeto.wear.core.ClockHealth
import com.potaeto.wear.core.UploadClient
import com.potaeto.wear.storage.SessionStore
import com.potaeto.wear.transport.CaptureResumeWorker
import com.potaeto.wear.transport.CommandPollWorker
import com.potaeto.wear.transport.Prefs
import com.potaeto.wear.transport.TokenVault
import com.potaeto.wear.transport.Uploader
import com.potaeto.wear.transport.WatchConfig
import com.potaeto.wear.transport.WearSyncWorker
import com.potaeto.wear.transport.WifiRequester
import java.util.concurrent.Executors

class CollectionService : Service() {

    companion object {
        const val ACTION_START = "com.potaeto.wear.ACTION_START"
        const val ACTION_STOP = "com.potaeto.wear.ACTION_STOP"
        const val ACTION_MARK = "com.potaeto.wear.ACTION_MARK"
        const val ACTION_SYNC = "com.potaeto.wear.ACTION_SYNC"
        const val ACTION_FIFO_FLUSH = "com.potaeto.wear.ACTION_FIFO_FLUSH"
        const val ACTION_PPG_BURST = "com.potaeto.wear.ACTION_PPG_BURST"
        const val ACTION_SOLO_HR_BURST = "com.potaeto.wear.ACTION_SOLO_HR_BURST"
        const val ACTION_RUN_CALIBRATION = "com.potaeto.wear.ACTION_RUN_CALIBRATION"

        /** Off-wrist periodic wake-up: read pending off-body events and maybe resume capture. */
        const val ACTION_WEAR_CHECK = "com.potaeto.wear.ACTION_WEAR_CHECK"
        const val EXTRA_PROFILE = "profile"
        const val EXTRA_MARKER_CODE = "marker_code"
        const val EXTRA_FORCE_RADIO = "force_radio"

        private const val MAX_WAKELOCK_MS = 4 * 60 * 60 * 1000L
        private const val FLUSH_WAKELOCK_MS = 5_000L
        private const val BURST_WAKELOCK_MS = 25_000L

        // Generous safety cap: an upload can wait up to 12s for Wi-Fi plus
        // 15s connect / 25s read per request for every chunk and /analyze call.
        // The lock is always released in a finally block once the sync finishes.
        private const val SYNC_WAKELOCK_MS = 15 * 60 * 1000L
        private const val CALIBRATION_WAKELOCK_MS = 7 * 60 * 1000L
        private const val SOLO_HR_FOLLOW_UP_MS = 5_000L
        private const val NOTIF_UPDATE_MS = 5_000L
        private const val ACTIVE_CMD_POLL_MS = 20_000L

        // A FIFO flush is a safety net, not a data path: sync already seals chunks,
        // and the eco accelerometer batches at 60 s (ECO_FIFO_LATENCY_US), so the old
        // 90 s alarm cut the hardware FIFO short (~30 s of data) and competed with the
        // PPG burst for the scarce Doze exact-alarm slots. Align to 5 min (a multiple
        // of the batch period and the eco chunk span) so a flush never cuts a batch
        // short. The PPG burst keeps its own user-configured interval.
        private const val ECO_FLUSH_INTERVAL_MS = 5 * 60_000L

        // While off-wrist the only registered sensor is the non-wake-up off-body sensor,
        // so the AP sleeps; this wake-up is what lets it notice the watch being worn again.
        // The delay itself comes from cfg.wrist_check_interval_min (default 10 min).
        fun wearCheckIntervalMs(context: Context): Long =
            Prefs(context).appliedConfig().wristCheckIntervalMin * 60_000L

        private const val REQ_SYNC = 4101
        const val REQ_FIFO_FLUSH = 4102
        const val REQ_PPG_BURST = 4103
        private const val REQ_WEAR_CHECK = 4104
        const val REQ_SOLO_HR_BURST = 4105

        fun scheduleAlarm(context: Context, action: String, delayMs: Long, requestCode: Int) {
            val am = context.getSystemService(Context.ALARM_SERVICE) as AlarmManager
            val triggerAt = SystemClock.elapsedRealtime() + delayMs
            am.setExactAndAllowWhileIdle(
                AlarmManager.ELAPSED_REALTIME_WAKEUP,
                triggerAt,
                alarmPendingIntent(context, action, requestCode),
            )
        }

        /**
         * Doze-tolerant inexact alarm: [AlarmManager.setAndAllowWhileIdle] has no exact
         * guarantee (the OS may delay it), which is fine for an off-wrist wake-up and
         * avoids the scarce exact-alarm quota.
         */
        fun scheduleInexactAlarm(context: Context, action: String, delayMs: Long, requestCode: Int) {
            val am = context.getSystemService(Context.ALARM_SERVICE) as AlarmManager
            am.setAndAllowWhileIdle(
                AlarmManager.ELAPSED_REALTIME_WAKEUP,
                SystemClock.elapsedRealtime() + delayMs,
                alarmPendingIntent(context, action, requestCode),
            )
        }

        fun cancelAlarm(context: Context, action: String, requestCode: Int) {
            val am = context.getSystemService(Context.ALARM_SERVICE) as AlarmManager
            am.cancel(alarmPendingIntent(context, action, requestCode))
            // Also clear alarms created by <= 0.3.0 builds, which used
            // PendingIntent.getForegroundService (different PendingIntent identity).
            am.cancel(legacyForegroundAlarmPendingIntent(context, action, requestCode))
        }

        /** Drops the duty-cycle + off-wrist alarms (e.g. after process death left them behind). */
        fun cancelEcoAlarms(context: Context) {
            cancelAlarm(context, ACTION_FIFO_FLUSH, REQ_FIFO_FLUSH)
            cancelAlarm(context, ACTION_PPG_BURST, REQ_PPG_BURST)
            cancelAlarm(context, ACTION_SOLO_HR_BURST, REQ_SOLO_HR_BURST)
            cancelAlarm(context, ACTION_WEAR_CHECK, REQ_WEAR_CHECK)
        }

        /**
         * Re-arms the single eco alarm that just fired while capture was down
         * (process death). One-shot alarms do not repeat on their own, so
         * without this a failed resume would leave no cadence to retry from.
         * A successful resume re-aligns everything via [rescheduleAlarms],
         * which cancels and recreates these same PendingIntents.
         */
        fun rearmEcoAlarm(context: Context, action: String?) {
            when (action) {
                ACTION_FIFO_FLUSH ->
                    scheduleAlarm(context, ACTION_FIFO_FLUSH, ECO_FLUSH_INTERVAL_MS, REQ_FIFO_FLUSH)
                ACTION_PPG_BURST -> {
                    val intervalMin = Prefs(context).ppgBurstIntervalMinutes
                    if (intervalMin > 0) {
                        scheduleAlarm(context, ACTION_PPG_BURST, intervalMin * 60_000L, REQ_PPG_BURST)
                    }
                }
                ACTION_SOLO_HR_BURST -> {
                    val soloPrefs = Prefs(context)
                    val cfg = soloPrefs.appliedConfig()
                    if (SoloHrSchedulePolicy.isStandaloneEnabled(cfg, soloPrefs.ppgBurstIntervalMinutes)) {
                        scheduleAlarm(
                            context,
                            ACTION_SOLO_HR_BURST,
                            cfg.soloHrBurstIntervalMin * 60_000L,
                            REQ_SOLO_HR_BURST,
                        )
                    }
                }
                ACTION_WEAR_CHECK ->
                    scheduleInexactAlarm(context, ACTION_WEAR_CHECK, wearCheckIntervalMs(context), REQ_WEAR_CHECK)
            }
        }

        /**
         * Delivered to [AlarmReceiver], never directly to the service: a foreground
         * service started from an alarm crashes when the process is cold
         * (startForeground must run within 5 s of the start request).
         */
        private fun alarmPendingIntent(context: Context, action: String, requestCode: Int): PendingIntent =
            PendingIntent.getBroadcast(
                context,
                requestCode,
                Intent(context, AlarmReceiver::class.java).apply { this.action = action },
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )

        private fun legacyForegroundAlarmPendingIntent(context: Context, action: String, requestCode: Int): PendingIntent =
            PendingIntent.getForegroundService(
                context,
                requestCode,
                Intent(context, CollectionService::class.java).apply { this.action = action },
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )

        /**
         * Re-aligns the eco alarms after a config change, capture start, wrist pause or
         * resume. Sync is owned by WorkManager, so any legacy exact ACTION_SYNC alarm is
         * cleared. While off-wrist the duty-cycle alarms are swapped for a single
         * periodic off-body read; while on-wrist they come back.
         */
        fun rescheduleAlarms(context: Context) {
            cancelAlarm(context, ACTION_SYNC, REQ_SYNC)
            cancelAlarm(context, ACTION_FIFO_FLUSH, REQ_FIFO_FLUSH)
            cancelAlarm(context, ACTION_PPG_BURST, REQ_PPG_BURST)
            cancelAlarm(context, ACTION_SOLO_HR_BURST, REQ_SOLO_HR_BURST)
            cancelAlarm(context, ACTION_WEAR_CHECK, REQ_WEAR_CHECK)
            val prefs = Prefs(context)
            val snap = CollectionState.snapshot
            if (!snap.active) return
            if (!snap.wristOn) {
                scheduleInexactAlarm(context, ACTION_WEAR_CHECK, wearCheckIntervalMs(context), REQ_WEAR_CHECK)
                return
            }
            if (snap.profile != Collector.PROFILE_ECO) return
            val cfg = prefs.appliedConfig()
            scheduleAlarm(context, ACTION_FIFO_FLUSH, ECO_FLUSH_INTERVAL_MS, REQ_FIFO_FLUSH)
            if (cfg.ppgBurstEnabled && prefs.ppgBurstIntervalMinutes > 0) {
                scheduleAlarm(context, ACTION_PPG_BURST, prefs.ppgBurstIntervalMinutes * 60_000L, REQ_PPG_BURST)
            }
            if (SoloHrSchedulePolicy.isStandaloneEnabled(cfg, prefs.ppgBurstIntervalMinutes)) {
                scheduleAlarm(
                    context,
                    ACTION_SOLO_HR_BURST,
                    cfg.soloHrBurstIntervalMin * 60_000L,
                    REQ_SOLO_HR_BURST,
                )
            } else if (SoloHrSchedulePolicy.isInterleavedEnabled(cfg, prefs.ppgBurstIntervalMinutes) &&
                Collector.activeInstance?.isSoloHrPending == true
            ) {
                scheduleAlarm(context, ACTION_SOLO_HR_BURST, SOLO_HR_FOLLOW_UP_MS, REQ_SOLO_HR_BURST)
            }
        }
    }

    private lateinit var store: SessionStore
    private lateinit var collector: Collector
    private var sessionWakeLock: PowerManager.WakeLock? = null
    private var calibrationWakeLock: PowerManager.WakeLock? = null
    private var screenReceiverRegistered = false
    private var batteryReceiverRegistered = false
    private val mainHandler = Handler(Looper.getMainLooper())
    private val workerExecutor = Executors.newSingleThreadExecutor { r ->
        Thread(r, "potaeto-wear-worker").apply { isDaemon = true }
    }

    private data class BatteryStatus(
        val pct: Int,
        val charging: Boolean,
        val tier: ShedTier,
    )

    private val batteryReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            if (intent.action == Intent.ACTION_BATTERY_CHANGED) {
                updateBatteryFromIntent(intent)
            }
        }
    }

    private fun updateBatteryFromIntent(intent: Intent?): BatteryStatus {
        val level = intent?.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) ?: -1
        val scale = intent?.getIntExtra(BatteryManager.EXTRA_SCALE, 100) ?: 100
        val pct = if (level >= 0 && scale > 0) (level * 100) / scale else -1
        val charging = (intent?.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0) ?: 0) != 0
        val cfg = Prefs(applicationContext).appliedConfig()
        val tier = collector.updateBatteryState(pct, charging, cfg.batterySaverEnabled, cfg)
        return BatteryStatus(pct, charging, tier)
    }

    private fun refreshBattery(): BatteryStatus {
        val intent = registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        return updateBatteryFromIntent(intent)
    }

    private fun opticalBatteryBlocked(status: BatteryStatus, cfg: WatchConfig): Boolean =
        SensorSheddingPolicy.isOpticalBatteryBlocked(
            tier = status.tier,
            batteryPct = status.pct,
            charging = status.charging,
            batterySaverEnabled = cfg.batterySaverEnabled,
            batteryLowPct = cfg.batteryLowPct,
        )

    private fun releaseCalibrationWakeLock() {
        releaseTransientWakeLock(calibrationWakeLock)
        calibrationWakeLock = null
    }

    private fun scheduleSoloHrFollowUp() {
        if (!CollectionState.snapshot.active || !CollectionState.snapshot.wristOn) return
        val prefs = Prefs(applicationContext)
        val cfg = prefs.appliedConfig()
        if (!SoloHrSchedulePolicy.isInterleavedEnabled(cfg, prefs.ppgBurstIntervalMinutes)) return
        scheduleAlarm(applicationContext, ACTION_SOLO_HR_BURST, SOLO_HR_FOLLOW_UP_MS, REQ_SOLO_HR_BURST)
    }

    private fun enqueuePendingMarker(code: Float) {
        val prefs = Prefs(applicationContext)
        val resolution = prefs.resolveClockNow(
            rawNowUtcMs = System.currentTimeMillis(),
            elapsedMs = SystemClock.elapsedRealtime(),
            bootCount = ClockHealth.bootCount(applicationContext),
        )
        PendingMarkerQueue.enqueue(
            applicationContext,
            code,
            resolution.utcMs,
            resolution.source.name.lowercase(),
        )
    }

    private val screenReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            when (intent.action) {
                Intent.ACTION_SCREEN_OFF -> {
                    collector.screenInteractive = false
                    mainHandler.removeCallbacks(notifTicker)
                }
                Intent.ACTION_SCREEN_ON -> {
                    collector.screenInteractive = true
                    updateNotificationNow()
                    if (CollectionState.snapshot.active && CollectionState.snapshot.profile != Collector.PROFILE_ECO) {
                        mainHandler.removeCallbacks(notifTicker)
                        mainHandler.postDelayed(notifTicker, NOTIF_UPDATE_MS)
                    }
                }
            }
        }
    }

    private val activePollTicker = object : Runnable {
        override fun run() {
            if (!CollectionState.snapshot.active) return
            val prefs = Prefs(applicationContext)
            // Once the server owns the radio cadence (cfg_revision > 0) the 20 s
            // in-process ticker is off; CommandPollWorker/sync windows take over.
            if (prefs.activePollEnabled && !prefs.ecoStoreAndForward && prefs.cfgRevision == 0) {
                workerExecutor.execute {
                    val url = prefs.baseUrl
                    val token = TokenVault(applicationContext).loadToken()
                    if (!url.isNullOrBlank() && !token.isNullOrBlank()) {
                        runCatching {
                            WifiRequester.withAppropriateNetwork(applicationContext, url) { opener ->
                                val client = UploadClient(baseUrl = url, token = token, opener = opener)
                                Uploader.pollAndExecuteCommands(applicationContext, prefs, client)
                            }
                        }
                    }
                }
                mainHandler.postDelayed(this, ACTIVE_CMD_POLL_MS)
            }
        }
    }

    private val notifTicker = object : Runnable {
        override fun run() {
            if (!CollectionState.snapshot.active || !collector.screenInteractive) return
            updateNotificationNow()
            mainHandler.postDelayed(this, NOTIF_UPDATE_MS)
        }
    }

    override fun onCreate() {
        super.onCreate()
        store = SessionStore(applicationContext)
        collector = Collector(applicationContext, store)
        collector.onWriterFailure = { err ->
            mainHandler.post { handleCaptureFailure(err) }
        }
        collector.onWristOff = { mainHandler.post { handleWristOff() } }
        collector.onWristOn = { mainHandler.post { handleWristOn() } }
        collector.onSoloHrInterleave = { scheduleSoloHrFollowUp() }
        collector.onSignificantMotion = { mainHandler.post { handleSignificantMotion() } }
        val filter = IntentFilter().apply {
            addAction(Intent.ACTION_SCREEN_ON)
            addAction(Intent.ACTION_SCREEN_OFF)
        }
        registerReceiver(screenReceiver, filter)
        screenReceiverRegistered = true
        registerReceiver(batteryReceiver, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        batteryReceiverRegistered = true
        refreshBattery()
        val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
        collector.screenInteractive = pm.isInteractive
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent == null) {
            // The system restarted this started service after a process death.
            // There is no live session to resume, and satisfying the foreground
            // deadline is impossible on this hardware, so stop right away.
            stopSelf(startId)
            return START_NOT_STICKY
        }
        val action = intent.action
        val isAlarmAction =
            action == ACTION_FIFO_FLUSH || action == ACTION_PPG_BURST ||
                action == ACTION_SOLO_HR_BURST || action == ACTION_SYNC || action == ACTION_WEAR_CHECK
        if (isAlarmAction && !CollectionState.snapshot.active) {
            // PendingIntent.getForegroundService alarms can arrive after process death,
            // when CollectionState is empty (active=false). Without startForeground()
            // Android kills the process with RemoteServiceException after ~5s.
            if (action != ACTION_SYNC) {
                // FIFO flush / burst alarms are meaningless without a live capture:
                // drop their alarms and stop before the foreground deadline.
                if (action == ACTION_FIFO_FLUSH) cancelAlarm(this, ACTION_FIFO_FLUSH, REQ_FIFO_FLUSH)
                if (action == ACTION_PPG_BURST) cancelAlarm(this, ACTION_PPG_BURST, REQ_PPG_BURST)
                if (action == ACTION_SOLO_HR_BURST) cancelAlarm(this, ACTION_SOLO_HR_BURST, REQ_SOLO_HR_BURST)
                if (action == ACTION_WEAR_CHECK) cancelAlarm(this, ACTION_WEAR_CHECK, REQ_WEAR_CHECK)
                stopSelf(startId)
                return START_NOT_STICKY
            }
            // Sync still has value while idle (uploading a backlog), so give it a
            // short-lived foreground window instead of stopping.
            startForeground(
                WearNotification.NOTIFICATION_ID,
                WearNotification.build(this, "Syncing queued data…"),
            )
            runSync(startId, stopWhenDone = true)
            return START_NOT_STICKY
        }

        when (action) {
            ACTION_STOP -> {
                stopCaptureAndUpload()
                return START_NOT_STICKY
            }
            ACTION_MARK -> {
                val code = intent.getFloatExtra(EXTRA_MARKER_CODE, MarkerTaxonomy.CODE_USER_TAG)
                if (!CollectionState.snapshot.active) {
                    // A stray mark (e.g. a shortcut/notification action after process
                    // death) still persists durably and must not leave the started
                    // service alive with its receiver registered.
                    enqueuePendingMarker(code)
                    HapticController.trigger(this, "marker_added", bypassCooldown = true)
                    stopSelf(startId)
                    return START_NOT_STICKY
                }
                if (collector.isActivelyRecording) {
                    collector.recordMarker(code)
                } else {
                    // STOPPED/PAUSED (off-wrist): queue for the next start/resume.
                    enqueuePendingMarker(code)
                }
                HapticController.trigger(this, "marker_added", bypassCooldown = true)
                return START_NOT_STICKY
            }
            ACTION_FIFO_FLUSH -> {
                workerExecutor.execute {
                    val wl = acquireTransientWakeLock("PotaetoWear:Flush", FLUSH_WAKELOCK_MS)
                    try {
                        collector.flushAndDrain(sealChunks = false)
                    } catch (err: Exception) {
                        CollectionState.update { it.copy(lastError = err.message ?: err.javaClass.simpleName) }
                    } finally {
                        releaseTransientWakeLock(wl)
                    }
                }
                if (CollectionState.snapshot.active && CollectionState.snapshot.wristOn) {
                    scheduleAlarm(this, ACTION_FIFO_FLUSH, ECO_FLUSH_INTERVAL_MS, REQ_FIFO_FLUSH)
                }
                return START_NOT_STICKY
            }
            ACTION_PPG_BURST -> {
                val snap = CollectionState.snapshot
                if (snap.active && snap.profile == Collector.PROFILE_ECO) {
                    val prefs = Prefs(applicationContext)
                    val cfg = prefs.appliedConfig()
                    val intervalMin = prefs.ppgBurstIntervalMinutes
                    val status = refreshBattery()
                    val batteryGated = opticalBatteryBlocked(status, cfg)
                    if (intervalMin > 0 && cfg.ppgBurstEnabled && !batteryGated &&
                        !collector.isCalibrationActive && !collector.isOffBody
                    ) {
                        val durationMs = cfg.ppgBurstDurationSec * 1_000L
                        val burstLock = acquireTransientWakeLock(
                            "PotaetoWear:PpgBurst",
                            maxOf(BURST_WAKELOCK_MS, durationMs + 5_000L),
                        )
                        collector.runPpgBurst(durationMs) {
                            releaseTransientWakeLock(burstLock)
                        }
                    }
                    // Battery-gated or off-body skips still fall through to the re-arm below.
                    // While off-wrist the wear-check alarm owns wake-ups: never re-arm
                    // the optical burst (a stale alarm may still fire once after a pause).
                    if (intervalMin > 0 && cfg.ppgBurstEnabled && snap.wristOn) {
                        scheduleAlarm(this, ACTION_PPG_BURST, intervalMin * 60_000L, REQ_PPG_BURST)
                    }
                }
                return START_NOT_STICKY
            }
            ACTION_SOLO_HR_BURST -> {
                val snap = CollectionState.snapshot
                if (snap.active && snap.profile == Collector.PROFILE_ECO) {
                    val soloPrefs = Prefs(applicationContext)
                    val cfg = soloPrefs.appliedConfig()
                    val soloEnabled = SoloHrSchedulePolicy.isEnabled(cfg)
                    val standalone = SoloHrSchedulePolicy.isStandaloneEnabled(cfg, soloPrefs.ppgBurstIntervalMinutes)
                    val interleavedEnabled = SoloHrSchedulePolicy.isInterleavedEnabled(cfg, soloPrefs.ppgBurstIntervalMinutes)
                    val status = refreshBattery()
                    val batteryGated = opticalBatteryBlocked(status, cfg)
                    val pending = if (soloEnabled && !batteryGated) {
                        collector.isSoloHrPending
                    } else {
                        collector.cancelSoloHrPending()
                        false
                    }
                    val shouldRun = soloEnabled && (standalone || (pending && interleavedEnabled))
                    if (snap.wristOn && shouldRun &&
                        !batteryGated && !collector.isCalibrationActive
                    ) {
                        val durationMs = cfg.soloHrBurstDurationSec * 1_000L
                        val burstLock = acquireTransientWakeLock(
                            "PotaetoWear:SoloHrBurst",
                            maxOf(BURST_WAKELOCK_MS, durationMs + 5_000L),
                        )
                        collector.runSoloHrBurst(durationMs) {
                            releaseTransientWakeLock(burstLock)
                        }
                    }
                    if (standalone && snap.wristOn) {
                        scheduleAlarm(
                            this,
                            ACTION_SOLO_HR_BURST,
                            cfg.soloHrBurstIntervalMin * 60_000L,
                            REQ_SOLO_HR_BURST,
                        )
                    }
                }
                return START_NOT_STICKY
            }
            ACTION_RUN_CALIBRATION -> {
                val snap = CollectionState.snapshot
                if (!snap.active) {
                    stopSelf(startId)
                    return START_NOT_STICKY
                }
                if (snap.profile != Collector.PROFILE_ECO) {
                    CollectionState.update { it.copy(lastError = "Calibration needs eco mode") }
                    return START_NOT_STICKY
                }
                if (collector.isCalibrationActive) {
                    return START_NOT_STICKY
                }
                refreshBattery()
                releaseCalibrationWakeLock()
                val lock = acquireTransientWakeLock("PotaetoWear:Calibration", CALIBRATION_WAKELOCK_MS)
                calibrationWakeLock = lock
                val totalSteps = MarkerTaxonomy.CALIBRATION_STEPS.size
                val started = collector.runCalibrationSequence(
                    onStep = { step, index ->
                        val label = "Calibration ${index + 1}/$totalSteps: ${step.label}"
                        mainHandler.post {
                            if (!CollectionState.snapshot.active) return@post
                            runCatching {
                                val mgr = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
                                mgr.notify(
                                    WearNotification.NOTIFICATION_ID,
                                    WearNotification.build(this, label),
                                )
                            }
                        }
                    },
                    onComplete = {
                        mainHandler.post {
                            if (calibrationWakeLock === lock) releaseCalibrationWakeLock()
                            if (CollectionState.snapshot.active) updateNotificationNow()
                        }
                    },
                )
                if (!started) {
                    if (CollectionState.snapshot.active) {
                        CollectionState.update { it.copy(lastError = "Calibration could not start") }
                    }
                    if (calibrationWakeLock === lock) releaseCalibrationWakeLock()
                }
                return START_NOT_STICKY
            }
            ACTION_WEAR_CHECK -> {
                handleWearCheck()
                return START_NOT_STICKY
            }
            ACTION_SYNC -> {
                runSync(
                    startId,
                    stopWhenDone = false,
                    forceRadio = intent.getBooleanExtra(EXTRA_FORCE_RADIO, false),
                )
                return START_NOT_STICKY
            }
            ACTION_START -> {
                val profile = intent.getStringExtra(EXTRA_PROFILE) ?: Prefs(applicationContext).profile
                startCapture(profile)
                return START_NOT_STICKY
            }
            else -> {
                stopSelf()
                return START_NOT_STICKY
            }
        }
    }

    /**
     * Flushes/seals the live session (when capturing) and uploads pending chunks.
     * Holds a generous partial wake lock for the whole network window and hands
     * retries to WorkManager when chunks remain.
     */
    private fun runSync(startId: Int, stopWhenDone: Boolean, forceRadio: Boolean = false) {
        workerExecutor.execute {
            val syncLock = acquireTransientWakeLock("PotaetoWear:Sync", SYNC_WAKELOCK_MS)
            try {
                if (CollectionState.snapshot.active) {
                    val sealed = collector.flushAndDrain(sealChunks = true)
                    if (!sealed) {
                        // Sealing did not finish in time: uploading now would miss the
                        // newest chunks. Keep the backlog for the next sync instead.
                        CollectionState.update {
                            it.copy(lastError = "flush timed out; upload deferred")
                        }
                        Uploader.scheduleWorker(applicationContext)
                        return@execute
                    }
                }
                val summary = Uploader.uploadPending(applicationContext, forceRadio = forceRadio)
                if (summary.remainingChunks > 0 &&
                    summary.error != "not_paired" &&
                    summary.error != "re-pair_needed"
                ) {
                    // Exact alarms are no longer used for sync; WorkManager owns retry/backoff.
                    Uploader.scheduleWorker(applicationContext)
                }
                if (CollectionState.snapshot.active && collector.screenInteractive) {
                    updateNotificationNow()
                }
            } catch (err: Exception) {
                CollectionState.update { it.copy(lastError = err.message ?: err.javaClass.simpleName) }
            } finally {
                releaseTransientWakeLock(syncLock)
                if (stopWhenDone) {
                    if (!CollectionState.snapshot.active) {
                        stopForeground(true)
                    }
                    stopSelf(startId)
                }
            }
        }
    }

    /**
     * Off-wrist confirmed: park the continuous sensors (Collector keeps only the
     * off-body sensor), release the AP wakelock outside eco, and switch the alarms
     * from duty-cycle work to a single periodic off-body check.
     */
    private fun handleWristOff() {
        if (!CollectionState.snapshot.active) return
        val keepWakeLock = CollectionState.snapshot.profile == Collector.PROFILE_ECO
        collector.suspendCapture {
            // Only let the AP sleep once the chunks are sealed and closed.
            if (!keepWakeLock) mainHandler.post { releaseSessionWakeLock() }
        }
        rescheduleAlarms(applicationContext)
        updateNotificationNow()
    }

    /** Wrist back: restore the sensors and the eco duty-cycle alarms for the same session. */
    private fun handleWristOn() {
        if (!CollectionState.snapshot.active) return
        if (CollectionState.snapshot.profile != Collector.PROFILE_ECO) {
            acquireSessionWakeLock()
        }
        collector.resumeCapture()
        rescheduleAlarms(applicationContext)
        updateNotificationNow()
    }

    /**
     * Periodic off-wrist wake-up. Drains whatever off-body events the sensor batched
     * while the AP slept; if hysteresis confirms the watch is worn again the Collector
     * asks [handleWristOn] to resume, otherwise the next check is scheduled.
     */
    private fun handleWearCheck() {
        workerExecutor.execute {
            val wl = acquireTransientWakeLock("PotaetoWear:WearCheck", FLUSH_WAKELOCK_MS)
            try {
                if (!CollectionState.snapshot.active) return@execute
                if (CollectionState.snapshot.wristOn) {
                    rescheduleAlarms(applicationContext)
                    return@execute
                }
                // The flush inside also gives the sensor stack a moment to deliver
                // events that were queued while the AP was asleep.
                collector.flushAndDrain(sealChunks = false)
                if (collector.wristOn) {
                    rescheduleAlarms(applicationContext)
                } else {
                    scheduleInexactAlarm(applicationContext, ACTION_WEAR_CHECK, wearCheckIntervalMs(applicationContext), REQ_WEAR_CHECK)
                }
            } finally {
                releaseTransientWakeLock(wl)
            }
        }
    }

    /** Tier C significant-motion sentinel while PAUSED: immediate wear check. */
    private fun handleSignificantMotion() {
        if (!CollectionState.snapshot.active) return
        if (CollectionState.snapshot.wristOn) return
        handleWearCheck()
    }

    private fun handleCaptureFailure(err: Throwable) {
        Prefs(applicationContext).captureWanted = false
        CaptureResumeWorker.cancel(applicationContext)
        CollectionState.update {
            it.copy(lastError = "writer: ${err.message ?: err.javaClass.simpleName}")
        }
        cancelAlarm(this, ACTION_FIFO_FLUSH, REQ_FIFO_FLUSH)
        cancelAlarm(this, ACTION_PPG_BURST, REQ_PPG_BURST)
        cancelAlarm(this, ACTION_SOLO_HR_BURST, REQ_SOLO_HR_BURST)
        cancelAlarm(this, ACTION_WEAR_CHECK, REQ_WEAR_CHECK)
        WearSyncWorker.cancel(applicationContext)
        runCatching { collector.cancelCalibration() }
        releaseCalibrationWakeLock()
        runCatching { collector.stop() }
        releaseSessionWakeLock()
        stopForeground(true)
        stopSelf()
        Uploader.enqueue(applicationContext)
    }

    private fun startCapture(requestedProfile: String) {
        val prefs = Prefs(applicationContext)
        // Deferred restart-required config becomes effective at capture start;
        // its profile wins over the locally selected one.
        val effectiveProfile = if (prefs.pendingConfig() != null) {
            prefs.consumePendingConfig().profile.also { pendingProfile ->
                CollectionState.update { it.copy(profile = pendingProfile) }
            }
        } else {
            requestedProfile
        }
        val profile = effectiveProfile
        startForeground(
            WearNotification.NOTIFICATION_ID,
            WearNotification.build(this, "Local eco recording ($profile)"),
        )
        val minFreeMb = prefs.appliedConfig().storageMinFreeMb.toLong()
        if (!store.hasSufficientStorage(minFreeMb)) {
            prefs.captureWanted = false
            CaptureResumeWorker.cancel(applicationContext)
            CollectionState.update { it.copy(active = false, sessionId = null, lastError = "Low storage (<$minFreeMb MB free)") }
            stopForeground(true)
            stopSelf()
            return
        }
        runCatching {
            val isEco = profile == Collector.PROFILE_ECO
            if (isEco) {
                // Critical battery invariant: never hold permanent PARTIAL_WAKE_LOCK in eco mode.
                releaseSessionWakeLock()
            } else {
                acquireSessionWakeLock()
            }
            store.recoverStaleSessions(SessionStore.activeSessionId)
            collector.start(profile)
            // Capture is actually running: persist the intent so eco alarms
            // can resume it after process death (snapshot is in-memory only).
            prefs.captureWanted = true

            mainHandler.removeCallbacks(notifTicker)
            mainHandler.removeCallbacks(activePollTicker)

            if (!isEco && collector.screenInteractive) {
                mainHandler.postDelayed(notifTicker, NOTIF_UPDATE_MS)
            }
            if (prefs.activePollEnabled && !prefs.ecoStoreAndForward && prefs.cfgRevision == 0) {
                mainHandler.postDelayed(activePollTicker, ACTIVE_CMD_POLL_MS)
                CommandPollWorker.schedulePeriodic(applicationContext)
            }

            // One scheduler for sync: WorkManager. Exact alarms only drive the
            // eco FIFO flush / PPG burst duty cycle.
            rescheduleAlarms(applicationContext)
            WearSyncWorker.schedulePeriodic(applicationContext, prefs.syncIntervalMinutes)
        }.onFailure { err ->
            prefs.captureWanted = false
            CaptureResumeWorker.cancel(applicationContext)
            SessionStore.markSessionActive(null)
            releaseSessionWakeLock()
            CollectionState.update { it.copy(active = false, lastError = err.message ?: err.javaClass.simpleName) }
            stopForeground(true)
            stopSelf()
        }
    }

    private fun stopCaptureAndUpload() {
        Prefs(applicationContext).captureWanted = false
        CaptureResumeWorker.cancel(applicationContext)
        mainHandler.removeCallbacks(notifTicker)
        mainHandler.removeCallbacks(activePollTicker)
        cancelAlarm(this, ACTION_FIFO_FLUSH, REQ_FIFO_FLUSH)
        cancelAlarm(this, ACTION_PPG_BURST, REQ_PPG_BURST)
        cancelAlarm(this, ACTION_SOLO_HR_BURST, REQ_SOLO_HR_BURST)
        cancelAlarm(this, ACTION_WEAR_CHECK, REQ_WEAR_CHECK)
        cancelAlarm(this, ACTION_SYNC, REQ_SYNC)
        WearSyncWorker.cancel(applicationContext)
        runCatching { collector.cancelCalibration() }
        releaseCalibrationWakeLock()
        runCatching { collector.stop() }
        releaseSessionWakeLock()
        stopForeground(true)
        stopSelf()
        Uploader.enqueue(applicationContext)
    }

    private fun updateNotificationNow() {
        if (!CollectionState.snapshot.active) return
        val snap = CollectionState.snapshot
        val total = snap.streams.sumOf { it.count }
        val mins = snap.elapsedMs / 60_000L
        val mgr = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val interval = Prefs(applicationContext).syncIntervalMinutes
        val syncLabel = if (interval <= 0) "manual sync" else "sync ${interval}m"
        val wristLabel = if (snap.wristOn) "" else " · paused (off wrist)"
        val label = if (snap.profile == Collector.PROFILE_ECO) {
            "Eco ${mins}m · $total samples$wristLabel ($syncLabel)"
        } else {
            "${snap.elapsedMs / 1000L}s · $total samples$wristLabel"
        }
        mgr.notify(WearNotification.NOTIFICATION_ID, WearNotification.build(this, label))
    }

    private fun acquireSessionWakeLock() {
        if (sessionWakeLock?.isHeld == true) return
        sessionWakeLock = acquireTransientWakeLock("PotaetoWear:CaptureWakeLock", MAX_WAKELOCK_MS)
    }

    private fun releaseSessionWakeLock() {
        releaseTransientWakeLock(sessionWakeLock)
        sessionWakeLock = null
    }

    private fun acquireTransientWakeLock(tag: String, timeoutMs: Long): PowerManager.WakeLock {
        val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
        return pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, tag).apply {
            setReferenceCounted(false)
            acquire(timeoutMs)
        }
    }

    private fun releaseTransientWakeLock(wl: PowerManager.WakeLock?) {
        if (wl != null && wl.isHeld) {
            runCatching { wl.release() }
        }
    }

    override fun onDestroy() {
        mainHandler.removeCallbacks(notifTicker)
        mainHandler.removeCallbacks(activePollTicker)
        cancelAlarm(this, ACTION_FIFO_FLUSH, REQ_FIFO_FLUSH)
        cancelAlarm(this, ACTION_PPG_BURST, REQ_PPG_BURST)
        cancelAlarm(this, ACTION_SOLO_HR_BURST, REQ_SOLO_HR_BURST)
        cancelAlarm(this, ACTION_WEAR_CHECK, REQ_WEAR_CHECK)
        cancelAlarm(this, ACTION_SYNC, REQ_SYNC)
        if (screenReceiverRegistered) {
            runCatching { unregisterReceiver(screenReceiver) }
            screenReceiverRegistered = false
        }
        if (batteryReceiverRegistered) {
            runCatching { unregisterReceiver(batteryReceiver) }
            batteryReceiverRegistered = false
        }
        workerExecutor.shutdownNow()
        runCatching { collector.cancelCalibration() }
        releaseCalibrationWakeLock()
        runCatching { collector.stop() }
        releaseSessionWakeLock()
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null
}

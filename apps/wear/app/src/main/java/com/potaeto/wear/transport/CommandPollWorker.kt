package com.potaeto.wear.transport

import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.BatteryManager
import android.os.SystemClock
import androidx.work.Constraints
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.NetworkType
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import com.potaeto.wear.core.ClockHealth
import com.potaeto.wear.core.UploadClient
import java.util.concurrent.TimeUnit

/**
 * Periodic downlink check (commands + generic config fetch) so an idle paired
 * watch still receives prompts/haptics and config revisions.
 *
 * Interval is server-configurable: 0 = no standalone window (config rides sync
 * windows and manual SYNC NOW), otherwise the radio guardrail 15..180 minutes.
 * Before any server config exists the legacy behaviour is kept as a fallback
 * (15 min when not eco store-and-forward, or live poll is on).
 */
class CommandPollWorker(
    appContext: Context,
    params: WorkerParameters,
) : Worker(appContext, params) {

    companion object {
        private const val UNIQUE_NAME = "potaeto_wear_cmd_poll"

        data class SchedulePlan(val intervalMinutes: Int, val changed: Boolean) {
            /** 0 = manual: any enqueued periodic work must be cancelled. */
            val cancels: Boolean get() = intervalMinutes == 0
        }

        /** Same plan pattern as WearSyncWorker, with the radio-interval clamp. */
        fun planSchedule(currentScheduledMinutes: Int, requestedMinutes: Int): SchedulePlan {
            val clamped = WatchConfig.clampRadioInterval(requestedMinutes.toLong())
            return SchedulePlan(clamped, currentScheduledMinutes != clamped)
        }

        /** Coalesce: a sync inside half the poll interval already covered this window. */
        fun shouldSkipForCoalesce(nowMs: Long, lastSyncUtcMs: Long, intervalMinutes: Int): Boolean {
            if (intervalMinutes <= 0 || lastSyncUtcMs <= 0L) return false
            return nowMs - lastSyncUtcMs < intervalMinutes * 60_000L / 2
        }

        /** Battery-saver gate for a standalone radio window. */
        fun isBatterySaverSkip(
            nowMs: Long,
            batteryPct: Int,
            charging: Boolean,
            saverEnabled: Boolean,
            lowPct: Int,
        ): Boolean {
            if (!saverEnabled || charging || batteryPct < 0) return false
            return batteryPct < lowPct
        }

        /** Effective standalone interval: server cfg wins, legacy fallback before first fetch. */
        fun effectiveIntervalMinutes(prefs: Prefs): Int {
            val cfgInterval = prefs.commandPollIntervalMinutes
            if (cfgInterval > 0) return cfgInterval
            if (prefs.cfgRevision > 0) return 0
            return if (prefs.ecoStoreAndForward && !prefs.activePollEnabled) 0 else 15
        }

        fun schedulePeriodic(context: Context) {
            val prefs = Prefs(context)
            schedulePeriodic(context, effectiveIntervalMinutes(prefs))
        }

        fun schedulePeriodic(context: Context, intervalMinutes: Int) {
            val appContext = context.applicationContext
            val prefs = Prefs(appContext)
            val plan = planSchedule(prefs.scheduledCommandPollIntervalMinutes, intervalMinutes)
            val wm = WorkManager.getInstance(appContext)
            if (plan.cancels) {
                wm.cancelUniqueWork(UNIQUE_NAME)
                prefs.scheduledCommandPollIntervalMinutes = 0
                return
            }
            if (plan.changed) {
                wm.cancelUniqueWork(UNIQUE_NAME)
                prefs.scheduledCommandPollIntervalMinutes = plan.intervalMinutes
            }
            // Use NOT_REQUIRED so unvalidated Wi-Fi (common on Wear OS 2 when the
            // clock resets without the companion app) does not block LAN polls;
            // WifiRequester manages bringing Wi-Fi up and tearing it down.
            val constraints = Constraints.Builder()
                .setRequiredNetworkType(NetworkType.NOT_REQUIRED)
                .build()
            val req = PeriodicWorkRequestBuilder<CommandPollWorker>(plan.intervalMinutes.toLong(), TimeUnit.MINUTES)
                .setConstraints(constraints)
                .build()
            wm.enqueueUniquePeriodicWork(UNIQUE_NAME, ExistingPeriodicWorkPolicy.KEEP, req)
        }
    }

    override fun doWork(): Result {
        val prefs = Prefs(applicationContext)
        val interval = effectiveIntervalMinutes(prefs)
        if (interval <= 0 && prefs.ecoStoreAndForward && !prefs.activePollEnabled) {
            return Result.success()
        }
        val cfg = prefs.appliedConfig()
        val bootCount = ClockHealth.bootCount(applicationContext)
        val nowMs = prefs.resolveClockNow(
            System.currentTimeMillis(),
            SystemClock.elapsedRealtime(),
            bootCount,
        ).utcMs
        if (shouldSkipForCoalesce(nowMs, prefs.lastSyncUtcMs, interval)) {
            return Result.success()
        }
        val (battPct, charging) = readBattery()
        if (
            isBatterySaverSkip(
                nowMs = nowMs,
                batteryPct = battPct,
                charging = charging,
                saverEnabled = cfg.batterySaverEnabled,
                lowPct = cfg.batteryLowPct,
            )
        ) {
            return Result.success()
        }
        val baseUrl = prefs.baseUrl ?: return Result.success()
        val token = TokenVault(applicationContext).loadToken() ?: return Result.success()
        return runCatching {
            WifiRequester.withAppropriateNetwork(applicationContext, baseUrl) { opener ->
                val client = UploadClient(
                    baseUrl = baseUrl,
                    token = token,
                    opener = opener,
                    onServerTimeMs = { serverMs ->
                        prefs.recordServerTime(serverMs, SystemClock.elapsedRealtime(), bootCount)
                    },
                )
                Uploader.pollAndExecuteCommands(applicationContext, prefs, client)
                Uploader.fetchAndApplyConfig(applicationContext, prefs, client)
            }
            Result.success()
        }.getOrElse {
            // fetchAndApplyConfig counts its own failures; only count poll failures here.
            if (prefs.cfgLastResult.startsWith("config_fetch_failed").not()) {
                prefs.recordConfigResult("config_poll_failed:${it.javaClass.simpleName}", success = false)
            }
            Result.retry()
        }
    }

    private fun readBattery(): Pair<Int, Boolean> {
        val intent = applicationContext.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        val level = intent?.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) ?: -1
        val scale = intent?.getIntExtra(BatteryManager.EXTRA_SCALE, 100) ?: 100
        val pct = if (level >= 0 && scale > 0) (level * 100) / scale else -1
        val plugged = intent?.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0) ?: 0
        return pct to (plugged != 0)
    }
}

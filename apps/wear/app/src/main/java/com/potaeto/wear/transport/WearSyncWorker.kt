package com.potaeto.wear.transport

import android.content.Context
import android.content.Intent
import androidx.core.content.ContextCompat
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.NetworkType
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import com.potaeto.wear.acquisition.CollectionService
import com.potaeto.wear.acquisition.CollectionState
import java.util.concurrent.TimeUnit

/**
 * Periodic store-and-forward sync worker (15..180 minutes, or none).
 *
 * The default is MANUAL sync (interval 0): no periodic work is enqueued at all and the
 * user syncs from the watch UI. A positive interval can be restored locally or remotely
 * via set_config. Uses [NetworkType.NOT_REQUIRED] so Android triggers the sync window
 * even when Wi-Fi is intentionally idle between syncs; [WifiRequester] activates Wi-Fi
 * only long enough to flush sealed chunks to the server, then immediately releases it.
 */
class WearSyncWorker(
    appContext: Context,
    params: WorkerParameters,
) : Worker(appContext, params) {

    companion object {
        private const val UNIQUE_NAME = "potaeto_wear_periodic_sync"

        data class SchedulePlan(val intervalMinutes: Int, val changed: Boolean) {
            /** 0 = manual: any enqueued periodic work must be cancelled. */
            val cancels: Boolean get() = intervalMinutes == 0
        }

        /**
         * [ExistingPeriodicWorkPolicy.KEEP] never changes the period of already-enqueued
         * work, so an interval change must cancel and re-enqueue explicitly.
         */
        fun planSchedule(currentScheduledMinutes: Int, requestedMinutes: Int): SchedulePlan {
            val clamped = Prefs.clampSyncInterval(requestedMinutes)
            return SchedulePlan(clamped, currentScheduledMinutes != clamped)
        }

        fun schedulePeriodic(context: Context, intervalMinutes: Int) {
            val appContext = context.applicationContext
            val prefs = Prefs(appContext)
            val plan = planSchedule(prefs.scheduledSyncIntervalMinutes, intervalMinutes)
            val wm = WorkManager.getInstance(appContext)
            if (plan.cancels) {
                // 0 = manual: make sure no periodic work or stale countdown is left behind.
                wm.cancelUniqueWork(UNIQUE_NAME)
                prefs.scheduledSyncIntervalMinutes = 0
                prefs.nextSyncUtcMs = 0L
                return
            }
            if (plan.changed) {
                wm.cancelUniqueWork(UNIQUE_NAME)
                prefs.scheduledSyncIntervalMinutes = plan.intervalMinutes
            }
            val constraints = Constraints.Builder()
                .setRequiredNetworkType(NetworkType.NOT_REQUIRED)
                .build()
            val req = PeriodicWorkRequestBuilder<WearSyncWorker>(plan.intervalMinutes.toLong(), TimeUnit.MINUTES)
                .setConstraints(constraints)
                .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 60, TimeUnit.SECONDS)
                .build()
            wm.enqueueUniquePeriodicWork(UNIQUE_NAME, ExistingPeriodicWorkPolicy.KEEP, req)
        }

        fun cancel(context: Context) {
            Prefs(context.applicationContext).scheduledSyncIntervalMinutes = 0
            WorkManager.getInstance(context.applicationContext).cancelUniqueWork(UNIQUE_NAME)
        }
    }

    override fun doWork(): Result {
        val prefs = Prefs(applicationContext)
        // A worker left over from a previous periodic schedule may still run once
        // after the user switched to manual; it must not advertise a next sync.
        if (prefs.syncIntervalMinutes > 0) {
            prefs.nextSyncUtcMs = System.currentTimeMillis() + prefs.syncIntervalMinutes * 60_000L
        } else {
            prefs.nextSyncUtcMs = 0L
        }
        if (CollectionState.snapshot.active) {
            runCatching {
                ContextCompat.startForegroundService(
                    applicationContext,
                    Intent(applicationContext, CollectionService::class.java).apply {
                        action = CollectionService.ACTION_SYNC
                    },
                )
            }
            return Result.success()
        }
        val summary = Uploader.uploadPending(applicationContext)
        return if (summary.error != null && summary.error != "not_paired" && summary.error != "re-pair_needed") {
            Result.retry()
        } else {
            Result.success()
        }
    }
}

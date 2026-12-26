package com.potaeto.wear.transport

import android.content.Context
import android.content.Intent
import androidx.core.content.ContextCompat
import androidx.work.Constraints
import androidx.work.ExistingWorkPolicy
import androidx.work.ForegroundInfo
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.OutOfQuotaPolicy
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import com.potaeto.wear.acquisition.CollectionService
import com.potaeto.wear.acquisition.CollectionState
import com.potaeto.wear.acquisition.WearNotification

/** Pure resume decision, kept Android-free so it can be unit-tested on the JVM. */
object CaptureResumePolicy {
    /**
     * Resume only when capture was wanted and is not already running.
     * After process death the snapshot is inactive, so [Prefs.captureWanted]
     * is the source of truth; a live snapshot means capture already resumed
     * (or never died) and starting again would double-start the collector.
     */
    fun shouldResume(captureWanted: Boolean, active: Boolean): Boolean =
        captureWanted && !active
}

/**
 * Restarts capture after process death killed the eco duty cycle.
 *
 * Enqueued by AlarmReceiver when an eco alarm fires while the in-memory
 * snapshot is inactive but [Prefs.captureWanted] is persisted true. The
 * receiver cannot start the foreground service itself: a cold start on this
 * hardware takes ~20s, far past the 5s startForeground deadline. This worker
 * runs in the already-warm WorkManager process, so the service it starts can
 * meet that deadline. Expedited with a non-expedited fallback when the quota
 * is exhausted; no network constraint, since resume is about capture and
 * radios only matter later at sync time.
 */
class CaptureResumeWorker(
    appContext: Context,
    params: WorkerParameters,
) : Worker(appContext, params) {

    companion object {
        private const val UNIQUE_NAME = "potaeto_capture_resume"

        fun enqueue(context: Context) {
            val appContext = context.applicationContext
            val constraints = Constraints.Builder()
                .setRequiredNetworkType(NetworkType.NOT_REQUIRED)
                .build()
            val request = OneTimeWorkRequestBuilder<CaptureResumeWorker>()
                .setConstraints(constraints)
                .setExpedited(OutOfQuotaPolicy.RUN_AS_NON_EXPEDITED_WORK_REQUEST)
                .build()
            WorkManager.getInstance(appContext)
                .enqueueUniqueWork(UNIQUE_NAME, ExistingWorkPolicy.KEEP, request)
        }

        fun cancel(context: Context) {
            WorkManager.getInstance(context.applicationContext).cancelUniqueWork(UNIQUE_NAME)
        }
    }

    /**
     * Required by WorkManager on API < 31 when a Worker is marked expedited;
     * without this override `setExpedited()` throws IllegalStateException and
     * leaves boot/process-death auto-resume permanently FAILED on Wear OS 2.
     */
    override fun getForegroundInfo(): ForegroundInfo =
        ForegroundInfo(
            WearNotification.NOTIFICATION_ID,
            WearNotification.buildResume(applicationContext),
        )

    override fun doWork(): Result {
        val prefs = Prefs(applicationContext)
        if (!CaptureResumePolicy.shouldResume(prefs.captureWanted, CollectionState.snapshot.active)) {
            return Result.success()
        }
        // Reuse the persisted profile; startCapture still promotes any pending
        // restart-required config (whose profile wins) on entry.
        return runCatching {
            ContextCompat.startForegroundService(
                applicationContext,
                Intent(applicationContext, CollectionService::class.java).apply {
                    action = CollectionService.ACTION_START
                    putExtra(CollectionService.EXTRA_PROFILE, prefs.profile)
                },
            )
            Result.success()
        }.getOrElse { err ->
            // Transient start failures (e.g. system busy) get WorkManager
            // backoff retries; a SecurityException will not fix itself.
            if (err is SecurityException) Result.failure() else Result.retry()
        }
    }
}

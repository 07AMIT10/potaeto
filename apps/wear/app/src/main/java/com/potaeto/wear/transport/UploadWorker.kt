package com.potaeto.wear.transport

import android.content.Context
import androidx.work.Worker
import androidx.work.WorkerParameters

class UploadWorker(
    appContext: Context,
    params: WorkerParameters,
) : Worker(appContext, params) {

    override fun doWork(): Result {
        val summary = Uploader.uploadPending(applicationContext)
        return when {
            summary.error == "re-pair_needed" -> Result.failure()
            summary.remainingChunks > 0 -> Result.retry()
            else -> Result.success()
        }
    }
}

package com.potaeto.wear.acquisition

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import androidx.core.content.ContextCompat
import com.potaeto.wear.transport.CaptureResumePolicy
import com.potaeto.wear.transport.CaptureResumeWorker
import com.potaeto.wear.transport.Prefs

/**
 * Alarm hop for the eco duty cycle (FIFO flush / PPG burst / off-wrist check).
 *
 * These alarms must NOT target CollectionService directly through
 * PendingIntent.getForegroundService: after process death an alarm can start a
 * cold process, and a cold start on this device takes far longer than the 5s
 * startForeground() deadline, so Android kills the process with
 * RemoteServiceException (reproduced on the target Wear OS watch: ~20s cold start).
 *
 * A manifest receiver has no such deadline: it cheaply checks whether capture
 * is actually alive, and only then starts the (already foreground) service.
 * If the process died but capture was wanted, it enqueues CaptureResumeWorker
 * (which runs in a warm process and can meet the deadline) and re-arms the
 * fired alarm so the cadence survives even if the resume keeps failing.
 * Only when capture was intentionally stopped does it drop the alarms.
 */
class AlarmReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent) {
        when (intent.action) {
            CollectionService.ACTION_FIFO_FLUSH,
            CollectionService.ACTION_PPG_BURST,
            CollectionService.ACTION_SOLO_HR_BURST,
            CollectionService.ACTION_WEAR_CHECK,
            -> {
                val active = CollectionState.snapshot.active
                if (CaptureResumePolicy.shouldResume(Prefs(context).captureWanted, active)) {
                    // Process death left the alarm behind but capture is wanted:
                    // hand the restart to WorkManager, never start the service
                    // from here (cold-start deadline), and keep the duty-cycle
                    // cadence alive until the resumed capture re-arms it.
                    CaptureResumeWorker.enqueue(context)
                    CollectionService.rearmEcoAlarm(context, intent.action)
                    return
                }
                if (!active) {
                    // Capture was stopped intentionally: drop the duty-cycle
                    // alarms instead of starting a foreground service.
                    CollectionService.cancelEcoAlarms(context)
                    return
                }
                ContextCompat.startForegroundService(
                    context,
                    Intent(context, CollectionService::class.java).setAction(intent.action),
                )
            }
        }
    }
}

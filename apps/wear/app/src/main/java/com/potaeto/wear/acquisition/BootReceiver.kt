package com.potaeto.wear.acquisition

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import com.potaeto.wear.transport.CaptureResumePolicy
import com.potaeto.wear.transport.CaptureResumeWorker
import com.potaeto.wear.transport.Prefs

/** Pure boot/resume decision, kept Android-free so it can be unit-tested on the JVM. */
object BootResumePolicy {
    const val ACTION_BOOT_COMPLETED = "android.intent.action.BOOT_COMPLETED"
    const val ACTION_MY_PACKAGE_REPLACED = "android.intent.action.MY_PACKAGE_REPLACED"

    /**
     * Resume capture after reboot/update only for the boot actions, and only
     * under the same rule the alarm hop uses: capture was wanted (persisted)
     * and is not already running. When capture was not wanted this is a
     * single prefs read - near-zero cost.
     */
    fun shouldResumeOnBoot(action: String?, captureWanted: Boolean, active: Boolean): Boolean =
        (action == ACTION_BOOT_COMPLETED || action == ACTION_MY_PACKAGE_REPLACED) &&
            CaptureResumePolicy.shouldResume(captureWanted, active)
}

/**
 * Reboots/updates kill the process and every eco alarm with it; without this
 * receiver a capture that was wanted when the watch restarted never resumes
 * (the manifest already declared RECEIVE_BOOT_COMPLETED, but nothing listened).
 *
 * A manifest receiver has no foreground-service start deadline (unlike the
 * direct service start that crashed cold starts on this hardware), so it
 * hands the restart to CaptureResumeWorker - the same warm-process path
 * AlarmReceiver uses after process death - instead of starting the service
 * from here.
 */
class BootReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent) {
        val active = CollectionState.snapshot.active
        if (!BootResumePolicy.shouldResumeOnBoot(intent.action, Prefs(context).captureWanted, active)) {
            return
        }
        CaptureResumeWorker.enqueue(context)
    }
}

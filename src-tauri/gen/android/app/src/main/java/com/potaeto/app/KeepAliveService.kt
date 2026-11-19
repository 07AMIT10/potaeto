package com.potaeto.app

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat

/**
 * Short foreground service that keeps the host process out of the cached bucket
 * while another app covers us (photo picker, share sheet, Home).
 *
 * Reported failure: LMKD killed the host (not the renderer) at
 * `oom_score_adj=900` while the app was backgrounded behind the photo picker.
 * A cached process cannot be protected by `onRenderProcessGone`, so the process
 * importance itself has to change. Promoting the host to a foreground service
 * moves it to the foreground-service adj (~200), which is what this service is
 * for. It does no work: no wakelock, no network, no data, no CPU.
 *
 * Android 14+ (`shortService`) is deliberately used instead of a long-running
 * type: the keep-alive only has to outlive a picker round trip, and the platform
 * caps it at ~3 minutes. [onTimeout] stops the service before the system ANRs
 * the app, at which point a cached host is acceptable again.
 *
 * Threading: every callback runs on the main thread.
 */
class KeepAliveService : Service() {
    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        createChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val notification = buildNotification()
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
                startForeground(
                    NOTIFICATION_ID,
                    notification,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_SHORT_SERVICE,
                )
            } else {
                startForeground(NOTIFICATION_ID, notification)
            }
            Log.i(TAG, "$MARKER foreground")
        } catch (t: Throwable) {
            // Missing type permission, blocked start, or a platform refusal.
            // Give up quietly: the host simply stays cached as it was before.
            Log.w(TAG, "$MARKER startForeground failed: ${t.javaClass.simpleName}", t)
            stopSelf(startId)
            return START_NOT_STICKY
        }
        return START_NOT_STICKY
    }

    /**
     * Android 14 only; Android 15+ calls the two-argument overload. The system
     * does not stop the service for us, and an ANR follows if we ignore it, so
     * both overrides stop cleanly.
     */
    @Deprecated("Superseded by onTimeout(startId: Int, fgsType: Int) on Android 15+")
    override fun onTimeout(startId: Int) {
        Log.w(TAG, "$MARKER short-service timeout")
        stopSelf()
    }

    override fun onTimeout(startId: Int, fgsType: Int) {
        Log.w(TAG, "$MARKER short-service timeout fgsType=$fgsType")
        stopSelf()
    }

    override fun onDestroy() {
        runCatching { stopForeground(STOP_FOREGROUND_REMOVE) }
        Log.i(TAG, "$MARKER stopped")
        super.onDestroy()
    }

    private fun buildNotification(): Notification {
        val launch = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP
        }
        val contentIntent = PendingIntent.getActivity(
            this,
            0,
            launch,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_keepalive)
            .setContentTitle(getString(R.string.keepalive_notification_title))
            .setContentText(getString(R.string.keepalive_notification_text))
            .setContentIntent(contentIntent)
            .setCategory(NotificationCompat.CATEGORY_SERVICE)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setSilent(true)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setShowWhen(false)
            .build()
    }

    private fun createChannel() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
        val manager = getSystemService(NotificationManager::class.java) ?: return
        if (manager.getNotificationChannel(CHANNEL_ID) != null) return
        val channel = NotificationChannel(
            CHANNEL_ID,
            getString(R.string.keepalive_channel_name),
            NotificationManager.IMPORTANCE_LOW,
        ).apply {
            description = getString(R.string.keepalive_channel_description)
            setShowBadge(false)
            enableVibration(false)
            setSound(null, null)
        }
        manager.createNotificationChannel(channel)
    }

    companion object {
        private const val TAG = "PotaetoKeepAlive"

        /** Unique marker for logcat-based verification; keep in sync with the docs. */
        const val MARKER = "POTAETO_KEEPALIVE"

        private const val CHANNEL_ID = "potaeto_keepalive"
        private const val NOTIFICATION_ID = 0x4B41

        /**
         * Starts the keep-alive from a still-visible Activity (see
         * `MainActivity.onPause`). Never throws: an OS refusal
         * (`ForegroundServiceStartNotAllowedException`, an `IllegalStateException`
         * subclass on API 31+) only means the host stays cached.
         */
        fun start(context: Context) {
            val intent = Intent(context, KeepAliveService::class.java)
            try {
                ContextCompat.startForegroundService(context, intent)
                Log.i(TAG, "$MARKER start requested")
            } catch (t: IllegalStateException) {
                Log.w(TAG, "$MARKER start blocked: ${t.javaClass.simpleName}")
            } catch (t: SecurityException) {
                Log.w(TAG, "$MARKER start denied: ${t.javaClass.simpleName}")
            }
        }

        /** Stops the keep-alive; safe to call when nothing is running. */
        fun stop(context: Context) {
            try {
                context.stopService(Intent(context, KeepAliveService::class.java))
            } catch (t: RuntimeException) {
                Log.w(TAG, "$MARKER stop failed: ${t.javaClass.simpleName}")
            }
        }
    }
}

package com.potaeto.movement

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.core.app.NotificationCompat

/**
 * The one low-importance, silent notification that accompanies recording.
 *
 * It is the foreground-service contract and the only way back into the app
 * while a walk runs. Pause/resume/stop are actions on the notification, so the
 * owner never has to unlock the phone to end a walk.
 */
object MovementNotifications {

  const val CHANNEL_ID = "movement_recording"
  const val NOTIFICATION_ID = 0x4D56

  private const val REQUEST_CONTENT = 1
  private const val REQUEST_PAUSE = 2
  private const val REQUEST_RESUME = 3
  private const val REQUEST_STOP = 4

  /** Creates the channel once; safe to call on every service start. */
  fun ensureChannel(context: Context) {
    if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
    val manager = context.getSystemService(NotificationManager::class.java) ?: return
    if (manager.getNotificationChannel(CHANNEL_ID) != null) return
    val channel = NotificationChannel(
      CHANNEL_ID,
      context.getString(R.string.movement_channel_name),
      NotificationManager.IMPORTANCE_LOW,
    ).apply {
      description = context.getString(R.string.movement_channel_description)
      setShowBadge(false)
      enableVibration(false)
      setSound(null, null)
    }
    manager.createNotificationChannel(channel)
  }

  /**
   * Builds the recording notification.
   *
   * @param paused the session is paused but still capturing raw fixes.
   * @param points number of fixes already persisted locally.
   * @param saving a stopped walk is being uploaded; no actions are offered.
   */
  fun build(context: Context, paused: Boolean, points: Long, saving: Boolean): Notification {
    val contentIntent = launchIntent(context)
    val text = when {
      saving -> context.getString(R.string.movement_notification_saving)
      paused -> context.getString(R.string.movement_notification_paused)
      else -> context.resources.getQuantityString(
        R.plurals.movement_notification_points,
        points.coerceAtMost(Int.MAX_VALUE.toLong()).toInt(),
        points,
      )
    }

    val builder = NotificationCompat.Builder(context, CHANNEL_ID)
      .setSmallIcon(R.drawable.ic_movement_notification)
      .setContentTitle(context.getString(R.string.movement_notification_title))
      .setContentText(text)
      .setContentIntent(contentIntent)
      .setCategory(NotificationCompat.CATEGORY_SERVICE)
      .setPriority(NotificationCompat.PRIORITY_LOW)
      .setVisibility(NotificationCompat.VISIBILITY_PRIVATE)
      .setSilent(true)
      .setOngoing(true)
      .setOnlyAlertOnce(true)
      .setShowWhen(false)

    if (!saving && !paused) {
      builder.addAction(
        0,
        context.getString(R.string.movement_action_pause),
        serviceIntent(context, WalkRecorderService.ACTION_PAUSE, REQUEST_PAUSE),
      )
    }
    if (!saving && paused) {
      builder.addAction(
        0,
        context.getString(R.string.movement_action_resume),
        serviceIntent(context, WalkRecorderService.ACTION_RESUME, REQUEST_RESUME),
      )
    }
    if (!saving) {
      builder.addAction(
        0,
        context.getString(R.string.movement_action_stop),
        serviceIntent(context, WalkRecorderService.ACTION_STOP, REQUEST_STOP),
      )
    }
    return builder.build()
  }

  private fun launchIntent(context: Context): PendingIntent {
    val intent = context.packageManager.getLaunchIntentForPackage(context.packageName)
      ?: Intent(
        Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
        Uri.fromParts("package", context.packageName, null),
      )
    intent.flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP
    return PendingIntent.getActivity(
      context,
      REQUEST_CONTENT,
      intent,
      PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
    )
  }

  private fun serviceIntent(context: Context, action: String, requestCode: Int): PendingIntent {
    val intent = Intent(context, WalkRecorderService::class.java).setAction(action)
    return PendingIntent.getService(
      context,
      requestCode,
      intent,
      PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
    )
  }
}

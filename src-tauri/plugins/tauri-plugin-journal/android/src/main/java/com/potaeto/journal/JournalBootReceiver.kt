package com.potaeto.journal

import android.app.AlarmManager
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.util.Log
import androidx.core.app.NotificationCompat
import java.util.Calendar
import java.util.TimeZone

/**
 * Daily-reminder alarm for the journal (spec §9.3), cloned from
 * `BootAndClockReceiver`'s re-arm pattern.
 *
 * `BOOT_COMPLETED` / `MY_PACKAGE_REPLACED` / time changes recreate nothing:
 * alarms are gone after either event, so [JournalPrefs] is the only source of
 * truth. The receiver re-arms the next occurrence from the persisted choice
 * and runs the vault recovery scan, so a rebooted phone reconciles segments
 * before the app is next opened. The reminder action posts one low-key
 * notification and re-arms for the following day.
 */
class JournalBootReceiver : BroadcastReceiver() {

  companion object {
    private const val TAG = "PotaetoJournalBoot"

    /** Custom reminder action; explicit component, so it stays internal. */
    const val ACTION_REMINDER = "com.potaeto.journal.action.REMINDER"

    const val REMINDER_REQUEST = 0x4A52
    private const val NOTIFICATION_ID = 0x4A53
    const val CHANNEL_ID = "journal_reminders"
  }

  override fun onReceive(context: Context, intent: Intent) {
    when (intent.action) {
      ACTION_REMINDER -> {
        Log.i(TAG, "$MARKER reminder fired")
        postReminderNotification(context)
        JournalReminder.schedule(context)
      }
      Intent.ACTION_BOOT_COMPLETED,
      Intent.ACTION_MY_PACKAGE_REPLACED,
      Intent.ACTION_TIME_CHANGED,
      Intent.ACTION_TIMEZONE_CHANGED,
      -> {
        val pending = goAsync()
        try {
          Log.i(TAG, "$MARKER re-arm action=${intent.action}")
          runCatching { JournalStore.get(context).recover() }
            .onFailure { Log.w(TAG, "$MARKER recovery failed: ${it.javaClass.simpleName}") }
          JournalReminder.schedule(context)
        } catch (error: Exception) {
          Log.w(TAG, "$MARKER re-arm failed: ${error.javaClass.simpleName}")
        } finally {
          pending.finish()
        }
      }
    }
  }

  private fun postReminderNotification(context: Context) {
    val notifications =
      context.getSystemService(NotificationManager::class.java) ?: return
    notifications.createNotificationChannel(
      NotificationChannel(CHANNEL_ID, "Journal reminder", NotificationManager.IMPORTANCE_DEFAULT),
    )
    val openApp = context.packageManager.getLaunchIntentForPackage(context.packageName)
    // Same deep link as the Telegram reminder (§10.11): the tap opens the
    // record screen, not just the app home. MainActivity translates the
    // data URI to the #/journal/record hash route.
    openApp?.data = Uri.parse("potaeto://journal/record")
    val contentIntent = openApp?.let { launch ->
      PendingIntent.getActivity(
        context,
        NOTIFICATION_ID,
        launch,
        PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
      )
    }
    val notification = NotificationCompat.Builder(context, CHANNEL_ID)
      .setSmallIcon(android.R.drawable.ic_lock_idle_alarm)
      .setContentTitle("Time for today's journal")
      .setContentText("A few minutes to talk about today — your entry stays on this device until it syncs.")
      .setAutoCancel(true)
      .apply { contentIntent?.let { setContentIntent(it) } }
      .build()
    runCatching { notifications.notify(NOTIFICATION_ID, notification) }
      .onFailure { Log.w(TAG, "$MARKER reminder notification failed: ${it.javaClass.simpleName}") }
  }
}

/**
 * Arms the single daily reminder alarm from [JournalPrefs].
 *
 * Exact when the platform lets us schedule exactly (the user grants the
 * exact-alarm + battery paths during onboarding, spec §10.4); otherwise the
 * inexact `setAndAllowWhileIdle` path still fires in Doze. Scheduling replaces
 * any pending alarm; cancelling removes it.
 */
object JournalReminder {

  private const val TAG = "PotaetoJournalBoot"

  fun schedule(context: Context) {
    val prefs = JournalPrefs.reminder(context) ?: return
    schedule(context, prefs.hour, prefs.minute, prefs.timezone)
  }

  fun schedule(context: Context, hour: Int, minute: Int, timezone: String) {
    val alarms = context.getSystemService(AlarmManager::class.java) ?: return
    val at = nextTriggerMillis(hour, minute, timezone)
    val intent = reminderIntent(context)
    runCatching {
      if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S && alarms.canScheduleExactAlarms()) {
        alarms.setExactAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, at, intent)
      } else {
        alarms.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, at, intent)
      }
    }.onFailure {
      Log.w(TAG, "$MARKER reminder schedule failed: ${it.javaClass.simpleName}")
    }
  }

  fun cancel(context: Context) {
    val alarms = context.getSystemService(AlarmManager::class.java) ?: return
    runCatching { alarms.cancel(reminderIntent(context)) }
  }

  private fun reminderIntent(context: Context): PendingIntent =
    PendingIntent.getBroadcast(
      context,
      JournalBootReceiver.REMINDER_REQUEST,
      Intent(context, JournalBootReceiver::class.java).setAction(JournalBootReceiver.ACTION_REMINDER),
      PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
    )

  /** Next occurrence of `hour:minute` in `timezone` strictly after now. */
  fun nextTriggerMillis(hour: Int, minute: Int, timezone: String, now: Long = System.currentTimeMillis()): Long {
    val zone = if (timezone in TimeZone.getAvailableIDs().toSet()) {
      TimeZone.getTimeZone(timezone)
    } else {
      TimeZone.getDefault()
    }
    val calendar = Calendar.getInstance(zone).apply {
      timeInMillis = now
      set(Calendar.HOUR_OF_DAY, hour)
      set(Calendar.MINUTE, minute)
      set(Calendar.SECOND, 0)
      set(Calendar.MILLISECOND, 0)
      if (timeInMillis <= now) add(Calendar.DAY_OF_YEAR, 1)
    }
    return calendar.timeInMillis
  }
}

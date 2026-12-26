package com.potaeto.journal

import android.content.Context

/** The persisted daily-reminder choice (hour/minute/timezone). */
data class ReminderPrefs(val hour: Int, val minute: Int, val timezone: String)

/**
 * The one persistent reminder preference (spec §9.3).
 *
 * Ordinary `SharedPreferences`, like `MovementPrefs`, so the boot receiver can
 * re-arm the alarm before any WebView, plugin instance, or keystore access
 * exists. Cancelling clears the row; the alarm is never inferred to exist.
 */
object JournalPrefs {
  private const val FILE = "journal_prefs"
  private const val KEY_ENABLED = "reminder_enabled"
  private const val KEY_HOUR = "reminder_hour"
  private const val KEY_MINUTE = "reminder_minute"
  private const val KEY_TIMEZONE = "reminder_timezone"

  fun reminder(context: Context): ReminderPrefs? {
    val prefs = context.applicationContext.getSharedPreferences(FILE, Context.MODE_PRIVATE)
    if (!prefs.getBoolean(KEY_ENABLED, false)) return null
    return ReminderPrefs(
      hour = prefs.getInt(KEY_HOUR, 21),
      minute = prefs.getInt(KEY_MINUTE, 30),
      timezone = prefs.getString(KEY_TIMEZONE, null) ?: java.util.TimeZone.getDefault().id,
    )
  }

  fun setReminder(context: Context, hour: Int, minute: Int, timezone: String) {
    context.applicationContext
      .getSharedPreferences(FILE, Context.MODE_PRIVATE)
      .edit()
      .putBoolean(KEY_ENABLED, true)
      .putInt(KEY_HOUR, hour)
      .putInt(KEY_MINUTE, minute)
      .putString(KEY_TIMEZONE, timezone)
      .apply()
  }

  fun clearReminder(context: Context) {
    context.applicationContext
      .getSharedPreferences(FILE, Context.MODE_PRIVATE)
      .edit()
      .remove(KEY_ENABLED)
      .remove(KEY_HOUR)
      .remove(KEY_MINUTE)
      .remove(KEY_TIMEZONE)
      .apply()
  }
}

package com.potaeto.movement

import android.content.Context

/**
 * The one persistent automatic-detection preference.
 *
 * It lives in ordinary `SharedPreferences` (not the encrypted pair store) so
 * the boot receiver and the 15-minute watchdog can read it before any WebView,
 * plugin instance, or keystore access exists. Turning detection off is the
 * owner's decision and must survive reboots; it is never inferred from the
 * presence of a service.
 */
object MovementPrefs {
  private const val FILE = "movement_prefs"
  private const val KEY_AUTO_DETECT = "auto_detect_enabled"

  fun isAutoDetectEnabled(context: Context): Boolean =
    context.applicationContext
      .getSharedPreferences(FILE, Context.MODE_PRIVATE)
      .getBoolean(KEY_AUTO_DETECT, false)

  fun setAutoDetectEnabled(context: Context, enabled: Boolean) {
    context.applicationContext
      .getSharedPreferences(FILE, Context.MODE_PRIVATE)
      .edit()
      .putBoolean(KEY_AUTO_DETECT, enabled)
      .apply()
  }
}

/**
 * Whether the host Activity is currently visible.
 *
 * Starting or upgrading a `location` foreground service while the app is
 * backgrounded needs `ACCESS_BACKGROUND_LOCATION`; while it is visible it does
 * not. [android.app.Activity] visibility is the only signal that distinguishes
 * those two cases without guessing from process importance.
 */
object MovementVisibility {
  @Volatile
  var isForeground: Boolean = false
    private set

  fun set(context: Context, foreground: Boolean) {
    isForeground = foreground
  }
}

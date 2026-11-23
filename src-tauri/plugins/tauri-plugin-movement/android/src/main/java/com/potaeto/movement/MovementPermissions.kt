package com.potaeto.movement

import android.Manifest
import android.app.Activity
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.PowerManager
import android.provider.Settings
import androidx.core.app.ActivityCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat

/**
 * Permission checks and the two interactive grant flows.
 *
 * Foreground grants (activity recognition, notifications, fine/coarse
 * location) are runtime dialogs. Background location is a separate
 * settings-page grant on Android 10+, so [requestBackground] opens the app's
 * settings screen and the UI re-checks on resume. Battery optimisation is a
 * third settings-page step the app cannot grant itself.
 *
 * Nothing here blocks the archive view: the checklist explains what each grant
 * buys and tap-to-start keeps working with only a while-in-use location grant.
 */
object MovementPermissionFlow {

  /** Request code used by [requestForeground]; no result callback is needed. */
  const val REQUEST_CODE = 4311

  /** Current grants, with fields absent on old API levels reported as granted. */
  fun check(context: Context): MovementPermissions {
    val activityRecognition =
      Build.VERSION.SDK_INT < Build.VERSION_CODES.Q ||
        granted(context, Manifest.permission.ACTIVITY_RECOGNITION)
    val fine = granted(context, Manifest.permission.ACCESS_FINE_LOCATION)
    val coarse = granted(context, Manifest.permission.ACCESS_COARSE_LOCATION)
    val notificationPermission =
      Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU ||
        granted(context, Manifest.permission.POST_NOTIFICATIONS)
    val background =
      if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) {
        // Before Android 10 the while-in-use grant already covers background.
        fine || coarse
      } else {
        granted(context, Manifest.permission.ACCESS_BACKGROUND_LOCATION)
      }
    val powerManager = context.getSystemService(PowerManager::class.java)

    return MovementPermissions(
      activityRecognition = activityRecognition,
      notifications = notificationPermission &&
        NotificationManagerCompat.from(context).areNotificationsEnabled(),
      fineLocation = fine,
      coarseLocation = coarse,
      backgroundLocation = background,
      batteryOptimizationsIgnored =
        powerManager?.isIgnoringBatteryOptimizations(context.packageName) == true,
    )
  }

  /**
   * Opens the runtime dialog for the missing foreground grants.
   *
   * Returns immediately; the caller re-reads [check] after `onResume`/Verify.
   * Asking for fine+coarse together lets Android 12+ show its precise toggle.
   */
  fun requestForeground(activity: Activity) {
    val missing = mutableListOf<String>()
    if (
      Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q &&
      !granted(activity, Manifest.permission.ACTIVITY_RECOGNITION)
    ) {
      missing.add(Manifest.permission.ACTIVITY_RECOGNITION)
    }
    if (
      Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
      !granted(activity, Manifest.permission.POST_NOTIFICATIONS)
    ) {
      missing.add(Manifest.permission.POST_NOTIFICATIONS)
    }
    if (!granted(activity, Manifest.permission.ACCESS_FINE_LOCATION)) {
      missing.add(Manifest.permission.ACCESS_FINE_LOCATION)
      missing.add(Manifest.permission.ACCESS_COARSE_LOCATION)
    }
    if (missing.isEmpty()) return
    ActivityCompat.requestPermissions(activity, missing.toTypedArray(), REQUEST_CODE)
  }

  /**
   * Opens the app's system settings page, where background location is
   * "Location > Allow all the time". API 30+ has no public per-permission
   * settings intent, so the app details page is the honest target.
   */
  fun requestBackground(context: Context) {
    open(context, Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, packageUri(context)))
  }

  /** Opens the system battery-optimisation list (no special permission needed). */
  fun openBatterySettings(context: Context) {
    open(context, Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
  }

  private fun open(context: Context, intent: Intent) {
    if (context !is Activity) intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
    runCatching { context.startActivity(intent) }
  }

  private fun packageUri(context: Context): Uri =
    Uri.fromParts("package", context.packageName, null)

  private fun granted(context: Context, permission: String): Boolean =
    ContextCompat.checkSelfPermission(context, permission) == PackageManager.PERMISSION_GRANTED
}

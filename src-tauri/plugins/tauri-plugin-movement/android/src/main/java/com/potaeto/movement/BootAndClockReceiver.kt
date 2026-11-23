package com.potaeto.movement

import android.app.AlarmManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.SystemClock
import android.util.Log
import org.json.JSONObject

/**
 * Re-arms the walk watcher across reboots and clock changes, and owns the
 * 15-minute watchdog.
 *
 * `BOOT_COMPLETED` and `MY_PACKAGE_REPLACED` both recreate nothing: services
 * and alarms are gone after either event, so the preference is the only source
 * of truth. `TIME_SET` / `TIMEZONE_CHANGED` are also foreground-service start
 * exemptions, so they take the same path; no stored timestamp is rewritten.
 *
 * An open session is resumed only when background location is granted — GPS
 * cannot legally start while backgrounded without it. Otherwise the session is
 * finalised as it stands (the server's candidate path) instead of being left
 * open forever.
 *
 * The watchdog is a plain `setAndAllowWhileIdle` alarm: it fires in Doze and
 * needs no special access. Cache-clearing or force-stops still defeat it; that
 * limitation is documented rather than fought.
 */
class BootAndClockReceiver : BroadcastReceiver() {

  companion object {
    private const val TAG = "PotaetoMovementBoot"

    /** Custom watchdog action; explicit component, so it stays internal. */
    const val ACTION_WATCHDOG = "com.potaeto.movement.action.WATCHDOG"

    private const val WATCHDOG_REQUEST = 0x4D57
    const val WATCHDOG_INTERVAL_MS = 15L * 60L * 1_000L

    /** PendingIntent used by the service to schedule the next watchdog. */
    fun watchdogIntent(context: Context): PendingIntent =
      PendingIntent.getBroadcast(
        context,
        WATCHDOG_REQUEST,
        Intent(context, BootAndClockReceiver::class.java).setAction(ACTION_WATCHDOG),
        PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
      )

    /** Schedules the next 15-minute check; replaces any pending one. */
    fun scheduleWatchdog(context: Context) {
      val alarms = context.getSystemService(AlarmManager::class.java) ?: return
      val at = SystemClock.elapsedRealtime() + WATCHDOG_INTERVAL_MS
      runCatching {
        alarms.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, at, watchdogIntent(context))
      }.onFailure {
        Log.w(TAG, "$MARKER watchdog schedule failed: ${it.javaClass.simpleName}")
      }
    }

    fun cancelWatchdog(context: Context) {
      val alarms = context.getSystemService(AlarmManager::class.java) ?: return
      runCatching { alarms.cancel(watchdogIntent(context)) }
    }
  }

  override fun onReceive(context: Context, intent: Intent) {
    when (intent.action) {
      ACTION_WATCHDOG -> {
        if (!MovementPrefs.isAutoDetectEnabled(context)) {
          Log.i(TAG, "$MARKER watchdog ignored; detection disabled")
          return
        }
        Log.i(TAG, "$MARKER watchdog fired")
        // Re-arm the chain before attempting the FGS start. A refused start
        // (background-start restriction, sleeping bucket) stops ensureArmed,
        // but the next 15-minute check must still exist.
        scheduleWatchdog(context)
        ensureArmed(context)
      }
      Intent.ACTION_BOOT_COMPLETED,
      Intent.ACTION_MY_PACKAGE_REPLACED,
      Intent.ACTION_TIME_CHANGED,
      Intent.ACTION_TIMEZONE_CHANGED,
      -> {
        val pending = goAsync()
        try {
          Log.i(TAG, "$MARKER re-arm action=${intent.action}")
          reconcile(context)
        } catch (error: Exception) {
          Log.w(TAG, "$MARKER re-arm failed: ${error.javaClass.simpleName}")
        } finally {
          pending.finish()
        }
      }
    }
  }

  private fun reconcile(context: Context) {
    val armed = MovementPrefs.isAutoDetectEnabled(context)
    val grants = MovementPermissionFlow.check(context)
    val store = MovementStore.get(context)
    val open = store.latestResumable()

    if (open != null) {
      val automatic = open.source == MovementStore.SOURCE_AUTO
      when {
        automatic && !armed -> finalize(context, open, "auto_disabled")
        !grants.backgroundLocation -> finalize(context, open, "reboot_no_background_location")
        automatic -> ensureArmed(context)
        else -> {
          // A tap walk is explicit intent, so it resumes even when automatic
          // detection is off. Starting it must not enable the watcher.
          runCatching { WalkRecorderService.start(context, open.id) }.onFailure {
            Log.w(TAG, "$MARKER tap resume refused: ${it.javaClass.simpleName}")
          }
        }
      }
      return
    }
    if (armed) ensureArmed(context)
  }

  private fun finalize(context: Context, session: StoredSession, reason: String) {
    val automatic = session.source == MovementStore.SOURCE_AUTO
    val kind = if (automatic) "auto_end" else "stop"
    val payload = JSONObject()
      .put("reason", reason)
      .put("resumed", false)
    Log.i(TAG, "$MARKER finalizing session=${session.id} reason=$reason")
    MovementStore.get(context).addEvent(session.id, kind, payload.toString())
    MovementStore.get(context).markState(session.id, MovementStore.STATE_COMPLETE)
    Uploader.enqueue(context.applicationContext, session.id)
  }

  private fun ensureArmed(context: Context) {
    if (!MovementPermissionFlow.check(context).activityRecognition) {
      Log.w(TAG, "$MARKER activity recognition missing; watcher stays off")
      return
    }
    runCatching { WalkRecorderService.arm(context) }.onFailure {
      // A background FGS start can still be refused on some OEM builds; the
      // next visible launch or watchdog retries. Nothing else can force it.
      Log.w(TAG, "$MARKER arm start refused: ${it.javaClass.simpleName}")
    }
  }
}

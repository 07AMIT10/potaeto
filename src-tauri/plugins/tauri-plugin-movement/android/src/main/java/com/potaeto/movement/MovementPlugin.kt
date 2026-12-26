package com.potaeto.movement

import android.app.Activity
import android.content.Intent
import android.os.SystemClock
import android.provider.Settings
import android.util.Log
import android.webkit.WebView
import app.tauri.annotation.Command
import app.tauri.annotation.InvokeArg
import app.tauri.annotation.TauriPlugin
import app.tauri.plugin.Invoke
import app.tauri.plugin.Plugin
import java.security.SecureRandom

/** Name of the plugin event used by `addPluginListener('movement', 'state')`. */
const val MOVEMENT_STATE_EVENT = "state"

/** Name of the plugin event used by `addPluginListener('movement', 'position')`. */
const val MOVEMENT_POSITION_EVENT = "position"

/** Payload of `plugin:movement|configure`. */
@InvokeArg
class ConfigureArgs {
  var baseUrl: String = ""
  var token: String = ""
}

/** Payload of `plugin:movement|open_system_settings`. */
@InvokeArg
class OpenSettingsArgs {
  /** `background_location`, `battery`, or anything else for app settings. */
  var target: String = "app"
}

/**
 * Snapshot returned by every mutating command and pushed on the `state` event.
 *
 * Property names are the JSON keys (Jackson is configured with field
 * visibility), matching the Rust `MovementState` and the frontend contract.
 */
class MovementState(
  var armed: Boolean = false,
  var recording: Boolean = false,
  var sessionId: String? = null,
  var startedAt: Long? = null,
  var points: Long = 0,
  var error: String? = null
)

/**
 * A single live GPS fix pushed on the `position` event.
 *
 * Property names are the wire keys (Jackson field visibility), matching the
 * frontend `MovementPosition` contract. Optional fields stay null when the
 * platform did not report them; no value is ever fabricated.
 */
class MovementPosition(
  var sessionId: String = "",
  var seq: Long = 0L,
  var tMs: Long = 0L,
  var lat: Double = 0.0,
  var lon: Double = 0.0,
  var eleM: Double? = null,
  var speedMps: Double? = null,
  var headingDeg: Double? = null,
  var accuracyM: Double? = null,
)

/**
 * Runtime permission grants reported by `requestPermissions`.
 *
 * Matches the Rust `MovementPermissions` and the frontend contract.
 */
class MovementPermissions(
  var activityRecognition: Boolean = false,
  var notifications: Boolean = false,
  var fineLocation: Boolean = false,
  var coarseLocation: Boolean = false,
  var backgroundLocation: Boolean = false,
  var batteryOptimizationsIgnored: Boolean = false
)

/**
 * Tauri plugin entry point. The Rust bridge (`register_android_plugin`)
 * instantiates it with the host activity and forwards every `plugin:movement|*`
 * invocation here.
 *
 * The recorder itself lives in [WalkRecorderService]; this class only owns the
 * session anchor (written before the first fix), the encrypted upload config,
 * and the permission flows. Recorder state is read back from [MovementStore],
 * so it survives a WebView or plugin recreation.
 */
@TauriPlugin
class MovementPlugin(private val activity: Activity) : Plugin(activity) {

  companion object {
    private const val TAG = "PotaetoMovementPlugin"

    @Volatile
    private var instance: MovementPlugin? = null

    private val random = SecureRandom()

    /**
     * Automatic capture is armed.
     *
     * Lives on the companion so the foreground service can preserve it in
     * `state` events even when it emits without an attached session (Task 14
     * turns this into the real watcher flag).
     */
    @Volatile
    var armed: Boolean = false
      private set

    /** Sets the armed flag; kept for the service/snapshot pair. */
    @JvmStatic
    fun setArmed(value: Boolean) {
      armed = value
    }

    /**
     * Pushes a snapshot to every JS listener of the `state` event.
     *
     * Silently drops the snapshot when the webview has not loaded the plugin
     * yet; the frontend calls `get_state` on attach.
     */
    @JvmStatic
    fun emitState(state: MovementState) {
      instance?.triggerObject(MOVEMENT_STATE_EVENT, state)
    }

    /**
     * Pushes a live fix to every JS listener of the `position` event.
     *
     * Like [emitState], the fix is silently dropped when no webview has loaded
     * the plugin yet; the live view backfills from the core on attach.
     */
    @JvmStatic
    fun emitPosition(position: MovementPosition) {
      instance?.triggerObject(MOVEMENT_POSITION_EVENT, position)
    }

    /** Server-compatible lower-case id: `act_` + 24 hex characters. */
    fun newSessionId(): String {
      val bytes = ByteArray(12)
      random.nextBytes(bytes)
      return "act_" + bytes.joinToString("") {
        (it.toInt() and 0xff).toString(16).padStart(2, '0')
      }
    }
  }

  private var lastError: String? = null

  override fun load(webView: WebView) {
    instance = this
    super.load(webView)
    // The preference, not the in-memory flag, survives process death and boot.
    setArmed(MovementPrefs.isAutoDetectEnabled(activity))
    // App launch after process death: re-arm the watcher, resume a fresh open
    // session, finalise a stale one, and retry any upload the last run left.
    runCatching {
      if (armed) {
        WalkRecorderService.arm(activity)
      } else {
        val resumable = WalkRecorderService.recover(activity)
        if (resumable != null && !WalkRecorderService.isActive) {
          WalkRecorderService.start(activity, resumable)
        }
      }
      Uploader.enqueuePending(activity)
    }.onFailure {
      Log.w(TAG, "$MARKER recovery failed: ${it.javaClass.simpleName}")
    }
  }

  override fun onDestroy() {
    if (instance === this) {
      instance = null
    }
    super.onDestroy()
  }

  /**
   * Reads recorder state from SQLite (not from memory), so a recreated WebView
   * still sees the walk that is being recorded by the service.
   */
  private fun snapshot(recordingOverride: Boolean? = null): MovementState {
    val store = MovementStore.get(activity)
    val open = store.latestResumable()
    val id = open?.id
    return MovementState(
      armed = armed,
      recording = recordingOverride ?: (open?.state == MovementStore.STATE_OPEN),
      sessionId = id,
      startedAt = open?.startedWall,
      points = if (id != null) store.pointCount(id) else 0L,
      error = lastError,
    )
  }

  private fun emit() {
    emitState(snapshot())
  }

  private fun respond(invoke: Invoke, block: () -> MovementState) {
    runCatching { invoke.resolveObject(block()) }
      .onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  /** Validates and persists the core URL + device token for background uploads. */
  @Command
  fun configure(invoke: Invoke) {
    runCatching {
      val args = invoke.parseArgs(ConfigureArgs::class.java)
      MovementConfig(activity).save(args.baseUrl, args.token)
      lastError = null
      invoke.resolveObject(snapshot())
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  @Command
  fun arm(invoke: Invoke) {
    runCatching {
      val grants = MovementPermissionFlow.check(activity)
      require(grants.activityRecognition) {
        "movement: activity recognition is required for automatic walk detection"
      }
      MovementPrefs.setAutoDetectEnabled(activity, true)
      setArmed(true)
      // Started from a visible activity, which is the reliable foreground-service
      // path on aggressive OEM builds. The service writes the armed notification and watchdog.
      WalkRecorderService.arm(activity)
      lastError = null
      emit()
      invoke.resolveObject(snapshot())
    }.onFailure { error ->
      lastError = error.message
      invoke.reject(error.message ?: error.toString())
    }
  }

  @Command
  fun disarm(invoke: Invoke) = respond(invoke) {
    MovementPrefs.setAutoDetectEnabled(activity, false)
    setArmed(false)
    WalkRecorderService.disarm(activity)
    emit()
    snapshot()
  }

  /**
   * Starts a tap session: persist the anchor, then ask the service for fixes.
   *
   * If a resumable row already exists (the owner reopened the app after the
   * service was killed) it is resumed instead of starting a second session.
   */
  @Command
  fun start(invoke: Invoke) {
    runCatching {
      val grants = MovementPermissionFlow.check(activity)
      require(grants.fineLocation || grants.coarseLocation) {
        "movement: location permission is required to record"
      }
      val store = MovementStore.get(activity)
      val existing = store.latestResumable()
      val sessionId = existing?.id ?: newSessionId()
      if (existing == null) {
        store.openSession(sessionId, System.currentTimeMillis(), SystemClock.elapsedRealtimeNanos())
      }
      WalkRecorderService.start(activity, sessionId)
      if (existing?.state == MovementStore.STATE_PAUSED) {
        WalkRecorderService.request(activity, WalkRecorderService.ACTION_RESUME)
      }
      lastError = null
      invoke.resolveObject(snapshot(recordingOverride = true))
    }.onFailure { error ->
      lastError = error.message
      invoke.reject(error.message ?: error.toString())
    }
  }

  @Command
  fun stop(invoke: Invoke) = respond(invoke) {
    val open = MovementStore.get(activity).latestResumable()
    if (open != null) {
      if (WalkRecorderService.isActive) {
        WalkRecorderService.request(activity, WalkRecorderService.ACTION_STOP)
      } else {
        WalkRecorderService.finalizeOrphan(activity, open.id)
      }
    }
    snapshot(recordingOverride = false)
  }

  @Command
  fun pause(invoke: Invoke) = respond(invoke) {
    val open = MovementStore.get(activity).latestResumable()
    if (open != null) {
      WalkRecorderService.request(activity, WalkRecorderService.ACTION_PAUSE)
    }
    snapshot(recordingOverride = false)
  }

  @Command
  fun resume(invoke: Invoke) = respond(invoke) {
    val open = MovementStore.get(activity).latestResumable()
    if (open != null) {
      WalkRecorderService.request(activity, WalkRecorderService.ACTION_RESUME)
    }
    snapshot(recordingOverride = open != null)
  }

  @Command
  fun getState(invoke: Invoke) = respond(invoke) { snapshot() }

  /**
   * Reports current grants without opening a dialog.
   *
   * Used by the setup checklist's Verify button after the owner returns from a
   * system screen.
   */
  @Command
  fun getPermissionGrants(invoke: Invoke) {
    runCatching { invoke.resolveObject(MovementPermissionFlow.check(activity)) }
      .onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  /**
   * Opens the runtime dialog for the missing foreground grants and reports the
   * grants as they stand now; the UI re-checks after the activity resumes.
   */
  @Command
  fun requestForegroundPermissions(invoke: Invoke) {
    runCatching {
      MovementPermissionFlow.requestForeground(activity)
      invoke.resolveObject(MovementPermissionFlow.check(activity))
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  /**
   * Opens a system settings page the app cannot grant itself.
   *
   * `background_location` opens the app's settings page ("Location > Allow all
   * the time"); `battery` opens the battery-optimisation list used for the
   * OEM "Unrestricted" step.
   */
  @Command
  fun openSystemSettings(invoke: Invoke) {
    runCatching {
      val args = invoke.parseArgs(OpenSettingsArgs::class.java)
      when (args.target) {
        "background_location" -> MovementPermissionFlow.requestBackground(activity)
        "battery" -> MovementPermissionFlow.openBatterySettings(activity)
        else -> activity.startActivity(
          Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS).apply {
            data = android.net.Uri.fromParts("package", activity.packageName, null)
          }
        )
      }
      invoke.resolveObject(MovementPermissionFlow.check(activity))
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }
}

package com.potaeto.movement

import android.Manifest
import android.app.Activity
import android.content.pm.PackageManager
import android.os.Build
import android.os.PowerManager
import android.webkit.WebView
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import app.tauri.annotation.Command
import app.tauri.annotation.InvokeArg
import app.tauri.annotation.TauriPlugin
import app.tauri.plugin.Invoke
import app.tauri.plugin.Plugin

/** Name of the plugin event used by `addPluginListener('movement', 'state')`. */
const val MOVEMENT_STATE_EVENT = "state"

/** Payload of `plugin:movement|configure`. */
@InvokeArg
class ConfigureArgs {
  var baseUrl: String = ""
  var token: String = ""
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
 * Tauri plugin entry point. It is instantiated by the Rust bridge
 * (`register_android_plugin`) with the host activity and forwards every
 * `plugin:movement|*` invocation to the capture implementation.
 *
 * **This is a skeleton.** There is no foreground service, no GNSS, no step
 * watcher, no local database, and no uploader yet: the state below lives in
 * memory, resets with the process, and only proves the Rust/Kotlin/JS wiring.
 * The recorder replaces it and owns the real state.
 *
 * `registerListener`/`removeListener` are inherited from [Plugin]; the Rust
 * bridge forwards to them so state snapshots can be pushed to the webview.
 */
@TauriPlugin
class MovementPlugin(private val activity: Activity) : Plugin(activity) {

  companion object {
    @Volatile
    private var instance: MovementPlugin? = null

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
  }

  // In-memory skeleton state, deliberately not persisted.
  private var armed = false
  private var recording = false
  private var sessionId: String? = null
  private var startedAt: Long? = null
  private var points = 0L
  private var lastError: String? = null

  override fun load(webView: WebView) {
    instance = this
    super.load(webView)
  }

  override fun onDestroy() {
    if (instance === this) {
      instance = null
    }
    super.onDestroy()
  }

  private fun snapshot(): MovementState =
    MovementState(armed, recording, sessionId, startedAt, points, lastError)

  private fun emit() {
    emitState(snapshot())
  }

  private fun respond(invoke: Invoke, block: () -> MovementState) {
    runCatching { invoke.resolveObject(block()) }
      .onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  private fun hasPermission(permission: String): Boolean =
    ContextCompat.checkSelfPermission(activity, permission) ==
      PackageManager.PERMISSION_GRANTED

  private fun grants(): MovementPermissions {
    val notificationPermission =
      Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU ||
        hasPermission(Manifest.permission.POST_NOTIFICATIONS)
    val powerManager = activity.getSystemService(PowerManager::class.java)

    return MovementPermissions(
      activityRecognition = hasPermission(Manifest.permission.ACTIVITY_RECOGNITION),
      notifications = notificationPermission &&
        NotificationManagerCompat.from(activity).areNotificationsEnabled(),
      fineLocation = hasPermission(Manifest.permission.ACCESS_FINE_LOCATION),
      coarseLocation = hasPermission(Manifest.permission.ACCESS_COARSE_LOCATION),
      backgroundLocation = hasPermission(Manifest.permission.ACCESS_BACKGROUND_LOCATION),
      batteryOptimizationsIgnored =
        powerManager?.isIgnoringBatteryOptimizations(activity.packageName) == true
    )
  }

  /**
   * Validates the core URL and device token.
   *
   * Task 13 persists the pair in app-private storage for background uploads;
   * the skeleton only checks that both are present.
   */
  @Command
  fun configure(invoke: Invoke) {
    runCatching {
      val args = invoke.parseArgs(ConfigureArgs::class.java)
      require(args.baseUrl.isNotBlank()) { "movement: baseUrl must not be empty" }
      require(args.token.isNotBlank()) { "movement: token must not be empty" }
      invoke.resolveObject(snapshot())
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  @Command
  fun arm(invoke: Invoke) = respond(invoke) {
    armed = true
    lastError = null
    emit()
    snapshot()
  }

  @Command
  fun disarm(invoke: Invoke) = respond(invoke) {
    armed = false
    emit()
    snapshot()
  }

  /**
   * Starts a tap session. The recorder creates the `act_...` id and the local
   * row; the skeleton only flips the in-memory flags.
   */
  @Command
  fun start(invoke: Invoke) = respond(invoke) {
    recording = true
    startedAt = startedAt ?: System.currentTimeMillis()
    lastError = null
    emit()
    snapshot()
  }

  @Command
  fun stop(invoke: Invoke) = respond(invoke) {
    recording = false
    sessionId = null
    startedAt = null
    points = 0L
    emit()
    snapshot()
  }

  /** Pausing never breaks the raw sample stream; it only stops recording. */
  @Command
  fun pause(invoke: Invoke) = respond(invoke) {
    recording = false
    emit()
    snapshot()
  }

  @Command
  fun resume(invoke: Invoke) = respond(invoke) {
    recording = true
    startedAt = startedAt ?: System.currentTimeMillis()
    emit()
    snapshot()
  }

  @Command
  fun getState(invoke: Invoke) = respond(invoke) { snapshot() }

  /**
   * Reports the current grants without opening a permission dialog.
   *
   * `ACCESS_BACKGROUND_LOCATION` needs a separate settings-page grant and the
   * interactive runtime flow belongs to the recorder, so this is read-only.
   */
  @Command
  fun requestPermissions(invoke: Invoke) {
    runCatching { invoke.resolveObject(grants()) }
      .onFailure { invoke.reject(it.message ?: it.toString()) }
  }
}

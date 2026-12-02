package com.potaeto.audiobook

import android.app.Activity
import android.content.Intent
import android.webkit.WebView
import app.tauri.annotation.Command
import app.tauri.annotation.TauriPlugin
import app.tauri.plugin.Invoke
import app.tauri.plugin.Plugin

/**
 * Tauri plugin entry point. It is instantiated by the Rust bridge
 * (`register_android_plugin`) with the host activity and forwards every
 * `plugin:audiobook|*` invocation to the process-wide [AudiobookPlayer].
 *
 * `registerListener`/`removeListener` are inherited from [Plugin]; the Rust
 * bridge forwards to them so state snapshots can be pushed to the webview.
 */
@TauriPlugin
class AudiobookPlugin(private val activity: Activity) : Plugin(activity) {

  companion object {
    /**
     * Intent extra set on the launch intent when it came from the media
     * notification (or a cold start from it): the app should show the player.
     */
    const val OPEN_PLAYER_EXTRA = "open_player"

    /** Plugin event pushed to JS when the notification asked to open the player. */
    const val OPEN_PLAYER_EVENT = "open_player"

    @Volatile
    private var instance: AudiobookPlugin? = null

    /**
     * Pushes a snapshot to every JS listener of the `state` event.
     *
     * Silently drops the snapshot when the webview has not loaded the plugin
     * yet; the frontend calls `initialize`/`get_state` on attach.
     */
    @JvmStatic
    fun emitState(state: AudioState) {
      instance?.triggerObject(AUDIOBOOK_STATE_EVENT, state)
    }
  }

  override fun load(webView: WebView) {
    instance = this
    super.load(webView)
    // Cold start from the media notification: no JS listener exists yet, so
    // only arm the pending flag (no event here); the webview consumes it
    // through `consume_open_player` once it is attached.
    if (activity.intent?.getBooleanExtra(OPEN_PLAYER_EXTRA, false) == true) {
      player().requestOpenPlayer()
    }
  }

  override fun onNewIntent(intent: Intent) {
    super.onNewIntent(intent)
    if (!intent.getBooleanExtra(OPEN_PLAYER_EXTRA, false)) return
    // Warm resume from the media notification: arm the pending flag for the
    // webview and push the event to JS listeners that are already attached.
    // The player singleton exists whenever the notification is up, and a
    // stray tap must not spin up a whole player just to set a flag.
    AudiobookPlayer.peek()?.let { player ->
      player.requestOpenPlayer()
      triggerObject(
        OPEN_PLAYER_EVENT,
        OpenPlayerState(open = true, mediaId = player.snapshot().mediaId),
      )
    }
  }

  private fun player(): AudiobookPlayer = AudiobookPlayer.getInstance(activity)

  /**
   * Starts the media service. Plain `startService` is intentional: the
   * service is promoted to the foreground by media3 once playback starts, and
   * `startForegroundService` would impose a five second deadline that network
   * buffering can exceed.
   */
  private fun ensureService() {
    activity.startService(Intent(activity, AudiobookService::class.java))
  }

  @Command
  fun initialize(invoke: Invoke) {
    runCatching { invoke.resolveObject(player().snapshot()) }
      .onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  @Command
  fun configure(invoke: Invoke) {
    runCatching {
      val args = invoke.parseArgs(ConfigureArgs::class.java)
      invoke.resolveObject(player().configure(args.coreBaseUrl, args.authToken))
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  @Command
  fun play(invoke: Invoke) {
    runCatching {
      val request = invoke.parseArgs(PlayRequest::class.java)
      ensureService()
      invoke.resolveObject(player().play(request))
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  @Command
  fun pause(invoke: Invoke) {
    runCatching { invoke.resolveObject(player().pause()) }
      .onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  @Command
  fun resume(invoke: Invoke) {
    runCatching {
      ensureService()
      invoke.resolveObject(player().resume())
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  @Command
  fun stop(invoke: Invoke) {
    runCatching { invoke.resolveObject(player().stop()) }
      .onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  @Command
  fun seekTo(invoke: Invoke) {
    runCatching {
      val args = invoke.parseArgs(SeekArgs::class.java)
      invoke.resolveObject(player().seekTo(args.positionMs))
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  @Command
  fun setRate(invoke: Invoke) {
    runCatching {
      val args = invoke.parseArgs(RateArgs::class.java)
      invoke.resolveObject(player().setRate(args.rate))
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  @Command
  fun setSleepTimer(invoke: Invoke) {
    runCatching {
      val args = invoke.parseArgs(SleepTimerArgs::class.java)
      player().setSleepTimer(args.durationMs)
      invoke.resolve()
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  @Command
  fun getState(invoke: Invoke) {
    runCatching { invoke.resolveObject(player().snapshot()) }
      .onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  @Command
  fun dispose(invoke: Invoke) {
    runCatching {
      AudiobookPlayer.peek()?.dispose()
      activity.stopService(Intent(activity, AudiobookService::class.java))
      invoke.resolve()
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  @Command
  fun consumeOpenPlayer(invoke: Invoke) {
    runCatching { invoke.resolveObject(player().consumeOpenPlayer()) }
      .onFailure { invoke.reject(it.message ?: it.toString()) }
  }
}

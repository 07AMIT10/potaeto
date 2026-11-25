package com.potaeto.audiobook

import app.tauri.annotation.InvokeArg

/** Name of the plugin event used by `addPluginListener('audiobook', 'state')`. */
const val AUDIOBOOK_STATE_EVENT = "state"

/**
 * Playback status strings. They are the exact literals consumed by the
 * frontend `PlayerStatus` union, so they must not be renamed.
 */
object AudioStatus {
  const val IDLE = "idle"
  const val LOADING = "loading"
  const val PLAYING = "playing"
  const val PAUSED = "paused"
  const val BUFFERING = "buffering"
  const val ENDED = "ended"
  const val ERROR = "error"
}

/** One chapter marker, relative to the start of the recording. */
@InvokeArg
class Chapter {
  var title: String = ""
  var startMs: Long = 0
}

/**
 * Payload of `plugin:audiobook|play`.
 *
 * This mirrors the Rust `PlayRequest` and is parsed straight from the
 * `request` argument (the Rust command unwraps the JS envelope).
 */
@InvokeArg
class PlayRequest {
  var url: String = ""
  var mediaId: String = ""
  var title: String = ""
  var artist: String = ""
  var artworkUrl: String? = null
  var durationMs: Long = 0
  var startPositionMs: Long = 0
  var rate: Double = 1.0
  var isHls: Boolean = false
  /** Chapter the playback was started at, echoed in progress writes. */
  var chapterId: String? = null
  var chapters: List<Chapter> = emptyList()
}

/** Payload of `plugin:audiobook|seek_to`. */
@InvokeArg
class SeekArgs {
  var positionMs: Long = 0
}

/** Payload of `plugin:audiobook|set_rate`. */
@InvokeArg
class RateArgs {
  var rate: Double = 1.0
}

/** Payload of `plugin:audiobook|configure`; `null` values disable progress reporting. */
@InvokeArg
class ConfigureArgs {
  var coreBaseUrl: String? = null
  var authToken: String? = null
}

/** Payload of `plugin:audiobook|set_sleep_timer`; `null` cancels the timer. */
@InvokeArg
class SleepTimerArgs {
  var durationMs: Long? = null
}

/**
 * Snapshot returned by every mutating command and pushed on the `state` event.
 *
 * Property names are the JSON keys (Jackson is configured with field
 * visibility), matching the Rust `AudioState` and the frontend contract.
 */
class AudioState(
  var status: String = AudioStatus.IDLE,
  var isPlaying: Boolean = false,
  var buffering: Boolean = false,
  var positionMs: Long = 0,
  var durationMs: Long = 0,
  var bufferedMs: Long = 0,
  var rate: Double = 1.0,
  var mediaId: String? = null,
  var error: String? = null,
  var sleepTimerEndMs: Long? = null
)

/**
 * Result of `consume_open_player` and payload of the `open_player` event.
 *
 * Tells the webview that the user tapped the media notification (or cold
 * started the app from it) and the player screen should be shown for
 * [mediaId]. Property names are the JSON keys, matching the Rust
 * `OpenPlayerState` and the wire contract.
 */
class OpenPlayerState(
  var open: Boolean = false,
  var mediaId: String? = null
)

package com.potaeto.audiobook

import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import androidx.annotation.OptIn
import androidx.media3.common.AudioAttributes
import androidx.media3.common.C
import androidx.media3.common.MediaItem
import androidx.media3.common.MediaMetadata
import androidx.media3.common.MimeTypes
import androidx.media3.common.PlaybackException
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.session.MediaSession
import kotlin.math.max
import kotlin.math.min

/**
 * Process-wide audiobook player.
 *
 * There is exactly one [ExoPlayer] and one [MediaSession] per process so a
 * webview reload, an activity recreation or a service restart can never start a
 * second audio pipeline. [AudiobookService] attaches the session to its
 * media3 notification, which is what keeps playback alive in the background.
 *
 * Threading: every member is called from the Android main thread. Tauri plugin
 * commands are dispatched on it, ExoPlayer callbacks default to it, and the
 * sleep timer/position ticker use a main-looper [Handler].
 */
@OptIn(UnstableApi::class)
class AudiobookPlayer private constructor(context: Context) {

  companion object {
    private const val PREFS_NAME = "audiobook_player"
    private const val KEY_SLEEP_DEADLINE = "sleep_timer_deadline_ms"
    private const val POSITION_TICK_MS = 1_000L
    private const val SESSION_ID = "potaeto-audiobook"
    private const val MIN_SPEED = 0.5f
    private const val MAX_SPEED = 3.0f

    /**
     * Progress writes from the background service are throttled to this
     * interval; the webview's JS writer covers the fine-grained updates while
     * it is alive.
     */
    private const val PROGRESS_REPORT_INTERVAL_MS = 10_000L

    /** Both the lock-screen buttons and `seekBack()`/`seekForward()` use this. */
    const val SEEK_INCREMENT_MS = 30_000L

    @Volatile
    private var instance: AudiobookPlayer? = null

    /** Returns the singleton, creating it on first use. */
    @JvmStatic
    fun getInstance(context: Context): AudiobookPlayer =
      instance ?: synchronized(this) {
        instance ?: AudiobookPlayer(context.applicationContext).also { instance = it }
      }

    /** Returns the singleton without creating it (used by the service). */
    @JvmStatic
    fun peek(): AudiobookPlayer? = instance
  }

  private val appContext: Context = context.applicationContext
  private val mainHandler = Handler(Looper.getMainLooper())
  private val prefs = appContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

  private var declaredDurationMs: Long = 0L
  private var declaredMediaId: String? = null
  /** Chapter the current item was started at; echoed in progress writes. */
  private var currentChapterId: String? = null
  private var lastError: String? = null
  private var sleepDeadlineMs: Long = 0L
  private var sleepTimerRunnable: Runnable? = null
  private var positionTicker: Runnable? = null

  /**
   * Progress writer installed by [configure]. `null` disables background
   * progress reporting; playback works fine without it.
   */
  private var reporter: ProgressReporter? = null

  /** Wall clock of the last scheduled progress write, for the 10 s throttle. */
  private var lastProgressReportMs: Long = 0L

  /**
   * Set when the user tapped the media notification (or cold-started the app
   * from it) and the player screen should be shown. Consumed by the webview
   * through `consume_open_player`. `@Volatile` because the flag is written
   * from the notification/intent path and read from plugin commands.
   */
  @Volatile
  private var pendingOpenPlayer = false

  /** The one ExoPlayer instance. `WAKE_MODE_LOCAL` needs the WAKE_LOCK permission. */
  val player: ExoPlayer = ExoPlayer.Builder(appContext)
    .setAudioAttributes(
      AudioAttributes.Builder()
        // Spoken word: speech content type + media usage gives the right
        // ducking/pausing behaviour when navigation or calls interrupt.
        .setUsage(C.USAGE_MEDIA)
        .setContentType(C.AUDIO_CONTENT_TYPE_SPEECH)
        .build(),
      /* handleAudioFocus = */ true,
    )
    .setHandleAudioBecomingNoisy(true)
    .setWakeMode(C.WAKE_MODE_LOCAL)
    .setSeekBackIncrementMs(SEEK_INCREMENT_MS)
    .setSeekForwardIncrementMs(SEEK_INCREMENT_MS)
    .build()

  /** MediaSession exposed to the notification, lock screen and Bluetooth. */
  val session: MediaSession = MediaSession.Builder(appContext, player)
    .setId(SESSION_ID)
    .apply { launchPendingIntent()?.let { setSessionActivity(it) } }
    .build()

  private val playerListener = object : Player.Listener {
    override fun onEvents(player: Player, events: Player.Events) {
      // End of the book: record `finished` now, before anything tears the
      // item down (the webview is likely frozen and will never see this).
      if (events.contains(Player.EVENT_PLAYBACK_STATE_CHANGED) &&
        player.playbackState == Player.STATE_ENDED
      ) {
        reportProgress(finished = true)
      }
      emitState()
      updatePositionTicker()
    }

    override fun onPlayerError(error: PlaybackException) {
      lastError = error.message ?: error.errorCodeName
      emitState()
    }
  }

  init {
    player.addListener(playerListener)
    restorePersistedSleepTimer()
  }

  val isPlaying: Boolean
    get() = player.isPlaying

  // ---------------------------------------------------------------------------
  // Commands
  // ---------------------------------------------------------------------------

  /**
   * Replaces the current item and starts playback. The caller (the Kotlin
   * plugin) has already started [AudiobookService], so the notification is
   * created as soon as the player reports `isPlaying`.
   */
  @Synchronized
  fun play(request: PlayRequest): AudioState {
    lastError = null
    declaredDurationMs = max(0L, request.durationMs)
    declaredMediaId = request.mediaId
    // Echoed in background progress writes; blank ids are ignored there.
    currentChapterId = request.chapterId?.takeIf { it.isNotBlank() }
    // Fresh item: the next eligible tick writes immediately.
    lastProgressReportMs = 0L

    player.setMediaItem(buildMediaItem(request), max(0L, request.startPositionMs))
    player.setPlaybackSpeed(clampSpeed(request.rate))
    player.playWhenReady = true
    player.prepare()

    emitState()
    return snapshot()
  }

  /**
   * Installs the background progress writer. Called by the webview once it
   * knows where the core API lives and which token to use; `null` (or blank)
   * values disable reporting. Resolves with the current snapshot.
   */
  fun configure(coreBaseUrl: String?, authToken: String?): AudioState {
    reporter = ProgressReporter.create(coreBaseUrl, authToken)
    return snapshot()
  }

  fun pause(): AudioState {
    player.pause()
    // A background pause may be followed by a frozen webview (or a process
    // kill), so write the position immediately instead of waiting a tick.
    reportProgress()
    emitState()
    return snapshot()
  }

  fun resume(): AudioState {
    player.play()
    emitState()
    return snapshot()
  }

  fun stop(): AudioState {
    // Capture the position before `stop()` tears the item down; when the
    // webview is already frozen this is the last write it will ever see.
    reportProgress()
    player.stop()
    player.clearMediaItems()
    declaredDurationMs = 0L
    declaredMediaId = null
    currentChapterId = null
    lastError = null
    cancelSleepTimer()
    emitState()
    return snapshot()
  }

  fun seekTo(positionMs: Long): AudioState {
    val duration = effectiveDurationMs()
    val target = max(0L, positionMs).let { if (duration > 0L) min(it, duration) else it }
    player.seekTo(target)
    emitState()
    return snapshot()
  }

  fun setRate(rate: Double): AudioState {
    player.setPlaybackSpeed(clampSpeed(rate))
    emitState()
    return snapshot()
  }

  /**
   * Arms (or clears) the sleep timer.
   *
   * The wall-clock deadline is persisted so a service restart within the timer
   * window still pauses at the right time. Passing `null` or a non-positive
   * duration cancels it.
   */
  fun setSleepTimer(durationMs: Long?) {
    cancelSleepTimer()
    if (durationMs == null || durationMs <= 0L) {
      emitState()
      return
    }
    armSleepTimerAt(System.currentTimeMillis() + durationMs)
    emitState()
  }

  /** Releases the native resources; the next `play` creates a fresh player. */
  @Synchronized
  fun dispose() {
    cancelSleepTimer()
    stopPositionTicker()
    player.removeListener(playerListener)
    session.release()
    player.release()
    declaredDurationMs = 0L
    declaredMediaId = null
    lastError = null
    instance = null
  }

  // ---------------------------------------------------------------------------
  // Notification deep link
  // ---------------------------------------------------------------------------

  /** Flags that the player screen should be shown (media notification tap). */
  fun requestOpenPlayer() {
    pendingOpenPlayer = true
  }

  /**
   * Returns and clears the pending "open the player" request. `open` reflects
   * the flag before clearing and `mediaId` is the item the notification was
   * showing, so the webview can navigate there even if playback moved on.
   */
  fun consumeOpenPlayer(): OpenPlayerState =
    OpenPlayerState(
      open = pendingOpenPlayer,
      mediaId = declaredMediaId,
    ).also { pendingOpenPlayer = false }

  /** Current state, safe to call at any time (including when idle). */
  fun snapshot(): AudioState {
    val duration = effectiveDurationMs()
    val rawPosition = player.currentPosition.coerceAtLeast(0L)
    val position = if (duration > 0L) min(rawPosition, duration) else rawPosition
    val buffered = max(0L, player.bufferedPosition)
    val playbackState = player.playbackState

    val status = when {
      lastError != null -> AudioStatus.ERROR
      playbackState == Player.STATE_ENDED -> AudioStatus.ENDED
      playbackState == Player.STATE_BUFFERING -> AudioStatus.BUFFERING
      playbackState == Player.STATE_READY ->
        if (player.isPlaying) AudioStatus.PLAYING else AudioStatus.PAUSED
      player.currentMediaItem != null && player.playWhenReady && !player.isPlaying ->
        AudioStatus.LOADING
      else -> AudioStatus.IDLE
    }

    return AudioState(
      status = status,
      isPlaying = player.isPlaying,
      buffering = playbackState == Player.STATE_BUFFERING,
      positionMs = position,
      durationMs = duration,
      bufferedMs = buffered,
      rate = player.playbackParameters.speed.toDouble(),
      mediaId = declaredMediaId,
      error = lastError,
      sleepTimerEndMs = sleepDeadlineMs.takeIf { it > System.currentTimeMillis() },
    )
  }

  // ---------------------------------------------------------------------------
  // Progress reporting
  // ---------------------------------------------------------------------------

  /**
   * Best-effort final progress write, called by [AudiobookService.onDestroy]
   * before the service tears down: after this the webview is frozen or gone,
   * so no JS writer can save the last seconds of listening time.
   *
   * The write is scheduled asynchronously because network calls must never run
   * on the main thread; that makes it best-effort by definition, and teardown
   * never waits for it. A book that reached its end is still marked finished.
   */
  fun reportFinal() {
    reportProgress(finished = if (player.playbackState == Player.STATE_ENDED) true else null)
  }

  /**
   * Fire-and-forget progress write to the core API. A no-op unless
   * [configure] installed a writer, an item is loaded and the position moved;
   * the HTTP call itself runs on the reporter's worker thread.
   */
  private fun reportProgress(finished: Boolean? = null) {
    val currentReporter = reporter ?: return
    val mediaId = declaredMediaId?.takeIf { it.isNotBlank() } ?: return
    val positionMs = player.currentPosition.coerceAtLeast(0L)
    if (positionMs <= 0L) return
    currentReporter.report(
      assetId = mediaId,
      positionMs = positionMs,
      durationMs = effectiveDurationMs(),
      chapterId = currentChapterId,
      finished = finished,
    )
    lastProgressReportMs = System.currentTimeMillis()
  }

  /**
   * Throttled progress write from the one-second ticker: the webview's JS
   * writer is frozen while the app is backgrounded, so the native service
   * keeps the server informed at most every [PROGRESS_REPORT_INTERVAL_MS].
   */
  private fun maybeReportProgress() {
    val now = System.currentTimeMillis()
    if (lastProgressReportMs != 0L && now - lastProgressReportMs < PROGRESS_REPORT_INTERVAL_MS) {
      return
    }
    reportProgress()
  }

  // ---------------------------------------------------------------------------
  // Internals
  // ---------------------------------------------------------------------------

  private fun buildMediaItem(request: PlayRequest): MediaItem {
    val metadata = MediaMetadata.Builder()
      .setTitle(request.title)
      .setArtist(request.artist)
      .setIsBrowsable(false)
      .setIsPlayable(true)
      // Chapters travel in the metadata extras so controllers (notification,
      // Bluetooth, Android Auto) can read them from the media metadata.
      .setExtras(chaptersExtras(request.chapters))
      .apply {
        request.artworkUrl
          ?.takeIf { it.isNotBlank() }
          ?.let { setArtworkUri(Uri.parse(it)) }
      }
      .build()

    return MediaItem.Builder()
      .setMediaId(request.mediaId)
      .setUri(request.url)
      // HLS must be explicit: ticket URLs have no file extension, so the
      // default media source factory would otherwise pick progressive.
      .setMimeType(if (request.isHls) MimeTypes.APPLICATION_M3U8 else null)
      .setMediaMetadata(metadata)
      .build()
  }

  /** Chapters travel in the media item extras for lock-screen/BT extensions. */
  private fun chaptersExtras(chapters: List<Chapter>): Bundle {
    val items = ArrayList<Bundle>(chapters.size)
    for (chapter in chapters) {
      items.add(
        Bundle().apply {
          putString("title", chapter.title)
          putLong("startMs", chapter.startMs)
        }
      )
    }
    return Bundle().apply {
      putParcelableArrayList("chapters", items)
      putInt("chapterCount", items.size)
    }
  }

  private fun effectiveDurationMs(): Long {
    val reported = player.duration
    return if (reported != C.TIME_UNSET && reported > 0L) reported else declaredDurationMs
  }

  private fun clampSpeed(rate: Double): Float {
    val value = if (rate.isFinite()) rate.toFloat() else 1f
    return min(MAX_SPEED, max(MIN_SPEED, value))
  }

  private fun launchPendingIntent(): PendingIntent? {
    val intent = appContext.packageManager.getLaunchIntentForPackage(appContext.packageName)
      ?: return null
    // The media notification must open the audiobook player, not the home
    // page: the extra tells the app which screen to route to, and SINGLE_TOP
    // reuses the existing task instead of stacking a duplicate activity.
    intent.putExtra(AudiobookPlugin.OPEN_PLAYER_EXTRA, true)
    intent.addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP)
    return PendingIntent.getActivity(
      appContext,
      0,
      intent,
      PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
    )
  }

  private fun emitState() {
    if (Looper.myLooper() != Looper.getMainLooper()) {
      mainHandler.post { AudiobookPlugin.emitState(snapshot()) }
      return
    }
    AudiobookPlugin.emitState(snapshot())
  }

  /** Emits a position update once per second while playing. */
  private fun updatePositionTicker() {
    if (player.isPlaying) {
      if (positionTicker == null) {
        val runnable = object : Runnable {
          override fun run() {
            AudiobookPlugin.emitState(snapshot())
            maybeReportProgress()
            if (player.isPlaying) {
              mainHandler.postDelayed(this, POSITION_TICK_MS)
            } else {
              positionTicker = null
            }
          }
        }
        positionTicker = runnable
        mainHandler.postDelayed(runnable, POSITION_TICK_MS)
      }
    } else {
      stopPositionTicker()
    }
  }

  private fun stopPositionTicker() {
    positionTicker?.let { mainHandler.removeCallbacks(it) }
    positionTicker = null
  }

  private fun armSleepTimerAt(deadlineMs: Long) {
    sleepDeadlineMs = deadlineMs
    prefs.edit().putLong(KEY_SLEEP_DEADLINE, deadlineMs).apply()

    val runnable = Runnable {
      // Another command may have cancelled the timer while this one was queued.
      if (sleepDeadlineMs != deadlineMs) return@Runnable
      sleepTimerRunnable = null
      sleepDeadlineMs = 0L
      clearPersistedSleepTimer()
      player.pause()
      // Background pause (the timer usually fires while the app is frozen):
      // flush the position now, the JS writer will not run again for a while.
      reportProgress()
      emitState()
    }
    sleepTimerRunnable = runnable
    mainHandler.postDelayed(runnable, max(0L, deadlineMs - System.currentTimeMillis()))
  }

  private fun cancelSleepTimer() {
    sleepTimerRunnable?.let { mainHandler.removeCallbacks(it) }
    sleepTimerRunnable = null
    sleepDeadlineMs = 0L
    clearPersistedSleepTimer()
  }

  private fun restorePersistedSleepTimer() {
    val deadline = prefs.getLong(KEY_SLEEP_DEADLINE, 0L)
    if (deadline <= 0L) return
    if (deadline <= System.currentTimeMillis()) {
      clearPersistedSleepTimer()
      return
    }
    armSleepTimerAt(deadline)
  }

  private fun clearPersistedSleepTimer() {
    prefs.edit().remove(KEY_SLEEP_DEADLINE).apply()
  }
}

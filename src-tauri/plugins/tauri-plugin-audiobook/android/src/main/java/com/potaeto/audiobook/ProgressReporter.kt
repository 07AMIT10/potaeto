package com.potaeto.audiobook

import android.net.Uri
import android.util.Log
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.TimeZone
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.RejectedExecutionException
import org.json.JSONObject

/**
 * Best-effort writer for listening progress.
 *
 * The WebView freezes while the app is backgrounded, so the JS-side progress
 * writer stops issuing `PUT /v1/library/progress` calls even though the media
 * service keeps playing (an hour of background listening used to produce zero
 * writes while ExoPlayer kept advancing). The service therefore reports
 * progress from here, using the core API location and auth token installed by
 * `configure` on [AudiobookPlayer].
 *
 * Everything here is deliberately best-effort: reporting must never break or
 * delay playback. The endpoint or token may be unconfigured, the asset id may
 * be blank, the device may be offline, and the process may die mid-write —
 * every failure is swallowed (logged, never thrown) and never surfaces to the
 * caller.
 *
 * No new Gradle dependencies are needed: `HttpURLConnection` is in the
 * standard library and `JSONObject` is part of the Android framework. All work
 * happens on a single daemon worker thread; the caller only enqueues.
 */
class ProgressReporter private constructor(
  private val coreBaseUrl: String,
  private val authToken: String,
) {

  companion object {
    private const val TAG = "AudiobookProgress"

    /** Fail fast on connect, give slow servers time to finish the response. */
    private const val CONNECT_TIMEOUT_MS = 5_000
    private const val READ_TIMEOUT_MS = 10_000

    /**
     * One worker thread per process. HTTP calls must never run on the main
     * thread, a single thread keeps writes ordered, and daemon mode means the
     * thread can never keep the process alive during teardown.
     */
    private val executor: ExecutorService = Executors.newSingleThreadExecutor { runnable ->
      Thread(runnable, "audiobook-progress").apply { isDaemon = true }
    }

    /**
     * Last scheduled position per asset id. The guard makes writes monotonic
     * within the process: a queued write is never overwritten by an older one
     * when pause/stop/ended reports race each other. It survives across
     * [create] calls so re-configuring the reporter cannot rewind it.
     */
    private val lastScheduledMs = ConcurrentHashMap<String, Long>()

    /**
     * Builds a reporter, or `null` when the configuration is incomplete
     * (missing/blank base URL or token). A trailing slash is trimmed so path
     * joins never double it.
     */
    @JvmStatic
    fun create(coreBaseUrl: String?, authToken: String?): ProgressReporter? {
      val base = coreBaseUrl?.trim()?.trimEnd('/').orEmpty()
      val token = authToken?.trim().orEmpty()
      if (base.isEmpty() || token.isEmpty()) return null
      return ProgressReporter(base, token)
    }

    /** ISO-8601 UTC timestamp; built per call because the format is not thread safe. */
    private fun timestamp(): String {
      val format = SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'", Locale.US)
      format.timeZone = TimeZone.getTimeZone("UTC")
      return format.format(Date())
    }

    /** Milliseconds to seconds. Integer ms already yields exact 3-decimal seconds. */
    private fun toSeconds(ms: Long): Double = ms.coerceAtLeast(0L) / 1000.0
  }

  /**
   * Schedules a progress write on the worker thread. Never throws and never
   * blocks the caller.
   *
   * Writes are skipped unless the position is newer than the last scheduled
   * write (monotonic guard) — except for the finished write, which must land
   * even when the position did not move, so a completed book is recorded.
   */
  fun report(
    assetId: String,
    positionMs: Long,
    durationMs: Long,
    chapterId: String?,
    finished: Boolean? = null,
  ) {
    if (assetId.isBlank() || positionMs <= 0L) return
    val last = lastScheduledMs[assetId] ?: 0L
    if (positionMs <= last && finished != true) return
    lastScheduledMs[assetId] = positionMs

    try {
      executor.execute { post(assetId, positionMs, durationMs, chapterId, finished) }
    } catch (rejected: RejectedExecutionException) {
      // The executor was shut down with the process; nothing left to do.
      Log.w(TAG, "progress write dropped (executor rejected)")
    }
  }

  /**
   * Runs on the worker thread: one `PUT` to the core API. Every failure is
   * swallowed; only booleans and status codes are logged, never the token.
   */
  private fun post(
    assetId: String,
    positionMs: Long,
    durationMs: Long,
    chapterId: String?,
    finished: Boolean?,
  ) {
    val body = JSONObject().apply {
      put("position_seconds", toSeconds(positionMs))
      put("duration_seconds", toSeconds(durationMs))
      finished?.let { put("finished", it) }
      chapterId?.takeIf { it.isNotBlank() }?.let { put("chapter_id", it) }
      put("client_updated_at", timestamp())
    }

    var connection: HttpURLConnection? = null
    try {
      // Asset ids are opaque strings; encode them as a path segment.
      val url = URL("$coreBaseUrl/v1/library/progress/${Uri.encode(assetId)}")
      connection = (url.openConnection() as HttpURLConnection).apply {
        requestMethod = "PUT"
        connectTimeout = CONNECT_TIMEOUT_MS
        readTimeout = READ_TIMEOUT_MS
        doOutput = true
        setRequestProperty("Authorization", "Bearer $authToken")
        setRequestProperty("Content-Type", "application/json")
        setRequestProperty("Accept", "application/json")
      }
      connection.outputStream.use { stream ->
        stream.write(body.toString().toByteArray(Charsets.UTF_8))
      }
      val status = connection.responseCode
      if (status in 200..299) {
        Log.d(TAG, "progress write ok ($status)")
      } else {
        Log.w(TAG, "progress write failed ($status)")
      }
    } catch (error: IOException) {
      Log.w(TAG, "progress write failed: ${error.javaClass.simpleName}")
    } catch (error: Exception) {
      Log.w(TAG, "progress write failed: ${error.javaClass.simpleName}")
    } finally {
      connection?.disconnect()
    }
  }
}

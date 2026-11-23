package com.potaeto.movement

import android.content.Context
import android.util.Log
import org.json.JSONArray
import org.json.JSONObject
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.text.SimpleDateFormat
import java.util.Collections
import java.util.Date
import java.util.Locale
import java.util.TimeZone
import java.util.concurrent.Executors

/**
 * Sends a finished walk to the owner's core, then drops the local rows.
 *
 * Wire shape (v1, deliberately uncompressed — the payload is ~100 KB/hour over
 * LAN/Tailscale and gzip is one more failure mode):
 *
 * 1. `POST /v1/movement/sessions` — pending envelope, idempotent on the id.
 *    The reply carries `acked_seq`, which lets a retry after a crash skip
 *    chunks the server already has.
 * 2. `POST /v1/movement/sessions/{id}/points` — chunks of at most 1000 fixes
 *    starting at `from_seq` (`(session_id, seq)` is the idempotency key, so no
 *    header is needed).
 * 3. `POST /v1/movement/sessions/{id}/events` — pause/resume/gap markers.
 * 4. `POST /v1/movement/sessions/{id}/complete` — the server runs the pipeline
 *    and acknowledges the finished session.
 *
 * Local rows are deleted only after step 4 succeeds. A failed upload keeps the
 * completed session and is retried with backoff; [enqueuePending] runs on the
 * next service start or app launch.
 */
object Uploader {

  private const val TAG = "PotaetoMovementUpload"
  private const val MAX_CHUNK_POINTS = 1000
  private const val MAX_ATTEMPTS = 4
  private const val CONNECT_TIMEOUT_MS = 15_000
  private const val READ_TIMEOUT_MS = 20_000

  private val executor = Executors.newSingleThreadExecutor { runnable ->
    Thread(runnable, "movement-upload").apply { isDaemon = true }
  }
  private val inFlight: MutableSet<String> = Collections.synchronizedSet(mutableSetOf())

  /**
   * Queues every completed session that the server has not acknowledged yet.
   * Cheap when there is nothing pending.
   */
  fun enqueuePending(context: Context) {
    val appContext = context.applicationContext
    for (session in MovementStore.get(appContext).pendingCompleted()) {
      enqueue(appContext, session.id)
    }
  }

  /**
   * Queues one session. Duplicate calls while an upload is in flight are
   * dropped; [onDone] still runs so a caller waiting to stop its service is
   * never stuck.
   */
  fun enqueue(context: Context, sessionId: String, onDone: (() -> Unit)? = null) {
    val appContext = context.applicationContext
    if (!inFlight.add(sessionId)) {
      onDone?.invoke()
      return
    }
    executor.execute {
      try {
        upload(appContext, sessionId)
      } catch (error: Exception) {
        Log.w(TAG, "$MARKER upload failed for $sessionId: ${error.javaClass.simpleName}")
      } finally {
        inFlight.remove(sessionId)
        onDone?.invoke()
      }
    }
  }

  private fun upload(context: Context, sessionId: String) {
    val store = MovementStore.get(context)
    val session = store.session(sessionId) ?: return
    if (session.state != MovementStore.STATE_COMPLETE) return
    val config = MovementConfig(context).read()
    if (config == null) {
      Log.w(TAG, "$MARKER no core configured; keeping $sessionId locally")
      return
    }

    var attempt = 0
    while (attempt < MAX_ATTEMPTS) {
      try {
        uploadOnce(context, store, session, config)
        Log.i(TAG, "$MARKER upload acked session=$sessionId")
        return
      } catch (error: UploadHttpException) {
        // 4xx is a client problem (stale pairing, bad payload, missing session).
        // Retrying it only burns the backoff window and hides the real cause.
        if (!error.retryable) {
          Log.w(TAG, "$MARKER upload rejected for $sessionId: ${error.message}")
          return
        }
        attempt += 1
        Log.w(TAG, "$MARKER upload attempt $attempt/$MAX_ATTEMPTS failed: HTTP ${error.status}")
        if (attempt >= MAX_ATTEMPTS) return
        if (!sleepBeforeRetry(attempt)) return
      } catch (error: UploadProtocolException) {
        // Safe to log verbatim: these messages are fixed strings written here,
        // never a server body, token, host, or coordinate.
        attempt += 1
        Log.w(
          TAG,
          "$MARKER upload attempt $attempt/$MAX_ATTEMPTS protocol error: ${error.message}",
        )
        if (attempt >= MAX_ATTEMPTS) return
        if (!sleepBeforeRetry(attempt)) return
      } catch (error: Exception) {
        attempt += 1
        Log.w(
          TAG,
          "$MARKER upload attempt $attempt/$MAX_ATTEMPTS failed: ${error.javaClass.simpleName}",
        )
        if (attempt >= MAX_ATTEMPTS) return
        if (!sleepBeforeRetry(attempt)) return
      }
    }
  }

  /** Backoff between retryable failures (1 s, 2 s, 4 s). */
  private fun sleepBeforeRetry(attempt: Int): Boolean =
    try {
      Thread.sleep(1_000L shl (attempt - 1))
      true
    } catch (interrupted: InterruptedException) {
      Thread.currentThread().interrupt()
      false
    }

  private fun uploadOnce(
    context: Context,
    store: MovementStore,
    session: StoredSession,
    config: MovementUploadConfig,
  ) {
    // 1. Pending envelope. Idempotent: a replay returns the stored acked_seq.
    val envelope = JSONObject().apply {
      put("id", session.id)
      put("started_at", iso(session.startedWall))
      put("kind", "walk")
      put("source", session.source)
      put("tz_offset_min", TimeZone.getDefault().getOffset(session.startedWall) / 60_000)
    }
    val created = post(config, "/v1/movement/sessions", envelope)
    var acked = maxOf(session.ackedSeq, created.optLong("acked_seq", -1L))
    store.setAckedSeq(session.id, acked)

    // 2. Points, oldest unacknowledged sequence first.
    val lastSeq = store.session(session.id)?.lastSeq ?: -1L
    while (acked < lastSeq) {
      val fromSeq = acked + 1
      val chunk = store.pointsFrom(session.id, fromSeq, MAX_CHUNK_POINTS)
      if (chunk.isEmpty()) break
      val payload = JSONObject().apply {
        put("from_seq", fromSeq)
        put("points", JSONArray().also { array ->
          for (point in chunk) {
            array.put(
              JSONObject().apply {
                put("t_ms", point.tWall)
                put("lat", point.lat)
                put("lon", point.lon)
                put("ele_m", point.ele)
                put("accuracy_m", point.accuracy)
                put("speed_mps", point.speed)
                put("elapsed_ns", point.tElapsedNs)
              }
            )
          }
        })
      }
      val reply = post(
        config,
        "/v1/movement/sessions/${session.id}/points",
        payload,
      )
      // Invariant: a successful chunk reply must move the watermark strictly
      // forward (`acked_through > acked`). A missing, equal, or lower value is
      // a broken/regressing server reply; accepting it would make the
      // `while (acked < lastSeq)` loop repost the same chunk forever at network
      // speed and wedge the single upload executor. Treat it as a retryable
      // protocol failure so the bounded retry/backoff path logs and exits.
      if (!reply.has("acked_through") || reply.isNull("acked_through")) {
        throw UploadProtocolException("HTTP 2xx without acked_through")
      }
      val ackedThrough = reply.getLong("acked_through")
      if (ackedThrough <= acked) {
        throw UploadProtocolException("HTTP 2xx did not advance acked_through")
      }
      acked = maxOf(acked, ackedThrough)
      store.setAckedSeq(session.id, acked)
    }

    // 3. Timeline events. Idempotent on the client seq, so a retry is harmless.
    val events = store.events(session.id)
    if (events.isNotEmpty()) {
      val payload = JSONObject().apply {
        put("events", JSONArray().also { array ->
          for (event in events) {
            array.put(
              JSONObject().apply {
                put("seq", event.seq)
                put("t_ms", event.tWall)
                put("kind", event.kind)
                put("payload", runCatching { JSONObject(event.payload) }.getOrElse { JSONObject() })
              }
            )
          }
        })
      }
      post(config, "/v1/movement/sessions/${session.id}/events", payload)
    }

    // 4. Complete. The server validates the count against what it stored.
    // An automatic step-only session has no fixes; its `auto_end` event is the
    // honest end time, so never report the start as the end.
    val endedWall = maxOf(
      store.lastPointWall(session.id) ?: session.startedWall,
      store.lastEventWall(session.id) ?: session.startedWall,
      session.startedWall,
    )
    val pointCount = store.pointCount(session.id)
    val complete = post(
      config,
      "/v1/movement/sessions/${session.id}/complete",
      JSONObject().apply {
        put("ended_at", iso(endedWall))
        put("point_count", pointCount)
      },
    )
    Log.i(TAG, "$MARKER complete status=${complete.optString("status")} points=$pointCount")

    // Acknowledged: the core owns the raw record now.
    store.deleteSession(session.id)
  }

  /**
   * One uncompressed JSON POST.
   *
   * 4xx is surfaced as a non-retryable [UploadHttpException] with a hint that
   * never includes the request body or the token; 5xx stays retryable. The
   * status code is the only server detail that is logged.
   */
  private fun post(
    config: MovementUploadConfig,
    path: String,
    body: JSONObject,
  ): JSONObject {
    val connection = (URL(config.baseUrl + path).openConnection() as HttpURLConnection).apply {
      requestMethod = "POST"
      connectTimeout = CONNECT_TIMEOUT_MS
      readTimeout = READ_TIMEOUT_MS
      doOutput = true
      setRequestProperty("Content-Type", "application/json; charset=utf-8")
      setRequestProperty("Accept", "application/json")
      setRequestProperty("Authorization", "Bearer ${config.token}")
      // No gzip: keep the body readable in proxy logs and avoid a decode path.
      setRequestProperty("Content-Encoding", "identity")
    }
    try {
      connection.outputStream.use { output ->
        output.write(body.toString().toByteArray(Charsets.UTF_8))
      }
      val code = connection.responseCode
      val stream = if (code in 200..299) connection.inputStream else connection.errorStream
      val text = stream?.bufferedReader(Charsets.UTF_8)?.use { it.readText() }.orEmpty()
      if (code !in 200..299) {
        throw httpError(code)
      }
      return if (text.isBlank()) JSONObject() else JSONObject(text)
    } finally {
      connection.disconnect()
    }
  }

  /**
   * Maps a non-2xx status to a message with an actionable hint.
   *
   * The hint is deliberately generic: it never echoes the request body, the
   * bearer token, coordinates, or the session id.
   */
  private fun httpError(code: Int): IOException = when {
    code == 401 || code == 403 ->
      UploadHttpException(code, "HTTP $code: device token rejected; re-pair this device")
    code == 400 || code == 422 ->
      UploadHttpException(code, "HTTP $code: server rejected the payload; check the app version")
    code == 404 ->
      UploadHttpException(code, "HTTP $code: session missing on the server")
    code in 400..499 ->
      UploadHttpException(code, "HTTP $code: request rejected; not retrying")
    code in 500..599 ->
      UploadHttpException(code, "HTTP $code: server error; retrying")
    else -> IOException("HTTP $code")
  }

  /** ISO-8601 UTC with milliseconds; the server parses fractional seconds. */
  private fun iso(epochMillis: Long): String =
    SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'", Locale.US).apply {
      timeZone = TimeZone.getTimeZone("UTC")
    }.format(Date(epochMillis))
}

/**
 * Non-2xx HTTP reply.
 *
 * `retryable` is false for every 4xx: a stale token or an invalid payload will
 * not fix itself, and the UI/owner has to act. 5xx keeps the normal backoff.
 */
class UploadHttpException(
  val status: Int,
  message: String,
) : IOException(message) {
  val retryable: Boolean
    get() = status >= 500
}

/**
 * A 2xx reply that violates the upload protocol (for example a
 * non-advancing `acked_through`).
 *
 * Messages are fixed strings defined in this file, so logging them cannot leak
 * a token, host, session id, or coordinate. The uploader retries a bounded
 * number of times and then leaves the completed rows for the next launch.
 */
class UploadProtocolException(message: String) : IOException(message)

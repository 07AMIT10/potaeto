package com.potaeto.movement

import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.location.Location
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import androidx.core.content.ContextCompat
import org.json.JSONObject

/**
 * The tap recording foreground service.
 *
 * Lifecycle:
 *
 * - [MovementPlugin][com.potaeto.movement.MovementPlugin] persists the session
 *   row **before** calling [start], so the anchor exists even if the process
 *   dies during startup.
 * - Fixes are buffered and written in one transaction every 5 s; a 30 s
 *   heartbeat records that the session is still alive.
 * - Pause and resume are timeline events, never gaps: raw fixes keep landing
 *   while paused, as the design's tap path requires.
 * - [stop][ACTION_STOP] finalises the row, hands it to [Uploader], keeps the
 *   foreground notification up ("Saving your walk…") until the upload returns
 *   or a 60 s guard fires, then stops.
 * - If the process is killed mid-walk the row stays `open` and
 *   [recover] — called on the next launch or sticky restart — resumes the same
 *   session at `last_seq + 1` with a `gps_gap` event. A session older than
 *   [MAX_RESUME_AGE_MS] is finalised instead and uploaded.
 *
 * The service is declared as `health|location`; on API 34+ it starts with both
 * types when activity recognition is granted and with `location` alone
 * otherwise, so a missing sensor grant cannot block tap-to-start.
 */
class WalkRecorderService : Service() {

  companion object {
    private const val TAG = "PotaetoMovementService"

    const val ACTION_START = "com.potaeto.movement.action.START"
    const val ACTION_STOP = "com.potaeto.movement.action.STOP"
    const val ACTION_PAUSE = "com.potaeto.movement.action.PAUSE"
    const val ACTION_RESUME = "com.potaeto.movement.action.RESUME"
    const val EXTRA_SESSION_ID = "session_id"

    /** Flush buffered fixes to SQLite this often. */
    private const val FLUSH_INTERVAL_MS = 5_000L

    /** Refresh the session heartbeat this often. */
    private const val HEARTBEAT_INTERVAL_MS = 30_000L

    /** Force a flush when the buffer reaches this many fixes (~1 minute). */
    private const val MAX_BUFFERED_POINTS = 64

    /** Wait this long for an upload before stopping the service anyway. */
    private const val UPLOAD_GUARD_MS = 60_000L

    /** An open session older than this is finalised instead of resumed. */
    private const val MAX_RESUME_AGE_MS = 6L * 60L * 60L * 1_000L

    /** Set while this process has a live service instance. */
    @Volatile
    var isActive: Boolean = false
      private set

    /** Session id currently owned by the live service, if any. */
    @Volatile
    var activeSessionId: String? = null
      private set

    /** Starts (or resumes) recording for [sessionId]. May throw when blocked. */
    fun start(context: Context, sessionId: String) {
      val intent = Intent(context, WalkRecorderService::class.java)
        .setAction(ACTION_START)
        .putExtra(EXTRA_SESSION_ID, sessionId)
      ContextCompat.startForegroundService(context, intent)
    }

    /** Sends one of [ACTION_STOP]/[ACTION_PAUSE]/[ACTION_RESUME]. */
    fun request(context: Context, action: String) {
      val intent = Intent(context, WalkRecorderService::class.java).setAction(action)
      ContextCompat.startForegroundService(context, intent)
    }

    /**
     * Returns a session that can be resumed, finalising a stale one.
     *
     * Called from the plugin on every app launch and from the sticky restart.
     */
    @Synchronized
    fun recover(context: Context): String? {
      val store = MovementStore.get(context.applicationContext)
      val open = store.latestResumable() ?: return null
      // A long legitimate walk must not be finalised just because the service
      // restarted: measure staleness from the last sign of life (heartbeat or
      // newest fix), never from the session start.
      val lastActivity = maxOf(
        open.heartbeat,
        store.lastPointWall(open.id) ?: open.startedWall,
      )
      val age = System.currentTimeMillis() - lastActivity
      if (age > MAX_RESUME_AGE_MS) {
        Log.i(TAG, "$MARKER finalizing stale session ${open.id}")
        store.addEvent(open.id, "stop", JSONObject().put("reason", "stale").toString())
        store.markState(open.id, MovementStore.STATE_COMPLETE)
        Uploader.enqueue(context.applicationContext, open.id)
        return null
      }
      // A clock jump backwards must not mark a live walk stale forever.
      if (age < 0) {
        Log.w(TAG, "$MARKER session ${open.id} has a future heartbeat; keeping it")
      }
      return open.id
    }

    /**
     * Finalises a session when no service instance is alive (for example the
     * OS killed it and the owner pressed Stop after reopening the app).
     *
     * [onDone] runs after the upload attempt so a caller that needs to stop its
     * foreground service is not left waiting; the pending rows survive a
     * failure either way.
     */
    fun finalizeOrphan(context: Context, sessionId: String, onDone: (() -> Unit)? = null) {
      val store = MovementStore.get(context.applicationContext)
      val stored = store.session(sessionId)
      if (stored == null) {
        onDone?.invoke()
        return
      }
      if (stored.state == MovementStore.STATE_COMPLETE) {
        Uploader.enqueue(context.applicationContext, sessionId, onDone)
        return
      }
      store.addEvent(sessionId, "stop", JSONObject().put("reason", "orphan").toString())
      store.markState(sessionId, MovementStore.STATE_COMPLETE)
      Uploader.enqueue(context.applicationContext, sessionId, onDone)
    }
  }

  private val handler = Handler(Looper.getMainLooper())
  private var sessionId: String? = null
  private var startedWall: Long = 0L
  private var paused = false
  private var nextSeq = 0L
  private var buffer = mutableListOf<StoredPoint>()
  private var locationSource: LocationSource? = null
  private var promoted = false
  private var gapOpen = false

  private val flushRunnable = object : Runnable {
    override fun run() {
      flush()
      if (sessionId != null) handler.postDelayed(this, FLUSH_INTERVAL_MS)
    }
  }

  private val heartbeatRunnable = object : Runnable {
    override fun run() {
      val id = sessionId
      if (id != null) {
        MovementStore.get(this@WalkRecorderService).markState(
          id,
          if (paused) MovementStore.STATE_PAUSED else MovementStore.STATE_OPEN,
        )
      }
      if (id != null) handler.postDelayed(this, HEARTBEAT_INTERVAL_MS)
    }
  }

  private val uploadGuard = Runnable { stopSafely() }

  override fun onBind(intent: Intent?): IBinder? = null

  override fun onCreate() {
    super.onCreate()
    isActive = true
    MovementNotifications.ensureChannel(this)
    // Clear the startForegroundService deadline before anything else can fail.
    promoteToForeground(saving = false)
    // Resend anything a previous run left behind while the process is alive.
    Uploader.enqueuePending(this)
  }

  override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
    if (!promoted) {
      promoteToForeground(saving = false)
    }
    if (!promoted) {
      stopSelf(startId)
      return START_NOT_STICKY
    }

    when (intent?.action) {
      ACTION_STOP -> stopRecording()
      ACTION_PAUSE -> pauseRecording()
      ACTION_RESUME -> resumeRecording()
      else -> {
        val requested = intent?.getStringExtra(EXTRA_SESSION_ID)
        attach(requested ?: recover(this))
      }
    }
    // A stop/pause intent is a one-shot command: do not resurrect a finished
    // walk when the system later recreates the process. The recording start
    // path keeps START_STICKY so an OS kill is resumed mid-walk.
    return when (intent?.action) {
      ACTION_STOP, ACTION_PAUSE -> START_NOT_STICKY
      else -> START_STICKY
    }
  }

  private fun attach(requestedId: String?) {
    val id = requestedId?.takeIf { it.isNotBlank() } ?: recover(this)
    if (id == null) {
      Log.w(TAG, "$MARKER no open session to record")
      stopSafely()
      return
    }
    if (id == activeSessionId && locationSource != null) return

    val store = MovementStore.get(this)
    val stored = store.session(id)
    if (stored == null || stored.state == MovementStore.STATE_COMPLETE) {
      Log.w(TAG, "$MARKER session $id is not open")
      stopSafely()
      return
    }

    sessionId = id
    activeSessionId = id
    startedWall = stored.startedWall
    paused = stored.state == MovementStore.STATE_PAUSED
    nextSeq = store.nextSeq(id)
    buffer = mutableListOf()

    if (stored.lastSeq >= 0) {
      // This process did not write those fixes: the previous one died or was
      // frozen. Re-anchor the monotonic timeline instead of pretending it
      // never broke.
      store.addEvent(id, "gps_gap", JSONObject().put("reason", "process_restart").toString())
      store.markState(id, if (paused) MovementStore.STATE_PAUSED else MovementStore.STATE_OPEN)
    } else {
      store.addEvent(id, "start")
    }

    val source = LocationSource(
      this,
      onFix = ::onFix,
      onError = ::onLocationError,
    )
    locationSource = source
    try {
      source.start()
    } catch (denied: SecurityException) {
      Log.w(TAG, "$MARKER location permission missing")
      locationSource = null
      sessionId = null
      activeSessionId = null
      stopSafely()
      return
    }

    handler.removeCallbacks(flushRunnable)
    handler.removeCallbacks(heartbeatRunnable)
    handler.postDelayed(flushRunnable, FLUSH_INTERVAL_MS)
    handler.postDelayed(heartbeatRunnable, HEARTBEAT_INTERVAL_MS)
    Log.i(TAG, "$MARKER recording session=$id paused=$paused")
    updateNotification(saving = false)
    emitState()
  }

  private fun onFix(location: Location) {
    val id = sessionId ?: return
    if (gapOpen) {
      gapOpen = false
      MovementStore.get(this).addEvent(id, "gps_gap", JSONObject().put("reason", "fixes_resumed").toString())
    }
    val elapsed = if (location.elapsedRealtimeNanos > 0L) {
      location.elapsedRealtimeNanos
    } else {
      SystemClock.elapsedRealtimeNanos()
    }
    buffer.add(
      StoredPoint(
        seq = nextSeq++,
        tWall = System.currentTimeMillis(),
        tElapsedNs = elapsed,
        lat = location.latitude,
        lon = location.longitude,
        ele = if (location.hasAltitude()) location.altitude else null,
        accuracy = if (location.hasAccuracy()) location.accuracy.toDouble() else null,
        speed = if (location.hasSpeed()) location.speed.toDouble() else null,
      )
    )
    if (buffer.size >= MAX_BUFFERED_POINTS) flush()
  }

  private fun onLocationError(reason: String) {
    Log.w(TAG, "$MARKER location error=$reason")
    val id = sessionId ?: return
    if (gapOpen) return
    gapOpen = true
    MovementStore.get(this).addEvent(id, "gps_gap", JSONObject().put("reason", reason).toString())
  }

  /** Writes the buffered fixes and refreshes the notification/progress. */
  private fun flush() {
    val id = sessionId ?: return
    if (buffer.isEmpty()) return
    val batch = buffer
    buffer = mutableListOf()
    MovementStore.get(this).insertPoints(id, batch)
    Log.i(TAG, "$MARKER flushed points=${batch.size} last_seq=${batch.last().seq}")
    updateNotification(saving = false)
    emitState()
  }

  private fun pauseRecording() {
    if (sessionId == null) attach(recover(this))
    val id = sessionId ?: return
    if (paused) return
    flush()
    paused = true
    MovementStore.get(this).addEvent(id, "pause")
    MovementStore.get(this).markState(id, MovementStore.STATE_PAUSED)
    updateNotification(saving = false)
    emitState()
  }

  private fun resumeRecording() {
    if (sessionId == null) attach(recover(this))
    val id = sessionId ?: return
    if (!paused) return
    flush()
    paused = false
    MovementStore.get(this).addEvent(id, "resume")
    MovementStore.get(this).markState(id, MovementStore.STATE_OPEN)
    updateNotification(saving = false)
    emitState()
  }

  /** Finalises the walk, uploads it, and stops once the server acknowledges. */
  private fun stopRecording() {
    val id = sessionId
    if (id == null) {
      // The notification's Stop action can recreate this service after the
      // process died, with no ACTION_START and therefore no attached session.
      // If an open row exists, finalise it exactly like MovementPlugin.stop
      // does; otherwise the tap would silently do nothing and the walk would
      // keep waiting for the next app launch.
      val orphan = recover(this)
      if (orphan == null) {
        Log.w(TAG, "$MARKER stop with no open session")
        stopSafely()
        return
      }
      Log.i(TAG, "$MARKER finalizing orphan from stop action session=$orphan")
      runCatching { locationSource?.stop() }
      locationSource = null
      activeSessionId = null
      updateNotification(saving = true, sessionIdForPoints = orphan)
      emitState()
      handler.postDelayed(uploadGuard, UPLOAD_GUARD_MS)
      finalizeOrphan(this, orphan) { stopSafely() }
      return
    }
    flush()
    val store = MovementStore.get(this)
    store.addEvent(id, "stop")
    store.markState(id, MovementStore.STATE_COMPLETE)
    handler.removeCallbacks(flushRunnable)
    handler.removeCallbacks(heartbeatRunnable)
    runCatching { locationSource?.stop() }
    locationSource = null
    sessionId = null
    activeSessionId = null
    Log.i(TAG, "$MARKER stopped session=$id")
    updateNotification(saving = true, sessionIdForPoints = id)
    emitState()
    handler.postDelayed(uploadGuard, UPLOAD_GUARD_MS)
    Uploader.enqueue(this, id) { stopSafely() }
  }

  override fun onTaskRemoved(rootIntent: Intent?) {
    // Swiping the app away must not cut a walk short; stopWithTask is false and
    // the notification remains the way back.
    Log.i(TAG, "$MARKER task removed; recording continues")
    super.onTaskRemoved(rootIntent)
  }

  override fun onDestroy() {
    handler.removeCallbacks(flushRunnable)
    handler.removeCallbacks(heartbeatRunnable)
    handler.removeCallbacks(uploadGuard)
    // A normal stop already cleared sessionId; a kill leaves it set so the row
    // stays open for the next launch to resume.
    val id = sessionId
    if (id != null) {
      runCatching { flush() }
      runCatching { locationSource?.stop() }
      Log.w(TAG, "$MARKER service destroyed mid-session=$id")
    }
    sessionId = null
    activeSessionId = null
    isActive = false
    super.onDestroy()
  }

  private fun promoteToForeground(saving: Boolean) {
    val notification = MovementNotifications.build(this, paused = false, points = 0, saving = saving)
    val type = foregroundType()
    try {
      if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
        startForeground(MovementNotifications.NOTIFICATION_ID, notification, type)
      } else {
        startForeground(MovementNotifications.NOTIFICATION_ID, notification)
      }
      promoted = true
      Log.i(TAG, "$MARKER foreground types=$type")
    } catch (error: Exception) {
      promoted = false
      Log.w(TAG, "$MARKER startForeground failed: ${error.javaClass.simpleName}")
      stopSelf()
    }
  }

  /**
   * `health|location` on Android 14+ when the sensor grant exists, `location`
   * otherwise. On API 29–33 only the location bit is passed because the health
   * type does not exist there.
   */
  private fun foregroundType(): Int {
    if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) return 0
    var type = ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION
    if (
      Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE &&
      MovementPermissionFlow.check(this).activityRecognition
    ) {
      type = type or ServiceInfo.FOREGROUND_SERVICE_TYPE_HEALTH
    }
    return type
  }

  private fun updateNotification(saving: Boolean, sessionIdForPoints: String? = null) {
    val id = sessionIdForPoints ?: sessionId
    val points = if (id == null) 0L else MovementStore.get(this).pointCount(id)
    val notification = MovementNotifications.build(this, paused = paused, points = points, saving = saving)
    runCatching {
      val manager = getSystemService(android.app.NotificationManager::class.java)
      manager?.notify(MovementNotifications.NOTIFICATION_ID, notification)
    }
  }

  private fun emitState() {
    val id = sessionId ?: activeSessionId
    val store = MovementStore.get(this)
    MovementPlugin.emitState(
      MovementState(
        armed = MovementPlugin.armed,
        recording = id != null && !paused,
        sessionId = id,
        startedAt = if (id != null) store.session(id)?.startedWall ?: startedWall else null,
        points = if (id != null) store.pointCount(id) else 0L,
        error = null,
      )
    )
  }

  private fun stopSafely() {
    handler.removeCallbacks(uploadGuard)
    runCatching { stopForeground(STOP_FOREGROUND_REMOVE) }
      .onFailure { Log.w(TAG, "$MARKER stopForeground failed: ${it.javaClass.simpleName}") }
    stopSelf()
  }
}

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
import kotlin.math.atan2
import kotlin.math.cos
import kotlin.math.sin
import kotlin.math.sqrt

/**
 * The recording and watcher foreground service.
 *
 * Two phases share one notification and one process:
 *
 * - **Armed** (`ACTION_ARM`): `FOREGROUND_SERVICE_TYPE_HEALTH` only. [AutoDetect]
 *   holds a batched step-counter listener, a re-armed significant-motion
 *   trigger, and (after a trigger) the step detector for at most 90 s. A
 *   15-minute `setAndAllowWhileIdle` alarm in [BootAndClockReceiver] revives
 *   the service if the process dies.
 * - **Recording** (tap `ACTION_START` or a confirmed automatic walk): the
 *   service upgrades to `health|location` with a second `startForeground()`
 *   call, starts 1 Hz fixes through [LocationSource], and persists in 5 s
 *   batches with a 30 s heartbeat.
 *
 * Automatic sessions write their own anchor before the first fix and are
 * uploaded with `source=auto`, so the server's dedupe precedence can prefer a
 * tap. When a walk ends on its own the service finalises, enqueues the upload,
 * and returns to the armed phase rather than stopping; a tap session returns
 * to armed only when automatic detection is still enabled.
 *
 * If automatic detection is on but `ACCESS_BACKGROUND_LOCATION` is missing,
 * the service records steps only and posts a notification prompt. It never
 * tries to add the `location` type while backgrounded without that grant.
 */
class WalkRecorderService : Service() {

  companion object {
    private const val TAG = "PotaetoMovementService"

    const val ACTION_START = "com.potaeto.movement.action.START"
    const val ACTION_STOP = "com.potaeto.movement.action.STOP"
    const val ACTION_PAUSE = "com.potaeto.movement.action.PAUSE"
    const val ACTION_RESUME = "com.potaeto.movement.action.RESUME"
    const val ACTION_ARM = "com.potaeto.movement.action.ARM"
    const val ACTION_DISARM = "com.potaeto.movement.action.DISARM"
    const val EXTRA_SESSION_ID = "session_id"

    /** Flush buffered fixes to SQLite this often. */
    private const val FLUSH_INTERVAL_MS = 5_000L

    /** Refresh the session heartbeat this often. */
    private const val HEARTBEAT_INTERVAL_MS = 30_000L

    /** Force a flush when the buffer reaches this many fixes (~1 minute). */
    private const val MAX_BUFFERED_POINTS = 64

    /** Wait this long for an upload before leaving the saving state. */
    private const val UPLOAD_GUARD_MS = 60_000L

    /** An open session older than this is finalised instead of resumed. */
    private const val MAX_RESUME_AGE_MS = 6L * 60L * 60L * 1_000L

    /** Classify the provisional GPS once this much time has passed. */
    private const val AUTO_CLASSIFY_MS = 180_000L

    /** The first stretch of a provisional route is never used to stop early. */
    private const val AUTO_PROVISIONAL_MS = 45_000L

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

    /** Starts the armed step watcher. Requires activity recognition. */
    fun arm(context: Context) {
      val intent = Intent(context, WalkRecorderService::class.java).setAction(ACTION_ARM)
      ContextCompat.startForegroundService(context, intent)
    }

    /** Stops the watcher; a walk already recording is allowed to finish. */
    fun disarm(context: Context) {
      BootAndClockReceiver.cancelWatchdog(context)
      MovementNotifications.clearLocationPrompt(context)
      if (!isActive) return
      runCatching { request(context, ACTION_DISARM) }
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
        finalizeRow(context, open, "stale")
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
      finalizeRow(context, stored, "orphan")
      Uploader.enqueue(context.applicationContext, sessionId, onDone)
    }

    /**
     * Writes the terminal event and state for [session] once.
     *
     * Automatic rows get `auto_end` (the server's candidate path); explicit
     * rows keep the plain `stop` event. Payloads never contain coordinates.
     */
    private fun finalizeRow(context: Context, session: StoredSession, reason: String) {
      val store = MovementStore.get(context.applicationContext)
      val automatic = session.source == MovementStore.SOURCE_AUTO
      val kind = if (automatic) "auto_end" else "stop"
      store.addEvent(session.id, kind, JSONObject().put("reason", reason).toString())
      store.markState(session.id, MovementStore.STATE_COMPLETE)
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
  private var pendingUploads = false
  private var stopTailHandled = false

  /** Armed watcher state (independent of a tap session). */
  private var armedWatcher = false
  private var detector: AutoDetect? = null

  /** Automatic-session state. */
  private var autoSession = false
  private var routeStatus = "none"
  private var gpsStartedElapsed = 0L
  private var classifyRunnable: Runnable? = null
  private var resumedSteps = 0
  private val routeStats = RouteStats()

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
        val store = MovementStore.get(this@WalkRecorderService)
        store.markState(
          id,
          if (paused) MovementStore.STATE_PAUSED else MovementStore.STATE_OPEN,
        )
        if (autoSession) {
          // A process death resumes at this count instead of zero. Only write
          // when the detector exists: a resumed row whose sensor vanished must
          // keep its persisted total, not be wiped to zero.
          detector?.let { store.updateSteps(id, it.currentSteps()) }
        }
      }
      if (id != null) handler.postDelayed(this, HEARTBEAT_INTERVAL_MS)
    }
  }

  private val uploadGuard = Runnable { afterUploadGuard() }

  private val detectorListener = object : AutoDetect.Listener {
    override fun onConfirmed(window: AutoDetect.Window) {
      beginAutoSession(window)
    }

    override fun onWalkingUpdate(window: AutoDetect.Window) {
      // AutoDetect logs the tuning window behind the debug flag.
    }

    override fun onEnded(reason: String, steps: Int, window: AutoDetect.Window?) {
      endAutoSession(reason, steps, window)
    }
  }

  override fun onBind(intent: Intent?): IBinder? = null

  override fun onCreate() {
    super.onCreate()
    isActive = true
    MovementNotifications.ensureChannel(this)
  }

  override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
    val action = intent?.action
    if (!promoted) {
      // The startForeground deadline is measured from onCreate; promote before
      // touching uploads, SQLite, or sensors. Only a recording intent includes
      // the location type; arm/disarm/stop never request location.
      val includeLocation = action == ACTION_START
      promoteToForeground(
        saving = false,
        watching = action != ACTION_START,
        includeLocation = includeLocation,
      )
    }
    if (!promoted) {
      stopSelf(startId)
      return START_NOT_STICKY
    }
    if (!pendingUploads) {
      pendingUploads = true
      Uploader.enqueuePending(this)
    }

    when (action) {
      ACTION_ARM -> armWatcher()
      ACTION_DISARM -> disarmWatcher()
      ACTION_STOP -> stopRecording()
      ACTION_PAUSE -> pauseRecording()
      ACTION_RESUME -> resumeRecording()
      else -> {
        if (intent == null) {
          // Sticky restart: the process was killed. Restore whatever the
          // persisted state says, never invent a new session.
          restoreFromDisk()
        } else {
          val requested = intent.getStringExtra(EXTRA_SESSION_ID)
          attach(requested ?: recover(this))
        }
      }
    }
    // A stop/pause/disarm intent is a one-shot command: do not resurrect a
    // finished walk or a disabled watcher. Recording and armed start keep
    // START_STICKY so an OS kill is recovered.
    return when (action) {
      ACTION_STOP, ACTION_PAUSE, ACTION_DISARM -> START_NOT_STICKY
      else -> START_STICKY
    }
  }

  // ---------------------------------------------------------------- armed phase

  private fun restoreFromDisk() {
    val open = recover(this)
    if (open != null) {
      val stored = MovementStore.get(this).session(open)
      val automatic = stored?.source == MovementStore.SOURCE_AUTO
      if (automatic && !MovementPrefs.isAutoDetectEnabled(this)) {
        Log.i(TAG, "$MARKER auto session left open but detection is off")
        finalizeRow(this, stored, "auto_disabled")
        Uploader.enqueue(this, open)
      } else if (MovementPermissionFlow.check(this).backgroundLocation) {
        Log.i(TAG, "$MARKER sticky restart resuming session=$open")
        attach(open)
        return
      } else if (stored != null) {
        Log.i(TAG, "$MARKER sticky restart cannot resume without background location")
        finalizeRow(this, stored, "process_restart_no_background_location")
        Uploader.enqueue(this, open)
      }
    }
    if (MovementPrefs.isAutoDetectEnabled(this)) {
      armWatcher()
    } else {
      stopSafely()
    }
  }

  /**
   * Enters or refreshes the armed phase.
   *
   * Idempotent: called by the plugin, by the boot receiver, by the watchdog,
   * and after a walk ends. If a tap session is already recording it only keeps
   * the watchdog and the armed preference; the detector stays off so a tap and
   * an auto session can never double-record the same walk.
   */
  private fun armWatcher() {
    MovementPrefs.setAutoDetectEnabled(this, true)
    armedWatcher = true
    MovementPlugin.setArmed(true)

    if (sessionId != null) {
      // An automatic walk already owns the detector: never stop it here. A tap
      // session owns the sensors exclusively, so the watcher waits for it.
      if (!autoSession) {
        detector?.stop()
        detector = null
      }
      BootAndClockReceiver.scheduleWatchdog(this)
      emitState()
      return
    }

    val grants = MovementPermissionFlow.check(this)
    if (!grants.activityRecognition) {
      Log.w(TAG, "$MARKER arm without activity recognition; stopping")
      armedWatcher = false
      MovementPrefs.setAutoDetectEnabled(this, false)
      MovementPlugin.setArmed(false)
      emitState()
      stopSafely()
      return
    }

    // Resolve an open row from a previous process before watching again.
    val open = recover(this)
    if (open != null) {
      if (grants.backgroundLocation) {
        Log.i(TAG, "$MARKER resuming open session on arm session=$open")
        attach(open)
        return
      }
      val stored = MovementStore.get(this).session(open)
      if (stored != null) {
        Log.i(TAG, "$MARKER finalizing open session without background location")
        finalizeRow(this, stored, "background_location_missing")
        Uploader.enqueue(this, open)
      }
    }

    promoteToForeground(saving = false, watching = true, includeLocation = false)
    if (!promoted) {
      armedWatcher = false
      MovementPrefs.setAutoDetectEnabled(this, false)
      MovementPlugin.setArmed(false)
      emitState()
      stopSafely()
      return
    }

    val auto = detector ?: AutoDetect(this, detectorListener).also { detector = it }
    if (!auto.isSupported()) {
      Log.w(TAG, "$MARKER no step counter; automatic detection unavailable")
      detector = null
      armedWatcher = false
      MovementPrefs.setAutoDetectEnabled(this, false)
      MovementPlugin.setArmed(false)
      emitState()
      stopSafely()
      return
    }
    auto.start()
    MovementNotifications.clearLocationPrompt(this)
    BootAndClockReceiver.scheduleWatchdog(this)
    updateNotification(watching = true)
    emitState()
    Log.i(TAG, "$MARKER armed")
  }

  private fun disarmWatcher() {
    Log.i(TAG, "$MARKER disarm requested")
    MovementPrefs.setAutoDetectEnabled(this, false)
    MovementPlugin.setArmed(false)
    armedWatcher = false
    BootAndClockReceiver.cancelWatchdog(this)
    MovementNotifications.clearLocationPrompt(this)
    val autoSteps = currentAutoSteps()
    detector?.stop()
    detector = null

    val id = sessionId
    if (id == null) {
      stopSafely()
      return
    }
    if (autoSession) {
      // Turning detection off mid-walk must not leave a session with no
      // detector to end it. Finalise and upload what exists, then stop.
      endAutoSession("disarm", autoSteps, null)
      return
    }
    // A tap walk in progress is the owner's; finish it, then stop instead of
    // re-arming. This is the only honest way to honour "off" mid-walk.
    updateNotification(watching = false)
    emitState()
  }

  private fun rearmAfterSession() {
    if (!armedWatcher && !MovementPrefs.isAutoDetectEnabled(this)) {
      stopSafely()
      return
    }
    armedWatcher = true
    MovementPlugin.setArmed(true)
    promoteToForeground(saving = false, watching = true, includeLocation = false)
    if (!promoted) {
      stopSafely()
      return
    }
    val auto = detector ?: AutoDetect(this, detectorListener).also { detector = it }
    if (!auto.isSupported()) {
      stopSafely()
      return
    }
    if (auto.phase() == AutoDetect.Phase.DISARMED) {
      auto.start()
    } else {
      auto.returnToArmed()
    }
    BootAndClockReceiver.scheduleWatchdog(this)
    updateNotification(watching = true)
    emitState()
    Log.i(TAG, "$MARKER returned to armed after session")
  }

  // ---------------------------------------------------------- automatic session

  /**
   * Starts an automatic session after [AutoDetect] confirms a 60 s walking
   * window. The DB anchor exists before the first GPS request.
   */
  private fun beginAutoSession(window: AutoDetect.Window) {
    if (sessionId != null) return
    val store = MovementStore.get(this)
    val id = MovementPlugin.newSessionId()
    val now = System.currentTimeMillis()
    store.openSession(
      id = id,
      startedWall = now,
      startedElapsedNs = SystemClock.elapsedRealtimeNanos(),
      source = MovementStore.SOURCE_AUTO,
    )
    store.addEvent(
      id,
      "auto_start",
      JSONObject()
        .put("steps", window.steps)
        .put("cadence", round1(window.cadence))
        .put("cv", round2(window.cv))
        .put("longest_pause_ms", window.longestPauseMs)
        .toString(),
    )

    sessionId = id
    activeSessionId = id
    startedWall = now
    paused = false
    nextSeq = 0L
    buffer = mutableListOf()
    autoSession = true
    routeStatus = "pending"
    resumedSteps = 0
    routeStats.reset()
    stopTailHandled = false

    val grants = MovementPermissionFlow.check(this)
    val canGps = grants.fineLocation || grants.coarseLocation
    val canStartNow = MovementVisibility.isForeground || grants.backgroundLocation

    if (!canGps) {
      routeStatus = "unavailable_no_location"
      MovementNotifications.notifyLocationPrompt(this)
      Log.w(TAG, "$MARKER auto session without any location grant")
    } else if (!canStartNow) {
      // Adding the location type while backgrounded without the "all the time"
      // grant is the documented failure path. Degrade to steps and prompt.
      routeStatus = "unavailable_background_location"
      MovementNotifications.notifyLocationPrompt(this)
      Log.w(TAG, "$MARKER auto session without background location")
    } else if (!promoteToForeground(saving = false, watching = false, includeLocation = true)) {
      routeStatus = "unavailable_location_type"
      MovementNotifications.notifyLocationPrompt(this)
      Log.w(TAG, "$MARKER foreground location upgrade refused")
    } else {
      startGps()
      routeStatus = "provisional"
    }

    handler.removeCallbacks(flushRunnable)
    handler.removeCallbacks(heartbeatRunnable)
    handler.postDelayed(flushRunnable, FLUSH_INTERVAL_MS)
    handler.postDelayed(heartbeatRunnable, HEARTBEAT_INTERVAL_MS)
    updateNotification(watching = false)
    emitState()
    Log.i(TAG, "$MARKER auto session=$id route=$routeStatus")
  }

  private fun startGps() {
    if (locationSource != null) return
    gpsStartedElapsed = SystemClock.elapsedRealtime()
    val source = LocationSource(this, onFix = ::onFix, onError = ::onLocationError)
    try {
      source.start()
      locationSource = source
    } catch (denied: SecurityException) {
      Log.w(TAG, "$MARKER location permission missing during auto start")
      return
    }
    scheduleClassification()
  }

  /** Stops fixes and clears the detector's last speed. */
  private fun stopLocation() {
    runCatching { locationSource?.stop() }
    locationSource = null
    // A stale 1.2 m/s would make the 120 s "stationary" rule wait for the
    // 10-minute moving cap after GPS stopped; no fixes means unknown, not fast.
    detector?.updateSpeed(null)
  }

  /**
   * Step total for the automatic session.
   *
   * Uses the live detector when it exists; otherwise falls back to the count
   * persisted before the restart, so a vanished sensor never reports 0.
   */
  private fun currentAutoSteps(): Int = detector?.currentSteps() ?: resumedSteps

  private fun scheduleClassification() {
    classifyRunnable?.let { handler.removeCallbacks(it) }
    val runnable = Runnable { classifyRoute() }
    classifyRunnable = runnable
    handler.postDelayed(runnable, AUTO_CLASSIFY_MS)
  }

  /**
   * Outdoor/indoor classification after 180 s of provisional fixes.
   *
   * Indoor keeps the step session and stops GPS; the route is marked
   * unavailable in `auto_end`, never fabricated. A vehicle ends the walk and
   * keeps steps only. The 45 s provisional stretch is intentionally not allowed
   * to stop the session early.
   */
  private fun classifyRoute() {
    classifyRunnable = null
    if (!autoSession || sessionId == null) return
    val elapsed = SystemClock.elapsedRealtime() - gpsStartedElapsed
    if (elapsed < AUTO_PROVISIONAL_MS) {
      scheduleClassification()
      return
    }
    val verdict = routeStats.classify()
    routeStatus = verdict
    Log.i(
      TAG,
      "$MARKER classify=$verdict fixes=${routeStats.fixCount} " +
        "good=${"%.2f".format(routeStats.goodFraction())} " +
        "median_acc=${"%.1f".format(routeStats.medianAccuracy())} " +
        "median_speed=${"%.2f".format(routeStats.medianSpeed())} " +
        "displacement=${"%.0f".format(routeStats.displacementMeters)}",
    )
    if (verdict == "vehicle") {
      endAutoSession("vehicle", currentAutoSteps(), null)
      return
    }
    if (verdict == "indoor") {
      // Keep steps, stop the radio. A route that does not exist is not stored.
      stopLocation()
      promoteToForeground(saving = false, watching = false, includeLocation = false)
      updateNotification(watching = false)
    }
  }

  /**
   * Finalises an automatic walk, uploads it, and returns to armed when the
   * owner still has detection enabled.
   */
  private fun endAutoSession(reason: String, steps: Int, window: AutoDetect.Window?) {
    val id = sessionId ?: return
    if (!autoSession) return
    flush()
    classifyRunnable?.let { handler.removeCallbacks(it) }
    classifyRunnable = null
    handler.removeCallbacks(flushRunnable)
    handler.removeCallbacks(heartbeatRunnable)
    stopLocation()

    val durationSec = ((System.currentTimeMillis() - startedWall) / 1000L).coerceAtLeast(0L)
    val payload = JSONObject()
      .put("reason", reason)
      .put("steps", steps)
      .put("route", routeStatus)
      .put("duration_s", durationSec)
      .put("gps_fixes", routeStats.fixCount)
    window?.let {
      payload.put("cadence", round1(it.cadence)).put("cv", round2(it.cv))
    }
    MovementStore.get(this).addEvent(id, "auto_end", payload.toString())
    MovementStore.get(this).updateSteps(id, steps)
    MovementStore.get(this).markState(id, MovementStore.STATE_COMPLETE)

    sessionId = null
    activeSessionId = null
    autoSession = false
    routeStatus = "none"
    Log.i(TAG, "$MARKER auto session ended session=$id reason=$reason steps=$steps route=${payload.optString("route")}")
    emitState()
    Uploader.enqueue(this, id)

    if (MovementPrefs.isAutoDetectEnabled(this)) {
      rearmAfterSession()
    } else {
      detector?.stop()
      detector = null
      armedWatcher = false
      stopSafely()
    }
  }

  // -------------------------------------------------------------- tap recording

  private fun attach(requestedId: String?) {
    val id = requestedId?.takeIf { it.isNotBlank() } ?: recover(this)
    if (id == null) {
      Log.w(TAG, "$MARKER no open session to record")
      afterSessionIdle()
      return
    }
    if (id == activeSessionId && locationSource != null) return

    val store = MovementStore.get(this)
    val stored = store.session(id)
    if (stored == null || stored.state == MovementStore.STATE_COMPLETE) {
      Log.w(TAG, "$MARKER session $id is not open")
      afterSessionIdle()
      return
    }

    sessionId = id
    activeSessionId = id
    startedWall = stored.startedWall
    paused = stored.state == MovementStore.STATE_PAUSED
    nextSeq = store.nextSeq(id)
    buffer = mutableListOf()
    autoSession = stored.source == MovementStore.SOURCE_AUTO
    resumedSteps = if (autoSession) stored.steps else 0
    if (!autoSession) routeStatus = "none"
    stopTailHandled = false

    // A tap session owns the sensors exclusively; the watcher resumes after it.
    // A resumed automatic walk needs the detector back in WALKING state so the
    // 120 s end rule still has a timing source.
    if (autoSession) {
      val auto = detector ?: AutoDetect(this, detectorListener).also { detector = it }
      if (auto.isSupported()) {
        auto.resumeWalking(stored.steps)
      } else {
        detector = null
      }
    } else {
      detector?.stop()
      detector = null
    }

    if (stored.lastSeq >= 0) {
      // This process did not write those fixes: the previous one died or was
      // frozen. Re-anchor the monotonic timeline instead of pretending it
      // never broke.
      store.addEvent(id, "gps_gap", JSONObject().put("reason", "process_restart").toString())
      store.markState(id, if (paused) MovementStore.STATE_PAUSED else MovementStore.STATE_OPEN)
    } else if (!autoSession) {
      store.addEvent(id, "start")
    }

    val canGps = MovementPermissionFlow.check(this).let {
      it.fineLocation || it.coarseLocation
    }
    if (!canGps) {
      Log.w(TAG, "$MARKER location permission missing")
      // Do not leave an open row behind a recorder that cannot run. Persist
      // what exists and let the uploader carry it; tap sessions keep their
      // explicit provenance and auto sessions their candidate path.
      store.addEvent(
        id,
        if (autoSession) "auto_end" else "stop",
        JSONObject()
          .put("reason", "permission_revoked")
          .put("route", "unavailable_permission")
          .toString(),
      )
      store.markState(id, MovementStore.STATE_COMPLETE)
      Uploader.enqueue(this, id)
      sessionId = null
      activeSessionId = null
      autoSession = false
      afterSessionIdle()
      return
    }
    if (!promoteToForeground(saving = false, watching = false, includeLocation = true)) {
      // The row must not stay open behind a service that cannot legally start
      // location: finalise it and let the normal upload path carry it.
      store.addEvent(id, if (autoSession) "auto_end" else "stop", JSONObject().put("reason", "location_type_refused").toString())
      store.markState(id, MovementStore.STATE_COMPLETE)
      Uploader.enqueue(this, id)
      sessionId = null
      activeSessionId = null
      autoSession = false
      afterSessionIdle()
      return
    }
    if (!startLocationOrRestore(id)) return

    handler.removeCallbacks(flushRunnable)
    handler.removeCallbacks(heartbeatRunnable)
    handler.postDelayed(flushRunnable, FLUSH_INTERVAL_MS)
    handler.postDelayed(heartbeatRunnable, HEARTBEAT_INTERVAL_MS)
    Log.i(TAG, "$MARKER recording session=$id paused=$paused auto=$autoSession")
    updateNotification(watching = false)
    emitState()
  }

  private fun startLocationOrRestore(id: String): Boolean {
    val source = LocationSource(
      this,
      onFix = ::onFix,
      onError = ::onLocationError,
    )
    return try {
      source.start()
      locationSource = source
      gpsStartedElapsed = SystemClock.elapsedRealtime()
      if (autoSession) {
        // A resumed auto walk starts a fresh provisional route window.
        routeStatus = "provisional"
        scheduleClassification()
      }
      true
    } catch (denied: SecurityException) {
      Log.w(TAG, "$MARKER location permission missing")
      // A row must not stay open when GPS cannot legally run; persist what
      // exists with the honest reason and upload it.
      MovementStore.get(this).addEvent(
        id,
        if (autoSession) "auto_end" else "stop",
        JSONObject()
          .put("reason", "permission_revoked")
          .put("route", "unavailable_permission")
          .toString(),
      )
      MovementStore.get(this).markState(id, MovementStore.STATE_COMPLETE)
      Uploader.enqueue(this, id)
      sessionId = null
      activeSessionId = null
      autoSession = false
      afterSessionIdle()
      false
    }
  }

  private fun afterSessionIdle() {
    if (MovementPrefs.isAutoDetectEnabled(this)) rearmAfterSession() else stopSafely()
  }

  private fun onFix(location: Location) {
    val id = sessionId ?: return
    val elapsed = if (location.elapsedRealtimeNanos > 0L) {
      location.elapsedRealtimeNanos
    } else {
      SystemClock.elapsedRealtimeNanos()
    }
    val seq = nextSeq++
    val tWall = System.currentTimeMillis()
    buffer.add(
      StoredPoint(
        seq = seq,
        tWall = tWall,
        tElapsedNs = elapsed,
        lat = location.latitude,
        lon = location.longitude,
        ele = if (location.hasAltitude()) location.altitude else null,
        accuracy = if (location.hasAccuracy()) location.accuracy.toDouble() else null,
        speed = if (location.hasSpeed()) location.speed.toDouble() else null,
      )
    )
    // Mirror the accepted fix to the live view. Best-effort only: a missing
    // webview (or any plugin-side failure) must never interrupt recording.
    runCatching {
      MovementPlugin.emitPosition(
        MovementPosition(
          sessionId = id,
          seq = seq,
          tMs = tWall,
          lat = location.latitude,
          lon = location.longitude,
          eleM = if (location.hasAltitude()) location.altitude else null,
          speedMps = if (location.hasSpeed()) location.speed.toDouble() else null,
          headingDeg = if (location.hasBearing()) location.bearing.toDouble() else null,
          accuracyM = if (location.hasAccuracy()) location.accuracy.toDouble() else null,
        )
      )
    }
    if (autoSession) {
      routeStats.add(location)
      detector?.updateSpeed(if (location.hasSpeed()) location.speed.toDouble() else null)
    }
    if (buffer.size >= MAX_BUFFERED_POINTS) flush()
  }

  private fun onLocationError(reason: String) {
    Log.w(TAG, "$MARKER location error=$reason")
    // No fresh speed means the detector must fall back to the stationary rule;
    // keeping the last value would delay the end by the moving cap. A transient
    // availability blip is not a track gap: the pipeline already splits on
    // walls gaps > 30 s, and only a process restart records an explicit event.
    detector?.updateSpeed(null)
  }

  /** Writes the buffered fixes and refreshes the notification/progress. */
  private fun flush() {
    val id = sessionId ?: return
    if (buffer.isEmpty()) return
    val batch = buffer
    buffer = mutableListOf()
    MovementStore.get(this).insertPoints(id, batch)
    Log.i(TAG, "$MARKER flushed points=${batch.size} last_seq=${batch.lastSeq()}")
    updateNotification(watching = false)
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
    updateNotification(watching = false)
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
    updateNotification(watching = false)
    emitState()
  }

  /** Finalises the walk, uploads it, and returns to armed or stops. */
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
        afterSessionIdle()
        return
      }
      Log.i(TAG, "$MARKER finalizing orphan from stop action session=$orphan")
      stopLocation()
      activeSessionId = null
      updateNotification(saving = true, sessionIdForPoints = orphan)
      emitState()
      handler.postDelayed(uploadGuard, UPLOAD_GUARD_MS)
      finalizeOrphan(this, orphan) { finishStop() }
      return
    }
    flush()
    val store = MovementStore.get(this)
    classifyRunnable?.let { handler.removeCallbacks(it) }
    classifyRunnable = null
    if (autoSession) {
      val steps = currentAutoSteps()
      store.addEvent(
        id,
        "auto_end",
        JSONObject()
          .put("reason", "owner_stop")
          .put("steps", steps)
          .put("route", routeStatus)
          .toString(),
      )
      store.updateSteps(id, steps)
    } else {
      store.addEvent(id, "stop")
    }
    store.markState(id, MovementStore.STATE_COMPLETE)
    handler.removeCallbacks(flushRunnable)
    handler.removeCallbacks(heartbeatRunnable)
    stopLocation()
    sessionId = null
    activeSessionId = null
    autoSession = false
    Log.i(TAG, "$MARKER stopped session=$id")
    updateNotification(saving = true, sessionIdForPoints = id)
    emitState()
    handler.postDelayed(uploadGuard, UPLOAD_GUARD_MS)
    Uploader.enqueue(this, id) { finishStop() }
  }

  /** Shared tail of both stop paths; keeps armed capture alive when enabled. */
  private fun finishStop() {
    if (stopTailHandled) return
    stopTailHandled = true
    handler.removeCallbacks(uploadGuard)
    if (MovementPrefs.isAutoDetectEnabled(this)) {
      rearmAfterSession()
    } else {
      stopSafely()
    }
  }

  private fun afterUploadGuard() {
    // The upload keeps retrying on the next service start; never hold the
    // foreground service (or an armed watcher) hostage to a slow network.
    finishStop()
  }

  override fun onTaskRemoved(rootIntent: Intent?) {
    // Swiping the app away must not cut a walk short; stopWithTask is false and
    // the notification remains the way back. The watchdog also survives.
    Log.i(TAG, "$MARKER task removed; recording/watching continues")
    BootAndClockReceiver.scheduleWatchdog(this)
    super.onTaskRemoved(rootIntent)
  }

  override fun onDestroy() {
    handler.removeCallbacks(flushRunnable)
    handler.removeCallbacks(heartbeatRunnable)
    handler.removeCallbacks(uploadGuard)
    classifyRunnable?.let { handler.removeCallbacks(it) }
    detector?.stop()
    detector = null
    // A normal stop already cleared sessionId; a kill leaves it set so the row
    // stays open for the next launch to resume.
    val id = sessionId
    if (id != null) {
      runCatching { flush() }
      stopLocation()
      Log.w(TAG, "$MARKER service destroyed mid-session=$id")
    }
    sessionId = null
    activeSessionId = null
    autoSession = false
    armedWatcher = false
    isActive = false
    super.onDestroy()
  }

  /**
   * Promotes (or re-promotes) the service.
   *
   * The armed phase uses `health` alone; Android 14+ requires the type's
   * runtime prerequisite (`ACTIVITY_RECOGNITION`), which arming already checks.
   * Adding `location` later is the documented second call. Below API 34 the
   * `health` constant does not exist, so the armed phase falls back to no type
   * (API < 29) or `location` (API 29–33) and degrades quietly if refused.
   */
  private fun promoteToForeground(
    saving: Boolean,
    watching: Boolean,
    includeLocation: Boolean,
  ): Boolean {
    val notification = MovementNotifications.build(
      this,
      paused = paused,
      points = 0,
      saving = saving,
      watching = watching,
    )
    val type = foregroundType(includeLocation)
    return try {
      if (type == 0) {
        startForeground(MovementNotifications.NOTIFICATION_ID, notification)
      } else {
        startForeground(MovementNotifications.NOTIFICATION_ID, notification, type)
      }
      promoted = true
      Log.i(TAG, "$MARKER foreground types=$type watching=$watching")
      true
    } catch (error: Exception) {
      Log.w(TAG, "$MARKER startForeground failed types=$type: ${error.javaClass.simpleName}")
      // API 29–33 can refuse a typed start when the location grant vanished;
      // retry untyped there because the platform does not require a type yet.
      if (Build.VERSION.SDK_INT < Build.VERSION_CODES.UPSIDE_DOWN_CAKE && type != 0) {
        return runCatching {
          startForeground(MovementNotifications.NOTIFICATION_ID, notification)
          promoted = true
          true
        }.getOrElse {
          promoted = false
          false
        }
      }
      promoted = false
      false
    }
  }

  private fun foregroundType(includeLocation: Boolean): Int {
    if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) return 0
    val hasActivity = MovementPermissionFlow.check(this).activityRecognition
    if (Build.VERSION.SDK_INT < Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
      return if (includeLocation) ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION else 0
    }
    return when {
      includeLocation && hasActivity ->
        ServiceInfo.FOREGROUND_SERVICE_TYPE_HEALTH or ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION
      includeLocation -> ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION
      hasActivity -> ServiceInfo.FOREGROUND_SERVICE_TYPE_HEALTH
      else -> ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION
    }
  }

  private fun updateNotification(
    saving: Boolean = false,
    sessionIdForPoints: String? = null,
    watching: Boolean? = null,
  ) {
    val id = sessionIdForPoints ?: sessionId
    val points = if (id == null) 0L else MovementStore.get(this).pointCount(id)
    val watchingNow = watching ?: (id == null && armedWatcher)
    val notification = MovementNotifications.build(
      this,
      paused = paused,
      points = points,
      saving = saving,
      watching = watchingNow,
    )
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
        armed = MovementPrefs.isAutoDetectEnabled(this),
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

  private fun round1(value: Double): Double = kotlin.math.round(value * 10.0) / 10.0
  private fun round2(value: Double): Double = kotlin.math.round(value * 100.0) / 100.0
}

/** A batch's last sequence, with a 0 fallback for an empty list. */
private fun List<StoredPoint>.lastSeq(): Long = lastOrNull()?.seq ?: 0L

/**
 * Running statistics for the 180 s outdoor/indoor classification.
 *
 * Holds no coordinates beyond the current displacement accumulator; nothing
 * here is persisted unless the session ends.
 */
private class RouteStats {
  var fixCount = 0
    private set
  var displacementMeters = 0.0
    private set

  private val accuracies = mutableListOf<Double>()
  private val speeds = mutableListOf<Double>()
  private var lastLat: Double? = null
  private var lastLon: Double? = null

  fun reset() {
    fixCount = 0
    displacementMeters = 0.0
    accuracies.clear()
    speeds.clear()
    lastLat = null
    lastLon = null
  }

  fun add(location: Location) {
    fixCount++
    if (location.hasAccuracy()) accuracies.add(location.accuracy.toDouble())
    if (location.hasSpeed()) speeds.add(location.speed.toDouble())
    val previousLat = lastLat
    val previousLon = lastLon
    if (previousLat != null && previousLon != null) {
      displacementMeters += haversine(
        previousLat,
        previousLon,
        location.latitude,
        location.longitude,
      )
    }
    lastLat = location.latitude
    lastLon = location.longitude
  }

  fun goodFraction(): Double {
    if (accuracies.isEmpty()) return 0.0
    return accuracies.count { it <= 30.0 }.toDouble() / accuracies.size
  }

  fun medianAccuracy(): Double = median(accuracies)

  fun medianSpeed(): Double = median(speeds)

  /** Outdoor / indoor / vehicle, following the design's 180 s table. */
  fun classify(): String {
    val speed = medianSpeed()
    if (speed > 3.0) return "vehicle"
    val good = goodFraction()
    val accuracy = medianAccuracy()
    if (
      good >= 0.7 &&
      speed >= 0.6 && speed <= 2.5 &&
      displacementMeters >= 150.0
    ) {
      return "outdoor"
    }
    if (fixCount == 0 || good < 0.5 || accuracy > 50.0 || displacementMeters < 100.0) {
      return "indoor"
    }
    return "outdoor"
  }

  private fun median(values: List<Double>): Double {
    if (values.isEmpty()) return 0.0
    val sorted = values.sorted()
    val middle = sorted.size / 2
    return if (sorted.size % 2 == 0) {
      (sorted[middle - 1] + sorted[middle]) / 2.0
    } else {
      sorted[middle]
    }
  }

  private fun haversine(lat1: Double, lon1: Double, lat2: Double, lon2: Double): Double {
    val earthMeters = 6_371_000.0
    val dLat = Math.toRadians(lat2 - lat1)
    val dLon = Math.toRadians(lon2 - lon1)
    val a = sin(dLat / 2) * sin(dLat / 2) +
      cos(Math.toRadians(lat1)) * cos(Math.toRadians(lat2)) *
      sin(dLon / 2) * sin(dLon / 2)
    return earthMeters * 2 * atan2(sqrt(a), sqrt(1 - a))
  }
}

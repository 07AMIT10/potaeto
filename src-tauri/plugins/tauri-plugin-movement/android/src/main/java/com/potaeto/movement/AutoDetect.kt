package com.potaeto.movement

import android.content.Context
import android.content.pm.ApplicationInfo
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.hardware.TriggerEvent
import android.hardware.TriggerEventListener
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import kotlin.math.sqrt

/**
 * Automatic walk detection: the armed state machine from the design.
 *
 * ```
 * ARMED    --significant motion / step-counter delta--> CANDIDATE
 * CANDIDATE (<= 90 s) --60 s window confirms walking--> WALKING
 * CANDIDATE (timeout) --------------------------------> ARMED
 * WALKING  --120 s with no steps----------------------> ARMED + onEnded
 * ```
 *
 * The step counter is the source of truth for totals; the step detector is the
 * timing source for cadence, because the counter's up-to-10-second latency
 * blurs inter-step intervals. Significant motion is a one-shot wake-up trigger
 * and is re-armed after every event, since step sensors on many OEM builds are
 * non-wake-up. No wakelock is ever held.
 *
 * All callbacks arrive on the main looper; the service owns persistence.
 */
class AutoDetect(context: Context, private val listener: Listener) {

  /** Feature window used for both candidate and confirmation. */
  data class Window(
    val steps: Int,
    val cadence: Double,
    val cv: Double,
    val longestPauseMs: Long,
  )

  enum class Phase { DISARMED, ARMED, CANDIDATE, WALKING }

  interface Listener {
    /** The 60 s window confirmed walking; start a session and provisional GPS. */
    fun onConfirmed(window: Window)

    /** A fresh 60 s window while walking (debug/tuning only). */
    fun onWalkingUpdate(window: Window)

    /** The walk ended on its own; [reason] is `stationary` or `no_steps_moving`. */
    fun onEnded(reason: String, steps: Int, window: Window?)
  }

  companion object {
    private const val TAG = "PotaetoAutoDetect"

    // Thresholds from the design: starting values, tuned by the spike.
    private const val CANDIDATE_WINDOW_MS = 30_000L
    private const val CONFIRM_WINDOW_MS = 60_000L
    private const val BUFFER_MS = 120_000L
    private const val CANDIDATE_MIN_STEPS = 28
    private const val CANDIDATE_MIN_CADENCE = 54.0
    private const val CANDIDATE_MAX_CV = 0.55
    private const val CONFIRM_MIN_STEPS = 60
    private const val CONFIRM_MIN_CADENCE = 60.0
    private const val CONFIRM_MAX_CADENCE = 150.0
    private const val CONFIRM_MAX_CV = 0.45
    private const val CONFIRM_MAX_PAUSE_MS = 5_000L

    /** How long the step detector stays registered after a trigger. */
    private const val CANDIDATE_TIMEOUT_MS = 90_000L

    /** End: no detector event for this long, with stationary speed. */
    private const val END_NO_STEPS_MS = 120_000L

    /** A moving-but-no-steps stretch longer than this is not a walk either. */
    private const val END_NO_STEPS_MOVING_MAX_MS = 10L * 60L * 1_000L

    /** A batched counter delta this large is enough to enter candidate. */
    private const val COUNTER_TRIGGER_STEPS = 6

    private const val TICK_MS = 5_000L
    private const val SPEED_STATIONARY_MPS = 0.3
    private const val STEP_COUNTER_BATCH_US = 5_000_000
    private const val BUFFER_MAX_EVENTS = 400

    private const val NANOS_PER_MS = 1_000_000L
  }

  private val appContext = context.applicationContext
  private val sensors = appContext.getSystemService(SensorManager::class.java)
  private val handler = Handler(Looper.getMainLooper())

  private val significantMotion: Sensor? =
    sensors?.getDefaultSensor(Sensor.TYPE_SIGNIFICANT_MOTION)
  private val stepCounter: Sensor? =
    sensors?.getDefaultSensor(Sensor.TYPE_STEP_COUNTER)
  private val stepDetector: Sensor? =
    sensors?.getDefaultSensor(Sensor.TYPE_STEP_DETECTOR)

  private val debug =
    (appContext.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) != 0

  private var phase = Phase.DISARMED
  private val detectorSteps = ArrayDeque<Long>()
  private var candidateStartMs = 0L
  private var lastStepMs = 0L
  private var lastCounterValue = -1f
  private var sessionSteps = 0
  private var lastSpeedMps: Double? = null
  private var lastWindow: Window? = null
  private var detectorRegistered = false

  /**
   * Releases the step detector when a candidate produces no more events.
   *
   * The detector listener is the only caller of [evaluateCandidate], so a
   * candidate that stops dead (the common false-positive case) would otherwise
   * stay in CANDIDATE forever and keep the detector and its wakelock-free but
   * battery-relevant registration alive. This runnable is posted on entry and
   * cancelled by confirm, disarm, end, or its own firing.
   */
  private val candidateTimeout = Runnable {
    if (phase == Phase.CANDIDATE) {
      Log.i(TAG, "$MARKER candidate timeout (no detector events)")
      leaveCandidate("timeout")
    }
  }

  private val counterListener = object : SensorEventListener {
    override fun onSensorChanged(event: SensorEvent) {
      val value = event.values.getOrNull(0) ?: return
      if (lastCounterValue < 0f) {
        lastCounterValue = value
        return
      }
      // Some OEM builds reset the counter on reboot (and sometimes at midnight).
      // A decrease is a reset, never negative steps.
      if (value < lastCounterValue) {
        Log.i(TAG, "$MARKER step counter reset (${lastCounterValue.toInt()} -> ${value.toInt()})")
        lastCounterValue = value
        return
      }
      val delta = (value - lastCounterValue).toInt()
      lastCounterValue = value
      if (delta <= 0) return
      sessionSteps += delta
      if (phase == Phase.ARMED && delta >= COUNTER_TRIGGER_STEPS) {
        enterCandidate("step_counter")
      }
    }

    override fun onAccuracyChanged(sensor: Sensor?, accuracy: Int) = Unit
  }

  private val detectorListener = object : SensorEventListener {
    override fun onSensorChanged(event: SensorEvent) {
      if (phase != Phase.CANDIDATE && phase != Phase.WALKING) return
      val nowNs = event.timestamp
      detectorSteps.addLast(nowNs)
      val cutoff = nowNs - BUFFER_MS * NANOS_PER_MS
      while (detectorSteps.isNotEmpty() && detectorSteps.first() < cutoff) {
        detectorSteps.removeFirst()
      }
      while (detectorSteps.size > BUFFER_MAX_EVENTS) detectorSteps.removeFirst()
      lastStepMs = SystemClock.elapsedRealtime()

      if (phase == Phase.CANDIDATE) evaluateCandidate()
    }

    override fun onAccuracyChanged(sensor: Sensor?, accuracy: Int) = Unit
  }

  private val triggerListener = object : TriggerEventListener() {
    override fun onTrigger(event: TriggerEvent?) {
      // One-shot: re-arm before any work so a failed candidate never leaves the
      // watcher blind. This is the only wake-up source while armed.
      armSignificantMotion()
      if (phase == Phase.ARMED) enterCandidate("significant_motion")
    }
  }

  private val tick = object : Runnable {
    override fun run() {
      if (phase != Phase.WALKING) return
      val idleMs = SystemClock.elapsedRealtime() - lastStepMs
      if (idleMs >= END_NO_STEPS_MS) {
        val speed = lastSpeedMps
        when {
          // The design's end rule: two minutes without steps and < 0.3 m/s.
          speed == null || speed < SPEED_STATIONARY_MPS -> {
            finishSelf("stationary")
            return
          }
          // Moving without steps is a vehicle, not a walk.
          speed > 3.0 -> {
            finishSelf("no_steps_moving")
            return
          }
          // Slow movement (cycling, a pram) is not ended by the 2-minute rule,
          // but it must not keep 1 Hz GPS alive forever.
          idleMs >= END_NO_STEPS_MOVING_MAX_MS -> {
            finishSelf("no_steps_moving")
            return
          }
        }
      }
      val window = featureWindow(SystemClock.elapsedRealtimeNanos(), CONFIRM_WINDOW_MS)
      if (window != null) {
        lastWindow = window
        log(window, "walking")
        listener.onWalkingUpdate(window)
      }
      handler.postDelayed(this, TICK_MS)
    }
  }

  /** True when the step sensor can be used at all on this device. */
  fun isSupported(): Boolean = sensors != null && stepCounter != null

  fun phase(): Phase = phase

  /**
   * Step total for this automatic session: the persisted total when the walk
   * was resumed, plus the counter deltas seen since. It is not "steps since the
   * candidate started".
   */
  fun currentSteps(): Int = sessionSteps

  /** Registers the armed listeners. Safe to call when already armed. */
  fun start() {
    if (phase != Phase.DISARMED) return
    if (sensors == null) {
      Log.w(TAG, "$MARKER no sensor service; automatic detection unavailable")
      return
    }
    if (stepCounter == null) {
      Log.w(TAG, "$MARKER no step counter; automatic detection unavailable")
    }
    phase = Phase.ARMED
    resetCounters()
    stepCounter?.let {
      sensors.registerListener(counterListener, it, 0, STEP_COUNTER_BATCH_US)
    }
    armSignificantMotion()
    Log.i(TAG, "$MARKER armed counter=${stepCounter != null} trigger=${significantMotion != null}")
  }

  fun stop() {
    if (phase == Phase.DISARMED) return
    unregisterAll()
    phase = Phase.DISARMED
    Log.i(TAG, "$MARKER disarmed")
  }

  /**
   * After a walk ends (or a tap session finished) go back to the armed phase
   * without tearing the sensor registrations down when possible.
   */
  fun returnToArmed() {
    if (phase == Phase.DISARMED) return
    stopDetector()
    detectorSteps.clear()
    sessionSteps = 0
    lastWindow = null
    lastStepMs = 0L
    phase = Phase.ARMED
    armSignificantMotion()
    Log.i(TAG, "$MARKER returned to armed")
  }

  /** Latest speed from the service's 1 Hz fixes, if the source reports one. */
  fun updateSpeed(mps: Double?) {
    lastSpeedMps = mps
  }

  /**
   * Resumes an already-confirmed automatic walk after the process died.
   *
   * The detector timestamps are gone, so the walk restarts with a 120 s grace
   * before the end rule can fire. [initialSteps] is the step total persisted in
   * the session row before the process died, so the resumed session does not
   * lose (or double-count) the first part of the walk.
   */
  fun resumeWalking(initialSteps: Int) {
    if (phase == Phase.DISARMED) start()
    if (phase == Phase.DISARMED) return
    stopDetector()
    detectorSteps.clear()
    sessionSteps = initialSteps.coerceAtLeast(0)
    lastStepMs = SystemClock.elapsedRealtime()
    phase = Phase.WALKING
    if (!detectorRegistered && stepDetector != null) {
      detectorRegistered = sensors?.registerListener(detectorListener, stepDetector, 0) == true
    }
    handler.removeCallbacks(tick)
    handler.postDelayed(tick, TICK_MS)
    Log.i(TAG, "$MARKER resumed walking steps=$sessionSteps detector=$detectorRegistered")
  }

  private fun enterCandidate(reason: String) {
    if (phase != Phase.ARMED) return
    phase = Phase.CANDIDATE
    candidateStartMs = SystemClock.elapsedRealtime()
    lastStepMs = candidateStartMs
    detectorSteps.clear()
    sessionSteps = 0
    if (!detectorRegistered && stepDetector != null) {
      detectorRegistered = sensors?.registerListener(detectorListener, stepDetector, 0) == true
    }
    // A candidate that produces no further detector events must still release
    // the detector; the step callback alone can never time it out.
    handler.removeCallbacks(candidateTimeout)
    handler.postDelayed(candidateTimeout, CANDIDATE_TIMEOUT_MS)
    Log.i(
      TAG,
      "$MARKER candidate reason=$reason detector=${stepDetector != null} registered=$detectorRegistered",
    )
  }

  private fun evaluateCandidate() {
    val nowMs = SystemClock.elapsedRealtime()
    val candidate = featureWindow(nowMs * NANOS_PER_MS, CANDIDATE_WINDOW_MS)
    if (candidate != null) {
      log(candidate, "candidate")
      lastWindow = candidate
    }
    val confirm = featureWindow(nowMs * NANOS_PER_MS, CONFIRM_WINDOW_MS)
    if (confirm != null) log(confirm, "confirm")

    val candidateOk = candidate != null &&
      candidate.steps >= CANDIDATE_MIN_STEPS &&
      candidate.cadence >= CANDIDATE_MIN_CADENCE &&
      candidate.cv <= CANDIDATE_MAX_CV
    val confirmed = confirm != null &&
      confirm.steps >= CONFIRM_MIN_STEPS &&
      confirm.cadence >= CONFIRM_MIN_CADENCE &&
      confirm.cadence <= CONFIRM_MAX_CADENCE &&
      confirm.cv <= CONFIRM_MAX_CV &&
      confirm.longestPauseMs <= CONFIRM_MAX_PAUSE_MS

    if (candidateOk && confirmed) {
      phase = Phase.WALKING
      lastStepMs = nowMs
      lastWindow = confirm
      handler.removeCallbacks(candidateTimeout)
      handler.removeCallbacks(tick)
      handler.postDelayed(tick, TICK_MS)
      Log.i(TAG, "$MARKER confirmed walking")
      listener.onConfirmed(confirm)
      return
    }
    if (nowMs - candidateStartMs >= CANDIDATE_TIMEOUT_MS) {
      Log.i(TAG, "$MARKER candidate timeout candidate_ok=$candidateOk")
      leaveCandidate("timeout")
    }
  }

  /** Releases the detector and returns to the armed trigger. */
  private fun leaveCandidate(reason: String) {
    stopDetector()
    detectorSteps.clear()
    phase = Phase.ARMED
    sessionSteps = 0
    lastWindow = null
    armSignificantMotion()
    Log.i(TAG, "$MARKER candidate released reason=$reason")
  }

  private fun finishSelf(reason: String) {
    handler.removeCallbacks(tick)
    val window = lastWindow
    val steps = sessionSteps
    stopDetector()
    detectorSteps.clear()
    phase = Phase.ARMED
    sessionSteps = 0
    lastWindow = null
    armSignificantMotion()
    Log.i(TAG, "$MARKER walk ended reason=$reason steps=$steps")
    listener.onEnded(reason, steps, window)
  }

  private fun featureWindow(nowNs: Long, durationMs: Long): Window? {
    if (detectorSteps.size < 2) {
      return if (detectorSteps.isEmpty()) null else Window(1, 0.0, 0.0, 0L)
    }
    val cutoff = nowNs - durationMs * NANOS_PER_MS
    val values = ArrayList<Long>(detectorSteps.size)
    for (timestamp in detectorSteps) if (timestamp >= cutoff) values.add(timestamp)
    if (values.size < 2) return Window(values.size, 0.0, 0.0, 0L)

    val spanSec = (values.last() - values.first()) / 1_000_000_000.0
    val cadence = if (spanSec > 0.0) 60.0 * (values.size - 1) / spanSec else 0.0

    var sum = 0.0
    var longest = 0L
    val intervals = DoubleArray(values.size - 1)
    for (index in 1 until values.size) {
      val seconds = (values[index] - values[index - 1]) / 1_000_000_000.0
      intervals[index - 1] = seconds
      sum += seconds
      val pauseMs = (seconds * 1000.0).toLong()
      if (pauseMs > longest) longest = pauseMs
    }
    val mean = sum / intervals.size
    val variance = if (intervals.size > 1) {
      intervals.sumOf { (it - mean) * (it - mean) } / intervals.size
    } else {
      0.0
    }
    val cv = if (mean > 0.0) sqrt(variance) / mean else 0.0
    return Window(values.size, cadence, cv, longest)
  }

  private fun log(window: Window, stage: String) {
    if (!debug) return
    Log.d(
      TAG,
      "$MARKER window stage=$stage n=${window.steps} " +
        "cadence=${"%.1f".format(window.cadence)} cv=${"%.2f".format(window.cv)} " +
        "longest_pause_ms=${window.longestPauseMs}",
    )
  }

  private fun resetCounters() {
    detectorSteps.clear()
    candidateStartMs = 0L
    lastStepMs = 0L
    lastCounterValue = -1f
    sessionSteps = 0
    lastWindow = null
  }

  private fun armSignificantMotion() {
    val sensor = significantMotion ?: return
    if (phase == Phase.DISARMED) return
    val armed = runCatching { sensors?.requestTriggerSensor(triggerListener, sensor) }
      .getOrDefault(false) == true
    if (!armed) Log.w(TAG, "$MARKER significant motion re-arm failed")
  }

  private fun stopDetector() {
    handler.removeCallbacks(tick)
    handler.removeCallbacks(candidateTimeout)
    if (!detectorRegistered) return
    stepDetector?.let { runCatching { sensors?.unregisterListener(detectorListener, it) } }
    detectorRegistered = false
  }

  private fun unregisterAll() {
    handler.removeCallbacks(tick)
    runCatching { sensors?.unregisterListener(counterListener) }
    stopDetector()
    significantMotion?.let { runCatching { sensors?.cancelTriggerSensor(triggerListener, it) } }
  }
}

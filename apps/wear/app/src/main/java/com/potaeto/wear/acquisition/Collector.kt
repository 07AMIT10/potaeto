package com.potaeto.wear.acquisition

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.hardware.TriggerEvent
import android.hardware.TriggerEventListener
import android.location.Location
import android.location.LocationListener
import android.location.LocationManager
import android.os.BatteryManager
import android.os.Build
import android.os.Handler
import android.os.HandlerThread
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import androidx.core.content.ContextCompat
import com.potaeto.wear.actuators.HapticController
import com.potaeto.wear.capability.SensorInventory
import com.potaeto.wear.core.AppVersion
import com.potaeto.wear.core.ChunkWriter
import com.potaeto.wear.core.ClockHealth
import com.potaeto.wear.core.ClockSource
import com.potaeto.wear.core.DataQualityTracker
import com.potaeto.wear.core.SampleCodec
import com.potaeto.wear.core.SessionManifest
import com.potaeto.wear.core.StreamDescriptor
import com.potaeto.wear.storage.SessionStore
import com.potaeto.wear.transport.Prefs
import com.potaeto.wear.transport.WatchConfig
import org.json.JSONObject
import java.time.Instant
import java.util.ArrayDeque
import java.util.Locale
import java.util.TimeZone
import java.util.UUID
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import kotlin.math.abs
import kotlin.math.sqrt

data class StreamRequest(
    val stream: String,
    val sensorType: Int,
    val periodUs: Int,
    val maxLatencyUs: Int,
    val requiresBodySensors: Boolean = false,
    val preferWakeUp: Boolean = false,
)

private data class QueuedSample(
    val stream: String,
    val elapsedNs: Long,
    val accuracy: Int,
    val values: FloatArray,
)

private class ActiveStream(
    val stream: String,
    val writer: ChunkWriter,
    val tracker: DataQualityTracker,
    val listener: SensorEventListener,
    var lastValuesPreview: String = "",
    /** Registration parameters kept so the stream can be re-registered after a wrist pause. */
    val sensor: Sensor? = null,
    val periodUs: Int = 0,
    val maxLatencyUs: Int = 0,
    /** True for short PPG/HR bursts: never restored as continuous streams on resume. */
    val dutyCycled: Boolean = false,
)

/**
 * Multi-stream sensor acquisition engine.
 *
 * Callbacks run on [sensorThread] and push lightweight copies into a bounded queue;
 * [writerThread] drains, compresses, and persists chunks without ever blocking
 * [SensorEventListener.onSensorChanged].
 */
class Collector(
    private val context: Context,
    private val store: SessionStore,
) {
    companion object {
        const val PROFILE_ECO = "eco_continuous"
        const val PROFILE_IMU_50HZ = "imu_50hz"
        const val PROFILE_IMU_HR = "imu_hr"
        const val PROFILE_PPG_EXP = "ppg_exp_65572"
        const val PROFILE_MULTIMODAL_EXP = "multimodal_exp"
        const val PROFILE_GPS_IMU = "gps_imu"

        val PROFILE_VALUES: Set<String> = setOf(
            PROFILE_ECO,
            PROFILE_IMU_50HZ,
            PROFILE_IMU_HR,
            PROFILE_PPG_EXP,
            PROFILE_MULTIMODAL_EXP,
            PROFILE_GPS_IMU,
        )

        /**
         * `event_marker` label codes (the second value of the marker vector):
         * 1 = user tag, 2 = wrist taken off (capture paused), 3 = wrist back on (capture resumed).
         * Server analysis reads them as `markers[].code`.
         */
        const val MARKER_USER_TAG = 1.0f
        const val MARKER_WRIST_OFF = 2.0f
        const val MARKER_WRIST_ON = 3.0f
        /** Fusion-gate pause reasons (stillness+PPG-negative / degraded timeout). */
        const val MARKER_WRIST_OFF_STILL = 4.0f
        /** Fusion-gate resume authorities (steps / PPG+). */
        const val MARKER_WRIST_ON_STEPS = 5.0f
        const val MARKER_WRIST_ON_PPG = 6.0f

        /**
         * How a duty-cycled burst ended, reported to its onFinished callback.
         * [SKIPPED] = refused before/during registration (or cut short by a
         * wrist pause): the burst produced no usable evidence and must not be
         * judged. [COMPLETED] = ran its full duration and was drained/sealed.
         */
        enum class BurstOutcome { COMPLETED, SKIPPED }

        private const val TAG = "PotaetoCollector"
        private const val QUEUE_CAPACITY = 8192
        private const val DRAIN_INTERVAL_MS = 200L
        private const val ECO_DRAIN_DEBOUNCE_MS = 250L
        private const val STATE_TICK_MS = 500L
        private const val ECO_STATE_TICK_MS = 30_000L
        private const val IMU_PERIOD_US = 20_000 // ~50 Hz hint
        private const val ECO_IMU_PERIOD_US = 40_000 // ~25 Hz ultra-low-power IMU
        private const val FIFO_LATENCY_US = 5_000_000 // 5s batching
        private const val ECO_FIFO_LATENCY_US = 60_000_000 // 60s hardware FIFO batch (1500 <= 3000 reserved)
        private const val ECO_OFFBODY_PERIOD_US = 1_000_000 // 1 Hz request; on-change reporting
        private const val ECO_CHUNK_MAX_NS = 300_000_000_000L // 5 min chunks in eco store-and-forward
        private const val EPOCH_MS = 60_000L // fusion stillness epoch

        private const val LIGHT_THROTTLE_NS = 2_000_000_000L
        private const val SOLO_HR_MIN_DURATION_MS = 15_000L
        private const val SOLO_HR_MAX_DURATION_MS = 60_000L
        private const val CALIBRATION_CAPTURE_MS = 30_000L

        private const val MOTION_SUSTAIN_MS = 20_000L
        private const val MOTION_RESET_GAP_MS = 10_000L
        private const val TIER_B_STILL_TIMEOUT_MS = 60_000L
        private const val TIER_B_WINDOW_MS = 60L * 60_000L
        private const val TIER_B_CAP_MS = 20L * 60_000L
        private const val MOTION_MAG_WINDOW = 32
        private const val MOTION_MIN_SAMPLES = 8
        private const val MOTION_VARIANCE_THRESHOLD = 0.25f
        private const val GRAVITY_MPS2 = 9.80665f

        val TIER_A_STREAMS: Set<String> = setOf("ambient_light", "pressure")
        val TIER_B_STREAMS: Set<String> = setOf("gyroscope", "game_rotation_vector", "magnetometer")

        /** The one live Collector owned by CollectionService (live wrist-threshold updates). */
        @Volatile
        var activeInstance: Collector? = null
            internal set

        /**
         * Clamp a FIFO latency to what the sensor buffer can hold at the stated
         * period. Event-driven sensors report a sentinel period (<1ms), where
         * ~1 event/s is the assumed cadence. Pure for JVM tests.
         */
        fun clampFifoLatencyUs(requestedUs: Int, periodUs: Int, fifoMaxEventCount: Int): Int {
            if (requestedUs <= 0 || fifoMaxEventCount <= 0) return requestedUs.coerceAtLeast(0)
            val effectivePeriodUs = if (periodUs >= 1_000) periodUs.toLong() else 1_000_000L
            val cap = fifoMaxEventCount.toLong() * effectivePeriodUs
            return minOf(requestedUs.toLong(), cap, Int.MAX_VALUE.toLong()).toInt()
        }

        /**
         * Pure stream-request planner shared by [requestsForProfile] and JVM tests.
         * Applies the per-profile presets and then the config overrides.
         */
        fun buildStreamRequests(
            profile: String,
            useFifo: Boolean,
            includeHr: Boolean,
            includeExpPpg: Boolean,
            cfg: WatchConfig = WatchConfig.DEFAULTS,
        ): List<StreamRequest> {
        val batchUs = if (useFifo) FIFO_LATENCY_US else 0
        val out = mutableListOf<StreamRequest>()
        fun latencyUs(value: Long): Int = value.coerceAtMost(Int.MAX_VALUE.toLong()).toInt()
        when (profile) {
            PROFILE_ECO -> {
                // Ultra-low-power hardware-batched 25 Hz IMU + hardware step counter + off-body state.
                // Accelerometer stays non-wakeup: the 5-min eco flush alarm drains it.
                // Continuous optical PPG is intentionally omitted here; periodic bursts handle HR/PPG.
                out += StreamRequest("accelerometer", Sensor.TYPE_ACCELEROMETER, ECO_IMU_PERIOD_US, ECO_FIFO_LATENCY_US, preferWakeUp = false)
                out += StreamRequest("step_counter", Sensor.TYPE_STEP_COUNTER, SensorManager.SENSOR_DELAY_NORMAL, ECO_FIFO_LATENCY_US, preferWakeUp = false)
                // Off-body batched like accel/step: unbatched at SENSOR_DELAY_NORMAL it wakes
                // the AP on every delivery. Tradeoff: wrist-off detection can lag up to ~60s
                // (batch) on top of the 2-readings/60s hysteresis - acceptable for a capture
                // device. Registration clamps this via clampFifoLatencyUs(fifoMaxEventCount)
                // and records the effective latency in the manifest descriptor. If the HAL
                // ignores batching, events are still delivered unbatched - no regression.
                out += StreamRequest("offbody_detect", 34, ECO_OFFBODY_PERIOD_US, ECO_FIFO_LATENCY_US, preferWakeUp = false)
                // Tier A always-on eco additions: tiny incremental cost, default on,
                // shed by battery tier below. Light is on-change; pressure 0.5 Hz.
                if (cfg.lightEnabled) {
                    out += StreamRequest(
                        "ambient_light",
                        Sensor.TYPE_LIGHT,
                        cfg.lightPeriodUs,
                        latencyUs(cfg.lightFifoLatencyUs),
                        preferWakeUp = false,
                    )
                }
                if (cfg.pressureEnabled) {
                    out += StreamRequest(
                        "pressure",
                        Sensor.TYPE_PRESSURE,
                        cfg.pressurePeriodUs,
                        latencyUs(cfg.pressureFifoLatencyUs),
                        preferWakeUp = false,
                    )
                }
            }
            PROFILE_PPG_EXP -> {
                if (includeExpPpg) {
                    // Empirically verified: 5s FIFO batching triggers gaps on the raw optical sensor; stream unbatched.
                    out += StreamRequest("ppg_raw", SensorInventory.CANDIDATE_PPG_TYPE, cfg.ppgPeriodUs, 0, requiresBodySensors = false)
                }
                if (includeHr) {
                    out += StreamRequest("heart_rate_bpm", Sensor.TYPE_HEART_RATE, SensorManager.SENSOR_DELAY_NORMAL, 0, requiresBodySensors = true)
                }
            }
            PROFILE_MULTIMODAL_EXP -> {
                out += StreamRequest("accelerometer", Sensor.TYPE_ACCELEROMETER, IMU_PERIOD_US, batchUs)
                out += StreamRequest("gyroscope", Sensor.TYPE_GYROSCOPE, IMU_PERIOD_US, batchUs)
                if (includeExpPpg) {
                    out += StreamRequest("ppg_raw", SensorInventory.CANDIDATE_PPG_TYPE, cfg.ppgPeriodUs, 0, requiresBodySensors = false)
                }
                if (includeHr) {
                    out += StreamRequest("heart_rate_bpm", Sensor.TYPE_HEART_RATE, SensorManager.SENSOR_DELAY_NORMAL, 0, requiresBodySensors = true)
                }
                out += StreamRequest("pressure", Sensor.TYPE_PRESSURE, 100_000, batchUs)
                out += StreamRequest("magnetometer", Sensor.TYPE_MAGNETIC_FIELD, 40_000, batchUs)
                out += StreamRequest("step_counter", Sensor.TYPE_STEP_COUNTER, SensorManager.SENSOR_DELAY_NORMAL, 0)
                out += StreamRequest("light", Sensor.TYPE_LIGHT, SensorManager.SENSOR_DELAY_NORMAL, 0)
                out += StreamRequest("offbody_detect", 34, SensorManager.SENSOR_DELAY_NORMAL, 0)
            }
            PROFILE_GPS_IMU -> {
                out += StreamRequest("accelerometer", Sensor.TYPE_ACCELEROMETER, IMU_PERIOD_US, batchUs)
                out += StreamRequest("gyroscope", Sensor.TYPE_GYROSCOPE, IMU_PERIOD_US, batchUs)
                out += StreamRequest("pressure", Sensor.TYPE_PRESSURE, 100_000, batchUs)
                out += StreamRequest("step_counter", Sensor.TYPE_STEP_COUNTER, SensorManager.SENSOR_DELAY_NORMAL, 0)
                if (includeHr) {
                    out += StreamRequest("heart_rate_bpm", Sensor.TYPE_HEART_RATE, SensorManager.SENSOR_DELAY_NORMAL, 0, requiresBodySensors = true)
                }
            }
            PROFILE_IMU_HR -> {
                out += StreamRequest("accelerometer", Sensor.TYPE_ACCELEROMETER, IMU_PERIOD_US, batchUs)
                out += StreamRequest("gyroscope", Sensor.TYPE_GYROSCOPE, IMU_PERIOD_US, batchUs)
                if (includeHr) {
                    out += StreamRequest("heart_rate_bpm", Sensor.TYPE_HEART_RATE, SensorManager.SENSOR_DELAY_NORMAL, 0, requiresBodySensors = true)
                }
            }
            else -> {
                out += StreamRequest("accelerometer", Sensor.TYPE_ACCELEROMETER, IMU_PERIOD_US, batchUs)
                out += StreamRequest("gyroscope", Sensor.TYPE_GYROSCOPE, IMU_PERIOD_US, batchUs)
                if (includeHr) {
                    out += StreamRequest("heart_rate_bpm", Sensor.TYPE_HEART_RATE, SensorManager.SENSOR_DELAY_NORMAL, 0, requiresBodySensors = true)
                }
            }
        }
        // Per-stream cfg overrides on top of the preset: enables drop streams,
        // accel period/latency and step latency replace the preset values.
        return out
            .filter { req ->
                when (req.stream) {
                    "accelerometer" -> cfg.accelEnabled
                    "step_counter" -> cfg.stepCounterEnabled
                    "offbody_detect" -> cfg.offbodyEnabled
                    "heart_rate_bpm" -> cfg.heartRateEnabled
                    "ppg_raw" -> cfg.ppgRawEnabled
                    "ambient_light" -> cfg.lightEnabled
                    "pressure" -> cfg.pressureEnabled
                    else -> true
                }
            }
            .map { req ->
                when (req.stream) {
                    "accelerometer" -> req.copy(
                        periodUs = cfg.accelPeriodUs,
                        maxLatencyUs = when {
                            profile == PROFILE_ECO || useFifo -> latencyUs(cfg.accelFifoLatencyUs)
                            else -> 0
                        },
                    )
                    "step_counter" -> req.copy(
                        maxLatencyUs = when {
                            profile == PROFILE_ECO || useFifo -> latencyUs(cfg.stepFifoLatencyUs)
                            else -> 0
                        },
                    )
                    "pressure" -> req.copy(
                        periodUs = cfg.pressurePeriodUs,
                        maxLatencyUs = if (profile == PROFILE_ECO || useFifo) latencyUs(cfg.pressureFifoLatencyUs) else 0,
                    )
                    "ambient_light" -> req.copy(
                        periodUs = cfg.lightPeriodUs,
                        maxLatencyUs = latencyUs(cfg.lightFifoLatencyUs),
                    )
                    "ppg_raw" -> req.copy(periodUs = cfg.ppgPeriodUs)
                    else -> req
                }
            }
        }
    }

    init {
        activeInstance = this
    }

    private val sm = context.getSystemService(Context.SENSOR_SERVICE) as SensorManager
    private val lm = context.getSystemService(Context.LOCATION_SERVICE) as? LocationManager
    private val queue = ArrayBlockingQueue<QueuedSample>(QUEUE_CAPACITY)
    private val stopped = AtomicBoolean(true)
    private val batchDrainPending = AtomicBoolean(false)
    private val burstActive = AtomicBoolean(false)
    private val writerFailed = AtomicBoolean(false)

    /** Releases the PPG-burst wake lock exactly once; invoked by the finalizer, [stop] or a wrist pause. */
    @Volatile
    private var burstRelease: (() -> Unit)? = null

    /**
     * Invoked (on the writer thread) when an I/O error kills the drain pipeline.
     * The service uses this to stop gracefully instead of silently losing data while
     * the notification still claims recording.
     */
    @Volatile
    var onWriterFailure: ((Throwable) -> Unit)? = null

    private var sensorThread: HandlerThread? = null
    private var sensorHandler: Handler? = null
    private var writerThread: HandlerThread? = null
    private var writerHandler: Handler? = null

    @Volatile
    private var activeManifest: SessionManifest? = null
    private var activeStreams = ConcurrentHashMap<String, ActiveStream>()
    private var activeLocationListener: LocationListener? = null

    // Burst writers survive between duty-cycled bursts so per-stream chunk and sample
    // sequence numbers stay monotonic: the server rejects a re-used
    // (session_id, stream, sequence) tuple under a different chunk id.
    private val burstWriters = ConcurrentHashMap<String, ChunkWriter>()
    /** Bumped when a wrist pause cuts a burst, so its late finalizer never restores streams. */
    private val burstGeneration = AtomicInteger(0)
    private var startedElapsedMs: Long = 0L
    private val queueDrops = AtomicLong(0L)
    private val markerCounter = AtomicInteger(0)
    private var lastHrBpm: Float? = null

    // --- Optical mutual exclusion + solo HR cross-check bursts -----------------
    private val opticalCoordinator = OpticalModeCoordinator()
    @Volatile
    private var burstTrackSoloHr: Boolean = false
    private var burstSoloHrCount: Int = 0
    private val burstSoloHrValues = ArrayList<Float>(64)
    @Volatile
    private var soloHrFinalCount: Int = 0
    @Volatile
    private var soloHrFinalVerdict: PpgVerdict = PpgVerdict.NO_VERDICT
    @Volatile
    private var sessionConfig: WatchConfig = WatchConfig.DEFAULTS
    private var activeChunkMaxDurationNs: Long = 0L
    private val optionalWriters = ConcurrentHashMap<String, ChunkWriter>()

    /** Service schedules the 5 s interleaved solo-HR follow-up on this callback. */
    @Volatile
    var onSoloHrInterleave: (() -> Unit)? = null

    // --- Battery shedding policy (fed by the service on battery/action changes) --
    private val sheddingPolicy = SensorSheddingPolicy()
    @Volatile
    private var lastBatteryPct: Int = -1
    @Volatile
    private var lastCharging: Boolean = false
    private val shedAppliedTierLock = Any()
    @Volatile
    private var shedAppliedTier: ShedTier = ShedTier.FULL
    private val shedStreams = ConcurrentHashMap<String, ActiveStream>()
    private val shedTierARequests = ConcurrentHashMap<String, StreamRequest>()
    private val optionalDescriptorsLock = Any()

    // --- Motion-gated Tier B state (writer decides, sensor thread registers) ----
    private val motionGateLock = Any()
    @Volatile
    private var tierBConfigured: Boolean = false
    private var tierBRequestedOn: Boolean = false
    private var tierBOnSinceMs: Long = -1L
    private var tierBNextEnableAttemptMs: Long = 0L
    private val tierBActiveIntervals = ArrayDeque<LongArray>()
    private var motionDetectedSinceMs: Long = -1L
    private var lastMotionSignalMs: Long = 0L
    private val motionMagWindow = FloatArray(MOTION_MAG_WINDOW)
    private var motionMagIndex: Int = 0
    private var motionMagCount: Int = 0
    private var motionMagSum: Double = 0.0
    private var motionMagSqSum: Double = 0.0
    private val pressureMotionGate = PressureMotionGate()
    private val dynamicStreamsLock = Any()

    // --- Tier C sentinels --------------------------------------------------------
    @Volatile
    var onSignificantMotion: (() -> Unit)? = null
    private var significantMotionSensor: Sensor? = null
    @Volatile
    private var significantMotionRequested: Boolean = false
    private data class ShadowTrigger(
        val label: String,
        val sensor: Sensor,
        val listener: TriggerEventListener,
    )
    private val shadowTriggers = ArrayList<ShadowTrigger>()
    private val significantMotionListener = object : TriggerEventListener() {
        override fun onTrigger(event: TriggerEvent?) {
            if (stopped.get()) return
            significantMotionRequested = false
            // Re-arm the one-shot sentinel immediately so a miss cannot leave it dead.
            if (wristSuspended || opticalCoordinator.mode == OpticalModeCoordinator.OpticalMode.PAUSED) {
                sensorHandler?.post { armSignificantMotion() } ?: runCatching { armSignificantMotion() }
            }
            onSignificantMotion?.invoke()
        }
    }

    // --- Calibration dataset mode ------------------------------------------------
    private val calibrationLock = Any()
    @Volatile
    private var calibrationActive: Boolean = false
    @Volatile
    private var calibrationGeneration: Int = 0
    private var calibrationPending: Runnable? = null
    private var calibrationOnComplete: (() -> Unit)? = null
    @Volatile
    private var lightLastAcceptedNs: Long = Long.MIN_VALUE

    val isCalibrationActive: Boolean
        get() = calibrationActive

    val isShedTier: ShedTier
        get() = sheddingPolicy.tier

    /** True while capture is live and not parked/paused off-wrist. */
    val isActivelyRecording: Boolean
        get() = !stopped.get() && activeManifest != null && !wristSuspended && !suspendInProgress &&
            wornGate.state != WornGateState.PAUSED

    val isSoloHrPending: Boolean
        get() = opticalCoordinator.isSoloHrPending

    fun consumeSoloHrPending(): Boolean = opticalCoordinator.consumeSoloHrPending()

    fun cancelSoloHrPending() {
        opticalCoordinator.cancelSoloHrPending()
    }

    /** Written on the writer thread, read from the main thread when gating PPG bursts. */
    @Volatile
    private var lastOffBody: Float? = null
    private var lastSampleUtcMs: Long? = null
    private var lastStateTickMs: Long = 0L

    /**
     * Debounced on-body state. Starts true (unknown must not change existing behaviour);
     * flipped by [WristHysteresis] as off-body readings are drained.
     */
    @Volatile
    var wristOn: Boolean = true
        private set

    /** True while continuous capture is unregistered because the watch is off-wrist. */
    @Volatile
    private var wristSuspended = false

    /**
     * True from suspend start until streams are parked. Resume requests arriving in
     * this window must not run ahead of the park: they would clear [pausedStreams]
     * before it is populated and lose the streams permanently (live evidence: a
     * session stuck paused with only off-body registered). Guarded by check on the
     * sensor thread; resume retries after the park completes.
     */
    @Volatile
    private var suspendInProgress = false

    /** Set when resume was requested mid-suspend; consumed once the park completes. */
    @Volatile
    private var resumeRequested = false

    /** Continuous streams unregistered during a wrist pause, restored on resume. */
    private val pausedStreams = ConcurrentHashMap<String, ActiveStream>()
    private val wristHysteresis = WristHysteresis()
    private var pausedLocation = false

    // Fusion worn gate (stillness epochs + steps + PPG confirmation). The
    // optical hysteresis above remains the fast off path; fusion adds the
    // desk false-1 defence and step/PPG resume authorities.
    private val wornGate = WornFusionGate()
    private val epochAccel = ArrayList<FloatArray>(2048)
    private var epochStartElapsedMs: Long = 0L
    private var epochStepsStart: Long? = null
    private var lastStepCount: Long? = null
    @Volatile
    private var confirmingBurst = false
    // Lightweight running PPG burst DC accumulators (writer-thread confined).
    // Replaces an unbounded per-burst ArrayList to keep memory flat on 440 MB watches.
    private var burstPpgCount: Int = 0
    private var burstPpgSum: Double = 0.0
    @Volatile
    private var burstTrackPpgStats: Boolean = false

    // Backstop for sensors that emit a single off-body event per state change: confirm
    // the pause (or resume) after 60 s even if no further reading arrives. The on-side
    // arm is essential on this HAL, whose off-body events are sparse change-only samples.
    @Volatile
    private var wristOffCheckScheduled = false
    private val wristOffTimeout = Runnable {
        wristOffCheckScheduled = false
        if (!stopped.get()) {
            handleWristTransition(wristHysteresis.onElapsed(SystemClock.elapsedRealtime()))
            if (wristHysteresis.offPending || wristHysteresis.onPending) scheduleWristOffCheck()
        }
    }

    /**
     * Invoked from the writer thread when the wrist state flips. The service turns these
     * into the actual sensor/alarm changes (and never blocks the writer).
     */
    @Volatile
    var onWristOff: (() -> Unit)? = null

    @Volatile
    var onWristOn: (() -> Unit)? = null

    @Volatile
    var screenInteractive: Boolean = true

    val sessionId: String?
        get() = activeManifest?.sessionId

    /**
     * True when the watch is off-wrist *or* the on-body state is still unknown:
     * optical bursts must never fire blind and burn the LED off-wrist.
     */
    val isOffBody: Boolean
        get() = lastOffBody != 1.0f

    fun requestsForProfile(
        profile: String,
        useFifo: Boolean,
        includeHr: Boolean,
        includeExpPpg: Boolean,
        cfg: WatchConfig = WatchConfig.DEFAULTS,
    ): List<StreamRequest> = buildStreamRequests(profile, useFifo, includeHr, includeExpPpg, cfg)
    /** Live wrist-gating switch; disabling it while suspended resumes capture. */
    @Volatile
    var wristGatingEnabled: Boolean = true
        private set

    fun setWristGatingEnabled(enabled: Boolean) {
        wristGatingEnabled = enabled
        if (!enabled && wristSuspended) resumeCapture()
    }

    /** Live threshold update; the pending off/on streak is forgotten (see WristHysteresis). */
    fun setWristThresholds(offReadings: Int, offConfirmSec: Int, onReadings: Int) {
        wristHysteresis.updateThresholds(
            newOffReadings = offReadings,
            offDurationMs = offConfirmSec * 1_000L,
            newOnReadings = onReadings,
        )
    }

    fun setWristThresholds(cfg: WatchConfig) {
        setWristThresholds(cfg.wristOffReadingsToConfirm, cfg.wristOffConfirmSec, cfg.wristOnReadingsToConfirm)
    }

    @Volatile
    private var activeLocationIntervalMs: Long = 1_000L

    fun start(profile: String, customRequests: List<StreamRequest>? = null): SessionManifest {
        check(stopped.get()) { "Collector already active" }
        val prefs = Prefs(context)
        // A capture start is where deferred (restart-required) config becomes effective.
        val cfg = prefs.consumePendingConfig()
        wristGatingEnabled = cfg.wristGatingEnabled
        activeLocationIntervalMs = cfg.locationIntervalMs
        setWristThresholds(cfg)
        sessionConfig = cfg
        opticalCoordinator.reset()
        sheddingPolicy.reset()
        sheddingPolicy.configure(cfg.batteryLowPct, cfg.batteryCriticalPct)
        val (startBattPct, _) = readBattery(context)
        val startCharging = isCharging()
        lastBatteryPct = startBattPct
        lastCharging = startCharging
        val startTier = sheddingPolicy.update(startBattPct, startCharging, cfg.batterySaverEnabled)
        synchronized(shedAppliedTierLock) { shedAppliedTier = startTier }
        shedStreams.clear()
        shedTierARequests.clear()
        tierBConfigured = profile == PROFILE_ECO && (cfg.motionGatedImuEnabled || cfg.rotationVectorEnabled || cfg.magnetometerEnabled)
        synchronized(motionGateLock) {
            tierBRequestedOn = false
            tierBOnSinceMs = -1L
            tierBNextEnableAttemptMs = 0L
            tierBActiveIntervals.clear()
            motionDetectedSinceMs = -1L
            lastMotionSignalMs = 0L
            motionMagIndex = 0
            motionMagCount = 0
            motionMagSum = 0.0
            motionMagSqSum = 0.0
        }
        synchronized(calibrationLock) {
            calibrationActive = false
            calibrationGeneration += 1
            calibrationPending = null
            calibrationOnComplete = null
        }
        significantMotionRequested = false
        significantMotionSensor = null
        shadowTriggers.clear()
        lightLastAcceptedNs = Long.MIN_VALUE
        burstTrackSoloHr = false
        burstSoloHrCount = 0
        burstSoloHrValues.clear()
        optionalWriters.clear()
        val requests = customRequests ?: requestsForProfile(
            profile = profile,
            useFifo = cfg.fifoBatchingEnabled,
            includeHr = cfg.heartRateEnabled || profile == PROFILE_IMU_HR,
            includeExpPpg = cfg.ppgRawEnabled || profile == PROFILE_PPG_EXP || profile == PROFILE_MULTIMODAL_EXP,
            cfg = cfg,
        )
        require(requests.isNotEmpty()) { "No streams enabled for profile $profile" }

        val sThread = HandlerThread("potaeto-wear-sensors").apply { start() }
        val wThread = HandlerThread("potaeto-wear-writer").apply { start() }
        sensorThread = sThread
        writerThread = wThread
        sensorHandler = Handler(sThread.looper)
        writerHandler = Handler(wThread.looper)

        val sid = "ws_${UUID.randomUUID().toString().replace("-", "").take(20)}"
        val chunksDir = store.chunksDir(sid)
        val clockRes = prefs.resolveClockNow(
            rawNowUtcMs = System.currentTimeMillis(),
            elapsedMs = SystemClock.elapsedRealtime(),
            bootCount = ClockHealth.bootCount(context),
        )
        val anchorUtc = clockRes.utcMs
        val anchorElapsed = SystemClock.elapsedRealtimeNanos()
        startedElapsedMs = SystemClock.elapsedRealtime()
        pressureMotionGate.configure(
            enabled = profile == PROFILE_ECO && cfg.pressureMotionGated,
            nowMs = startedElapsedMs,
        )
        queueDrops.set(0L)
        markerCounter.set(0)
        lastHrBpm = null
        lastOffBody = null
        lastSampleUtcMs = null
        lastStateTickMs = 0L
        wristOn = true
        wristSuspended = false
        suspendInProgress = false
        resumeRequested = false
        wornGate.reset()
        epochAccel.clear()
        epochStartElapsedMs = 0L
        epochStepsStart = null
        lastStepCount = null
        confirmingBurst = false
        burstTrackPpgStats = false
        burstPpgCount = 0
        burstPpgSum = 0.0
        wristOffCheckScheduled = false
        pausedStreams.clear()
        wristHysteresis.reset()
        pausedLocation = false
        burstActive.set(false)
        batchDrainPending.set(false)
        queue.clear()
        stopped.set(false)

        val descriptors = mutableListOf<StreamDescriptor>()
        val notes = mutableListOf<String>()
        when (clockRes.source) {
            ClockSource.SERVER_CORRECTED -> notes += "clock_corrected_from_server"
            ClockSource.UNTRUSTED -> notes += "clock_untrusted"
            ClockSource.SYSTEM -> Unit
        }
        val streamsMap = ConcurrentHashMap<String, ActiveStream>()
        val chunkMaxDurationNs = when {
            cfg.chunkMaxDurationSec > 0 -> cfg.chunkMaxDurationSec * 1_000_000_000L
            profile == PROFILE_ECO -> ECO_CHUNK_MAX_NS
            else -> ChunkWriter.DEFAULT_MAX_DURATION_NS
        }
        activeChunkMaxDurationNs = chunkMaxDurationNs
        val optionalStream = { stream: String -> stream in TIER_A_STREAMS || stream in TIER_B_STREAMS }

        val hasBodyPerm = ContextCompat.checkSelfPermission(
            context,
            Manifest.permission.BODY_SENSORS,
        ) == PackageManager.PERMISSION_GRANTED

        for (req in requests) {
            if (profile == PROFILE_ECO && req.stream in TIER_A_STREAMS && !sheddingPolicy.allowTierA()) {
                // Keep the request so a later charge / >=25% recovery can register it.
                shedTierARequests[req.stream] = req
                continue
            }
            if (req.stream in TIER_B_STREAMS && !sheddingPolicy.allowTierB()) {
                descriptors += StreamDescriptor(
                    stream = req.stream,
                    sensorType = req.sensorType,
                    sensorStringType = "",
                    sensorName = "",
                    sensorVendor = "",
                    requestedPeriodUs = req.periodUs,
                    requestedMaxLatencyUs = req.maxLatencyUs,
                    minDelayUs = 0,
                    fifoMaxEventCount = 0,
                    registered = false,
                    note = "shed_battery",
                )
                continue
            }
            if (req.requiresBodySensors && !hasBodyPerm) {
                notes += "${req.stream}:BODY_SENSORS_denied"
                descriptors += StreamDescriptor(
                    stream = req.stream,
                    sensorType = req.sensorType,
                    sensorStringType = "",
                    sensorName = "",
                    sensorVendor = "",
                    requestedPeriodUs = req.periodUs,
                    requestedMaxLatencyUs = req.maxLatencyUs,
                    minDelayUs = 0,
                    fifoMaxEventCount = 0,
                    registered = false,
                    note = "permission_denied",
                )
                continue
            }

            val candidates = sm.getSensorList(req.sensorType)
            val sensor = candidates.firstOrNull { it.isWakeUpSensor == req.preferWakeUp } ?: candidates.firstOrNull()
            if (sensor == null) {
                notes += "${req.stream}:${if (optionalStream(req.stream)) "unavailable" else "sensor_missing"}"
                descriptors += StreamDescriptor(
                    stream = req.stream,
                    sensorType = req.sensorType,
                    sensorStringType = "",
                    sensorName = "",
                    sensorVendor = "",
                    requestedPeriodUs = req.periodUs,
                    requestedMaxLatencyUs = req.maxLatencyUs,
                    minDelayUs = 0,
                    fifoMaxEventCount = 0,
                    registered = false,
                    note = if (optionalStream(req.stream)) "unavailable" else "sensor_missing",
                )
                continue
            }

            val listener = createStreamListener(req.stream)

            val effectiveLatencyUs = clampFifoLatencyUs(req.maxLatencyUs, req.periodUs, sensor.fifoMaxEventCount)
            val ok = try {
                sm.registerListener(listener, sensor, req.periodUs, effectiveLatencyUs, sensorHandler)
            } catch (sec: SecurityException) {
                notes += "${req.stream}:security_exception"
                false
            }

            descriptors += StreamDescriptor(
                stream = req.stream,
                sensorType = sensor.type,
                sensorStringType = sensor.stringType.orEmpty(),
                sensorName = sensor.name.orEmpty(),
                sensorVendor = sensor.vendor.orEmpty(),
                requestedPeriodUs = req.periodUs,
                requestedMaxLatencyUs = effectiveLatencyUs,
                minDelayUs = sensor.minDelay,
                fifoMaxEventCount = sensor.fifoMaxEventCount,
                registered = ok,
                note = when {
                    ok -> null
                    optionalStream(req.stream) -> "unavailable"
                    else -> "register_failed"
                },
            )
            if (ok) {
                streamsMap[req.stream] = ActiveStream(
                    stream = req.stream,
                    writer = ChunkWriter(
                        chunksDir = chunksDir,
                        sessionId = sid,
                        stream = req.stream,
                        maxDurationNs = chunkMaxDurationNs,
                    ),
                    tracker = DataQualityTracker(expectedPeriodUs = req.periodUs),
                    listener = listener,
                    sensor = sensor,
                    periodUs = req.periodUs,
                    maxLatencyUs = effectiveLatencyUs,
                )
            }
        }

        if (streamsMap.isEmpty()) {
            stopped.set(true)
            shutdownThreads()
            throw IllegalStateException("No requested sensors could be registered (${notes.joinToString()})")
        }

        // Virtual marker stream for button/UI annotations (chunk omitted if no markers recorded).
        streamsMap["event_marker"] = ActiveStream(
            stream = "event_marker",
            writer = ChunkWriter(
                chunksDir = chunksDir,
                sessionId = sid,
                stream = "event_marker",
                maxDurationNs = chunkMaxDurationNs,
            ),
            tracker = DataQualityTracker(expectedPeriodUs = 0),
            listener = object : SensorEventListener {
                override fun onSensorChanged(event: SensorEvent) = Unit
                override fun onAccuracyChanged(s: Sensor, accuracy: Int) = Unit
            },
        )
        descriptors += StreamDescriptor(
            stream = "event_marker",
            sensorType = -1001,
            sensorStringType = "com.potaeto.wear.event_marker",
            sensorName = "User Event Marker",
            sensorVendor = "Potaeto",
            requestedPeriodUs = 0,
            requestedMaxLatencyUs = 0,
            minDelayUs = 0,
            fifoMaxEventCount = 0,
            registered = true,
        )

        // Explicit opt-in LocationManager stream (GPS + Network) for gps_imu profile or user opt-in.
        val wantsLocation = profile == PROFILE_GPS_IMU || cfg.locationEnabled
        if (wantsLocation) {
            val hasLocPerm = ContextCompat.checkSelfPermission(
                context,
                Manifest.permission.ACCESS_FINE_LOCATION,
            ) == PackageManager.PERMISSION_GRANTED
            val locMgr = lm
            if (!hasLocPerm || locMgr == null) {
                notes += if (locMgr == null) "location:service_missing" else "location:FINE_LOCATION_denied"
            } else {
                val locListener = object : LocationListener {
                    override fun onLocationChanged(loc: Location) {
                        if (stopped.get()) return
                        val elapsed = loc.elapsedRealtimeNanos.takeIf { it > 0L } ?: SystemClock.elapsedRealtimeNanos()
                        val vec = floatArrayOf(
                            loc.latitude.toFloat(),
                            loc.longitude.toFloat(),
                            if (loc.hasAltitude()) loc.altitude.toFloat() else 0f,
                            if (loc.hasAccuracy()) loc.accuracy else -1f,
                            if (loc.hasSpeed()) loc.speed else 0f,
                            if (loc.hasBearing()) loc.bearing else 0f,
                        )
                        if (!queue.offer(QueuedSample("location", elapsed, if (loc.hasAccuracy()) 3 else 1, vec))) {
                            queueDrops.incrementAndGet()
                        }
                    }

                    @Deprecated("Required on API 28")
                    override fun onStatusChanged(provider: String?, status: Int, extras: android.os.Bundle?) = Unit
                    override fun onProviderEnabled(provider: String) = Unit
                    override fun onProviderDisabled(provider: String) = Unit
                }
                var anyLoc = false
                for (provider in listOf(LocationManager.GPS_PROVIDER, LocationManager.NETWORK_PROVIDER)) {
                    runCatching {
                        if (locMgr.isProviderEnabled(provider)) {
                            locMgr.requestLocationUpdates(provider, cfg.locationIntervalMs, 0f, locListener, sensorHandler?.looper)
                            anyLoc = true
                        }
                    }
                }
                if (anyLoc) {
                    activeLocationListener = locListener
                    streamsMap["location"] = ActiveStream(
                        stream = "location",
                        writer = ChunkWriter(
                            chunksDir = chunksDir,
                            sessionId = sid,
                            stream = "location",
                            maxDurationNs = chunkMaxDurationNs,
                        ),
                        tracker = DataQualityTracker(expectedPeriodUs = (cfg.locationIntervalMs * 1_000L).toInt()),
                        listener = object : SensorEventListener {
                            override fun onSensorChanged(event: SensorEvent) = Unit
                            override fun onAccuracyChanged(s: Sensor, accuracy: Int) = Unit
                        },
                    )
                    descriptors += StreamDescriptor(
                        stream = "location",
                        sensorType = -1002,
                        sensorStringType = "android.location.gps",
                        sensorName = "GNSS / Fused Location",
                        sensorVendor = "Android",
                        requestedPeriodUs = (cfg.locationIntervalMs * 1_000L).toInt(),
                        requestedMaxLatencyUs = 0,
                        minDelayUs = (cfg.locationIntervalMs * 1_000L).toInt(),
                        fifoMaxEventCount = 0,
                        registered = true,
                    )
                } else {
                    notes += "location:no_enabled_provider"
                }
            }
        }

        activeStreams = streamsMap
        val (battPct, battTemp) = readBattery(context)
        val manifest = SessionManifest(
            schemaVersion = 1,
            sessionId = sid,
            devicePseudonym = prefs.deviceName,
            appVersion = AppVersion.current(context).versionName,
            firmwareFingerprint = Build.FINGERPRINT,
            osSdk = Build.VERSION.SDK_INT,
            profile = profile,
            status = "recording",
            startedAtIso = Instant.ofEpochMilli(anchorUtc).toString(),
            tzOffsetMin = TimeZone.getDefault().getOffset(anchorUtc) / 60_000,
            anchorUtcMs = anchorUtc,
            anchorElapsedNs = anchorElapsed,
            streams = descriptors,
            batteryStart = if (battPct >= 0) battPct else null,
            notes = notes,
            configRevision = prefs.cfgRevision.takeIf { it > 0 },
        )
        activeManifest = manifest
        // Publish the live id to the process-wide store *before* the manifest hits disk:
        // recovery/pruning running on the uploader thread must never see a "recording"
        // manifest without knowing a writer is still live for it.
        SessionStore.markSessionActive(sid)
        store.saveManifest(manifest)
        publishSnapshot(battPct, battTemp)
        drainPendingMarkers()
        registerShadowDetectors()
        if (profile != PROFILE_ECO) {
            scheduleDrain()
        }
        return manifest
    }

    /**
     * Flush hardware FIFOs, drain queued samples to disk, and optionally seal active
     * `.tmp` chunks into finalized `.ndjson.gz` files so periodic sync uploads up to NOW.
     *
     * @return true when the posted drain (and requested seal) finished within the
     *         timeout; false when the writer was unavailable or still busy, in which
     *         case callers must not assume the latest chunks are sealed/uploadable.
     */
    fun flushAndDrain(sealChunks: Boolean = false): Boolean {
        if (stopped.get()) return false
        for (active in activeStreams.values) {
            runCatching { sm.flush(active.listener) }
        }
        // Give SensorManager callbacks up to 250ms to push flushed hardware FIFO events into queue
        runCatching { Thread.sleep(250L) }
        val manifest = activeManifest ?: return false
        val wHandler = writerHandler ?: return false
        val latch = CountDownLatch(1)
        val posted = wHandler.post {
            try {
                runCatching {
                    drainQueueLocked(manifest)
                    if (sealChunks) {
                        for (active in activeStreams.values) {
                            active.writer.rotateNow()
                        }
                        SessionStore.invalidatePendingCount()
                    }
                    val (battPct, battTemp) = readBattery(context)
                    publishSnapshot(battPct, battTemp)
                }.onFailure { handleWriterFailure(it) }
            } finally {
                latch.countDown()
            }
        }
        return posted && latch.await(4, TimeUnit.SECONDS)
    }

    /**
     * Off-wrist pause: unregister every continuous sensor except `offbody_detect`,
     * cut any optical burst short, and seal the open chunks so everything recorded
     * up to the pause can be uploaded while the watch sleeps.
     *
     * The session stays live: manifest stream descriptors are unchanged and the
     * gap is visible as a jump in sample timestamps.
     *
     * @param onSealed invoked once the chunk seal has finished (or could not start),
     *        so the caller can release its wake lock only after the disk work is done.
     */
    fun suspendCapture(onSealed: (() -> Unit)? = null) {
        val sHandler = sensorHandler
        if (sHandler == null) {
            onSealed?.invoke()
            return
        }
        sHandler.post {
            if (stopped.get() || wristSuspended || suspendInProgress) {
                onSealed?.invoke()
                return@post
            }
            suspendInProgress = true
            // Without an off-body sensor there is no way to notice the wrist coming
            // back, so never pause in that case.
            if (activeStreams["offbody_detect"] == null) {
                suspendInProgress = false
                onSealed?.invoke()
                return@post
            }
            wristSuspended = true
            cancelWristOffCheck()
            pauseOptical(SystemClock.elapsedRealtime())
            // Invalidate the pending burst finalizer: after a later resume it must not
            // re-add listeners that this pause unregistered.
            burstGeneration.incrementAndGet()

            // A held PPG burst wake lock must not outlive the pause.
            burstRelease?.let { release ->
                burstRelease = null
                runCatching { release() }
            }
            burstActive.set(false)

            // Ask the hardware FIFOs to push what they still hold into the callback
            // queue; the listeners stay registered until that data is on disk.
            for (entry in activeStreams.values) {
                runCatching { sm.flush(entry.listener) }
            }

            val wHandler = writerHandler
            if (wHandler == null) {
                unregisterForPause()
                suspendInProgress = false
                if (resumeRequested) {
                    resumeRequested = false
                    resumeCapture()
                }
                onSealed?.invoke()
                return@post
            }
            // Let the flushed callbacks land on the sensor thread, then seal them.
            wHandler.postDelayed({
                if (stopped.get()) {
                    suspendInProgress = false
                    onSealed?.invoke()
                    return@postDelayed
                }
                runCatching {
                    drainQueueLocked(activeManifest)
                    sealOpenChunks()
                }.onFailure { handleWriterFailure(it) }
                sHandler.post {
                    unregisterForPause()
                    suspendInProgress = false
                    val wantsResume = resumeRequested
                    resumeRequested = false
                    wHandler.post {
                        try {
                            drainQueueLocked(activeManifest)
                            sealOpenChunks()
                            SessionStore.invalidatePendingCount()
                            val (battPct, battTemp) = readBattery(context)
                            publishSnapshot(battPct, battTemp)
                        } catch (err: Throwable) {
                            handleWriterFailure(err)
                        } finally {
                            if (wantsResume) resumeCapture()
                            onSealed?.invoke()
                        }
                    }
                }
            }, 250L)
        }
    }

    /**
     * Runs on the sensor thread: parks every continuous stream except the
     * off-body detector AND the step counter. The step counter is the
     * paused-state resume sentinel: the sensor hub keeps counting steps
     * during AP suspend at ~µA cost, and its increments are worn-proof
     * that needs no optical burst (see WornFusionGate.onSteps).
     */
    private fun unregisterForPause() {
        setTierBRequested(false, SystemClock.elapsedRealtime())
        for ((name, entry) in activeStreams) {
            if (name == "offbody_detect" || name == "event_marker" || name == "step_counter") continue
            runCatching { sm.unregisterListener(entry.listener) }
            if (!entry.dutyCycled) pausedStreams[name] = entry
            activeStreams.remove(name, entry)
        }
        activeLocationListener?.let { loc ->
            runCatching { lm?.removeUpdates(loc) }
            pausedLocation = true
        }
        armSignificantMotion()
    }

    /** Runs on the writer thread: finalize every open chunk (streams and bursts). */
    private fun sealOpenChunks() {
        val open = activeStreams.values + pausedStreams.values
        for (entry in open) entry.writer.rotateNow()
        for (writer in burstWriters.values) writer.rotateNow()
        for (entry in open) entry.writer.flushBuffer()
    }

    /**
     * Wrist back: re-register the continuous streams [suspendCapture] parked and keep
     * writing into the same session (chunk/sample sequences continue, no new manifest).
     */
    fun resumeCapture() {
        val sHandler = sensorHandler ?: return
        sHandler.post {
            if (stopped.get()) return@post
            if (suspendInProgress) {
                // Park still in flight: defer until unregisterForPause has run and
                // pausedStreams is populated; the suspend completion path re-invokes.
                resumeRequested = true
                return@post
            }
            if (!wristSuspended) return@post
            wristSuspended = false
            opticalCoordinator.resume()
            disarmSignificantMotion()
            pressureMotionGate.onResume(SystemClock.elapsedRealtime())
            for ((name, entry) in pausedStreams) {
                if (name in TIER_A_STREAMS && !sheddingPolicy.allowTierA()) {
                    shedStreams[name] = entry
                    continue
                }
                if (name == "pressure" && !pressureGateAllowsRestore()) {
                    shedStreams[name] = entry
                    continue
                }
                val sensor = entry.sensor ?: continue
                val ok = runCatching {
                    sm.registerListener(entry.listener, sensor, entry.periodUs, entry.maxLatencyUs, sHandler)
                }.getOrDefault(false)
                if (ok) activeStreams[name] = entry
            }
            pausedStreams.clear()
            if (sheddingPolicy.allowTierA()) restoreShedStreams()
            if (pausedLocation) {
                pausedLocation = false
                activeLocationListener?.let { loc ->
                    for (provider in listOf(LocationManager.GPS_PROVIDER, LocationManager.NETWORK_PROVIDER)) {
                        runCatching {
                            if (lm?.isProviderEnabled(provider) == true) {
                                lm?.requestLocationUpdates(provider, activeLocationIntervalMs, 0f, loc, sHandler.looper)
                            }
                        }
                    }
                }
            }
            drainPendingMarkers()
            writerHandler?.post {
                val (battPct, battTemp) = readBattery(context)
                publishSnapshot(battPct, battTemp)
            }
        }
    }

    /**
     * Transient duty-cycled PPG + HR burst inside [PROFILE_ECO]: samples optical PPG
     * briefly, then unregisters & seals the burst chunk so optical LEDs stay OFF >97% of the time.
     */
    fun triggerPpgBurst(
        durationMs: Long = 0L,
        isConfirmation: Boolean = false,
        onFinished: (BurstOutcome) -> Unit = {},
    ) = runPpgBurst(durationMs, isConfirmation, onFinished)

    fun runPpgBurst(
        durationMs: Long = 0L,
        isConfirmation: Boolean = false,
        onFinished: (BurstOutcome) -> Unit = {},
    ) {
        runPpgBurstInternal(durationMs, isConfirmation, calibration = false, onFinished)
    }

    private fun runPpgBurstInternal(
        durationMs: Long,
        isConfirmation: Boolean,
        calibration: Boolean,
        onFinished: (BurstOutcome) -> Unit,
    ) {
        val manifest = activeManifest
        val sHandler = sensorHandler
        val wHandler = writerHandler
        if (stopped.get() || manifest == null || sHandler == null || wHandler == null) {
            onFinished(BurstOutcome.SKIPPED)
            return
        }
        if (!calibration) {
            if (calibrationActive) {
                onFinished(BurstOutcome.SKIPPED)
                return
            }
            if (!isConfirmation && (isOffBody || wristSuspended)) {
                // Routine burst off-wrist (or on-body state not known yet): skip
                // the optical burst. Confirmation bursts bypass this: they are
                // the mechanism that decides worn-vs-desk, including while the
                // fusion gate is paused or the optical reading says off-body.
                onFinished(BurstOutcome.SKIPPED)
                return
            }
            // Live cfg (applied bundle) governs duration, enables and the battery gate.
            val cfgCheck = Prefs(context).appliedConfig()
            if (!cfgCheck.ppgBurstEnabled) {
                onFinished(BurstOutcome.SKIPPED)
                return
            }
            val tier = refreshBatteryState(cfgCheck)
            if (SensorSheddingPolicy.isOpticalBatteryBlocked(
                    tier = tier,
                    batteryPct = lastBatteryPct,
                    charging = lastCharging,
                    batterySaverEnabled = cfgCheck.batterySaverEnabled,
                    batteryLowPct = cfgCheck.batteryLowPct,
                )
            ) {
                onFinished(BurstOutcome.SKIPPED)
                return
            }
        }
        val cfgNow = if (calibration) sessionConfig else Prefs(context).appliedConfig()
        val effectiveDurationMs = if (durationMs > 0L) {
            durationMs.coerceIn(5_000L, 60_000L)
        } else {
            cfgNow.ppgBurstDurationSec * 1_000L
        }

        val chunksDir = store.chunksDir(manifest.sessionId)
        val hasBodyPerm = ContextCompat.checkSelfPermission(
            context,
            Manifest.permission.BODY_SENSORS,
        ) == PackageManager.PERMISSION_GRANTED

        // Same policy as requestsForProfile: never sample a stream the user disabled.
        val burstReqs = mutableListOf<StreamRequest>()
        if (calibration) {
            // Calibration captures un-gated raw PPG even if routine bursts/config are off.
            burstReqs += StreamRequest("ppg_raw", SensorInventory.CANDIDATE_PPG_TYPE, SensorManager.SENSOR_DELAY_FASTEST, 0, requiresBodySensors = false)
        } else {
            if (cfgNow.ppgRawEnabled) {
                burstReqs += StreamRequest("ppg_raw", SensorInventory.CANDIDATE_PPG_TYPE, cfgNow.ppgPeriodUs, 0, requiresBodySensors = false)
            }
            if (hasBodyPerm && cfgNow.heartRateEnabled && cfgNow.ppgBurstIncludeHr) {
                burstReqs += StreamRequest("heart_rate_bpm", Sensor.TYPE_HEART_RATE, SensorManager.SENSOR_DELAY_NORMAL, 0, requiresBodySensors = true)
            }
        }
        if (burstReqs.isEmpty()) {
            onFinished(BurstOutcome.SKIPPED)
            return
        }
        if (!burstActive.compareAndSet(false, true)) {
            onFinished(BurstOutcome.SKIPPED)
            return
        }
        val allowPaused = isConfirmation || calibration
        if (!opticalCoordinator.tryEnter(
                OpticalModeCoordinator.OpticalMode.PPG_RAW,
                SystemClock.elapsedRealtime(),
                allowWhilePaused = allowPaused,
            )
        ) {
            burstActive.set(false)
            onFinished(BurstOutcome.SKIPPED)
            return
        }

        val trackStats = !calibration && (isConfirmation || (wristGatingEnabled && !wristSuspended && !isOffBody))
        runOnWriter(wHandler) {
            // The burst is really starting: forget any pre-burst HR and DC
            // accumulation so stale data never validates or refutes this window.
            lastHrBpm = null
            burstPpgCount = 0
            burstPpgSum = 0.0
            burstTrackPpgStats = trackStats
        }

        val registeredStreams = ArrayList<ActiveStream>()
        val registeredDescriptors = ArrayList<StreamDescriptor>()
        val replacedStreams = HashMap<String, ActiveStream>()
        val restoreStreams = {
            for (entry in registeredStreams) {
                val previous = replacedStreams[entry.stream]
                if (previous != null) {
                    activeStreams[entry.stream] = previous
                } else {
                    activeStreams.remove(entry.stream, entry)
                }
            }
        }
        try {
            for (req in burstReqs) {
                val candidates = sm.getSensorList(req.sensorType)
                val sensor = candidates.firstOrNull { !it.isWakeUpSensor } ?: candidates.firstOrNull() ?: continue
                val existing = activeStreams[req.stream]
                val writer = existing?.writer ?: burstWriters.getOrPut(req.stream) {
                    ChunkWriter(
                        chunksDir = chunksDir,
                        sessionId = manifest.sessionId,
                        stream = req.stream,
                        maxDurationNs = ChunkWriter.DEFAULT_MAX_DURATION_NS,
                    )
                }
                val tracker = existing?.tracker ?: DataQualityTracker(expectedPeriodUs = req.periodUs)
                val listener = object : SensorEventListener {
                    override fun onSensorChanged(event: SensorEvent) {
                        if (stopped.get() || !burstActive.get()) return
                        val copy = event.values.copyOf()
                        if (!queue.offer(QueuedSample(req.stream, event.timestamp, event.accuracy, copy))) {
                            queueDrops.incrementAndGet()
                        }
                        scheduleBatchDrainOnce()
                    }

                    override fun onAccuracyChanged(s: Sensor, accuracy: Int) = Unit
                }
                val ok = runCatching {
                    sm.registerListener(listener, sensor, req.periodUs, req.maxLatencyUs, sHandler)
                }.getOrDefault(false)
                if (ok) {
                    val entry = ActiveStream(
                        stream = req.stream,
                        writer = writer,
                        tracker = tracker,
                        listener = listener,
                        dutyCycled = true,
                    )
                    val previous = activeStreams.put(req.stream, entry)
                    if (previous != null) replacedStreams[req.stream] = previous
                    registeredStreams += entry
                    registeredDescriptors += StreamDescriptor(
                        stream = req.stream,
                        sensorType = sensor.type,
                        sensorStringType = sensor.stringType.orEmpty(),
                        sensorName = sensor.name.orEmpty(),
                        sensorVendor = sensor.vendor.orEmpty(),
                        requestedPeriodUs = req.periodUs,
                        requestedMaxLatencyUs = req.maxLatencyUs,
                        minDelayUs = sensor.minDelay,
                        fifoMaxEventCount = sensor.fifoMaxEventCount,
                        registered = true,
                        note = "duty_cycled_burst",
                    )
                }
            }
        } catch (err: Throwable) {
            // Writer/registration failure must not strand the burst wake lock.
            for (entry in registeredStreams) {
                runCatching { sm.unregisterListener(entry.listener) }
            }
            restoreStreams()
            burstActive.set(false)
            opticalCoordinator.exit(OpticalModeCoordinator.OpticalMode.PPG_RAW, SystemClock.elapsedRealtime())
            clearBurstStats(wHandler)
            onFinished(BurstOutcome.SKIPPED)
            return
        }
        if (registeredStreams.isEmpty()) {
            burstActive.set(false)
            opticalCoordinator.exit(OpticalModeCoordinator.OpticalMode.PPG_RAW, SystemClock.elapsedRealtime())
            clearBurstStats(wHandler)
            onFinished(BurstOutcome.SKIPPED)
            return
        }

        // Burst streams are part of the session: patch the manifest so a crash or a
        // later register/complete still describes the ppg_raw / heart_rate_bpm chunks
        // instead of leaving them orphaned on the server.
        activeManifest?.let { current ->
            val known = current.streams.mapTo(HashSet()) { it.stream }
            val additions = registeredDescriptors.filter { it.stream !in known }
            if (additions.isNotEmpty()) {
                val patched = current.copy(streams = current.streams + additions)
                activeManifest = patched
                runCatching { store.saveManifest(patched) }
            }
        }

        val released = AtomicBoolean(false)
        // Set only when the timer finalizer runs the burst to its full duration;
        // a pause/stop cut calls release() early and reports SKIPPED (no verdict).
        val burstRanToCompletion = AtomicBoolean(false)
        val generation = burstGeneration.get()
        val release = {
            if (released.compareAndSet(false, true)) {
                burstRelease = null
                opticalCoordinator.exit(OpticalModeCoordinator.OpticalMode.PPG_RAW, SystemClock.elapsedRealtime())
                val outcome = if (burstRanToCompletion.get()) BurstOutcome.COMPLETED else BurstOutcome.SKIPPED
                if (calibration) {
                    clearBurstStats(wHandler)
                } else if (!isConfirmation) {
                    if (outcome == BurstOutcome.COMPLETED && trackStats &&
                        !stopped.get() && !wristSuspended && wristGatingEnabled &&
                        burstGeneration.get() == generation
                    ) {
                        judgeRoutineBurst()
                    } else {
                        clearBurstStats(wHandler)
                    }
                }
                if (!isConfirmation && !calibration &&
                    outcome == BurstOutcome.COMPLETED &&
                    !stopped.get() && !wristSuspended &&
                    burstGeneration.get() == generation &&
                    opticalCoordinator.mode != OpticalModeCoordinator.OpticalMode.PAUSED
                ) {
                    maybeScheduleInterleavedSoloHr()
                }
                onFinished(outcome)
            }
        }
        burstRelease = release

        wHandler.postDelayed(
            object : Runnable {
                override fun run() {
                    try {
                        burstRanToCompletion.set(true)
                        burstActive.set(false)
                        if (stopped.get()) return
                        runCatching {
                            for (entry in registeredStreams) {
                                runCatching { sm.flush(entry.listener) }
                                runCatching { sm.unregisterListener(entry.listener) }
                            }
                            // Hardware optical mode is OFF now: start the 5 s reset cooldown.
                            opticalCoordinator.exit(OpticalModeCoordinator.OpticalMode.PPG_RAW, SystemClock.elapsedRealtime())
                            runCatching { Thread.sleep(150L) }
                            drainQueueLocked(activeManifest)
                            for (entry in registeredStreams) {
                                entry.writer.rotateNow()
                            }
                            SessionStore.invalidatePendingCount()
                            val (battPct, battTemp) = readBattery(context)
                            publishSnapshot(battPct, battTemp)
                        }.onFailure { handleWriterFailure(it) }
                    } finally {
                        // The burst's duty cycle is over: drop its streams from the live
                        // map so later drains/flushes stop touching unregistered listeners.
                        // A concurrent stop() has already replaced the map, and a wrist
                        // pause (even if capture resumed since) has already unregistered
                        // these listeners: only restore for the still-live burst.
                        if (!stopped.get() && burstGeneration.get() == generation) {
                            if (!wristSuspended) {
                                restoreStreams()
                            } else {
                                // Confirmation burst started while paused (its
                                // generation matches): its listeners are already
                                // unregistered above, so just drop the stale live
                                // entries instead of restoring pre-burst streams
                                // over the parked ones.
                                for (entry in registeredStreams) {
                                    activeStreams.remove(entry.stream, entry)
                                }
                            }
                        }
                        release()
                    }
                }
            },
            effectiveDurationMs,
        )
    }

    /**
     * Solo `TYPE_HEART_RATE` (21) burst for worn-evidence cross-checks.
     *
     * Registers only the HR sensor (never concurrently with ppg_raw), stream
     * `heart_rate_bpm` with no empty chunks, and feeds the verdict into
     * [wornGate]. Zero samples is NO_VERDICT (never NEGATIVE).
     */
    fun runSoloHrBurst(
        durationMs: Long = 0L,
        onFinished: (BurstOutcome) -> Unit = {},
    ) {
        runSoloHrBurstInternal(durationMs, calibration = false, onFinished)
    }

    private fun runSoloHrBurstInternal(
        durationMs: Long,
        calibration: Boolean,
        onFinished: (BurstOutcome) -> Unit,
    ) {
        val manifest = activeManifest
        val sHandler = sensorHandler
        val wHandler = writerHandler
        if (stopped.get() || manifest == null || sHandler == null || wHandler == null) {
            onFinished(BurstOutcome.SKIPPED)
            return
        }
        val cfgNow = if (calibration) sessionConfig else Prefs(context).appliedConfig()
        if (!calibration) {
            if (calibrationActive) {
                onFinished(BurstOutcome.SKIPPED)
                return
            }
            if (!SoloHrSchedulePolicy.isEnabled(cfgNow)) {
                onFinished(BurstOutcome.SKIPPED)
                return
            }
            if (isOffBody || wristSuspended ||
                opticalCoordinator.mode == OpticalModeCoordinator.OpticalMode.PAUSED
            ) {
                onFinished(BurstOutcome.SKIPPED)
                return
            }
            val tier = refreshBatteryState(cfgNow)
            if (SensorSheddingPolicy.isOpticalBatteryBlocked(
                    tier = tier,
                    batteryPct = lastBatteryPct,
                    charging = lastCharging,
                    batterySaverEnabled = cfgNow.batterySaverEnabled,
                    batteryLowPct = cfgNow.batteryLowPct,
                )
            ) {
                onFinished(BurstOutcome.SKIPPED)
                return
            }
        }
        if (!hasBodySensorsPermission()) {
            // Permission revoked: skip silently, don't retry-loop or crash.
            Log.i(TAG, "Solo HR burst skipped: BODY_SENSORS not granted")
            onFinished(BurstOutcome.SKIPPED)
            return
        }
        val effectiveDurationMs = if (durationMs > 0L) {
            durationMs.coerceIn(SOLO_HR_MIN_DURATION_MS, SOLO_HR_MAX_DURATION_MS)
        } else {
            cfgNow.soloHrBurstDurationSec.toLong()
                .coerceIn(SOLO_HR_MIN_DURATION_MS / 1_000L, SOLO_HR_MAX_DURATION_MS / 1_000L) * 1_000L
        }
        if (!burstActive.compareAndSet(false, true)) {
            onFinished(BurstOutcome.SKIPPED)
            return
        }
        if (!opticalCoordinator.tryEnter(
                OpticalModeCoordinator.OpticalMode.SOLO_HR,
                SystemClock.elapsedRealtime(),
                allowWhilePaused = calibration,
            )
        ) {
            burstActive.set(false)
            onFinished(BurstOutcome.SKIPPED)
            return
        }
        val sensorList = sm.getSensorList(Sensor.TYPE_HEART_RATE)
        val sensor = sensorList.firstOrNull { !it.isWakeUpSensor } ?: sensorList.firstOrNull()
        if (sensor == null) {
            opticalCoordinator.exit(OpticalModeCoordinator.OpticalMode.SOLO_HR, SystemClock.elapsedRealtime())
            burstActive.set(false)
            Log.i(TAG, "Solo HR burst skipped: TYPE_HEART_RATE unavailable")
            onFinished(BurstOutcome.SKIPPED)
            return
        }
        val chunksDir = store.chunksDir(manifest.sessionId)
        val existing = activeStreams["heart_rate_bpm"]
        val writer = existing?.writer ?: burstWriters.getOrPut("heart_rate_bpm") {
            ChunkWriter(
                chunksDir = chunksDir,
                sessionId = manifest.sessionId,
                stream = "heart_rate_bpm",
                maxDurationNs = ChunkWriter.DEFAULT_MAX_DURATION_NS,
            )
        }
        val tracker = existing?.tracker ?: DataQualityTracker(expectedPeriodUs = SensorManager.SENSOR_DELAY_NORMAL)
        val listener = object : SensorEventListener {
            override fun onSensorChanged(event: SensorEvent) {
                if (stopped.get() || !burstActive.get()) return
                val copy = event.values.copyOf()
                if (!queue.offer(QueuedSample("heart_rate_bpm", event.timestamp, event.accuracy, copy))) {
                    queueDrops.incrementAndGet()
                }
                scheduleBatchDrainOnce()
            }

            override fun onAccuracyChanged(s: Sensor, accuracy: Int) = Unit
        }
        val ok = runCatching {
            sm.registerListener(listener, sensor, SensorManager.SENSOR_DELAY_NORMAL, 0, sHandler)
        }.getOrDefault(false)
        if (!ok) {
            opticalCoordinator.exit(OpticalModeCoordinator.OpticalMode.SOLO_HR, SystemClock.elapsedRealtime())
            burstActive.set(false)
            clearSoloHrStats(wHandler)
            Log.i(TAG, "Solo HR burst skipped: registerListener failed")
            onFinished(BurstOutcome.SKIPPED)
            return
        }
        val entry = ActiveStream(
            stream = "heart_rate_bpm",
            writer = writer,
            tracker = tracker,
            listener = listener,
            sensor = sensor,
            periodUs = SensorManager.SENSOR_DELAY_NORMAL,
            maxLatencyUs = 0,
            dutyCycled = true,
        )
        val previous = activeStreams.put("heart_rate_bpm", entry)
        val descriptor = StreamDescriptor(
            stream = "heart_rate_bpm",
            sensorType = sensor.type,
            sensorStringType = sensor.stringType.orEmpty(),
            sensorName = sensor.name.orEmpty(),
            sensorVendor = sensor.vendor.orEmpty(),
            requestedPeriodUs = SensorManager.SENSOR_DELAY_NORMAL,
            requestedMaxLatencyUs = 0,
            minDelayUs = sensor.minDelay,
            fifoMaxEventCount = sensor.fifoMaxEventCount,
            registered = true,
            note = "solo_hr_burst",
        )
        runOnWriter(wHandler) {
            lastHrBpm = null
            burstTrackSoloHr = true
            burstSoloHrCount = 0
            burstSoloHrValues.clear()
            soloHrFinalCount = 0
            soloHrFinalVerdict = PpgVerdict.NO_VERDICT
        }
        val generation = burstGeneration.get()
        val released = AtomicBoolean(false)
        val burstRanToCompletion = AtomicBoolean(false)
        val release = {
            if (released.compareAndSet(false, true)) {
                burstRelease = null
                opticalCoordinator.exit(OpticalModeCoordinator.OpticalMode.SOLO_HR, SystemClock.elapsedRealtime())
                val outcome = if (burstRanToCompletion.get()) BurstOutcome.COMPLETED else BurstOutcome.SKIPPED
                val validCompletion = outcome == BurstOutcome.COMPLETED &&
                    !stopped.get() &&
                    burstGeneration.get() == generation &&
                    !wristSuspended
                val count = if (validCompletion) soloHrFinalCount else 0
                val verdict = if (validCompletion) soloHrFinalVerdict else PpgVerdict.NO_VERDICT
                if (validCompletion && !calibration) {
                    // POSITIVE clears suspicion / arms sleep protection; 0 samples
                    // is NO_VERDICT and never a false NEGATIVE. Interrupted,
                    // paused or stopped bursts never reach the gate.
                    when (val action = wornGate.onRoutineBurstVerdict(SystemClock.elapsedRealtime(), verdict)) {
                        is WornGateAction.Pause -> onFusionPause(action.reason)
                        is WornGateAction.Resume -> onFusionResume(action.reason)
                        WornGateAction.None, WornGateAction.FireBurst -> Unit
                    }
                }
                Log.i(
                    TAG,
                    "Solo HR burst finished: outcome=$outcome samples=$count verdict=$verdict calibration=$calibration",
                )
                clearSoloHrStats(wHandler)
                onFinished(outcome)
            }
        }
        burstRelease = release
        wHandler.postDelayed(
            object : Runnable {
                override fun run() {
                    try {
                        if (stopped.get() || burstGeneration.get() != generation) {
                            burstActive.set(false)
                            return
                        }
                        burstActive.set(false)
                        runCatching {
                            runCatching { sm.flush(listener) }
                            runCatching { sm.unregisterListener(listener) }
                            opticalCoordinator.exit(OpticalModeCoordinator.OpticalMode.SOLO_HR, SystemClock.elapsedRealtime())
                            runCatching { Thread.sleep(150L) }
                            drainQueueLocked(activeManifest)
                            // Writer-thread confined snapshot/verdict: no cross-thread
                            // mutation of burstSoloHrValues while judging.
                            val count = burstSoloHrCount
                            val snapshot = burstSoloHrValues.toList()
                            val verdict = if (!calibration) {
                                OpticalModeCoordinator.evaluateSoloHrVerdict(snapshot)
                            } else {
                                PpgVerdict.NO_VERDICT
                            }
                            soloHrFinalCount = count
                            soloHrFinalVerdict = verdict
                            if (count > 0) {
                                entry.writer.rotateNow()
                                patchManifestStreamDescriptor(descriptor)
                                SessionStore.invalidatePendingCount()
                            }
                            val (battPct, battTemp) = readBattery(context)
                            publishSnapshot(battPct, battTemp)
                            // Publish completion only after a clean drain and while
                            // still live in the same burst generation.
                            if (!stopped.get() && burstGeneration.get() == generation && !wristSuspended) {
                                burstRanToCompletion.set(true)
                            }
                        }.onFailure { handleWriterFailure(it) }
                    } finally {
                        if (!stopped.get() && burstGeneration.get() == generation) {
                            if (previous != null) {
                                activeStreams["heart_rate_bpm"] = previous
                            } else {
                                activeStreams.remove("heart_rate_bpm", entry)
                            }
                        }
                        release()
                    }
                }
            },
            effectiveDurationMs,
        )
    }

    fun recordMarker(labelCode: Float = 1.0f): Int {
        if (stopped.get() || activeManifest == null) return markerCounter.get()
        val count = markerCounter.incrementAndGet()
        val seq = count.toFloat()
        if (!queue.offer(QueuedSample("event_marker", SystemClock.elapsedRealtimeNanos(), 3, floatArrayOf(seq, labelCode)))) {
            queueDrops.incrementAndGet()
        }
        scheduleBatchDrainOnce()
        return count
    }

    fun stop(): SessionManifest? {
        if (stopped.getAndSet(true)) {
            return activeManifest
        }
        cancelCalibration()
        disarmSignificantMotion()
        unregisterShadowDetectors()
        pauseOptical(SystemClock.elapsedRealtime())
        setTierBRequested(false, SystemClock.elapsedRealtime())

        activeLocationListener?.let { locListener ->
            runCatching { lm?.removeUpdates(locListener) }
        }
        activeLocationListener = null

        for (active in activeStreams.values) {
            runCatching { sm.flush(active.listener) }
            runCatching { sm.unregisterListener(active.listener) }
        }
        for (active in shedStreams.values) {
            runCatching { sm.unregisterListener(active.listener) }
        }

        // A pending PPG-burst finalizer may be queued on the writer handler; run its
        // release now so the burst wake lock is not held until its 25s timeout.
        burstRelease?.let { release ->
            burstRelease = null
            runCatching { release() }
        }
        burstActive.set(false)

        val manifest = activeManifest
        val wHandler = writerHandler
        val writerAlive = writerThread?.isAlive == true
        if (wHandler != null && writerAlive) {
            val latch = CountDownLatch(1)
            wHandler.removeCallbacksAndMessages(null)
            val posted = wHandler.post {
                try {
                    runCatching { drainQueueLocked(manifest) }.onFailure { recordWriterError(it) }
                    for (active in activeStreams.values) {
                        runCatching { active.writer.close() }
                    }
                    // Streams parked by an off-wrist pause still hold open chunk files.
                    for (active in pausedStreams.values) {
                        runCatching { active.writer.close() }
                    }
                    for (active in shedStreams.values) {
                        runCatching { active.writer.close() }
                    }
                } finally {
                    latch.countDown()
                }
            }
            if (posted) {
                latch.await(6, TimeUnit.SECONDS)
            }
        } else {
            // Writer thread already died from an I/O error: no concurrent access remains,
            // so close best-effort from this thread and let recovery salvage .tmp chunks.
            runCatching { drainQueueLocked(manifest) }.onFailure { recordWriterError(it) }
            for (active in activeStreams.values) {
                runCatching { active.writer.close() }
            }
            for (active in pausedStreams.values) {
                runCatching { active.writer.close() }
            }
            for (active in shedStreams.values) {
                runCatching { active.writer.close() }
            }
        }
        // Burst writers are kept between bursts for sequence continuity; the session is
        // over now, so seal/close them too (double close is a no-op).
        for (writer in burstWriters.values) {
            runCatching { writer.close() }
        }
        burstWriters.clear()
        for (writer in optionalWriters.values) {
            runCatching { writer.close() }
        }
        optionalWriters.clear()

        val observedJson = JSONObject()
        // Streams parked by an off-wrist pause or shed by battery policy are part of the same session's quality report.
        for ((name, active) in activeStreams.entries + pausedStreams.entries + shedStreams.entries) {
            val summary = active.tracker.summary()
            observedJson.put(
                name,
                JSONObject().apply {
                    put("count", summary.count)
                    put("observed_hz", summary.observedHz)
                    put("min_dt_ms", summary.minDtMs)
                    put("median_dt_ms", summary.medianDtMs)
                    put("p95_dt_ms", summary.p95DtMs)
                    put("p99_dt_ms", summary.p99DtMs)
                    put("max_dt_ms", summary.maxDtMs)
                    put("duplicate_ts", summary.duplicateTimestamps)
                    put("regressing_ts", summary.regressingTimestamps)
                    put("gaps", summary.gapCount)
                    put("non_finite", summary.nonFiniteCount)
                    put("min_vector_len", summary.minVectorLength)
                    put("max_vector_len", summary.maxVectorLength)
                },
            )
        }
        observedJson.put("queue_drops", queueDrops.get())

        val (battPct, battTemp) = readBattery(context)
        val endedIso = Instant.now().toString()
        val finalized = manifest?.copy(
            status = "completed",
            endedAtIso = endedIso,
            observed = observedJson,
            batteryEnd = if (battPct >= 0) battPct else null,
        )
        if (finalized != null) {
            runCatching { store.saveManifest(finalized) }.onFailure { recordWriterError(it) }
        }

        if (activeInstance === this) activeInstance = null
        activeManifest = null
        activeStreams = ConcurrentHashMap()
        burstActive.set(false)
        wristSuspended = false
        suspendInProgress = false
        resumeRequested = false
        wornGate.reset()
        epochAccel.clear()
        epochStartElapsedMs = 0L
        epochStepsStart = null
        lastStepCount = null
        confirmingBurst = false
        burstTrackPpgStats = false
        burstPpgCount = 0
        burstPpgSum = 0.0
        burstTrackSoloHr = false
        burstSoloHrCount = 0
        burstSoloHrValues.clear()
        opticalCoordinator.reset()
        sheddingPolicy.reset()
        shedStreams.clear()
        shedTierARequests.clear()
        synchronized(motionGateLock) {
            tierBRequestedOn = false
            tierBOnSinceMs = -1L
            tierBNextEnableAttemptMs = 0L
            tierBActiveIntervals.clear()
            motionDetectedSinceMs = -1L
            lastMotionSignalMs = 0L
            motionMagIndex = 0
            motionMagCount = 0
            motionMagSum = 0.0
            motionMagSqSum = 0.0
        }
        synchronized(calibrationLock) {
            calibrationActive = false
            calibrationGeneration += 1
            calibrationPending = null
            calibrationOnComplete = null
        }
        lightLastAcceptedNs = Long.MIN_VALUE
        cancelWristOffCheck()
        pausedStreams.clear()
        wristOn = true
        wristHysteresis.reset()
        pausedLocation = false
        shutdownThreads()
        // Writers are closed and the manifest is final: recovery/pruning may touch it now.
        SessionStore.markSessionActive(null)
        SessionStore.invalidatePendingCount()

        CollectionState.update { prev ->
            prev.copy(
                active = false,
                sessionId = null,
                elapsedMs = if (startedElapsedMs > 0) SystemClock.elapsedRealtime() - startedElapsedMs else prev.elapsedMs,
                batteryPct = battPct,
                batteryTempTenthsC = battTemp,
                freeMb = store.availableStorageMb(),
                pendingChunks = store.pendingChunkCount(null),
                wristOn = true,
            )
        }
        return finalized
    }

    private fun scheduleBatchDrainOnce() {
        val handler = writerHandler ?: return
        if (!batchDrainPending.compareAndSet(false, true)) return
        handler.postDelayed(
            {
                batchDrainPending.set(false)
                if (stopped.get() || writerFailed.get()) return@postDelayed
                runCatching {
                    drainQueueLocked(activeManifest)
                    val now = SystemClock.elapsedRealtime()
                    val minTick = if (screenInteractive) STATE_TICK_MS else ECO_STATE_TICK_MS
                    if (now - lastStateTickMs >= minTick) {
                        lastStateTickMs = now
                        val (battPct, battTemp) = readBattery(context)
                        publishSnapshot(battPct, battTemp)
                    }
                }.onFailure { handleWriterFailure(it) }
            },
            ECO_DRAIN_DEBOUNCE_MS,
        )
    }

    private fun scheduleDrain() {
        val handler = writerHandler ?: return
        handler.postDelayed(
            {
                if (stopped.get() || writerFailed.get()) return@postDelayed
                runCatching {
                    drainQueueLocked(activeManifest)
                    val now = SystemClock.elapsedRealtime()
                    val minTick = if (screenInteractive) STATE_TICK_MS else ECO_STATE_TICK_MS
                    if (now - lastStateTickMs >= minTick) {
                        lastStateTickMs = now
                        val (battPct, battTemp) = readBattery(context)
                        publishSnapshot(battPct, battTemp)
                    }
                }.onFailure { handleWriterFailure(it) }
                if (!stopped.get() && !writerFailed.get()) {
                    scheduleDrain()
                }
            },
            DRAIN_INTERVAL_MS,
        )
    }

    private fun scheduleWristOffCheck() {
        if (wristOffCheckScheduled) return
        val handler = writerHandler ?: return
        wristOffCheckScheduled = true
        handler.postDelayed(wristOffTimeout, wristHysteresis.offDurationMsToConfirm)
    }

    private fun cancelWristOffCheck() {
        wristOffCheckScheduled = false
        writerHandler?.removeCallbacks(wristOffTimeout)
    }

    /**
     * Single place that flips wrist state, records the marker and notifies the
     * service. Also syncs the fusion gate: an optical pause puts the gate into
     * PAUSED with the step baseline armed (so steps can resume an optically
     * paused capture), and an optical resume resumes a fusion-paused gate.
     * The gate action itself is not executed here - the marker + service
     * notification below already perform the one suspend/resume.
     */
    private fun handleWristTransition(
        transition: WristTransition,
        nowMs: Long = SystemClock.elapsedRealtime(),
    ) {
        when (transition) {
            WristTransition.WENT_OFF -> {
                wristOn = false
                cancelWristOffCheck()
                CollectionState.update { it.copy(wristOn = false) }
                if (wristGatingEnabled) {
                    wornGate.onOpticalOff(lastStepCount, nowMs)
                    pauseOptical(nowMs)
                }
                recordMarker(MARKER_WRIST_OFF)
                onWristOff?.invoke()
            }
            WristTransition.WENT_ON -> {
                wristOn = true
                cancelWristOffCheck()
                CollectionState.update { it.copy(wristOn = true) }
                if (wristGatingEnabled) wornGate.onOpticalOn()
                recordMarker(MARKER_WRIST_ON)
                onWristOn?.invoke()
            }
            WristTransition.NONE -> Unit
        }
    }

    private fun drainQueueLocked(manifest: SessionManifest?) {
        if (manifest == null) return
        while (true) {
            val sample = queue.poll() ?: break
            // Fusion epoch accumulation happens before the active-stream filter:
            // after a pause the accel/step streams are parked (not in
            // activeStreams) but their queued samples must still feed the gate.
            if (sample.stream == "accelerometer" && sample.values.size >= 3) {
                epochAccel += floatArrayOf(sample.values[0], sample.values[1], sample.values[2])
                if (epochStartElapsedMs == 0L) epochStartElapsedMs = sample.elapsedNs / 1_000_000L
                if ((tierBConfigured || pressureMotionGate.enabled) && !calibrationActive) {
                    noteAccelForMotionGate(sample.values[0], sample.values[1], sample.values[2], sample.elapsedNs / 1_000_000L)
                }
                if (epochElapsedMs(sample.elapsedNs) >= EPOCH_MS) finishEpoch(nowElapsedMs(sample.elapsedNs))
            } else if (sample.stream == "step_counter" && sample.values.isNotEmpty()) {
                val steps = sample.values[0].toLong()
                val prevStep = lastStepCount
                val stepNowMs = sample.elapsedNs / 1_000_000L
                lastStepCount = steps
                if (!calibrationActive) {
                    if ((tierBConfigured || pressureMotionGate.enabled) && prevStep != null && steps > prevStep) {
                        noteStepForMotionGate(stepNowMs)
                    }
                    if (wristGatingEnabled) {
                        when (val a = wornGate.onSteps(stepNowMs, steps)) {
                            is WornGateAction.Resume -> onFusionResume(a.reason)
                            WornGateAction.None, is WornGateAction.Pause, WornGateAction.FireBurst -> Unit
                        }
                        // Still paused (optical or fusion): the step sentinel also
                        // drives the rate-limited paused confirmation probe, the
                        // only resume authority left for a worn-but-still wrist
                        // whose optical reading lies.
                        if (wornGate.state == WornGateState.PAUSED && !confirmingBurst &&
                            wornGate.onPausedConfirmationDue(stepNowMs) is WornGateAction.FireBurst
                        ) {
                            fireConfirmationBurst()
                        }
                    }
                }
            }
            val active = activeStreams[sample.stream] ?: continue
            if (!active.tracker.record(sample.elapsedNs, sample.accuracy, sample.values)) {
                continue
            }
            if (sample.stream == "heart_rate_bpm" && sample.values.isNotEmpty()) {
                lastHrBpm = sample.values[0]
                if (burstTrackSoloHr) {
                    burstSoloHrCount += 1
                    burstSoloHrValues.add(sample.values[0])
                }
            }
            if (burstTrackPpgStats && sample.stream == "ppg_raw" && sample.values.isNotEmpty()) {
                burstPpgCount += 1
                burstPpgSum += sample.values[0].toDouble()
            }
            if (sample.stream == "offbody_detect" && sample.values.isNotEmpty() && !calibrationActive) {
                lastOffBody = sample.values[0]
                if (wristGatingEnabled) {
                    handleWristTransition(
                        wristHysteresis.onReading(
                            onWrist = sample.values[0] == 1.0f,
                            elapsedMs = sample.elapsedNs / 1_000_000L,
                        )
                    )
                    if (wristHysteresis.offPending || wristHysteresis.onPending) scheduleWristOffCheck()
                }
            }
            val utcMs = SampleCodec.deriveUtcMs(
                anchorUtcMs = manifest.anchorUtcMs,
                anchorElapsedNs = manifest.anchorElapsedNs,
                eventElapsedNs = sample.elapsedNs,
            )
            lastSampleUtcMs = utcMs
            active.lastValuesPreview = sample.values.joinToString(", ") {
                String.format(Locale.US, "%.2f", it)
            }
            active.writer.append(
                elapsedNs = sample.elapsedNs,
                utcMs = utcMs,
                accuracy = sample.accuracy,
                values = sample.values,
            )?.let { SessionStore.invalidatePendingCount() }
        }
        for (active in activeStreams.values) {
            active.writer.flushBuffer()
        }
    }

    private fun epochElapsedMs(elapsedNs: Long): Long =
        if (epochStartElapsedMs == 0L) 0L else (elapsedNs / 1_000_000L) - epochStartElapsedMs

    private fun nowElapsedMs(elapsedNs: Long): Long = elapsedNs / 1_000_000L

    /**
     * One 60 s stillness epoch completed (writer thread): feed the fusion gate.
     * Perfect-still + no steps arms confirmation bursts. The gate also receives
     * the hysteresis confirmed-off state here, so the OB_FAST_OFF epoch path
     * can fire (the direct optical transition in [handleWristTransition] is
     * the primary arm; this covers epochs drained after that transition).
     * Writer-thread only.
     */
    private fun finishEpoch(nowMs: Long) {
        val features = StillnessDetector.compute(epochAccel)
        val stepsNow = lastStepCount
        val stepsDelta = if (stepsNow != null && epochStepsStart != null) {
            (stepsNow - epochStepsStart!!).coerceAtLeast(0L)
        } else {
            0L
        }
        epochAccel.clear()
        epochStartElapsedMs = 0L
        epochStepsStart = stepsNow
        if (calibrationActive) return
        if (!wristGatingEnabled) return
        when (val action = wornGate.onEpoch(
            nowMs,
            features.isPerfectStill(),
            stepsDelta,
            offbodyConfirmedOff = wristHysteresis.isConfirmedOff,
        )) {
            is WornGateAction.Pause -> onFusionPause(action.reason)
            WornGateAction.FireBurst -> fireConfirmationBurst()
            WornGateAction.None, is WornGateAction.Resume -> Unit
        }
    }

    private fun onFusionPause(reason: WornGateReason) {
        pauseOptical(SystemClock.elapsedRealtime())
        sensorHandler?.post { armSignificantMotion() }
        lastStepCount?.let { wornGate.notePausedAt(it) }
        epochStepsStart = lastStepCount
        // Sync the optical authorities with the fusion pause: the snapshot must
        // say off-wrist (so the service arms the wear-check alarm instead of
        // the duty cycle) and the hysteresis must be confirmed-off (so
        // debounced optical ON readings can resume as an authority).
        wristHysteresis.forceConfirmedOff()
        wristOn = false
        CollectionState.update { it.copy(wristOn = false) }
        recordMarker(if (reason == WornGateReason.OB_FAST_OFF) MARKER_WRIST_OFF else MARKER_WRIST_OFF_STILL)
        onWristOff?.invoke()
    }

    private fun onFusionResume(reason: WornGateReason) {
        val code = when (reason) {
            WornGateReason.RESUMED_STEPS -> MARKER_WRIST_ON_STEPS
            WornGateReason.RESUMED_PPG_POS -> MARKER_WRIST_ON_PPG
            else -> MARKER_WRIST_ON
        }
        // Gate resumed without optical on: reset the hysteresis so future off
        // readings count fresh (a stale confirmed-off would swallow the next
        // real WENT_OFF and could later fake a WENT_ON).
        wristHysteresis.forceConfirmedOn()
        opticalCoordinator.resume()
        disarmSignificantMotion()
        wristOn = true
        CollectionState.update { it.copy(wristOn = true) }
        recordMarker(code)
        onWristOn?.invoke()
    }

    /**
     * Rate-limited confirmation burst for the fusion gate. Runs the eco burst
     * machinery as a confirmation burst (allowed while off-body/suspended -
     * it is the worn-vs-desk decision mechanism, also while PAUSED), then
     * judges the captured PPG window. A refused/cut burst reports SKIPPED and
     * feeds NO_VERDICT, never an empty-window NEGATIVE. [confirmingBurst] is
     * writer-thread confined: set here, cleared by the burst's onFinished on
     * this same thread via drain.
     */
    private fun fireConfirmationBurst() {
        if (confirmingBurst || calibrationActive) return
        confirmingBurst = true
        triggerPpgBurst(20_000L, isConfirmation = true) { outcome ->
            // Runs on writer thread at burst end (finalizer): judge via queued samples already drained.
            confirmingBurst = false
            val verdict = if (outcome == BurstOutcome.SKIPPED) {
                clearBurstStats(writerHandler)
                PpgVerdict.NO_VERDICT
            } else {
                judgeBurst(routine = false)
            }
            when (val a = wornGate.onBurstVerdict(SystemClock.elapsedRealtime(), verdict)) {
                is WornGateAction.Pause -> onFusionPause(a.reason)
                is WornGateAction.Resume -> onFusionResume(a.reason)
                else -> Unit
            }
        }
    }

    private fun runOnWriter(wHandler: Handler, block: () -> Unit) {
        if (Looper.myLooper() == wHandler.looper) {
            block()
        } else {
            wHandler.post(block)
        }
    }

    private fun clearBurstStats(wHandler: Handler?) {
        burstTrackPpgStats = false
        val wh = wHandler ?: return
        runOnWriter(wh) {
            if (!burstActive.get()) {
                burstTrackPpgStats = false
                burstPpgCount = 0
                burstPpgSum = 0.0
            }
        }
    }

    private fun judgeBurst(routine: Boolean): PpgVerdict {
        if (calibrationActive) {
            // Calibration suppresses CheapPpgJudge verdicts entirely; never let
            // an un-gated calibration burst feed worn-gate pause/resume.
            burstTrackPpgStats = false
            burstPpgCount = 0
            burstPpgSum = 0.0
            return PpgVerdict.NO_VERDICT
        }
        // Cheap on-watch confirm/refute gate (see CheapPpgJudge for why the
        // full IBI judge is not run on-watch: no IBI source exists here, and
        // full pulsatility analysis stays server-side on the uploaded burst).
        // Note the optical reading deliberately does not veto POSITIVE: a
        // fresh HR lock over skin-range DC overrides a false optical off.
        val n = burstPpgCount
        val dc = if (n == 0) 0.0 else burstPpgSum / n
        val verdict = CheapPpgJudge.judge(n, dc, lastHrBpm, routine = routine)
        burstTrackPpgStats = false
        burstPpgCount = 0
        burstPpgSum = 0.0
        Log.i(
            TAG,
            "PPG burst judged (routine=$routine): n=$n dcMean=${String.format(Locale.US, "%.1f", dc)} hr=$lastHrBpm -> $verdict",
        )
        return verdict
    }

    private fun judgeRoutineBurst() {
        if (calibrationActive) return
        val verdict = judgeBurst(routine = true)
        when (val action = wornGate.onRoutineBurstVerdict(SystemClock.elapsedRealtime(), verdict)) {
            is WornGateAction.Pause -> {
                Log.i(TAG, "Routine PPG burst triggered pause: reason=${action.reason}")
                onFusionPause(action.reason)
            }
            is WornGateAction.Resume -> onFusionResume(action.reason)
            WornGateAction.None, WornGateAction.FireBurst -> Unit
        }
    }

    /**
     * Called on the writer thread when persistence fails. Surfaces the error to the UI,
     * stops further drains, and lets the service stop capture gracefully so the session
     * manifest stays finalizable and already-sealed chunks remain uploadable.
     */
    private fun handleWriterFailure(err: Throwable) {
        if (!writerFailed.compareAndSet(false, true)) return
        recordWriterError(err)
        onWriterFailure?.invoke(err)
    }

    private fun recordWriterError(err: Throwable) {
        val msg = "writer: ${err.message ?: err.javaClass.simpleName}"
        CollectionState.update { it.copy(lastError = msg) }
    }

    private fun publishSnapshot(battPct: Int, battTemp: Int) {
        val streamStats = activeStreams.values.map { active ->
            val summary = active.tracker.summary()
            StreamStats(
                stream = active.stream,
                count = summary.count,
                observedHz = summary.observedHz,
                vectorLength = summary.maxVectorLength,
                lastValuesPreview = active.lastValuesPreview,
                gaps = summary.gapCount,
                medianDtMs = summary.medianDtMs,
                p95DtMs = summary.p95DtMs,
            )
        }
        val elapsed = if (startedElapsedMs > 0) SystemClock.elapsedRealtime() - startedElapsedMs else 0L
        CollectionState.update { prev ->
            prev.copy(
                active = !stopped.get(),
                sessionId = activeManifest?.sessionId,
                profile = activeManifest?.profile ?: prev.profile,
                startedElapsedMs = startedElapsedMs,
                elapsedMs = elapsed,
                streams = streamStats,
                lastSampleUtcMs = lastSampleUtcMs,
                batteryPct = battPct,
                batteryTempTenthsC = battTemp,
                freeMb = store.availableStorageMb(),
                pendingChunks = store.pendingChunkCount(activeManifest?.sessionId),
                markerCount = markerCounter.get(),
                lastHrBpm = lastHrBpm,
                wristOn = wristOn,
                lastError = null,
            )
        }
    }

    // ---------------------------------------------------------------------
    // Shared helpers: listener factory, battery shedding, markers, sentinels
    // ---------------------------------------------------------------------

    private fun hasBodySensorsPermission(): Boolean =
        ContextCompat.checkSelfPermission(context, Manifest.permission.BODY_SENSORS) ==
            PackageManager.PERMISSION_GRANTED

    private fun createStreamListener(stream: String): SensorEventListener =
        object : SensorEventListener {
            override fun onSensorChanged(event: SensorEvent) {
                if (stopped.get()) return
                if (stream == "ambient_light") {
                    if (wristSuspended ||
                        opticalCoordinator.mode == OpticalModeCoordinator.OpticalMode.PAUSED
                    ) {
                        return
                    }
                    if (activeManifest?.profile == PROFILE_ECO) {
                        // Throttle on sensor event time (not delivery time) so
                        // 60s hardware FIFO batches are not collapsed to 1 event.
                        val sampleNs = if (event.timestamp > 0L) {
                            event.timestamp
                        } else {
                            SystemClock.elapsedRealtimeNanos()
                        }
                        val last = lightLastAcceptedNs
                        if (last != Long.MIN_VALUE && sampleNs - last < LIGHT_THROTTLE_NS) return
                        lightLastAcceptedNs = sampleNs
                    }
                }
                val copy = event.values.copyOf()
                if (!queue.offer(QueuedSample(stream, event.timestamp, event.accuracy, copy))) {
                    queueDrops.incrementAndGet()
                }
                if (activeManifest?.profile == PROFILE_ECO) {
                    scheduleBatchDrainOnce()
                }
            }

            override fun onAccuracyChanged(s: Sensor, accuracy: Int) = Unit
        }

    /**
     * Live battery update passed in by the service on battery broadcasts/actions.
     * Applies progressive Tier A/B shedding with hysteresis.
     */
    fun updateBatteryState(
        batteryPct: Int,
        charging: Boolean,
        batterySaverEnabled: Boolean = true,
        cfg: WatchConfig? = null,
    ): ShedTier {
        lastBatteryPct = batteryPct
        lastCharging = charging
        if (cfg != null) {
            sheddingPolicy.configure(cfg.batteryLowPct, cfg.batteryCriticalPct)
        }
        val tier = sheddingPolicy.update(batteryPct, charging, batterySaverEnabled)
        val changed = synchronized(shedAppliedTierLock) {
            if (shedAppliedTier == tier) {
                false
            } else {
                shedAppliedTier = tier
                true
            }
        }
        if (changed && !stopped.get()) {
            val handler = sensorHandler
            if (handler != null) handler.post { if (!stopped.get()) applyShedding() }
        }
        return tier
    }

    /** Live config change: re-derive thresholds and re-evaluate the last battery state. */
    fun reconfigureBatteryShedding(cfg: WatchConfig) {
        sheddingPolicy.configure(cfg.batteryLowPct, cfg.batteryCriticalPct)
        if (lastBatteryPct >= 0) {
            updateBatteryState(lastBatteryPct, lastCharging, cfg.batterySaverEnabled, cfg)
        }
    }

    private fun refreshBatteryState(cfg: WatchConfig): ShedTier {
        val (pct, _) = readBattery(context)
        return updateBatteryState(pct, isCharging(), cfg.batterySaverEnabled, cfg)
    }

    private fun applyShedding() {
        if (stopped.get()) return
        if (sheddingPolicy.allowTierA()) {
            restoreShedStreams()
        } else {
            for (name in TIER_A_STREAMS) {
                activeStreams.remove(name)?.let { entry ->
                    runCatching { sm.unregisterListener(entry.listener) }
                    runCatching { entry.writer.rotateNow() }
                    shedStreams[name] = entry
                }
                pausedStreams.remove(name)?.let { entry ->
                    shedStreams[name] = entry
                }
            }
        }
        if (!sheddingPolicy.allowTierB()) {
            setTierBRequested(false, SystemClock.elapsedRealtime())
        }
    }

    private fun restoreShedStreams() {
        if (stopped.get() || wristSuspended) return
        val handler = sensorHandler ?: return
        for ((name, entry) in shedStreams.toMap()) {
            if (name == "pressure" && !pressureGateAllowsRestore()) continue
            val sensor = entry.sensor ?: continue
            val ok = runCatching {
                sm.registerListener(entry.listener, sensor, entry.periodUs, entry.maxLatencyUs, handler)
            }.getOrDefault(false)
            if (ok) {
                activeStreams[name] = entry
                shedStreams.remove(name, entry)
            }
        }
        for ((name, req) in shedTierARequests.toMap()) {
            if (name == "pressure" && !pressureGateAllowsRestore()) continue
            if (registerOptionalStream(req, note = "tier_a", dutyCycled = false)) {
                shedTierARequests.remove(name, req)
            }
        }
    }

    private fun registerOptionalStream(
        req: StreamRequest,
        note: String,
        dutyCycled: Boolean,
    ): Boolean {
        val manifest = activeManifest ?: return false
        val sHandler = sensorHandler ?: return false
        if (activeStreams.containsKey(req.stream)) return true
        val candidates = sm.getSensorList(req.sensorType)
        val sensor = candidates.firstOrNull { it.isWakeUpSensor == req.preferWakeUp } ?: candidates.firstOrNull()
        if (sensor == null) {
            Log.i(TAG, "optional stream ${req.stream} unavailable: sensor missing")
            patchManifestStreamDescriptor(
                StreamDescriptor(
                    stream = req.stream,
                    sensorType = req.sensorType,
                    sensorStringType = "",
                    sensorName = "",
                    sensorVendor = "",
                    requestedPeriodUs = req.periodUs,
                    requestedMaxLatencyUs = req.maxLatencyUs,
                    minDelayUs = 0,
                    fifoMaxEventCount = 0,
                    registered = false,
                    note = "unavailable",
                ),
                onlyIfAbsent = true,
            )
            return false
        }
        val effectiveLatencyUs = clampFifoLatencyUs(req.maxLatencyUs, req.periodUs, sensor.fifoMaxEventCount)
        val listener = createStreamListener(req.stream)
        val ok = try {
            sm.registerListener(listener, sensor, req.periodUs, effectiveLatencyUs, sHandler)
        } catch (sec: SecurityException) {
            false
        }
        if (!ok) {
            Log.i(TAG, "optional stream ${req.stream} unavailable: registerListener failed")
            patchManifestStreamDescriptor(
                StreamDescriptor(
                    stream = req.stream,
                    sensorType = sensor.type,
                    sensorStringType = sensor.stringType.orEmpty(),
                    sensorName = sensor.name.orEmpty(),
                    sensorVendor = sensor.vendor.orEmpty(),
                    requestedPeriodUs = req.periodUs,
                    requestedMaxLatencyUs = effectiveLatencyUs,
                    minDelayUs = sensor.minDelay,
                    fifoMaxEventCount = sensor.fifoMaxEventCount,
                    registered = false,
                    note = "unavailable",
                ),
                onlyIfAbsent = true,
            )
            return false
        }
        val chunksDir = store.chunksDir(manifest.sessionId)
        val writer = optionalWriters.getOrPut(req.stream) {
            ChunkWriter(
                chunksDir = chunksDir,
                sessionId = manifest.sessionId,
                stream = req.stream,
                maxDurationNs = activeChunkMaxDurationNs,
            )
        }
        val entry = ActiveStream(
            stream = req.stream,
            writer = writer,
            tracker = DataQualityTracker(expectedPeriodUs = req.periodUs),
            listener = listener,
            sensor = sensor,
            periodUs = req.periodUs,
            maxLatencyUs = effectiveLatencyUs,
            dutyCycled = dutyCycled,
        )
        activeStreams[req.stream] = entry
        patchManifestStreamDescriptor(
            StreamDescriptor(
                stream = req.stream,
                sensorType = sensor.type,
                sensorStringType = sensor.stringType.orEmpty(),
                sensorName = sensor.name.orEmpty(),
                sensorVendor = sensor.vendor.orEmpty(),
                requestedPeriodUs = req.periodUs,
                requestedMaxLatencyUs = effectiveLatencyUs,
                minDelayUs = sensor.minDelay,
                fifoMaxEventCount = sensor.fifoMaxEventCount,
                registered = true,
                note = note,
            ),
        )
        return true
    }

    private fun patchManifestStreamDescriptor(
        descriptor: StreamDescriptor,
        onlyIfAbsent: Boolean = false,
    ) {
        synchronized(optionalDescriptorsLock) {
            val current = activeManifest ?: return
            val existingIndex = current.streams.indexOfFirst { it.stream == descriptor.stream }
            val updated = when {
                existingIndex < 0 -> current.copy(streams = current.streams + descriptor)
                onlyIfAbsent -> return
                current.streams[existingIndex] == descriptor -> return
                else -> current.copy(
                    streams = current.streams.mapIndexed { idx, existing ->
                        if (idx == existingIndex) descriptor else existing
                    },
                )
            }
            activeManifest = updated
            runCatching { store.saveManifest(updated) }
        }
    }

    private fun drainPendingMarkers() {
        val manifest = activeManifest ?: return
        val pending = runCatching { PendingMarkerQueue.drainAll(context) }.getOrNull() ?: return
        if (pending.isEmpty()) return
        for (p in pending) {
            if (stopped.get()) return
            val count = markerCounter.incrementAndGet()
            val untrusted = p.clockSource.equals("untrusted", ignoreCase = true)
            val mappedElapsedNs = manifest.anchorElapsedNs + (p.utcMs - manifest.anchorUtcMs) * 1_000_000L
            val elapsedNs = if (!untrusted && mappedElapsedNs >= 0L) {
                mappedElapsedNs
            } else {
                SystemClock.elapsedRealtimeNanos()
            }
            if (!queue.offer(QueuedSample("event_marker", elapsedNs, 3, floatArrayOf(count.toFloat(), p.code)))) {
                queueDrops.incrementAndGet()
            }
        }
        scheduleBatchDrainOnce()
    }

    private fun maybeScheduleInterleavedSoloHr() {
        if (stopped.get() || wristSuspended || calibrationActive) return
        if (opticalCoordinator.mode == OpticalModeCoordinator.OpticalMode.PAUSED) return
        val prefs = Prefs(context)
        val cfg = prefs.appliedConfig()
        if (!SoloHrSchedulePolicy.isInterleavedEnabled(cfg, prefs.ppgBurstIntervalMinutes)) return
        val tier = refreshBatteryState(cfg)
        if (SensorSheddingPolicy.isOpticalBatteryBlocked(
                tier = tier,
                batteryPct = lastBatteryPct,
                charging = lastCharging,
                batterySaverEnabled = cfg.batterySaverEnabled,
                batteryLowPct = cfg.batteryLowPct,
            )
        ) return
        if (!hasBodySensorsPermission()) return
        if (opticalCoordinator.markSoloHrPending()) {
            runCatching { onSoloHrInterleave?.invoke() }
        }
    }

    private fun clearSoloHrStats(wHandler: Handler?) {
        val clear = {
            burstTrackSoloHr = false
            burstSoloHrCount = 0
            burstSoloHrValues.clear()
            soloHrFinalCount = 0
            soloHrFinalVerdict = PpgVerdict.NO_VERDICT
        }
        val wh = wHandler
        if (wh == null || Looper.myLooper() == wh.looper) clear() else wh.post(clear)
    }

    private fun pauseOptical(nowMs: Long) {
        opticalCoordinator.pause(nowMs)
        opticalCoordinator.cancelSoloHrPending()
    }

    private fun armSignificantMotion() {
        if (stopped.get() || significantMotionRequested) return
        if (!wristSuspended &&
            opticalCoordinator.mode != OpticalModeCoordinator.OpticalMode.PAUSED
        ) {
            return
        }
        val sensor = significantMotionSensor ?: sm.getSensorList(Sensor.TYPE_SIGNIFICANT_MOTION).let { list ->
            list.firstOrNull { it.isWakeUpSensor } ?: list.firstOrNull()
        }
        if (sensor == null) {
            Log.d(TAG, "shadow_telemetry: significant_motion unavailable")
            return
        }
        significantMotionSensor = sensor
        val ok = runCatching { sm.requestTriggerSensor(significantMotionListener, sensor) }.getOrDefault(false)
        significantMotionRequested = ok
        if (!ok) Log.d(TAG, "shadow_telemetry: significant_motion request failed")
    }

    private fun disarmSignificantMotion() {
        significantMotionRequested = false
        val sensor = significantMotionSensor ?: return
        runCatching { sm.cancelTriggerSensor(significantMotionListener, sensor) }
        significantMotionSensor = null
    }

    private fun registerShadowDetectors() {
        unregisterShadowDetectors()
        val statSensor = sm.getSensorList(Sensor.TYPE_STATIONARY_DETECT)
            .let { list -> list.firstOrNull { !it.isWakeUpSensor } ?: list.firstOrNull() }
        val motSensor = sm.getSensorList(Sensor.TYPE_MOTION_DETECT)
            .let { list -> list.firstOrNull { !it.isWakeUpSensor } ?: list.firstOrNull() }
        if (statSensor == null && motSensor == null) return

        // Ping-pong between complementary state-level one-shot sensors: on
        // Qualcomm QCC1110 HAL, self-rearming stationary_detect while still
        // re-fires every ~5s (~720 wakeups/h). Arming only the opposite
        // detector limits callbacks to true moving <-> stationary transitions.
        var stationaryEntry: ShadowTrigger? = null
        var motionEntry: ShadowTrigger? = null
        if (statSensor != null) {
            val listener = object : TriggerEventListener() {
                override fun onTrigger(event: TriggerEvent?) {
                    if (stopped.get()) return
                    Log.d(TAG, "shadow_telemetry:stationary_detect elapsed_ns=${event?.timestamp} value=${event?.values?.firstOrNull()}")
                    motionEntry?.let { next ->
                        val armed = runCatching { sm.requestTriggerSensor(next.listener, next.sensor) }.getOrDefault(false)
                        if (!armed) Log.d(TAG, "shadow_telemetry:motion_detect arm failed")
                    }
                }
            }
            stationaryEntry = ShadowTrigger("stationary_detect", statSensor, listener).also { shadowTriggers += it }
        }
        if (motSensor != null) {
            val listener = object : TriggerEventListener() {
                override fun onTrigger(event: TriggerEvent?) {
                    if (stopped.get()) return
                    Log.d(TAG, "shadow_telemetry:motion_detect elapsed_ns=${event?.timestamp} value=${event?.values?.firstOrNull()}")
                    stationaryEntry?.let { next ->
                        val armed = runCatching { sm.requestTriggerSensor(next.listener, next.sensor) }.getOrDefault(false)
                        if (!armed) Log.d(TAG, "shadow_telemetry:stationary_detect arm failed")
                    }
                }
            }
            motionEntry = ShadowTrigger("motion_detect", motSensor, listener).also { shadowTriggers += it }
        }
        val initial = stationaryEntry ?: motionEntry ?: return
        val ok = runCatching { sm.requestTriggerSensor(initial.listener, initial.sensor) }.getOrDefault(false)
        if (!ok) Log.d(TAG, "shadow_telemetry:${initial.label} arm failed")
    }

    private fun unregisterShadowDetectors() {
        for (entry in shadowTriggers) {
            runCatching { sm.cancelTriggerSensor(entry.listener, entry.sensor) }
        }
        shadowTriggers.clear()
    }

    // ---------------------------------------------------------------------
    // Tier B motion-gated IMU (writer decides, sensor thread registers)
    // ---------------------------------------------------------------------

    private fun noteAccelForMotionGate(x: Float, y: Float, z: Float, nowMs: Long) {
        val mag = sqrt((x * x + y * y + z * z).toDouble()).toFloat()
        if (!mag.isFinite()) return
        val idx = motionMagIndex
        if (motionMagCount >= MOTION_MAG_WINDOW) {
            val old = motionMagWindow[idx]
            motionMagSum -= old.toDouble()
            motionMagSqSum -= old.toDouble() * old.toDouble()
        } else {
            motionMagCount += 1
        }
        motionMagWindow[idx] = mag
        motionMagSum += mag.toDouble()
        motionMagSqSum += mag.toDouble() * mag.toDouble()
        motionMagIndex = (idx + 1) % MOTION_MAG_WINDOW
        val n = motionMagCount
        val mean = motionMagSum / n
        val variance = (motionMagSqSum / n - mean * mean).coerceAtLeast(0.0).toFloat()
        val active = n >= MOTION_MIN_SAMPLES && variance >= MOTION_VARIANCE_THRESHOLD
        updateMotionGate(nowMs, active)
    }

    private fun noteStepForMotionGate(nowMs: Long) {
        updateMotionGate(nowMs, motionNow = true)
    }

    private fun tierBUsedInWindowLocked(nowMs: Long): Long {
        val windowStart = nowMs - TIER_B_WINDOW_MS
        while (tierBActiveIntervals.isNotEmpty() && tierBActiveIntervals.first()[1] <= windowStart) {
            tierBActiveIntervals.removeFirst()
        }
        var used = 0L
        for (iv in tierBActiveIntervals) {
            val start = maxOf(iv[0], windowStart)
            val end = minOf(iv[1], nowMs)
            if (end > start) used += end - start
        }
        if (tierBOnSinceMs >= 0L) {
            val start = maxOf(tierBOnSinceMs, windowStart)
            if (nowMs > start) used += nowMs - start
        }
        return used
    }

    private fun updateMotionGate(nowMs: Long, motionNow: Boolean) {
        var postTierB = false
        var pressureChange: Boolean? = null
        synchronized(motionGateLock) {
            pressureChange = pressureMotionGate.evaluate(nowMs, motionNow)
            if (tierBConfigured) {
                val gapReset = lastMotionSignalMs > 0L && nowMs - lastMotionSignalMs > MOTION_RESET_GAP_MS
                if (motionNow) {
                    if (motionDetectedSinceMs < 0L || gapReset) motionDetectedSinceMs = nowMs
                    lastMotionSignalMs = nowMs
                } else if (lastMotionSignalMs > 0L && nowMs - lastMotionSignalMs > MOTION_RESET_GAP_MS) {
                    motionDetectedSinceMs = -1L
                }
                val eligible = !stopped.get() && !wristSuspended && !calibrationActive &&
                    sheddingPolicy.tier == ShedTier.FULL && activeManifest?.profile == PROFILE_ECO
                if (tierBRequestedOn) {
                    val stillTooLong = lastMotionSignalMs > 0L && nowMs - lastMotionSignalMs >= TIER_B_STILL_TIMEOUT_MS
                    val capReached = tierBUsedInWindowLocked(nowMs) >= TIER_B_CAP_MS
                    if (!eligible || stillTooLong || capReached) {
                        if (tierBOnSinceMs >= 0L) {
                            tierBActiveIntervals.addLast(longArrayOf(tierBOnSinceMs, nowMs))
                            tierBOnSinceMs = -1L
                        }
                        tierBRequestedOn = false
                        motionDetectedSinceMs = -1L
                        if (capReached) tierBNextEnableAttemptMs = nowMs + 60_000L
                        postTierB = true
                    }
                } else if (eligible && motionDetectedSinceMs >= 0L &&
                    nowMs - motionDetectedSinceMs >= MOTION_SUSTAIN_MS && nowMs >= tierBNextEnableAttemptMs
                ) {
                    if (tierBUsedInWindowLocked(nowMs) >= TIER_B_CAP_MS) {
                        tierBNextEnableAttemptMs = nowMs + 60_000L
                    } else {
                        tierBRequestedOn = true
                        if (tierBOnSinceMs < 0L) tierBOnSinceMs = nowMs
                        postTierB = true
                    }
                }
            }
        }
        if (postTierB) {
            val handler = sensorHandler
            if (handler != null) handler.post { applyTierBDesired() } else runCatching { applyTierBDesired() }
        }
        if (pressureChange != null) {
            val handler = sensorHandler
            if (handler != null) handler.post { applyPressureGateDesired() } else runCatching { applyPressureGateDesired() }
        }
    }


    private fun setTierBRequested(on: Boolean, nowMs: Long) {
        var changed = false
        synchronized(motionGateLock) {
            if (on) {
                if (!tierBRequestedOn && tierBUsedInWindowLocked(nowMs) < TIER_B_CAP_MS) {
                    tierBRequestedOn = true
                    if (tierBOnSinceMs < 0L) tierBOnSinceMs = nowMs
                    changed = true
                }
            } else if (tierBRequestedOn || tierBOnSinceMs >= 0L) {
                if (tierBOnSinceMs >= 0L) {
                    tierBActiveIntervals.addLast(longArrayOf(tierBOnSinceMs, nowMs))
                    tierBOnSinceMs = -1L
                }
                tierBRequestedOn = false
                motionDetectedSinceMs = -1L
                lastMotionSignalMs = 0L
                changed = true
            }
        }
        if (changed) {
            val handler = sensorHandler
            if (handler != null) handler.post { applyTierBDesired() } else runCatching { applyTierBDesired() }
        }
    }

    private fun applyTierBDesired() {
        if (stopped.get()) return
        val want = synchronized(motionGateLock) { tierBRequestedOn } &&
            !wristSuspended && !calibrationActive && sheddingPolicy.tier == ShedTier.FULL
        if (want) enableTierBStreams() else disableTierBStreams()
    }

    private fun pressureGateAllowsRestore(): Boolean =
        !pressureMotionGate.enabled || pressureMotionGate.isOn

    /**
     * Sensor-thread side of the pressure motion gate: parks pressure after the
     * still timeout (keeping its ActiveStream/ChunkWriter sequence state in
     * shedStreams) and restores it on the next motion/step signal.
     */
    private fun applyPressureGateDesired() {
        if (stopped.get()) return
        val manifest = activeManifest ?: return
        if (manifest.profile != PROFILE_ECO || !pressureMotionGate.enabled || calibrationActive) return
        val want = pressureMotionGate.isOn && !wristSuspended && sheddingPolicy.allowTierA()
        if (want) {
            if (activeStreams.containsKey("pressure")) return
            val parked = shedStreams.remove("pressure")
            if (parked != null) {
                val sensor = parked.sensor ?: return
                val handler = sensorHandler ?: return
                val ok = runCatching {
                    sm.registerListener(parked.listener, sensor, parked.periodUs, parked.maxLatencyUs, handler)
                }.getOrDefault(false)
                if (ok) activeStreams["pressure"] = parked else shedStreams["pressure"] = parked
            } else {
                val cfg = sessionConfig
                val req = shedTierARequests.remove("pressure") ?: StreamRequest(
                    "pressure",
                    Sensor.TYPE_PRESSURE,
                    cfg.pressurePeriodUs,
                    cfg.pressureFifoLatencyUs.coerceAtMost(Int.MAX_VALUE.toLong()).toInt(),
                    preferWakeUp = false,
                )
                registerOptionalStream(req, note = "motion_gated", dutyCycled = false)
            }
        } else {
            val entry = activeStreams.remove("pressure") ?: return
            runCatching { sm.unregisterListener(entry.listener) }
            runCatching { entry.writer.rotateNow() }
            shedStreams["pressure"] = entry
        }
    }

    private fun enableTierBStreams() {
        val manifest = activeManifest ?: return
        if (manifest.profile != PROFILE_ECO || stopped.get() || wristSuspended || calibrationActive) return
        if (sheddingPolicy.tier != ShedTier.FULL) return
        val cfg = sessionConfig
        if (cfg.motionGatedImuEnabled) {
            registerOptionalStream(
                StreamRequest(
                    "gyroscope",
                    Sensor.TYPE_GYROSCOPE,
                    cfg.gyroPeriodUs,
                    FIFO_LATENCY_US,
                    preferWakeUp = false,
                ),
                note = "motion_gated",
                dutyCycled = true,
            )
        }
        if (cfg.rotationVectorEnabled) {
            registerOptionalStream(
                StreamRequest(
                    "game_rotation_vector",
                    Sensor.TYPE_GAME_ROTATION_VECTOR,
                    40_000,
                    FIFO_LATENCY_US,
                    preferWakeUp = false,
                ),
                note = "motion_gated",
                dutyCycled = true,
            )
        }
        if (cfg.magnetometerEnabled) {
            registerOptionalStream(
                StreamRequest(
                    "magnetometer",
                    Sensor.TYPE_MAGNETIC_FIELD,
                    100_000,
                    FIFO_LATENCY_US,
                    preferWakeUp = false,
                ),
                note = "motion_gated",
                dutyCycled = true,
            )
        }
    }

    private fun disableTierBStreams() {
        for (name in TIER_B_STREAMS) {
            activeStreams.remove(name)?.let { entry ->
                runCatching { sm.unregisterListener(entry.listener) }
                runCatching { entry.writer.rotateNow() }
            }
            pausedStreams.remove(name)
        }
    }

    // ---------------------------------------------------------------------
    // Calibration dataset mode
    // ---------------------------------------------------------------------

    fun runCalibrationSequence(
        onStep: (CalibrationStep, Int) -> Unit = { _, _ -> },
        onComplete: () -> Unit = {},
    ): Boolean {
        val manifest = activeManifest
        val handler = sensorHandler
        if (stopped.get() || manifest == null || handler == null || burstActive.get()) return false
        // Calibration runs un-gated optical bursts; only eco_continuous owns the
        // PAH8011 exclusively. Refuse other profiles instead of colliding with
        // concurrent continuous PPG/HR streams.
        if (manifest.profile != PROFILE_ECO) return false
        val gen = synchronized(calibrationLock) {
            if (calibrationActive) return false
            calibrationActive = true
            calibrationGeneration += 1
            calibrationOnComplete = onComplete
            calibrationPending = null
            calibrationGeneration
        }
        try {
            HapticController.trigger(context, "ack_short", bypassCooldown = true)
            postCalibration(gen, delayMs = 0L) { startCalibrationStep(0, gen, onStep) }
            return true
        } catch (err: Throwable) {
            Log.w(TAG, "calibration start failed: ${err.message ?: err.javaClass.simpleName}")
            cancelCalibrationInternal(gen)
            return false
        }
    }

    private fun isCalibrationRunning(gen: Int): Boolean =
        calibrationActive && calibrationGeneration == gen && !stopped.get()

    private fun postCalibration(gen: Int, delayMs: Long, block: () -> Unit) {
        val handler = sensorHandler ?: return
        if (!isCalibrationRunning(gen)) return
        val runnable = Runnable {
            if (!isCalibrationRunning(gen)) return@Runnable
            runCatching { block() }.onFailure { err ->
                Log.w(TAG, "calibration step failed: ${err.message ?: err.javaClass.simpleName}")
                cancelCalibrationInternal(gen)
            }
        }
        val previous = synchronized(calibrationLock) {
            if (gen != calibrationGeneration || !calibrationActive) return
            val prev = calibrationPending
            calibrationPending = runnable
            prev
        }
        if (previous != null) handler.removeCallbacks(previous)
        if (delayMs <= 0L) handler.post(runnable) else handler.postDelayed(runnable, delayMs)
    }

    private fun startCalibrationStep(
        index: Int,
        gen: Int,
        onStep: (CalibrationStep, Int) -> Unit,
        attempt: Int = 0,
    ) {
        if (!isCalibrationRunning(gen)) return
        val step = MarkerTaxonomy.CALIBRATION_STEPS.getOrNull(index)
        if (step == null) {
            finishCalibration(gen)
            return
        }
        if (attempt == 0) {
            runCatching { onStep(step, index) }
            HapticController.trigger(context, "ack_short", bypassCooldown = true)
            recordMarker(step.code)
        }
        runPpgBurstInternal(
            durationMs = CALIBRATION_CAPTURE_MS,
            isConfirmation = false,
            calibration = true,
        ) { outcome ->
            if (!isCalibrationRunning(gen)) return@runPpgBurstInternal
            if (outcome != BurstOutcome.COMPLETED) {
                if (stopped.get()) {
                    finishCalibration(gen)
                    return@runPpgBurstInternal
                }
                if (attempt < 6) {
                    // Wait out the optical cooldown (up to 5s) before retrying step 0 ppg_raw.
                    val retryDelay = opticalCoordinator
                        .cooldownRemainingMs(SystemClock.elapsedRealtime())
                        .coerceAtLeast(1_000L)
                    postCalibration(gen, delayMs = retryDelay) {
                        startCalibrationStep(index, gen, onStep, attempt + 1)
                    }
                } else {
                    postCalibration(gen, delayMs = OpticalModeCoordinator.COOLDOWN_MS) {
                        startCalibrationSolo(index, gen, onStep)
                    }
                }
                return@runPpgBurstInternal
            }
            postCalibration(gen, delayMs = OpticalModeCoordinator.COOLDOWN_MS) {
                startCalibrationSolo(index, gen, onStep)
            }
        }
    }

    private fun startCalibrationSolo(index: Int, gen: Int, onStep: (CalibrationStep, Int) -> Unit) {
        if (!isCalibrationRunning(gen)) return
        runSoloHrBurstInternal(
            durationMs = CALIBRATION_CAPTURE_MS,
            calibration = true,
        ) { outcome ->
            if (!isCalibrationRunning(gen)) return@runSoloHrBurstInternal
            if (outcome != BurstOutcome.COMPLETED && stopped.get()) {
                finishCalibration(gen)
                return@runSoloHrBurstInternal
            }
            val next = index + 1
            if (next >= MarkerTaxonomy.CALIBRATION_STEPS.size) {
                postCalibration(gen, delayMs = 0L) { finishCalibration(gen) }
            } else {
                postCalibration(gen, delayMs = OpticalModeCoordinator.COOLDOWN_MS) {
                    startCalibrationStep(next, gen, onStep)
                }
            }
        }
    }

    private fun finishCalibration(gen: Int) {
        val callback: (() -> Unit)?
        synchronized(calibrationLock) {
            if (gen != calibrationGeneration || !calibrationActive) return
            calibrationActive = false
            calibrationGeneration += 1
            calibrationPending?.let { sensorHandler?.removeCallbacks(it) }
            calibrationPending = null
            callback = calibrationOnComplete
            calibrationOnComplete = null
        }
        try {
            runCatching { HapticController.trigger(context, "confirm_prompt", bypassCooldown = true) }
        } finally {
            runCatching { callback?.invoke() }
        }
    }

    private fun cancelCalibrationInternal(gen: Int) {
        val callback: (() -> Unit)?
        synchronized(calibrationLock) {
            if (gen != calibrationGeneration || !calibrationActive) return
            calibrationActive = false
            calibrationGeneration += 1
            calibrationPending?.let { sensorHandler?.removeCallbacks(it) }
            calibrationPending = null
            callback = calibrationOnComplete
            calibrationOnComplete = null
        }
        runCatching { callback?.invoke() }
    }

    fun cancelCalibration() {
        val callback: (() -> Unit)?
        synchronized(calibrationLock) {
            if (!calibrationActive) return
            calibrationActive = false
            calibrationGeneration += 1
            calibrationPending?.let { sensorHandler?.removeCallbacks(it) }
            calibrationPending = null
            callback = calibrationOnComplete
            calibrationOnComplete = null
        }
        // Clear burst bookkeeping so a cancelled calibration can never leak
        // CheapPpgJudge suppression or a stale verdict into the next burst.
        burstTrackPpgStats = false
        burstPpgCount = 0
        burstPpgSum = 0.0
        runCatching { callback?.invoke() }
    }

    private fun shutdownThreads() {
        runCatching { sensorThread?.quitSafely() }
        runCatching { writerThread?.quitSafely() }
        sensorThread = null
        sensorHandler = null
        writerThread = null
        writerHandler = null
    }

    private fun isCharging(): Boolean {
        val intent = context.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        return (intent?.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0) ?: 0) != 0
    }

    private fun readBattery(ctx: Context): Pair<Int, Int> {
        val intent = ctx.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        val level = intent?.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) ?: -1
        val scale = intent?.getIntExtra(BatteryManager.EXTRA_SCALE, 100) ?: 100
        val pct = if (level >= 0 && scale > 0) (level * 100) / scale else -1
        val temp = intent?.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, -1) ?: -1
        return pct to temp
    }
}

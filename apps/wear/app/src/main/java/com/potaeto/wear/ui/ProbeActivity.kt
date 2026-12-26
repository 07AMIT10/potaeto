package com.potaeto.wear.ui

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.graphics.Color
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.os.Bundle
import android.os.Handler
import android.os.HandlerThread
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import android.util.TypedValue
import android.view.Gravity
import android.view.WindowManager
import android.widget.Button
import android.widget.CheckBox
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import androidx.wear.widget.BoxInsetLayout
import com.potaeto.wear.capability.SensorInventory
import com.potaeto.wear.core.AtomicJson
import com.potaeto.wear.core.DataQualityTracker
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.Locale
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Single-sensor verification & timing probe bench.
 * Supports UI operation or deterministic ADB probe runs (`ACTION_RUN_PROBE`).
 */
class ProbeActivity : AppCompatActivity() {

    private lateinit var sm: SensorManager
    private lateinit var sensors: List<Sensor>
    private var selectedIndex = 0

    private lateinit var sensorBtn: Button
    private lateinit var fifoCheck: CheckBox
    private lateinit var wakeCheck: CheckBox
    private lateinit var runBtn: Button
    private lateinit var outText: TextView

    private val running = AtomicBoolean(false)
    private val mainHandler = Handler(Looper.getMainLooper())
    private var sensorThread: HandlerThread? = null
    private var activeListener: SensorEventListener? = null
    private var wakeLock: PowerManager.WakeLock? = null
    private var tracker: DataQualityTracker? = null
    private var lastSampleValues: FloatArray? = null
    private var probeDurationSec = 20
    private var probeStartMs = 0L

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        sm = getSystemService(Context.SENSOR_SERVICE) as SensorManager
        val priorityTypes = listOf(
            Sensor.TYPE_ACCELEROMETER,
            Sensor.TYPE_GYROSCOPE,
            SensorInventory.CANDIDATE_PPG_TYPE,
            Sensor.TYPE_HEART_RATE,
            34,
            Sensor.TYPE_PRESSURE,
            Sensor.TYPE_MAGNETIC_FIELD,
            Sensor.TYPE_LIGHT,
        )
        val all = sm.getSensorList(Sensor.TYPE_ALL)
        sensors = all.sortedWith(
            compareBy<Sensor> { s ->
                val idx = priorityTypes.indexOf(s.type)
                if (idx >= 0) idx else 100 + s.type
            }.thenBy { it.isWakeUpSensor }
        )

        buildUi()

        val reqType = intent?.getIntExtra("sensor_type", -1) ?: -1
        val wantWakeUp = intent?.getBooleanExtra("wake_up", false) ?: false
        if (reqType >= 0) {
            val idx = sensors.indexOfFirst { it.type == reqType && it.isWakeUpSensor == wantWakeUp }
                .takeIf { it >= 0 }
                ?: sensors.indexOfFirst { it.type == reqType }
            if (idx >= 0) selectedIndex = idx
        }
        probeDurationSec = intent?.getIntExtra("duration_s", 20)?.coerceIn(3, 120) ?: 20
        fifoCheck.isChecked = intent?.getBooleanExtra("fifo", false) ?: false
        wakeCheck.isChecked = intent?.getBooleanExtra("wakelock", true) ?: true
        updateSelectedLabel()

        if (intent?.getBooleanExtra("auto_start", false) == true) {
            startProbe()
        }
    }

    private fun buildUi() {
        val root = BoxInsetLayout(this).apply { setBackgroundColor(Color.BLACK) }
        val scroll = ScrollView(this).apply {
            layoutParams = BoxInsetLayout.LayoutParams(
                BoxInsetLayout.LayoutParams.MATCH_PARENT,
                BoxInsetLayout.LayoutParams.MATCH_PARENT,
            ).apply { boxedEdges = BoxInsetLayout.LayoutParams.BOX_ALL }
        }
        val col = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            setPadding(8, 8, 8, 24)
        }

        sensorBtn = Button(this).apply {
            setTextColor(Color.WHITE)
            setBackgroundColor(Color.parseColor("#262626"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            isAllCaps = false
            setOnClickListener {
                if (!running.get() && sensors.isNotEmpty()) {
                    selectedIndex = (selectedIndex + 1) % sensors.size
                    updateSelectedLabel()
                }
            }
        }
        col.addView(sensorBtn)

        fifoCheck = CheckBox(this).apply {
            text = "FIFO batch 5s"
            setTextColor(Color.WHITE)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
        }
        col.addView(fifoCheck)

        wakeCheck = CheckBox(this).apply {
            text = "Hold Partial WakeLock"
            setTextColor(Color.WHITE)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            isChecked = true
        }
        col.addView(wakeCheck)

        runBtn = Button(this).apply {
            text = "Run ${probeDurationSec}s Probe"
            setTextColor(Color.WHITE)
            setBackgroundColor(Color.parseColor("#ED751A"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            isAllCaps = false
            setOnClickListener {
                if (running.get()) stopProbe() else startProbe()
            }
        }
        col.addView(runBtn)

        outText = TextView(this).apply {
            setTextColor(Color.LTGRAY)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            setPadding(4, 8, 4, 8)
            text = "Tap sensor above to cycle."
        }
        col.addView(outText)

        scroll.addView(col)
        root.addView(scroll)
        setContentView(root)
        RotaryScrollHelper.attach(scroll)
    }

    private fun updateSelectedLabel() {
        val s = sensors.getOrNull(selectedIndex) ?: return
        sensorBtn.text = "Sensor: ${s.type} ${s.name.take(18)} (w=${s.isWakeUpSensor})"
    }

    private fun startProbe() {
        val sensor = sensors.getOrNull(selectedIndex) ?: return
        if (
            sensor.type == Sensor.TYPE_HEART_RATE &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.BODY_SENSORS) != PackageManager.PERMISSION_GRANTED
        ) {
            ActivityCompat.requestPermissions(this, arrayOf(Manifest.permission.BODY_SENSORS), 2001)
            outText.text = "Requested BODY_SENSORS; tap Run again."
            return
        }

        val periodUs = when (sensor.type) {
            SensorInventory.CANDIDATE_PPG_TYPE -> SensorManager.SENSOR_DELAY_FASTEST
            Sensor.TYPE_ACCELEROMETER, Sensor.TYPE_GYROSCOPE, Sensor.TYPE_MAGNETIC_FIELD -> 20_000
            else -> SensorManager.SENSOR_DELAY_NORMAL
        }
        val latencyUs = if (fifoCheck.isChecked) 5_000_000 else 0

        if (wakeCheck.isChecked) {
            window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "PotaetoWear:Probe").apply {
                setReferenceCounted(false)
                acquire((probeDurationSec + 10) * 1000L)
            }
        }

        val qTracker = DataQualityTracker(expectedPeriodUs = periodUs)
        tracker = qTracker
        lastSampleValues = null
        val thread = HandlerThread("potaeto-probe").apply { start() }
        sensorThread = thread
        val handler = Handler(thread.looper)

        val listener = object : SensorEventListener {
            override fun onSensorChanged(event: SensorEvent) {
                if (!running.get()) return
                val copy = event.values.copyOf()
                lastSampleValues = copy
                qTracker.record(event.timestamp, event.accuracy, copy)
            }

            override fun onAccuracyChanged(s: Sensor, accuracy: Int) = Unit
        }
        activeListener = listener
        running.set(true)
        probeStartMs = SystemClock.elapsedRealtime()
        runBtn.text = "Stop Probe"

        val registered = try {
            sm.registerListener(listener, sensor, periodUs, latencyUs, handler)
        } catch (err: Exception) {
            running.set(false)
            outText.text = "Registration failed: ${err.javaClass.simpleName}: ${err.message}"
            cleanupProbeResources()
            return
        }
        if (!registered) {
            running.set(false)
            outText.text = "registerListener returned false for type=${sensor.type}"
            cleanupProbeResources()
            return
        }

        mainHandler.postDelayed({ updateProgress(sensor) }, 1000L)
        mainHandler.postDelayed({ stopProbe() }, probeDurationSec * 1000L)
    }

    private fun updateProgress(sensor: Sensor) {
        if (!running.get()) return
        val sum = tracker?.summary() ?: return
        val elapsedS = (SystemClock.elapsedRealtime() - probeStartMs) / 1000L
        val preview = lastSampleValues?.joinToString(", ") { String.format(Locale.US, "%.3f", it) } ?: "—"
        outText.text = String.format(
            Locale.US,
            "Running %ds/%ds · %s\ncount=%d hz=%.2f len=%d\nvals=[%s]",
            elapsedS,
            probeDurationSec,
            sensor.name.take(20),
            sum.count,
            sum.observedHz,
            sum.maxVectorLength,
            preview,
        )
        mainHandler.postDelayed({ updateProgress(sensor) }, 1000L)
    }

    private fun stopProbe() {
        if (!running.getAndSet(false)) return
        mainHandler.removeCallbacksAndMessages(null)
        activeListener?.let {
            runCatching { sm.flush(it) }
            runCatching { sm.unregisterListener(it) }
        }
        val sensor = sensors.getOrNull(selectedIndex)
        val sum = tracker?.summary()
        val preview = lastSampleValues?.toList() ?: emptyList()
        cleanupProbeResources()
        runBtn.text = "Run ${probeDurationSec}s Probe"

        if (sensor != null && sum != null) {
            val out = JSONObject().apply {
                put("type", sensor.type)
                put("string_type", sensor.stringType.orEmpty())
                put("name", sensor.name.orEmpty())
                put("vendor", sensor.vendor.orEmpty())
                put("wake_up", sensor.isWakeUpSensor)
                put("fifo_max", sensor.fifoMaxEventCount)
                put("fifo_used", fifoCheck.isChecked)
                put("wakelock_used", wakeCheck.isChecked)
                put("duration_s", probeDurationSec)
                put("count", sum.count)
                put("observed_hz", sum.observedHz)
                put("min_dt_ms", sum.minDtMs)
                put("median_dt_ms", sum.medianDtMs)
                put("p95_dt_ms", sum.p95DtMs)
                put("p99_dt_ms", sum.p99DtMs)
                put("max_dt_ms", sum.maxDtMs)
                put("gaps", sum.gapCount)
                put("duplicate_ts", sum.duplicateTimestamps)
                put("regressing_ts", sum.regressingTimestamps)
                put("non_finite", sum.nonFiniteCount)
                put("min_vector_len", sum.minVectorLength)
                put("max_vector_len", sum.maxVectorLength)
                put("sample_values", JSONArray(preview))
            }
            val baseDir = getExternalFilesDir(null) ?: filesDir
            val diagDir = File(baseDir, "diagnostics").apply { mkdirs() }
            val file = File(diagDir, "probe-${sensor.type}.json")
            AtomicJson.write(file, out)

            outText.text = String.format(
                Locale.US,
                "DONE %s (%d)\ncount=%d hz=%.2f\ndt med=%.1f p95=%.1f max=%.1f ms\ngaps=%d reg=%d len=%d..%d\nvals=%s\nSaved %s",
                sensor.name.take(18),
                sensor.type,
                sum.count,
                sum.observedHz,
                sum.medianDtMs,
                sum.p95DtMs,
                sum.maxDtMs,
                sum.gapCount,
                sum.regressingTimestamps,
                sum.minVectorLength,
                sum.maxVectorLength,
                preview.joinToString(",") { String.format(Locale.US, "%.2f", it) },
                file.name,
            )
        }
    }

    private fun cleanupProbeResources() {
        window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        runCatching { sensorThread?.quitSafely() }
        sensorThread = null
        activeListener = null
        wakeLock?.let { if (it.isHeld) runCatching { it.release() } }
        wakeLock = null
    }

    override fun onDestroy() {
        stopProbe()
        super.onDestroy()
    }
}

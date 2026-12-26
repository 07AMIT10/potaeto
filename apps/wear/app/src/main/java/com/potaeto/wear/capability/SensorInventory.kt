package com.potaeto.wear.capability

import android.app.ActivityManager
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.hardware.Sensor
import android.hardware.SensorManager
import android.os.BatteryManager
import android.os.Build
import android.os.StatFs
import android.os.Vibrator
import android.view.InputDevice
import com.potaeto.wear.core.AppVersion
import com.potaeto.wear.core.AtomicJson
import com.potaeto.wear.transport.WatchConfig
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.time.Instant

data class SensorRecord(
    val type: Int,
    val stringType: String,
    val name: String,
    val vendor: String,
    val version: Int,
    val resolution: Float,
    val maximumRange: Float,
    val minDelayUs: Int,
    val maxDelayUs: Int,
    val fifoMaxEventCount: Int,
    val fifoReservedEventCount: Int,
    val powerMa: Float,
    val reportingMode: Int,
    val wakeUp: Boolean,
    val additionalInfoSupported: Boolean,
    val dynamic: Boolean,
    val isPpgCandidate: Boolean,
    val isHeartRate: Boolean,
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("type", type)
        put("string_type", stringType)
        put("name", name)
        put("vendor", vendor)
        put("version", version)
        put("resolution", resolution.toDouble())
        put("maximum_range", maximumRange.toDouble())
        put("min_delay_us", minDelayUs)
        put("max_delay_us", maxDelayUs)
        put("fifo_max_event_count", fifoMaxEventCount)
        put("fifo_reserved_event_count", fifoReservedEventCount)
        put("power_ma", powerMa.toDouble())
        put("reporting_mode", reportingMode)
        put("wake_up", wakeUp)
        put("additional_info_supported", additionalInfoSupported)
        put("dynamic", dynamic)
        put("is_ppg_candidate", isPpgCandidate)
        put("is_heart_rate", isHeartRate)
    }
}

object SensorInventory {

    const val CANDIDATE_PPG_TYPE = 65572

    fun listSensors(context: Context): List<SensorRecord> {
        val sm = context.getSystemService(Context.SENSOR_SERVICE) as SensorManager
        return sm.getSensorList(Sensor.TYPE_ALL).map { s ->
            val strType = s.stringType.orEmpty()
            val sName = s.name.orEmpty()
            val isPpg = s.type == CANDIDATE_PPG_TYPE ||
                strType.contains("ppg", ignoreCase = true) ||
                sName.contains("ppg", ignoreCase = true)
            SensorRecord(
                type = s.type,
                stringType = strType,
                name = sName,
                vendor = s.vendor.orEmpty(),
                version = s.version,
                resolution = s.resolution,
                maximumRange = s.maximumRange,
                minDelayUs = s.minDelay,
                maxDelayUs = s.maxDelay,
                fifoMaxEventCount = s.fifoMaxEventCount,
                fifoReservedEventCount = s.fifoReservedEventCount,
                powerMa = s.power,
                reportingMode = s.reportingMode,
                wakeUp = s.isWakeUpSensor,
                additionalInfoSupported = s.isAdditionalInfoSupported,
                dynamic = s.isDynamicSensor,
                isPpgCandidate = isPpg,
                isHeartRate = s.type == Sensor.TYPE_HEART_RATE,
            )
        }
    }

    fun buildFullReport(context: Context): JSONObject {
        val sensors = listSensors(context)
        val pm = context.packageManager
        val am = context.getSystemService(Context.ACTIVITY_SERVICE) as ActivityManager
        val memInfo = ActivityManager.MemoryInfo()
        am.getMemoryInfo(memInfo)

        val stat = StatFs(context.filesDir.absolutePath)
        val vib = context.getSystemService(Context.VIBRATOR_SERVICE) as? Vibrator

        val batteryIntent = context.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        val level = batteryIntent?.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) ?: -1
        val scale = batteryIntent?.getIntExtra(BatteryManager.EXTRA_SCALE, 100) ?: 100
        val battPct = if (level >= 0 && scale > 0) (level * 100) / scale else -1
        val voltageMv = batteryIntent?.getIntExtra(BatteryManager.EXTRA_VOLTAGE, -1) ?: -1
        val tempTenths = batteryIntent?.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, -1) ?: -1
        val plugged = batteryIntent?.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0) ?: 0

        val features = JSONObject().apply {
            put("watch", pm.hasSystemFeature(PackageManager.FEATURE_WATCH))
            put("wifi", pm.hasSystemFeature(PackageManager.FEATURE_WIFI))
            put("bluetooth", pm.hasSystemFeature(PackageManager.FEATURE_BLUETOOTH))
            put("bluetooth_le", pm.hasSystemFeature(PackageManager.FEATURE_BLUETOOTH_LE))
            put("location_gps", pm.hasSystemFeature(PackageManager.FEATURE_LOCATION_GPS))
            put("microphone", pm.hasSystemFeature(PackageManager.FEATURE_MICROPHONE))
            put("nfc", pm.hasSystemFeature(PackageManager.FEATURE_NFC))
            put("ram_low", pm.hasSystemFeature(PackageManager.FEATURE_RAM_LOW))
            put("sensor_heart_rate", pm.hasSystemFeature(PackageManager.FEATURE_SENSOR_HEART_RATE))
            put("sensor_barometer", pm.hasSystemFeature(PackageManager.FEATURE_SENSOR_BAROMETER))
            put("sensor_gyroscope", pm.hasSystemFeature(PackageManager.FEATURE_SENSOR_GYROSCOPE))
            put("sensor_accelerometer", pm.hasSystemFeature(PackageManager.FEATURE_SENSOR_ACCELEROMETER))
            put("sensor_step_counter", pm.hasSystemFeature(PackageManager.FEATURE_SENSOR_STEP_COUNTER))
        }

        val inputDevices = JSONArray().apply {
            for (id in InputDevice.getDeviceIds()) {
                val dev = InputDevice.getDevice(id) ?: continue
                put(
                    JSONObject().apply {
                        put("id", id)
                        put("name", dev.name)
                        put("sources", dev.sources)
                        put("is_rotary", (dev.sources and InputDevice.SOURCE_ROTARY_ENCODER) == InputDevice.SOURCE_ROTARY_ENCODER)
                    }
                )
            }
        }

        val appVersion = AppVersion.current(context)
        return JSONObject().apply {
            put("captured_at_utc", Instant.now().toString())
            put("app_version", appVersion.versionName)
            put("app_version_code", appVersion.versionCode)
            put("version_name", appVersion.versionName)
            put("version_code", appVersion.versionCode)
            put("config_capabilities", JSONObject().apply {
                put("schema", WatchConfig.SUPPORTED_SCHEMA)
                put("version_code", appVersion.versionCode)
                put("keys", JSONArray(WatchConfig.ALL_KEYS))
            })
            put("os_sdk", Build.VERSION.SDK_INT)
            put("os_release", Build.VERSION.RELEASE)
            put("security_patch", Build.VERSION.SECURITY_PATCH)
            put("model", Build.MODEL)
            put("device", Build.DEVICE)
            put("manufacturer", Build.MANUFACTURER)
            put("fingerprint", Build.FINGERPRINT)
            put("abis", JSONArray(Build.SUPPORTED_ABIS.toList()))
            put("ram_total_bytes", memInfo.totalMem)
            put("ram_avail_bytes", memInfo.availMem)
            put("data_total_bytes", stat.totalBytes)
            put("data_avail_bytes", stat.availableBytes)
            put("battery", JSONObject().apply {
                put("pct", battPct)
                put("voltage_mv", voltageMv)
                put("temp_tenths_c", tempTenths)
                put("plugged", plugged)
            })
            put("vibrator", JSONObject().apply {
                put("has_vibrator", vib?.hasVibrator() ?: false)
                put("has_amplitude_control", vib?.hasAmplitudeControl() ?: false)
            })
            put("features", features)
            put("input_devices", inputDevices)
            put("sensor_count", sensors.size)
            put("sensors", JSONArray().apply { sensors.forEach { put(it.toJson()) } })
        }
    }

    fun exportToFile(context: Context, report: JSONObject): File {
        val baseDir = context.getExternalFilesDir(null) ?: context.filesDir
        val diagDir = File(baseDir, "diagnostics")
        if (!diagDir.exists()) diagDir.mkdirs()
        val latest = File(diagDir, "sensor-inventory.json")
        AtomicJson.write(latest, report)
        return latest
    }
}

package com.potaeto.wear.acquisition

import android.content.Context
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.nio.charset.StandardCharsets

data class CalibrationStep(
    val code: Float,
    val label: String,
    val key: String,
)

data class PendingMarker(
    val code: Float,
    val utcMs: Long,
    val clockSource: String,
)

/**
 * Canonical `event_marker` code taxonomy shared with backend `processing.py` / `body.py`.
 *
 * Codes `2.0..7.0` are strictly reserved for `WornFusionGate` pause/resume markers and
 * must never be reused for lifestyle or calibration tags.
 */
object MarkerTaxonomy {
    const val CODE_USER_TAG = 1.0f

    // Reserved fusion gate codes (must never overlap user or calibration tags).
    val FUSION_RESERVED_CODES: Set<Float> = setOf(2f, 3f, 4f, 5f, 6f, 7f)

    // Lifestyle & event tags (10.0 - 19.0)
    const val CODE_MEAL = 10.0f
    const val CODE_CAFFEINE = 11.0f
    const val CODE_SLEEP_START = 12.0f
    const val CODE_WAKE_UP = 13.0f
    const val CODE_WALK_START = 14.0f
    const val CODE_WALK_END = 15.0f
    const val CODE_STRESSED = 16.0f
    const val CODE_HEADACHE = 17.0f
    const val CODE_MEDS = 18.0f
    const val CODE_VOICE_NOTE = 19.0f

    // Calibration sequence tags (90.0 - 94.0)
    const val CODE_CALIB_TIGHT_WRIST = 90.0f
    const val CODE_CALIB_LOOSE_WRIST = 91.0f
    const val CODE_CALIB_DESK_FLAT = 92.0f
    const val CODE_CALIB_AIR = 93.0f
    const val CODE_CALIB_STATIONARY = 94.0f

    val LIFESTYLE_CODES: Set<Float> = setOf(
        CODE_MEAL,
        CODE_CAFFEINE,
        CODE_SLEEP_START,
        CODE_WAKE_UP,
        CODE_WALK_START,
        CODE_WALK_END,
        CODE_STRESSED,
        CODE_HEADACHE,
        CODE_MEDS,
        CODE_VOICE_NOTE,
    )

    val CALIBRATION_STEPS: List<CalibrationStep> = listOf(
        CalibrationStep(CODE_CALIB_TIGHT_WRIST, "Tight wrist (stationary)", "tight_wrist"),
        CalibrationStep(CODE_CALIB_LOOSE_WRIST, "Loose wrist (stationary)", "loose_wrist"),
        CalibrationStep(CODE_CALIB_DESK_FLAT, "Flat desk", "desk_flat"),
        CalibrationStep(CODE_CALIB_AIR, "Open air (off-wrist)", "air"),
        CalibrationStep(CODE_CALIB_STATIONARY, "Normal seated still", "stationary"),
    )

    val CALIBRATION_CODES: Set<Float> = CALIBRATION_STEPS.mapTo(LinkedHashSet()) { it.code }

    fun labelFor(code: Float): String = when (code) {
        CODE_USER_TAG -> "user_tag"
        2.0f -> "wrist_off"
        3.0f -> "wrist_on"
        4.0f -> "wrist_off_still"
        5.0f -> "wrist_on_steps"
        6.0f -> "wrist_on_ppg"
        7.0f -> "fusion_reserved"
        CODE_MEAL -> "meal"
        CODE_CAFFEINE -> "caffeine"
        CODE_SLEEP_START -> "sleep_start"
        CODE_WAKE_UP -> "wake_up"
        CODE_WALK_START -> "walk_start"
        CODE_WALK_END -> "walk_end"
        CODE_STRESSED -> "stressed"
        CODE_HEADACHE -> "headache"
        CODE_MEDS -> "meds"
        CODE_VOICE_NOTE -> "voice_note"
        CODE_CALIB_TIGHT_WRIST -> "calib_tight_wrist"
        CODE_CALIB_LOOSE_WRIST -> "calib_loose_wrist"
        CODE_CALIB_DESK_FLAT -> "calib_desk_flat"
        CODE_CALIB_AIR -> "calib_air"
        CODE_CALIB_STATIONARY -> "calib_stationary"
        else -> "unknown_${code.toInt()}"
    }
}

/**
 * Durable JSON-lines queue (`files/pending_markers.jsonl`) for markers dropped
 * while capture is `STOPPED` or `PAUSED`, drained when capture starts/resumes.
 */
object PendingMarkerQueue {
    const val FILENAME = "pending_markers.jsonl"
    private val lock = Any()

    private fun queueFile(context: Context): File =
        File(context.applicationContext.filesDir, FILENAME)

    fun enqueue(context: Context, code: Float, utcMs: Long, clockSource: String) {
        enqueue(queueFile(context), code, utcMs, clockSource)
    }

    fun drainAll(context: Context): List<PendingMarker> =
        drainAll(queueFile(context))

    fun count(context: Context): Int =
        count(queueFile(context))

    fun enqueue(file: File, code: Float, utcMs: Long, clockSource: String) {
        val line = JSONObject()
            .put("code", code.toDouble())
            .put("utc_ms", utcMs)
            .put("clock_source", clockSource)
            .toString() + "\n"
        synchronized(lock) {
            val parent = file.parentFile
            if (parent != null && !parent.exists()) parent.mkdirs()
            FileOutputStream(file, true).use { fos ->
                fos.write(line.toByteArray(StandardCharsets.UTF_8))
                fos.flush()
                fos.fd.sync()
            }
        }
    }

    fun drainAll(file: File): List<PendingMarker> {
        synchronized(lock) {
            if (!file.exists()) return emptyList()
            val out = mutableListOf<PendingMarker>()
            runCatching {
                file.readLines(StandardCharsets.UTF_8).forEach { raw ->
                    val trimmed = raw.trim()
                    if (trimmed.isEmpty()) return@forEach
                    runCatching {
                        val obj = JSONObject(trimmed)
                        val code = obj.getDouble("code").toFloat()
                        val utcMs = obj.getLong("utc_ms")
                        val source = obj.optString("clock_source", "SYSTEM")
                        if (code.isFinite()) {
                            out += PendingMarker(code = code, utcMs = utcMs, clockSource = source)
                        }
                    }
                }
            }
            file.delete()
            return out
        }
    }

    fun count(file: File): Int {
        synchronized(lock) {
            if (!file.exists()) return 0
            return runCatching {
                file.readLines(StandardCharsets.UTF_8).count { it.isNotBlank() }
            }.getOrDefault(0)
        }
    }
}

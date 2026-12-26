package com.potaeto.wear.actuators

import android.content.Context
import android.os.VibrationEffect
import android.os.Vibrator
import com.potaeto.wear.transport.Prefs

/**
 * Finite, cooldown-guarded haptic actuator vocabulary (`qti-haptics` / `Vibrator`).
 */
object HapticController {

    private const val MIN_COOLDOWN_MS = 1_200L

    @Volatile
    private var lastVibrateElapsedMs: Long = 0L

    val allowedPatterns = setOf("ack_short", "attention", "urgent", "confirm_prompt", "marker_added")

    fun trigger(context: Context, patternId: String, bypassCooldown: Boolean = false): Pair<Boolean, String> {
        if (Prefs(context).hapticsMuted) {
            return false to "haptics_muted"
        }
        if (patternId !in allowedPatterns) {
            return false to "unknown_pattern"
        }
        val now = android.os.SystemClock.elapsedRealtime()
        if (!bypassCooldown && (now - lastVibrateElapsedMs) < MIN_COOLDOWN_MS) {
            return false to "cooldown_active"
        }
        val vib = context.getSystemService(Context.VIBRATOR_SERVICE) as? Vibrator
            ?: return false to "no_vibrator_service"
        if (!vib.hasVibrator()) {
            return false to "no_vibrator_hardware"
        }

        val effect = when (patternId) {
            "ack_short" -> VibrationEffect.createOneShot(80L, VibrationEffect.DEFAULT_AMPLITUDE)
            "marker_added" -> VibrationEffect.createWaveform(longArrayOf(0L, 45L, 50L, 45L), -1)
            "attention" -> VibrationEffect.createWaveform(longArrayOf(0L, 90L, 80L, 90L), -1)
            "urgent" -> VibrationEffect.createWaveform(longArrayOf(0L, 260L, 100L, 180L), -1)
            "confirm_prompt" -> VibrationEffect.createWaveform(longArrayOf(0L, 70L, 70L, 180L, 70L, 70L), -1)
            else -> return false to "unknown_pattern"
        }
        vib.vibrate(effect)
        lastVibrateElapsedMs = now
        return true to "vibrated:$patternId"
    }
}

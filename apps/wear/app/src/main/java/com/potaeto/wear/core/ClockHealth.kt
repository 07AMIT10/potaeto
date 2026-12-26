package com.potaeto.wear.core

import android.content.Context
import android.provider.Settings
import kotlin.math.abs

enum class ClockSource {
    SYSTEM,
    SERVER_CORRECTED,
    UNTRUSTED,
}

data class ClockResolution(
    val utcMs: Long,
    val source: ClockSource,
    val skewMs: Long? = null,
) {
    val isTrusted: Boolean get() = source != ClockSource.UNTRUSTED
}

/**
 * Pure clock-sanity and monotonic server-time offset helper.
 *
 * Wear OS 2 has no standalone NTP client (`network_time_update_service` is absent)
 * and relies solely on the phone companion app for time sync. After a full-drain
 * reboot without the companion app, the watch clock can reset years into the past.
 *
 * This helper keeps session timestamps accurate by anchoring the server's HTTP
 * `Date` / `server_time_ms` to `elapsedRealtime()` within the same boot.
 */
object ClockHealth {
    /** 2025-01-01T00:00:00Z — anything earlier is considered an unsynced RTC. */
    const val MIN_SANE_UTC_MS = 1_735_689_600_000L

    /** 2100-01-01T00:00:00Z — sanity upper bound. */
    const val MAX_SANE_UTC_MS = 4_102_444_800_000L

    /** Ignore tiny sub-minute differences caused by HTTP Date 1-second rounding. */
    const val MAX_ACCEPTABLE_SKEW_MS = 60_000L

    fun isClockSane(utcMs: Long): Boolean = utcMs in MIN_SANE_UTC_MS..MAX_SANE_UTC_MS

    fun isServerTimePlausible(serverUtcMs: Long): Boolean = isClockSane(serverUtcMs)

    fun resolve(
        rawNowUtcMs: Long,
        nowElapsedMs: Long,
        bootCount: Int,
        refServerUtcMs: Long,
        refServerElapsedMs: Long,
        refBootCount: Int,
    ): ClockResolution {
        val systemSane = isClockSane(rawNowUtcMs)
        val hasSameBootRef =
            refBootCount >= 0 &&
                bootCount == refBootCount &&
                refServerElapsedMs >= 0L &&
                nowElapsedMs >= refServerElapsedMs &&
                isServerTimePlausible(refServerUtcMs)

        if (hasSameBootRef) {
            val estimatedUtcMs = refServerUtcMs + (nowElapsedMs - refServerElapsedMs)
            val skewMs = estimatedUtcMs - rawNowUtcMs
            if (!systemSane || abs(skewMs) > MAX_ACCEPTABLE_SKEW_MS) {
                return ClockResolution(
                    utcMs = estimatedUtcMs,
                    source = ClockSource.SERVER_CORRECTED,
                    skewMs = skewMs,
                )
            }
            return ClockResolution(
                utcMs = rawNowUtcMs,
                source = ClockSource.SYSTEM,
                skewMs = skewMs,
            )
        }

        return if (systemSane) {
            ClockResolution(utcMs = rawNowUtcMs, source = ClockSource.SYSTEM, skewMs = null)
        } else {
            ClockResolution(utcMs = rawNowUtcMs, source = ClockSource.UNTRUSTED, skewMs = null)
        }
    }

    fun bootCount(context: Context): Int =
        runCatching {
            Settings.Global.getInt(context.contentResolver, Settings.Global.BOOT_COUNT, -1)
        }.getOrDefault(-1)
}

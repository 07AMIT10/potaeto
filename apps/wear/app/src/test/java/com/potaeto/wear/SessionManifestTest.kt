package com.potaeto.wear

import com.potaeto.wear.core.AtomicJson
import com.potaeto.wear.core.SessionManifest
import com.potaeto.wear.core.StreamDescriptor
import org.junit.Assert.assertEquals
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File

class SessionManifestTest {

    @Rule
    @JvmField
    val tmp = TemporaryFolder()

    @Test
    fun `manifest round-trips cleanly through atomic json`() {
        val manifest = SessionManifest(
            sessionId = "ws_roundtrip",
            devicePseudonym = "wear-edge-01",
            appVersion = "0.1.0",
            firmwareFingerprint = "vendor/device/device:9/BUILD/1:user/release-keys",
            osSdk = 28,
            profile = "imu_50hz",
            status = "completed",
            startedAtIso = "2026-12-08T10:00:00Z",
            endedAtIso = "2026-12-08T10:05:00Z",
            tzOffsetMin = 330,
            anchorUtcMs = 1765188000000L,
            anchorElapsedNs = 900_000_000L,
            streams = listOf(
                StreamDescriptor(
                    stream = "accelerometer",
                    sensorType = 1,
                    sensorStringType = "android.sensor.accelerometer",
                    sensorName = "BMI120 Accelerometer",
                    sensorVendor = "BOSCH",
                    requestedPeriodUs = 20_000,
                    requestedMaxLatencyUs = 5_000_000,
                    minDelayUs = 20_000,
                    fifoMaxEventCount = 10_000,
                    registered = true,
                )
            ),
            batteryStart = 88,
            batteryEnd = 84,
            notes = listOf("ok"),
            registeredOnServer = true,
            completedOnServer = true,
        )

        val file = File(tmp.root, "manifest.json")
        AtomicJson.write(file, manifest.toJson())
        val loaded = SessionManifest.fromJson(AtomicJson.readObject(file))
        assertEquals(manifest.sessionId, loaded.sessionId)
        assertEquals(manifest.anchorUtcMs, loaded.anchorUtcMs)
        assertEquals(1, loaded.streams.size)
        assertEquals(10_000, loaded.streams[0].fifoMaxEventCount)
        assertEquals(84, loaded.batteryEnd)
        assertEquals(true, loaded.completedOnServer)
    }
}

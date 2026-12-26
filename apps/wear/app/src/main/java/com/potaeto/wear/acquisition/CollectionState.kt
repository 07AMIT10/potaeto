package com.potaeto.wear.acquisition

import java.util.concurrent.CopyOnWriteArraySet

data class StreamStats(
    val stream: String,
    val count: Long,
    val observedHz: Double,
    val vectorLength: Int,
    val lastValuesPreview: String,
    val gaps: Long,
    val medianDtMs: Double,
    val p95DtMs: Double,
)

data class CaptureSnapshot(
    val active: Boolean,
    val sessionId: String?,
    val profile: String,
    val startedElapsedMs: Long,
    val elapsedMs: Long,
    val streams: List<StreamStats>,
    val lastSampleUtcMs: Long?,
    val batteryPct: Int,
    val batteryTempTenthsC: Int,
    val freeMb: Long,
    val pendingChunks: Int,
    val uploadState: String,
    val lastError: String?,
    val activePrompt: String?,
    val pendingPromptCommandId: String? = null,
    val pendingPromptOptions: List<String> = emptyList(),
    val markerCount: Int = 0,
    val lastHrBpm: Float? = null,
    /** Debounced on-body state; true until the off-body sensor confirms otherwise. */
    val wristOn: Boolean = true,
)

object CollectionState {
    @Volatile
    var snapshot: CaptureSnapshot = CaptureSnapshot(
        active = false,
        sessionId = null,
        profile = "imu_50hz",
        startedElapsedMs = 0L,
        elapsedMs = 0L,
        streams = emptyList(),
        lastSampleUtcMs = null,
        batteryPct = -1,
        batteryTempTenthsC = -1,
        freeMb = -1L,
        pendingChunks = 0,
        uploadState = "idle",
        lastError = null,
        activePrompt = null,
        pendingPromptCommandId = null,
        pendingPromptOptions = emptyList(),
        markerCount = 0,
        lastHrBpm = null,
    )
        private set

    private val listeners = CopyOnWriteArraySet<(CaptureSnapshot) -> Unit>()
    private val updateLock = Any()

    fun update(transform: (CaptureSnapshot) -> CaptureSnapshot) {
        // Atomic read-modify-write: update() is called from the sensor/writer,
        // uploader, main and worker threads; a plain read+assign loses updates
        // (e.g. a published snapshot wiping a concurrent upload error).
        val next = synchronized(updateLock) {
            transform(snapshot).also { snapshot = it }
        }
        for (listener in listeners) {
            listener(next)
        }
    }

    fun addListener(listener: (CaptureSnapshot) -> Unit) {
        listeners.add(listener)
        listener(snapshot)
    }

    fun removeListener(listener: (CaptureSnapshot) -> Unit) {
        listeners.remove(listener)
    }
}

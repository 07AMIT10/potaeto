package com.potaeto.wear.transport

import android.content.Context
import com.potaeto.wear.core.AtomicJson
import org.json.JSONObject
import java.io.File

data class QueuedAudioClip(
    val clipId: String,
    val chainId: String,
    val partIndex: Int,
    val isFinal: Boolean,
    val sessionId: String?,
    val createdUtcMs: Long,
    val clockSource: String,
    val durationMs: Long,
    val sampleRate: Int,
    val sha256: String,
    val bytes: Long,
    val attempts: Int = 0,
    val lastError: String? = null,
    val uploaded: Boolean = false,
    val wavFile: File,
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("clip_id", clipId)
        put("chain_id", chainId)
        put("part_index", partIndex)
        put("is_final", isFinal)
        put("session_id", sessionId ?: JSONObject.NULL)
        put("created_utc_ms", createdUtcMs)
        put("clock_source", clockSource)
        put("duration_ms", durationMs)
        put("sample_rate", sampleRate)
        put("sha256", sha256)
        put("bytes", bytes)
        put("attempts", attempts)
        put("last_error", lastError ?: JSONObject.NULL)
        put("uploaded", uploaded)
    }

    companion object {
        fun fromJson(json: JSONObject, wavFile: File): QueuedAudioClip {
            val clipId = json.getString("clip_id")
            val rawSession = if (json.isNull("session_id")) null else json.optString("session_id", "").trim()
            val rawError = if (json.isNull("last_error")) null else json.optString("last_error", "").trim()
            return QueuedAudioClip(
                clipId = clipId,
                chainId = json.optString("chain_id", clipId).ifBlank { clipId },
                partIndex = json.optInt("part_index", 0),
                isFinal = json.optBoolean("is_final", true),
                sessionId = rawSession?.ifBlank { null },
                createdUtcMs = json.optLong("created_utc_ms", 0L),
                clockSource = json.optString("clock_source", "untrusted").ifBlank { "untrusted" },
                durationMs = json.optLong("duration_ms", 0L),
                sampleRate = json.optInt("sample_rate", 16_000),
                sha256 = json.optString("sha256", ""),
                bytes = json.optLong("bytes", wavFile.length()),
                attempts = json.optInt("attempts", 0),
                lastError = rawError?.ifBlank { null },
                uploaded = json.optBoolean("uploaded", false),
                wavFile = wavFile,
            )
        }
    }
}

/**
 * Offline-first durable queue for recorded voice-note segments stored under
 * `files/audio/` with atomic `$clipId.meta.json` sidecars next to `$clipId.wav`.
 *
 * Designed for rare Wi-Fi connectivity: enforces a 30 MB cap without ever
 * deleting un-uploaded clips, cleans stale orphan `.tmp`, unpaired `.wav` and
 * unpaired `.meta.json` files (> 5 min), and deletes a clip only after server
 * confirmation (`200`/`201`; a `409` conflict keeps the clip queued).
 */
class AudioQueue(
    private val audioDir: File,
    private val maxBytes: Long = DEFAULT_MAX_BYTES,
) {
    constructor(context: Context) : this(File(context.filesDir, "audio"))

    private val lock = Any()

    fun directory(): File = audioDir

    fun wavFileFor(clipId: String): File = File(audioDir, "$clipId.wav")

    fun metaFileFor(clipId: String): File = File(audioDir, "$clipId.meta.json")

    fun totalUsedBytes(): Long = synchronized(lock) {
        if (!audioDir.exists()) return 0L
        audioDir.listFiles()
            ?.filter { it.isFile && !it.name.endsWith(TMP_SUFFIX) }
            ?.sumOf { it.length() }
            ?: 0L
    }

    fun canAccept(additionalBytes: Long = 0L): Boolean = synchronized(lock) {
        totalUsedBytes() + additionalBytes.coerceAtLeast(0L) <= maxBytes
    }

    /**
     * Removes abandoned files older than [orphanAgeMs] (e.g. from a crash or
     * battery pull during recording):
     * - `.tmp` recording fragments
     * - `.wav` files without a matching `.meta.json` sidecar
     * - `.meta.json` sidecars without a matching `.wav` file
     *
     * Fresh (< age) files are left untouched so an in-progress recording or
     * an in-flight enqueue is never disturbed.
     */
    fun cleanOrphans(
        nowMs: Long = System.currentTimeMillis(),
        orphanAgeMs: Long = ORPHAN_TMP_AGE_MS,
    ): Int = synchronized(lock) {
        if (!audioDir.exists()) return 0
        val files = audioDir.listFiles() ?: return 0
        val names = files.filter { it.isFile }.mapTo(HashSet()) { it.name }
        fun isStale(f: File): Boolean {
            val mod = f.lastModified()
            return mod > 0L && (nowMs - mod) > orphanAgeMs
        }
        var removed = 0
        for (f in files) {
            if (!f.isFile) continue
            val name = f.name
            val shouldDelete = when {
                name.endsWith(TMP_SUFFIX) -> isStale(f)
                name.endsWith(WAV_SUFFIX) -> {
                    val clipId = name.removeSuffix(WAV_SUFFIX)
                    clipId.isNotEmpty() &&
                        !names.contains("$clipId$META_SUFFIX") &&
                        isStale(f)
                }
                name.endsWith(META_SUFFIX) -> {
                    val clipId = name.removeSuffix(META_SUFFIX)
                    clipId.isNotEmpty() &&
                        !names.contains("$clipId$WAV_SUFFIX") &&
                        isStale(f)
                }
                else -> false
            }
            if (shouldDelete && f.delete()) {
                removed += 1
            }
        }
        return removed
    }

    /** Backward-compatible name for [cleanOrphans]. */
    fun cleanOrphanTmps(
        nowMs: Long = System.currentTimeMillis(),
        orphanAgeMs: Long = ORPHAN_TMP_AGE_MS,
    ): Int = cleanOrphans(nowMs, orphanAgeMs)

    /**
     * Persists `$clipId.meta.json` atomically for [clip]. Returns `false` if the
     * storage cap [maxBytes] would be exceeded (never deletes un-uploaded clips).
     */
    fun enqueue(clip: QueuedAudioClip): Boolean = synchronized(lock) {
        if (!audioDir.exists()) audioDir.mkdirs()
        if (!clip.wavFile.exists()) return false
        val wavName = "${clip.clipId}.wav"
        val metaName = "${clip.clipId}$META_SUFFIX"
        val existingOtherBytes = audioDir.listFiles()
            ?.filter {
                it.isFile &&
                    !it.name.endsWith(TMP_SUFFIX) &&
                    it.name != wavName &&
                    it.name != metaName
            }
            ?.sumOf { it.length() }
            ?: 0L
        val clipSize = clip.bytes.coerceAtLeast(clip.wavFile.length())
        if (existingOtherBytes + clipSize > maxBytes) {
            return false
        }
        val normalized = clip.copy(bytes = clipSize)
        AtomicJson.write(metaFileFor(clip.clipId), normalized.toJson())
        return true
    }

    fun get(clipId: String): QueuedAudioClip? = synchronized(lock) {
        val metaFile = metaFileFor(clipId)
        val wavFile = wavFileFor(clipId)
        if (!metaFile.exists() || !wavFile.exists()) return null
        return runCatching { QueuedAudioClip.fromJson(AtomicJson.readObject(metaFile), wavFile) }.getOrNull()
    }

    fun listPending(): List<QueuedAudioClip> = synchronized(lock) {
        if (!audioDir.exists()) return emptyList()
        val files = audioDir.listFiles() ?: return emptyList()
        val items = ArrayList<QueuedAudioClip>()
        for (f in files) {
            if (!f.isFile || !f.name.endsWith(META_SUFFIX)) continue
            val clipId = f.name.removeSuffix(META_SUFFIX)
            val wavFile = wavFileFor(clipId)
            if (!wavFile.exists()) continue
            val parsed = runCatching {
                QueuedAudioClip.fromJson(AtomicJson.readObject(f), wavFile)
            }.getOrNull() ?: continue
            if (!parsed.uploaded) {
                items.add(parsed)
            }
        }
        items.sortWith(
            compareBy<QueuedAudioClip> { it.createdUtcMs }
                .thenBy { it.chainId }
                .thenBy { it.partIndex }
                .thenBy { it.clipId },
        )
        return items
    }

    fun pendingCount(): Int = listPending().size

    fun markUploaded(clipId: String): Boolean = synchronized(lock) {
        val wavDeleted = wavFileFor(clipId).let { !it.exists() || it.delete() }
        val metaDeleted = metaFileFor(clipId).let { !it.exists() || it.delete() }
        wavDeleted && metaDeleted
    }

    fun recordFailure(clipId: String, error: String): QueuedAudioClip? = synchronized(lock) {
        val current = get(clipId) ?: return null
        val updated = current.copy(
            attempts = current.attempts + 1,
            lastError = error.take(200),
        )
        AtomicJson.write(metaFileFor(clipId), updated.toJson())
        return updated
    }

    fun clearSessionId(clipId: String): QueuedAudioClip? = synchronized(lock) {
        val current = get(clipId) ?: return null
        val updated = current.copy(sessionId = null)
        AtomicJson.write(metaFileFor(clipId), updated.toJson())
        return updated
    }

    fun deleteClip(clipId: String): Boolean = synchronized(lock) {
        val wavDeleted = wavFileFor(clipId).let { !it.exists() || it.delete() }
        val metaDeleted = metaFileFor(clipId).let { !it.exists() || it.delete() }
        wavDeleted && metaDeleted
    }

    fun deleteChain(chainId: String): Int = synchronized(lock) {
        var deleted = 0
        for (clip in listPending()) {
            if (clip.chainId == chainId && deleteClip(clip.clipId)) {
                deleted += 1
            }
        }
        return deleted
    }

    companion object {
        const val DEFAULT_MAX_BYTES = 30L * 1024L * 1024L
        const val ORPHAN_TMP_AGE_MS = 5L * 60_000L
        private const val META_SUFFIX = ".meta.json"
        private const val TMP_SUFFIX = ".tmp"
        private const val WAV_SUFFIX = ".wav"
    }
}

package com.potaeto.wear.storage

import android.content.Context
import android.os.StatFs
import com.potaeto.wear.core.AtomicJson
import com.potaeto.wear.core.ChunkMeta
import com.potaeto.wear.core.ChunkWriter
import com.potaeto.wear.core.SessionManifest
import java.io.File
import java.time.Instant
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicLong

data class PendingSession(
    val dir: File,
    val manifest: SessionManifest,
    val pendingChunks: List<Pair<ChunkMeta, File>>,
)

/**
 * Durable local storage for session manifests and compressed chunks under `filesDir/sessions/`.
 */
class SessionStore(private val context: Context) {

    companion object {
        const val MIN_FREE_STORAGE_MB = 50L

        /**
         * Process-wide id of the session whose [ChunkWriter]s currently hold open handles.
         *
         * [com.potaeto.wear.acquisition.Collector] publishes this *before* the manifest is
         * saved, so recovery/pruning can never mistake a just-started session for a stale one
         * even when [com.potaeto.wear.acquisition.CollectionState] has not been updated yet.
         */
        @Volatile
        var activeSessionId: String? = null
            private set

        fun markSessionActive(sessionId: String?) {
            activeSessionId = sessionId
        }

        fun protectedSessionId(requestedLiveId: String? = null): String? =
            requestedLiveId ?: activeSessionId

        fun isSessionProtected(sessionId: String, requestedLiveId: String? = null): Boolean =
            sessionId == protectedSessionId(requestedLiveId)

        /**
         * Pending-chunk count cache. [pendingChunkCount] runs on the writer thread at every
         * state tick (30 s in eco) and on every upload; rescanning and re-parsing every
         * session there is pure battery burn. The count only changes when chunks are
         * finalized, uploaded or deleted, so those paths bump a revision instead.
         */
        private val pendingRevision = AtomicLong(0L)

        @Volatile
        private var pendingCountCache: Pair<Long, Int>? = null

        private data class CachedChunkMeta(val lastModified: Long, val length: Long, val meta: ChunkMeta?)

        /**
         * Parsed `.meta.json` sidecars keyed by path. A directory scan is cheap; JSON
         * parsing of every meta on every tick is not. Entries are revalidated against
         * file mtime+length (and dropped on upload/prune), so they can never go stale.
         */
        private val chunkMetaCache = ConcurrentHashMap<String, CachedChunkMeta>()

        /** Invalidate the cached [pendingChunkCount] after chunk files changed. */
        fun invalidatePendingCount() {
            pendingRevision.incrementAndGet()
        }

        /**
         * Upload order for pending sessions: oldest capture first, so a backlog drains
         * in the order it was recorded instead of random session-id order.
         */
        fun oldestFirst(sessions: List<PendingSession>): List<PendingSession> =
            sessions.sortedWith(compareBy({ it.manifest.anchorUtcMs }, { it.manifest.sessionId }))

        /**
         * Pure decision used by [listPendingSessions] (exposed for JVM tests):
         * a session needs syncing while it has sealed chunks, and terminal sessions also
         * need one last sync until the server confirms completion. The live session is
         * never completed by the uploader, only its sealed chunks are uploaded.
         */
        fun needsUpload(
            sessionId: String,
            manifestStatus: String,
            completedOnServer: Boolean,
            pendingChunks: Int,
            requestedLiveId: String? = null,
        ): Boolean {
            if (pendingChunks > 0) return true
            if (sessionId == protectedSessionId(requestedLiveId) || manifestStatus == "recording") return false
            return !completedOnServer
        }

        /**
         * Pure decision used by [pruneUploadedSession] (exposed for JVM tests): never delete
         * a session directory while a writer still has files open in it.
         */
        fun shouldPrune(
            sessionId: String,
            completedOnServer: Boolean,
            remainingChunks: Int,
            requestedLiveId: String? = null,
        ): Boolean =
            completedOnServer && remainingChunks == 0 && !isSessionProtected(sessionId, requestedLiveId)
    }

    private val sessionsRoot = File(context.filesDir, "sessions").apply { mkdirs() }

    fun availableStorageMb(): Long {
        val stat = StatFs(context.filesDir.absolutePath)
        return stat.availableBytes / (1024L * 1024L)
    }

    fun hasSufficientStorage(minFreeMb: Long = MIN_FREE_STORAGE_MB): Boolean =
        availableStorageMb() >= minFreeMb

    fun sessionDir(sessionId: String): File = File(sessionsRoot, sessionId).apply { mkdirs() }

    fun chunksDir(sessionId: String): File = File(sessionDir(sessionId), "chunks").apply { mkdirs() }

    fun manifestFile(sessionId: String): File = File(sessionDir(sessionId), "manifest.json")

    fun saveManifest(manifest: SessionManifest) {
        AtomicJson.write(manifestFile(manifest.sessionId), manifest.toJson())
        invalidatePendingCount()
    }

    fun loadManifest(sessionId: String): SessionManifest? {
        val file = manifestFile(sessionId)
        if (!file.exists()) return null
        return runCatching { SessionManifest.fromJson(AtomicJson.readObject(file)) }.getOrNull()
    }

    /**
     * Crash/reboot recovery: any session left in `recording` when no service is live
     * is sealed as `abandoned` using the latest closed chunk timestamp (or start time)
     * and any dangling `.tmp` chunk files are cleaned up.
     *
     * [requestedLiveId] is a caller hint (e.g. a worker's view); the process-wide
     * [activeSessionId] always wins so a live writer's session is never touched.
     */
    fun recoverStaleSessions(requestedLiveId: String? = null): Int {
        var recovered = 0
        var changed = false
        val dirs = sessionsRoot.listFiles() ?: return 0
        for (dir in dirs) {
            if (!dir.isDirectory) continue
            if (isSessionProtected(dir.name, requestedLiveId)) continue
            val manifest = loadManifest(dir.name) ?: continue
            val chunksDir = File(dir, "chunks")
            val tmpFiles = chunksDir.listFiles()?.filter { it.name.endsWith(".tmp") }.orEmpty()
            for (tmpFile in tmpFiles) {
                runCatching { ChunkWriter.salvageTmpFile(chunksDir, dir.name, tmpFile) }
                tmpFile.delete()
            }
            if (tmpFiles.isNotEmpty()) changed = true

            if (manifest.status == "recording") {
                val metas = loadChunkMetas(dir.name)
                val lastUtc = metas.mapNotNull { it.lastUtcMs }.maxOrNull()
                val endedIso = if (lastUtc != null) Instant.ofEpochMilli(lastUtc).toString() else manifest.startedAtIso
                val notes = manifest.notes + "abandoned_after_unexpected_exit"
                saveManifest(
                    manifest.copy(
                        status = "abandoned",
                        endedAtIso = endedIso,
                        notes = notes,
                    )
                )
                recovered += 1
                changed = true
            }
        }
        if (changed) invalidatePendingCount()
        return recovered
    }

    fun loadChunkMetas(sessionId: String): List<ChunkMeta> {
        val chunksDir = File(sessionDir(sessionId), "chunks")
        if (!chunksDir.exists()) return emptyList()
        val files = chunksDir.listFiles()?.filter { it.name.endsWith(".meta.json") } ?: return emptyList()
        // Drop entries whose files were uploaded/pruned away so the cache stays bounded.
        val prefix = chunksDir.absolutePath + File.separator
        val present = files.mapTo(HashSet()) { it.absolutePath }
        val cachedKeys = chunkMetaCache.keys.iterator()
        while (cachedKeys.hasNext()) {
            val key = cachedKeys.next()
            if (key.startsWith(prefix) && key !in present) chunkMetaCache.remove(key)
        }
        return files
            .mapNotNull { file ->
                val lastModified = file.lastModified()
                val length = file.length()
                val cached = chunkMetaCache[file.absolutePath]
                if (cached != null && cached.lastModified == lastModified && cached.length == length) {
                    cached.meta
                } else {
                    runCatching { ChunkMeta.fromJson(AtomicJson.readObject(file)) }.getOrNull()
                        .also { chunkMetaCache[file.absolutePath] = CachedChunkMeta(lastModified, length, it) }
                }
            }
            .sortedWith(compareBy<ChunkMeta> { it.stream }.thenBy { it.sequence })
    }

    fun markChunkUploaded(meta: ChunkMeta) {
        val chunksDir = chunksDir(meta.sessionId)
        val gzFile = File(chunksDir, meta.gzFileName)
        val metaFile = File(chunksDir, "${meta.gzFileName}.meta.json")
        val updated = meta.copy(uploaded = true)
        AtomicJson.write(metaFile, updated.toJson())
        chunkMetaCache.remove(metaFile.absolutePath)
        if (gzFile.exists()) {
            gzFile.delete()
        }
        invalidatePendingCount()
    }

    fun listPendingSessions(requestedLiveId: String? = null): List<PendingSession> {
        val dirs = sessionsRoot.listFiles() ?: return emptyList()
        val out = mutableListOf<PendingSession>()
        for (dir in dirs.sortedBy { it.name }) {
            if (!dir.isDirectory) continue
            val manifest = loadManifest(dir.name) ?: continue
            val chunksDir = File(dir, "chunks")
            val pendingChunks = loadChunkMetas(dir.name)
                .filter { !it.uploaded }
                .mapNotNull { meta ->
                    val gzFile = File(chunksDir, meta.gzFileName)
                    if (gzFile.exists()) meta to gzFile else null
                }
            if (needsUpload(dir.name, manifest.status, manifest.completedOnServer, pendingChunks.size, requestedLiveId)) {
                out += PendingSession(dir = dir, manifest = manifest, pendingChunks = pendingChunks)
            }
        }
        return oldestFirst(out)
    }

    fun pendingChunkCount(requestedLiveId: String? = null): Int {
        // requestedLiveId never changes the sum: a session with pending chunks needs
        // upload whether or not it is the live one, so a single cache entry suffices.
        val revision = pendingRevision.get()
        pendingCountCache?.let { (cachedRevision, cachedCount) ->
            if (cachedRevision == revision) return cachedCount
        }
        val count = listPendingSessions(requestedLiveId).sumOf { it.pendingChunks.size }
        pendingCountCache = revision to count
        return count
    }

    fun pruneUploadedSession(sessionId: String) {
        val manifest = loadManifest(sessionId) ?: return
        val remaining = loadChunkMetas(sessionId).count { !it.uploaded }
        if (shouldPrune(sessionId, manifest.completedOnServer, remaining)) {
            sessionDir(sessionId).deleteRecursively()
            chunkMetaCache.clear()
            invalidatePendingCount()
        }
    }
}

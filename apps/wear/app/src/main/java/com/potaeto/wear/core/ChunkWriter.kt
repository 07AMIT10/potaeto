package com.potaeto.wear.core

import org.json.JSONObject
import java.io.BufferedOutputStream
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.OutputStream
import java.nio.charset.StandardCharsets
import java.security.MessageDigest
import java.util.UUID
import java.util.zip.GZIPInputStream
import java.util.zip.GZIPOutputStream

data class ChunkMeta(
    val sessionId: String,
    val chunkId: String,
    val stream: String,
    val sequence: Int,
    val sampleCount: Int,
    val compressedBytes: Long,
    val uncompressedBytes: Long,
    val sha256: String,
    val firstElapsedNs: Long?,
    val lastElapsedNs: Long?,
    val firstUtcMs: Long?,
    val lastUtcMs: Long?,
    val gzFileName: String,
    val uploaded: Boolean = false,
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("session_id", sessionId)
        put("chunk_id", chunkId)
        put("stream", stream)
        put("sequence", sequence)
        put("sample_count", sampleCount)
        put("compressed_bytes", compressedBytes)
        put("uncompressed_bytes", uncompressedBytes)
        put("sha256", sha256)
        if (firstElapsedNs != null) put("first_elapsed_ns", firstElapsedNs)
        if (lastElapsedNs != null) put("last_elapsed_ns", lastElapsedNs)
        if (firstUtcMs != null) put("first_utc_ms", firstUtcMs)
        if (lastUtcMs != null) put("last_utc_ms", lastUtcMs)
        put("gz_file_name", gzFileName)
        put("uploaded", uploaded)
    }

    companion object {
        fun fromJson(obj: JSONObject): ChunkMeta = ChunkMeta(
            sessionId = obj.getString("session_id"),
            chunkId = obj.getString("chunk_id"),
            stream = obj.getString("stream"),
            sequence = obj.getInt("sequence"),
            sampleCount = obj.getInt("sample_count"),
            compressedBytes = obj.getLong("compressed_bytes"),
            uncompressedBytes = obj.getLong("uncompressed_bytes"),
            sha256 = obj.getString("sha256"),
            firstElapsedNs = if (obj.has("first_elapsed_ns")) obj.getLong("first_elapsed_ns") else null,
            lastElapsedNs = if (obj.has("last_elapsed_ns")) obj.getLong("last_elapsed_ns") else null,
            firstUtcMs = if (obj.has("first_utc_ms")) obj.getLong("first_utc_ms") else null,
            lastUtcMs = if (obj.has("last_utc_ms")) obj.getLong("last_utc_ms") else null,
            gzFileName = obj.getString("gz_file_name"),
            uploaded = obj.optBoolean("uploaded", false),
        )
    }
}

/**
 * Per-stream gzip NDJSON chunk writer with bounded rotation and atomic sidecars.
 */
class ChunkWriter(
    private val chunksDir: File,
    private val sessionId: String,
    private val stream: String,
    private val maxUncompressedBytes: Long = DEFAULT_MAX_UNCOMPRESSED_BYTES,
    private val maxDurationNs: Long = DEFAULT_MAX_DURATION_NS,
    startChunkSequence: Int = 0,
    startSampleSequence: Long = 0L,
) {
    companion object {
        const val DEFAULT_MAX_UNCOMPRESSED_BYTES = 512L * 1024L
        const val DEFAULT_MAX_DURATION_NS = 10_000_000_000L

        fun sha256File(file: File): String {
            val digest = MessageDigest.getInstance("SHA-256")
            val buffer = ByteArray(16 * 1024)
            FileInputStream(file).use { input ->
                while (true) {
                    val read = input.read(buffer)
                    if (read <= 0) break
                    digest.update(buffer, 0, read)
                }
            }
            return digest.digest().joinToString("") { "%02x".format(it) }
        }

        /**
         * Recover any complete NDJSON lines flushed into an unclosed `.tmp` gzip file
         * after an abrupt crash/reboot and package them into a finalized `.ndjson.gz` + sidecar.
         */
        fun salvageTmpFile(chunksDir: File, sessionId: String, tmpFile: File): ChunkMeta? {
            if (!tmpFile.name.endsWith(".ndjson.gz.tmp") || !tmpFile.name.startsWith(".")) return null
            val stem = tmpFile.name.removePrefix(".").removeSuffix(".ndjson.gz.tmp")
            val lastDash = stem.lastIndexOf('-')
            if (lastDash <= 0) return null
            val beforeId = stem.substring(0, lastDash)
            val chunkId = stem.substring(lastDash + 1)
            val seqDash = beforeId.lastIndexOf('-')
            if (seqDash <= 0) return null
            val stream = beforeId.substring(0, seqDash)
            val seq = beforeId.substring(seqDash + 1).toIntOrNull() ?: return null

            val recoveredRaw = ByteArrayOutputStream()
            runCatching {
                GZIPInputStream(FileInputStream(tmpFile)).use { gzin ->
                    val buf = ByteArray(4096)
                    while (true) {
                        val n = gzin.read(buf)
                        if (n <= 0) break
                        recoveredRaw.write(buf, 0, n)
                    }
                }
            }
            val text = recoveredRaw.toByteArray().toString(StandardCharsets.UTF_8)
            val validLines = mutableListOf<JSONObject>()
            for (rawLine in text.lineSequence()) {
                val trimmed = rawLine.trim()
                if (!trimmed.startsWith("{") || !trimmed.endsWith("}")) continue
                runCatching { JSONObject(trimmed) }.getOrNull()?.let { obj ->
                    if (obj.optInt("v") == 1 && obj.optString("s") == stream) {
                        validLines.add(obj)
                    }
                }
            }
            if (validLines.isEmpty()) return null

            val finalText = validLines.joinToString("\n", postfix = "\n") { it.toString() }
            val finalBytes = finalText.toByteArray(StandardCharsets.UTF_8)
            val gzName = "$stream-${seq.toString().padStart(5, '0')}-$chunkId.ndjson.gz"
            val finalFile = File(chunksDir, gzName)
            val stageFile = File(chunksDir, ".$gzName.recover")
            FileOutputStream(stageFile).use { fos ->
                GZIPOutputStream(BufferedOutputStream(fos, 8192)).use { gz ->
                    gz.write(finalBytes)
                }
            }
            FileOutputStream(stageFile, true).use { it.fd.sync() }
            if (!stageFile.renameTo(finalFile)) {
                stageFile.copyTo(finalFile, overwrite = true)
                stageFile.delete()
            }
            val meta = ChunkMeta(
                sessionId = sessionId,
                chunkId = chunkId,
                stream = stream,
                sequence = seq,
                sampleCount = validLines.size,
                compressedBytes = finalFile.length(),
                uncompressedBytes = finalBytes.size.toLong(),
                sha256 = sha256File(finalFile),
                firstElapsedNs = validLines.first().optLong("t"),
                lastElapsedNs = validLines.last().optLong("t"),
                firstUtcMs = validLines.first().optLong("u"),
                lastUtcMs = validLines.last().optLong("u"),
                gzFileName = gzName,
                uploaded = false,
            )
            AtomicJson.write(File(chunksDir, "$gzName.meta.json"), meta.toJson())
            return meta
        }
    }

    var chunkSequence: Int = startChunkSequence
        private set
    var sampleSequence: Long = startSampleSequence
        private set

    private var currentChunkId: String? = null
    private var currentTmpFile: File? = null
    private var currentFos: FileOutputStream? = null
    private var currentOut: OutputStream? = null
    private var currentSampleCount: Int = 0
    private var currentUncompressedBytes: Long = 0L
    private var firstNs: Long? = null
    private var lastNs: Long? = null
    private var firstUtc: Long? = null
    private var lastUtc: Long? = null

    val completedChunks = mutableListOf<ChunkMeta>()

    @Synchronized
    fun append(
        elapsedNs: Long,
        utcMs: Long,
        accuracy: Int,
        values: FloatArray,
    ): ChunkMeta? {
        if (currentOut == null) {
            openNextChunk()
        }
        val line = SampleCodec.encode(
            stream = stream,
            elapsedNs = elapsedNs,
            utcMs = utcMs,
            accuracy = accuracy,
            values = values,
            sequence = sampleSequence,
        )
        sampleSequence += 1L
        // Encode once: write the UTF-8 bytes straight to the gzip stream and count
        // them, instead of writing through a charset encoder and re-encoding to size.
        val lineWithNl = "$line\n".toByteArray(StandardCharsets.UTF_8)
        currentOut!!.write(lineWithNl)
        currentUncompressedBytes += lineWithNl.size
        currentSampleCount += 1
        if (firstNs == null) {
            firstNs = elapsedNs
            firstUtc = utcMs
        }
        lastNs = elapsedNs
        lastUtc = utcMs

        val spanNs = (lastNs ?: elapsedNs) - (firstNs ?: elapsedNs)
        if (currentUncompressedBytes >= maxUncompressedBytes || (maxDurationNs > 0L && spanNs >= maxDurationNs)) {
            return finalizeChunk()
        }
        return null
    }

    @Synchronized
    fun flushBuffer() {
        runCatching {
            currentOut?.flush()
            currentFos?.flush()
        }
    }

    /**
     * Seal the current in-progress chunk (if any samples are buffered) so store-and-forward
     * sync can upload all data up to this boundary while capture continues cleanly.
     */
    @Synchronized
    fun rotateNow(): ChunkMeta? {
        if (currentOut == null || currentSampleCount <= 0) return null
        return finalizeChunk()
    }

    @Synchronized
    fun close(): ChunkMeta? {
        return finalizeChunk()
    }

    private fun openNextChunk() {
        if (!chunksDir.exists()) chunksDir.mkdirs()
        val id = "chk_${UUID.randomUUID().toString().replace("-", "").take(16)}"
        val tmp = File(chunksDir, ".$stream-$chunkSequence-$id.ndjson.gz.tmp")
        val fos = FileOutputStream(tmp)
        val gz = GZIPOutputStream(BufferedOutputStream(fos, 8192), true)

        currentChunkId = id
        currentTmpFile = tmp
        currentFos = fos
        currentOut = gz
        currentSampleCount = 0
        currentUncompressedBytes = 0L
        firstNs = null
        lastNs = null
        firstUtc = null
        lastUtc = null
    }

    private fun finalizeChunk(): ChunkMeta? {
        val writer = currentOut ?: return null
        val tmp = currentTmpFile ?: return null
        val fos = currentFos
        val chunkId = currentChunkId ?: return null

        currentOut = null
        currentTmpFile = null
        currentFos = null
        currentChunkId = null

        try {
            writer.flush()
            writer.close()
        } finally {
            runCatching { fos?.close() }
        }

        if (currentSampleCount == 0) {
            tmp.delete()
            return null
        }

        // Fsync compressed payload before rename
        FileOutputStream(tmp, true).use { reopen -> reopen.fd.sync() }

        val gzName = "$stream-${chunkSequence.toString().padStart(5, '0')}-$chunkId.ndjson.gz"
        val finalFile = File(chunksDir, gzName)
        if (!tmp.renameTo(finalFile)) {
            tmp.copyTo(finalFile, overwrite = true)
            tmp.delete()
        }
        val sha = sha256File(finalFile)
        val meta = ChunkMeta(
            sessionId = sessionId,
            chunkId = chunkId,
            stream = stream,
            sequence = chunkSequence,
            sampleCount = currentSampleCount,
            compressedBytes = finalFile.length(),
            uncompressedBytes = currentUncompressedBytes,
            sha256 = sha,
            firstElapsedNs = firstNs,
            lastElapsedNs = lastNs,
            firstUtcMs = firstUtc,
            lastUtcMs = lastUtc,
            gzFileName = gzName,
            uploaded = false,
        )
        val metaFile = File(chunksDir, "$gzName.meta.json")
        AtomicJson.write(metaFile, meta.toJson())
        chunkSequence += 1
        completedChunks.add(meta)
        return meta
    }
}

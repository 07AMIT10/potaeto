package com.potaeto.wear.acquisition

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.PowerManager
import androidx.core.content.ContextCompat
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.RandomAccessFile
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.security.MessageDigest
import java.util.Collections
import java.util.UUID
import java.util.concurrent.Executors
import java.util.concurrent.Future
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.abs
import kotlin.math.sqrt

data class RecordedAudioClip(
    val clipId: String,
    val chainId: String,
    val partIndex: Int,
    val isFinal: Boolean,
    val file: File,
    val durationMs: Long,
    val sampleRate: Int,
    val sha256: String,
    val bytes: Long,
    val isTooShort: Boolean = false,
    val isSilent: Boolean = false,
    val maxAmplitude: Float = 0f,
)

/**
 * Streaming PCM16 WAV voice-note recorder (16 kHz mono, 120 s per segment)
 * with seamless Snapchat-style auto-rollover across chained segments.
 *
 * Never buffers whole recordings in RAM: streams directly to `$clipId.tmp`
 * and dispatches 44-byte RIFF header patching + SHA-256 + atomic rename onto
 * a dedicated writer executor so the `AudioRecord.read()` loop never stalls.
 */
class AudioClipRecorder(private val context: Context) {

    companion object {
        const val SAMPLE_RATE = 16_000
        const val CHANNELS = 1
        const val BITS_PER_SAMPLE = 16
        const val BYTES_PER_SECOND = SAMPLE_RATE * CHANNELS * BITS_PER_SAMPLE / 8
        const val WAV_HEADER_BYTES = 44
        const val MAX_SEGMENT_DURATION_MS = 120_000L
        const val MAX_DURATION_MS = MAX_SEGMENT_DURATION_MS
        const val MIN_VALID_DURATION_MS = 500L
        const val WAKE_LOCK_TIMEOUT_MS = 150_000L
        const val MAX_PART_INDEX = 100
        const val MAX_SEGMENT_DATA_BYTES =
            (MAX_SEGMENT_DURATION_MS * BYTES_PER_SECOND / 1000L).toInt()
        const val MAX_SEGMENT_WAV_BYTES = WAV_HEADER_BYTES + MAX_SEGMENT_DATA_BYTES
        const val MAX_PART_COUNT = MAX_PART_INDEX + 1

        /** Accurate sample-based duration (ms) for raw PCM16 bytes; never wall-clock based. */
        internal fun segmentDurationMs(
            dataBytes: Int,
            sampleRate: Int = SAMPLE_RATE,
            channels: Int = CHANNELS,
            bitsPerSample: Int = BITS_PER_SAMPLE,
        ): Long {
            val bytesPerSecond = sampleRate.toLong() * channels * bitsPerSample / 8L
            if (bytesPerSecond <= 0L || dataBytes <= 0) return 0L
            return (dataBytes.toLong() * 1000L) / bytesPerSecond
        }

        /** Clamped PCM16 byte budget for a segment duration (never above 120 s). */
        internal fun segmentDataBytesForDuration(
            durationMs: Long,
            sampleRate: Int = SAMPLE_RATE,
            channels: Int = CHANNELS,
            bitsPerSample: Int = BITS_PER_SAMPLE,
        ): Int {
            if (durationMs <= 0L) return 0
            val bytesPerSecond = sampleRate.toLong() * channels * bitsPerSample / 8L
            val effectiveMs = durationMs.coerceAtMost(MAX_SEGMENT_DURATION_MS)
            return ((effectiveMs * bytesPerSecond) / 1000L)
                .coerceIn(0L, Int.MAX_VALUE.toLong())
                .toInt()
        }

        internal fun canStartPart(partIndex: Int): Boolean = partIndex in 0..MAX_PART_INDEX

        internal fun wavHeader(
            dataBytes: Int,
            sampleRate: Int,
            channels: Int,
            bitsPerSample: Int,
        ): ByteArray {
            val byteRate = sampleRate * channels * bitsPerSample / 8
            val blockAlign = (channels * bitsPerSample / 8).toShort()
            return ByteBuffer.allocate(WAV_HEADER_BYTES).order(ByteOrder.LITTLE_ENDIAN).apply {
                put("RIFF".toByteArray(Charsets.US_ASCII))
                putInt(36 + dataBytes)
                put("WAVE".toByteArray(Charsets.US_ASCII))
                put("fmt ".toByteArray(Charsets.US_ASCII))
                putInt(16)
                putShort(1)
                putShort(channels.toShort())
                putInt(sampleRate)
                putInt(byteRate)
                putShort(blockAlign)
                putShort(bitsPerSample.toShort())
                put("data".toByteArray(Charsets.US_ASCII))
                putInt(dataBytes)
            }.array()
        }

        /**
         * Computes normalized RMS (`0f..1f`) and peak absolute sample (`0..32768`)
         * for little-endian PCM16 samples.
         */
        internal fun computeRmsNormalized(pcmBytes: ByteArray, length: Int): Pair<Float, Int> {
            val evenLen = (length.coerceAtMost(pcmBytes.size)) and 0x7FFFFFFE
            if (evenLen < 2) return 0f to 0
            val sampleCount = evenLen / 2
            var sumSq = 0.0
            var peak = 0
            var i = 0
            while (i < evenLen) {
                val lo = pcmBytes[i].toInt() and 0xFF
                val hi = pcmBytes[i + 1].toInt()
                val sample = (hi shl 8) or lo
                val a = abs(sample)
                if (a > peak) peak = a
                val norm = sample / 32768.0
                sumSq += norm * norm
                i += 2
            }
            val rms = sqrt(sumSq / sampleCount).toFloat().coerceIn(0f, 1f)
            return rms to peak
        }

        /**
         * Patches the 44-byte RIFF header at offset 0 of [tmpFile], syncs to disk,
         * streams SHA-256 over the full WAV, and atomically renames to [outFile].
         */
        internal fun finalizeWavFile(
            tmpFile: File,
            outFile: File,
            dataBytes: Int,
            sampleRate: Int = SAMPLE_RATE,
            channels: Int = CHANNELS,
            bitsPerSample: Int = BITS_PER_SAMPLE,
        ): Pair<String, Long> {
            val header = wavHeader(dataBytes, sampleRate, channels, bitsPerSample)
            RandomAccessFile(tmpFile, "rw").use { raf ->
                raf.seek(0L)
                raf.write(header)
                raf.fd.sync()
            }
            val digest = MessageDigest.getInstance("SHA-256")
            val buf = ByteArray(16 * 1024)
            FileInputStream(tmpFile).use { fis ->
                while (true) {
                    val n = fis.read(buf)
                    if (n <= 0) break
                    digest.update(buf, 0, n)
                }
            }
            val sha = digest.digest().joinToString("") { "%02x".format(it) }
            if (outFile.exists()) outFile.delete()
            check(tmpFile.renameTo(outFile)) { "rename wav failed: ${tmpFile.name}" }
            return sha to outFile.length()
        }

        internal fun newId(prefix: String): String =
            "${prefix}_${UUID.randomUUID().toString().replace("-", "").take(18)}"

        /** True when an active segment should rotate to a fresh chained part. */
        internal fun shouldRolloverSegment(
            elapsedMs: Long,
            maxSegmentDurationMs: Long,
            stillRecording: Boolean,
            cancelled: Boolean,
        ): Boolean =
            stillRecording &&
                !cancelled &&
                maxSegmentDurationMs > 0L &&
                elapsedMs >= maxSegmentDurationMs

        /** Quality flags used to reject a single short/silent note without breaking chains. */
        data class ClipQuality(
            val tooShort: Boolean,
            val silent: Boolean,
            val reject: Boolean,
        )

        internal fun assessClipQuality(
            durationMs: Long,
            maxSample: Int,
            partIndex: Int,
            isFinal: Boolean,
        ): ClipQuality {
            val tooShort = durationMs < MIN_VALID_DURATION_MS
            val silent = maxSample <= 0
            // Intermediate parts of a rolled-over chain are intentionally >= 120 s and
            // must not be rejected; a short trailing part of a long chain stays valid.
            val reject = isFinal && partIndex == 0 && (tooShort || silent)
            return ClipQuality(tooShort = tooShort, silent = silent, reject = reject)
        }
    }

    /** Raised gracefully when the chained recording reaches the server's part_index cap. */
    class PartLimitReachedException(val partsWritten: Int) :
        Exception("Part limit reached ($partsWritten parts) — saved locally")

    private val recording = AtomicBoolean(false)
    private val cancelled = AtomicBoolean(false)
    private var worker: Thread? = null

    fun isRecording(): Boolean = recording.get()

    fun start(
        maxSegmentDurationMs: Long = MAX_SEGMENT_DURATION_MS,
        onLevel: ((Float) -> Unit)? = null,
        onSegmentReady: ((RecordedAudioClip) -> Unit)? = null,
        onFinished: (Result<List<RecordedAudioClip>>) -> Unit,
    ) {
        if (
            ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            onFinished(Result.failure(SecurityException("RECORD_AUDIO denied")))
            return
        }
        if (!recording.compareAndSet(false, true)) return
        cancelled.set(false)

        val audioDir = File(context.filesDir, "audio").apply { mkdirs() }
        val chainId = newId("wchain")
        val writerExecutor = Executors.newSingleThreadExecutor { r ->
            Thread(r, "potaeto-audio-writer").apply { isDaemon = true }
        }
        val createdFiles = Collections.synchronizedList(mutableListOf<File>())
        val finalizedClips = Collections.synchronizedList(mutableListOf<RecordedAudioClip>())
        val pendingFutures = mutableListOf<Future<*>>()

        val t = Thread({
            var recorder: AudioRecord? = null
            var wakeLock: PowerManager.WakeLock? = null
            var currentFos: FileOutputStream? = null
            var currentTmp: File? = null
            try {
                val pm = context.applicationContext.getSystemService(Context.POWER_SERVICE) as? PowerManager
                wakeLock = pm?.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "potaeto:audio_rec")?.apply {
                    setReferenceCounted(false)
                    acquire(WAKE_LOCK_TIMEOUT_MS)
                }

                val minBuf = AudioRecord.getMinBufferSize(
                    SAMPLE_RATE,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT,
                ).coerceAtLeast(4096)

                recorder = createAudioRecord(minBuf * 4)
                check(recorder.state == AudioRecord.STATE_INITIALIZED) { "AudioRecord init failed" }

                var partIndex = 0
                var clipId = newId("wclip")
                var tmpFile = File(audioDir, "$clipId.tmp")
                var outFile = File(audioDir, "$clipId.wav")
                createdFiles.add(tmpFile)
                createdFiles.add(outFile)

                var fos = FileOutputStream(tmpFile).apply { write(ByteArray(WAV_HEADER_BYTES)) }
                currentFos = fos
                currentTmp = tmpFile

                val effectiveMaxSegmentMs = if (maxSegmentDurationMs > 0L) {
                    maxSegmentDurationMs.coerceAtMost(MAX_SEGMENT_DURATION_MS)
                } else {
                    MAX_SEGMENT_DURATION_MS
                }
                val maxSegmentBytes = segmentDataBytesForDuration(effectiveMaxSegmentMs)
                    .coerceAtLeast(2)

                var segStartedMs = android.os.SystemClock.elapsedRealtime()
                var segDataBytes = 0
                var segMaxSample = 0
                var pendingRollover = false
                var partLimitReached = false
                val buf = ByteArray(minBuf)

                fun submitSegment(
                    segFos: FileOutputStream,
                    segTmp: File,
                    segOut: File,
                    segClipId: String,
                    segPartIndex: Int,
                    isFinal: Boolean,
                    dataBytes: Int,
                    maxSample: Int,
                ) {
                    // Always derive duration from written PCM samples and clamp to the
                    // backend's <= 120000 ms contract; wall clock can run ahead on a busy CPU.
                    val durationMs = segmentDurationMs(
                        dataBytes = dataBytes,
                        sampleRate = SAMPLE_RATE,
                        channels = CHANNELS,
                        bitsPerSample = BITS_PER_SAMPLE,
                    ).coerceIn(1L, MAX_SEGMENT_DURATION_MS)
                    val future = writerExecutor.submit {
                        runCatching { segFos.flush() }
                        runCatching { segFos.close() }
                        if (cancelled.get()) {
                            runCatching { segTmp.delete() }
                            return@submit
                        }
                        val (sha, totalBytes) = finalizeWavFile(
                            tmpFile = segTmp,
                            outFile = segOut,
                            dataBytes = dataBytes,
                            sampleRate = SAMPLE_RATE,
                            channels = CHANNELS,
                            bitsPerSample = BITS_PER_SAMPLE,
                        )
                        val quality = assessClipQuality(
                            durationMs = durationMs,
                            maxSample = maxSample,
                            partIndex = segPartIndex,
                            isFinal = isFinal,
                        )
                        val clip = RecordedAudioClip(
                            clipId = segClipId,
                            chainId = chainId,
                            partIndex = segPartIndex,
                            isFinal = isFinal,
                            file = segOut,
                            durationMs = durationMs,
                            sampleRate = SAMPLE_RATE,
                            sha256 = sha,
                            bytes = totalBytes,
                            isTooShort = quality.tooShort,
                            isSilent = quality.silent,
                            maxAmplitude = (maxSample / 32768f).coerceIn(0f, 1f),
                        )
                        finalizedClips.add(clip)
                        runCatching { if (!cancelled.get()) onSegmentReady?.invoke(clip) }
                    }
                    pendingFutures.add(future)
                }

                fun rotateToNextSegment() {
                    val closedFos = fos
                    val closedTmp = tmpFile
                    val closedOut = outFile
                    val closedClipId = clipId
                    val closedPart = partIndex
                    val closedBytes = segDataBytes
                    val closedPeak = segMaxSample

                    // Open next segment immediately so AudioRecord never drops samples.
                    partIndex += 1
                    clipId = newId("wclip")
                    tmpFile = File(audioDir, "$clipId.tmp")
                    outFile = File(audioDir, "$clipId.wav")
                    createdFiles.add(tmpFile)
                    createdFiles.add(outFile)
                    fos = FileOutputStream(tmpFile).apply { write(ByteArray(WAV_HEADER_BYTES)) }
                    currentFos = fos
                    currentTmp = tmpFile
                    segStartedMs = android.os.SystemClock.elapsedRealtime()
                    segDataBytes = 0
                    segMaxSample = 0
                    pendingRollover = false
                    wakeLock?.acquire(WAKE_LOCK_TIMEOUT_MS)

                    submitSegment(
                        segFos = closedFos,
                        segTmp = closedTmp,
                        segOut = closedOut,
                        segClipId = closedClipId,
                        segPartIndex = closedPart,
                        isFinal = false,
                        dataBytes = closedBytes,
                        maxSample = closedPeak,
                    )
                }

                recorder.startRecording()
                recordingLoop@ while (recording.get() && !cancelled.get()) {
                    val read = recorder.read(buf, 0, buf.size)
                    if (read > 0) {
                        val (rms, peak) = computeRmsNormalized(buf, read)
                        if (peak > segMaxSample) segMaxSample = peak
                        onLevel?.invoke(rms)

                        // Write in threshold-bounded slices so a single AudioRecord read
                        // can never push a segment past the 120 s byte budget. Rollover is
                        // deferred until the next non-empty PCM slice arrives so stopping
                        // right at the boundary never emits an empty 44-byte WAV.
                        var offset = 0
                        while (offset < read) {
                            if (pendingRollover) {
                                if (!recording.get() || cancelled.get()) break@recordingLoop
                                if (!canStartPart(partIndex + 1)) {
                                    partLimitReached = true
                                    break@recordingLoop
                                }
                                rotateToNextSegment()
                            }
                            val remaining = maxSegmentBytes - segDataBytes
                            if (remaining <= 0) {
                                pendingRollover = true
                                continue
                            }
                            val toWrite = minOf(read - offset, remaining)
                            fos.write(buf, offset, toWrite)
                            segDataBytes += toWrite
                            offset += toWrite
                            if (segDataBytes >= maxSegmentBytes) {
                                pendingRollover = true
                            }
                        }
                    } else if (read < 0) {
                        break
                    }

                    val segElapsed = android.os.SystemClock.elapsedRealtime() - segStartedMs
                    if (
                        !pendingRollover &&
                        segDataBytes > 0 &&
                        shouldRolloverSegment(
                            elapsedMs = segElapsed,
                            maxSegmentDurationMs = effectiveMaxSegmentMs,
                            stillRecording = recording.get(),
                            cancelled = cancelled.get(),
                        )
                    ) {
                        pendingRollover = true
                    }
                }

                runCatching { recorder.stop() }
                currentFos = null
                currentTmp = null

                if (segDataBytes > 0 || partIndex == 0) {
                    submitSegment(
                        segFos = fos,
                        segTmp = tmpFile,
                        segOut = outFile,
                        segClipId = clipId,
                        segPartIndex = partIndex,
                        isFinal = true,
                        dataBytes = segDataBytes,
                        maxSample = segMaxSample,
                    )
                } else {
                    runCatching { fos.close() }
                    runCatching { tmpFile.delete() }
                }

                for (f in pendingFutures) {
                    f.get()
                }

                if (cancelled.get()) {
                    for (f in createdFiles) runCatching { f.delete() }
                    onFinished(Result.failure(InterruptedException("discarded")))
                } else if (partLimitReached) {
                    val ordered = finalizedClips.sortedBy { it.partIndex }
                    onFinished(Result.failure(PartLimitReachedException(ordered.size)))
                } else {
                    val ordered = finalizedClips.sortedBy { it.partIndex }
                    onFinished(Result.success(ordered))
                }
            } catch (err: Exception) {
                runCatching { currentFos?.close() }
                runCatching { currentTmp?.delete() }
                for (f in createdFiles) runCatching { f.delete() }
                onFinished(Result.failure(err))
            } finally {
                recording.set(false)
                runCatching { recorder?.release() }
                writerExecutor.shutdown()
                if (wakeLock != null && wakeLock.isHeld) {
                    runCatching { wakeLock.release() }
                }
            }
        }, "potaeto-audio-rec")
        worker = t
        t.start()
    }

    private fun createAudioRecord(bufferBytes: Int): AudioRecord {
        val voiceRec = runCatching {
            AudioRecord(
                MediaRecorder.AudioSource.VOICE_RECOGNITION,
                SAMPLE_RATE,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                bufferBytes,
            )
        }.getOrNull()
        if (voiceRec != null && voiceRec.state == AudioRecord.STATE_INITIALIZED) {
            return voiceRec
        }
        runCatching { voiceRec?.release() }
        return AudioRecord(
            MediaRecorder.AudioSource.MIC,
            SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
            bufferBytes,
        )
    }

    fun stop() {
        recording.set(false)
    }

    fun cancel() {
        cancelled.set(true)
        recording.set(false)
    }
}

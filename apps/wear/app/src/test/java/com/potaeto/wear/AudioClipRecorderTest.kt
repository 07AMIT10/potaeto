package com.potaeto.wear

import com.potaeto.wear.acquisition.AudioClipRecorder
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.security.MessageDigest

class AudioClipRecorderTest {

    @Rule
    @JvmField
    val tmp = TemporaryFolder()

    private fun pcm16(vararg samples: Short): ByteArray =
        ByteBuffer.allocate(samples.size * 2).order(ByteOrder.LITTLE_ENDIAN).apply {
            for (sample in samples) putShort(sample)
        }.array()

    private fun sha256(bytes: ByteArray): String =
        MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it) }

    // --- pure RIFF/WAV header ---

    @Test
    fun `wav header has valid RIFF fmt data chunks and little endian fields`() {
        val dataBytes = 32_000
        val header = AudioClipRecorder.wavHeader(
            dataBytes = dataBytes,
            sampleRate = 16_000,
            channels = 1,
            bitsPerSample = 16,
        )
        assertEquals(44, header.size)
        assertArrayEquals("RIFF".toByteArray(Charsets.US_ASCII), header.copyOfRange(0, 4))
        assertArrayEquals("WAVE".toByteArray(Charsets.US_ASCII), header.copyOfRange(8, 12))
        assertArrayEquals("fmt ".toByteArray(Charsets.US_ASCII), header.copyOfRange(12, 16))
        assertArrayEquals("data".toByteArray(Charsets.US_ASCII), header.copyOfRange(36, 40))

        val buf = ByteBuffer.wrap(header).order(ByteOrder.LITTLE_ENDIAN)
        assertEquals(36 + dataBytes, buf.getInt(4))
        assertEquals(16, buf.getInt(16))
        assertEquals(1, buf.getShort(20).toInt())
        assertEquals(1, buf.getShort(22).toInt())
        assertEquals(16_000, buf.getInt(24))
        assertEquals(32_000, buf.getInt(28))
        assertEquals(2, buf.getShort(32).toInt())
        assertEquals(16, buf.getShort(34).toInt())
        assertEquals(dataBytes, buf.getInt(40))
    }

    @Test
    fun `wav header byte rate and block align scale with channels and bits`() {
        val header = AudioClipRecorder.wavHeader(
            dataBytes = 1_000,
            sampleRate = 44_100,
            channels = 2,
            bitsPerSample = 16,
        )
        val buf = ByteBuffer.wrap(header).order(ByteOrder.LITTLE_ENDIAN)
        assertEquals(2, buf.getShort(22).toInt())
        assertEquals(44_100, buf.getInt(24))
        assertEquals(176_400, buf.getInt(28))
        assertEquals(4, buf.getShort(32).toInt())
        assertEquals(1_036, buf.getInt(4))
    }

    // --- streaming finalize: header patch + sha256 + atomic rename ---

    @Test
    fun `finalize patches header syncs hashes full wav and renames tmp`() {
        val dir = tmp.newFolder("wav")
        val dataBytes = 320
        val pcmData = ByteArray(dataBytes) { (it % 127).toByte() }
        val tmpFile = File(dir, "wclip_finalize.tmp").apply {
            writeBytes(ByteArray(44)) // placeholder header written by streaming recorder
            appendBytes(pcmData)
        }
        val outFile = File(dir, "wclip_finalize.wav")
        assertEquals(44L + dataBytes, tmpFile.length())

        val (sha, bytes) = AudioClipRecorder.finalizeWavFile(
            tmpFile = tmpFile,
            outFile = outFile,
            dataBytes = dataBytes,
            sampleRate = 16_000,
            channels = 1,
            bitsPerSample = 16,
        )

        assertFalse(tmpFile.exists())
        assertTrue(outFile.exists())
        assertEquals(44L + dataBytes, outFile.length())
        assertEquals(outFile.length(), bytes)
        assertEquals(sha256(outFile.readBytes()), sha)
        assertEquals(64, sha.length)

        val fileBytes = outFile.readBytes()
        assertArrayEquals(
            AudioClipRecorder.wavHeader(dataBytes, 16_000, 1, 16),
            fileBytes.copyOfRange(0, 44),
        )
        assertArrayEquals(pcmData, fileBytes.copyOfRange(44, fileBytes.size))

        val buf = ByteBuffer.wrap(fileBytes).order(ByteOrder.LITTLE_ENDIAN)
        assertEquals(36 + dataBytes, buf.getInt(4))
        assertEquals(dataBytes, buf.getInt(40))
    }

    @Test
    fun `finalize replaces an existing destination atomically`() {
        val dir = tmp.newFolder("replace")
        val tmpFile = File(dir, "clip.tmp").apply {
            writeBytes(ByteArray(44))
            appendBytes(pcm16(1_000, -1_000))
        }
        val outFile = File(dir, "clip.wav").apply { writeText("stale") }
        val (sha, bytes) = AudioClipRecorder.finalizeWavFile(tmpFile, outFile, dataBytes = 4)
        assertEquals(48L, bytes)
        assertEquals(sha256(outFile.readBytes()), sha)
        assertFalse(tmpFile.exists())
    }

    // --- live RMS / silence guard ---

    @Test
    fun `rms computation reports silence half scale and full scale peaks`() {
        val (silentRms, silentPeak) = AudioClipRecorder.computeRmsNormalized(pcm16(0, 0, 0, 0), 8)
        assertEquals(0f, silentRms, 0.0001f)
        assertEquals(0, silentPeak)

        val half = pcm16(16_384, 16_384, 16_384, 16_384)
        val (halfRms, halfPeak) = AudioClipRecorder.computeRmsNormalized(half, half.size)
        assertEquals(0.5f, halfRms, 0.001f)
        assertEquals(16_384, halfPeak)

        val full = pcm16(Short.MIN_VALUE, 0, 0, 0)
        val (fullRms, fullPeak) = AudioClipRecorder.computeRmsNormalized(full, full.size)
        assertEquals(0.5f, fullRms, 0.001f) // sqrt((1^2 + 0 + 0 + 0)/4)
        assertEquals(32_768, fullPeak)
    }

    @Test
    fun `rms respects supplied read length and handles degenerate buffers`() {
        val backing = pcm16(16_384, 16_384, 16_384, 16_384)
        val (rms, peak) = AudioClipRecorder.computeRmsNormalized(backing, 4) // first 2 samples only
        assertEquals(0.5f, rms, 0.001f)
        assertEquals(16_384, peak)

        val (emptyRms, emptyPeak) = AudioClipRecorder.computeRmsNormalized(ByteArray(0), 0)
        assertEquals(0f, emptyRms, 0.0001f)
        assertEquals(0, emptyPeak)

        // Odd byte count drops trailing partial sample; out-of-range length is clamped.
        val odd = AudioClipRecorder.computeRmsNormalized(byteArrayOf(0, 0, 0), 3)
        assertEquals(0f, odd.first, 0.0001f)
        assertEquals(0, odd.second)
        val over = AudioClipRecorder.computeRmsNormalized(pcm16(16_384, 16_384), 999)
        assertEquals(0.5f, over.first, 0.001f)
        assertEquals(16_384, over.second)
    }

    // --- 120 s rollover + clip rejection policy ---

    @Test
    fun `segment duration is sample based and clamped to the backend limit`() {
        assertEquals(120_000L, AudioClipRecorder.MAX_SEGMENT_DURATION_MS)
        assertEquals(3_840_000, AudioClipRecorder.MAX_SEGMENT_DATA_BYTES)
        assertEquals(3_840_044, AudioClipRecorder.MAX_SEGMENT_WAV_BYTES)
        assertEquals(120_000L, AudioClipRecorder.segmentDurationMs(3_840_000))
        assertEquals(30_000L, AudioClipRecorder.segmentDurationMs(960_000))
        assertEquals(500L, AudioClipRecorder.segmentDurationMs(16_000))
        assertEquals(0L, AudioClipRecorder.segmentDurationMs(0))

        assertEquals(3_840_000, AudioClipRecorder.segmentDataBytesForDuration(120_000L))
        assertEquals(960_000, AudioClipRecorder.segmentDataBytesForDuration(30_000L))
        // Anything longer than 120 s clamps to exactly the 120 s byte budget.
        assertEquals(3_840_000, AudioClipRecorder.segmentDataBytesForDuration(999_999L))
        // Round trip stays within the server's <= 120000 ms contract.
        val bytes = AudioClipRecorder.segmentDataBytesForDuration(90_000L)
        assertTrue(AudioClipRecorder.segmentDurationMs(bytes) <= 120_000L)
        assertEquals(90_000L, AudioClipRecorder.segmentDurationMs(bytes))
    }

    @Test
    fun `part index cap guards the server limit gracefully`() {
        assertEquals(100, AudioClipRecorder.MAX_PART_INDEX)
        assertEquals(101, AudioClipRecorder.MAX_PART_COUNT)
        assertTrue(AudioClipRecorder.canStartPart(0))
        assertTrue(AudioClipRecorder.canStartPart(100))
        assertFalse(AudioClipRecorder.canStartPart(101))
        assertFalse(AudioClipRecorder.canStartPart(-1))
        val err = AudioClipRecorder.PartLimitReachedException(101)
        assertTrue(err.partsWritten == 101)
        assertTrue(err.message!!.contains("Part limit"))
    }

    @Test
    fun `segment rollover triggers exactly at 120 seconds only while recording`() {
        assertEquals(120_000L, AudioClipRecorder.MAX_SEGMENT_DURATION_MS)
        assertEquals(AudioClipRecorder.MAX_SEGMENT_DURATION_MS, AudioClipRecorder.MAX_DURATION_MS)

        assertFalse(
            AudioClipRecorder.shouldRolloverSegment(
                elapsedMs = 119_999L,
                maxSegmentDurationMs = AudioClipRecorder.MAX_SEGMENT_DURATION_MS,
                stillRecording = true,
                cancelled = false,
            ),
        )
        assertTrue(
            AudioClipRecorder.shouldRolloverSegment(
                elapsedMs = 120_000L,
                maxSegmentDurationMs = AudioClipRecorder.MAX_SEGMENT_DURATION_MS,
                stillRecording = true,
                cancelled = false,
            ),
        )
        assertTrue(
            AudioClipRecorder.shouldRolloverSegment(
                elapsedMs = 240_000L,
                maxSegmentDurationMs = AudioClipRecorder.MAX_SEGMENT_DURATION_MS,
                stillRecording = true,
                cancelled = false,
            ),
        )
        assertFalse(
            AudioClipRecorder.shouldRolloverSegment(
                elapsedMs = 120_000L,
                maxSegmentDurationMs = AudioClipRecorder.MAX_SEGMENT_DURATION_MS,
                stillRecording = false,
                cancelled = false,
            ),
        )
        assertFalse(
            AudioClipRecorder.shouldRolloverSegment(
                elapsedMs = 120_000L,
                maxSegmentDurationMs = AudioClipRecorder.MAX_SEGMENT_DURATION_MS,
                stillRecording = true,
                cancelled = true,
            ),
        )
    }

    @Test
    fun `short or silent single clip is rejected but chained rollover parts stay valid`() {
        assertEquals(500L, AudioClipRecorder.MIN_VALID_DURATION_MS)

        val shortClip = AudioClipRecorder.assessClipQuality(
            durationMs = 499L,
            maxSample = 1_000,
            partIndex = 0,
            isFinal = true,
        )
        assertTrue(shortClip.tooShort)
        assertFalse(shortClip.silent)
        assertTrue(shortClip.reject)

        val silentClip = AudioClipRecorder.assessClipQuality(
            durationMs = 1_000L,
            maxSample = 0,
            partIndex = 0,
            isFinal = true,
        )
        assertFalse(silentClip.tooShort)
        assertTrue(silentClip.silent)
        assertTrue(silentClip.reject)

        val validClip = AudioClipRecorder.assessClipQuality(
            durationMs = 500L,
            maxSample = 2_000,
            partIndex = 0,
            isFinal = true,
        )
        assertFalse(validClip.tooShort)
        assertFalse(validClip.silent)
        assertFalse(validClip.reject)

        // Intermediate rollover part: never rejected as a short single clip.
        val intermediate = AudioClipRecorder.assessClipQuality(
            durationMs = 120_000L,
            maxSample = 20_000,
            partIndex = 0,
            isFinal = false,
        )
        assertFalse(intermediate.reject)

        // Short trailing part of a long chain (partIndex > 0) stays valid.
        val trailing = AudioClipRecorder.assessClipQuality(
            durationMs = 120L,
            maxSample = 0,
            partIndex = 1,
            isFinal = true,
        )
        assertTrue(trailing.tooShort)
        assertTrue(trailing.silent)
        assertFalse(trailing.reject)
    }

    @Test
    fun `clip and chain ids are unique prefixed and ascii safe`() {
        val ids = (0 until 20).map { AudioClipRecorder.newId("wclip") }
        assertTrue(ids.all { it.startsWith("wclip_") })
        assertTrue(ids.all { Regex("[a-z0-9_]+").matches(it) })
        assertEquals(ids.size, ids.toSet().size)
        assertNotEquals(AudioClipRecorder.newId("wchain"), AudioClipRecorder.newId("wchain"))
    }
}

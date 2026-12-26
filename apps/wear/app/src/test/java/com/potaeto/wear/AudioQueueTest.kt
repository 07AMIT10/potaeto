package com.potaeto.wear

import com.potaeto.wear.transport.AudioQueue
import com.potaeto.wear.transport.QueuedAudioClip
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.security.MessageDigest

class AudioQueueTest {

    @Rule
    @JvmField
    val tmp = TemporaryFolder()

    private fun sha256(bytes: ByteArray): String =
        MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it) }

    private fun createWav(dir: File, clipId: String, size: Int = 128): File {
        val bytes = ByteArray(size) { (it % 251).toByte() }
        return File(dir, "$clipId.wav").apply {
            parentFile?.mkdirs()
            writeBytes(bytes)
        }
    }

    private fun sampleClip(
        clipId: String,
        wavFile: File,
        chainId: String = "wchain_test",
        partIndex: Int = 0,
        isFinal: Boolean = true,
        sessionId: String? = "ws_live",
        createdUtcMs: Long = 1_765_000_000_000L,
        durationMs: Long = 2_500L,
        bytes: Long = wavFile.length(),
    ): QueuedAudioClip = QueuedAudioClip(
        clipId = clipId,
        chainId = chainId,
        partIndex = partIndex,
        isFinal = isFinal,
        sessionId = sessionId,
        createdUtcMs = createdUtcMs,
        clockSource = "system",
        durationMs = durationMs,
        sampleRate = 16_000,
        sha256 = sha256(wavFile.readBytes()),
        bytes = bytes,
        wavFile = wavFile,
    )

    @Test
    fun `enqueue writes atomic meta sidecar with every required field`() {
        val dir = tmp.newFolder("audio")
        val queue = AudioQueue(dir)
        val wav = createWav(dir, "wclip_1", size = 256)
        val clip = sampleClip(
            clipId = "wclip_1",
            wavFile = wav,
            chainId = "wchain_abc",
            partIndex = 2,
            isFinal = false,
            sessionId = null,
            createdUtcMs = 1_765_000_123_456L,
            durationMs = 120_000L,
        )

        assertTrue(queue.enqueue(clip))
        val meta = queue.metaFileFor("wclip_1")
        assertTrue(meta.exists())

        // No stray atomic-write temp files remain next to the sidecar.
        assertTrue(dir.listFiles()!!.none { it.name.endsWith(".tmp") })

        val json = JSONObject(meta.readText())
        assertEquals("wclip_1", json.getString("clip_id"))
        assertEquals("wchain_abc", json.getString("chain_id"))
        assertEquals(2, json.getInt("part_index"))
        assertFalse(json.getBoolean("is_final"))
        assertTrue(json.isNull("session_id"))
        assertEquals(1_765_000_123_456L, json.getLong("created_utc_ms"))
        assertEquals("system", json.getString("clock_source"))
        assertEquals(120_000L, json.getLong("duration_ms"))
        assertEquals(16_000, json.getInt("sample_rate"))
        assertEquals(clip.sha256, json.getString("sha256"))
        assertEquals(256L, json.getLong("bytes"))
        assertEquals(0, json.getInt("attempts"))
        assertTrue(json.isNull("last_error"))
        assertFalse(json.getBoolean("uploaded"))

        val restored = queue.get("wclip_1")
        assertNotNull(restored)
        assertEquals("wclip_1", restored!!.clipId)
        assertEquals("wchain_abc", restored.chainId)
        assertEquals(2, restored.partIndex)
        assertFalse(restored.isFinal)
        assertNull(restored.sessionId)
        assertEquals(1_765_000_123_456L, restored.createdUtcMs)
        assertEquals("system", restored.clockSource)
        assertEquals(120_000L, restored.durationMs)
        assertEquals(16_000, restored.sampleRate)
        assertEquals(clip.sha256, restored.sha256)
        assertEquals(256L, restored.bytes)
        assertEquals(0, restored.attempts)
        assertNull(restored.lastError)
        assertFalse(restored.uploaded)
        assertEquals(wav.absolutePath, restored.wavFile.absolutePath)
    }

    @Test
    fun `storage cap rejects new clip without deleting un-uploaded clips`() {
        val dir = tmp.newFolder("cap")
        val queue = AudioQueue(dir, maxBytes = 1_000L)
        val firstWav = createWav(dir, "wclip_keep", size = 128)
        val first = sampleClip("wclip_keep", firstWav)
        assertTrue(queue.enqueue(first))
        val firstMeta = queue.metaFileFor("wclip_keep")
        assertTrue(firstMeta.exists())
        val usedAfterFirst = queue.totalUsedBytes()
        assertTrue(usedAfterFirst > 0L)

        // Keep the existing clip intact; a second clip that would exceed 30 MB-style cap is refused.
        val secondWav = createWav(dir, "wclip_reject", size = 1_000)
        val second = sampleClip("wclip_reject", secondWav)
        assertFalse(queue.enqueue(second))

        assertTrue("rejected clip wav is left for caller cleanup", secondWav.exists())
        assertFalse(queue.metaFileFor("wclip_reject").exists())
        assertTrue(firstWav.exists())
        assertTrue(firstMeta.exists())
        assertEquals(1, queue.pendingCount())
        assertEquals("wclip_keep", queue.listPending().single().clipId)
        assertFalse(queue.canAccept(additionalBytes = 1_000L))
    }

    @Test
    fun `mark uploaded deletes wav and meta only when called and is idempotent`() {
        val dir = tmp.newFolder("uploaded")
        val queue = AudioQueue(dir)
        val firstWav = createWav(dir, "wclip_a")
        val secondWav = createWav(dir, "wclip_b")
        assertTrue(queue.enqueue(sampleClip("wclip_a", firstWav)))
        assertTrue(queue.enqueue(sampleClip("wclip_b", secondWav)))

        assertTrue(queue.markUploaded("wclip_a"))
        assertFalse(firstWav.exists())
        assertFalse(queue.metaFileFor("wclip_a").exists())
        assertTrue(secondWav.exists())
        assertTrue(queue.metaFileFor("wclip_b").exists())
        assertEquals(1, queue.pendingCount())

        assertTrue(queue.markUploaded("wclip_a")) // idempotent duplicate confirmation
        assertTrue(queue.markUploaded("wclip_b"))
        assertEquals(0, queue.pendingCount())
        assertEquals(0L, queue.totalUsedBytes())
    }

    @Test
    fun `record failure increments attempts persists error and clear session retries null`() {
        val dir = tmp.newFolder("failure")
        val queue = AudioQueue(dir)
        val wav = createWav(dir, "wclip_fail")
        assertTrue(queue.enqueue(sampleClip("wclip_fail", wav, sessionId = "ws_deleted")))

        val failed1 = queue.recordFailure("wclip_fail", "HTTP 500")
        assertNotNull(failed1)
        assertEquals(1, failed1!!.attempts)
        assertEquals("HTTP 500", failed1.lastError)

        val longErr = "x".repeat(300)
        val failed2 = queue.recordFailure("wclip_fail", longErr)
        assertEquals(2, failed2!!.attempts)
        assertEquals(200, failed2.lastError!!.length)

        val cleared = queue.clearSessionId("wclip_fail")
        assertNotNull(cleared)
        assertNull(cleared!!.sessionId)
        assertEquals(2, cleared.attempts)

        // Persisted to disk, not just returned in memory.
        val reread = queue.get("wclip_fail")
        assertNotNull(reread)
        assertNull(reread!!.sessionId)
        assertEquals(2, reread.attempts)
        assertEquals(200, reread.lastError!!.length)

        assertNull(queue.recordFailure("missing", "HTTP 500"))
        assertNull(queue.clearSessionId("missing"))
    }

    @Test
    fun `list pending sorts deterministically and skips uploaded or missing clips`() {
        val dir = tmp.newFolder("list")
        val queue = AudioQueue(dir)
        val specs = listOf(
            Triple("wclip_a", 2_000L, "chB") to 0,
            Triple("wclip_c", 1_000L, "chA") to 0,
            Triple("wclip_d", 1_000L, "chA") to 0,
            Triple("wclip_b", 1_000L, "chA") to 1,
        )
        for ((triple, part) in specs) {
            val (id, created, chain) = triple
            val wav = createWav(dir, id)
            assertTrue(
                queue.enqueue(
                    sampleClip(
                        clipId = id,
                        wavFile = wav,
                        chainId = chain,
                        partIndex = part,
                        createdUtcMs = created,
                    ),
                ),
            )
        }

        assertEquals(
            listOf("wclip_c", "wclip_d", "wclip_b", "wclip_a"),
            queue.listPending().map { it.clipId },
        )

        // Uploaded flag persisted in meta excludes the clip from pending listing.
        val uploadedMeta = queue.metaFileFor("wclip_c")
        val uploadedJson = JSONObject(uploadedMeta.readText()).put("uploaded", true)
        uploadedMeta.writeText(uploadedJson.toString())
        // Missing wav excludes the clip even when its meta sidecar remains.
        File(dir, "wclip_d.wav").delete()
        // Malformed sidecar is skipped rather than crashing the queue.
        val malformedWav = createWav(dir, "wclip_bad")
        File(dir, "wclip_bad.meta.json").writeText("{not json")
        // Sidecar without wav is also skipped.
        File(dir, "wclip_orphan.meta.json").writeText(
            JSONObject().put("clip_id", "wclip_orphan").toString(),
        )

        assertEquals(
            listOf("wclip_b", "wclip_a"),
            queue.listPending().map { it.clipId },
        )
        assertEquals(2, queue.pendingCount())
        assertTrue(malformedWav.exists())
    }

    @Test
    fun `clean orphans removes stale tmp unpaired wav and unpaired meta but keeps fresh and paired files`() {
        val dir = tmp.newFolder("orphans")
        val queue = AudioQueue(dir, maxBytes = 30L * 1024L * 1024L)
        val now = 1_800_000_000_000L

        val oldTmp = File(dir, "wclip_old.tmp").apply { writeBytes(ByteArray(16)) }
        oldTmp.setLastModified(now - 6 * 60_000L)
        val freshTmp = File(dir, "wclip_fresh.tmp").apply { writeBytes(ByteArray(16)) }
        freshTmp.setLastModified(now - 60_000L)
        val sealedAtThreshold = File(dir, "wclip_edge.tmp").apply { writeBytes(ByteArray(16)) }
        sealedAtThreshold.setLastModified(now - 5 * 60_000L + 2_000L)

        // Stale paired clip: both files stay.
        val oldWav = File(dir, "wclip_old.wav").apply { writeBytes(ByteArray(64)) }
        oldWav.setLastModified(now - 60 * 60_000L)
        val oldMeta = File(dir, "wclip_old.meta.json").apply { writeText("{}") }
        oldMeta.setLastModified(now - 60 * 60_000L)

        // Stale unpaired files (crash between wav/meta creation): removed to free the cap.
        val orphanWav = File(dir, "orphan_only.wav").apply { writeBytes(ByteArray(64)) }
        orphanWav.setLastModified(now - 10 * 60_000L)
        val orphanMeta = File(dir, "meta_only.meta.json").apply { writeText("{}") }
        orphanMeta.setLastModified(now - 10 * 60_000L)

        // Fresh unpaired files could be an in-progress enqueue: kept.
        val freshOrphanWav = File(dir, "fresh_only.wav").apply { writeBytes(ByteArray(64)) }
        freshOrphanWav.setLastModified(now - 30_000L)
        val freshOrphanMeta = File(dir, "fresh_meta.meta.json").apply { writeText("{}") }
        freshOrphanMeta.setLastModified(now - 30_000L)

        assertEquals(3, queue.cleanOrphans(nowMs = now))
        assertFalse(oldTmp.exists())
        assertTrue(freshTmp.exists())
        assertTrue(sealedAtThreshold.exists())
        assertTrue(oldWav.exists())
        assertTrue(oldMeta.exists())
        assertFalse(orphanWav.exists())
        assertFalse(orphanMeta.exists())
        assertTrue(freshOrphanWav.exists())
        assertTrue(freshOrphanMeta.exists())

        // Backward-compatible alias performs the same orphan sweep.
        assertEquals(0, queue.cleanOrphanTmps(nowMs = now))

        // Missing directory is handled without throwing.
        val missing = AudioQueue(File(tmp.root, "does-not-exist"))
        assertEquals(0, missing.cleanOrphanTmps(nowMs = now))
    }

    @Test
    fun `delete chain removes every segment of that chain and leaves others`() {
        val dir = tmp.newFolder("chain")
        val queue = AudioQueue(dir)
        val wavA0 = createWav(dir, "wclip_a0")
        val wavA1 = createWav(dir, "wclip_a1")
        val wavB0 = createWav(dir, "wclip_b0")
        assertTrue(queue.enqueue(sampleClip("wclip_a0", wavA0, chainId = "chA", partIndex = 0, isFinal = false)))
        assertTrue(queue.enqueue(sampleClip("wclip_a1", wavA1, chainId = "chA", partIndex = 1, isFinal = true)))
        assertTrue(queue.enqueue(sampleClip("wclip_b0", wavB0, chainId = "chB", partIndex = 0, isFinal = true)))

        assertEquals(2, queue.deleteChain("chA"))
        assertFalse(wavA0.exists())
        assertFalse(wavA1.exists())
        assertTrue(wavB0.exists())
        assertEquals(listOf("wclip_b0"), queue.listPending().map { it.clipId })
    }

    @Test
    fun `meta parser defaults legacy minimal sidecar safely`() {
        val dir = tmp.newFolder("legacy")
        val wav = createWav(dir, "legacy_clip", size = 40)
        val clip = QueuedAudioClip.fromJson(JSONObject().put("clip_id", "legacy_clip"), wav)
        assertEquals("legacy_clip", clip.clipId)
        assertEquals("legacy_clip", clip.chainId)
        assertEquals(0, clip.partIndex)
        assertTrue(clip.isFinal)
        assertNull(clip.sessionId)
        assertEquals("untrusted", clip.clockSource)
        assertEquals(16_000, clip.sampleRate)
        assertEquals(wav.length(), clip.bytes)
        assertEquals(0, clip.attempts)
        assertNull(clip.lastError)
        assertFalse(clip.uploaded)
        assertFalse(dir.listFiles()!!.any { it.name.startsWith(".") && it.name.endsWith(".tmp") })
    }
}

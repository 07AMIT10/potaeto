package com.potaeto.wear

import com.potaeto.wear.core.AtomicJson
import com.potaeto.wear.core.ChunkMeta
import com.potaeto.wear.core.ChunkWriter
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.FileInputStream
import java.util.zip.GZIPInputStream

class ChunkWriterTest {

    @Rule
    @JvmField
    val tmp = TemporaryFolder()

    @Test
    fun `rotates writes gzipped ndjson and atomic sidecars with exact sha256`() {
        val dir = tmp.newFolder("chunks")
        val writer = ChunkWriter(
            chunksDir = dir,
            sessionId = "ws_test",
            stream = "ppg_raw",
            maxUncompressedBytes = 150L,
        )

        val closed = mutableListOf<ChunkMeta>()
        for (i in 0 until 6) {
            writer.append(
                elapsedNs = 1_000_000L * (i + 1),
                utcMs = 1_765_000_000_000L + i,
                accuracy = 3,
                values = floatArrayOf(100f + i, 200f + i),
            )?.let { closed.add(it) }
        }
        writer.close()?.let { closed.add(it) }

        assertTrue("Expected at least 2 rotated chunks", closed.size >= 2)
        assertEquals(6L, writer.sampleSequence)
        assertEquals(0, closed[0].sequence)
        assertEquals(1, closed[1].sequence)

        var totalLines = 0
        for (meta in closed) {
            val gzFile = File(dir, meta.gzFileName)
            val metaFile = File(dir, "${meta.gzFileName}.meta.json")
            assertTrue(gzFile.exists())
            assertTrue(metaFile.exists())
            assertEquals(ChunkWriter.sha256File(gzFile), meta.sha256)

            val parsedMeta = ChunkMeta.fromJson(AtomicJson.readObject(metaFile))
            assertEquals(meta.chunkId, parsedMeta.chunkId)

            val text = GZIPInputStream(FileInputStream(gzFile)).bufferedReader().use { it.readText() }
            val lines = text.trim().lines()
            assertEquals(meta.sampleCount, lines.size)
            val first = JSONObject(lines.first())
            assertEquals(2, first.getJSONArray("x").length())
            assertNotNull(meta.firstElapsedNs)
            totalLines += lines.size
        }
        assertEquals(6, totalLines)
    }

    @Test
    fun `salvages complete flushed ndjson lines from unclosed tmp gzip after crash`() {
        val dir = tmp.newFolder("salvage")
        val writer = ChunkWriter(
            chunksDir = dir,
            sessionId = "ws_crash",
            stream = "accelerometer",
        )
        writer.append(1_000_000L, 1_765_000_000_001L, 3, floatArrayOf(0.1f, 0.2f, 9.8f))
        writer.append(21_000_000L, 1_765_000_000_021L, 3, floatArrayOf(0.2f, 0.3f, 9.7f))
        writer.flushBuffer()

        val tmpFile = dir.listFiles()!!.first { it.name.endsWith(".ndjson.gz.tmp") }
        val recovered = ChunkWriter.salvageTmpFile(dir, "ws_crash", tmpFile)
        assertNotNull(recovered)
        assertEquals(2, recovered!!.sampleCount)
        assertEquals("accelerometer", recovered.stream)
        val gzFile = File(dir, recovered.gzFileName)
        assertTrue(gzFile.exists())
        assertEquals(ChunkWriter.sha256File(gzFile), recovered.sha256)
    }

    @Test
    fun `rotateNow seals buffered samples immediately so periodic sync can upload live session`() {
        val dir = tmp.newFolder("rotate_now")
        val writer = ChunkWriter(
            chunksDir = dir,
            sessionId = "ws_eco",
            stream = "accelerometer",
            maxDurationNs = 300_000_000_000L,
        )
        writer.append(1_000_000L, 1_765_000_000_001L, 3, floatArrayOf(0.0f, 0.1f, 9.8f))
        writer.append(41_000_000L, 1_765_000_000_041L, 3, floatArrayOf(0.05f, 0.12f, 9.81f))
        val sealed = writer.rotateNow()
        assertNotNull(sealed)
        assertEquals(2, sealed!!.sampleCount)
        assertEquals(0, sealed.sequence)
        assertEquals(null, writer.rotateNow())

        writer.append(81_000_000L, 1_765_000_000_081L, 3, floatArrayOf(0.1f, 0.1f, 9.79f))
        val second = writer.close()
        assertNotNull(second)
        assertEquals(1, second!!.sequence)
        assertEquals(1, second.sampleCount)
    }
}

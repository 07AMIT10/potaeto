package com.potaeto.journal

import android.content.Context
import androidx.test.core.app.ApplicationProvider
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import java.io.File
import java.security.MessageDigest
import java.util.UUID

/**
 * JVM (Robolectric) store tests: seal round-trip, duplicate-seq ignore,
 * real-crash adoption (sealer-written file, manifest row removed), recovery
 * hash verification, ack-guarded clearing, crash-safe deletion ordering,
 * cap refusal, and the create/update/tombstone/read round-trip.
 */
// SDK 35: the highest level Robolectric 4.16 runs on the project's JDK 17
// (SDK 36 requires Java 21).
@Config(sdk = [35])
@RunWith(RobolectricTestRunner::class)
class JournalStoreTest {

  private val context: Context = ApplicationProvider.getApplicationContext()
  private lateinit var store: JournalStore

  private fun sessionId(): String = "s-" + UUID.randomUUID().toString()

  private fun sha256Hex(bytes: ByteArray): String =
    MessageDigest.getInstance("SHA-256").digest(bytes)
      .joinToString("") { "%02x".format(it.toInt() and 0xff) }

  private fun seal(
    store: JournalStore,
    sessionId: String,
    seq: Long,
    bytes: ByteArray,
  ) = store.sealSegment(
    sessionId = sessionId,
    seq = seq,
    segmentId = "dev:$sessionId:$seq",
    fileName = "seg-${seq.toString().padStart(3, '0')}.webm",
    mime = "video/webm",
    startedWallIso = "2026-12-13T21:00:00.000Z",
    durationSec = 30.0,
    bytes = bytes,
  )

  private fun sessionDir(sessionId: String): File =
    File(context.filesDir, "journal/$sessionId")

  @Before
  fun setUp() {
    context.deleteDatabase(TEST_DB)
    store = JournalStore(context, TEST_DB)
  }

  @After
  fun tearDown() {
    runCatching { store.close() }
    context.deleteDatabase(TEST_DB)
  }

  @Test
  fun sealThenListRoundTrip() {
    val sessionId = sessionId()
    val payload = byteArrayOf(1, 2, 3, 4, 5)

    val sealed = seal(store, sessionId, 0, payload)

    assertEquals(sha256Hex(payload), sealed.sha256)
    assertEquals(payload.size.toLong(), sealed.bytes)
    // Sealed files are always seg-NNN.seg regardless of the source fileName.
    assertEquals("seg-000.seg", sealed.path)
    val file = File(sessionDir(sessionId), sealed.path)
    assertTrue(file.exists())
    assertEquals(payload.size.toLong(), file.length())

    val record = store.getSession(sessionId)
    assertNotNull(record)
    assertEquals(sessionId, record!!.id)
    assertEquals("dev", record.deviceId)
    assertEquals(1, record.segments.size)
    assertEquals("on_device", record.syncState)
    assertEquals(30.0, record.durationSec, 0.001)
    assertEquals(payload.size.toLong(), store.totalBytes())
    assertTrue(store.listSessions().any { it.id == sessionId })
    assertEquals(payload.toList(), store.getSegmentBytes(sessionId, 0)!!.toList())
  }

  @Test
  fun duplicateSeqIsIgnored() {
    val sessionId = sessionId()
    val first = seal(store, sessionId, 0, byteArrayOf(1, 2, 3))

    val second = seal(store, sessionId, 0, byteArrayOf(9, 9, 9, 9))

    assertEquals(first.sha256, second.sha256)
    assertEquals(first.bytes, second.bytes)
    assertEquals(1, store.getSession(sessionId)!!.segments.size)
    val file = File(sessionDir(sessionId), first.path)
    assertEquals(3L, file.length())
  }

  @Test
  fun recoverAdoptsSealerWrittenFileAfterCrashBeforeManifestRow() {
    val sessionId = sessionId()
    val payload = byteArrayOf(4, 5, 6, 7)
    val sealed = seal(store, sessionId, 0, payload)
    assertEquals("seg-000.seg", sealed.path)

    // Simulate a REAL crash in the sealer window: the file was fsynced and
    // renamed by the sealer, but the manifest row never landed.
    store.writableDatabase.execSQL(
      "DELETE FROM segments WHERE session_id = ? AND seq = 0",
      arrayOf(sessionId),
    )
    val stalePart = File(sessionDir(sessionId), "seg-001.part")
    stalePart.writeBytes(byteArrayOf(1))

    val counts = store.recover()

    assertEquals(1, counts.adopted)
    assertEquals(1, counts.dropped) // the stale .part only
    assertFalse(stalePart.exists())
    val record = store.getSession(sessionId)!!
    assertEquals(1, record.segments.size)
    val adopted = record.segments[0]
    assertEquals(0L, adopted.seq)
    assertEquals(sha256Hex(payload), adopted.sha256)
    assertEquals(payload.size.toLong(), adopted.bytes)
    assertEquals("video/webm", adopted.mime)
    assertEquals("dev:$sessionId:0", adopted.segmentId)
    assertEquals(payload.toList(), store.getSegmentBytes(sessionId, 0)!!.toList())
  }

  @Test
  fun recoverMarksTruncatedTailPartialWithActualHashAndBytes() {
    val sessionId = sessionId()
    seal(store, sessionId, 0, byteArrayOf(1, 2, 3, 4, 5, 6))
    val file = File(sessionDir(sessionId), "seg-000.seg")
    file.writeBytes(byteArrayOf(1, 2, 3)) // truncated tail, same name

    val counts = store.recover()

    assertEquals(1, counts.partial)
    assertEquals(0, counts.dropped)
    val segment = store.getSession(sessionId)!!.segments.single()
    assertEquals("recovered_partial", segment.state)
    assertEquals(3L, segment.bytes)
    assertEquals(sha256Hex(byteArrayOf(1, 2, 3)), segment.sha256)
    assertEquals(byteArrayOf(1, 2, 3).toList(), store.getSegmentBytes(sessionId, 0)!!.toList())
  }

  @Test
  fun recoverDropsSameSizeHashMismatch() {
    val sessionId = sessionId()
    seal(store, sessionId, 0, byteArrayOf(1, 2, 3, 4))
    val file = File(sessionDir(sessionId), "seg-000.seg")
    file.writeBytes(byteArrayOf(9, 9, 9, 9)) // same size, wrong bytes

    val counts = store.recover()

    assertEquals(1, counts.dropped)
    assertEquals(0, counts.partial)
    assertTrue(store.getSession(sessionId)!!.segments.isEmpty())
    assertNull(store.getSegmentBytes(sessionId, 0))
  }

  @Test
  fun capRefusalLeavesExistingSegmentsUntouched() {
    val capped = JournalStore(context, "journal-test-cap.db", capBytes = 10)
    try {
      val sessionId = sessionId()
      val first = seal(capped, sessionId, 0, byteArrayOf(1, 2, 3, 4, 5, 6))

      try {
        seal(capped, sessionId, 1, byteArrayOf(1, 2, 3, 4, 5, 6))
        fail("expected VaultFullException")
      } catch (expected: VaultFullException) {
        assertEquals(6L, expected.currentBytes)
      }

      val record = capped.getSession(sessionId)!!
      assertEquals(1, record.segments.size)
      assertEquals(first.sha256, record.segments[0].sha256)
      val file = File(sessionDir(sessionId), first.path)
      assertEquals(6L, file.length())
      assertEquals(6L, capped.totalBytes())
      assertFalse(File(sessionDir(sessionId), "seg-001.seg").exists())
      assertFalse(File(sessionDir(sessionId), "seg-001.part").exists())
    } finally {
      capped.close()
      context.deleteDatabase("journal-test-cap.db")
    }
  }

  @Test
  fun clearBackedUpRefusesUnackedSegment() {
    val sessionId = sessionId()
    val sealed = seal(store, sessionId, 0, byteArrayOf(1, 2, 3))

    val cleared = store.clearBackedUp(sessionId, listOf(0L))

    assertEquals(0, cleared)
    val file = File(sessionDir(sessionId), sealed.path)
    assertTrue(file.exists())
    val record = store.getSession(sessionId)!!
    assertEquals(emptyList<Long>(), record.clearedSeqs)
    assertEquals("on_device", record.syncState)
    assertEquals(3L, store.totalBytes())
  }

  @Test
  fun clearBackedUpDeletesFileButKeepsAckedTombstone() {
    val sessionId = sessionId()
    val sealed = seal(store, sessionId, 0, byteArrayOf(1, 2, 3))
    store.markAcked(sessionId, listOf(0L))
    assertEquals("server_verified", store.getSession(sessionId)!!.syncState)

    val cleared = store.clearBackedUp(sessionId, listOf(0L))

    assertEquals(1, cleared)
    val file = File(sessionDir(sessionId), sealed.path)
    assertFalse(file.exists())
    val record = store.getSession(sessionId)!!
    assertEquals(1, record.segments.size)
    assertEquals(listOf(0L), record.syncedSeqs)
    assertEquals(listOf(0L), record.clearedSeqs)
    assertEquals("server_verified", record.syncState)
    assertEquals(0L, store.totalBytes())
    assertNull(store.getSegmentBytes(sessionId, 0))
  }

  @Test
  fun sealingAfterVerifiedDemotesSyncState() {
    val sessionId = sessionId()
    seal(store, sessionId, 0, byteArrayOf(1))
    store.markAcked(sessionId, listOf(0L))
    assertEquals("server_verified", store.getSession(sessionId)!!.syncState)

    seal(store, sessionId, 1, byteArrayOf(2))

    assertEquals("on_device", store.getSession(sessionId)!!.syncState)
  }

  @Test
  fun createUpdateTombstoneReadRoundTrip() {
    val sessionId = sessionId()
    val created = store.createSession(
      CreateSessionMeta(
        id = sessionId,
        deviceId = "dev",
        capturedAt = "2026-12-13T21:00:00.000Z",
        tzOffsetMin = 330,
        modality = "video",
        promptText = "What happened today?",
      ),
    )
    assertEquals(sessionId, created.id)
    assertEquals("dev", created.deviceId)
    assertEquals(330, created.tzOffsetMin)
    assertEquals("recording", created.syncState)
    assertEquals(sessionId, created.entryId)
    assertTrue(created.segments.isEmpty())

    val updated = store.updateSession(
      sessionId,
      SessionPatch(
        energy1To10 = 7,
        hasEnergy1To10 = true,
        mood1To5 = 4,
        hasMood1To5 = true,
        promptText = null,
        hasPromptText = true,
      ),
    )!!
    assertEquals(7, updated.energy1To10)
    assertEquals(4, updated.mood1To5)
    assertNull(updated.promptText)
    assertNull(store.updateSession("missing-${UUID.randomUUID()}", SessionPatch()))

    // Seal + read back through the store.
    seal(store, sessionId, 0, byteArrayOf(8, 8))
    assertEquals(byteArrayOf(8, 8).toList(), store.getSegmentBytes(sessionId, 0)!!.toList())
    assertEquals("on_device", store.getSession(sessionId)!!.syncState)

    // Delete tombstones forever: re-create and re-seal both refuse.
    store.deleteSession(sessionId)
    assertEquals(listOf(sessionId), store.listTombstones())
    assertNull(store.getSession(sessionId))
    assertFalse(sessionDir(sessionId).exists())
    try {
      store.createSession(
        CreateSessionMeta(id = sessionId, deviceId = "dev", capturedAt = "2026-12-13T21:00:00.000Z"),
      )
      fail("expected tombstone refusal")
    } catch (expected: IllegalArgumentException) {
      assertEquals("journal: session tombstoned", expected.message)
    }
    try {
      seal(store, sessionId, 1, byteArrayOf(1))
      fail("expected tombstone refusal on seal")
    } catch (expected: IllegalArgumentException) {
      assertEquals("journal: session tombstoned", expected.message)
    }
  }

  @Test
  fun interruptedDeleteCompletesOnRecoverWithoutResurrecting() {
    val sessionId = sessionId()
    seal(store, sessionId, 0, byteArrayOf(1, 2, 3))

    // Simulate a crash after deleteSession renamed the dir to trash but
    // before rows/tombstone landed.
    val trash = File(context.filesDir, "journal/.trash-${System.currentTimeMillis()}-$sessionId")
    assertTrue(sessionDir(sessionId).renameTo(trash))

    store.recover()

    assertFalse(trash.exists())
    assertFalse(sessionDir(sessionId).exists())
    assertNull(store.getSession(sessionId))
    assertEquals(listOf(sessionId), store.listTombstones())
    assertEquals(0L, store.totalBytes())
  }

  private companion object {
    const val TEST_DB = "journal-test.db"
  }
}

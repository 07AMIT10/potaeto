package com.potaeto.journal

import android.content.ContentValues
import android.content.Context
import android.database.Cursor
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import android.util.Log
import org.json.JSONObject
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.IOException
import java.security.MessageDigest
import java.text.SimpleDateFormat
import java.time.Instant
import java.util.Date
import java.util.Locale
import java.util.TimeZone

/** One sealed segment file and its manifest row (merged Task 5 meta + store fields). */
data class StoredSegment(
  val seq: Long,
  val segmentId: String,
  val path: String,
  val sha256: String,
  val bytes: Long,
  val mime: String,
  val startedWallIso: String,
  val durationSec: Double?,
  val state: String,
  val acked: Boolean,
  val backupCleared: Boolean,
)

/**
 * One session record, field-for-field with the merged Task 5
 * `JournalSessionRecord`. `segments` here excludes `dropped` rows (unusable);
 * `syncedSeqs`/`clearedSeqs` are the ack/backup-cleared watermarks.
 */
data class StoredSessionRecord(
  val id: String,
  val deviceId: String,
  val capturedAt: String,
  val tzOffsetMin: Int,
  val modality: String,
  val promptText: String?,
  val energy1To10: Int?,
  val mood1To5: Int?,
  val durationSec: Double,
  val segments: List<StoredSegment>,
  val syncedSeqs: List<Long>,
  val clearedSeqs: List<Long>,
  val syncState: String,
  val transcriptStatus: String,
  val entryId: String?,
  val backupVerifiedAt: String?,
  val offloadedAt: String?,
)

/** Seed metadata for [JournalStore.createSession] (merged `CreateJournalSessionMeta`). */
data class CreateSessionMeta(
  val id: String,
  val deviceId: String,
  val capturedAt: String,
  val tzOffsetMin: Int? = null,
  val modality: String? = null,
  val promptText: String? = null,
  val syncState: String? = null,
)

/**
 * Display-metadata patch (merged `JournalSessionPatch`). Nullable fields use
 * explicit present-flags so "set to null" differs from "leave alone".
 */
data class SessionPatch(
  val deviceId: String? = null,
  val capturedAt: String? = null,
  val tzOffsetMin: Int? = null,
  val modality: String? = null,
  val promptText: String? = null,
  val hasPromptText: Boolean = false,
  val energy1To10: Int? = null,
  val hasEnergy1To10: Boolean = false,
  val mood1To5: Int? = null,
  val hasMood1To5: Boolean = false,
  val durationSec: Double? = null,
  val syncState: String? = null,
  val transcriptStatus: String? = null,
  val entryId: String? = null,
  val hasEntryId: Boolean = false,
)

/** Counts returned by [JournalStore.recover]; the UI surfaces them verbatim. */
data class RecoverCounts(val adopted: Int, val dropped: Int, val partial: Int)

/**
 * Thrown when sealing would exceed the phone vault cap.
 *
 * The message is the fixed `vault_full:<totalBytes>` wire string the JS bridge
 * maps to its typed error; the count is the only payload and is safe to log.
 */
class VaultFullException(val currentBytes: Long) : Exception("vault_full:$currentBytes")

/** Logcat marker for fixed-string journal logs (cloned from movement). */
const val MARKER = "POTAETO_JOURNAL"

/**
 * Local durability for the journal segment vault (spec §6.1/§6.2), implementing
 * the full merged Task 5 `JournalVault` contract native-side.
 *
 * Cloned from `MovementStore`: WAL SQLite, one helper instance, every access
 * serialised on [lock]. Sealing writes `seg-NNN.part`, flushes + syncs,
 * streams SHA-256, renames to `seg-NNN.seg` (the container mime lives in the
 * DB row, never the file name), then inserts the manifest row
 * (`CONFLICT_IGNORE` on `(session_id, seq)`). A crash between rename and
 * insert leaves an orphan `seg-NNN.seg` that [recover] adopts by re-hashing.
 *
 * The phone cap ([PHONE_VAULT_CAP_BYTES], 1 GiB) is enforced before any byte
 * is written (Ruling 8 stands). Backup-clearing refuses unacked or dropped
 * segments: only server-ACKed copies may be deleted (§8.3). Deletion renames
 * the session dir to `.trash-<millis>-<id>` FIRST, then deletes rows +
 * tombstones, then removes the trash — a crash mid-delete is completed by
 * [recover] and can never resurrect segments.
 */
class JournalStore internal constructor(
  context: Context,
  dbName: String = DB_NAME,
  private val capBytes: Long = PHONE_VAULT_CAP_BYTES,
) : SQLiteOpenHelper(context.applicationContext, dbName, null, VERSION) {

  companion object {
    private const val TAG = "PotaetoJournalStore"
    private const val DB_NAME = "journal.db"
    private const val VERSION = 2

    /** Phone vault cap (spec §10.2): 1 GiB. */
    const val PHONE_VAULT_CAP_BYTES: Long = 1L * 1024L * 1024L * 1024L

    const val STATE_SEALED = "sealed"
    const val STATE_RECOVERED_PARTIAL = "recovered_partial"
    const val STATE_DROPPED = "dropped"
    const val STATE_BACKUP_CLEARED = "backup_cleared"

    const val SYNC_RECORDING = "recording"
    const val SYNC_ON_DEVICE = "on_device"
    const val SYNC_SYNCING = "syncing"
    const val SYNC_SERVER_VERIFIED = "server_verified"
    const val SYNC_OFFLOADED = "offloaded"

    const val TRASH_PREFIX = ".trash-"
    private const val NOMINAL_SEGMENT_SEC = 30.0
    private const val MAX_PLAUSIBLE_GAP_SEC = 300.0

    @Volatile
    private var instance: JournalStore? = null

    /** Process-wide helper so WAL and the connection cache stay shared. */
    fun get(context: Context): JournalStore =
      instance ?: synchronized(this) {
        instance ?: JournalStore(context).also { instance = it }
      }
  }

  private val lock = Any()
  private val appContext = context.applicationContext
  private val rootDir: File = File(appContext.filesDir, "journal")

  init {
    // WAL: readers (export, recovery) never block the sealing writer.
    setWriteAheadLoggingEnabled(true)
  }

  override fun onConfigure(db: SQLiteDatabase) {
    super.onConfigure(db)
    db.setForeignKeyConstraintsEnabled(true)
  }

  override fun onCreate(db: SQLiteDatabase) {
    db.execSQL(
      """
      CREATE TABLE IF NOT EXISTS sessions (
          id                TEXT PRIMARY KEY,
          device_id         TEXT NOT NULL DEFAULT '',
          captured_at       TEXT NOT NULL DEFAULT '',
          tz_offset_min     INTEGER NOT NULL DEFAULT 0,
          modality          TEXT NOT NULL DEFAULT 'video',
          prompt_text       TEXT,
          energy_1_10       INTEGER,
          mood_1_5          INTEGER,
          duration_sec      REAL NOT NULL DEFAULT 0,
          sync_state        TEXT NOT NULL DEFAULT 'recording',
          transcript_status TEXT NOT NULL DEFAULT 'pending',
          entry_id          TEXT,
          backup_verified_at TEXT,
          offloaded_at      TEXT,
          created_wall      INTEGER NOT NULL
      )
      """.trimIndent()
    )
    db.execSQL(
      """
      CREATE TABLE IF NOT EXISTS segments (
          session_id       TEXT NOT NULL,
          seq              INTEGER NOT NULL,
          segment_id       TEXT NOT NULL DEFAULT '',
          path             TEXT NOT NULL,
          sha256           TEXT NOT NULL,
          bytes            INTEGER NOT NULL,
          mime             TEXT NOT NULL DEFAULT '',
          started_wall_iso TEXT NOT NULL DEFAULT '',
          duration_sec     REAL,
          state            TEXT NOT NULL DEFAULT 'sealed',
          acked            INTEGER NOT NULL DEFAULT 0,
          backup_cleared   INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (session_id, seq)
      )
      """.trimIndent()
    )
    db.execSQL(
      """
      CREATE TABLE IF NOT EXISTS tombstones (
          id           TEXT PRIMARY KEY,
          deleted_wall INTEGER NOT NULL
      )
      """.trimIndent()
    )
    db.execSQL("CREATE INDEX IF NOT EXISTS idx_journal_segments_state ON segments(state, acked)")
  }

  override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
    // v1 -> v2: full Task 5 session fields + segment durations + tombstones.
    if (oldVersion < 2) {
      db.execSQL("ALTER TABLE sessions ADD COLUMN device_id TEXT NOT NULL DEFAULT ''")
      db.execSQL("ALTER TABLE sessions ADD COLUMN captured_at TEXT NOT NULL DEFAULT ''")
      db.execSQL("UPDATE sessions SET captured_at = COALESCE(started_wall_iso, '')")
      db.execSQL("ALTER TABLE sessions ADD COLUMN tz_offset_min INTEGER NOT NULL DEFAULT 0")
      db.execSQL("ALTER TABLE sessions ADD COLUMN modality TEXT NOT NULL DEFAULT 'video'")
      db.execSQL("ALTER TABLE sessions ADD COLUMN prompt_text TEXT")
      db.execSQL("ALTER TABLE sessions ADD COLUMN energy_1_10 INTEGER")
      db.execSQL("ALTER TABLE sessions ADD COLUMN mood_1_5 INTEGER")
      db.execSQL("ALTER TABLE sessions ADD COLUMN duration_sec REAL NOT NULL DEFAULT 0")
      db.execSQL("ALTER TABLE sessions ADD COLUMN sync_state TEXT NOT NULL DEFAULT 'on_device'")
      db.execSQL("ALTER TABLE sessions ADD COLUMN entry_id TEXT")
      db.execSQL("UPDATE sessions SET entry_id = id")
      db.execSQL("ALTER TABLE sessions ADD COLUMN backup_verified_at TEXT")
      db.execSQL("ALTER TABLE sessions ADD COLUMN offloaded_at TEXT")
      db.execSQL("ALTER TABLE segments ADD COLUMN duration_sec REAL")
      db.execSQL(
        """
        CREATE TABLE IF NOT EXISTS tombstones (
            id           TEXT PRIMARY KEY,
            deleted_wall INTEGER NOT NULL
        )
        """.trimIndent()
      )
    }
  }

  // -- session lifecycle ---------------------------------------------------------

  /**
   * Seeds (or re-seeds) a session manifest before any segment seals.
   * Idempotent like the OPFS vault: re-creating applies the seed fields over
   * the existing record and keeps segments + sync bookkeeping. Refuses
   * tombstoned ids so a deleted entry can never silently come back.
   */
  fun createSession(meta: CreateSessionMeta): StoredSessionRecord {
    require(meta.id.isNotBlank()) { "journal: session id must not be blank" }
    synchronized(lock) {
      if (isTombstonedLocked(meta.id)) {
        throw IllegalArgumentException("journal: session tombstoned")
      }
      val existing = sessionRecordLocked(meta.id)
      if (existing != null) {
        applyPatchLocked(
          existing.id,
          SessionPatch(
            deviceId = meta.deviceId,
            capturedAt = meta.capturedAt,
            tzOffsetMin = meta.tzOffsetMin,
            modality = meta.modality,
            promptText = meta.promptText,
            hasPromptText = meta.promptText != null,
            syncState = meta.syncState,
          ),
        )
        return sessionRecordLocked(meta.id) ?: existing
      }
      val values = ContentValues().apply {
        put("id", meta.id)
        put("device_id", meta.deviceId)
        put("captured_at", meta.capturedAt)
        put("tz_offset_min", meta.tzOffsetMin ?: 0)
        put("modality", meta.modality ?: "video")
        put("prompt_text", meta.promptText)
        put("duration_sec", 0.0)
        put("sync_state", meta.syncState ?: SYNC_RECORDING)
        put("transcript_status", "pending")
        put("entry_id", meta.id)
        put("created_wall", System.currentTimeMillis())
      }
      writableDatabase.insertWithOnConflict("sessions", null, values, SQLiteDatabase.CONFLICT_IGNORE)
      return sessionRecordLocked(meta.id)
        ?: throw IllegalStateException("journal: session insert failed")
    }
  }

  /** Patches display metadata; `null` when the session is unknown. */
  fun updateSession(sessionId: String, patch: SessionPatch): StoredSessionRecord? {
    synchronized(lock) {
      sessionRecordLocked(sessionId) ?: return null
      applyPatchLocked(sessionId, patch)
      return sessionRecordLocked(sessionId)
    }
  }

  private fun applyPatchLocked(sessionId: String, patch: SessionPatch) {
    val values = ContentValues()
    patch.deviceId?.let { values.put("device_id", it) }
    patch.capturedAt?.let { values.put("captured_at", it) }
    patch.tzOffsetMin?.let { values.put("tz_offset_min", it) }
    patch.modality?.let { values.put("modality", it) }
    if (patch.hasPromptText) values.put("prompt_text", patch.promptText)
    if (patch.hasEnergy1To10) values.put("energy_1_10", patch.energy1To10)
    if (patch.hasMood1To5) values.put("mood_1_5", patch.mood1To5)
    patch.durationSec?.let { values.put("duration_sec", it) }
    patch.syncState?.let { values.put("sync_state", it) }
    patch.transcriptStatus?.let { values.put("transcript_status", it) }
    if (patch.hasEntryId) values.put("entry_id", patch.entryId)
    if (values.size() == 0) return
    writableDatabase.update("sessions", values, "id = ?", arrayOf(sessionId))
  }

  // -- sealing ---------------------------------------------------------------

  /**
   * Crash-safely seals one segment blob and returns its manifest row.
   *
   * A duplicate `(sessionId, seq)` is ignored: the existing row is returned
   * and the new bytes are never written. When the cap would be exceeded,
   * throws [VaultFullException] before writing anything (Ruling 8).
   */
  fun sealSegment(
    sessionId: String,
    seq: Long,
    segmentId: String,
    fileName: String,
    mime: String,
    startedWallIso: String,
    durationSec: Double?,
    bytes: ByteArray,
  ): StoredSegment {
    require(sessionId.isNotBlank()) { "journal: sessionId must not be blank" }
    require(seq >= 0) { "journal: seq must not be negative" }
    synchronized(lock) {
      if (isTombstonedLocked(sessionId)) {
        throw IllegalArgumentException("journal: session tombstoned")
      }
      segmentLocked(sessionId, seq)?.let { return it }

      val total = totalBytesLocked()
      if (total + bytes.size > capBytes) {
        Log.w(TAG, "$MARKER seal refused; vault at cap bytes=$total")
        throw VaultFullException(total)
      }

      val dir = sessionDirLocked(sessionId)
      dir.mkdirs()
      val stem = "seg-${seq.toString().padStart(3, '0')}"
      val part = File(dir, "$stem.part")
      // Sealed files are always `seg-NNN.seg`; the container mime lives in
      // the DB row, so adoption naming can never diverge from sealing.
      val sealed = File(dir, "$stem.seg")

      FileOutputStream(part).use { out ->
        out.write(bytes)
        out.flush()
        // fsync the file before hashing/rename (spec §6.1).
        out.channel.force(true)
      }
      val sha256 = sha256Hex(part)
      if (!part.renameTo(sealed)) {
        part.delete()
        throw IOException("journal: could not seal segment file")
      }

      val segment = StoredSegment(
        seq = seq,
        segmentId = segmentId,
        path = sealed.name,
        sha256 = sha256,
        bytes = bytes.size.toLong(),
        mime = mime,
        startedWallIso = startedWallIso,
        durationSec = durationSec,
        state = STATE_SEALED,
        acked = false,
        backupCleared = false,
      )
      if (sessionRecordLocked(sessionId) == null) {
        insertFreshSessionLocked(sessionId, segmentId, startedWallIso, mime)
      }
      insertSegmentLocked(sessionId, segment)
      refreshDurationLocked(sessionId)
      refreshSyncStateLocked(sessionId)
      // Under `lock` a racing duplicate cannot happen, but if the row already
      // existed the insert was ignored and its row is the truth.
      return segmentLocked(sessionId, seq) ?: segment
    }
  }

  /** Fresh session row for an implicit (no `createSession`) first seal. */
  private fun insertFreshSessionLocked(
    sessionId: String,
    segmentId: String,
    startedWallIso: String,
    mime: String,
  ) {
    val deviceId = segmentId.substringBefore(':', "").ifEmpty { "unknown-device" }
    val values = ContentValues().apply {
      put("id", sessionId)
      put("device_id", deviceId)
      put("captured_at", startedWallIso)
      put("tz_offset_min", 0)
      put("modality", if (mime.startsWith("audio")) "audio_only" else "video")
      put("duration_sec", 0.0)
      put("sync_state", SYNC_ON_DEVICE)
      put("transcript_status", "pending")
      put("entry_id", sessionId)
      put("created_wall", System.currentTimeMillis())
    }
    writableDatabase.insertWithOnConflict("sessions", null, values, SQLiteDatabase.CONFLICT_IGNORE)
  }

  // -- reads -----------------------------------------------------------------

  fun listSessions(): List<StoredSessionRecord> {
    synchronized(lock) {
      val ids = mutableListOf<String>()
      readableDatabase
        .rawQuery("SELECT id FROM sessions ORDER BY captured_at DESC, id ASC", null)
        .use { cursor -> while (cursor.moveToNext()) ids.add(cursor.getString(0)) }
      return ids.mapNotNull { sessionRecordLocked(it) }
    }
  }

  fun getSession(sessionId: String): StoredSessionRecord? {
    synchronized(lock) { return sessionRecordLocked(sessionId) }
  }

  /** All non-dropped segment rows of a session (uploadable set). */
  fun segments(sessionId: String): List<StoredSegment> {
    synchronized(lock) { return segmentsLocked(sessionId).filter { it.state != STATE_DROPPED } }
  }

  /**
   * Bytes of one segment's device copy, or `null` when the segment is
   * unknown, dropped, backup-cleared, or its file is gone. This is the read
   * the uploader uploads from — phone segments sync through here.
   */
  fun getSegmentBytes(sessionId: String, seq: Long): ByteArray? {
    synchronized(lock) {
      val row = segmentLocked(sessionId, seq) ?: return null
      if (row.state == STATE_DROPPED || row.backupCleared) return null
      val file = File(sessionDirLocked(sessionId), row.path)
      if (!file.exists()) return null
      return file.readBytes()
    }
  }

  /** Locally deleted session ids, oldest deletion first. */
  fun listTombstones(): List<String> {
    synchronized(lock) {
      val ids = mutableListOf<String>()
      readableDatabase
        .rawQuery("SELECT id FROM tombstones ORDER BY deleted_wall ASC, id ASC", null)
        .use { cursor -> while (cursor.moveToNext()) ids.add(cursor.getString(0)) }
      return ids
    }
  }

  /** Sessions holding at least one segment the server has not acknowledged. */
  fun pendingSessionCount(): Int {
    synchronized(lock) {
      return readableDatabase
        .rawQuery(
          "SELECT COUNT(DISTINCT session_id) FROM segments WHERE acked = 0 AND backup_cleared = 0 AND state != ?",
          arrayOf(STATE_DROPPED),
        )
        .use { cursor -> if (cursor.moveToFirst()) cursor.getInt(0) else 0 }
    }
  }

  /** Bytes still holding a device copy (not backup-cleared, not dropped). */
  fun totalBytes(): Long {
    synchronized(lock) { return totalBytesLocked() }
  }

  // -- sync watermarks ---------------------------------------------------------

  /** Marks segments server-acknowledged; unknown/dropped seqs are skipped. */
  fun markAcked(sessionId: String, seqs: List<Long>): Int {
    synchronized(lock) {
      val db = writableDatabase
      var updated = 0
      db.beginTransaction()
      try {
        for (seq in seqs) {
          val row = segmentLocked(sessionId, seq) ?: continue
          if (row.state == STATE_DROPPED) continue
          db.execSQL(
            "UPDATE segments SET acked = 1 WHERE session_id = ? AND seq = ?",
            arrayOf<Any>(sessionId, seq),
          )
          updated += 1
        }
        db.setTransactionSuccessful()
      } finally {
        db.endTransaction()
      }
      refreshSyncStateLocked(sessionId)
      return updated
    }
  }

  /**
   * Deletes device copies of backup-verified segments, keeping tombstone
   * rows. **Ack guard:** only ACKed, non-dropped rows may clear — an unacked
   * segment is the only copy until the server verifies it, and a dropped row
   * holds nothing to clear. Refused seqs are skipped, never half-applied
   * silently into verified state (spec §8.3).
   */
  fun clearBackedUp(sessionId: String, seqs: List<Long>): Int {
    synchronized(lock) {
      val db = writableDatabase
      var cleared = 0
      db.beginTransaction()
      try {
        for (seq in seqs) {
          val row = segmentLocked(sessionId, seq) ?: continue
          if (!row.acked || row.backupCleared || row.state == STATE_DROPPED) continue
          val file = File(sessionDirLocked(sessionId), row.path)
          runCatching { if (file.exists()) file.delete() }
          db.execSQL(
            "UPDATE segments SET backup_cleared = 1, state = ? WHERE session_id = ? AND seq = ?",
            arrayOf<Any>(STATE_BACKUP_CLEARED, sessionId, seq),
          )
          cleared += 1
        }
        db.setTransactionSuccessful()
      } finally {
        db.endTransaction()
      }
      refreshSyncStateLocked(sessionId)
      return cleared
    }
  }

  /**
   * Deletes a session in crash-safe order: rename the session dir to
   * `.trash-<millis>-<id>` FIRST (so no later step can resurrect files),
   * then delete rows + record the tombstone in one transaction, then remove
   * the trash dir. A crash mid-sequence is completed by [recover].
   */
  fun deleteSession(sessionId: String) {
    synchronized(lock) {
      val dir = sessionDirLocked(sessionId)
      val trash = File(rootDir, "$TRASH_PREFIX${System.currentTimeMillis()}-${sanitize(sessionId)}")
      if (dir.exists()) {
        runCatching { dir.renameTo(trash) }
          .onFailure { Log.w(TAG, "$MARKER trash rename failed: ${it.javaClass.simpleName}") }
      }
      val db = writableDatabase
      db.beginTransaction()
      try {
        db.delete("segments", "session_id = ?", arrayOf(sessionId))
        db.delete("sessions", "id = ?", arrayOf(sessionId))
        val values = ContentValues().apply {
          put("id", sessionId)
          put("deleted_wall", System.currentTimeMillis())
        }
        db.insertWithOnConflict("tombstones", null, values, SQLiteDatabase.CONFLICT_IGNORE)
        db.setTransactionSuccessful()
      } finally {
        db.endTransaction()
      }
      // Remove this session's trash (and any left by an interrupted delete).
      rootDir.listFiles()
        ?.filter { it.isDirectory && it.name.startsWith(TRASH_PREFIX) && trashIdOf(it.name) == sanitize(sessionId) }
        ?.forEach { runCatching { it.deleteRecursively() } }
      runCatching { if (dir.exists()) dir.deleteRecursively() }
      // Claim back the WAL pages instead of waiting for a checkpoint on a
      // storage-tight phone (cloned from MovementStore.deleteSession).
      runCatching { db.rawQuery("PRAGMA wal_checkpoint(TRUNCATE)", null).close() }
        .onFailure { Log.w(TAG, "wal checkpoint skipped: ${it.javaClass.simpleName}") }
    }
  }

  /** Session id (sanitized) encoded in a trash dir name, or `null`. */
  private fun trashIdOf(dirName: String): String? {
    if (!dirName.startsWith(TRASH_PREFIX)) return null
    val rest = dirName.removePrefix(TRASH_PREFIX)
    val sep = rest.indexOf('-')
    return if (sep < 0) null else rest.substring(sep + 1).ifEmpty { null }
  }

  // -- recovery ----------------------------------------------------------------

  /**
   * Reconciliation scan (spec §6.1), run on plugin load and on boot:
   *
   * - interrupted deletions (`.trash-*` dirs) are completed: tombstone +
   *   row deletion, then the trash dir is removed. Never counted, never
   *   resurrected.
   * - stale `.part` files (no segment is open at scan time) are deleted: `dropped`.
   * - orphaned `seg-NNN.seg` files with no manifest row are adopted by
   *   streaming their SHA-256: `adopted`.
   * - every non-cleared manifest row is re-hashed against its file: a shrunk
   *   file is marked `recovered_partial` with sha/bytes updated to the actual
   *   file (never a stale sha uploads forever): `partial`; a same-size hash
   *   mismatch or an emptied/vanished file is marked `dropped`: `dropped`.
   */
  fun recover(): RecoverCounts {
    synchronized(lock) {
      var adopted = 0
      var dropped = 0
      var partial = 0

      // Complete interrupted deletions first so nothing below resurrects them.
      val trashDirs = rootDir.listFiles()?.filter {
        it.isDirectory && it.name.startsWith(TRASH_PREFIX)
      } ?: emptyList()
      for (trashDir in trashDirs) {
        val id = trashIdOf(trashDir.name)
        if (id != null) {
          val db = writableDatabase
          db.beginTransaction()
          try {
            db.delete("segments", "session_id = ?", arrayOf(id))
            db.delete("sessions", "id = ?", arrayOf(id))
            val values = ContentValues().apply {
              put("id", id)
              put("deleted_wall", System.currentTimeMillis())
            }
            db.insertWithOnConflict("tombstones", null, values, SQLiteDatabase.CONFLICT_IGNORE)
            db.setTransactionSuccessful()
          } finally {
            db.endTransaction()
          }
        }
        runCatching { trashDir.deleteRecursively() }
      }

      val dirs = rootDir.listFiles()?.filter {
        it.isDirectory && !it.name.startsWith(TRASH_PREFIX)
      } ?: emptyList()
      for (dir in dirs) {
        val sessionId = dir.name
        val segFiles = dir.listFiles()?.filter { it.name.endsWith(".seg") }
          ?.sortedBy { it.name } ?: emptyList()
        val partFiles = dir.listFiles()?.filter { it.name.endsWith(".part") }
          ?: emptyList()

        for (part in partFiles) {
          runCatching { part.delete() }
          dropped += 1
        }

        if (segFiles.isNotEmpty() && sessionRecordLocked(sessionId) == null) {
          val earliest = segFiles.minByOrNull { it.lastModified() }
          val values = ContentValues().apply {
            put("id", sessionId)
            put("device_id", "unknown-device")
            put("captured_at", if (earliest != null) iso(earliest.lastModified()) else "")
            put("tz_offset_min", 0)
            put("modality", "video")
            put("duration_sec", 0.0)
            put("sync_state", SYNC_ON_DEVICE)
            put("transcript_status", "pending")
            put("entry_id", sessionId)
            put("created_wall", System.currentTimeMillis())
          }
          writableDatabase.insertWithOnConflict(
            "sessions", null, values, SQLiteDatabase.CONFLICT_IGNORE,
          )
        }

        for (file in segFiles) {
          val seq = parseSegSeq(file.name)
          if (seq == null) {
            runCatching { file.delete() }
            dropped += 1
            continue
          }
          val existing = segmentLocked(sessionId, seq)
          if (existing == null) {
            if (file.length() == 0L) {
              runCatching { file.delete() }
              dropped += 1
              continue
            }
            val session = sessionRecordLocked(sessionId)
            val mime = if (session?.modality == "audio_only") "audio/webm" else "video/webm"
            val deviceId = session?.deviceId?.ifEmpty { "unknown-device" } ?: "unknown-device"
            val adoptedSegment = StoredSegment(
              seq = seq,
              segmentId = "$deviceId:$sessionId:$seq",
              path = file.name,
              sha256 = sha256Hex(file),
              bytes = file.length(),
              mime = mime,
              startedWallIso = iso(file.lastModified()),
              durationSec = null,
              state = STATE_SEALED,
              acked = false,
              backupCleared = false,
            )
            insertSegmentLocked(sessionId, adoptedSegment)
            adopted += 1
          } else if (!existing.backupCleared && existing.state != STATE_DROPPED) {
            val actualSize = file.length()
            when {
              actualSize == 0L -> {
                runCatching { file.delete() }
                markStateLocked(sessionId, seq, STATE_DROPPED)
                dropped += 1
              }
              actualSize != existing.bytes -> {
                // Truncated tail: adopt the actual extent/hash so a later
                // upload sends the bytes that really exist.
                val actualSha = sha256Hex(file)
                writableDatabase.execSQL(
                  "UPDATE segments SET state = ?, sha256 = ?, bytes = ? WHERE session_id = ? AND seq = ?",
                  arrayOf<Any>(STATE_RECOVERED_PARTIAL, actualSha, actualSize, sessionId, seq),
                )
                partial += 1
              }
              else -> {
                val actualSha = sha256Hex(file)
                if (actualSha != existing.sha256) {
                  // Same size, wrong bytes: corrupt. Never upload it.
                  runCatching { file.delete() }
                  markStateLocked(sessionId, seq, STATE_DROPPED)
                  dropped += 1
                } else if (existing.state == STATE_RECOVERED_PARTIAL) {
                  markStateLocked(sessionId, seq, STATE_SEALED)
                }
              }
            }
          }
        }

        for (row in segmentsLocked(sessionId)) {
          if (row.backupCleared || row.state == STATE_DROPPED) continue
          val file = File(dir, row.path)
          if (!file.exists()) {
            markStateLocked(sessionId, row.seq, STATE_DROPPED)
            dropped += 1
          }
        }

        refreshDurationLocked(sessionId)
        refreshSyncStateLocked(sessionId)
      }
      Log.i(TAG, "$MARKER recover adopted=$adopted dropped=$dropped partial=$partial")
      return RecoverCounts(adopted, dropped, partial)
    }
  }

  // -- export --------------------------------------------------------------------

  /**
   * Copies a session's segment files plus a self-describing `manifest.json`
   * into a fresh export directory and returns its path (spec §11: the
   * core-host-dies migration path). Throws when the session is unknown.
   */
  fun exportSession(sessionId: String): String {
    synchronized(lock) {
      val record = sessionRecordLocked(sessionId)
        ?: throw IllegalArgumentException("journal: unknown session")
      val exportRoot = File(appContext.filesDir, "journal-exports")
      val dest = File(exportRoot, "${sanitize(sessionId)}-${System.currentTimeMillis()}")
      dest.mkdirs()
      val array = org.json.JSONArray()
      for (segment in record.segments) {
        val source = File(sessionDirLocked(sessionId), segment.path)
        if (source.exists()) {
          FileInputStream(source).use { input ->
            FileOutputStream(File(dest, segment.path)).use { output ->
              input.copyTo(output)
              output.flush()
              output.channel.force(true)
            }
          }
        }
        array.put(
          JSONObject().apply {
            put("seq", segment.seq)
            put("segmentId", segment.segmentId)
            put("path", segment.path)
            put("sha256", segment.sha256)
            put("bytes", segment.bytes)
            put("mime", segment.mime)
            put("startedWallIso", segment.startedWallIso)
            put("durationSec", segment.durationSec ?: JSONObject.NULL)
            put("state", segment.state)
            put("acked", segment.acked)
            put("backupCleared", segment.backupCleared)
          }
        )
      }
      val manifest = JSONObject().apply {
        put("id", record.id)
        put("deviceId", record.deviceId)
        put("capturedAt", record.capturedAt)
        put("tzOffsetMin", record.tzOffsetMin)
        put("modality", record.modality)
        put("syncState", record.syncState)
        put("transcriptStatus", record.transcriptStatus)
        put("syncedSeqs", org.json.JSONArray(record.syncedSeqs))
        put("clearedSeqs", org.json.JSONArray(record.clearedSeqs))
        put("segments", array)
      }
      FileOutputStream(File(dest, "manifest.json")).use { out ->
        out.write(manifest.toString(2).toByteArray(Charsets.UTF_8))
        out.flush()
        out.channel.force(true)
      }
      Log.i(TAG, "$MARKER export written segments=${record.segments.size}")
      return dest.absolutePath
    }
  }

  // -- internals (call under `lock`) ---------------------------------------------

  private fun sessionDirLocked(sessionId: String): File = File(rootDir, sanitize(sessionId))

  /** Directory and id names can never escape the vault root. */
  private fun sanitize(raw: String): String {
    val cleaned = raw.replace(Regex("[^A-Za-z0-9._-]"), "_").trim('.', '_')
    return cleaned.ifEmpty { "session" }
  }

  private fun parseSegSeq(name: String): Long? {
    val stem = name.substringBeforeLast('.')
    if (!stem.startsWith("seg-")) return null
    return stem.removePrefix("seg-").toLongOrNull()
  }

  private fun sha256Hex(file: File): String {
    val digest = MessageDigest.getInstance("SHA-256")
    FileInputStream(file).use { input ->
      val buffer = ByteArray(64 * 1024)
      while (true) {
        val read = input.read(buffer)
        if (read < 0) break
        digest.update(buffer, 0, read)
      }
    }
    return digest.digest().joinToString("") { "%02x".format(it.toInt() and 0xff) }
  }

  private fun iso(epochMillis: Long): String =
    SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'", Locale.US).apply {
      timeZone = TimeZone.getTimeZone("UTC")
    }.format(Date(epochMillis))

  private fun parseIsoSeconds(isoText: String): Double {
    if (isoText.isEmpty()) return Double.NaN
    return try {
      Instant.parse(isoText).epochSecond.toDouble()
    } catch (e: Exception) {
      Double.NaN
    }
  }

  /**
   * Session duration from sealed extents, mirroring the OPFS vault: summed
   * recorder-stamped durations when present, else plausible start gaps.
   */
  private fun deriveDurationSec(segments: List<StoredSegment>): Double {
    if (segments.isEmpty()) return 0.0
    val sorted = segments.filter { it.state != STATE_DROPPED }.sortedBy { it.seq }
    if (sorted.isEmpty()) return 0.0
    val starts = sorted.map { parseIsoSeconds(it.startedWallIso) }
    var total = 0.0
    var prevImplied = NOMINAL_SEGMENT_SEC
    sorted.forEachIndexed { index, seg ->
      val own = seg.durationSec
      val implied: Double = when {
        own != null && own.isFinite() && own >= 0 -> own
        index + 1 < sorted.size &&
          starts[index].isFinite() && starts[index + 1].isFinite() &&
          starts[index + 1] - starts[index] > 0 &&
          starts[index + 1] - starts[index] <= MAX_PLAUSIBLE_GAP_SEC ->
          starts[index + 1] - starts[index]
        index > 0 -> prevImplied
        else -> NOMINAL_SEGMENT_SEC
      }
      total += implied
      prevImplied = implied
    }
    return total
  }

  private fun refreshDurationLocked(sessionId: String) {
    val derived = deriveDurationSec(segmentsLocked(sessionId))
    writableDatabase.execSQL(
      "UPDATE sessions SET duration_sec = ? WHERE id = ?",
      arrayOf<Any>(derived, sessionId),
    )
  }

  /**
   * Maintains the stored sync state (spec §6.4 vocabulary): `server_verified`
   * iff every considered (non-dropped) segment is acked or backup-cleared —
   * a cleared-but-unacked row can never exist (clear is ack-guarded) and can
   * never read verified. `offloaded` (patch-set) is terminal here.
   */
  private fun refreshSyncStateLocked(sessionId: String) {
    val current = readableDatabase
      .rawQuery("SELECT sync_state FROM sessions WHERE id = ?", arrayOf(sessionId))
      .use { cursor ->
        if (cursor.moveToFirst()) cursor.getString(0) else return
      } ?: SYNC_ON_DEVICE
    if (current == SYNC_OFFLOADED) return
    val rows = segmentsLocked(sessionId).filter { it.state != STATE_DROPPED }
    if (rows.isEmpty()) return
    val next = when {
      rows.all { it.acked || it.backupCleared } -> SYNC_SERVER_VERIFIED
      current == SYNC_SERVER_VERIFIED || current == SYNC_RECORDING -> SYNC_ON_DEVICE
      else -> current
    }
    if (next != current) {
      writableDatabase.execSQL(
        "UPDATE sessions SET sync_state = ? WHERE id = ?",
        arrayOf<Any>(next, sessionId),
      )
    }
  }

  private fun isTombstonedLocked(sessionId: String): Boolean =
    readableDatabase
      .rawQuery("SELECT 1 FROM tombstones WHERE id = ? LIMIT 1", arrayOf(sessionId))
      .use { cursor -> cursor.moveToFirst() }

  private fun totalBytesLocked(): Long =
    readableDatabase
      .rawQuery(
        "SELECT COALESCE(SUM(bytes), 0) FROM segments WHERE backup_cleared = 0 AND state != ?",
        arrayOf(STATE_DROPPED),
      )
      .use { cursor -> if (cursor.moveToFirst()) cursor.getLong(0) else 0L }

  private fun insertSegmentLocked(sessionId: String, segment: StoredSegment) {
    val values = ContentValues().apply {
      put("session_id", sessionId)
      put("seq", segment.seq)
      put("segment_id", segment.segmentId)
      put("path", segment.path)
      put("sha256", segment.sha256)
      put("bytes", segment.bytes)
      put("mime", segment.mime)
      put("started_wall_iso", segment.startedWallIso)
      if (segment.durationSec != null) put("duration_sec", segment.durationSec)
      put("state", segment.state)
      put("acked", 0)
      put("backup_cleared", 0)
    }
    writableDatabase.insertWithOnConflict("segments", null, values, SQLiteDatabase.CONFLICT_IGNORE)
  }

  private fun markStateLocked(sessionId: String, seq: Long, state: String) {
    writableDatabase.execSQL(
      "UPDATE segments SET state = ? WHERE session_id = ? AND seq = ?",
      arrayOf<Any>(state, sessionId, seq),
    )
  }

  private fun segmentLocked(sessionId: String, seq: Long): StoredSegment? {
    readableDatabase
      .rawQuery(
        "SELECT seq, segment_id, path, sha256, bytes, mime, started_wall_iso, duration_sec, state, acked, backup_cleared " +
          "FROM segments WHERE session_id = ? AND seq = ? LIMIT 1",
        arrayOf(sessionId, seq.toString()),
      )
      .use { cursor -> return if (cursor.moveToFirst()) readSegment(cursor) else null }
  }

  private fun segmentsLocked(sessionId: String): List<StoredSegment> {
    val rows = mutableListOf<StoredSegment>()
    readableDatabase
      .rawQuery(
        "SELECT seq, segment_id, path, sha256, bytes, mime, started_wall_iso, duration_sec, state, acked, backup_cleared " +
          "FROM segments WHERE session_id = ? ORDER BY seq ASC",
        arrayOf(sessionId),
      )
      .use { cursor -> while (cursor.moveToNext()) rows.add(readSegment(cursor)) }
    return rows
  }

  private fun sessionRecordLocked(sessionId: String): StoredSessionRecord? {
    val header = readableDatabase
      .rawQuery(
        "SELECT device_id, captured_at, tz_offset_min, modality, prompt_text, energy_1_10, " +
          "mood_1_5, duration_sec, sync_state, transcript_status, entry_id, backup_verified_at, offloaded_at " +
          "FROM sessions WHERE id = ? LIMIT 1",
        arrayOf(sessionId),
      )
      .use { cursor ->
        if (!cursor.moveToFirst()) return null
        StoredSessionRecord(
          id = sessionId,
          deviceId = cursor.getString(0) ?: "",
          capturedAt = cursor.getString(1) ?: "",
          tzOffsetMin = cursor.getInt(2),
          modality = cursor.getString(3) ?: "video",
          promptText = if (cursor.isNull(4)) null else cursor.getString(4),
          energy1To10 = if (cursor.isNull(5)) null else cursor.getInt(5),
          mood1To5 = if (cursor.isNull(6)) null else cursor.getInt(6),
          durationSec = cursor.getDouble(7),
          segments = emptyList(),
          syncedSeqs = emptyList(),
          clearedSeqs = emptyList(),
          syncState = cursor.getString(8) ?: SYNC_ON_DEVICE,
          transcriptStatus = cursor.getString(9) ?: "pending",
          entryId = if (cursor.isNull(10)) null else cursor.getString(10),
          backupVerifiedAt = if (cursor.isNull(11)) null else cursor.getString(11),
          offloadedAt = if (cursor.isNull(12)) null else cursor.getString(12),
        )
      }
    val rows = segmentsLocked(sessionId)
    return header.copy(
      segments = rows.filter { it.state != STATE_DROPPED },
      syncedSeqs = rows.filter { it.acked && it.state != STATE_DROPPED }.map { it.seq }.sorted(),
      clearedSeqs = rows.filter { it.backupCleared }.map { it.seq }.sorted(),
    )
  }

  private fun readSegment(cursor: Cursor): StoredSegment =
    StoredSegment(
      seq = cursor.getLong(0),
      segmentId = cursor.getString(1),
      path = cursor.getString(2),
      sha256 = cursor.getString(3),
      bytes = cursor.getLong(4),
      mime = cursor.getString(5),
      startedWallIso = cursor.getString(6),
      durationSec = if (cursor.isNull(7)) null else cursor.getDouble(7),
      state = cursor.getString(8),
      acked = cursor.getInt(9) != 0,
      backupCleared = cursor.getInt(10) != 0,
    )
}

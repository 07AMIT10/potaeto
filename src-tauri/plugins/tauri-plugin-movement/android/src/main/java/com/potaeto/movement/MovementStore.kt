package com.potaeto.movement

import android.content.ContentValues
import android.content.Context
import android.database.Cursor
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import android.util.Log

/** One open or finished recording, keyed by the server-side `act_...` id. */
data class StoredSession(
  val id: String,
  val startedWall: Long,
  val startedElapsedNs: Long,
  val state: String,
  val lastSeq: Long,
  val ackedSeq: Long,
  val heartbeat: Long,
  val source: String,
  /** Persisted step total for an automatic session; 0 for tap rows. */
  val steps: Int,
)

/** A raw GNSS fix. `lat`/`lon` are degrees; the server converts to e7 ints. */
data class StoredPoint(
  val seq: Long,
  val tWall: Long,
  val tElapsedNs: Long,
  val lat: Double,
  val lon: Double,
  val ele: Double?,
  val accuracy: Double?,
  val speed: Double?,
)

/** A pause/resume/gap marker in the timeline. */
data class StoredEvent(
  val seq: Long,
  val tWall: Long,
  val kind: String,
  val payload: String,
)

/**
 * Local durability for the movement recorder.
 *
 * The schema is deliberately small: per-second fixes, the session anchor pair
 * (`started_wall`, `started_elapsed_ns`), the upload watermark `acked_seq`, and
 * timeline events. WAL keeps a reader (the uploader) from blocking the 5 s
 * writer, and rows are written in batches while walking so process death at
 * worst loses the last few seconds, never the whole walk.
 *
 * All access goes through one helper instance and is serialised on [lock]:
 * location callbacks arrive on the main thread and the uploader runs on its own
 * executor, and `SQLiteDatabase` is otherwise not safe to use that way.
 */
class MovementStore private constructor(context: Context) :
  SQLiteOpenHelper(context.applicationContext, DB_NAME, null, VERSION) {

  companion object {
    private const val TAG = "PotaetoMovementStore"

    /** A session is recording (or waiting to be resumed). */
    const val STATE_OPEN = "open"

    /** Recording is paused; raw fixes continue and a `pause` event exists. */
    const val STATE_PAUSED = "paused"

    /** Locally finalised, waiting for the uploader. */
    const val STATE_COMPLETE = "complete"

    /** Server session sources; `auto` changes dedupe precedence server-side. */
    const val SOURCE_TAP = "tap"
    const val SOURCE_AUTO = "auto"

    private const val DB_NAME = "movement.db"
    private const val VERSION = 3

    @Volatile
    private var instance: MovementStore? = null

    /** Process-wide helper so WAL and the connection cache stay shared. */
    fun get(context: Context): MovementStore =
      instance ?: synchronized(this) {
        instance ?: MovementStore(context).also { instance = it }
      }
  }

  private val lock = Any()

  init {
    // WAL: the uploader reads chunks while the service keeps appending.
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
          id                 TEXT PRIMARY KEY,
          started_wall       INTEGER NOT NULL,
          started_elapsed_ns INTEGER NOT NULL,
          state              TEXT NOT NULL,
          last_seq           INTEGER NOT NULL DEFAULT -1,
          acked_seq          INTEGER NOT NULL DEFAULT -1,
          heartbeat          INTEGER NOT NULL,
          source             TEXT NOT NULL DEFAULT 'tap',
          steps              INTEGER NOT NULL DEFAULT 0
      )
      """.trimIndent()
    )
    db.execSQL(
      """
      CREATE TABLE IF NOT EXISTS points (
          session_id   TEXT NOT NULL,
          seq          INTEGER NOT NULL,
          t_wall       INTEGER NOT NULL,
          t_elapsed_ns INTEGER NOT NULL,
          lat          REAL NOT NULL,
          lon          REAL NOT NULL,
          ele          REAL,
          accuracy     REAL,
          speed        REAL,
          PRIMARY KEY (session_id, seq)
      )
      """.trimIndent()
    )
    db.execSQL(
      """
      CREATE TABLE IF NOT EXISTS events (
          session_id TEXT NOT NULL,
          seq        INTEGER NOT NULL,
          t_wall     INTEGER NOT NULL,
          kind       TEXT NOT NULL,
          payload    TEXT NOT NULL DEFAULT '{}',
          PRIMARY KEY (session_id, seq)
      )
      """.trimIndent()
    )
    db.execSQL("CREATE INDEX IF NOT EXISTS idx_movement_state ON sessions(state, started_wall)")
  }

  override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
    // v2: automatic sessions must tell the server they are `auto`, because
    // dedupe precedence is tap > import > auto. Older rows were all taps.
    if (oldVersion < 2) {
      db.execSQL("ALTER TABLE sessions ADD COLUMN source TEXT NOT NULL DEFAULT 'tap'")
    }
    // v3: automatic sessions persist their step total so a process restart can
    // resume without losing or double-counting the earlier steps.
    if (oldVersion < 3) {
      db.execSQL("ALTER TABLE sessions ADD COLUMN steps INTEGER NOT NULL DEFAULT 0")
    }
  }

  /**
   * Inserts the session row if it does not exist yet.
   *
   * Called **before** the service asks for location fixes, so a process death
   * between the two still leaves a resumable session anchor behind.
   */
  fun openSession(
    id: String,
    startedWall: Long,
    startedElapsedNs: Long,
    source: String = SOURCE_TAP,
    now: Long = System.currentTimeMillis(),
  ) {
    synchronized(lock) {
      val values = ContentValues().apply {
        put("id", id)
        put("started_wall", startedWall)
        put("started_elapsed_ns", startedElapsedNs)
        put("state", STATE_OPEN)
        put("last_seq", -1L)
        put("acked_seq", -1L)
        put("heartbeat", now)
        put("source", source)
        put("steps", 0)
      }
      writableDatabase.insertWithOnConflict("sessions", null, values, SQLiteDatabase.CONFLICT_IGNORE)
    }
  }

  /** The newest session that has not been finalised, or `null`. */
  fun latestResumable(): StoredSession? {
    synchronized(lock) {
      return querySession(
        "SELECT * FROM sessions WHERE state IN (?, ?) ORDER BY started_wall DESC LIMIT 1",
        arrayOf(STATE_OPEN, STATE_PAUSED),
      )
    }
  }

  fun session(id: String): StoredSession? {
    synchronized(lock) {
      return querySession("SELECT * FROM sessions WHERE id = ? LIMIT 1", arrayOf(id))
    }
  }

  /** Completed sessions still waiting for the server's acknowledgement. */
  fun pendingCompleted(): List<StoredSession> {
    synchronized(lock) {
      val rows = mutableListOf<StoredSession>()
      readableDatabase
        .rawQuery(
          "SELECT * FROM sessions WHERE state = ? ORDER BY started_wall ASC",
          arrayOf(STATE_COMPLETE),
        )
        .use { cursor -> while (cursor.moveToNext()) rows.add(readSession(cursor)) }
      return rows
    }
  }

  /** Next point sequence for a session (0 for a brand new one). */
  fun nextSeq(id: String): Long {
    synchronized(lock) {
      return readableDatabase
        .rawQuery("SELECT COALESCE(MAX(seq), -1) + 1 FROM points WHERE session_id = ?", arrayOf(id))
        .use { cursor -> if (cursor.moveToFirst()) cursor.getLong(0) else 0L }
    }
  }

  /**
   * Appends one batch of fixes in a single transaction and advances the
   * session watermark.
   */
  fun insertPoints(id: String, points: List<StoredPoint>, now: Long = System.currentTimeMillis()) {
    if (points.isEmpty()) return
    synchronized(lock) {
      val db = writableDatabase
      db.beginTransaction()
      try {
        for (point in points) {
          val values = ContentValues().apply {
            put("session_id", id)
            put("seq", point.seq)
            put("t_wall", point.tWall)
            put("t_elapsed_ns", point.tElapsedNs)
            put("lat", point.lat)
            put("lon", point.lon)
            put("ele", point.ele)
            put("accuracy", point.accuracy)
            put("speed", point.speed)
          }
          db.insertWithOnConflict("points", null, values, SQLiteDatabase.CONFLICT_IGNORE)
        }
        db.execSQL(
          "UPDATE sessions SET last_seq = (SELECT COALESCE(MAX(seq), -1) FROM points WHERE session_id = ?), heartbeat = ? WHERE id = ?",
          arrayOf<Any>(id, now, id),
        )
        db.setTransactionSuccessful()
      } finally {
        db.endTransaction()
      }
    }
  }

  /** Reads at most `limit` points starting at `fromSeq`, ordered by seq. */
  fun pointsFrom(id: String, fromSeq: Long, limit: Int): List<StoredPoint> {
    synchronized(lock) {
      val rows = mutableListOf<StoredPoint>()
      readableDatabase
        .rawQuery(
          "SELECT seq, t_wall, t_elapsed_ns, lat, lon, ele, accuracy, speed " +
            "FROM points WHERE session_id = ? AND seq >= ? ORDER BY seq ASC LIMIT ?",
          arrayOf(id, fromSeq.toString(), limit.toString()),
        )
        .use { cursor ->
          while (cursor.moveToNext()) {
            rows.add(
              StoredPoint(
                seq = cursor.getLong(0),
                tWall = cursor.getLong(1),
                tElapsedNs = cursor.getLong(2),
                lat = cursor.getDouble(3),
                lon = cursor.getDouble(4),
                ele = if (cursor.isNull(5)) null else cursor.getDouble(5),
                accuracy = if (cursor.isNull(6)) null else cursor.getDouble(6),
                speed = if (cursor.isNull(7)) null else cursor.getDouble(7),
              )
            )
          }
        }
      return rows
    }
  }

  fun pointCount(id: String): Long {
    synchronized(lock) {
      return readableDatabase
        .rawQuery("SELECT COUNT(*) FROM points WHERE session_id = ?", arrayOf(id))
        .use { cursor -> if (cursor.moveToFirst()) cursor.getLong(0) else 0L }
    }
  }

  /** Wall clock of the newest fix, or `null` when the session has none. */
  fun lastPointWall(id: String): Long? {
    synchronized(lock) {
      return readableDatabase
        .rawQuery("SELECT MAX(t_wall) FROM points WHERE session_id = ?", arrayOf(id))
        .use { cursor ->
          if (cursor.moveToFirst() && !cursor.isNull(0)) cursor.getLong(0) else null
        }
    }
  }

  /** Wall clock of the newest timeline event, or `null` when there is none. */
  fun lastEventWall(id: String): Long? {
    synchronized(lock) {
      return readableDatabase
        .rawQuery("SELECT MAX(t_wall) FROM events WHERE session_id = ?", arrayOf(id))
        .use { cursor ->
          if (cursor.moveToFirst() && !cursor.isNull(0)) cursor.getLong(0) else null
        }
    }
  }

  /** Appends a timeline event and returns its sequence. */
  fun addEvent(
    id: String,
    kind: String,
    payload: String = "{}",
    tWall: Long = System.currentTimeMillis(),
  ): Long {
    synchronized(lock) {
      val db = writableDatabase
      var seq = 0L
      db.beginTransaction()
      try {
        seq = db
          .rawQuery(
            "SELECT COALESCE(MAX(seq), -1) + 1 FROM events WHERE session_id = ?",
            arrayOf(id),
          )
          .use { cursor -> if (cursor.moveToFirst()) cursor.getLong(0) else 0L }
        val values = ContentValues().apply {
          put("session_id", id)
          put("seq", seq)
          put("t_wall", tWall)
          put("kind", kind)
          put("payload", payload)
        }
        db.insertWithOnConflict("events", null, values, SQLiteDatabase.CONFLICT_IGNORE)
        db.execSQL(
          "UPDATE sessions SET heartbeat = ? WHERE id = ?",
          arrayOf<Any>(tWall, id),
        )
        db.setTransactionSuccessful()
      } finally {
        db.endTransaction()
      }
      return seq
    }
  }

  fun events(id: String): List<StoredEvent> {
    synchronized(lock) {
      val rows = mutableListOf<StoredEvent>()
      readableDatabase
        .rawQuery(
          "SELECT seq, t_wall, kind, payload FROM events WHERE session_id = ? ORDER BY seq ASC",
          arrayOf(id),
        )
        .use { cursor ->
          while (cursor.moveToNext()) {
            rows.add(StoredEvent(cursor.getLong(0), cursor.getLong(1), cursor.getString(2), cursor.getString(3)))
          }
        }
      return rows
    }
  }

  /** Writes the state and refreshes the heartbeat in one statement. */
  fun markState(id: String, state: String, now: Long = System.currentTimeMillis()) {
    synchronized(lock) {
      writableDatabase.execSQL(
        "UPDATE sessions SET state = ?, heartbeat = ? WHERE id = ?",
        arrayOf<Any>(state, now, id),
      )
    }
  }

  fun setAckedSeq(id: String, acked: Long) {
    synchronized(lock) {
      writableDatabase.execSQL(
        "UPDATE sessions SET acked_seq = ? WHERE id = ?",
        arrayOf<Any>(acked, id),
      )
    }
  }

  /**
   * Persists the detector's step total for an automatic session.
   *
   * Called on every 30 s heartbeat and again at the end, so a process death
   * resumes at the right count instead of restarting from zero.
   */
  fun updateSteps(id: String, steps: Int) {
    synchronized(lock) {
      writableDatabase.execSQL(
        "UPDATE sessions SET steps = ? WHERE id = ?",
        arrayOf<Any>(steps.coerceAtLeast(0), id),
      )
    }
  }

  /** Drops every local row for an acknowledged session. */
  fun deleteSession(id: String) {
    synchronized(lock) {
      val db = writableDatabase
      db.beginTransaction()
      try {
        db.delete("points", "session_id = ?", arrayOf(id))
        db.delete("events", "session_id = ?", arrayOf(id))
        db.delete("sessions", "id = ?", arrayOf(id))
        db.setTransactionSuccessful()
      } finally {
        db.endTransaction()
      }
      // Claim back the WAL pages of a long walk instead of waiting for a
      // checkpoint on a storage-tight phone.
      runCatching { db.rawQuery("PRAGMA wal_checkpoint(TRUNCATE)", null).close() }
        .onFailure { Log.w(TAG, "wal checkpoint skipped: ${it.javaClass.simpleName}") }
    }
  }

  private fun querySession(sql: String, args: Array<String>): StoredSession? {
    readableDatabase.rawQuery(sql, args).use { cursor ->
      return if (cursor.moveToFirst()) readSession(cursor) else null
    }
  }

  private fun readSession(cursor: Cursor): StoredSession =
    StoredSession(
      id = cursor.getString(cursor.getColumnIndexOrThrow("id")),
      startedWall = cursor.getLong(cursor.getColumnIndexOrThrow("started_wall")),
      startedElapsedNs = cursor.getLong(cursor.getColumnIndexOrThrow("started_elapsed_ns")),
      state = cursor.getString(cursor.getColumnIndexOrThrow("state")),
      lastSeq = cursor.getLong(cursor.getColumnIndexOrThrow("last_seq")),
      ackedSeq = cursor.getLong(cursor.getColumnIndexOrThrow("acked_seq")),
      heartbeat = cursor.getLong(cursor.getColumnIndexOrThrow("heartbeat")),
      source = cursor.getString(cursor.getColumnIndexOrThrow("source")),
      steps = cursor.getInt(cursor.getColumnIndexOrThrow("steps")),
    )
}

package com.potaeto.journal

import android.app.Activity
import android.util.Log
import android.webkit.WebView
import app.tauri.annotation.Command
import app.tauri.annotation.InvokeArg
import app.tauri.annotation.TauriPlugin
import app.tauri.plugin.Invoke
import app.tauri.plugin.Plugin

/** Name of the plugin event used by `addPluginListener('journal', 'recover')`. */
const val JOURNAL_RECOVER_EVENT = "recover"

/** Payload of `plugin:journal|configure`. */
@InvokeArg
class ConfigureArgs {
  var baseUrl: String = ""
  var token: String = ""
}

/** Payload of `plugin:journal|create_session` (merged `CreateJournalSessionMeta`). */
@InvokeArg
class CreateSessionArgs {
  var id: String = ""
  var deviceId: String = ""
  var capturedAt: String = ""
  var tzOffsetMin: Int? = null
  var modality: String? = null
  var promptText: String? = null
  var syncState: String? = null
}

/**
 * Payload of `plugin:journal|update_session` (merged `JournalSessionPatch`).
 * Nullable patch fields carry explicit present-flags from the JS bridge so
 * "set null" (clear prompt/energy/mood/entryId) differs from "absent".
 */
@InvokeArg
class UpdateSessionArgs {
  var id: String = ""
  var deviceId: String? = null
  var capturedAt: String? = null
  var tzOffsetMin: Int? = null
  var modality: String? = null
  var promptText: String? = null
  var hasPromptText: Boolean = false
  var energy1To10: Int? = null
  var hasEnergy1To10: Boolean = false
  var mood1To5: Int? = null
  var hasMood1To5: Boolean = false
  var durationSec: Double? = null
  var syncState: String? = null
  var transcriptStatus: String? = null
  var entryId: String? = null
  var hasEntryId: Boolean = false
}

/** Payload of `plugin:journal|seal_segment`. */
@InvokeArg
class SealSegmentArgs {
  var sessionId: String = ""
  var seq: Long = 0L
  var segmentId: String = ""
  var fileName: String = ""
  var mime: String = ""
  var startedWallIso: String = ""
  var durationSec: Double? = null
  /** Segment bytes as unsigned byte values (0..255) in arrival order. */
  var bytes: List<Int> = emptyList()
}

/** Payload of `mark_acked` / `clear_backed_up`. */
@InvokeArg
class SeqsArgs {
  var sessionId: String = ""
  var seqs: List<Long> = emptyList()
}

/** Payload of `get_session` / `delete_session` / `export_session`. */
@InvokeArg
class SessionArgs {
  var sessionId: String = ""
}

/** Payload of `get_segment`. */
@InvokeArg
class GetSegmentArgs {
  var sessionId: String = ""
  var seq: Long = 0L
}

/** Payload of `schedule_reminder`. */
@InvokeArg
class ScheduleReminderArgs {
  var hour: Int = 0
  var minute: Int = 0
  var timezone: String = ""
}

/** Reply of `configure`. The token is never echoed back. */
class ConfigureResult(var configured: Boolean = true)

/** Reply of `seal_segment`. Property names are the JSON keys. */
class SealedSegmentResult(
  var sha256: String = "",
  var bytes: Long = 0L,
  var path: String = "",
)

/**
 * One segment row on the wire: merged `JournalSegmentMeta` fields plus the
 * native store extras the bridge normalizer uses for watermarks.
 */
class SegmentRecord(
  var seq: Long = 0L,
  var segmentId: String = "",
  var startedWallIso: String = "",
  var mime: String = "",
  var bytes: Long = 0L,
  var durationSec: Double? = null,
  var sha256: String = "",
  var path: String = "",
  var state: String = "",
  var acked: Boolean = false,
  var backupCleared: Boolean = false,
)

/** One session on the wire; field-for-field with merged `JournalSessionRecord`. */
class SessionRecord(
  var id: String = "",
  var deviceId: String = "",
  var capturedAt: String = "",
  var tzOffsetMin: Int = 0,
  var modality: String = "",
  var promptText: String? = null,
  var energy1To10: Int? = null,
  var mood1To5: Int? = null,
  var durationSec: Double = 0.0,
  var segments: List<SegmentRecord> = emptyList(),
  var syncedSeqs: List<Long> = emptyList(),
  var clearedSeqs: List<Long> = emptyList(),
  var syncState: String = "",
  var transcriptStatus: String = "",
  var entryId: String? = null,
  var backupVerifiedAt: String? = null,
  var offloadedAt: String? = null,
)

/** Reply of `recover`. */
class RecoverResult(
  var adopted: Int = 0,
  var dropped: Int = 0,
  var partial: Int = 0,
)

/** Payload pushed on the `recover` event at `load()`: counts + pending signal. */
class RecoverEvent(
  var adopted: Int = 0,
  var dropped: Int = 0,
  var partial: Int = 0,
  var pendingSessions: Int = 0,
)

/** Reply of `export_session`. */
class ExportResult(var path: String = "")

/** Reply of `get_segment`: raw bytes (0..255 values) + container mime. */
class SegmentBytesResult(
  var bytes: List<Int> = emptyList(),
  var mime: String = "",
)

/** Reply of the ack/clear/delete/reminder mutators. */
class AckResult(
  var sessionId: String = "",
  var updated: Int = 0,
)

/**
 * Tauri plugin entry point. The Rust bridge (`register_android_plugin`)
 * instantiates it with the host activity and forwards every
 * `plugin:journal|*` invocation here.
 *
 * `load()` runs the recovery scan (spec §6.1) and pushes the counts plus a
 * pending-sync signal on the `recover` event. A JS subscriber that registers
 * after `load()` replays the outcome by calling `recover()` through the
 * bridge fallback (`subscribeJournalRecover`), so no event is ever lost.
 */
@TauriPlugin
class JournalPlugin(private val activity: Activity) : Plugin(activity) {

  companion object {
    private const val TAG = "PotaetoJournalPlugin"

    @Volatile
    private var instance: JournalPlugin? = null

    /** Pushes recovery counts + pending signal to every JS listener. */
    @JvmStatic
    fun emitRecover(event: RecoverEvent) {
      instance?.triggerObject(JOURNAL_RECOVER_EVENT, event)
    }
  }

  override fun load(webView: WebView) {
    instance = this
    super.load(webView)
    runCatching {
      val store = JournalStore.get(activity)
      val counts = store.recover()
      emitRecover(
        RecoverEvent(
          adopted = counts.adopted,
          dropped = counts.dropped,
          partial = counts.partial,
          pendingSessions = store.pendingSessionCount(),
        ),
      )
      Log.i(TAG, "$MARKER load recovery done pending=${store.pendingSessionCount()}")
    }.onFailure {
      Log.w(TAG, "$MARKER load recovery failed: ${it.javaClass.simpleName}")
    }
  }

  override fun onDestroy() {
    if (instance === this) {
      instance = null
    }
    super.onDestroy()
  }

  private fun respond(invoke: Invoke, block: () -> Any) {
    runCatching { invoke.resolveObject(block()) }
      .onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  private fun rejectVaultFull(invoke: Invoke, error: VaultFullException) {
    // Fixed wire string the JS bridge maps to JournalVaultFullError; the byte
    // count is the only payload and carries no identifiers.
    invoke.reject("vault_full:${error.currentBytes}")
  }

  /** Validates and persists the core URL + device token for later sync. */
  @Command
  fun configure(invoke: Invoke) {
    runCatching {
      val args = invoke.parseArgs(ConfigureArgs::class.java)
      JournalConfig(activity).save(args.baseUrl, args.token)
      invoke.resolveObject(ConfigureResult(configured = true))
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  /** Seeds a session manifest (idempotent; refuses tombstoned ids). */
  @Command
  fun createSession(invoke: Invoke) {
    runCatching {
      val args = invoke.parseArgs(CreateSessionArgs::class.java)
      val record = JournalStore.get(activity).createSession(
        CreateSessionMeta(
          id = args.id,
          deviceId = args.deviceId,
          capturedAt = args.capturedAt,
          tzOffsetMin = args.tzOffsetMin,
          modality = args.modality,
          promptText = args.promptText,
          syncState = args.syncState,
        ),
      )
      invoke.resolveObject(toWire(record))
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  /** Patches display metadata; rejects fixed not-found for unknown sessions. */
  @Command
  fun updateSession(invoke: Invoke) {
    runCatching {
      val args = invoke.parseArgs(UpdateSessionArgs::class.java)
      val record = JournalStore.get(activity).updateSession(
        args.id,
        SessionPatch(
          deviceId = args.deviceId,
          capturedAt = args.capturedAt,
          tzOffsetMin = args.tzOffsetMin,
          modality = args.modality,
          promptText = args.promptText,
          hasPromptText = args.hasPromptText,
          energy1To10 = args.energy1To10,
          hasEnergy1To10 = args.hasEnergy1To10,
          mood1To5 = args.mood1To5,
          hasMood1To5 = args.hasMood1To5,
          durationSec = args.durationSec,
          syncState = args.syncState,
          transcriptStatus = args.transcriptStatus,
          entryId = args.entryId,
          hasEntryId = args.hasEntryId,
        ),
      )
      if (record == null) invoke.reject("journal: session not found")
      else invoke.resolveObject(toWire(record))
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  /**
   * Seals one segment blob into the vault: `.part` write, fsync, streaming
   * SHA-256, rename to `seg-NNN.seg`, manifest row — owned by [JournalStore].
   */
  @Command
  fun sealSegment(invoke: Invoke) {
    runCatching {
      val args = invoke.parseArgs(SealSegmentArgs::class.java)
      val bytes = ByteArray(args.bytes.size) { (args.bytes[it].toInt() and 0xff).toByte() }
      val segment = JournalStore.get(activity).sealSegment(
        sessionId = args.sessionId,
        seq = args.seq,
        segmentId = args.segmentId,
        fileName = args.fileName,
        mime = args.mime,
        startedWallIso = args.startedWallIso,
        durationSec = args.durationSec,
        bytes = bytes,
      )
      invoke.resolveObject(
        SealedSegmentResult(sha256 = segment.sha256, bytes = segment.bytes, path = segment.path),
      )
    }.onFailure { error ->
      if (error is VaultFullException) rejectVaultFull(invoke, error)
      else invoke.reject(error.message ?: error.toString())
    }
  }

  @Command
  fun listSessions(invoke: Invoke) = respond(invoke) {
    JournalStore.get(activity).listSessions().map { toWire(it) }
  }

  @Command
  fun getSession(invoke: Invoke) {
    runCatching {
      val args = invoke.parseArgs(SessionArgs::class.java)
      val record = JournalStore.get(activity).getSession(args.sessionId)
      if (record == null) {
        // Fixed string the JS bridge maps to a null session.
        invoke.reject("journal: session not found")
      } else {
        invoke.resolveObject(toWire(record))
      }
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  /**
   * Reads one segment's device-copy bytes for upload. Rejects with the fixed
   * not-found string when the segment is unknown/dropped/cleared/missing.
   */
  @Command
  fun getSegment(invoke: Invoke) {
    runCatching {
      val args = invoke.parseArgs(GetSegmentArgs::class.java)
      val store = JournalStore.get(activity)
      val bytes = store.getSegmentBytes(args.sessionId, args.seq)
      val mime = store.segments(args.sessionId).firstOrNull { it.seq == args.seq }?.mime ?: ""
      if (bytes == null) {
        invoke.reject("journal: segment not found")
      } else {
        invoke.resolveObject(
          SegmentBytesResult(bytes = bytes.map { it.toInt() and 0xff }, mime = mime),
        )
      }
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  @Command
  fun listTombstones(invoke: Invoke) = respond(invoke) {
    JournalStore.get(activity).listTombstones()
  }

  @Command
  fun markAcked(invoke: Invoke) {
    runCatching {
      val args = invoke.parseArgs(SeqsArgs::class.java)
      val updated = JournalStore.get(activity).markAcked(args.sessionId, args.seqs)
      invoke.resolveObject(AckResult(sessionId = args.sessionId, updated = updated))
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  @Command
  fun clearBackedUp(invoke: Invoke) {
    runCatching {
      val args = invoke.parseArgs(SeqsArgs::class.java)
      val cleared = JournalStore.get(activity).clearBackedUp(args.sessionId, args.seqs)
      invoke.resolveObject(AckResult(sessionId = args.sessionId, updated = cleared))
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  @Command
  fun deleteSession(invoke: Invoke) {
    runCatching {
      val args = invoke.parseArgs(SessionArgs::class.java)
      JournalStore.get(activity).deleteSession(args.sessionId)
      invoke.resolveObject(AckResult(sessionId = args.sessionId, updated = 1))
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  @Command
  fun recover(invoke: Invoke) = respond(invoke) {
    val counts = JournalStore.get(activity).recover()
    RecoverResult(adopted = counts.adopted, dropped = counts.dropped, partial = counts.partial)
  }

  @Command
  fun exportSession(invoke: Invoke) {
    runCatching {
      val args = invoke.parseArgs(SessionArgs::class.java)
      invoke.resolveObject(ExportResult(path = JournalStore.get(activity).exportSession(args.sessionId)))
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  @Command
  fun scheduleReminder(invoke: Invoke) {
    runCatching {
      val args = invoke.parseArgs(ScheduleReminderArgs::class.java)
      require(args.hour in 0..23) { "journal: reminder hour must be 0..23" }
      require(args.minute in 0..59) { "journal: reminder minute must be 0..59" }
      require(args.timezone.isNotBlank()) { "journal: reminder timezone must not be blank" }
      JournalPrefs.setReminder(activity, args.hour, args.minute, args.timezone)
      JournalReminder.schedule(activity, args.hour, args.minute, args.timezone)
      invoke.resolveObject(AckResult(updated = 1))
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  @Command
  fun cancelReminder(invoke: Invoke) {
    runCatching {
      JournalPrefs.clearReminder(activity)
      JournalReminder.cancel(activity)
      invoke.resolveObject(AckResult(updated = 1))
    }.onFailure { invoke.reject(it.message ?: it.toString()) }
  }

  private fun toWire(record: StoredSessionRecord): SessionRecord = SessionRecord(
    id = record.id,
    deviceId = record.deviceId,
    capturedAt = record.capturedAt,
    tzOffsetMin = record.tzOffsetMin,
    modality = record.modality,
    promptText = record.promptText,
    energy1To10 = record.energy1To10,
    mood1To5 = record.mood1To5,
    durationSec = record.durationSec,
    segments = record.segments.map { segment ->
      SegmentRecord(
        seq = segment.seq,
        segmentId = segment.segmentId,
        startedWallIso = segment.startedWallIso,
        mime = segment.mime,
        bytes = segment.bytes,
        durationSec = segment.durationSec,
        sha256 = segment.sha256,
        path = segment.path,
        state = segment.state,
        acked = segment.acked,
        backupCleared = segment.backupCleared,
      )
    },
    syncedSeqs = record.syncedSeqs,
    clearedSeqs = record.clearedSeqs,
    syncState = record.syncState,
    transcriptStatus = record.transcriptStatus,
    entryId = record.entryId,
    backupVerifiedAt = record.backupVerifiedAt,
    offloadedAt = record.offloadedAt,
  )
}

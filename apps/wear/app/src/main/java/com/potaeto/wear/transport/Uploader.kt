package com.potaeto.wear.transport

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.PowerManager
import android.os.SystemClock
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import com.potaeto.wear.R
import com.potaeto.wear.acquisition.CollectionService
import com.potaeto.wear.acquisition.CollectionState
import com.potaeto.wear.acquisition.Collector
import com.potaeto.wear.actuators.HapticController
import com.potaeto.wear.core.AppVersion
import com.potaeto.wear.core.ClockHealth
import com.potaeto.wear.core.HttpApiException
import com.potaeto.wear.core.UploadClient
import com.potaeto.wear.storage.SessionStore
import com.potaeto.wear.ui.PromptActivity
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.CopyOnWriteArraySet
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

data class UploadSummary(
    val uploadedChunks: Int,
    val failedChunks: Int,
    val remainingChunks: Int,
    val error: String? = null,
    val uploadedNotes: Int = 0,
    val failedNotes: Int = 0,
    val remainingNotes: Int = 0,
    val wifiWasPoweredByUs: Boolean = false,
)

enum class SyncStage {
    WIFI_ON,
    SYNCING,
    DONE,
    ERROR,
}

data class SyncProgress(
    val stage: SyncStage,
    val chunksTotal: Int = 0,
    val chunksDone: Int = 0,
    val notesTotal: Int = 0,
    val notesDone: Int = 0,
    val wifiWasPoweredByUs: Boolean = false,
    val summary: UploadSummary? = null,
    val wifiRestoreFailed: Boolean = false,
)

enum class SessionSyncAction { NONE, COMPLETE, ANALYZE }

/**
 * Result of validating one server [set_config] command. Pure so it can be unit tested;
 * [Uploader.pollAndExecuteCommands] only applies non-null fields.
 */
data class ConfigUpdatePlan(
    val syncMinutes: Int? = null,
    val ppgBurstMinutes: Int? = null,
    val ecoStoreAndForward: Boolean? = null,
    val activePollEnabled: Boolean? = null,
    val hapticsMuted: Boolean? = null,
    val profile: String? = null,
    val syncIntervalChanged: Boolean = false,
    val ppgIntervalChanged: Boolean = false,
    val applied: List<String> = emptyList(),
    val deferred: List<String> = emptyList(),
) {
    fun summary(): String =
        "config_updated(applied=${applied.joinToString(",").ifEmpty { "-" }};" +
            "deferred=${deferred.joinToString(",").ifEmpty { "-" }})"
}

/**
 * Pure classification of one fetched desired config against the applied one:
 * live keys move into [effective] now, restart keys diff into [pending].
 */
data class ConfigApplyPlan(
    val effective: WatchConfig,
    val pending: WatchConfig?,
    val appliedKeys: List<String>,
    val deferredKeys: List<KeyRejection>,
    val rejectedKeys: List<KeyRejection>,
    val clampedKeys: List<KeyRejection>,
    val ignoredKeys: List<String>,
    val ackStatus: String,
)

object Uploader {

    private const val TAG = "PotaetoWearUpload"
    private const val WORK_NAME = "potaeto_wear_upload"
    private const val COMMAND_POLL_MIN_INTERVAL_MS = 5 * 60_000L
    private const val SYNC_WAKELOCK_MS = 120_000L

    private val executor = Executors.newSingleThreadExecutor { r ->
        Thread(r, "potaeto-wear-upload").apply { isDaemon = true }
    }

    /** Process-wide gate: all entry points coalesce into one upload at a time. */
    private val inFlight = AtomicBoolean(false)

    /**
     * Set when an interactive prompt-mode shortcut coalesces onto a background
     * upload that was started with auto-restore policy; the live Wi-Fi session is
     * upgraded to keep Wi-Fi open for the prompt.
     */
    @Volatile
    private var pendingKeepWifiOpenRequest = false

    private val syncListeners = CopyOnWriteArraySet<(SyncProgress) -> Unit>()

    @Volatile
    private var lastProgress: SyncProgress? = null

    fun isSyncInFlight(): Boolean = inFlight.get()

    /** Clears a queued prompt-mode keep-open request when its UI is dismissed early. */
    fun cancelPendingKeepWifiOpen() {
        pendingKeepWifiOpenRequest = false
    }

    fun addSyncListener(listener: (SyncProgress) -> Unit) {
        syncListeners.add(listener)
        lastProgress?.let { if (inFlight.get()) listener(it) }
    }

    fun removeSyncListener(listener: (SyncProgress) -> Unit) {
        syncListeners.remove(listener)
    }

    private fun emitProgress(progress: SyncProgress) {
        lastProgress = progress
        for (listener in syncListeners) {
            runCatching { listener(progress) }
        }
    }

    fun enqueue(context: Context, forceRadio: Boolean = false) {
        val appContext = context.applicationContext
        if (!inFlight.compareAndSet(false, true)) {
            scheduleWorker(appContext)
            return
        }
        pendingKeepWifiOpenRequest = false
        executor.execute {
            val summary = try {
                uploadPendingLocked(appContext, forceRadio)
            } finally {
                pendingKeepWifiOpenRequest = false
                inFlight.set(false)
            }
            if (shouldScheduleRetry(summary)) {
                scheduleWorker(appContext)
            } else {
                WorkManager.getInstance(appContext).cancelUniqueWork(WORK_NAME)
            }
        }
    }

    /**
     * Interactive 1-click button sync entry point used by [com.potaeto.wear.ui.SyncShortcutActivity].
     * Coalesces double-presses onto the active [inFlight] run so only one radio
     * session ever opens; listeners receive live [SyncProgress] updates.
     *
     * If a background run (auto-restore policy) is already in flight when the
     * prompt-mode shortcut is pressed, its Wi-Fi session is upgraded to keep
     * Wi-Fi open so the user still gets the [KEEP_ON / OFF NOW] prompt.
     */
    fun enqueueInteractive(context: Context, keepWifiSessionOpen: Boolean) {
        val appContext = context.applicationContext
        if (!inFlight.compareAndSet(false, true)) {
            if (keepWifiSessionOpen) {
                pendingKeepWifiOpenRequest = true
                WifiRequester.upgradeActiveSessionToKeepOpen()
            }
            lastProgress?.let { emitProgress(it) }
            return
        }
        pendingKeepWifiOpenRequest = false
        executor.execute {
            val summary = try {
                uploadPendingLocked(
                    appContext = appContext,
                    forceRadio = true,
                    keepWifiSessionOpen = keepWifiSessionOpen,
                    flushLiveCollector = true,
                )
            } finally {
                pendingKeepWifiOpenRequest = false
                inFlight.set(false)
            }
            if (shouldScheduleRetry(summary)) {
                scheduleWorker(appContext)
            } else {
                WorkManager.getInstance(appContext).cancelUniqueWork(WORK_NAME)
            }
        }
    }

    private fun shouldScheduleRetry(summary: UploadSummary): Boolean =
        summary.error != "re-pair_needed" &&
            summary.error != "not_paired" &&
            (summary.failedChunks > 0 ||
                summary.remainingChunks > 0 ||
                summary.failedNotes > 0 ||
                summary.remainingNotes > 0)

    fun scheduleWorker(context: Context) {
        // Use NOT_REQUIRED so unvalidated Wi-Fi (e.g. after a Wear OS 2 RTC reset
        // without the phone companion app) never blocks LAN uploads; WifiRequester
        // handles bringing Wi-Fi up and tearing it down cleanly.
        val constraints = Constraints.Builder()
            .setRequiredNetworkType(NetworkType.NOT_REQUIRED)
            .build()
        val request = OneTimeWorkRequestBuilder<UploadWorker>()
            .setConstraints(constraints)
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.SECONDS)
            .build()
        WorkManager.getInstance(context.applicationContext)
            .enqueueUniqueWork(WORK_NAME, ExistingWorkPolicy.KEEP, request)
    }

    fun uploadPending(context: Context, forceRadio: Boolean = false): UploadSummary {
        val appContext = context.applicationContext
        if (!inFlight.compareAndSet(false, true)) {
            val remaining = SessionStore(appContext).pendingChunkCount(SessionStore.activeSessionId)
            return UploadSummary(0, 0, remaining, null)
        }
        return try {
            uploadPendingLocked(appContext, forceRadio)
        } finally {
            pendingKeepWifiOpenRequest = false
            inFlight.set(false)
        }
    }

    private fun uploadPendingLocked(
        appContext: Context,
        forceRadio: Boolean = false,
        keepWifiSessionOpen: Boolean = false,
        flushLiveCollector: Boolean = false,
    ): UploadSummary {
        val pm = appContext.getSystemService(Context.POWER_SERVICE) as? PowerManager
        val wakeLock = pm?.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "PotaetoWear:Uploader")?.apply {
            setReferenceCounted(false)
            acquire(SYNC_WAKELOCK_MS)
        }
        try {
            return uploadPendingWithWakeLock(
                appContext = appContext,
                forceRadio = forceRadio,
                keepWifiSessionOpen = keepWifiSessionOpen,
                flushLiveCollector = flushLiveCollector,
            )
        } finally {
            if (wakeLock != null && wakeLock.isHeld) {
                runCatching { wakeLock.release() }
            }
        }
    }

    private fun uploadPendingWithWakeLock(
        appContext: Context,
        forceRadio: Boolean,
        keepWifiSessionOpen: Boolean,
        flushLiveCollector: Boolean,
    ): UploadSummary {
        val prefs = Prefs(appContext)
        val store = SessionStore(appContext)
        val audioQueue = AudioQueue(appContext)
        audioQueue.cleanOrphans()

        if (flushLiveCollector && CollectionState.snapshot.active) {
            runCatching { Collector.activeInstance?.flushAndDrain(sealChunks = true) }
        }

        // Use the writer's own process-wide id, never the UI snapshot: the snapshot is
        // published after the manifest is saved, which races recovery/pruning.
        val liveId = SessionStore.activeSessionId
        store.recoverStaleSessions(liveId)

        val baseUrl = prefs.baseUrl
        val token = TokenVault(appContext).loadToken()

        if (baseUrl.isNullOrBlank() || token.isNullOrBlank()) {
            val remaining = store.pendingChunkCount(liveId)
            val remainingNotes = audioQueue.pendingCount()
            val summary = UploadSummary(
                uploadedChunks = 0,
                failedChunks = 0,
                remainingChunks = remaining,
                error = "not_paired",
                remainingNotes = remainingNotes,
            )
            val nowUtc = prefs.resolveClockNow(
                System.currentTimeMillis(),
                SystemClock.elapsedRealtime(),
                ClockHealth.bootCount(appContext),
            ).utcMs
            // Persist first: the CollectionState update below wakes the UI, which reads it.
            recordSyncResult(prefs, summary, nowUtc)
            CollectionState.update {
                it.copy(
                    pendingChunks = remaining,
                    uploadState = if (remaining > 0) "unpaired ($remaining queued)" else "unpaired",
                )
            }
            emitProgress(SyncProgress(SyncStage.ERROR, chunksTotal = remaining, notesTotal = remainingNotes, summary = summary))
            return summary
        }

        val pendingSessions = store.listPendingSessions(liveId)
        val pendingAudio = audioQueue.listPending()
        val totalChunks = pendingSessions.sumOf { it.pendingChunks.size }
        val totalNotes = pendingAudio.size
        val bootCount = ClockHealth.bootCount(appContext)
        val nowClockMs = prefs.resolveClockNow(
            System.currentTimeMillis(),
            SystemClock.elapsedRealtime(),
            bootCount,
        ).utcMs
        // Manual SYNC NOW / manual poll always opens the radio (the old skip
        // silently swallowed the user's tap when nothing was queued).
        val commandPollDue = forceRadio ||
            prefs.cfgPendingAckJson.isNotBlank() ||
            nowClockMs - prefs.lastCommandPollUtcMs >= COMMAND_POLL_MIN_INTERVAL_MS

        // Do not power up Wi-Fi (and pay the 12s wait) for a sync with nothing to send
        // and no command poll due.
        if (pendingSessions.isEmpty() && pendingAudio.isEmpty() && !commandPollDue) {
            val summary = UploadSummary(0, 0, 0, null)
            recordSyncResult(prefs, summary, nowClockMs)
            CollectionState.update { it.copy(pendingChunks = 0, uploadState = "synced") }
            emitProgress(SyncProgress(SyncStage.DONE, summary = summary))
            return summary
        }

        CollectionState.update {
            it.copy(
                pendingChunks = store.pendingChunkCount(liveId),
                uploadState = if (pendingSessions.isEmpty() && pendingAudio.isEmpty()) "polling" else "uploading",
            )
        }
        emitProgress(
            SyncProgress(
                stage = SyncStage.WIFI_ON,
                chunksTotal = totalChunks,
                notesTotal = totalNotes,
            ),
        )

        var uploaded = 0
        var failed = 0
        var uploadedNotes = 0
        var failedNotes = 0
        var wifiWasPoweredByUs = false
        var lastErr: String? = null

        val keepPolicy = if (keepWifiSessionOpen || pendingKeepWifiOpenRequest) {
            WifiKeepPolicy.KEEP_ON_IF_OPENED
        } else {
            WifiKeepPolicy.RESTORE_PREVIOUS
        }

        try {
            WifiRequester.withSyncSession(appContext, baseUrl, keepPolicy = keepPolicy) { session ->
                // A coalesced interactive prompt may have arrived after keepPolicy was
                // chosen but before the Wi-Fi session registered: upgrade it now.
                if (pendingKeepWifiOpenRequest) {
                    WifiRequester.upgradeActiveSessionToKeepOpen()
                }
                wifiWasPoweredByUs = session.wasPoweredByUs
                emitProgress(
                    SyncProgress(
                        stage = SyncStage.SYNCING,
                        chunksTotal = totalChunks,
                        chunksDone = 0,
                        notesTotal = totalNotes,
                        notesDone = 0,
                        wifiWasPoweredByUs = wifiWasPoweredByUs,
                    ),
                )

                val client = UploadClient(
                    baseUrl = baseUrl,
                    token = token,
                    opener = session.opener,
                    onServerTimeMs = { serverMs ->
                        prefs.recordServerTime(serverMs, SystemClock.elapsedRealtime(), bootCount)
                    },
                )

                for (pending in pendingSessions) {
                    var manifest = pending.manifest
                    if (!manifest.registeredOnServer) {
                        var registered = false
                        try {
                            client.registerSession(manifest)
                            registered = true
                        } catch (httpErr: HttpApiException) {
                            // 409 = session already known server-side with drifted
                            // descriptive metadata (e.g. burst-patched streams after
                            // an app update). If it exists for us, chunks can flow.
                            val exists = httpErr.status == 409 &&
                                runCatching { client.getSession(manifest.sessionId) }.isSuccess
                            if (registerConflictRecoverable(httpErr.status, exists)) {
                                Log.w(TAG, "register conflict but session exists; continuing")
                                registered = true
                            } else {
                                if (httpErr.status == 401 || httpErr.status == 403) throw httpErr
                                failed += 1
                                lastErr = "HTTP ${httpErr.status}"
                                Log.w(TAG, "register failed for ${manifest.sessionId}: HTTP ${httpErr.status}; skipping session this round")
                                continue
                            }
                        }
                        if (registered) {
                            manifest = manifest.copy(registeredOnServer = true)
                            store.saveManifest(manifest)
                        }
                    }
                    var uploadedForSess = 0
                    for ((meta, gzFile) in pending.pendingChunks) {
                        // The file may have been pruned or rotated away since listing.
                        if (!gzFile.exists()) continue
                        try {
                            client.putChunk(meta, gzFile)
                            store.markChunkUploaded(meta)
                            uploaded += 1
                            uploadedForSess += 1
                        } catch (httpErr: HttpApiException) {
                            if (shouldDropRejectedChunk(httpErr.status)) {
                                // Server already sealed/forgot this session; keep the queue drainable.
                                Log.w(TAG, "dropping rejected chunk: HTTP ${httpErr.status}")
                                store.markChunkUploaded(meta)
                                continue
                            }
                            failed += 1
                            lastErr = "HTTP ${httpErr.status}"
                            if (httpErr.status == 401 || httpErr.status == 403) {
                                throw httpErr
                            }
                        }
                        emitProgress(
                            SyncProgress(
                                stage = SyncStage.SYNCING,
                                chunksTotal = totalChunks,
                                chunksDone = uploaded,
                                notesTotal = totalNotes,
                                notesDone = uploadedNotes,
                                wifiWasPoweredByUs = wifiWasPoweredByUs,
                            ),
                        )
                    }
                    val remainingInSess = store.loadChunkMetas(manifest.sessionId).count { !it.uploaded }
                    when (decideSessionSyncAction(manifest.status, remainingInSess, manifest.completedOnServer, uploadedForSess)) {
                        SessionSyncAction.COMPLETE -> {
                            try {
                                client.completeSession(manifest)
                            } catch (httpErr: HttpApiException) {
                                // Already sealed on the server (409) is a success for us.
                                if (httpErr.status != 409) throw httpErr
                            }
                            manifest = manifest.copy(completedOnServer = true)
                            store.saveManifest(manifest)
                            store.pruneUploadedSession(manifest.sessionId)
                        }
                        SessionSyncAction.ANALYZE -> {
                            // Trigger server-side heavy DSP analytics refresh for live continuous sessions.
                            runCatching { client.analyzeSession(manifest.sessionId) }
                        }
                        SessionSyncAction.NONE -> Unit
                    }
                }

                // Drain queued offline audio clips over the exact same WifiSession.
                // Audio failures never abort chunk progress (unless 401/403).
                for (clip in pendingAudio) {
                    if (!clip.wavFile.exists()) continue
                    val noteOutcome = uploadQueuedAudioClip(client, audioQueue, clip)
                    when (noteOutcome) {
                        AudioUploadOutcome.UPLOADED -> uploadedNotes += 1
                        AudioUploadOutcome.AUTH_ERROR -> throw HttpApiException(401, "HTTP 401")
                        AudioUploadOutcome.FAILED -> failedNotes += 1
                    }
                    emitProgress(
                        SyncProgress(
                            stage = SyncStage.SYNCING,
                            chunksTotal = totalChunks,
                            chunksDone = uploaded,
                            notesTotal = totalNotes,
                            notesDone = uploadedNotes,
                            wifiWasPoweredByUs = wifiWasPoweredByUs,
                        ),
                    )
                }

                // Config pull + ack and command poll ride the same WifiSession after
                // data upload so a single radio window covers the whole sync pass.
                if (pendingSessions.isNotEmpty() || pendingAudio.isNotEmpty() || commandPollDue) {
                    runCatching { fetchAndApplyConfig(appContext, prefs, client) }
                    runCatching { pollAndExecuteCommands(appContext, prefs, client) }
                }
            }
        } catch (httpErr: HttpApiException) {
            lastErr = if (httpErr.status == 401 || httpErr.status == 403) "re-pair_needed" else "HTTP ${httpErr.status}"
            Log.w(TAG, "upload halted: status=${httpErr.status}")
        } catch (err: WifiUnavailableException) {
            // Honest typed failure (wifi_off / wifi_airplane / wifi_powersave /
            // wifi_unavailable) instead of a generic timeout via the BT proxy.
            lastErr = err.reason
            Log.w(TAG, "upload halted: ${err.reason}")
        } catch (err: Exception) {
            lastErr = err.javaClass.simpleName
            Log.w(TAG, "upload failed: ${err.javaClass.simpleName}")
        }

        val wifiRestoreFailed = WifiRequester.lastRestoreFailed()
        val effectiveWifiPoweredByUs = wifiWasPoweredByUs || wifiRestoreFailed
        val remaining = store.pendingChunkCount(SessionStore.activeSessionId)
        val remainingNotes = audioQueue.pendingCount()
        val finishedUtcMs = prefs.resolveClockNow(
            System.currentTimeMillis(),
            SystemClock.elapsedRealtime(),
            bootCount,
        ).utcMs
        if (lastErr == null && shouldMarkSyncComplete(failed, remaining, failedNotes, remainingNotes)) {
            // The watch face shows "Synced Nm ago" from this timestamp: never advance it
            // when chunks or voice notes failed or are still queued.
            prefs.lastSyncUtcMs = finishedUtcMs
        }
        val summary = UploadSummary(
            uploadedChunks = uploaded,
            failedChunks = failed,
            remainingChunks = remaining,
            error = lastErr,
            uploadedNotes = uploadedNotes,
            failedNotes = failedNotes,
            remainingNotes = remainingNotes,
            wifiWasPoweredByUs = effectiveWifiPoweredByUs,
        )
        // Persist first: the CollectionState update below wakes the UI, which reads it.
        recordSyncResult(prefs, summary, finishedUtcMs)
        CollectionState.update {
            it.copy(
                pendingChunks = remaining,
                uploadState = when {
                    lastErr == "re-pair_needed" -> "re-pair needed"
                    remaining > 0 -> "queued ($remaining)"
                    remainingNotes > 0 -> "notes queued ($remainingNotes)"
                    else -> "synced"
                },
                lastError = lastErr,
            )
        }
        emitProgress(
            SyncProgress(
                stage = if (lastErr != null) SyncStage.ERROR else SyncStage.DONE,
                chunksTotal = totalChunks,
                chunksDone = uploaded,
                notesTotal = totalNotes,
                notesDone = uploadedNotes,
                wifiWasPoweredByUs = effectiveWifiPoweredByUs,
                summary = summary,
                wifiRestoreFailed = wifiRestoreFailed,
            ),
        )
        return summary
    }

    private enum class AudioUploadOutcome { UPLOADED, FAILED, AUTH_ERROR }

    /**
     * Delete the local clip only after an explicit 200 (idempotent replay) or
     * 201 (created). A 409 means a real conflict (same clip_id different SHA)
     * and must keep the local recording queued.
     */
    fun shouldDeleteAudioClip(status: Int): Boolean = status == 200 || status == 201

    private fun uploadQueuedAudioClip(
        client: UploadClient,
        audioQueue: AudioQueue,
        clip: QueuedAudioClip,
    ): AudioUploadOutcome {
        fun postWithSession(sessId: String?) = client.postAudioClipResponse(
            clipId = clip.clipId,
            sessionId = sessId,
            durationMs = clip.durationMs,
            sampleRate = clip.sampleRate,
            sha256 = clip.sha256,
            wavFile = clip.wavFile,
            chainId = clip.chainId,
            partIndex = clip.partIndex,
            isFinal = clip.isFinal,
            capturedUtcMs = clip.createdUtcMs.takeIf { it > 0L },
            clockSource = clip.clockSource,
        )

        fun finishResponse(status: Int): AudioUploadOutcome =
            if (shouldDeleteAudioClip(status)) {
                audioQueue.markUploaded(clip.clipId)
                AudioUploadOutcome.UPLOADED
            } else {
                audioQueue.recordFailure(clip.clipId, "HTTP $status")
                AudioUploadOutcome.FAILED
            }

        return try {
            finishResponse(postWithSession(clip.sessionId).status)
        } catch (httpErr: HttpApiException) {
            when {
                httpErr.status == 409 -> {
                    // Same clip_id with a different SHA: a real conflict. Never
                    // delete the user's local recording; keep it queued for retry.
                    audioQueue.recordFailure(clip.clipId, "HTTP 409")
                    AudioUploadOutcome.FAILED
                }
                httpErr.status == 401 || httpErr.status == 403 -> AudioUploadOutcome.AUTH_ERROR
                httpErr.status == 404 && !clip.sessionId.isNullOrBlank() -> {
                    // Session missing/deleted on server: clear session_id and retry once.
                    audioQueue.clearSessionId(clip.clipId)
                    try {
                        finishResponse(postWithSession(null).status)
                    } catch (retryErr: HttpApiException) {
                        when (retryErr.status) {
                            409 -> {
                                audioQueue.recordFailure(clip.clipId, "HTTP 409")
                                AudioUploadOutcome.FAILED
                            }
                            401, 403 -> AudioUploadOutcome.AUTH_ERROR
                            else -> {
                                audioQueue.recordFailure(clip.clipId, "HTTP ${retryErr.status}")
                                AudioUploadOutcome.FAILED
                            }
                        }
                    } catch (retryErr: Exception) {
                        audioQueue.recordFailure(clip.clipId, retryErr.javaClass.simpleName)
                        AudioUploadOutcome.FAILED
                    }
                }
                else -> {
                    audioQueue.recordFailure(clip.clipId, "HTTP ${httpErr.status}")
                    AudioUploadOutcome.FAILED
                }
            }
        } catch (err: Exception) {
            audioQueue.recordFailure(clip.clipId, err.javaClass.simpleName)
            AudioUploadOutcome.FAILED
        }
    }

    /**
     * Short, honest outcome of one upload attempt, persisted by [recordSyncResult] and
     * shown in the watch UI: "ok: 34 chunks", "failed: timeout", ...
     */
    fun formatSyncResult(summary: UploadSummary): String {
        val hasNotes = summary.uploadedNotes > 0 || summary.failedNotes > 0 || summary.remainingNotes > 0
        return when {
            summary.error == "not_paired" -> "failed: not paired"
            summary.error == "re-pair_needed" -> "failed: re-pair needed"
            summary.error == "wifi_off" -> "failed: Wi-Fi off — open Wi-Fi settings"
            summary.error == "wifi_airplane" -> "failed: airplane mode on"
            summary.error == "wifi_powersave" -> "failed: battery saver blocks Wi-Fi"
            summary.error == "wifi_unavailable" -> "failed: Wi-Fi unavailable"
            summary.error != null -> "failed: ${summary.error}"
            !hasNotes && summary.failedChunks > 0 ->
                "partial: ${summary.uploadedChunks} up, ${summary.failedChunks} failed, ${summary.remainingChunks} left"
            !hasNotes && summary.remainingChunks > 0 -> "partial: ${summary.remainingChunks} left"
            !hasNotes -> "ok: ${summary.uploadedChunks} chunks"
            summary.failedChunks > 0 || summary.remainingChunks > 0 ||
                summary.failedNotes > 0 || summary.remainingNotes > 0 ->
                "partial: ${summary.uploadedChunks}c/${summary.uploadedNotes}n up, " +
                    "${summary.remainingChunks}c/${summary.remainingNotes}n left"
            summary.uploadedChunks > 0 ->
                "ok: ${summary.uploadedChunks} chunks, ${summary.uploadedNotes} notes"
            else -> "ok: ${summary.uploadedNotes} notes"
        }
    }

    /** "just now" / "2m ago" / "1h 5m ago"; empty when no attempt was recorded yet. */
    fun formatSyncAge(nowMs: Long, thenMs: Long): String {
        if (thenMs <= 0L) return ""
        val minutes = (nowMs - thenMs).coerceAtLeast(0L) / 60_000L
        return when {
            minutes < 1 -> "just now"
            minutes < 60 -> "${minutes}m ago"
            else -> "${minutes / 60}h ${minutes % 60}m ago"
        }
    }

    /**
     * Avoid letting a background no-op sync (`ok: 0 chunks`) overwrite a real
     * prior upload count (`ok: 1434 chunks`). Errors/partials always update.
     */
    fun shouldOverwriteSyncResult(previousResult: String, summary: UploadSummary): Boolean {
        if (previousResult.isBlank()) return true
        if (
            summary.error != null ||
            summary.failedChunks > 0 ||
            summary.remainingChunks > 0 ||
            summary.failedNotes > 0 ||
            summary.remainingNotes > 0
        ) {
            return true
        }
        if (summary.uploadedChunks > 0 || summary.uploadedNotes > 0) return true
        // Zero-chunk, zero-note clean run: overwrite only if previous wasn't already a non-zero ok count.
        return !previousResult.startsWith("ok: ") || previousResult == "ok: 0 chunks"
    }

    private fun recordSyncResult(
        prefs: Prefs,
        summary: UploadSummary,
        nowUtcMs: Long,
    ) {
        if (shouldOverwriteSyncResult(prefs.lastSyncResult, summary)) {
            prefs.lastSyncResult = formatSyncResult(summary)
        }
        prefs.lastSyncResultUtcMs = nowUtcMs
    }

    /**
     * Pure decision for the post-chunk step of a session sync: terminal sessions get
     * `/complete` once everything is uploaded; live sessions get `/analyze` after new data.
     */
    fun decideSessionSyncAction(
        manifestStatus: String,
        remainingChunks: Int,
        completedOnServer: Boolean,
        uploadedThisRun: Int,
    ): SessionSyncAction {
        val terminal = manifestStatus != "recording"
        return when {
            terminal && remainingChunks == 0 && !completedOnServer -> SessionSyncAction.COMPLETE
            !terminal && uploadedThisRun > 0 -> SessionSyncAction.ANALYZE
            else -> SessionSyncAction.NONE
        }
    }

    /**
     * Only a run that failed nothing and left nothing queued may advance the
     * "last synced" clock shown on the watch face.
     */
    fun shouldMarkSyncComplete(
        failedChunks: Int,
        remainingChunks: Int,
        failedNotes: Int = 0,
        remainingNotes: Int = 0,
    ): Boolean = failedChunks == 0 && remainingChunks == 0 && failedNotes == 0 && remainingNotes == 0

    /**
     * A chunk rejected with 409 (session already sealed on the server) or 404
     * (session unknown) can never be accepted: retrying it forever would keep
     * the queue non-empty and every sync would report a failure. Drop it.
     */
    fun shouldDropRejectedChunk(status: Int): Boolean = status == 409 || status == 404

    /** A register 409 is recoverable when the session verifiably exists server-side. */
    fun registerConflictRecoverable(status: Int, sessionExists: Boolean): Boolean =
        status == 409 && sessionExists

    /** Highest command sequence durably handled, never moving backwards. */
    fun nextAckedSequence(current: Int, acked: Int): Int =
        if (acked > current) acked else current

    /**
     * Validates a [set_config] payload. Profile changes are only applied while idle and
     * must match a known [Collector.PROFILE_VALUES] entry; everything else is clamped.
     */
    fun planConfigUpdate(
        params: JSONObject,
        currentProfile: String,
        isCapturing: Boolean,
        currentSyncMinutes: Int,
        currentPpgMinutes: Int,
    ): ConfigUpdatePlan {
        var syncMinutes: Int? = null
        var ppgMinutes: Int? = null
        var eco: Boolean? = null
        var activePoll: Boolean? = null
        var haptics: Boolean? = null
        var profile: String? = null
        var syncChanged = false
        var ppgChanged = false
        val applied = mutableListOf<String>()
        val deferred = mutableListOf<String>()

        if (params.has("sync_interval_min")) {
            val v = Prefs.clampSyncInterval(params.optInt("sync_interval_min", currentSyncMinutes))
            syncMinutes = v
            syncChanged = v != currentSyncMinutes
            applied += "sync_interval_min"
        }
        if (params.has("ppg_burst_interval_min")) {
            val v = params.optInt("ppg_burst_interval_min", currentPpgMinutes).coerceIn(0, 120)
            ppgMinutes = v
            ppgChanged = v != currentPpgMinutes
            applied += "ppg_burst_interval_min"
        }
        if (params.has("eco_store_and_forward")) {
            eco = params.optBoolean("eco_store_and_forward", false)
            applied += "eco_store_and_forward"
        }
        if (params.has("active_poll_enabled")) {
            activePoll = params.optBoolean("active_poll_enabled", false)
            applied += "active_poll_enabled"
        }
        if (params.has("haptics_muted")) {
            haptics = params.optBoolean("haptics_muted", false)
            applied += "haptics_muted"
        }
        if (params.has("profile")) {
            val requested = params.optString("profile", currentProfile).trim()
            when {
                requested !in Collector.PROFILE_VALUES ->
                    deferred += "profile:invalid($requested)"
                isCapturing ->
                    deferred += "profile:active"
                else -> {
                    profile = requested
                    applied += "profile"
                }
            }
        }
        return ConfigUpdatePlan(
            syncMinutes = syncMinutes,
            ppgBurstMinutes = ppgMinutes,
            ecoStoreAndForward = eco,
            activePollEnabled = activePoll,
            hapticsMuted = haptics,
            profile = profile,
            syncIntervalChanged = syncChanged,
            ppgIntervalChanged = ppgChanged,
            applied = applied,
            deferred = deferred,
        )
    }

    /**
     * Pure live/restart classification of a fetched desired config. Live keys
     * that differ become effective now; restart keys that differ become the
     * pending bundle; rejected/clamped/ignored keys are carried for the ack.
     */
    fun planConfigApply(
        previous: WatchConfig,
        desired: WatchConfig,
        parse: ParseResult? = null,
        unsupportedKeys: List<String> = emptyList(),
    ): ConfigApplyPlan {
        val prevMap = previous.valuesMap()
        val desiredMap = desired.valuesMap()
        val diff = WatchConfig.ALL_KEYS.filter { prevMap[it] != desiredMap[it] }
        val rejected = parse?.rejectedKeys.orEmpty()
        val rejectedKeySet = rejected.mapTo(HashSet()) { it.key }
        val present = parse?.presentKeys?.toSet() ?: WatchConfig.ALL_KEYS.toSet()

        val effectiveValues = prevMap.toMutableMap()
        for (key in diff) {
            if (key in WatchConfig.LIVE_KEYS) effectiveValues[key] = desiredMap.getValue(key)
        }
        val effective = WatchConfig.fromValues(effectiveValues, previous)

        val deferred = diff.filter { it in WatchConfig.RESTART_KEYS }
            .map { KeyRejection(it, "restart_required") }
        val pending = if (deferred.isEmpty()) {
            null
        } else {
            val pendingValues = effective.valuesMap().toMutableMap()
            for (key in deferred.map { it.key }) pendingValues[key] = desiredMap.getValue(key)
            WatchConfig.fromValues(pendingValues, effective)
        }

        val applied = sortedSetOf<String>()
        for (key in present) {
            if (key in rejectedKeySet) continue
            if (key in WatchConfig.LIVE_KEYS) applied += key
            else if (key !in diff) applied += key // restart key already effective
        }
        applied += diff.filter { it in WatchConfig.LIVE_KEYS }
        applied -= rejectedKeySet

        val clamped = parse?.clampedKeys.orEmpty()
        val ignored = ((parse?.ignoredKeys.orEmpty()) + unsupportedKeys).distinct().sorted()
        val ackRejected = (rejected + clamped).distinct()
        val ackStatus = when {
            deferred.isNotEmpty() -> "pending_restart"
            applied.isEmpty() && ackRejected.isNotEmpty() -> "rejected"
            else -> "applied"
        }
        return ConfigApplyPlan(
            effective = effective,
            pending = pending,
            appliedKeys = applied.toList(),
            deferredKeys = deferred,
            rejectedKeys = ackRejected,
            clampedKeys = clamped,
            ignoredKeys = ignored,
            ackStatus = ackStatus,
        )
    }

    /**
     * Ack payload carrying both shapes: the generic contract fields
     * (applied/deferred/rejected/ignored_keys/effective_config) and the
     * deployed server's `applied_config` + `detail`/`ack_detail` object.
     */
    fun buildConfigAckPayload(
        revision: Int,
        ackStatus: String,
        appliedKeys: List<String>,
        deferredKeys: List<KeyRejection>,
        rejectedKeys: List<KeyRejection>,
        ignoredKeys: List<String>,
        effectiveConfig: WatchConfig,
        localOverride: JSONObject? = null,
    ): JSONObject {
        fun rejectionArray(list: List<KeyRejection>): JSONArray =
            JSONArray().apply {
                list.forEach { put(JSONObject().put("key", it.key).put("reason", it.reason)) }
            }

        val appliedArr = JSONArray(appliedKeys)
        val deferredArr = rejectionArray(deferredKeys)
        val rejectedArr = rejectionArray(rejectedKeys)
        val ignoredArr = JSONArray(ignoredKeys)
        val effectiveJson = effectiveConfig.toJson()
        val detail = JSONObject().apply {
            put("applied", JSONArray(appliedKeys))
            put("deferred", rejectionArray(deferredKeys))
            put("rejected", rejectionArray(rejectedKeys))
            put("ignored_keys", JSONArray(ignoredKeys))
            if (localOverride != null && localOverride.length() > 0) {
                put("local_override", localOverride)
            }
        }
        return JSONObject().apply {
            put("config_revision", revision)
            put("revision", revision)
            put("ack_status", ackStatus)
            put("status", ackStatus)
            put("applied", appliedArr)
            put("deferred", deferredArr)
            put("rejected", rejectedArr)
            put("ignored_keys", ignoredArr)
            put("effective_config", effectiveJson)
            put("applied_config", effectiveJson)
            put("detail", detail)
            put("ack_detail", detail)
        }
    }

    private fun applyLiveConfig(context: Context, prefs: Prefs, effective: WatchConfig) {
        effective.materialize(prefs, WatchConfig.LIVE_KEYS)
        if (effective.syncIntervalMin <= 0) {
            prefs.nextSyncUtcMs = 0L
        }
        WearSyncWorker.schedulePeriodic(context, effective.syncIntervalMin)
        CommandPollWorker.schedulePeriodic(context, effective.commandPollIntervalMin)
        CollectionService.rescheduleAlarms(context)
        Collector.activeInstance?.let { collector ->
            collector.setWristThresholds(
                offReadings = effective.wristOffReadingsToConfirm,
                offConfirmSec = effective.wristOffConfirmSec,
                onReadings = effective.wristOnReadingsToConfirm,
            )
            collector.setWristGatingEnabled(effective.wristGatingEnabled)
            collector.reconfigureBatteryShedding(effective)
        }
    }

    private fun resolveNowMs(context: Context, prefs: Prefs): Long =
        prefs.resolveClockNow(
            System.currentTimeMillis(),
            SystemClock.elapsedRealtime(),
            ClockHealth.bootCount(context),
        ).utcMs

    /**
     * Fetch the desired config inside an already-open radio window, persist the
     * bundle with commit() BEFORE acking, apply live keys, and ack. A failed
     * ack keeps its payload in cfg_pending_ack_json and is retried at the top
     * of the next window; a failed fetch bumps cfg_poll_failures for backoff.
     *
     * @return true when the window ended with server state confirmed (applied,
     * pending_restart, unchanged with no ack owed, or a clean rejected ack).
     */
    fun fetchAndApplyConfig(context: Context, prefs: Prefs, client: UploadClient): Boolean {
        val appContext = context.applicationContext
        return try {
            // 1) Retry a previously persisted, unacked bundle first.
            val pendingAck = prefs.cfgPendingAckJson
            if (pendingAck.isNotBlank()) {
                runCatching { client.ackConfig(JSONObject(pendingAck)) }.getOrElse { ackErr ->
                    Log.w(TAG, "config ack retry failed: ${ackErr.javaClass.simpleName}")
                    prefs.recordConfigResult("config_ack_failed:${ackErr.javaClass.simpleName}", success = false)
                    return false
                }
                prefs.cfgPendingAckJson = ""
                prefs.cfgLastAckUtcMs = resolveNowMs(appContext, prefs)
                prefs.cfgLocalOverrideJson = ""
                prefs.recordConfigResult(prefs.cfgLastResult.ifBlank { "cfg ack ok" }, success = true)
            }

            // 2) Fetch since the persisted cursor.
            val previous = prefs.appliedConfig()
            val appVersionCode = AppVersion.current(appContext).versionCode
            var envelopeJson = client.getConfig(prefs.cfgRevision, appVersionCode)
            prefs.cfgLastFetchUtcMs = resolveNowMs(appContext, prefs)
            var env = WatchConfig.parseEnvelope(envelopeJson, base = previous)

            // 3) A different device_id means wholesale stale state: reset and refetch fresh.
            val knownDevice = prefs.cfgDeviceId
            if (!env.deviceId.isNullOrBlank() && !knownDevice.isNullOrBlank() && env.deviceId != knownDevice) {
                prefs.resetConfigState(env.deviceId)
                envelopeJson = client.getConfig(0, appVersionCode)
                prefs.cfgLastFetchUtcMs = resolveNowMs(appContext, prefs)
                env = WatchConfig.parseEnvelope(envelopeJson, base = WatchConfig.DEFAULTS)
            }

            if (env.unchanged || env.parse == null) {
                prefs.recordConfigResult("unchanged cfg v${env.revision}", success = true)
                return true
            }
            val parse = env.parse

            // 4) Schema / integrity rejections never advance the applied bundle.
            val shaMismatch = env.sha256 != null &&
                env.sha256 != WatchConfig.sha256OfJsonObject(envelopeJson.getJSONObject("config"))
            if (parse.schemaRejected || shaMismatch) {
                val reason = if (parse.schemaRejected) {
                    parse.rejectedKeys.firstOrNull()?.reason ?: "unsupported_schema"
                } else {
                    "sha256_mismatch"
                }
                val payload = buildConfigAckPayload(
                    revision = env.revision,
                    ackStatus = "rejected",
                    appliedKeys = emptyList(),
                    deferredKeys = emptyList(),
                    rejectedKeys = listOf(KeyRejection("config", reason)),
                    ignoredKeys = env.unsupportedKeys,
                    effectiveConfig = prefs.appliedConfig(),
                )
                runCatching { client.ackConfig(payload) }
                prefs.recordConfigResult("rejected cfg v${env.revision}:$reason", success = false)
                return false
            }

            // 5) Classify, persist BEFORE ack, apply live keys, then ack.
            val plan = planConfigApply(
                previous = previous,
                desired = parse.config,
                parse = parse,
                unsupportedKeys = env.unsupportedKeys,
            )
            val summary = "cfg v${env.revision} ${plan.ackStatus}" +
                "(applied=${plan.appliedKeys.size},pending=${plan.deferredKeys.size},rejected=${plan.rejectedKeys.size})"
            val payload = buildConfigAckPayload(
                revision = env.revision,
                ackStatus = plan.ackStatus,
                appliedKeys = plan.appliedKeys,
                deferredKeys = plan.deferredKeys,
                rejectedKeys = plan.rejectedKeys,
                ignoredKeys = plan.ignoredKeys,
                effectiveConfig = plan.effective,
                localOverride = prefs.localOverrideObject(),
            )
            prefs.persistConfigBundle(
                applied = plan.effective,
                pending = plan.pending,
                pendingRevision = env.revision,
                revision = env.revision,
                schema = env.schema,
                deviceId = env.deviceId ?: prefs.cfgDeviceId,
                lastResult = summary,
                pendingAckJson = payload.toString(),
                fetchUtcMs = resolveNowMs(appContext, prefs),
            )
            applyLiveConfig(appContext, prefs, plan.effective)
            try {
                client.ackConfig(payload)
            } catch (ackErr: Exception) {
                Log.w(TAG, "config ack failed: ${ackErr.javaClass.simpleName}")
                prefs.recordConfigResult("config_ack_failed:${ackErr.javaClass.simpleName}", success = false)
                return false
            }
            prefs.cfgPendingAckJson = ""
            prefs.cfgLastAckUtcMs = resolveNowMs(appContext, prefs)
            prefs.cfgLocalOverrideJson = ""
            prefs.recordConfigResult(summary, success = true)
            true
        } catch (err: Exception) {
            Log.w(TAG, "config fetch failed: ${err.javaClass.simpleName}")
            prefs.recordConfigResult("config_fetch_failed:${err.javaClass.simpleName}", success = false)
            false
        }
    }

    fun pollAndExecuteCommands(context: Context, prefs: Prefs, client: UploadClient): Int {
        val commands = client.pollCommands(prefs.lastCommandSeq)
        prefs.lastCommandPollUtcMs = resolveNowMs(context.applicationContext, prefs)
        var executed = 0
        for (cmd in commands) {
            var accepted = false
            var resultMsg = "ignored"
            when (cmd.action) {
                "haptic_pattern" -> {
                    val patternId = cmd.parameters.optString("pattern_id", "ack_short")
                    val (ok, detail) = HapticController.trigger(context, patternId)
                    accepted = ok
                    resultMsg = detail
                }
                "show_prompt" -> {
                    val promptText = cmd.parameters.optString("text", "").take(160)
                    val optArr = cmd.parameters.optJSONArray("options")
                    val options = ArrayList<String>().apply {
                        if (optArr != null) {
                            for (i in 0 until minOf(optArr.length(), 4)) {
                                optArr.optString(i).trim().take(24).takeIf { it.isNotEmpty() }?.let { add(it) }
                            }
                        }
                        if (isEmpty()) {
                            addAll(listOf("Ack", "Good", "Tired", "Snooze"))
                        }
                    }
                    if (promptText.isNotEmpty()) {
                        CollectionState.update {
                            it.copy(
                                activePrompt = promptText,
                                pendingPromptCommandId = cmd.id,
                                pendingPromptOptions = options,
                            )
                        }
                        HapticController.trigger(context, "confirm_prompt")
                        showPromptSurface(context, cmd.id, promptText, options)
                        // Acknowledged interactively when user taps a response option, or immediately if requested
                        if (cmd.parameters.optBoolean("auto_ack", false)) {
                            client.ackCommand(
                                cmd.id,
                                accepted = true,
                                result = JSONObject().put("detail", "shown"),
                            )
                        }
                        // Persist per command: a later ack failure must not replay this prompt.
                        prefs.lastCommandSeq = nextAckedSequence(prefs.lastCommandSeq, cmd.sequence)
                        executed += 1
                        continue
                    }
                }
                "dismiss_prompt" -> {
                    CollectionState.update { it.copy(activePrompt = null) }
                    accepted = true
                    resultMsg = "dismissed"
                }
                "stop_session" -> {
                    context.startService(
                        android.content.Intent(context, com.potaeto.wear.acquisition.CollectionService::class.java).apply {
                            action = com.potaeto.wear.acquisition.CollectionService.ACTION_STOP
                        }
                    )
                    accepted = true
                    resultMsg = "stop_dispatched"
                }
                "set_config" -> {
                    val plan = planConfigUpdate(
                        params = cmd.parameters,
                        currentProfile = prefs.profile,
                        isCapturing = CollectionState.snapshot.active,
                        currentSyncMinutes = prefs.syncIntervalMinutes,
                        currentPpgMinutes = prefs.ppgBurstIntervalMinutes,
                    )
                    plan.syncMinutes?.let { prefs.syncIntervalMinutes = it }
                    plan.ppgBurstMinutes?.let { prefs.ppgBurstIntervalMinutes = it }
                    plan.ecoStoreAndForward?.let { prefs.ecoStoreAndForward = it }
                    plan.activePollEnabled?.let { prefs.activePollEnabled = it }
                    plan.hapticsMuted?.let { prefs.hapticsMuted = it }
                    plan.profile?.let { newProfile ->
                        prefs.profile = newProfile
                        CollectionState.update { it.copy(profile = newProfile) }
                    }
                    if (plan.syncIntervalChanged) {
                        if (prefs.syncIntervalMinutes <= 0) prefs.nextSyncUtcMs = 0L
                        WearSyncWorker.schedulePeriodic(context, prefs.syncIntervalMinutes)
                    }
                    if (plan.syncIntervalChanged || plan.ppgIntervalChanged) {
                        // Re-align exact eco alarms; ACTION_SYNC is WorkManager-owned now.
                        CollectionService.rescheduleAlarms(context)
                    }
                    if (plan.activePollEnabled != null || plan.ecoStoreAndForward != null) {
                        CommandPollWorker.schedulePeriodic(context)
                    }
                    accepted = true
                    resultMsg = plan.summary()
                }
                else -> {
                    accepted = false
                    resultMsg = "disallowed_action"
                }
            }
            client.ackCommand(
                cmd.id,
                accepted = accepted,
                result = JSONObject().put("detail", resultMsg),
            )
            // Persist after each successful ack: if a later ack throws, only that
            // command (and the ones after it) is retried on the next poll.
            prefs.lastCommandSeq = nextAckedSequence(prefs.lastCommandSeq, cmd.sequence)
            executed += 1
        }
        return executed
    }

    private fun showPromptSurface(
        context: Context,
        commandId: String,
        promptText: String,
        options: ArrayList<String>,
    ) {
        val intent = Intent(context, PromptActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
            putExtra("command_id", commandId)
            putExtra("text", promptText)
            putStringArrayListExtra("options", options)
        }
        runCatching { context.startActivity(intent) }

        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val chanId = "potaeto_wear_prompts"
        if (nm.getNotificationChannel(chanId) == null) {
            val ch = NotificationChannel(
                chanId,
                context.getString(R.string.notif_prompt_channel_name),
                NotificationManager.IMPORTANCE_HIGH,
            )
            nm.createNotificationChannel(ch)
        }
        val pi = PendingIntent.getActivity(
            context,
            commandId.hashCode(),
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val notif = NotificationCompat.Builder(context, chanId)
            .setSmallIcon(R.drawable.ic_watch)
            .setContentTitle(context.getString(R.string.title_prompt))
            .setContentText(promptText)
            .setAutoCancel(true)
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setContentIntent(pi)
            .build()
        nm.notify(0x5058, notif)
    }
}

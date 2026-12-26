package com.potaeto.wear.ui

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.ScrollView
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import androidx.wear.widget.BoxInsetLayout
import com.potaeto.wear.acquisition.AudioClipRecorder
import com.potaeto.wear.acquisition.CollectionService
import com.potaeto.wear.acquisition.CollectionState
import com.potaeto.wear.acquisition.RecordedAudioClip
import com.potaeto.wear.actuators.HapticController
import com.potaeto.wear.core.ClockHealth
import com.potaeto.wear.transport.AudioQueue
import com.potaeto.wear.transport.Prefs
import com.potaeto.wear.transport.QueuedAudioClip
import java.util.Collections

/**
 * Offline-first voice-note activity with 120 s streaming WAV segments,
 * seamless Snapchat-style auto-rollover, live RMS level meter, and durable
 * queuing in [AudioQueue] so outdoor walks never stall on Wi-Fi.
 */
class AudioActivity : AppCompatActivity() {

    companion object {
        private const val REQ_RECORD_AUDIO = 3001
        private const val AUTO_START_DELAY_MS = 150L
        private const val CLOSE_DELAY_MS = 950L
        private const val CODE_VOICE_NOTE = 19.0f // MarkerTaxonomy.CODE_VOICE_NOTE
        private const val META_OVERHEAD_BYTES = 4 * 1024L
        private const val STORAGE_FULL_MSG = "Storage full — sync first"
    }

    private enum class StopAction { SAVE_ONLY, SAVE_AND_SYNC, DISCARD }

    private lateinit var recorder: AudioClipRecorder
    private lateinit var audioQueue: AudioQueue
    private lateinit var prefs: Prefs

    private lateinit var statusView: TextView
    private lateinit var badgeView: TextView
    private lateinit var levelBar: ProgressBar
    private lateinit var recBtn: Button
    private lateinit var stopSyncBtn: Button
    private lateinit var discardBtn: Button
    private lateinit var syncQueuedBtn: Button

    private val mainHandler = Handler(Looper.getMainLooper())
    private var sessionStartMs = 0L
    private var currentPart = 1
    @Volatile
    private var pendingAction: StopAction = StopAction.SAVE_ONLY
    @Volatile
    private var activeChainId: String? = null
    @Volatile
    private var storageError: String? = null
    private val enqueuedClipIds = Collections.synchronizedList(mutableListOf<String>())
    private var startedFromIntent = false

    private val ticker = object : Runnable {
        override fun run() {
            if (!recorder.isRecording()) return
            val elapsedMs = (System.currentTimeMillis() - sessionStartMs).coerceAtLeast(0L)
            val segSec = (elapsedMs / 1000L) % (AudioClipRecorder.MAX_SEGMENT_DURATION_MS / 1000L)
            val part = ((elapsedMs / AudioClipRecorder.MAX_SEGMENT_DURATION_MS).toInt()) + 1
            currentPart = part
            statusView.text = String.format("● REC %02d:%02d / 02:00 · pt %d", segSec / 60, segSec % 60, part)
            mainHandler.postDelayed(this, 250L)
        }
    }

    private val autoStartRunnable = Runnable {
        if (!isFinishing && !isDestroyed && !recorder.isRecording()) {
            startRecording()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        prefs = Prefs(this)
        recorder = AudioClipRecorder(this)
        audioQueue = AudioQueue(this)
        audioQueue.cleanOrphans()

        buildUi()
        refreshPendingBadge()

        if (intent?.getBooleanExtra("auto_record", false) == true) {
            startedFromIntent = true
            statusView.text = "Starting mic…"
            mainHandler.postDelayed(autoStartRunnable, AUTO_START_DELAY_MS)
        }
    }

    private fun buildUi() {
        val root = BoxInsetLayout(this).apply { setBackgroundColor(Color.BLACK) }
        val scroll = ScrollView(this).apply {
            layoutParams = BoxInsetLayout.LayoutParams(
                BoxInsetLayout.LayoutParams.MATCH_PARENT,
                BoxInsetLayout.LayoutParams.MATCH_PARENT,
            ).apply { boxedEdges = BoxInsetLayout.LayoutParams.BOX_ALL }
        }
        val col = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            setPadding(10, 10, 10, 24)
        }

        badgeView = TextView(this).apply {
            setTextColor(Color.parseColor("#9CA3AF"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            gravity = Gravity.CENTER
            setPadding(4, 2, 4, 4)
        }
        col.addView(badgeView)

        statusView = TextView(this).apply {
            text = "Voice Note Ready (2m auto-roll)"
            setTextColor(Color.parseColor("#ED751A"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            gravity = Gravity.CENTER
            setPadding(4, 4, 4, 8)
        }
        col.addView(statusView)

        levelBar = ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal).apply {
            max = 100
            progress = 0
            visibility = View.GONE
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                16,
            ).apply { bottomMargin = 10 }
        }
        col.addView(levelBar)

        recBtn = Button(this).apply {
            text = "Record Voice Note"
            isAllCaps = false
            setTextColor(Color.WHITE)
            setBackgroundColor(Color.parseColor("#ED751A"))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = 6 }
            setOnClickListener {
                if (recorder.isRecording()) {
                    finishRecording(StopAction.SAVE_ONLY)
                } else {
                    startRecording()
                }
            }
        }
        col.addView(recBtn)

        stopSyncBtn = Button(this).apply {
            text = "Stop & Sync"
            isAllCaps = false
            visibility = View.GONE
            setTextColor(Color.WHITE)
            setBackgroundColor(Color.parseColor("#1D4ED8"))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = 6 }
            setOnClickListener { finishRecording(StopAction.SAVE_AND_SYNC) }
        }
        col.addView(stopSyncBtn)

        discardBtn = Button(this).apply {
            text = "Discard"
            isAllCaps = false
            visibility = View.GONE
            setTextColor(Color.WHITE)
            setBackgroundColor(Color.parseColor("#374151"))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = 6 }
            setOnClickListener { finishRecording(StopAction.DISCARD) }
        }
        col.addView(discardBtn)

        syncQueuedBtn = Button(this).apply {
            text = "Sync Queued Notes"
            isAllCaps = false
            setTextColor(Color.WHITE)
            setBackgroundColor(Color.parseColor("#1E3A8A"))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            )
            setOnClickListener {
                startActivity(Intent(this@AudioActivity, SyncShortcutActivity::class.java))
                finish()
            }
        }
        col.addView(syncQueuedBtn)

        scroll.addView(col)
        root.addView(scroll)
        setContentView(root)
        RotaryScrollHelper.attach(scroll)
    }

    private fun refreshPendingBadge() {
        val pending = audioQueue.pendingCount()
        badgeView.text = if (pending > 0) "$pending unsynced" else "0 unsynced"
        syncQueuedBtn.visibility = if (!recorder.isRecording() && pending > 0) View.VISIBLE else View.GONE
    }

    private fun startRecording() {
        if (recorder.isRecording()) return
        if (
            ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            ActivityCompat.requestPermissions(this, arrayOf(Manifest.permission.RECORD_AUDIO), REQ_RECORD_AUDIO)
            statusView.text = "Allow Microphone"
            return
        }
        // A single segment can be up to 120 s (~3.84 MB WAV). Reserve space for a
        // full max-size segment (plus metadata) before starting, never mid-note.
        val projectedSegmentBytes = AudioClipRecorder.MAX_SEGMENT_WAV_BYTES + META_OVERHEAD_BYTES
        if (!audioQueue.canAccept(additionalBytes = projectedSegmentBytes)) {
            HapticController.trigger(this, "urgent", bypassCooldown = true)
            statusView.setTextColor(Color.parseColor("#EF4444"))
            statusView.text = STORAGE_FULL_MSG
            refreshPendingBadge()
            return
        }

        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        HapticController.trigger(this, "ack_short", bypassCooldown = true)
        dropVoiceNoteMarkerIfCapturing()

        sessionStartMs = System.currentTimeMillis()
        currentPart = 1
        pendingAction = StopAction.SAVE_ONLY
        activeChainId = null
        storageError = null
        enqueuedClipIds.clear()
        statusView.setTextColor(Color.parseColor("#ED751A"))

        recBtn.text = "Stop & Save"
        recBtn.setBackgroundColor(Color.parseColor("#15803D"))
        stopSyncBtn.visibility = View.VISIBLE
        discardBtn.visibility = View.VISIBLE
        syncQueuedBtn.visibility = View.GONE
        levelBar.visibility = View.VISIBLE
        levelBar.progress = 0
        mainHandler.post(ticker)

        val captureSessionId = CollectionState.snapshot.sessionId

        recorder.start(
            onLevel = { rms ->
                val pct = (rms * 350f).toInt().coerceIn(2, 100)
                runOnUiThread {
                    if (recorder.isRecording()) levelBar.progress = pct
                }
            },
            onSegmentReady = { clip ->
                activeChainId = clip.chainId
                if (pendingAction == StopAction.DISCARD) {
                    runCatching { clip.file.delete() }
                    return@start
                }
                val enqueued = enqueueSegment(clip, captureSessionId)
                if (enqueued && !clip.isFinal &&
                    !audioQueue.canAccept(
                        additionalBytes = AudioClipRecorder.MAX_SEGMENT_WAV_BYTES + META_OVERHEAD_BYTES,
                    )
                ) {
                    // Not enough room for another full rolled segment: stop cleanly
                    // instead of letting a later part silently fail at the cap.
                    storageError = STORAGE_FULL_MSG
                    runOnUiThread {
                        if (!isFinishing && !isDestroyed) {
                            HapticController.trigger(this, "urgent", bypassCooldown = true)
                            statusView.setTextColor(Color.parseColor("#EF4444"))
                            statusView.text = "$STORAGE_FULL_MSG · recording stopped"
                        }
                    }
                    recorder.stop()
                }
            },
            onFinished = { result ->
                runOnUiThread {
                    onRecordingFinished(result)
                }
            },
        )
    }

    private fun enqueueSegment(clip: RecordedAudioClip, captureSessionId: String?): Boolean {
        // Defer junk check for single short/silent note until onRecordingFinished;
        // rolled-over intermediate segments are always >= MAX_SEGMENT_DURATION_MS.
        if (clip.isFinal && clip.partIndex == 0 && (clip.isTooShort || clip.isSilent)) {
            return true
        }
        val resolution = prefs.resolveClockNow(
            rawNowUtcMs = System.currentTimeMillis(),
            elapsedMs = SystemClock.elapsedRealtime(),
            bootCount = ClockHealth.bootCount(applicationContext),
        )
        val queued = QueuedAudioClip(
            clipId = clip.clipId,
            chainId = clip.chainId,
            partIndex = clip.partIndex,
            isFinal = clip.isFinal,
            sessionId = captureSessionId,
            createdUtcMs = resolution.utcMs,
            clockSource = resolution.source.name.lowercase(),
            durationMs = clip.durationMs,
            sampleRate = clip.sampleRate,
            sha256 = clip.sha256,
            bytes = clip.bytes,
            wavFile = clip.file,
        )
        if (audioQueue.enqueue(queued)) {
            enqueuedClipIds.add(clip.clipId)
            return true
        }
        // Never delete the finished WAV on cap failure: surface the error so the
        // user can free space/sync and keep the recording on disk.
        storageError = STORAGE_FULL_MSG
        runOnUiThread {
            if (!isFinishing && !isDestroyed) {
                HapticController.trigger(this, "urgent", bypassCooldown = true)
                statusView.setTextColor(Color.parseColor("#EF4444"))
                statusView.text = STORAGE_FULL_MSG
                refreshPendingBadge()
            }
        }
        recorder.stop()
        return false
    }

    private fun onRecordingFinished(result: Result<List<RecordedAudioClip>>) {
        window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        mainHandler.removeCallbacks(ticker)
        levelBar.visibility = View.GONE
        stopSyncBtn.visibility = View.GONE
        discardBtn.visibility = View.GONE
        recBtn.text = "Record Voice Note"
        recBtn.setBackgroundColor(Color.parseColor("#ED751A"))
        recBtn.isEnabled = true

        if (pendingAction == StopAction.DISCARD) {
            activeChainId?.let { audioQueue.deleteChain(it) }
            for (id in enqueuedClipIds) audioQueue.deleteClip(id)
            statusView.text = "Discarded"
            refreshPendingBadge()
            mainHandler.postDelayed({ finish() }, 500L)
            return
        }

        val failed = result.exceptionOrNull()
        if (failed is AudioClipRecorder.PartLimitReachedException) {
            HapticController.trigger(this, "attention", bypassCooldown = true)
            statusView.setTextColor(Color.parseColor("#EF4444"))
            statusView.text = "Part limit reached — saved locally"
            refreshPendingBadge()
            return
        }
        result.onSuccess { segments ->
            val single = segments.singleOrNull()
            if (single != null && (single.isTooShort || single.isSilent)) {
                runCatching { single.file.delete() }
                audioQueue.deleteClip(single.clipId)
                HapticController.trigger(this, "attention", bypassCooldown = true)
                statusView.text = if (single.isSilent) "Muted / silence — not saved" else "Too short (<0.5s) — not saved"
                refreshPendingBadge()
                return@onSuccess
            }
            if (storageError != null) {
                // Some segment failed to queue (storage cap): no success haptic/text.
                statusView.setTextColor(Color.parseColor("#EF4444"))
                statusView.text = storageError ?: STORAGE_FULL_MSG
                refreshPendingBadge()
                return@onSuccess
            }
            val totalSec = segments.sumOf { it.durationMs } / 1000L
            HapticController.trigger(this, "marker_added", bypassCooldown = true)
            refreshPendingBadge()

            if (pendingAction == StopAction.SAVE_AND_SYNC) {
                statusView.text = "Saved ${totalSec}s · syncing…"
                startActivity(Intent(this, SyncShortcutActivity::class.java))
                finish()
            } else {
                statusView.text = "Saved offline (${totalSec}s, ${segments.size} pt)"
                mainHandler.postDelayed({ finish() }, CLOSE_DELAY_MS)
            }
        }.onFailure { err ->
            if (pendingAction != StopAction.DISCARD) {
                HapticController.trigger(this, "urgent", bypassCooldown = true)
                statusView.setTextColor(Color.parseColor("#EF4444"))
                statusView.text = "Mic error: ${err.message ?: err.javaClass.simpleName}"
            }
            refreshPendingBadge()
        }
    }

    private fun finishRecording(action: StopAction) {
        pendingAction = action
        recBtn.isEnabled = false
        stopSyncBtn.isEnabled = false
        discardBtn.isEnabled = false
        statusView.text = if (action == StopAction.DISCARD) "Discarding…" else "Saving offline…"
        if (action == StopAction.DISCARD) {
            recorder.cancel()
        } else {
            recorder.stop()
        }
    }

    private fun dropVoiceNoteMarkerIfCapturing() {
        // CollectionService persists the marker durably when capture is paused/stopped,
        // so the voice note still aligns with the next active session timeline.
        runCatching {
            startService(
                Intent(this, CollectionService::class.java).apply {
                    action = CollectionService.ACTION_MARK
                    putExtra(CollectionService.EXTRA_MARKER_CODE, CODE_VOICE_NOTE)
                },
            )
        }
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray,
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == REQ_RECORD_AUDIO) {
            val granted = grantResults.firstOrNull() == PackageManager.PERMISSION_GRANTED
            if (granted) {
                startRecording()
            } else {
                statusView.text = "Mic permission denied"
                HapticController.trigger(this, "urgent", bypassCooldown = true)
            }
        }
    }

    override fun onDestroy() {
        mainHandler.removeCallbacksAndMessages(null)
        if (recorder.isRecording()) {
            recorder.stop()
        }
        super.onDestroy()
    }
}

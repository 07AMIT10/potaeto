package com.potaeto.wear

import com.potaeto.wear.acquisition.Collector
import com.potaeto.wear.transport.KeyRejection
import com.potaeto.wear.transport.SessionSyncAction
import com.potaeto.wear.transport.Uploader
import com.potaeto.wear.transport.WatchConfig
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class UploaderLogicTest {

    // --- /complete vs /analyze decision ---

    @Test
    fun `terminal session completes once no chunks remain`() {
        assertEquals(
            SessionSyncAction.COMPLETE,
            Uploader.decideSessionSyncAction(
                manifestStatus = "completed",
                remainingChunks = 0,
                completedOnServer = false,
                uploadedThisRun = 4,
            ),
        )
    }

    @Test
    fun `terminal session waits while chunks remain or already completed`() {
        assertEquals(
            SessionSyncAction.NONE,
            Uploader.decideSessionSyncAction("abandoned", remainingChunks = 2, completedOnServer = false, uploadedThisRun = 1),
        )
        assertEquals(
            SessionSyncAction.NONE,
            Uploader.decideSessionSyncAction("completed", remainingChunks = 0, completedOnServer = true, uploadedThisRun = 1),
        )
    }

    @Test
    fun `recording session analyzes only after new chunks were uploaded`() {
        assertEquals(
            SessionSyncAction.ANALYZE,
            Uploader.decideSessionSyncAction("recording", remainingChunks = 0, completedOnServer = false, uploadedThisRun = 1),
        )
        assertEquals(
            SessionSyncAction.NONE,
            Uploader.decideSessionSyncAction("recording", remainingChunks = 0, completedOnServer = false, uploadedThisRun = 0),
        )
    }

    // --- set_config validation / reschedule decisions ---

    @Test
    fun `register conflict is recoverable only when session exists`() {
        assertTrue(Uploader.registerConflictRecoverable(409, true))
        assertFalse(Uploader.registerConflictRecoverable(409, false))
        assertFalse(Uploader.registerConflictRecoverable(500, true))
        assertFalse(Uploader.registerConflictRecoverable(201, true))
    }

    @Test
    fun `rejected chunks are terminal only for sealed session errors`() {
        assertTrue(Uploader.shouldDropRejectedChunk(409))
        assertTrue(Uploader.shouldDropRejectedChunk(404))
        assertFalse(Uploader.shouldDropRejectedChunk(500))
        assertFalse(Uploader.shouldDropRejectedChunk(429))
        assertFalse(Uploader.shouldDropRejectedChunk(401))
    }

    @Test
    fun `audio clip is deleted only on 200 replay or 201 created and kept on 409 conflict`() {
        assertTrue(Uploader.shouldDeleteAudioClip(200))
        assertTrue(Uploader.shouldDeleteAudioClip(201))
        assertFalse(Uploader.shouldDeleteAudioClip(409))
        assertFalse(Uploader.shouldDeleteAudioClip(202))
        assertFalse(Uploader.shouldDeleteAudioClip(500))
        assertFalse(Uploader.shouldDeleteAudioClip(401))
    }

    @Test
    fun `valid profile applies while idle and interval changes request reschedule`() {
        val plan = Uploader.planConfigUpdate(
            params = JSONObject()
                .put("profile", Collector.PROFILE_IMU_50HZ)
                .put("sync_interval_min", 60)
                .put("ppg_burst_interval_min", 30),
            currentProfile = Collector.PROFILE_ECO,
            isCapturing = false,
            currentSyncMinutes = 30,
            currentPpgMinutes = 15,
        )
        assertEquals(Collector.PROFILE_IMU_50HZ, plan.profile)
        assertEquals(60, plan.syncMinutes)
        assertEquals(30, plan.ppgBurstMinutes)
        assertTrue(plan.syncIntervalChanged)
        assertTrue(plan.ppgIntervalChanged)
        assertTrue(plan.deferred.isEmpty())
        assertTrue(plan.summary().contains("config_updated"))
    }

    @Test
    fun `invalid profile is deferred and never applied`() {
        val plan = Uploader.planConfigUpdate(
            params = JSONObject().put("profile", "not_a_profile"),
            currentProfile = Collector.PROFILE_ECO,
            isCapturing = false,
            currentSyncMinutes = 30,
            currentPpgMinutes = 15,
        )
        assertNull(plan.profile)
        assertTrue(plan.applied.isEmpty())
        assertTrue(plan.deferred.single().startsWith("profile:invalid"))
    }

    @Test
    fun `profile change is deferred while capture is active`() {
        val plan = Uploader.planConfigUpdate(
            params = JSONObject().put("profile", Collector.PROFILE_GPS_IMU),
            currentProfile = Collector.PROFILE_ECO,
            isCapturing = true,
            currentSyncMinutes = 30,
            currentPpgMinutes = 15,
        )
        assertNull(plan.profile)
        assertEquals(listOf("profile:active"), plan.deferred)
    }

    @Test
    fun `unchanged interval does not request reschedule`() {
        val plan = Uploader.planConfigUpdate(
            params = JSONObject().put("sync_interval_min", 30).put("ppg_burst_interval_min", 15),
            currentProfile = Collector.PROFILE_ECO,
            isCapturing = false,
            currentSyncMinutes = 30,
            currentPpgMinutes = 15,
        )
        assertFalse(plan.syncIntervalChanged)
        assertFalse(plan.ppgIntervalChanged)
        assertEquals(listOf("sync_interval_min", "ppg_burst_interval_min"), plan.applied)
    }

    @Test
    fun `out of range intervals are clamped`() {
        val plan = Uploader.planConfigUpdate(
            params = JSONObject().put("sync_interval_min", -5).put("ppg_burst_interval_min", 999),
            currentProfile = Collector.PROFILE_ECO,
            isCapturing = false,
            currentSyncMinutes = 30,
            currentPpgMinutes = 15,
        )
        assertEquals(0, plan.syncMinutes)
        assertEquals(120, plan.ppgBurstMinutes)
    }

    @Test
    fun `remote config can switch sync back to manual or re-enable it`() {
        val manual = Uploader.planConfigUpdate(
            params = JSONObject().put("sync_interval_min", 0),
            currentProfile = Collector.PROFILE_ECO,
            isCapturing = false,
            currentSyncMinutes = 60,
            currentPpgMinutes = 15,
        )
        assertEquals(0, manual.syncMinutes)
        assertTrue(manual.syncIntervalChanged)

        val enable = Uploader.planConfigUpdate(
            params = JSONObject().put("sync_interval_min", 30),
            currentProfile = Collector.PROFILE_ECO,
            isCapturing = false,
            currentSyncMinutes = 0,
            currentPpgMinutes = 15,
        )
        assertEquals(30, enable.syncMinutes)
        assertTrue(enable.syncIntervalChanged)
    }

    // --- generic config classification (live vs restart) ---

    @Test
    fun `live keys apply now and restart keys defer to pending`() {
        val previous = WatchConfig.DEFAULTS
        val desired = previous.copy(
            syncIntervalMin = 30,
            ppgBurstDurationSec = 45,
            profile = Collector.PROFILE_IMU_50HZ,
            accelPeriodUs = 20_000,
            chunkMaxDurationSec = 120,
        )
        val plan = Uploader.planConfigApply(previous, desired, WatchConfig.parse(desired.toJson(), base = previous))
        assertEquals(30, plan.effective.syncIntervalMin)
        assertEquals(45, plan.effective.ppgBurstDurationSec)
        assertEquals(Collector.PROFILE_ECO, plan.effective.profile) // restart: not yet effective
        assertEquals(40_000, plan.effective.accelPeriodUs)
        assertEquals(Collector.PROFILE_IMU_50HZ, plan.pending!!.profile)
        assertEquals(20_000, plan.pending.accelPeriodUs)
        assertEquals(120, plan.pending.chunkMaxDurationSec)
        assertEquals(30, plan.pending.syncIntervalMin) // pending snapshot includes live values
        assertEquals(
            setOf("profile", "accel_period_us", "chunk_max_duration_sec"),
            plan.deferredKeys.map { it.key }.toSet(),
        )
        assertTrue(plan.deferredKeys.all { it.reason == "restart_required" })
        assertTrue(plan.appliedKeys.containsAll(listOf("sync_interval_min", "ppg_burst_duration_sec")))
        assertFalse(plan.appliedKeys.contains("profile"))
        assertEquals("pending_restart", plan.ackStatus)
    }

    @Test
    fun `live-only change leaves no pending bundle and acks applied`() {
        val previous = WatchConfig.DEFAULTS
        val desired = previous.copy(syncIntervalMin = 60, hapticsMuted = true)
        val plan = Uploader.planConfigApply(previous, desired, WatchConfig.parse(desired.toJson(), base = previous))
        assertEquals(null, plan.pending)
        assertTrue(plan.deferredKeys.isEmpty())
        assertEquals("applied", plan.ackStatus)
        assertEquals(60, plan.effective.syncIntervalMin)
        assertTrue(plan.effective.hapticsMuted)
    }

    @Test
    fun `rejected and unsupported keys are carried into the plan`() {
        val previous = WatchConfig.DEFAULTS
        val parse = WatchConfig.parse(
            JSONObject().put("sync_interval_min", "fast").put("mystery_key", 42),
            base = previous,
        )
        val plan = Uploader.planConfigApply(
            previous = previous,
            desired = parse.config,
            parse = parse,
            unsupportedKeys = listOf("location_interval_ms"),
        )
        assertTrue(plan.rejectedKeys.any { it.key == "sync_interval_min" })
        assertEquals(listOf("location_interval_ms", "mystery_key"), plan.ignoredKeys)
        assertFalse(plan.appliedKeys.contains("sync_interval_min"))
    }

    @Test
    fun `ack payload carries both contract and deployed server shapes`() {
        val payload = Uploader.buildConfigAckPayload(
            revision = 14,
            ackStatus = "pending_restart",
            appliedKeys = listOf("sync_interval_min"),
            deferredKeys = listOf(KeyRejection("profile", "restart_required")),
            rejectedKeys = listOf(KeyRejection("sync_interval_min", "type_expected_integer")),
            ignoredKeys = listOf("future_key"),
            effectiveConfig = WatchConfig.DEFAULTS.copy(syncIntervalMin = 30),
            localOverride = JSONObject().put("haptics_muted", true),
        )
        assertEquals(14, payload.getInt("config_revision"))
        assertEquals(14, payload.getInt("revision"))
        assertEquals("pending_restart", payload.getString("ack_status"))
        assertEquals("pending_restart", payload.getString("status"))
        assertEquals("sync_interval_min", payload.getJSONArray("applied").getString(0))
        assertEquals("restart_required", payload.getJSONArray("deferred").getJSONObject(0).getString("reason"))
        assertEquals(30, payload.getJSONObject("effective_config").getInt("sync_interval_min"))
        assertEquals(30, payload.getJSONObject("applied_config").getInt("sync_interval_min"))
        assertTrue(payload.getJSONObject("ack_detail").getJSONObject("local_override").getBoolean("haptics_muted"))
        assertEquals("future_key", payload.getJSONArray("ignored_keys").getString(0))
    }

    // --- sync-success and command-sequence bookkeeping ---

    @Test
    fun `sync is marked complete only when nothing failed and nothing remains`() {
        assertTrue(Uploader.shouldMarkSyncComplete(failedChunks = 0, remainingChunks = 0))
        assertFalse(Uploader.shouldMarkSyncComplete(failedChunks = 1, remainingChunks = 0))
        assertFalse(Uploader.shouldMarkSyncComplete(failedChunks = 0, remainingChunks = 3))
        assertFalse(Uploader.shouldMarkSyncComplete(failedChunks = 2, remainingChunks = 1))
    }

    @Test
    fun `acked command sequence only moves forward`() {
        assertEquals(7, Uploader.nextAckedSequence(current = 5, acked = 7))
        assertEquals(5, Uploader.nextAckedSequence(current = 5, acked = 4))
        assertEquals(5, Uploader.nextAckedSequence(current = 5, acked = 5))
    }
}

package com.potaeto.wear

import com.potaeto.wear.core.SessionManifest
import com.potaeto.wear.storage.PendingSession
import com.potaeto.wear.storage.SessionStore
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

class SessionStoreLogicTest {

    private fun pending(id: String, anchorUtcMs: Long): PendingSession {
        val manifest = SessionManifest(
            sessionId = id,
            devicePseudonym = "wear-edge-01",
            appVersion = "0.3.0",
            firmwareFingerprint = "fp",
            osSdk = 28,
            profile = "eco_continuous",
            status = "completed",
            startedAtIso = "2026-12-08T10:00:00Z",
            tzOffsetMin = 0,
            anchorUtcMs = anchorUtcMs,
            anchorElapsedNs = 0L,
            streams = emptyList(),
        )
        return PendingSession(dir = File(id), manifest = manifest, pendingChunks = emptyList())
    }

    @After
    fun tearDown() {
        SessionStore.markSessionActive(null)
    }

    @Test
    fun `live writer session is protected from stale recovery`() {
        SessionStore.markSessionActive("ws_live")
        assertTrue(SessionStore.isSessionProtected("ws_live"))
        assertFalse(SessionStore.isSessionProtected("ws_old"))
    }

    @Test
    fun `explicit caller hint also protects a session`() {
        assertTrue(SessionStore.isSessionProtected("ws_hint", requestedLiveId = "ws_hint"))
        assertFalse(SessionStore.isSessionProtected("ws_other", requestedLiveId = "ws_hint"))
    }

    @Test
    fun `pending chunks always need upload even for the live session`() {
        SessionStore.markSessionActive("ws_live")
        assertTrue(
            SessionStore.needsUpload(
                sessionId = "ws_live",
                manifestStatus = "recording",
                completedOnServer = false,
                pendingChunks = 3,
            )
        )
    }

    @Test
    fun `live recording session without chunks is not uploaded`() {
        SessionStore.markSessionActive("ws_live")
        assertFalse(
            SessionStore.needsUpload(
                sessionId = "ws_live",
                manifestStatus = "recording",
                completedOnServer = false,
                pendingChunks = 0,
            )
        )
    }

    @Test
    fun `terminal session needs upload until completed on server`() {
        assertTrue(
            SessionStore.needsUpload(
                sessionId = "ws_done",
                manifestStatus = "completed",
                completedOnServer = false,
                pendingChunks = 0,
            )
        )
        assertFalse(
            SessionStore.needsUpload(
                sessionId = "ws_done",
                manifestStatus = "completed",
                completedOnServer = true,
                pendingChunks = 0,
            )
        )
    }

    @Test
    fun `recording manifest without a known live id is still protected`() {
        assertFalse(
            SessionStore.needsUpload(
                sessionId = "ws_recording",
                manifestStatus = "recording",
                completedOnServer = false,
                pendingChunks = 0,
            )
        )
    }

    @Test
    fun `prune only removes completed fully uploaded inactive sessions`() {
        SessionStore.markSessionActive("ws_live")
        assertFalse(SessionStore.shouldPrune("ws_live", completedOnServer = true, remainingChunks = 0))
        assertTrue(SessionStore.shouldPrune("ws_done", completedOnServer = true, remainingChunks = 0))
        assertFalse(SessionStore.shouldPrune("ws_done", completedOnServer = true, remainingChunks = 2))
        assertFalse(SessionStore.shouldPrune("ws_done", completedOnServer = false, remainingChunks = 0))
    }

    @Test
    fun `pending sessions upload oldest first regardless of directory order`() {
        val newest = pending("ws_zzz", anchorUtcMs = 3000L)
        val oldest = pending("ws_aaa", anchorUtcMs = 1000L)
        val middle = pending("ws_mmm", anchorUtcMs = 2000L)
        val sorted = SessionStore.oldestFirst(listOf(newest, oldest, middle))
        assertEquals(listOf("ws_aaa", "ws_mmm", "ws_zzz"), sorted.map { it.manifest.sessionId })
    }
}

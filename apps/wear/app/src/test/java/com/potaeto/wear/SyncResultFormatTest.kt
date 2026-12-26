package com.potaeto.wear

import com.potaeto.wear.transport.UploadSummary
import com.potaeto.wear.transport.Uploader
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class SyncResultFormatTest {

    @Test
    fun `successful sync reports uploaded chunk count`() {
        assertEquals(
            "ok: 34 chunks",
            Uploader.formatSyncResult(UploadSummary(uploadedChunks = 34, failedChunks = 0, remainingChunks = 0)),
        )
    }

    @Test
    fun `nothing to send is still a successful result`() {
        assertEquals(
            "ok: 0 chunks",
            Uploader.formatSyncResult(UploadSummary(uploadedChunks = 0, failedChunks = 0, remainingChunks = 0)),
        )
    }

    @Test
    fun `transport error is reported as a failure`() {
        assertEquals(
            "failed: timeout",
            Uploader.formatSyncResult(UploadSummary(0, 0, 3, error = "timeout")),
        )
    }

    @Test
    fun `pairing errors are human readable`() {
        assertEquals(
            "failed: not paired",
            Uploader.formatSyncResult(UploadSummary(0, 0, 2, error = "not_paired")),
        )
        assertEquals(
            "failed: re-pair needed",
            Uploader.formatSyncResult(UploadSummary(0, 0, 2, error = "re-pair_needed")),
        )
    }

    @Test
    fun `partial sync distinguishes failed chunks from leftovers`() {
        assertEquals(
            "partial: 2 up, 1 failed, 3 left",
            Uploader.formatSyncResult(UploadSummary(uploadedChunks = 2, failedChunks = 1, remainingChunks = 3)),
        )
        assertEquals(
            "partial: 3 left",
            Uploader.formatSyncResult(UploadSummary(uploadedChunks = 2, failedChunks = 0, remainingChunks = 3)),
        )
    }

    @Test
    fun `age label is empty before the first attempt and coarse after`() {
        assertEquals("", Uploader.formatSyncAge(nowMs = 1_000_000, thenMs = 0))
        assertEquals("just now", Uploader.formatSyncAge(nowMs = 1_000_000, thenMs = 999_500))
        assertEquals("2m ago", Uploader.formatSyncAge(nowMs = 1_180_000, thenMs = 1_060_000))
        assertEquals("1h 5m ago", Uploader.formatSyncAge(nowMs = 3_960_000, thenMs = 60_000))
    }

    @Test
    fun `zero-chunk background run does not overwrite a prior real upload count`() {
        val noOp = UploadSummary(uploadedChunks = 0, failedChunks = 0, remainingChunks = 0)
        assertFalse(Uploader.shouldOverwriteSyncResult("ok: 1434 chunks", noOp))
        assertTrue(Uploader.shouldOverwriteSyncResult("", noOp))
        assertTrue(Uploader.shouldOverwriteSyncResult("ok: 0 chunks", noOp))
        assertTrue(Uploader.shouldOverwriteSyncResult("failed: timeout", noOp))
        assertTrue(
            Uploader.shouldOverwriteSyncResult(
                "ok: 1434 chunks",
                UploadSummary(uploadedChunks = 5, failedChunks = 0, remainingChunks = 0),
            ),
        )
        assertTrue(
            Uploader.shouldOverwriteSyncResult(
                "ok: 1434 chunks",
                UploadSummary(uploadedChunks = 0, failedChunks = 0, remainingChunks = 2, error = "wifi_off"),
            ),
        )
        assertTrue(
            Uploader.shouldOverwriteSyncResult(
                "ok: 1434 chunks",
                UploadSummary(uploadedChunks = 0, failedChunks = 0, remainingChunks = 0, uploadedNotes = 1),
            ),
        )
        assertTrue(
            Uploader.shouldOverwriteSyncResult(
                "ok: 1434 chunks",
                UploadSummary(uploadedChunks = 0, failedChunks = 0, remainingChunks = 0, failedNotes = 1, remainingNotes = 1),
            ),
        )
    }
}

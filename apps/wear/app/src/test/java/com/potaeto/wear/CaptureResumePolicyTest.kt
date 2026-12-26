package com.potaeto.wear

import com.potaeto.wear.transport.CaptureResumePolicy
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class CaptureResumePolicyTest {

    @Test
    fun `resumes after process death when capture was wanted and snapshot is inactive`() {
        // The process-death case: persisted intent survived, in-memory
        // snapshot always reads inactive in a fresh process.
        assertTrue(CaptureResumePolicy.shouldResume(captureWanted = true, active = false))
    }

    @Test
    fun `does not resume when capture is already active`() {
        assertFalse(CaptureResumePolicy.shouldResume(captureWanted = true, active = true))
    }

    @Test
    fun `does not resume after intentional stop`() {
        assertFalse(CaptureResumePolicy.shouldResume(captureWanted = false, active = false))
    }

    @Test
    fun `does not resume when neither wanted nor active`() {
        assertFalse(CaptureResumePolicy.shouldResume(captureWanted = false, active = true))
    }

    @Test
    fun `capture resume worker overrides getForegroundInfo for API 28 expedited contract`() {
        val method = com.potaeto.wear.transport.CaptureResumeWorker::class.java
            .getDeclaredMethod("getForegroundInfo")
        assertTrue(method.declaringClass == com.potaeto.wear.transport.CaptureResumeWorker::class.java)
    }
}

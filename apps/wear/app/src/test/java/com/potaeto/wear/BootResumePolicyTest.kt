package com.potaeto.wear

import com.potaeto.wear.acquisition.BootResumePolicy
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class BootResumePolicyTest {

    @Test
    fun `boot completed resumes when capture was wanted and snapshot is inactive`() {
        assertTrue(
            BootResumePolicy.shouldResumeOnBoot(
                action = BootResumePolicy.ACTION_BOOT_COMPLETED,
                captureWanted = true,
                active = false,
            ),
        )
    }

    @Test
    fun `boot completed is a no-op when capture was not wanted`() {
        assertFalse(
            BootResumePolicy.shouldResumeOnBoot(
                action = BootResumePolicy.ACTION_BOOT_COMPLETED,
                captureWanted = false,
                active = false,
            ),
        )
    }

    @Test
    fun `boot completed does not double-start an active capture`() {
        assertFalse(
            BootResumePolicy.shouldResumeOnBoot(
                action = BootResumePolicy.ACTION_BOOT_COMPLETED,
                captureWanted = true,
                active = true,
            ),
        )
    }

    @Test
    fun `package replaced resumes like boot`() {
        assertTrue(
            BootResumePolicy.shouldResumeOnBoot(
                action = BootResumePolicy.ACTION_MY_PACKAGE_REPLACED,
                captureWanted = true,
                active = false,
            ),
        )
    }

    @Test
    fun `unrelated or missing actions never resume`() {
        assertFalse(BootResumePolicy.shouldResumeOnBoot("android.intent.action.TIME_SET", true, false))
        assertFalse(BootResumePolicy.shouldResumeOnBoot(null, true, false))
    }
}

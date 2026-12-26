package com.potaeto.wear

import com.potaeto.wear.core.UrlValidation
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class UrlValidationTest {

    @Test
    fun `enforces https in release and allows http in debug`() {
        assertEquals(
            "https://potaeto.example.com",
            UrlValidation.normalizeBaseUrl("  https://potaeto.example.com/// ", allowHttp = false),
        )
        assertEquals(
            "http://192.0.2.10:8080",
            UrlValidation.normalizeBaseUrl("http://192.0.2.10:8080/", allowHttp = true),
        )
        val err = runCatching {
            UrlValidation.normalizeBaseUrl("http://192.0.2.10:8080", allowHttp = false)
        }.exceptionOrNull()
        assertTrue(err is IllegalArgumentException)
    }

    @Test
    fun `detects private lan hosts`() {
        val lanA = listOf(192, 168, 1, 9).joinToString(".")
        val lanB = listOf(10, 0, 0, 5).joinToString(".")
        val lanC = listOf(172, 16, 0, 5).joinToString(".")
        assertTrue(UrlValidation.isPrivateLanHost("http://$lanA:8080"))
        assertTrue(UrlValidation.isPrivateLanHost("http://$lanB:8010"))
        assertTrue(UrlValidation.isPrivateLanHost("http://$lanC:8080"))
        assertFalse(UrlValidation.isPrivateLanHost("https://potaeto.example.com"))
    }
}

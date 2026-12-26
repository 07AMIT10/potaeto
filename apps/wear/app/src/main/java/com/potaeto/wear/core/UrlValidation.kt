package com.potaeto.wear.core

import java.net.URI

/** Pure JVM validation and normalization for server base URLs. */
object UrlValidation {

    fun normalizeBaseUrl(raw: String, allowHttp: Boolean): String {
        val trimmed = raw.trim().trimEnd('/')
        require(trimmed.isNotEmpty()) { "Server URL must not be empty" }
        val uri = try {
            URI(trimmed)
        } catch (err: Exception) {
            throw IllegalArgumentException("Malformed server URL", err)
        }
        val scheme = uri.scheme?.lowercase()
            ?: throw IllegalArgumentException("Server URL must include scheme")
        val host = uri.host
        require(!host.isNullOrBlank()) { "Server URL must include a host" }
        when (scheme) {
            "https" -> Unit
            "http" -> require(allowHttp) { "Plain HTTP is allowed only in debug builds" }
            else -> throw IllegalArgumentException("Unsupported URL scheme: $scheme")
        }
        return trimmed
    }

    /** True when the host is an RFC1918/loopback LAN target that breaks over BT phone proxy. */
    fun isPrivateLanHost(rawUrl: String): Boolean {
        val host = runCatching { URI(rawUrl).host?.lowercase() }.getOrNull() ?: return false
        if (host == "localhost" || host == "127.0.0.1" || host.endsWith(".local")) return true
        if (host.startsWith("192.168.") || host.startsWith("10.")) return true
        val parts = host.split('.')
        if (parts.size == 4 && parts[0] == "172") {
            val second = parts[1].toIntOrNull() ?: return false
            if (second in 16..31) return true
        }
        return false
    }
}

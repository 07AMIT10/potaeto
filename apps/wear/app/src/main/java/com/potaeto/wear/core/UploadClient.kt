package com.potaeto.wear.core

import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileInputStream
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.nio.charset.StandardCharsets

data class PairResponse(
    val deviceId: String,
    val token: String,
    val userId: String,
)

data class DownlinkCommand(
    val id: String,
    val sequence: Int,
    val action: String,
    val parameters: JSONObject,
    val issuedAt: String,
    val expiresAt: String,
)

/** HTTP response with its status code for endpoints where 200 vs 201 matters. */
data class UploadResponse(
    val status: Int,
    val body: JSONObject,
)

class HttpApiException(
    val status: Int,
    override val message: String,
) : Exception(message) {
    val isRetryable: Boolean get() = status >= 500 || status == 429
    val isConflict: Boolean get() = status == 409
}

fun interface ConnectionOpener {
    fun open(url: URL): HttpURLConnection
}

/**
 * Pure JVM HTTP client for Potaeto `/v1/auth/pair` and `/v1/wearables/...`.
 */
class UploadClient(
    private val baseUrl: String,
    private val token: String = "",
    private val opener: ConnectionOpener = ConnectionOpener { it.openConnection() as HttpURLConnection },
    private val connectTimeoutMs: Int = 15_000,
    private val readTimeoutMs: Int = 25_000,
    private val onServerTimeMs: ((Long) -> Unit)? = null,
) {
    fun pair(code: String, deviceName: String): PairResponse {
        val body = JSONObject().apply {
            put("code", code.trim())
            put("device_name", deviceName.trim())
        }
        val reply = requestJson("POST", "/v1/auth/pair", body, includeAuth = false)
        return PairResponse(
            deviceId = reply.getString("device_id"),
            token = reply.getString("token"),
            userId = reply.getString("user_id"),
        )
    }

    fun health(): JSONObject = requestJson("GET", "/v1/wearables/health", null, includeAuth = true)

    fun putInventory(inventory: JSONObject): JSONObject {
        val body = JSONObject().put("inventory", inventory)
        return requestJson("PUT", "/v1/wearables/inventory", body, includeAuth = true)
    }

    fun registerSession(manifest: SessionManifest): JSONObject {
        val body = JSONObject().apply {
            put("id", manifest.sessionId)
            put("device_pseudonym", manifest.devicePseudonym)
            put("schema_version", manifest.schemaVersion)
            put("app_version", manifest.appVersion)
            put("firmware_fingerprint", manifest.firmwareFingerprint)
            put("os_sdk", manifest.osSdk)
            put("profile", manifest.profile)
            put("started_at", manifest.startedAtIso)
            put("tz_offset_min", manifest.tzOffsetMin)
            put("anchor_utc_ms", manifest.anchorUtcMs)
            put("anchor_elapsed_ns", manifest.anchorElapsedNs)
            put("streams", JSONArray(manifest.streams.map { it.stream }))
            put("manifest", manifest.toJson())
            if (manifest.batteryStart != null) put("battery_start", manifest.batteryStart)
        }
        return requestJson("POST", "/v1/wearables/sessions", body, includeAuth = true)
    }

    fun getSession(sessionId: String): JSONObject {
        return requestJson("GET", "/v1/wearables/sessions/$sessionId", null, includeAuth = true)
    }

    fun putChunk(meta: ChunkMeta, gzFile: File): JSONObject {
        val url = URL("$baseUrl/v1/wearables/sessions/${meta.sessionId}/chunks/${meta.chunkId}")
        val conn = opener.open(url)
        conn.requestMethod = "PUT"
        conn.connectTimeout = connectTimeoutMs
        conn.readTimeout = readTimeoutMs
        conn.doOutput = true
        conn.setRequestProperty("Authorization", "Bearer $token")
        conn.setRequestProperty("Content-Type", "application/gzip")
        conn.setRequestProperty("X-Potaeto-SHA256", meta.sha256)
        conn.setRequestProperty("X-Potaeto-Stream", meta.stream)
        conn.setRequestProperty("X-Potaeto-Sequence", meta.sequence.toString())
        conn.setRequestProperty("X-Potaeto-Samples", meta.sampleCount.toString())
        if (meta.firstElapsedNs != null) conn.setRequestProperty("X-Potaeto-First-Ns", meta.firstElapsedNs.toString())
        if (meta.lastElapsedNs != null) conn.setRequestProperty("X-Potaeto-Last-Ns", meta.lastElapsedNs.toString())
        if (meta.firstUtcMs != null) conn.setRequestProperty("X-Potaeto-First-Utc-Ms", meta.firstUtcMs.toString())
        if (meta.lastUtcMs != null) conn.setRequestProperty("X-Potaeto-Last-Utc-Ms", meta.lastUtcMs.toString())
        conn.setFixedLengthStreamingMode(gzFile.length())

        try {
            FileInputStream(gzFile).use { input ->
                conn.outputStream.use { output ->
                    val buf = ByteArray(16 * 1024)
                    while (true) {
                        val n = input.read(buf)
                        if (n <= 0) break
                        output.write(buf, 0, n)
                    }
                }
            }
            return readResponse(conn)
        } finally {
            conn.disconnect()
        }
    }

    fun completeSession(manifest: SessionManifest): JSONObject {
        val body = JSONObject().apply {
            put("ended_at", manifest.endedAtIso ?: manifest.startedAtIso)
            put("status", if (manifest.status == "abandoned") "abandoned" else "completed")
            put("observed", manifest.observed)
            if (manifest.batteryEnd != null) put("battery_end", manifest.batteryEnd)
        }
        return requestJson(
            "POST",
            "/v1/wearables/sessions/${manifest.sessionId}/complete",
            body,
            includeAuth = true,
        )
    }

    fun analyzeSession(sessionId: String): JSONObject {
        return requestJson(
            "POST",
            "/v1/wearables/sessions/$sessionId/analyze",
            JSONObject(),
            includeAuth = true,
        )
    }

    fun pollCommands(afterSequence: Int): List<DownlinkCommand> {
        val reply = requestJson("GET", "/v1/wearables/commands?after=$afterSequence", null, includeAuth = true)
        val arr = reply.optJSONArray("commands") ?: return emptyList()
        return buildList {
            for (i in 0 until arr.length()) {
                val item = arr.getJSONObject(i)
                add(
                    DownlinkCommand(
                        id = item.getString("id"),
                        sequence = item.getInt("sequence"),
                        action = item.getString("action"),
                        parameters = item.optJSONObject("parameters") ?: JSONObject(),
                        issuedAt = item.getString("issued_at"),
                        expiresAt = item.getString("expires_at"),
                    )
                )
            }
        }
    }

    /**
     * Desired-state config envelope; `unchanged:true` (no config key) when since == desired.
     * When [appVersionCode] is supplied the server filters keys by what this build understands.
     */
    fun getConfig(sinceRevision: Int, appVersionCode: Int? = null): JSONObject {
        val version = appVersionCode?.let { "&app_version_code=$it" }.orEmpty()
        return requestJson("GET", "/v1/wearables/config?since_revision=$sinceRevision$version", null, includeAuth = true)
    }

    /** Ack one fetched config revision. Payload shape is built by Uploader.buildConfigAckPayload. */
    fun ackConfig(payload: JSONObject): JSONObject =
        requestJson("POST", "/v1/wearables/config/ack", payload, includeAuth = true)

    fun ackCommand(commandId: String, accepted: Boolean, result: JSONObject = JSONObject()): JSONObject {
        val body = JSONObject().apply {
            put("accepted", accepted)
            put("result", result)
        }
        return requestJson("POST", "/v1/wearables/commands/$commandId/ack", body, includeAuth = true)
    }

    fun postAudioClip(
        clipId: String,
        sessionId: String?,
        durationMs: Long,
        sampleRate: Int,
        sha256: String,
        wavFile: File,
        chainId: String? = null,
        partIndex: Int = 0,
        isFinal: Boolean = true,
        capturedUtcMs: Long? = null,
        clockSource: String? = null,
    ): JSONObject = postAudioClipResponse(
        clipId = clipId,
        sessionId = sessionId,
        durationMs = durationMs,
        sampleRate = sampleRate,
        sha256 = sha256,
        wavFile = wavFile,
        chainId = chainId,
        partIndex = partIndex,
        isFinal = isFinal,
        capturedUtcMs = capturedUtcMs,
        clockSource = clockSource,
    ).body

    /** Same as [postAudioClip] but preserves the HTTP status (200 replay vs 201 created). */
    fun postAudioClipResponse(
        clipId: String,
        sessionId: String?,
        durationMs: Long,
        sampleRate: Int,
        sha256: String,
        wavFile: File,
        chainId: String? = null,
        partIndex: Int = 0,
        isFinal: Boolean = true,
        capturedUtcMs: Long? = null,
        clockSource: String? = null,
    ): UploadResponse {
        val qs = buildString {
            append("?clip_id=").append(URLEncoder.encode(clipId, "UTF-8"))
            if (!sessionId.isNullOrBlank()) {
                append("&session_id=").append(URLEncoder.encode(sessionId, "UTF-8"))
            }
            append("&duration_ms=").append(durationMs)
            append("&sample_rate=").append(sampleRate)
            if (!chainId.isNullOrBlank()) {
                append("&chain_id=").append(URLEncoder.encode(chainId, "UTF-8"))
                append("&part_index=").append(partIndex)
                append("&is_final=").append(isFinal)
            }
            if (capturedUtcMs != null && capturedUtcMs > 0L) {
                append("&captured_utc_ms=").append(capturedUtcMs)
            }
            if (!clockSource.isNullOrBlank()) {
                append("&clock_source=").append(URLEncoder.encode(clockSource, "UTF-8"))
            }
        }
        val url = URL("$baseUrl/v1/wearables/audio$qs")
        val conn = opener.open(url)
        conn.requestMethod = "POST"
        conn.connectTimeout = connectTimeoutMs
        conn.readTimeout = readTimeoutMs
        conn.doOutput = true
        conn.setRequestProperty("Authorization", "Bearer $token")
        conn.setRequestProperty("Content-Type", "audio/wav")
        conn.setRequestProperty("X-Potaeto-SHA256", sha256)
        conn.setFixedLengthStreamingMode(wavFile.length())
        try {
            FileInputStream(wavFile).use { input ->
                conn.outputStream.use { output ->
                    val buf = ByteArray(8192)
                    while (true) {
                        val n = input.read(buf)
                        if (n <= 0) break
                        output.write(buf, 0, n)
                    }
                }
            }
            return readResponseWithStatus(conn)
        } finally {
            conn.disconnect()
        }
    }

    private fun requestJson(
        method: String,
        path: String,
        body: JSONObject?,
        includeAuth: Boolean,
    ): JSONObject {
        // Validate before opening a connection: a require() failure after open()
        // used to leak the connection because the try/finally had not started yet.
        if (includeAuth) {
            require(token.isNotBlank()) { "Wearable device token is not configured" }
        }
        val url = URL("$baseUrl$path")
        val conn = opener.open(url)
        try {
            conn.requestMethod = method
            conn.connectTimeout = connectTimeoutMs
            conn.readTimeout = readTimeoutMs
            conn.setRequestProperty("Accept", "application/json")
            if (includeAuth) {
                conn.setRequestProperty("Authorization", "Bearer $token")
            }
            if (body != null) {
                val bytes = body.toString().toByteArray(StandardCharsets.UTF_8)
                conn.doOutput = true
                conn.setRequestProperty("Content-Type", "application/json; charset=utf-8")
                conn.setFixedLengthStreamingMode(bytes.size)
                conn.outputStream.use { it.write(bytes) }
            }
            return readResponse(conn)
        } finally {
            conn.disconnect()
        }
    }

    private fun readResponse(conn: HttpURLConnection): JSONObject =
        readResponseWithStatus(conn).body

    private fun readResponseWithStatus(conn: HttpURLConnection): UploadResponse {
        val status = conn.responseCode
        val headerDateMs = runCatching { conn.date }.getOrDefault(0L)
        val stream = if (status in 200..299) conn.inputStream else conn.errorStream
        val text = stream?.bufferedReader(StandardCharsets.UTF_8)?.use { it.readText() }.orEmpty()
        val parsed = if (text.isBlank()) {
            JSONObject()
        } else {
            runCatching { JSONObject(text) }.getOrNull()
        }
        val bodyServerMs = parsed?.optLong("server_time_ms", 0L) ?: 0L
        val serverTimeMs = when {
            bodyServerMs > 0L -> bodyServerMs
            headerDateMs > 0L -> headerDateMs
            else -> 0L
        }
        if (serverTimeMs > 0L) {
            onServerTimeMs?.invoke(serverTimeMs)
        }
        if (status !in 200..299) {
            throw HttpApiException(status, "HTTP $status")
        }
        return UploadResponse(status = status, body = parsed ?: JSONObject(text))
    }
}

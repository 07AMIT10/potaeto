package com.potaeto.wear

import com.potaeto.wear.core.ChunkWriter
import com.potaeto.wear.core.HttpApiException
import com.potaeto.wear.core.SessionManifest
import com.potaeto.wear.core.StreamDescriptor
import com.potaeto.wear.core.UploadClient
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.BufferedInputStream
import java.io.ByteArrayOutputStream
import java.io.File
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import java.nio.charset.StandardCharsets
import java.util.concurrent.Executors

class UploadClientTest {

    @Rule
    @JvmField
    val tmp = TemporaryFolder()

    private lateinit var serverSocket: ServerSocket
    private val serverExec = Executors.newSingleThreadExecutor()
    private lateinit var baseUrl: String

    @Volatile
    private var running = true

    @Volatile
    private var nextPutStatus = 201

    @Volatile
    private var lastObservedSha = ""

    @Volatile
    private var lastAuthHeader = ""

    @Volatile
    private var lastRequestTarget = ""

    @Before
    fun setUp() {
        serverSocket = ServerSocket(0, 16, InetAddress.getByName("127.0.0.1"))
        baseUrl = "http://127.0.0.1:${serverSocket.localPort}"
        serverExec.execute {
            while (running) {
                val sock = runCatching { serverSocket.accept() }.getOrNull() ?: break
                runCatching { handleConnection(sock) }
            }
        }
    }

    @After
    fun tearDown() {
        running = false
        runCatching { serverSocket.close() }
        serverExec.shutdownNow()
    }

    private fun handleConnection(sock: Socket) {
        sock.use { s ->
            val input = BufferedInputStream(s.getInputStream())
            val headerBytes = ByteArrayOutputStream()
            var prev4 = 0
            while (true) {
                val b = input.read()
                if (b < 0) return
                headerBytes.write(b)
                prev4 = ((prev4 shl 8) or (b and 0xFF))
                if (prev4 == 0x0D0A0D0A) break
            }
            val headerText = headerBytes.toString("ISO_8859_1")
            val lines = headerText.split("\r\n").filter { it.isNotEmpty() }
            if (lines.isEmpty()) return
            val parts = lines[0].split(" ")
            lastRequestTarget = parts[1]
            val path = parts[1].substringBefore("?")
            val headers = LinkedHashMap<String, String>()
            for (line in lines.drop(1)) {
                val idx = line.indexOf(':')
                if (idx > 0) {
                    headers[line.substring(0, idx).trim().lowercase()] = line.substring(idx + 1).trim()
                }
            }
            val contentLength = headers["content-length"]?.toIntOrNull() ?: 0
            if (contentLength > 0) {
                val buf = ByteArray(contentLength)
                var read = 0
                while (read < contentLength) {
                    val n = input.read(buf, read, contentLength - read)
                    if (n <= 0) break
                    read += n
                }
            }

            lastAuthHeader = headers["authorization"] ?: lastAuthHeader

            val (status, respBody) = when {
                path == "/v1/auth/pair" ->
                    200 to """{"device_id":"d_123","token":"tok_abc","user_id":"u_local"}"""
                path == "/v1/wearables/health" ->
                    200 to """{"ok":true,"device_id":"d_123","server_time_ms":1797960445123}"""
                path.contains("/chunks/") -> {
                    lastObservedSha = headers["x-potaeto-sha256"] ?: ""
                    val body = if (nextPutStatus in 200..299) {
                        """{"duplicate":${nextPutStatus == 200},"chunk":{"chunk_id":"c1"}}"""
                    } else {
                        """{"detail":"error"}"""
                    }
                    nextPutStatus to body
                }
                path.endsWith("/complete") ->
                    200 to """{"status":"completed"}"""
                path == "/v1/wearables/sessions" ->
                    201 to """{"id":"ws_1"}"""
                path == "/v1/wearables/commands" ->
                    200 to """{"commands":[{"id":"wcmd_1","sequence":1,"action":"haptic_pattern","parameters":{"pattern_id":"ack_short"},"issued_at":"2026-12-08T10:00:00Z","expires_at":"2026-12-08T10:01:00Z"}]}"""
                path == "/v1/wearables/config" ->
                    200 to """{"unchanged":true,"config_revision":3,"desired_revision":3}"""
                path.endsWith("/ack") ->
                    200 to """{"status":"acked"}"""
                else ->
                    404 to """{"detail":"not found"}"""
            }

            val bodyBytes = respBody.toByteArray(StandardCharsets.UTF_8)
            val respHeader = (
                "HTTP/1.1 $status OK\r\n" +
                    "Content-Type: application/json\r\n" +
                    "Date: Tue, 22 Dec 2026 17:27:25 GMT\r\n" +
                    "Content-Length: ${bodyBytes.size}\r\n" +
                    "Connection: close\r\n\r\n"
                ).toByteArray(StandardCharsets.ISO_8859_1)
            val out = s.getOutputStream()
            out.write(respHeader)
            out.write(bodyBytes)
            out.flush()
        }
    }

    /** Minimal connection that fails once the client starts reading the response. */
    private class FailingConnection(url: java.net.URL) : java.net.HttpURLConnection(url) {
        var disconnected = false

        override fun connect() = Unit

        override fun disconnect() {
            disconnected = true
        }

        override fun usingProxy(): Boolean = false

        override fun getResponseCode(): Int = throw java.io.IOException("boom")
    }

    @Test
    fun `connection is disconnected when a request fails after open`() {
        val conn = FailingConnection(java.net.URL("http://127.0.0.1:1/v1/wearables/health"))
        val client = UploadClient(
            baseUrl = "http://127.0.0.1:1",
            token = "tok",
            opener = { conn },
        )
        val err = runCatching { client.health() }.exceptionOrNull()
        assertTrue(err is java.io.IOException)
        assertTrue(conn.disconnected)
    }

    @Test
    fun `blank token fails before opening a connection`() {
        var opened = 0
        val client = UploadClient(
            baseUrl = "http://127.0.0.1:1",
            token = "   ",
            opener = { url ->
                opened += 1
                url.openConnection() as java.net.HttpURLConnection
            },
        )
        val err = runCatching { client.health() }.exceptionOrNull()
        assertTrue(err is IllegalArgumentException)
        assertEquals(0, opened)
    }

    @Test
    fun `pair chunk upload duplicate conflict server error and command poll`() {
        val anon = UploadClient(baseUrl)
        val pair = anon.pair("0123456789abcdef0123456789abcdef", "wear-edge-01")
        assertEquals("d_123", pair.deviceId)
        assertEquals("tok_abc", pair.token)

        val client = UploadClient(baseUrl, token = pair.token)
        assertTrue(client.health().getBoolean("ok"))
        assertEquals("Bearer tok_abc", lastAuthHeader)

        val dir = tmp.newFolder("up")
        val writer = ChunkWriter(dir, "ws_1", "accelerometer")
        writer.append(1000L, 2000L, 3, floatArrayOf(0f, 0f, 9.8f))
        val meta = writer.close()!!
        val gzFile = File(dir, meta.gzFileName)

        val manifest = SessionManifest(
            sessionId = "ws_1",
            devicePseudonym = "wear-edge-01",
            appVersion = "0.1.0",
            firmwareFingerprint = "fp",
            osSdk = 28,
            profile = "imu_50hz",
            status = "completed",
            startedAtIso = "2026-12-08T10:00:00Z",
            endedAtIso = "2026-12-08T10:01:00Z",
            tzOffsetMin = 0,
            anchorUtcMs = 1000L,
            anchorElapsedNs = 2000L,
            streams = listOf(StreamDescriptor("accelerometer", 1, "", "a", "v", 20000, 0, 20000, 0, true)),
        )
        client.registerSession(manifest)

        nextPutStatus = 201
        client.putChunk(meta, gzFile)
        assertEquals(meta.sha256, lastObservedSha)

        nextPutStatus = 200
        assertTrue(client.putChunk(meta, gzFile).getBoolean("duplicate"))

        nextPutStatus = 409
        val conflict = runCatching { client.putChunk(meta, gzFile) }.exceptionOrNull() as HttpApiException
        assertTrue(conflict.isConflict)

        nextPutStatus = 500
        val serverErr = runCatching { client.putChunk(meta, gzFile) }.exceptionOrNull() as HttpApiException
        assertTrue(serverErr.isRetryable)

        assertEquals("completed", client.completeSession(manifest).getString("status"))

        val cmds = client.pollCommands(0)
        assertEquals(1, cmds.size)
        assertEquals("haptic_pattern", cmds[0].action)
        assertEquals("acked", client.ackCommand("wcmd_1", true, JSONObject().put("ok", true)).getString("status"))

        val cfg = client.getConfig(sinceRevision = 3)
        assertEquals("/v1/wearables/config?since_revision=3", lastRequestTarget)
        assertTrue(cfg.getBoolean("unchanged"))
        assertEquals(3, cfg.getInt("config_revision"))
        val ackPayload = JSONObject()
            .put("config_revision", 3)
            .put("ack_status", "applied")
            .put("effective_config", JSONObject().put("sync_interval_min", 30))
        assertEquals("acked", client.ackConfig(ackPayload).getString("status"))
    }

    @Test
    fun `onServerTimeMs prefers body server_time_ms and falls back to HTTP Date header`() {
        val observed = mutableListOf<Long>()
        val client = UploadClient(baseUrl, token = "tok_abc", onServerTimeMs = { observed += it })
        client.health()
        assertEquals(1_797_960_445_123L, observed.last())

        client.getConfig(sinceRevision = 3)
        assertEquals(1_797_960_445_000L, observed.last())
    }

    @Test
    fun `config fetch sends app version code when provided`() {
        val client = UploadClient(baseUrl, token = "tok_abc")
        client.getConfig(sinceRevision = 3, appVersionCode = 5)
        assertEquals("/v1/wearables/config?since_revision=3&app_version_code=5", lastRequestTarget)
        client.getConfig(sinceRevision = 0, appVersionCode = 5)
        assertEquals("/v1/wearables/config?since_revision=0&app_version_code=5", lastRequestTarget)
        client.getConfig(sinceRevision = 3)
        assertEquals("/v1/wearables/config?since_revision=3", lastRequestTarget)
    }
}

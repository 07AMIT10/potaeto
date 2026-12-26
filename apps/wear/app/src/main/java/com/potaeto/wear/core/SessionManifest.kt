package com.potaeto.wear.core

import org.json.JSONArray
import org.json.JSONObject

data class StreamDescriptor(
    val stream: String,
    val sensorType: Int,
    val sensorStringType: String,
    val sensorName: String,
    val sensorVendor: String,
    val requestedPeriodUs: Int,
    val requestedMaxLatencyUs: Int,
    val minDelayUs: Int,
    val fifoMaxEventCount: Int,
    val registered: Boolean,
    val note: String? = null,
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("stream", stream)
        put("sensor_type", sensorType)
        put("sensor_string_type", sensorStringType)
        put("sensor_name", sensorName)
        put("sensor_vendor", sensorVendor)
        put("requested_period_us", requestedPeriodUs)
        put("requested_max_latency_us", requestedMaxLatencyUs)
        put("min_delay_us", minDelayUs)
        put("fifo_max_event_count", fifoMaxEventCount)
        put("registered", registered)
        if (note != null) put("note", note)
    }

    companion object {
        fun fromJson(obj: JSONObject): StreamDescriptor = StreamDescriptor(
            stream = obj.getString("stream"),
            sensorType = obj.getInt("sensor_type"),
            sensorStringType = obj.optString("sensor_string_type", ""),
            sensorName = obj.optString("sensor_name", ""),
            sensorVendor = obj.optString("sensor_vendor", ""),
            requestedPeriodUs = obj.getInt("requested_period_us"),
            requestedMaxLatencyUs = obj.optInt("requested_max_latency_us", 0),
            minDelayUs = obj.optInt("min_delay_us", 0),
            fifoMaxEventCount = obj.optInt("fifo_max_event_count", 0),
            registered = obj.optBoolean("registered", false),
            note = if (obj.has("note") && !obj.isNull("note")) obj.getString("note") else null,
        )
    }
}

data class SessionManifest(
    val schemaVersion: Int = 1,
    val sessionId: String,
    val devicePseudonym: String,
    val appVersion: String,
    val firmwareFingerprint: String,
    val osSdk: Int,
    val profile: String,
    val status: String,
    val startedAtIso: String,
    val endedAtIso: String? = null,
    val tzOffsetMin: Int,
    val anchorUtcMs: Long,
    val anchorElapsedNs: Long,
    val streams: List<StreamDescriptor>,
    val observed: JSONObject = JSONObject(),
    val batteryStart: Int? = null,
    val batteryEnd: Int? = null,
    val notes: List<String> = emptyList(),
    val registeredOnServer: Boolean = false,
    val completedOnServer: Boolean = false,
    /** Desired config revision this capture started under (null = no server config yet). */
    val configRevision: Int? = null,
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("schema_version", schemaVersion)
        put("session_id", sessionId)
        put("device_pseudonym", devicePseudonym)
        put("app_version", appVersion)
        put("firmware_fingerprint", firmwareFingerprint)
        put("os_sdk", osSdk)
        put("profile", profile)
        put("status", status)
        put("started_at", startedAtIso)
        if (endedAtIso != null) put("ended_at", endedAtIso)
        put("tz_offset_min", tzOffsetMin)
        put("anchor_utc_ms", anchorUtcMs)
        put("anchor_elapsed_ns", anchorElapsedNs)
        put("streams", JSONArray().apply { streams.forEach { put(it.toJson()) } })
        put("observed", observed)
        if (batteryStart != null) put("battery_start", batteryStart)
        if (batteryEnd != null) put("battery_end", batteryEnd)
        put("notes", JSONArray(notes))
        put("registered_on_server", registeredOnServer)
        put("completed_on_server", completedOnServer)
        if (configRevision != null) put("config_revision", configRevision)
    }

    companion object {
        fun fromJson(obj: JSONObject): SessionManifest {
            val streamsArr = obj.optJSONArray("streams") ?: JSONArray()
            val streams = buildList {
                for (i in 0 until streamsArr.length()) {
                    add(StreamDescriptor.fromJson(streamsArr.getJSONObject(i)))
                }
            }
            val notesArr = obj.optJSONArray("notes") ?: JSONArray()
            val notes = buildList {
                for (i in 0 until notesArr.length()) {
                    add(notesArr.getString(i))
                }
            }
            return SessionManifest(
                schemaVersion = obj.optInt("schema_version", 1),
                sessionId = obj.getString("session_id"),
                devicePseudonym = obj.optString("device_pseudonym", ""),
                appVersion = obj.optString("app_version", ""),
                firmwareFingerprint = obj.optString("firmware_fingerprint", ""),
                osSdk = obj.optInt("os_sdk", 28),
                profile = obj.optString("profile", "custom"),
                status = obj.optString("status", "recording"),
                startedAtIso = obj.getString("started_at"),
                endedAtIso = if (obj.has("ended_at") && !obj.isNull("ended_at")) obj.getString("ended_at") else null,
                tzOffsetMin = obj.optInt("tz_offset_min", 0),
                anchorUtcMs = obj.getLong("anchor_utc_ms"),
                anchorElapsedNs = obj.getLong("anchor_elapsed_ns"),
                streams = streams,
                observed = obj.optJSONObject("observed") ?: JSONObject(),
                batteryStart = if (obj.has("battery_start") && !obj.isNull("battery_start")) obj.getInt("battery_start") else null,
                batteryEnd = if (obj.has("battery_end") && !obj.isNull("battery_end")) obj.getInt("battery_end") else null,
                notes = notes,
                registeredOnServer = obj.optBoolean("registered_on_server", false),
                completedOnServer = obj.optBoolean("completed_on_server", false),
                configRevision = if (obj.has("config_revision") && !obj.isNull("config_revision")) {
                    obj.optInt("config_revision")
                } else {
                    null
                },
            )
        }
    }
}

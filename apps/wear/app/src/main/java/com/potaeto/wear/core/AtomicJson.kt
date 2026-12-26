package com.potaeto.wear.core

import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.nio.charset.StandardCharsets

/** Atomic JSON file read/write helper (temp file + fsync + rename). */
object AtomicJson {

    fun write(target: File, json: JSONObject) {
        writeString(target, json.toString())
    }

    fun writeString(target: File, content: String) {
        val parent = target.parentFile
        if (parent != null && !parent.exists()) {
            parent.mkdirs()
        }
        val tmp = File(parent ?: File("."), ".${target.name}.${System.nanoTime()}.tmp")
        try {
            FileOutputStream(tmp).use { fos ->
                fos.write(content.toByteArray(StandardCharsets.UTF_8))
                fos.flush()
                fos.fd.sync()
            }
            if (target.exists() && !target.delete()) {
                // On POSIX renameTo atomically replaces, keep fallback delete best-effort
            }
            if (!tmp.renameTo(target)) {
                tmp.copyTo(target, overwrite = true)
                tmp.delete()
            }
        } catch (err: Exception) {
            tmp.delete()
            throw err
        }
    }

    fun readObject(file: File): JSONObject {
        val text = file.readText(StandardCharsets.UTF_8)
        return JSONObject(text)
    }

    fun readArray(file: File): JSONArray {
        val text = file.readText(StandardCharsets.UTF_8)
        return JSONArray(text)
    }
}

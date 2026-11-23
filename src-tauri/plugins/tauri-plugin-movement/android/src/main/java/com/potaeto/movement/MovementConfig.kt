package com.potaeto.movement

import android.content.Context
import android.content.SharedPreferences
import android.content.pm.ApplicationInfo
import android.net.Uri
import android.util.Log
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey

/** What the background uploader needs to reach the owner's core. */
data class MovementUploadConfig(val baseUrl: String, val token: String)

/**
 * App-private storage for the core URL and the device bearer token.
 *
 * The WebView can be suspended or destroyed while a finished walk is still
 * waiting to upload, so the uploader cannot read `localStorage`; the JS bridge
 * calls `configure(baseUrl, token)` before `start`/`arm` and the Kotlin side
 * keeps the pair in [EncryptedSharedPreferences].
 *
 * HTTPS is required in release builds. Plain HTTP is accepted only in a
 * debuggable build, where the core may be a LAN address during development.
 * Nothing here is ever logged beyond a generic failure class; neither value
 * appears in logcat.
 */
class MovementConfig(context: Context) {

  companion object {
    private const val TAG = "PotaetoMovementConfig"
    private const val FILE_NAME = "movement_secure_config"
    private const val KEY_BASE_URL = "base_url"
    private const val KEY_TOKEN = "device_token"

    /**
     * True when [raw] is an absolute URL that may be persisted.
     *
     * `https` is always accepted; `http` only when the APK is debuggable.
     */
    fun isAcceptableBaseUrl(raw: String, debuggable: Boolean): Boolean {
      val uri = runCatching { Uri.parse(raw) }.getOrNull() ?: return false
      val scheme = uri.scheme?.lowercase() ?: return false
      if (uri.host.isNullOrBlank()) return false
      return when (scheme) {
        "https" -> true
        "http" -> debuggable
        else -> false
      }
    }
  }

  private val appContext = context.applicationContext

  private fun prefs(): SharedPreferences {
    val masterKey = MasterKey.Builder(appContext)
      .setKeyScheme(MasterKey.KeyScheme.AES256_GCM)
      .build()
    return EncryptedSharedPreferences.create(
      appContext,
      FILE_NAME,
      masterKey,
      EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
      EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
    )
  }

  private fun isDebuggable(): Boolean =
    (appContext.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) != 0

  /**
   * Validates and persists the pair.
   *
   * @throws IllegalArgumentException when the URL is not absolute/HTTPS (or LAN
   *   HTTP in release) or either value is blank.
   */
  fun save(baseUrl: String, token: String) {
    val normalized = baseUrl.trim().trimEnd('/')
    require(normalized.isNotEmpty()) { "movement: baseUrl must not be empty" }
    require(token.isNotBlank()) { "movement: token must not be empty" }
    require(isAcceptableBaseUrl(normalized, isDebuggable())) {
      "movement: baseUrl must be HTTPS in release builds"
    }
    prefs().edit()
      .putString(KEY_BASE_URL, normalized)
      .putString(KEY_TOKEN, token.trim())
      .apply()
  }

  /**
   * Reads the stored pair, or `null` when nothing was configured or the
   * keystore-backed store cannot be opened (for example after a backup restore
   * on a new device). A missing pair is not an error: capture still works and
   * the rows wait for the next `configure`.
   */
  fun read(): MovementUploadConfig? {
    val stored = runCatching { prefs() }
      .getOrElse {
        Log.w(TAG, "secure store unavailable: ${it.javaClass.simpleName}")
        return null
      }
    val baseUrl = stored.getString(KEY_BASE_URL, null)?.trim().orEmpty()
    val token = stored.getString(KEY_TOKEN, null)?.trim().orEmpty()
    if (baseUrl.isEmpty() || token.isEmpty()) return null
    return MovementUploadConfig(baseUrl, token)
  }
}

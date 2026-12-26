package com.potaeto.wear.transport

import android.content.Context
import android.content.SharedPreferences
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey

/**
 * Android Keystore AES/GCM-backed storage for the watch bearer token.
 * Fails loudly when Keystore encryption is unavailable instead of silently storing plaintext.
 */
class TokenVault(context: Context) {

    companion object {
        private const val FILE_NAME = "potaeto_wear_token_vault"
        private const val KEY_TOKEN = "device_token"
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

    fun saveToken(token: String) {
        val trimmed = token.trim()
        require(trimmed.isNotEmpty()) { "Token must not be empty" }
        val stored = prefs().edit().putString(KEY_TOKEN, trimmed).commit()
        check(stored) { "Failed to persist encrypted device token" }
    }

    fun loadToken(): String? {
        return runCatching { prefs().getString(KEY_TOKEN, null)?.trim()?.ifEmpty { null } }.getOrNull()
    }

    fun clearToken() {
        runCatching { prefs().edit().remove(KEY_TOKEN).commit() }
    }
}

package com.potaeto.wear.core

import android.content.Context

/** Real package version, replacing the old hard-coded strings in manifest/inventory. */
data class AppVersion(val versionCode: Int, val versionName: String) {
    companion object {
        @Suppress("DEPRECATION")
        fun current(context: Context): AppVersion = runCatching {
            val info = context.packageManager.getPackageInfo(context.packageName, 0)
            AppVersion(info.versionCode, info.versionName?.takeIf { it.isNotBlank() } ?: "0.5.0")
        }.getOrDefault(AppVersion(5, "0.5.0"))
    }
}

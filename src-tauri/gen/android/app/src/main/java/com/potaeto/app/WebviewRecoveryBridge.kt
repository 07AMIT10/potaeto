package com.potaeto.app

/**
 * Kotlin -> Rust bridge for the Android relaunch recovery
 * (tauri-apps/tauri#15671).
 *
 * `libpotaeto_desktop.so` is already loaded by `Rust` before any Activity is
 * created, so the symbol resolves without an explicit `System.loadLibrary`.
 * The Rust side only rebuilds when the process really has no window, which
 * keeps a cold start and a normal foreground resume untouched.
 */
object WebviewRecoveryBridge {
  /**
   * Asks Rust to rebuild the Tauri window when the resumed Activity has no
   * WebView. Safe to call at any time: it is a no-op while a window exists.
   */
  external fun nativeEnsureWebview()
}

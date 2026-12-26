package com.potaeto.app

import android.content.Intent
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.util.Log
import android.webkit.WebView
import androidx.activity.enableEdgeToEdge
import com.potaeto.movement.MovementPrefs
import com.potaeto.movement.MovementVisibility

class MainActivity : TauriActivity() {
  private var webView: WebView? = null

  private val mainHandler = Handler(Looper.getMainLooper())

  /**
   * Pending delayed [KeepAliveService.stop] posted by [onResume]. Cancelled in
   * [onPause] so a quick pause/resume cycle cannot stop a service that was just
   * started and has not reached `onCreate`/`startForeground` yet.
   */
  private var pendingStop: Runnable? = null

  /** Pending relaunch-recovery check posted by [onResume]. */
  private var pendingWebviewCheck: Runnable? = null

  /**
   * A `potaeto://journal/record` intent (Telegram reminder tap, §10.11)
   * waiting for a WebView to receive the `#/journal/record` hash route.
   * Set in [onCreate]/[onNewIntent], consumed in [onWebViewCreate] and on
   * warm starts — the same pending-flag shape as the webview-recovery
   * relaunch check below.
   */
  private var pendingJournalRecordRoute = false
  private var journalRouteAttempts = 0

  override fun onCreate(savedInstanceState: Bundle?) {
    enableEdgeToEdge()
    RendererRecovery.attach(this)
    super.onCreate(savedInstanceState)
    if (isJournalRecordIntent(intent)) pendingJournalRecordRoute = true
    // onWebViewCreate may already have run during super (flag still false
    // then); re-trigger now that the flag is set. Harmless when no WebView
    // exists yet — onWebViewCreate reschedules once attached.
    scheduleJournalRecordRoute()
  }

  override fun onNewIntent(intent: Intent) {
    super.onNewIntent(intent)
    setIntent(intent)
    if (isJournalRecordIntent(intent)) {
      pendingJournalRecordRoute = true
      journalRouteAttempts = 0
      scheduleJournalRecordRoute()
    }
  }

  // Called by WryActivity.setWebView() for the first WebView and again after a
  // configuration-change relaunch, i.e. exactly when a recovery succeeded.
  override fun onWebViewCreate(webView: WebView) {
    super.onWebViewCreate(webView)
    this.webView = webView
    RendererRecovery.onWebViewAttached(this, webView)
    scheduleJournalRecordRoute()
  }

  override fun onResume() {
    super.onResume()
    RendererRecovery.setVisible(this, true)
    MovementVisibility.set(this, true)
    // Visible again: the picker/Home round trip is over, so the host no longer
    // needs the foreground-service adj. Delay the stop by one second: a quick
    // pause/resume can resume before the just-started service reached
    // onCreate/startForeground, and stopping it then re-arms the platform's
    // ForegroundServiceDidNotStartInTimeException. onPause cancels this.
    scheduleStop()
    scheduleWebviewCheck()
    // A deep-link intent that arrived while paused (or whose WebView was
    // recreated during recovery) gets another bounded delivery attempt.
    scheduleJournalRecordRoute()
  }

  override fun onPause() {
    cancelPendingStop()
    RendererRecovery.setVisible(this, false)
    MovementVisibility.set(this, false)
    // The step watcher already holds a long-lived `health` foreground service
    // while armed; adding the 3-minute `shortService` keep-alive would mean two
    // notifications and a service that times out. One FGS owns the process.
    if (MovementPrefs.isAutoDetectEnabled(this)) {
      KeepAliveService.stop(this)
      super.onPause()
      return
    }
    // The photo picker and Home both pause (not stop) this Activity. Cached at
    // oom_score_adj 900 the host gets killed by LMKD, which no renderer-recovery
    // code can survive, so promote it while it is still visible. Starting here
    // is allowed because the Activity is still in the foreground; a refusal is
    // logged and ignored rather than crashing.
    if (isFinishing) {
      KeepAliveService.stop(this)
    } else {
      KeepAliveService.start(this)
    }
    super.onPause()
  }

  override fun onDestroy() {
    cancelPendingStop()
    cancelWebviewCheck()
    val recreating = isChangingConfigurations
    super.onDestroy() // Wry/Tao hooks run here; state is kept while recreating
    if (!recreating) RendererRecovery.onActivityDestroyed()
    webView = null
  }

  private fun scheduleStop() {
    cancelPendingStop()
    val stop = Runnable {
      pendingStop = null
      KeepAliveService.stop(this)
    }
    pendingStop = stop
    mainHandler.postDelayed(stop, STOP_DELAY_MS)
  }

  private fun cancelPendingStop() {
    pendingStop?.let { mainHandler.removeCallbacks(it) }
    pendingStop = null
  }

  /**
   * Recovers from a surviving-process relaunch (tauri-apps/tauri#15671).
   *
   * Swiping the task away destroys the Activity while the movement foreground
   * service keeps the process alive. The relaunched Activity gets a new
   * `WindowId` that Wry knows nothing about, so tao's per-window resume event
   * is dropped before it can reach `RunEvent::Resumed`; the app-level event
   * only fires from a `StartCause::Poll` that never happens here. The resumed
   * Activity therefore has an empty content view and the Rust-side rebuild
   * cannot fire on its own, so ask Rust for it over JNI.
   *
   * The check is delayed and skipped once a WebView is attached: a cold start
   * reaches [onResume] before Wry has added its WebView, and Rust also ignores
   * the request while any window exists.
   */
  private fun scheduleWebviewCheck() {
    cancelWebviewCheck()
    if (webView != null) return
    val check = Runnable {
      pendingWebviewCheck = null
      if (webView == null && !isFinishing && !isDestroyed) {
        WebviewRecoveryBridge.nativeEnsureWebview()
      }
    }
    pendingWebviewCheck = check
    mainHandler.postDelayed(check, WEBVIEW_CHECK_DELAY_MS)
  }

  private fun cancelWebviewCheck() {
    pendingWebviewCheck?.let { mainHandler.removeCallbacks(it) }
    pendingWebviewCheck = null
  }

  /** True for the Telegram reminder's `potaeto://journal/record` link. */
  private fun isJournalRecordIntent(intent: Intent?): Boolean {
    val data = intent?.data ?: return false
    if (!JOURNAL_LINK_SCHEME.equals(data.scheme, ignoreCase = true)) return false
    if (!JOURNAL_LINK_HOST.equals(data.host, ignoreCase = true)) return false
    val path = data.path ?: return false
    return path == JOURNAL_LINK_PATH || path == "$JOURNAL_LINK_PATH/"
  }

  /**
   * Delivers the pending journal-record route to the WebView as the
   * `#/journal/record` hash (read on mount / `hashchange` by
   * `JournalDeepLinkNav`). Retried a bounded number of times: on a cold
   * start the WebView is created before its first page commits, and a
   * hash set too early is dropped by that navigation, so each attempt
   * only stops once the page itself reports the hash is in place.
   */
  private fun scheduleJournalRecordRoute() {
    if (!pendingJournalRecordRoute) return
    if (webView == null) return // onWebViewCreate reschedules once attached.
    if (journalRouteAttempts >= MAX_JOURNAL_ROUTE_ATTEMPTS) {
      Log.w(TAG, "journal deep link: giving up after $journalRouteAttempts attempts")
      pendingJournalRecordRoute = false
      journalRouteAttempts = 0
      return
    }
    journalRouteAttempts += 1
    mainHandler.postDelayed(
      {
        if (!pendingJournalRecordRoute || isFinishing || isDestroyed) return@postDelayed
        val view = webView ?: return@postDelayed scheduleJournalRecordRoute()
        runCatching {
          view.evaluateJavascript(JOURNAL_RECORD_HASH_JS) { result ->
            if (result != null && result.contains("\"set\"")) {
              pendingJournalRecordRoute = false
              journalRouteAttempts = 0
            } else {
              scheduleJournalRecordRoute()
            }
          }
        }.onFailure { scheduleJournalRecordRoute() }
      },
      JOURNAL_ROUTE_RETRY_MS,
    )
  }

  private companion object {
    const val TAG = "PotaetoJournalLink"

    /** Long enough for a just-requested service start to reach `onCreate`. */
    const val STOP_DELAY_MS = 1_000L

    /** Long enough for Wry to attach its WebView during a normal cold start. */
    const val WEBVIEW_CHECK_DELAY_MS = 1_500L

    /** The reminder deep link (spec §9/§10.11): scheme/host/path parts. */
    const val JOURNAL_LINK_SCHEME = "potaeto"
    const val JOURNAL_LINK_HOST = "journal"
    const val JOURNAL_LINK_PATH = "/record"

    /** Hash route the WebView app reads on mount (`JournalDeepLinkNav`). */
    const val JOURNAL_RECORD_HASH_JS =
      "window.location.hash === '#/journal/record' ? 'set' : " +
        "(window.location.hash = '#/journal/record', 'applied')"

    /** Cold-start page loads land well inside this retry budget. */
    const val JOURNAL_ROUTE_RETRY_MS = 600L
    const val MAX_JOURNAL_ROUTE_ATTEMPTS = 12
  }
}

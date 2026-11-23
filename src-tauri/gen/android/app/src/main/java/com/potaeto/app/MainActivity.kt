package com.potaeto.app

import android.os.Bundle
import android.os.Handler
import android.os.Looper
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

  override fun onCreate(savedInstanceState: Bundle?) {
    enableEdgeToEdge()
    RendererRecovery.attach(this)
    super.onCreate(savedInstanceState)
  }

  // Called by WryActivity.setWebView() for the first WebView and again after a
  // configuration-change relaunch, i.e. exactly when a recovery succeeded.
  override fun onWebViewCreate(webView: WebView) {
    super.onWebViewCreate(webView)
    this.webView = webView
    RendererRecovery.onWebViewAttached(this, webView)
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

  private companion object {
    /** Long enough for a just-requested service start to reach `onCreate`. */
    const val STOP_DELAY_MS = 1_000L
  }
}

package com.potaeto.app

import android.os.Bundle
import android.webkit.WebView
import androidx.activity.enableEdgeToEdge

class MainActivity : TauriActivity() {
  private var webView: WebView? = null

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
    // Visible again: the picker/Home round trip is over, so the host no longer
    // needs the foreground-service adj.
    KeepAliveService.stop(this)
  }

  override fun onPause() {
    RendererRecovery.setVisible(this, false)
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
    val recreating = isChangingConfigurations
    super.onDestroy() // Wry/Tao hooks run here; state is kept while recreating
    if (!recreating) RendererRecovery.onActivityDestroyed()
    webView = null
  }
}

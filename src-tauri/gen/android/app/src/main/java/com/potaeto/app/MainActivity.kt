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
  }

  override fun onPause() {
    RendererRecovery.setVisible(this, false)
    super.onPause()
  }

  override fun onDestroy() {
    val recreating = isChangingConfigurations
    super.onDestroy() // Wry/Tao hooks run here; state is kept while recreating
    if (!recreating) RendererRecovery.onActivityDestroyed()
    webView = null
  }
}

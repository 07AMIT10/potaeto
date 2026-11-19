package com.potaeto.app

import android.app.Activity
import android.app.AlarmManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.util.Log
import android.view.ViewGroup
import android.webkit.RenderProcessGoneDetail
import android.webkit.WebView
import androidx.appcompat.app.AlertDialog
import java.lang.ref.WeakReference

/**
 * Recovers from WebView renderer death (LMKD reclaim or renderer crash).
 *
 * Wry 0.57.2 never implements `onRenderProcessGone`, so Chromium's
 * AwBrowserTerminator kills the host app as soon as the renderer goes away.
 * The hook is injected into the generated `RustWebViewClient` by Wry's build.rs
 * (see `.cargo/config.toml` at the repo root) and calls [onRendererGone]; this
 * object owns the policy: detach the dead WebView, rate limit, recreate the
 * Activity (Wry then rebuilds a fresh WebView against the same WebView id), or
 * fall back to a native dialog plus a process restart.
 *
 * Threading: every entry point runs on the main thread, and all state is
 * touched there only.
 */
object RendererRecovery {
    private const val TAG = "PotaetoRecovery"

    /** Unique marker for logcat-based verification; keep in sync with the docs. */
    private const val MARKER = "POTAETO_RENDERER_GONE"

    private const val PREFS = "renderer_recovery"
    private const val KEY_COUNT = "count"
    private const val KEY_FIRST = "first_ts"
    private const val KEY_LAST = "last_ts"
    private const val KEY_LAST_CRASH = "last_did_crash"

    /** Automatic recreates allowed inside one [WINDOW_MS] window. */
    private const val MAX_AUTO = 2
    private const val WINDOW_MS = 10 * 60 * 1000L

    /** Attempt 1 and attempt 2 delays; attempt 3 goes straight to the fallback. */
    private const val FIRST_DELAY_MS = 250L
    private const val SECOND_DELAY_MS = 1_500L

    private const val WATCHDOG_MS = 8_000L
    private const val STABLE_MS = 30_000L
    private const val RESTART_DELAY_MS = 400L

    private val main = Handler(Looper.getMainLooper())

    private var activityRef: WeakReference<Activity>? = null
    private var deadView: WeakReference<WebView>? = null

    private var visible = false
    private var pending = false
    private var attempt = 0
    private var generation = 0

    private var recreate: Runnable? = null
    private var watchdog: Runnable? = null
    private var fallbackShown = false

    /** Registers the current Activity. Called from onCreate, before super. */
    fun attach(activity: Activity) {
        activityRef = WeakReference(activity)
    }

    /**
     * Tracks foreground state. A death while stopped is not recovered until the
     * next resume, so a background kill can never pull the app to the front.
     */
    fun setVisible(activity: Activity, visible: Boolean) {
        attach(activity)
        this.visible = visible
        if (visible && pending) scheduleRecreate()
    }

    /**
     * Called from the injected `RustWebViewClient.onRenderProcessGone`.
     *
     * The override returns `true`, which claims the event; this method must not
     * throw and must not destroy the WebView (Wry still calls onPause/onResume
     * on it during the Activity lifecycle). It is only destroyed once a
     * replacement exists, or when the Activity really finishes.
     */
    fun onRendererGone(view: WebView, detail: RenderProcessGoneDetail?) {
        val didCrash = detail?.didCrash() ?: true
        val priority = runCatching { detail?.rendererPriorityAtExit() ?: -1 }.getOrDefault(-1)
        val ctx = view.context.applicationContext
        attempt = bump(ctx, didCrash)
        generation += 1

        Log.e(
            TAG,
            "$MARKER didCrash=$didCrash priority=$priority attempt=$attempt visible=$visible",
        )

        deadView = WeakReference(view)
        runCatching { (view.parent as? ViewGroup)?.removeView(view) }

        val activity = activityRef?.get() ?: (view.context as? Activity)
        if (activity == null || activity.isFinishing || activity.isDestroyed) {
            Log.e(TAG, "$MARKER no live activity; leaving recovery to the OS")
            return
        }
        if (attempt > MAX_AUTO) {
            Log.e(TAG, "$MARKER attempt limit reached; showing fallback")
            showFallback(activity, didCrash)
            return
        }

        pending = true
        if (visible) {
            scheduleRecreate()
        } else {
            Log.w(TAG, "$MARKER deferred until the app is visible")
        }
    }

    /**
     * Called from MainActivity.onWebViewCreate: a fresh WebView is attached,
     * i.e. either the first launch or a successful recovery relaunch.
     */
    fun onWebViewAttached(activity: Activity, view: WebView) {
        attach(activity)
        visible = true
        pending = false
        attempt = 0
        fallbackShown = false
        recreate?.let { main.removeCallbacks(it) }
        recreate = null
        watchdog?.let { main.removeCallbacks(it) }
        watchdog = null

        val hadDeadView = deadView?.get() != null
        val stableGeneration = generation
        val ctx = view.context.applicationContext
        Log.i(TAG, "$MARKER webview attached")

        if (hadDeadView) main.post { destroyDead() }
        // Clear the loop counter only if this WebView stays alive long enough.
        // A death bumps [generation], which cancels this pending clear.
        main.postDelayed({
            if (stableGeneration == generation) clearCounter(ctx)
        }, STABLE_MS)
    }

    /** Called from MainActivity.onDestroy when the Activity is really finishing. */
    fun onActivityDestroyed() {
        activityRef = null
        pending = false
        recreate?.let { main.removeCallbacks(it) }
        recreate = null
        watchdog?.let { main.removeCallbacks(it) }
        watchdog = null
        destroyDead()
    }

    private fun destroyDead() {
        val dead = deadView?.get() ?: return
        deadView = null
        try {
            (dead.parent as? ViewGroup)?.removeView(dead)
            dead.destroy()
            Log.i(TAG, "$MARKER dead WebView destroyed")
        } catch (t: Throwable) {
            Log.w(TAG, "$MARKER dead WebView destroy failed", t)
        }
    }

    private fun scheduleRecreate() {
        pending = false
        val activity = activityRef?.get() ?: return
        if (activity.isFinishing || activity.isDestroyed) return

        // attempt 1 -> 250 ms, attempt 2 -> 1.5 s
        val delay = if (attempt <= 1) FIRST_DELAY_MS else SECOND_DELAY_MS
        recreate?.let { main.removeCallbacks(it) }
        val r = Runnable {
            recreate = null
            if (activity.isFinishing || activity.isDestroyed) return@Runnable
            if (!visible) {
                // The app went to the background between scheduling and firing.
                // Keep the death pending so onResume recovers it, and disarm the
                // watchdog instead of showing a dialog the user cannot see.
                pending = true
                watchdog?.let { main.removeCallbacks(it) }
                watchdog = null
                Log.w(TAG, "$MARKER recreate deferred; activity paused first")
                return@Runnable
            }
            try {
                Log.w(TAG, "$MARKER recreating activity (attempt=$attempt)")
                activity.recreate()
            } catch (t: Throwable) {
                Log.e(TAG, "$MARKER recreate failed", t)
                showFallback(activity, false)
            }
        }
        recreate = r
        main.postDelayed(r, delay)
        armWatchdog()
    }

    private fun armWatchdog() {
        watchdog?.let { main.removeCallbacks(it) }
        val r = Runnable {
            watchdog = null
            Log.e(TAG, "$MARKER recovery watchdog fired")
            val activity = activityRef?.get()
            if (activity != null && !activity.isFinishing && !activity.isDestroyed) {
                showFallback(activity, false)
            }
        }
        watchdog = r
        main.postDelayed(r, WATCHDOG_MS)
    }

    private fun showFallback(activity: Activity, didCrash: Boolean) {
        main.post {
            if (fallbackShown) return@post
            if (activity.isFinishing || activity.isDestroyed) return@post
            fallbackShown = true
            val message = if (didCrash) {
                "The page stopped unexpectedly. Your draft is saved."
            } else {
                "Android reclaimed memory for the page. Your draft is saved."
            }
            try {
                AlertDialog.Builder(activity)
                    .setTitle("Potaeto needs to restart")
                    .setMessage(message)
                    .setCancelable(false)
                    .setPositiveButton("Restart") { _, _ -> restartProcess(activity) }
                    .setNegativeButton("Close") { _, _ -> activity.finish() }
                    .show()
            } catch (t: Throwable) {
                Log.e(TAG, "$MARKER fallback dialog failed", t)
            }
        }
    }

    /**
     * ProcessPhoenix pattern: the system server owns the alarm, so the launcher
     * intent still fires after this process exits. Used only as the last resort,
     * because it is the only path that clears stale JNI/global-ref state.
     */
    private fun restartProcess(ctx: Context) {
        Log.e(TAG, "$MARKER restarting process")
        val app = ctx.applicationContext
        val launch = app.packageManager.getLaunchIntentForPackage(app.packageName)?.apply {
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK)
        }
        if (launch == null) {
            Runtime.getRuntime().exit(0)
            return
        }
        val flags = PendingIntent.FLAG_UPDATE_CURRENT or
            (if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) PendingIntent.FLAG_IMMUTABLE else 0)
        val pi = PendingIntent.getActivity(app, 0, launch, flags)
        try {
            (app.getSystemService(Context.ALARM_SERVICE) as AlarmManager)
                .set(AlarmManager.RTC, System.currentTimeMillis() + RESTART_DELAY_MS, pi)
        } catch (t: Throwable) {
            Log.e(TAG, "$MARKER alarm relaunch failed", t)
        }
        main.postDelayed({ Runtime.getRuntime().exit(0) }, 150L)
    }

    /** Increments the persisted counter and returns the count for this window. */
    private fun bump(ctx: Context, didCrash: Boolean): Int {
        val p = ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        val now = System.currentTimeMillis()
        val first = p.getLong(KEY_FIRST, 0L)
        var count = if (first == 0L || now - first > WINDOW_MS) 0 else p.getInt(KEY_COUNT, 0)
        count += 1
        p.edit()
            .putInt(KEY_COUNT, count)
            .putLong(KEY_FIRST, if (count == 1) now else first)
            .putLong(KEY_LAST, now)
            .putBoolean(KEY_LAST_CRASH, didCrash)
            .apply()
        return count
    }

    private fun clearCounter(ctx: Context) {
        ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .edit()
            .putInt(KEY_COUNT, 0)
            .putLong(KEY_FIRST, 0L)
            .apply()
        Log.i(TAG, "$MARKER recovery stable; counter cleared")
    }
}

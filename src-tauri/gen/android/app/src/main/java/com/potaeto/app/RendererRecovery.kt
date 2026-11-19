package com.potaeto.app

import android.app.Activity
import android.content.Context
import android.os.Handler
import android.os.Looper
import android.util.Log
import android.view.ViewGroup
import android.webkit.RenderProcessGoneDetail
import android.webkit.WebView
import android.widget.Toast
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
 * show a native fallback dialog.
 *
 * The fallback is intentionally in-process only. Android 16 denies background
 * activity starts from a pending intent (`balAllowedByPiCreator: BSP.NONE`),
 * so the old ProcessPhoenix path (kill the process, then ask the system to
 * relaunch it) could never relaunch. "Restart" now resets the loop guard and
 * calls [Activity.recreate], the same supported relaunch the automatic path
 * uses; nothing in this file kills the process or starts an Activity.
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

    private val main = Handler(Looper.getMainLooper())

    private var activityRef: WeakReference<Activity>? = null
    private var deadView: WeakReference<WebView>? = null
    private var fallbackDialog: WeakReference<AlertDialog>? = null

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
        dismissFallback()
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
            if (stableGeneration == generation) clearCounter(ctx, "recovery stable")
        }, STABLE_MS)
    }

    /** Called from MainActivity.onDestroy when the Activity is really finishing. */
    fun onActivityDestroyed() {
        activityRef = null
        pending = false
        fallbackShown = false
        fallbackDialog = null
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

    /**
     * Shows the native fallback. Both buttons are user decisions: "Restart"
     * performs a single in-process relaunch, "Close" only dismisses. Neither
     * path kills the process or schedules a background Activity start, and
     * nothing here retries on its own.
     */
    private fun showFallback(activity: Activity, didCrash: Boolean) {
        main.post {
            if (activity.isFinishing || activity.isDestroyed) return@post
            if (fallbackShown && fallbackDialog?.get()?.isShowing == true) return@post
            val message = if (didCrash) {
                "The page stopped unexpectedly. Your draft is saved."
            } else {
                "Android reclaimed memory for the page. Your draft is saved."
            }
            try {
                // Null listeners keep the dialog up until we choose to dismiss
                // it, so a failed retry never loses the only way out.
                val dialog = AlertDialog.Builder(activity)
                    .setTitle("Potaeto needs to restart")
                    .setMessage(message)
                    .setCancelable(false)
                    .setPositiveButton("Restart", null)
                    .setNegativeButton("Close", null)
                    .create()
                dialog.setCanceledOnTouchOutside(false)
                dialog.setOnShowListener {
                    dialog.getButton(AlertDialog.BUTTON_POSITIVE)
                        .setOnClickListener { manualRetry(activity, dialog) }
                    dialog.getButton(AlertDialog.BUTTON_NEGATIVE)
                        .setOnClickListener { closeFallback(dialog) }
                }
                dialog.setOnDismissListener {
                    if (fallbackDialog?.get() === dialog) fallbackDialog = null
                }
                fallbackShown = true
                fallbackDialog = WeakReference(dialog)
                dialog.show()
                Log.e(TAG, "$MARKER fallback dialog shown (didCrash=$didCrash)")
            } catch (t: Throwable) {
                Log.e(TAG, "$MARKER fallback dialog failed", t)
            }
        }
    }

    /**
     * User-initiated in-process recovery. Android 16 refuses the launcher
     * pending intent the old implementation relied on, so this repeats the
     * supported automatic path instead: reset the loop guard and relaunch the
     * Activity, which makes Wry rebuild the WebView against the same id.
     *
     * If the Activity is not in a safe state, or `recreate()` throws, the
     * dialog stays up and the user can still close it.
     */
    private fun manualRetry(activity: Activity, dialog: AlertDialog) {
        Log.w(TAG, "$MARKER manual retry")
        if (!dialog.isShowing) return
        if (activity.isFinishing || activity.isDestroyed) {
            Log.e(TAG, "$MARKER manual retry ignored; activity is finishing")
            return
        }
        if (!visible) {
            Log.w(TAG, "$MARKER manual retry deferred; activity is not resumed")
            toast(activity, "Potaeto is in the background. Bring it back and tap Restart again.")
            return
        }

        // A user-initiated restart starts a fresh loop-guard window, otherwise
        // the next death would immediately land back on this dialog.
        clearCounter(activity.applicationContext, "manual retry")
        attempt = 0
        pending = false
        recreate?.let { main.removeCallbacks(it) }
        recreate = null

        try {
            Log.w(TAG, "$MARKER manual retry recreating activity")
            activity.recreate()
        } catch (t: Throwable) {
            Log.e(TAG, "$MARKER manual retry failed", t)
            toast(activity, "Could not restart in place. Tap Close and reopen Potaeto.")
            return
        }

        fallbackShown = false
        runCatching { dialog.dismiss() }
        fallbackDialog = null
        // If the relaunch never attaches a WebView, surface the dialog again.
        // This is a failure report, not an automatic retry.
        armWatchdog()
    }

    private fun closeFallback(dialog: AlertDialog) {
        Log.i(TAG, "$MARKER fallback closed by user")
        fallbackShown = false
        pending = false
        fallbackDialog = null
        recreate?.let { main.removeCallbacks(it) }
        recreate = null
        watchdog?.let { main.removeCallbacks(it) }
        watchdog = null
        runCatching { dialog.dismiss() }
    }

    private fun dismissFallback() {
        val dialog = fallbackDialog?.get() ?: return
        fallbackDialog = null
        runCatching { dialog.dismiss() }
    }

    private fun toast(activity: Activity, text: String) {
        runCatching { Toast.makeText(activity, text, Toast.LENGTH_LONG).show() }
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

    private fun clearCounter(ctx: Context, reason: String) {
        ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .edit()
            .putInt(KEY_COUNT, 0)
            .putLong(KEY_FIRST, 0L)
            .apply()
        Log.i(TAG, "$MARKER counter cleared ($reason)")
    }
}

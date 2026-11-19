import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';

/**
 * Static regression tests for the Android WebView renderer-death recovery.
 *
 * Only tracked sources are asserted. The generated
 * `app/src/main/java/com/potaeto/app/generated/RustWebViewClient.kt` is build
 * output (gitignored) and is deliberately not read here; the build-time check
 * is a `grep onRenderProcessGone` against that file after `tauri android build`.
 */

// Vitest runs with the repo root as cwd (see vitest.config.ts).
const repoRoot = process.cwd();

const cargoConfig = readFileSync(join(repoRoot, '.cargo/config.toml'), 'utf8');
const recoveryKt = readFileSync(
  join(repoRoot, 'src-tauri/gen/android/app/src/main/java/com/potaeto/app/RendererRecovery.kt'),
  'utf8',
);
const mainActivityKt = readFileSync(
  join(repoRoot, 'src-tauri/gen/android/app/src/main/java/com/potaeto/app/MainActivity.kt'),
  'utf8',
);
const keepAliveKt = readFileSync(
  join(repoRoot, 'src-tauri/gen/android/app/src/main/java/com/potaeto/app/KeepAliveService.kt'),
  'utf8',
);
const androidManifest = readFileSync(
  join(repoRoot, 'src-tauri/gen/android/app/src/main/AndroidManifest.xml'),
  'utf8',
);

describe('renderer recovery wiring', () => {
  it('injects onRenderProcessGone through Cargo [env] with force=true', () => {
    expect(cargoConfig).toContain('[env]');
    expect(cargoConfig).toMatch(/^WRY_RUSTWEBVIEWCLIENT_CLASS_EXTENSION\s*=\s*\{/m);
    expect(cargoConfig).toContain('force = true');
    expect(cargoConfig).toContain('override fun onRenderProcessGone');
    expect(cargoConfig).toContain('RendererRecovery.onRendererGone');
    expect(cargoConfig).toContain('return true');
  });

  it('keeps the recovery policy in the tracked RendererRecovery.kt', () => {
    expect(recoveryKt).toContain('package com.potaeto.app');
    expect(recoveryKt).toContain('object RendererRecovery');
    expect(recoveryKt).toContain('POTAETO_RENDERER_GONE');

    // SharedPreferences namespace, no secrets.
    expect(recoveryKt).toContain('private const val PREFS = "renderer_recovery"');

    // Rate limit: 2 auto attempts per 10 minutes, 250 ms then 1.5 s.
    expect(recoveryKt).toMatch(/private const val MAX_AUTO = 2$/m);
    expect(recoveryKt).toMatch(/private const val WINDOW_MS = 10 \* 60 \* 1000L$/m);
    expect(recoveryKt).toMatch(/private const val FIRST_DELAY_MS = 250L$/m);
    expect(recoveryKt).toMatch(/private const val SECOND_DELAY_MS = 1_500L$/m);

    // Recovery watchdog + stability window.
    expect(recoveryKt).toMatch(/private const val WATCHDOG_MS = 8_000L$/m);
    expect(recoveryKt).toMatch(/private const val STABLE_MS = 30_000L$/m);
  });

  it('defers recovery while backgrounded', () => {
    expect(recoveryKt).toContain('if (visible && pending) scheduleRecreate()');
    expect(recoveryKt).toContain('deferred until the app is visible');
  });

  it('restarts the fallback in process instead of launching a background activity', () => {
    // Android 16 blocks a launcher PendingIntent created by a dead app
    // (balAllowedByPiCreator: BSP.NONE), so the fallback must use recreate().
    expect(recoveryKt).toContain('private fun manualRetry');
    expect(recoveryKt).toContain('private fun closeFallback');
    expect(recoveryKt).toContain('activity.recreate()');
    expect(recoveryKt).toContain('"$MARKER manual retry"');
    expect(recoveryKt).toMatch(/clearCounter\([^)]*"manual retry"\)/);

    // No process kill, alarm, pending intent, or Activity start anywhere in
    // the production path.
    expect(recoveryKt).not.toContain('AlarmManager');
    expect(recoveryKt).not.toContain('PendingIntent');
    expect(recoveryKt).not.toContain('startActivity(');
    expect(recoveryKt).not.toContain('exit(');
    expect(recoveryKt).not.toContain('System.exit');
    expect(recoveryKt).not.toContain('Process.killProcess');
  });

  it('keeps the fallback dialog cancelable only through its two buttons', () => {
    expect(recoveryKt).toContain('.setCancelable(false)');
    expect(recoveryKt).toContain('.setPositiveButton("Restart", null)');
    expect(recoveryKt).toContain('.setNegativeButton("Close", null)');
    expect(recoveryKt).toContain('manualRetry(activity, dialog)');
    expect(recoveryKt).toContain('closeFallback(dialog)');
    // Close dismisses and cancels any pending work; it never retries.
    expect(recoveryKt).toMatch(
      /private fun closeFallback\(dialog: AlertDialog\) \{[\s\S]*?fallbackShown = false[\s\S]*?recreate\?\.let \{ main\.removeCallbacks\(it\) \}[\s\S]*?watchdog\?\.let \{ main\.removeCallbacks\(it\) \}[\s\S]*?dialog\.dismiss\(\)/,
    );
    expect(recoveryKt).not.toContain('finish()');
  });

  it('registers the hooks from MainActivity without replacing onWebViewCreate', () => {
    expect(mainActivityKt).toContain('RendererRecovery.attach(this)');
    expect(mainActivityKt).toContain('RendererRecovery.onWebViewAttached(this, webView)');
    expect(mainActivityKt).toContain('RendererRecovery.setVisible(this, true)');
    expect(mainActivityKt).toContain('RendererRecovery.setVisible(this, false)');
    expect(mainActivityKt).toContain('override fun onWebViewCreate(webView: WebView)');
    expect(mainActivityKt).toContain('super.onWebViewCreate(webView)');
  });
});

describe('foreground-service keep-alive', () => {
  it('declares the foreground-service permissions and a shortService in the manifest', () => {
    expect(androidManifest).toContain(
      'android:name="android.permission.FOREGROUND_SERVICE"',
    );
    expect(androidManifest).toContain(
      'android:name="android.permission.FOREGROUND_SERVICE_SHORT_SERVICE"',
    );
    expect(androidManifest).toContain('android:name=".KeepAliveService"');
    expect(androidManifest).toMatch(
      /<service[^>]*android:name="\.KeepAliveService"[\s\S]*?android:exported="false"[\s\S]*?android:foregroundServiceType="shortService"/,
    );

    // The existing surface must survive the addition.
    expect(androidManifest).toContain('android:name="android.permission.INTERNET"');
    expect(androidManifest).toContain('android:name="android.permission.CAMERA"');
    expect(androidManifest).toContain('android.software.leanback');
    expect(androidManifest).toContain('android:name=".MainActivity"');
    expect(androidManifest).toContain('androidx.core.content.FileProvider');
  });

  it('promotes the process with the short-service type and stops on timeout', () => {
    expect(keepAliveKt).toContain('package com.potaeto.app');
    expect(keepAliveKt).toContain('class KeepAliveService : Service()');
    expect(keepAliveKt).toContain('"potaeto_keepalive"');
    expect(keepAliveKt).toContain('NotificationManager.IMPORTANCE_LOW');
    expect(keepAliveKt).toContain('setSilent(true)');
    expect(keepAliveKt).toContain('Intent(this, MainActivity::class.java)');

    // Foreground promotion: typed on API 34+, two-arg form below that.
    expect(keepAliveKt).toContain('startForeground(');
    expect(keepAliveKt).toContain('ServiceInfo.FOREGROUND_SERVICE_TYPE_SHORT_SERVICE');
    expect(keepAliveKt).toMatch(
      /Build\.VERSION\.SDK_INT >= Build\.VERSION_CODES\.UPSIDE_DOWN_CAKE/,
    );

    // The platform's 3-minute cap must stop the service, not ANR the app.
    expect(keepAliveKt).toContain('override fun onTimeout(startId: Int)');
    expect(keepAliveKt).toContain('override fun onTimeout(startId: Int, fgsType: Int)');
    expect(keepAliveKt).toMatch(
      /override fun onTimeout\(startId: Int, fgsType: Int\) \{[\s\S]*?stopSelf\(\)/,
    );

    // No wake locks, no network, no data, no sticky restart.
    expect(keepAliveKt).toContain('START_NOT_STICKY');
    expect(keepAliveKt).not.toContain('PARTIAL_WAKE_LOCK');
    expect(keepAliveKt).not.toContain('WakeLock');
    expect(keepAliveKt).not.toContain('START_STICKY');
    expect(keepAliveKt).not.toMatch(/https?:\/\//);
    expect(keepAliveKt).not.toContain('startActivity(');

    // Cleanup on destroy.
    expect(keepAliveKt).toMatch(
      /override fun onDestroy\(\) \{[\s\S]*?stopForeground\(STOP_FOREGROUND_REMOVE\)[\s\S]*?super\.onDestroy\(\)/,
    );
  });

  it('starts on pause and stops on resume without disturbing renderer recovery', () => {
    expect(mainActivityKt).toMatch(
      /override fun onPause\(\) \{[\s\S]*?RendererRecovery\.setVisible\(this, false\)[\s\S]*?if \(isFinishing\) \{[\s\S]*?KeepAliveService\.stop\(this\)[\s\S]*?else \{[\s\S]*?KeepAliveService\.start\(this\)/,
    );
    expect(mainActivityKt).toMatch(
      /override fun onResume\(\) \{[\s\S]*?RendererRecovery\.setVisible\(this, true\)[\s\S]*?KeepAliveService\.stop\(this\)/,
    );
    // The keep-alive must never be able to take the Activity down.
    expect(keepAliveKt).toMatch(/catch \(t: IllegalStateException\)/);
    expect(keepAliveKt).toMatch(/catch \(t: SecurityException\)/);
  });
});

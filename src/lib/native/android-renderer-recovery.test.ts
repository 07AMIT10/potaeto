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

  it('falls back to an AlarmManager relaunch instead of finish()+startActivity', () => {
    expect(recoveryKt).toContain('AlarmManager');
    expect(recoveryKt).toContain('Runtime.getRuntime().exit(0)');
    expect(recoveryKt).not.toContain('startActivity(');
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

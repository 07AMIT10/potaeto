'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  MovementUnavailableError,
  isMovementNativeAvailable,
  loadMovementBridge,
  type MovementBridge,
  type MovementPermissions,
  type MovementSettingsTarget,
  type MovementState,
} from '@/modules/movement/native/movement';

/**
 * OEM battery guidance shown with the battery step.
 *
 * The app cannot change these settings itself; the owner has to do it once.
 * A stock ROM with aggressive freezing will otherwise kill the recorder after
 * the screen goes off.
 */
export const OEM_BATTERY_GUIDANCE =
  'OEM battery guidance: set Battery usage to Unrestricted, remove Potaeto from Sleeping apps and Deep sleeping apps, and turn off automated unused-app sleep where available.';

/**
 * Honest explanation of the automatic watcher, shown beside its toggle.
 *
 * Three facts the owner cannot discover from the permission dialogs: Android
 * keeps an ongoing notification for as long as the watcher runs, the OEM
 * battery screens decide whether the watcher survives the screen going off,
 * and a denied background-location grant degrades to a notification prompt
 * instead of silently producing a route-less failure.
 */
export const AUTO_DETECT_DETAIL = [
  'While this is on, Android shows an ongoing “Watching for a walk” notification, and Potaeto can start a walk without you opening the app.',
  `Battery: ${OEM_BATTERY_GUIDANCE} Without that, Android may freeze the watcher once the screen is off.`,
  'If location is set to “Allow all the time”, a detected walk starts a GPS route. If it is not, Potaeto posts a notification asking you to allow location instead of silently recording a route that cannot start.',
  'Turn this off to return to tap-to-start only.',
].join(' ');

export type CaptureStepId = 'sensor' | 'location' | 'background' | 'battery';

/** What the automatic-detection toggle can do with the current grants. */
export interface AutoDetectRules {
  /** Activity recognition is the watcher's one hard requirement. */
  canArm: boolean;
  /** Without it a detected walk still records steps, but posts a prompt. */
  needsBackgroundLocation: boolean;
  /** One-line explanation shown under the toggle. */
  note: string;
}

export interface CaptureStep {
  id: CaptureStepId;
  title: string;
  detail: string;
  done: boolean;
  /** What the setup panel should do for this step. */
  action: 'grant' | 'settings' | null;
}

export interface CaptureSetupView {
  steps: CaptureStep[];
  /** True when tap-to-start can record (location granted). */
  tapReady: boolean;
  /** True when every step is done. */
  autoReady: boolean;
  /** A non-blocking warning about the recording notification. */
  notificationWarning: string | null;
  /** What the automatic watcher can do right now and why. */
  autoRules: AutoDetectRules;
}

/**
 * Derives the checklist from a permission snapshot.
 *
 * Pure and exported so the permission rules are pinned without a WebView:
 * missing activity recognition shows the sensor step, missing fine location
 * shows the location step, and a missing background grant is explained but
 * never disables tap-to-start.
 */
export function buildCaptureSteps(permissions: MovementPermissions | null): CaptureStep[] {
  const activity = permissions?.activityRecognition === true;
  const fine = permissions?.fineLocation === true;
  const coarse = permissions?.coarseLocation === true;
  const background = permissions?.backgroundLocation === true;
  const unrestricted = permissions?.batteryOptimizationsIgnored === true;

  return [
    {
      id: 'sensor',
      title: 'Activity recognition',
      detail: activity
        ? 'Granted. Potaeto can ask for the health foreground service and step sensor.'
        : 'Lets Potaeto use the step sensor and the health foreground service. Tap-to-start still works without it.',
      done: activity,
      action: activity ? null : 'grant',
    },
    {
      id: 'location',
      title: 'Location while using the app',
      detail: fine
        ? 'Precise location is on. This is what draws the route.'
        : coarse
          ? 'Only approximate location is on. Turn on Precise for a usable route; tap-to-start works either way.'
          : 'Choose Allow while using the app, and Precise. Tap-to-start needs this one.',
      done: fine,
      action: fine ? null : 'grant',
    },
    {
      id: 'background',
      title: 'Location all the time',
      detail: background
        ? 'Granted. Recording can continue with the screen off.'
        : 'Open system settings and choose Location › Allow all the time. While it is off, tap-to-start still records with Potaeto open; automatic walks cannot start on their own.',
      done: background,
      action: background ? null : 'settings',
    },
    {
      id: 'battery',
      title: 'Battery unrestricted',
      detail: unrestricted
        ? 'Potaeto is exempt from battery optimisation.'
        : `${OEM_BATTERY_GUIDANCE} Without this the recorder may be frozen once the screen is off.`,
      done: unrestricted,
      action: unrestricted ? null : 'settings',
    },
  ];
}

/** Whether the owner can start a tap session right now. */
export function tapToStartReady(permissions: MovementPermissions | null): boolean {
  return permissions?.fineLocation === true || permissions?.coarseLocation === true;
}

/** Whether every setup step is done (the automatic path's requirement). */
export function isFullyConfigured(permissions: MovementPermissions | null): boolean {
  return buildCaptureSteps(permissions).every((step) => step.done);
}

/**
 * A denied notification permission must not block recording: the foreground
 * service still runs, but Android may hide its controls. The panel says so.
 */
export function notificationWarning(permissions: MovementPermissions | null): string | null {
  if (!permissions || permissions.notifications) return null;
  return 'Notifications are off. Recording still works, but Android may hide the ongoing recording controls until you allow Potaeto notifications.';
}

/**
 * Gates the automatic watcher and explains the one degraded path.
 *
 * Activity recognition is a hard requirement: without it the step sensor and
 * the `health` foreground service are both unavailable, so the toggle stays
 * off instead of pretending to watch. Background location is soft: the walk is
 * still noticed, but GPS cannot be added while the app is closed, so the owner
 * gets a notification prompt rather than a silent failure.
 */
export function autoDetectRules(permissions: MovementPermissions | null): AutoDetectRules {
  const canArm = permissions?.activityRecognition === true;
  const needsBackgroundLocation = permissions?.backgroundLocation !== true;

  let note: string;
  if (!canArm) {
    note = 'Grant activity recognition first; without it Potaeto cannot watch for walks in the background.';
  } else if (needsBackgroundLocation) {
    note = 'Background location is off. Potaeto still notices a walk and then posts a notification asking you to allow location, instead of silently starting a route that cannot run.';
  } else {
    note = 'Ready. A detected walk starts in the background and returns here when it ends.';
  }

  return { canArm, needsBackgroundLocation, note };
}

export function buildCaptureSetup(permissions: MovementPermissions | null): CaptureSetupView {
  return {
    steps: buildCaptureSteps(permissions),
    tapReady: tapToStartReady(permissions),
    autoReady: isFullyConfigured(permissions),
    notificationWarning: notificationWarning(permissions),
    autoRules: autoDetectRules(permissions),
  };
}

function errorMessage(error: unknown): string {
  if (error instanceof MovementUnavailableError) {
    return 'Recording is only available in the Potaeto Android app.';
  }
  if (error instanceof Error && error.message.trim()) return error.message;
  return 'Something went wrong. Try Verify again.';
}

const SETTINGS_TARGET: Partial<Record<CaptureStepId, MovementSettingsTarget>> = {
  background: 'background_location',
  battery: 'battery',
};

export interface CaptureSetupProps {
  /** Injected in tests; defaults to the real Tauri bridge loader. */
  loadBridge?: () => Promise<MovementBridge>;
  /** Injected in tests; defaults to the Android/WebView check. */
  native?: boolean;
  /** Start the panel expanded (useful when the archive is empty). */
  defaultOpen?: boolean;
}

/**
 * The collapsible recording setup panel on the Movement page.
 *
 * It is a checklist, not a gate: the archive below always renders. Four steps
 * cover the runtime grants, background location (a separate settings-page
 * grant), and the OEM battery screens. Verify re-reads the grants, and the
 * same panel carries the tap-to-start controls so the manual path is always
 * one tap away.
 */
export function CaptureSetup({
  loadBridge = loadMovementBridge,
  native,
  defaultOpen = false,
}: CaptureSetupProps) {
  const isNative = useMemo(() => native ?? isMovementNativeAvailable(), [native]);
  const [expanded, setExpanded] = useState(defaultOpen);
  const [bridge, setBridge] = useState<MovementBridge | null>(null);
  const [permissions, setPermissions] = useState<MovementPermissions | null>(null);
  const [state, setState] = useState<MovementState | null>(null);
  const [loading, setLoading] = useState(isNative);
  const [unavailable, setUnavailable] = useState(!isNative);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const view = buildCaptureSetup(permissions);

  const refresh = useCallback(async (target: MovementBridge, expandIfMissing = false) => {
    const next = await target.requestPermissions();
    setPermissions(next);
    if (expandIfMissing && !isFullyConfigured(next)) setExpanded(true);
    setError(null);
  }, []);

  useEffect(() => {
    if (!isNative) return;
    let cancelled = false;
    loadBridge()
      .then(async (loaded) => {
        if (cancelled) return;
        setBridge(loaded);
        try {
          await refresh(loaded, true);
        } catch (err) {
          if (!cancelled) setError(errorMessage(err));
        } finally {
          if (!cancelled) setLoading(false);
        }
        // The watcher may already be armed from a previous launch or a boot
        // re-arm; restore the toggle from native state, not from defaults.
        void loaded
          .getState()
          .then((snapshot) => {
            if (cancelled) return;
            setState(snapshot);
            void loaded.syncArmed(snapshot.armed).catch(() => {});
          })
          .catch(() => {
            // Commands still return snapshots; this read is a convenience.
          });
      })
      .catch((err) => {
        if (cancelled) return;
        setUnavailable(true);
        setError(errorMessage(err));
        setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [isNative, loadBridge, refresh]);

  useEffect(() => {
    if (!bridge) return;
    let cancelled = false;
    let unregister: (() => void) | null = null;
    bridge
      .onState((next) => {
        setState(next);
        // A disarm from the notification action is Kotlin-only; mirror it so
        // Tauri can release prevent_exit() on the next close request.
        void bridge.syncArmed(next.armed).catch(() => {});
      })
      .then((handle) => {
        if (cancelled) {
          void handle.unregister();
          return;
        }
        unregister = () => void handle.unregister();
      })
      .catch(() => {
        // State events are a convenience; commands still return snapshots.
      });
    return () => {
      cancelled = true;
      unregister?.();
    };
  }, [bridge]);

  // Background location and the OEM battery screen are separate system
  // activities, so the page is not remounted when the owner returns. Re-read
  // the grants on visibility/focus so the checklist updates without a manual
  // Verify tap. The 750 ms guard collapses the focus+visibility pair.
  useEffect(() => {
    if (!bridge) return;
    let lastCheck = 0;
    const recheck = () => {
      if (document.visibilityState === 'hidden') return;
      const now = Date.now();
      if (now - lastCheck < 750) return;
      lastCheck = now;
      void refresh(bridge).catch(() => {
        // Keep the last known grants if this read fails transiently.
      });
    };
    const onVisibility = () => {
      if (document.visibilityState === 'visible') recheck();
    };
    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('focus', recheck);
    return () => {
      document.removeEventListener('visibilitychange', onVisibility);
      window.removeEventListener('focus', recheck);
    };
  }, [bridge, refresh]);

  const run = useCallback(
    async (key: string, action: () => Promise<void>) => {
      setBusy(key);
      setError(null);
      try {
        await action();
      } catch (err) {
        setError(errorMessage(err));
      } finally {
        setBusy(null);
      }
    },
    [],
  );

  const verify = () =>
    run('verify', async () => {
      if (bridge) await refresh(bridge);
    });

  const grant = () =>
    run('grant', async () => {
      if (!bridge) return;
      setPermissions(await bridge.requestForegroundPermissions());
    });

  const openSettings = (step: CaptureStepId) =>
    run(step, async () => {
      if (!bridge) return;
      const target = SETTINGS_TARGET[step] ?? 'app';
      setPermissions(await bridge.openSystemSettings(target));
    });

  const start = () =>
    run('start', async () => {
      if (!bridge) return;
      setState(await bridge.start());
    });

  const stop = () =>
    run('stop', async () => {
      if (!bridge) return;
      setState(await bridge.stop());
    });

  const pauseOrResume = () =>
    run('pause', async () => {
      if (!bridge) return;
      setState(
        state?.recording ? await bridge.pause() : await bridge.resume(),
      );
    });

  const setAutoDetect = (enabled: boolean) =>
    run('auto', async () => {
      if (!bridge) return;
      setState(enabled ? await bridge.arm() : await bridge.disarm());
    });

  const badge = unavailable
    ? 'Android app only'
    : loading
      ? 'Checking…'
      : state?.armed
        ? 'Watching for walks'
        : view.autoReady
          ? 'Ready'
          : view.tapReady
            ? 'Tap-to-start ready'
            : 'Location needed';

  const recording = state?.recording === true;
  const paused = !recording && typeof state?.sessionId === 'string' && state.sessionId.length > 0;

  return (
    <section className="card p-4" aria-labelledby="capture-setup-title">
      <details
        open={expanded}
        onToggle={(event) => setExpanded(event.currentTarget.open)}
      >
        <summary className="flex min-h-11 cursor-pointer list-none flex-wrap items-center justify-between gap-2">
          <span id="capture-setup-title" className="text-sm font-semibold text-[var(--foreground)]">
            Recording setup
          </span>
          <span className="rounded-full border border-[var(--card-border)] px-2 py-0.5 text-[11px] font-semibold text-[var(--muted)]">
            {badge}
          </span>
        </summary>

        <div className="mt-3 flex flex-col gap-3">
          {unavailable ? (
            <p className="text-xs text-[var(--muted)]">
              Tap-to-start recording runs inside the Potaeto Android app. The archive
              and imports work everywhere.
            </p>
          ) : loading ? (
            <p className="text-xs text-[var(--muted)]" role="status">
              Checking this phone&apos;s permissions…
            </p>
          ) : (
            <>
              <ol className="flex flex-col gap-2">
                {view.steps.map((step) => (
                  <li
                    key={step.id}
                    className="rounded-xl border border-[var(--card-border)] p-3"
                    aria-label={step.title}
                  >
                    <div className="flex flex-wrap items-start justify-between gap-2">
                      <div className="min-w-0">
                        <p className="text-xs font-semibold text-[var(--foreground)]">
                          {step.title}
                        </p>
                        <p className="mt-1 text-[11px] text-[var(--muted)]">{step.detail}</p>
                      </div>
                      {step.done ? (
                        <span className="text-[11px] font-semibold text-potato-600">Done</span>
                      ) : (
                        <button
                          type="button"
                          className="btn-secondary min-h-11 px-3 py-2 text-[11px]"
                          disabled={busy !== null}
                          onClick={() => {
                            if (step.action === 'grant') void grant();
                            else if (step.action === 'settings') void openSettings(step.id);
                          }}
                        >
                          {step.action === 'grant' ? 'Allow' : 'Open settings'}
                        </button>
                      )}
                    </div>
                  </li>
                ))}
              </ol>

              {view.notificationWarning && (
                <p className="text-[11px] text-[var(--muted)]" role="status">
                  {view.notificationWarning}
                </p>
              )}

              <div className="rounded-xl border border-[var(--card-border)] p-3">
                <label className="flex items-start gap-3">
                  <input
                    type="checkbox"
                    className="mt-0.5 h-5 w-5 shrink-0 accent-potato-600"
                    checked={state?.armed === true}
                    disabled={
                      busy !== null ||
                      (!view.autoRules.canArm && state?.armed !== true)
                    }
                    aria-describedby="auto-detect-detail auto-detect-note"
                    onChange={(event) => void setAutoDetect(event.currentTarget.checked)}
                  />
                  <span className="min-w-0">
                    <span className="block text-xs font-semibold text-[var(--foreground)]">
                      Detect walks automatically
                    </span>
                    <span
                      id="auto-detect-detail"
                      className="mt-1 block text-[11px] text-[var(--muted)]"
                    >
                      {AUTO_DETECT_DETAIL}
                    </span>
                    <span
                      id="auto-detect-note"
                      className="mt-1 block text-[11px] text-[var(--muted)]"
                    >
                      {view.autoRules.note}
                    </span>
                  </span>
                </label>
              </div>

              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  className="btn-secondary min-h-11 px-4 py-2 text-xs"
                  disabled={busy !== null}
                  onClick={() => void verify()}
                >
                  Verify
                </button>

                {recording || paused ? (
                  <>
                    <button
                      type="button"
                      className="btn-secondary min-h-11 px-4 py-2 text-xs"
                      disabled={busy !== null}
                      onClick={() => void pauseOrResume()}
                    >
                      {recording ? 'Pause' : 'Resume'}
                    </button>
                    <button
                      type="button"
                      className="btn-primary min-h-11 px-4 py-2 text-xs"
                      disabled={busy !== null}
                      onClick={() => void stop()}
                    >
                      Stop recording
                    </button>
                  </>
                ) : (
                  <button
                    type="button"
                    className="btn-primary min-h-11 px-4 py-2 text-xs"
                    disabled={busy !== null || !view.tapReady}
                    onClick={() => void start()}
                  >
                    Record a walk
                  </button>
                )}
              </div>

              {!view.tapReady && (
                <p className="text-[11px] text-[var(--muted)]">
                  Tap-to-start needs one location grant; then it records even without the
                  other steps.
                </p>
              )}

              {error && (
                <p className="break-words text-[11px] text-red-600" role="alert">
                  {error}
                </p>
              )}
            </>
          )}
        </div>
      </details>
    </section>
  );
}

/**
 * Journal reminders (spec §9): deep-link targets, compassionate copy,
 * next-occurrence math in the stored timezone, and on-device scheduling.
 *
 * Three independent paths; any one firing is enough and none may block
 * recording:
 *  1. Telegram — server scheduler workflow (`app/journal/reminders.py`)
 *     whose text carries both links below.
 *  2. Calendar — the subscribable `.ics` feed (already live server-side).
 *  3. On-device alarm — the native journal plugin's `schedule_reminder`
 *     (Task 7), persisted in `JournalPrefs` and re-armed on boot by
 *     `JournalBootReceiver`. That native alarm is the source of truth on
 *     Android: it already posts the daily notification and re-arms
 *     itself, so this module deliberately does NOT also schedule a
 *     plugin-notification daily ping there (two banners in the same
 *     minute). The Tauri notification plugin's verified `Schedule` API
 *     (`Schedule.interval({hour, minute}, allowWhileIdle)` per the
 *     installed `.d.ts`) is the fallback for Tauri runtimes without the
 *     native vault, and `Notification.requestPermission` is the web
 *     fallback (with the notice below: closed-browser reminders need
 *     the phone app or the calendar).
 *
 * The copy constants are mirrored word-for-word in
 * `app/journal/reminders.py` — keep both sides identical.
 */

import { isTauri } from '@/lib/native/platform';

/** In-app route the phone deep link lands on. */
export const JOURNAL_RECORD_ROUTE = '/journal/record';

/** Phone tap target in the Telegram message (custom-scheme intent). */
export const JOURNAL_PHONE_DEEP_LINK = 'potaeto://journal/record';

/** Hash the Android intent route sets in the WebView on a deep-link tap. */
export const JOURNAL_RECORD_HASH = '#/journal/record';

/** Fixed id for the plugin-notification fallback schedule. */
export const JOURNAL_REMINDER_NOTIFICATION_ID = 0x4a52;

/** One gentle next-morning nudge after a missed day, then silence. */
export const MISSED_DAY_NUDGE_TEXT =
  "Missed yesterday? No broken chain and no streak to rebuild — one gentle nudge here, then silence. Today's entry is enough.";

/** Honest web-fallback notice shown in settings. */
export const WEB_REMINDER_NOTICE =
  'Browser reminders only fire while Potaeto is open in this browser. For a daily ping with the browser closed, use the phone app or the calendar feed below.';

/** Why the Android grants are asked for (spec §10.4), shown in settings. */
export const EXACT_ALARM_EXPLAINER_TEXT =
  'The on-device alarm fires at your reminder time even when the server is down and the phone is asleep. Android allows that only if you grant exact alarms (App settings → Alarms & reminders) and exempt Potaeto from battery optimisation — otherwise the ping can arrive late or not at all. Both grants are yours to make in system settings; Potaeto never blocks recording on them.';

/** The daily reminder text; wording mirrored in `app/journal/reminders.py`. */
export function buildReminderText(publicUrl = ''): string {
  const base = publicUrl.trim().replace(/\/+$/, '');
  const lines = [
    "Time for today's journal.",
    `On your phone: ${JOURNAL_PHONE_DEEP_LINK}`,
  ];
  if (base) lines.push(`On your laptop: ${base}${JOURNAL_RECORD_ROUTE}`);
  lines.push(
    'A few minutes to talk about today — your entry stays on this device until it syncs.',
  );
  return lines.join('\n');
}

const REMINDER_TIME_RE = /^([01]\d|2[0-3]):[0-5]\d$/;

/** Parse a strict `HH:MM` reminder time; throws `RangeError` otherwise. */
export function parseReminderTime(timeHHMM: string): { hour: number; minute: number } {
  const match = REMINDER_TIME_RE.exec(timeHHMM.trim());
  if (!match) {
    throw new RangeError(`reminder time must be HH:MM (24-hour), got ${JSON.stringify(timeHHMM)}`);
  }
  return { hour: Number(match[1]), minute: Number(timeHHMM.slice(3, 5)) };
}

interface WallClockParts {
  year: number;
  month: number; // 1-12
  day: number;
  hour: number;
  minute: number;
  second: number;
}

function wallClockIn(timezone: string, instant: Date): WallClockParts {
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: timezone,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hourCycle: 'h23',
  }).formatToParts(instant);
  const read = (type: string): number => {
    const part = parts.find((p) => p.type === type);
    return part ? Number(part.value) : 0;
  };
  return {
    year: read('year'),
    month: read('month'),
    day: read('day'),
    hour: read('hour'),
    minute: read('minute'),
    second: read('second'),
  };
}

/** UTC offset (wall clock minus instant, ms) of `timezone` at `instant`. */
function timezoneOffsetMs(timezone: string, instant: Date): number {
  const wall = wallClockIn(timezone, instant);
  const wallAsUtc = Date.UTC(
    wall.year,
    wall.month - 1,
    wall.day,
    wall.hour,
    wall.minute,
    wall.second,
  );
  return wallAsUtc - Math.floor(instant.getTime() / 1000) * 1000;
}

/** Instant of a wall-clock time in `timezone`, refined once across DST. */
function instantForWallClock(
  timezone: string,
  wall: { year: number; month: number; day: number },
  hour: number,
  minute: number,
): number {
  const wallAsUtc = Date.UTC(wall.year, wall.month - 1, wall.day, hour, minute, 0);
  const guess = wallAsUtc - timezoneOffsetMs(timezone, new Date(wallAsUtc));
  // The offset at the guess can differ from the offset at the answer when
  // a DST transition falls between them; one refinement lands correctly.
  return wallAsUtc - timezoneOffsetMs(timezone, new Date(guess));
}

/**
 * Next instant the daily reminder fires: the next `timeHHMM` strictly
 * after `now`, computed in the stored `timezone` via `Intl` so DST
 * transitions stay correct (the wall-clock date is read in the zone,
 * never in the device's local zone).
 */
export function nextReminderInstant(
  timeHHMM: string,
  timezone: string,
  now: Date = new Date(),
): Date {
  const { hour, minute } = parseReminderTime(timeHHMM);
  const today = wallClockIn(timezone, now);
  let at = instantForWallClock(timezone, today, hour, minute);
  if (at <= now.getTime()) {
    const tomorrow = new Date(Date.UTC(today.year, today.month - 1, today.day + 1));
    at = instantForWallClock(
      timezone,
      {
        year: tomorrow.getUTCFullYear(),
        month: tomorrow.getUTCMonth() + 1,
        day: tomorrow.getUTCDate(),
      },
      hour,
      minute,
    );
  }
  return new Date(at);
}

/**
 * Map a WebView hash to an app route: only `#/journal/record` (the
 * Android deep-link route) resolves; anything else is `null`.
 */
export function routeFromHash(hash: string): string | null {
  const normalized = hash.trim().replace(/\/+$/, '').split('?')[0];
  return normalized === JOURNAL_RECORD_HASH ? JOURNAL_RECORD_ROUTE : null;
}

/** Testable navigation decision, mirroring `shouldOpenPlayer`. */
export function shouldOpenJournalRecord(pathname: string): boolean {
  const normalized = pathname.replace(/\/+$/, '') || '/';
  return normalized !== JOURNAL_RECORD_ROUTE;
}

/** The slice of `@tauri-apps/plugin-notification` this module uses. */
export interface TauriNotificationLike {
  requestPermission: () => Promise<NotificationPermission>;
  sendNotification: (options: Record<string, unknown>) => void;
  cancel: (identifiers: number[]) => Promise<void>;
  Schedule: {
    interval: (
      interval: { hour: number; minute: number },
      allowWhileIdle?: boolean,
    ) => unknown;
  };
}

/** Injectable seams (tests pass fakes; defaults load the real bridges). */
export interface ReminderDeps {
  /** Native `schedule_reminder` arm; default loads the journal bridge. */
  scheduleNative?: (hour: number, minute: number, timezone: string) => Promise<void>;
  /** Native `cancel_reminder`; default loads the journal bridge. */
  cancelNative?: () => Promise<void>;
  /** Movement settings-page opener (`app` | `battery` targets). */
  openMovementSettings?: (target: 'app' | 'battery') => Promise<unknown>;
  /** Tauri notification plugin surface; default dynamic-imports it. */
  tauriNotification?: TauriNotificationLike;
  /** Runtime check for any Tauri WebView. */
  isTauriRuntime?: () => boolean;
  /** Web `Notification.requestPermission` seam. */
  requestWebPermission?: () => Promise<NotificationPermission>;
}

async function defaultScheduleNative(
  hour: number,
  minute: number,
  timezone: string,
): Promise<void> {
  const { loadJournalBridge } = await import('@/modules/journal/native/journal');
  const bridge = await loadJournalBridge();
  await bridge.scheduleReminder(hour, minute, timezone);
}

async function defaultCancelNative(): Promise<void> {
  const { loadJournalBridge } = await import('@/modules/journal/native/journal');
  const bridge = await loadJournalBridge();
  await bridge.cancelReminder();
}

async function defaultOpenMovementSettings(
  target: 'app' | 'battery',
): Promise<unknown> {
  const { loadMovementBridge } = await import('@/modules/movement');
  const bridge = await loadMovementBridge();
  return bridge.openSystemSettings(target);
}

async function defaultTauriNotification(): Promise<TauriNotificationLike> {
  const mod = await import('@tauri-apps/plugin-notification');
  return {
    requestPermission: () => mod.requestPermission(),
    sendNotification: (options) =>
      mod.sendNotification(
        options as unknown as Parameters<typeof mod.sendNotification>[0],
      ),
    cancel: (identifiers) => mod.cancel(identifiers),
    Schedule: {
      interval: (interval, allowWhileIdle) =>
        mod.Schedule.interval(interval, allowWhileIdle),
    },
  };
}

function defaultRequestWebPermission(): Promise<NotificationPermission> {
  const notification = (globalThis as { Notification?: typeof Notification }).Notification;
  if (!notification || typeof notification.requestPermission !== 'function') {
    return Promise.resolve('denied' as NotificationPermission);
  }
  return notification.requestPermission();
}

/**
 * Arm the daily on-device reminder for `timeHHMM` in `timezone`.
 *
 * Android app: the native plugin alarm (boot-rearm source of truth) —
 * after a best-effort notification-permission request. Other Tauri
 * runtimes: the notification plugin's daily `Schedule.interval` with
 * `allowWhileIdle`. Web: `Notification.requestPermission` only (see
 * `WEB_REMINDER_NOTICE`). Invalid input throws before anything is armed.
 */
export async function scheduleDailyReminder(
  timeHHMM: string,
  timezone: string,
  deps: ReminderDeps = {},
): Promise<void> {
  const { hour, minute } = parseReminderTime(timeHHMM);
  const inTauri = deps.isTauriRuntime ?? isTauri;

  try {
    await (deps.scheduleNative ?? defaultScheduleNative)(hour, minute, timezone);
    if (inTauri()) {
      // The native receiver posts through NotificationManager, which
      // needs the runtime grant on Android 13+; ask best-effort and
      // never let a denied answer un-arm the persisted alarm.
      try {
        const notify = deps.tauriNotification ?? (await defaultTauriNotification());
        await notify.requestPermission();
      } catch {
        // Permission UI is advisory here; the alarm stays armed.
      }
    }
    return;
  } catch {
    // Native vault unavailable (web/desktop): fall through to fallbacks.
  }

  if (inTauri()) {
    const notify = deps.tauriNotification ?? (await defaultTauriNotification());
    const permission = await notify.requestPermission();
    if (permission !== 'granted') return;
    notify.sendNotification({
      id: JOURNAL_REMINDER_NOTIFICATION_ID,
      title: "Time for today's journal.",
      body: 'A few minutes to talk about today — your entry stays on this device until it syncs.',
      schedule: notify.Schedule.interval({ hour, minute }, true),
    });
    return;
  }

  await (deps.requestWebPermission ?? defaultRequestWebPermission)();
}

/** Disarm the on-device reminder (native alarm, then plugin fallback). */
export async function cancelDailyReminder(deps: ReminderDeps = {}): Promise<void> {
  try {
    await (deps.cancelNative ?? defaultCancelNative)();
    return;
  } catch {
    // Fall through to the plugin-notification cancel below.
  }
  if ((deps.isTauriRuntime ?? isTauri)()) {
    const notify = deps.tauriNotification ?? (await defaultTauriNotification());
    await notify.cancel([JOURNAL_REMINDER_NOTIFICATION_ID]);
  }
}

/**
 * Open the system screen where the exact-alarm grant lives, via the
 * movement settings-target pattern (`app` → App settings page).
 */
export async function requestExactAlarmExemption(
  deps: ReminderDeps = {},
): Promise<void> {
  await (deps.openMovementSettings ?? defaultOpenMovementSettings)('app');
}

/**
 * Open the battery-optimisation list so the user can exempt Potaeto
 * (movement settings-target pattern, `battery`).
 */
export async function requestBatteryExemption(deps: ReminderDeps = {}): Promise<void> {
  await (deps.openMovementSettings ?? defaultOpenMovementSettings)('battery');
}

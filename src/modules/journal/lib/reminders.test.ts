import { describe, expect, it, vi } from 'vitest';
import {
  JOURNAL_PHONE_DEEP_LINK,
  JOURNAL_RECORD_HASH,
  JOURNAL_RECORD_ROUTE,
  JOURNAL_REMINDER_NOTIFICATION_ID,
  MISSED_DAY_NUDGE_TEXT,
  WEB_REMINDER_NOTICE,
  buildReminderText,
  cancelDailyReminder,
  nextReminderInstant,
  parseReminderTime,
  requestBatteryExemption,
  requestExactAlarmExemption,
  routeFromHash,
  scheduleDailyReminder,
  shouldOpenJournalRecord,
  type ReminderDeps,
} from './reminders';

describe('reminder copy constants', () => {
  it('pins the phone deep link, hash route, and compassionate missed-day copy', () => {
    expect(JOURNAL_PHONE_DEEP_LINK).toBe('potaeto://journal/record');
    expect(JOURNAL_RECORD_ROUTE).toBe('/journal/record');
    expect(JOURNAL_RECORD_HASH).toBe('#/journal/record');
    expect(MISSED_DAY_NUDGE_TEXT.toLowerCase()).toContain('streak');
    expect(MISSED_DAY_NUDGE_TEXT.toLowerCase()).toContain('silence');
    expect(WEB_REMINDER_NOTICE).toContain('phone app');
    expect(WEB_REMINDER_NOTICE).toContain('calendar');
  });

  it('builds the daily text with both links and normalizes the public URL', () => {
    expect(buildReminderText('https://journal.example.com/')).toContain(
      'https://journal.example.com/journal/record',
    );
    expect(buildReminderText('https://journal.example.com')).toContain(
      'potaeto://journal/record',
    );
    expect(buildReminderText('')).not.toContain('laptop');
    expect(buildReminderText()).toContain('potaeto://journal/record');
  });
});

describe('parseReminderTime', () => {
  it('accepts strict HH:MM and rejects anything else', () => {
    expect(parseReminderTime('21:30')).toEqual({ hour: 21, minute: 30 });
    expect(parseReminderTime('00:05')).toEqual({ hour: 0, minute: 5 });
    for (const bad of ['24:00', '9:30', '21:60', '21:30:00', '', 'evening']) {
      expect(() => parseReminderTime(bad)).toThrow();
    }
  });
});

describe('nextReminderInstant (stored tz via Intl, DST-safe)', () => {
  it('fires today at 21:30 New York time when still ahead', () => {
    // 2026-06-15T20:00 in New York (EDT, UTC-4) = 2026-06-16T00:00Z.
    const now = new Date('2026-06-16T00:00:00Z');
    const next = nextReminderInstant('21:30', 'America/New_York', now);
    expect(next.toISOString()).toBe('2026-06-16T01:30:00.000Z');
  });

  it('rolls to tomorrow when the time has passed in the stored tz', () => {
    // 2026-06-15T22:00 in New York = 2026-06-16T02:00Z.
    const now = new Date('2026-06-16T02:00:00Z');
    const next = nextReminderInstant('21:30', 'America/New_York', now);
    expect(next.toISOString()).toBe('2026-06-17T01:30:00.000Z');
  });

  it('stays correct across the spring-forward DST jump', () => {
    // 2026-03-08 01:00 EST (06:00Z); clocks jump to 03:00 EDT that morning.
    const now = new Date('2026-03-08T06:00:00Z');
    const next = nextReminderInstant('09:00', 'America/New_York', now);
    expect(next.toISOString()).toBe('2026-03-08T13:00:00.000Z'); // 09:00 EDT
  });

  it('honours half-hour offsets', () => {
    const now = new Date('2026-06-15T10:00:00Z'); // 19:30 in Adelaide (ACST, UTC+9:30)
    const next = nextReminderInstant('21:30', 'Australia/Adelaide', now);
    expect(next.toISOString()).toBe('2026-06-15T12:00:00.000Z');
  });

  it('rejects unknown timezones', () => {
    expect(() => nextReminderInstant('21:30', 'Not/AZone', new Date())).toThrow();
  });
});

describe('deep-link hash routing', () => {
  it('maps the native-sent hash to the record route', () => {
    expect(routeFromHash('#/journal/record')).toBe('/journal/record');
    expect(routeFromHash('#/journal/record/')).toBe('/journal/record');
    expect(routeFromHash('#/journal/record?from=telegram')).toBe('/journal/record');
    expect(routeFromHash('#/journal')).toBeNull();
    expect(routeFromHash('#/notes')).toBeNull();
    expect(routeFromHash('')).toBeNull();
  });

  it('opens the record screen from every route except itself', () => {
    expect(shouldOpenJournalRecord('/journal/record')).toBe(false);
    expect(shouldOpenJournalRecord('/journal/record/')).toBe(false);
    expect(shouldOpenJournalRecord('/')).toBe(true);
    expect(shouldOpenJournalRecord('/journal')).toBe(true);
    expect(shouldOpenJournalRecord('')).toBe(true);
  });
});

function nativeDeps(overrides: Partial<ReminderDeps> = {}): ReminderDeps {
  return {
    isTauriRuntime: () => true,
    scheduleNative: vi.fn(async () => {}),
    cancelNative: vi.fn(async () => {}),
    openMovementSettings: vi.fn(async () => ({})),
    tauriNotification: {
      requestPermission: vi.fn(async () => 'granted' as NotificationPermission),
      sendNotification: vi.fn(),
      cancel: vi.fn(async () => {}),
      Schedule: {
        interval: vi.fn(
          (interval: { hour: number; minute: number }, allowWhileIdle?: boolean) => ({
            interval,
            allowWhileIdle,
          }),
        ),
      },
    },
    requestWebPermission: vi.fn(async () => 'granted' as NotificationPermission),
    ...overrides,
  };
}

describe('scheduleDailyReminder', () => {
  it('arms the native reminder (boot-rearm source of truth) on Android', async () => {
    const deps = nativeDeps();
    await scheduleDailyReminder('21:30', 'America/New_York', deps);
    expect(deps.scheduleNative).toHaveBeenCalledWith(21, 30, 'America/New_York');
    // The native alarm owns the daily ping on Android: the plugin
    // notification scheduler is permission-only here, never double-fires.
    expect(deps.tauriNotification?.sendNotification).not.toHaveBeenCalled();
  });

  it('falls back to the notification plugin Schedule.interval in Tauri without the native vault', async () => {
    const deps = nativeDeps({
      scheduleNative: vi.fn(async () => {
        throw new Error('journal plugin unavailable outside the Android app');
      }),
    });
    await scheduleDailyReminder('21:30', 'America/New_York', deps);
    expect(deps.tauriNotification?.Schedule.interval).toHaveBeenCalledWith(
      { hour: 21, minute: 30 },
      true,
    );
    expect(deps.tauriNotification?.sendNotification).toHaveBeenCalledWith(
      expect.objectContaining({
        id: JOURNAL_REMINDER_NOTIFICATION_ID,
        schedule: { interval: { hour: 21, minute: 30 }, allowWhileIdle: true },
      }),
    );
  });

  it('uses Notification.requestPermission on the web', async () => {
    const deps = nativeDeps({
      isTauriRuntime: () => false,
      scheduleNative: vi.fn(async () => {
        throw new Error('journal plugin unavailable outside the Android app');
      }),
    });
    await scheduleDailyReminder('21:30', 'America/New_York', deps);
    expect(deps.requestWebPermission).toHaveBeenCalledTimes(1);
    expect(deps.tauriNotification?.sendNotification).not.toHaveBeenCalled();
  });

  it('rejects invalid input before touching any scheduler', async () => {
    const deps = nativeDeps();
    await expect(scheduleDailyReminder('25:00', 'America/New_York', deps)).rejects.toThrow();
    expect(deps.scheduleNative).not.toHaveBeenCalled();
  });
});

describe('cancelDailyReminder and exemption helpers', () => {
  it('cancels the native reminder', async () => {
    const deps = nativeDeps();
    await cancelDailyReminder(deps);
    expect(deps.cancelNative).toHaveBeenCalledTimes(1);
  });

  it('opens app settings for the exact-alarm grant and battery list for the exemption', async () => {
    const deps = nativeDeps();
    await requestExactAlarmExemption(deps);
    expect(deps.openMovementSettings).toHaveBeenCalledWith('app');
    await requestBatteryExemption(deps);
    expect(deps.openMovementSettings).toHaveBeenCalledWith('battery');
  });

  it('propagates exemption failures so the UI can show manual guidance', async () => {
    const deps = nativeDeps({
      openMovementSettings: vi.fn(async () => {
        throw new Error('unavailable');
      }),
    });
    await expect(requestExactAlarmExemption(deps)).rejects.toThrow('unavailable');
  });
});

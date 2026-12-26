import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

/**
 * Mirrors `movement.test.ts`: the Tauri core module is mocked but recorded, so
 * the "outside Tauri" tests can assert the bridge never imports it.
 */
const core = vi.hoisted(() => ({
  imported: 0,
  invoke: vi.fn(),
  addPluginListener: vi.fn(),
}));

vi.mock('@tauri-apps/api/core', () => {
  core.imported += 1;
  return { invoke: core.invoke, addPluginListener: core.addPluginListener };
});

const platform = vi.hoisted(() => ({
  isTauri: vi.fn(() => false),
}));

vi.mock('@/lib/native/platform', () => ({
  isTauri: platform.isTauri,
}));

import {
  JOURNAL_COMMANDS,
  JOURNAL_RECOVER_EVENT,
  JournalConfigurationError,
  JournalUnavailableError,
  JournalVaultFullError,
  isJournalNativeAvailable,
  loadJournalBridge,
  normalizeJournalSessionRecord,
  normalizeRecoverResult,
  readJournalConfig,
  subscribeJournalRecover,
} from './journal';

const ANDROID_UA =
  'Mozilla/5.0 (Linux; Android 16) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/140.0 Mobile Safari/537.36';
const DESKTOP_UA =
  'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36';

const SEALED = { sha256: 'abc123', bytes: 3, path: 'journal/s1/seg-000.seg' };

const SESSION = {
  id: 's1',
  deviceId: 'dev',
  capturedAt: '2026-12-13T21:00:00.000Z',
  tzOffsetMin: 0,
  modality: 'video',
  promptText: null,
  energy1To10: null,
  mood1To5: null,
  durationSec: 30,
  syncedSeqs: [],
  clearedSeqs: [],
  syncState: 'on_device',
  transcriptStatus: 'pending',
  entryId: 's1',
  backupVerifiedAt: null,
  offloadedAt: null,
  segments: [
    {
      seq: 0,
      segmentId: 'dev:s1:0',
      startedWallIso: '2026-12-13T21:00:00.000Z',
      mime: 'video/webm',
      bytes: 11,
      durationSec: 30,
      sha256: 'abc123',
      path: 'seg-000.seg',
      state: 'sealed',
      acked: false,
      backupCleared: false,
    },
  ],
};

function enterTauri(userAgent: string): void {
  platform.isTauri.mockReturnValue(true);
  vi.spyOn(window.navigator, 'userAgent', 'get').mockReturnValue(userAgent);
}

async function rejection(promise: Promise<unknown>): Promise<Error> {
  try {
    await promise;
  } catch (error) {
    return error as Error;
  }
  throw new Error('expected the promise to reject');
}

beforeEach(() => {
  platform.isTauri.mockReturnValue(false);
  window.localStorage.clear();
  core.invoke.mockReset();
  core.invoke.mockResolvedValue({});
  core.addPluginListener.mockReset();
  core.addPluginListener.mockResolvedValue({ unregister: vi.fn() });
});

afterEach(() => {
  vi.restoreAllMocks();
  platform.isTauri.mockReturnValue(false);
  window.localStorage.clear();
});

describe('journal command names', () => {
  it('matches the Rust plugin command names one-for-one', () => {
    expect(JOURNAL_COMMANDS).toEqual({
      configure: 'plugin:journal|configure',
      createSession: 'plugin:journal|create_session',
      updateSession: 'plugin:journal|update_session',
      sealSegment: 'plugin:journal|seal_segment',
      listSessions: 'plugin:journal|list_sessions',
      getSession: 'plugin:journal|get_session',
      getSegment: 'plugin:journal|get_segment',
      listTombstones: 'plugin:journal|list_tombstones',
      markAcked: 'plugin:journal|mark_acked',
      clearBackedUp: 'plugin:journal|clear_backed_up',
      deleteSession: 'plugin:journal|delete_session',
      recover: 'plugin:journal|recover',
      exportSession: 'plugin:journal|export_session',
      scheduleReminder: 'plugin:journal|schedule_reminder',
      cancelReminder: 'plugin:journal|cancel_reminder',
    });
    expect(JOURNAL_RECOVER_EVENT).toBe('recover');
  });
});

describe('availability', () => {
  it('is available only inside the Android Tauri WebView', () => {
    expect(isJournalNativeAvailable()).toBe(false);
    enterTauri(DESKTOP_UA);
    expect(isJournalNativeAvailable()).toBe(false);
    vi.restoreAllMocks();
    enterTauri(ANDROID_UA);
    expect(isJournalNativeAvailable()).toBe(true);
  });

  it('returns unavailable without importing Tauri core on the web', async () => {
    const importsBefore = core.imported;
    const error = await rejection(loadJournalBridge());
    expect(error).toBeInstanceOf(JournalUnavailableError);
    expect(error).toMatchObject({ name: 'JournalUnavailableError', code: 'unavailable' });
    expect(core.imported).toBe(importsBefore);
    expect(core.invoke).not.toHaveBeenCalled();
  });

  it('returns unavailable on desktop Tauri', async () => {
    enterTauri(DESKTOP_UA);
    const error = await rejection(loadJournalBridge());
    expect(error).toBeInstanceOf(JournalUnavailableError);
    expect((error as JournalUnavailableError).code).toBe('unavailable');
    expect(core.invoke).not.toHaveBeenCalled();
  });
});

describe('bridge commands', () => {
  beforeEach(() => {
    enterTauri(ANDROID_UA);
  });

  it('seals a segment with camelCase payload and normalizes the reply', async () => {
    core.invoke.mockResolvedValueOnce(SEALED);
    const bridge = await loadJournalBridge();

    const sealed = await bridge.sealSegment({
      sessionId: 's1',
      seq: 0,
      segmentId: 'dev:s1:0',
      fileName: 'seg-000.webm',
      mime: 'video/webm',
      startedWallIso: '2026-12-13T21:00:00.000Z',
      bytes: [1, 2, 3],
    });

    expect(core.invoke).toHaveBeenCalledWith(JOURNAL_COMMANDS.sealSegment, {
      sessionId: 's1',
      seq: 0,
      segmentId: 'dev:s1:0',
      fileName: 'seg-000.webm',
      mime: 'video/webm',
      startedWallIso: '2026-12-13T21:00:00.000Z',
      bytes: [1, 2, 3],
    });
    expect(sealed).toEqual(SEALED);
  });

  it('maps a native vault_full rejection to JournalVaultFullError', async () => {
    core.invoke.mockRejectedValueOnce('vault_full:1073741824');
    const bridge = await loadJournalBridge();

    const error = await rejection(
      bridge.sealSegment({
        sessionId: 's1',
        seq: 1,
        segmentId: 'dev:s1:1',
        fileName: 'seg-001.webm',
        mime: 'video/webm',
        startedWallIso: '2026-12-13T21:00:30.000Z',
        bytes: [9],
      }),
    );

    expect(error).toBeInstanceOf(JournalVaultFullError);
    expect((error as JournalVaultFullError).code).toBe('vault_full');
    expect((error as JournalVaultFullError).currentBytes).toBe(1073741824);
  });

  it('hands the localStorage config to native best-effort on load', async () => {
    window.localStorage.setItem('potaeto_core_url', 'https://core.example/');
    window.localStorage.setItem('potaeto_device_token', 'device-token');
    core.invoke.mockResolvedValue({ configured: true });

    await loadJournalBridge();

    expect(core.invoke).toHaveBeenCalledTimes(1);
    expect(core.invoke).toHaveBeenCalledWith(JOURNAL_COMMANDS.configure, {
      baseUrl: 'https://core.example',
      token: 'device-token',
    });
  });

  it('does not gate sealing on configuration (recording is never gated)', async () => {
    core.invoke.mockResolvedValue(SEALED);
    const bridge = await loadJournalBridge();

    await bridge.sealSegment({
      sessionId: 's1',
      seq: 0,
      segmentId: 'dev:s1:0',
      fileName: 'seg-000.webm',
      mime: 'video/webm',
      startedWallIso: '2026-12-13T21:00:00.000Z',
      bytes: [1],
    });

    expect(core.invoke).toHaveBeenCalledTimes(1);
    expect(core.invoke).toHaveBeenCalledWith(
      JOURNAL_COMMANDS.sealSegment,
      expect.objectContaining({ sessionId: 's1' }),
    );
  });

  it('refuses an explicit configure with empty values before invoking', async () => {
    const bridge = await loadJournalBridge();
    await expect(bridge.configure('', 'token')).rejects.toBeInstanceOf(
      JournalConfigurationError,
    );
    await expect(bridge.configure('https://core.example', ' ')).rejects.toBeInstanceOf(
      JournalConfigurationError,
    );
    expect(core.invoke).not.toHaveBeenCalled();
  });

  it('lists and gets sessions, normalizing the payloads', async () => {
    core.invoke.mockResolvedValueOnce([SESSION]);
    core.invoke.mockResolvedValueOnce(SESSION);
    const bridge = await loadJournalBridge();

    const sessions = await bridge.listSessions();
    expect(core.invoke).toHaveBeenCalledWith(JOURNAL_COMMANDS.listSessions, undefined);
    expect(sessions).toHaveLength(1);
    expect(sessions[0].id).toBe('s1');
    expect(sessions[0].deviceId).toBe('dev');
    expect(sessions[0].segments[0]).toMatchObject({ seq: 0, sha256: 'abc123', acked: false });

    const one = await bridge.getSession('s1');
    expect(core.invoke).toHaveBeenCalledWith(JOURNAL_COMMANDS.getSession, { sessionId: 's1' });
    expect(one?.id).toBe('s1');
  });

  it('returns null for a missing session', async () => {
    core.invoke.mockResolvedValueOnce(null);
    const bridge = await loadJournalBridge();
    await expect(bridge.getSession('nope')).resolves.toBeNull();
  });

  it('maps mark/clear/delete/recover/export/reminder payloads', async () => {
    core.invoke.mockResolvedValue({ adopted: 1, dropped: 2, partial: 0 });
    const bridge = await loadJournalBridge();

    await bridge.markAcked('s1', [0, 1]);
    expect(core.invoke).toHaveBeenLastCalledWith(JOURNAL_COMMANDS.markAcked, {
      sessionId: 's1',
      seqs: [0, 1],
    });

    await bridge.clearBackedUp('s1', [0]);
    expect(core.invoke).toHaveBeenLastCalledWith(JOURNAL_COMMANDS.clearBackedUp, {
      sessionId: 's1',
      seqs: [0],
    });

    await bridge.deleteSession('s1');
    expect(core.invoke).toHaveBeenLastCalledWith(JOURNAL_COMMANDS.deleteSession, {
      sessionId: 's1',
    });

    await expect(bridge.recover()).resolves.toEqual({ adopted: 1, dropped: 2, partial: 0 });
    expect(core.invoke).toHaveBeenLastCalledWith(JOURNAL_COMMANDS.recover, undefined);

    core.invoke.mockResolvedValueOnce({ path: '/data/export/s1' });
    await expect(bridge.exportSession('s1')).resolves.toEqual({ path: '/data/export/s1' });
    expect(core.invoke).toHaveBeenLastCalledWith(JOURNAL_COMMANDS.exportSession, {
      sessionId: 's1',
    });

    await bridge.scheduleReminder(21, 30, 'UTC');
    expect(core.invoke).toHaveBeenLastCalledWith(JOURNAL_COMMANDS.scheduleReminder, {
      hour: 21,
      minute: 30,
      timezone: 'UTC',
    });

    await bridge.cancelReminder();
    expect(core.invoke).toHaveBeenLastCalledWith(JOURNAL_COMMANDS.cancelReminder, undefined);
  });

  it('creates a session with the merged seed payload', async () => {
    core.invoke.mockResolvedValueOnce(SESSION);
    const bridge = await loadJournalBridge();

    const record = await bridge.createSession({
      id: 's1',
      deviceId: 'dev',
      capturedAt: '2026-12-13T21:00:00.000Z',
      tzOffsetMin: 330,
      modality: 'video',
      promptText: 'What happened today?',
    });

    expect(core.invoke).toHaveBeenCalledWith(JOURNAL_COMMANDS.createSession, {
      id: 's1',
      deviceId: 'dev',
      capturedAt: '2026-12-13T21:00:00.000Z',
      tzOffsetMin: 330,
      modality: 'video',
      promptText: 'What happened today?',
      syncState: null,
    });
    expect(record.id).toBe('s1');
    expect(record.tzOffsetMin).toBe(0);
  });

  it('updates a session with present-flags for nullable patch fields', async () => {
    core.invoke.mockResolvedValueOnce({ ...SESSION, energy1To10: 7 });
    const bridge = await loadJournalBridge();

    const record = await bridge.updateSession('s1', {
      promptText: null,
      energy1To10: 7,
      mood1To5: undefined,
    });

    expect(core.invoke).toHaveBeenCalledWith(JOURNAL_COMMANDS.updateSession, {
      id: 's1',
      deviceId: null,
      capturedAt: null,
      tzOffsetMin: null,
      modality: null,
      promptText: null,
      hasPromptText: true,
      energy1To10: 7,
      hasEnergy1To10: true,
      mood1To5: null,
      hasMood1To5: false,
      durationSec: null,
      syncState: null,
      transcriptStatus: null,
      entryId: null,
      hasEntryId: false,
    });
    expect(record?.energy1To10).toBe(7);
  });

  it('returns null when updating an unknown session', async () => {
    core.invoke.mockRejectedValueOnce(new Error('journal: session not found'));
    const bridge = await loadJournalBridge();
    await expect(bridge.updateSession('nope', { energy1To10: 3 })).resolves.toBeNull();
  });

  it('reads segment bytes and maps not-found to null', async () => {
    core.invoke.mockResolvedValueOnce({ bytes: [1, 2, 300], mime: 'video/webm' });
    core.invoke.mockRejectedValueOnce(new Error('journal: segment not found'));
    const bridge = await loadJournalBridge();

    await expect(bridge.getSegment('s1', 0)).resolves.toEqual({
      bytes: [1, 2, 44],
      mime: 'video/webm',
    });
    expect(core.invoke).toHaveBeenCalledWith(JOURNAL_COMMANDS.getSegment, {
      sessionId: 's1',
      seq: 0,
    });
    await expect(bridge.getSegment('s1', 9)).resolves.toBeNull();
  });

  it('lists tombstones filtering non-strings', async () => {
    core.invoke.mockResolvedValueOnce(['old1', 42, 'old2', null]);
    const bridge = await loadJournalBridge();
    await expect(bridge.listTombstones()).resolves.toEqual(['old1', 'old2']);
    expect(core.invoke).toHaveBeenCalledWith(JOURNAL_COMMANDS.listTombstones, undefined);
  });
});

describe('core config from storage', () => {
  it('trims the URL and requires both values', () => {
    window.localStorage.setItem('potaeto_core_url', ' https://core.example/ ');
    expect(readJournalConfig()).toBeNull();
    window.localStorage.setItem('potaeto_device_token', ' device-token ');
    expect(readJournalConfig()).toEqual({
      baseUrl: 'https://core.example',
      token: 'device-token',
    });
  });

  it('returns null when storage access throws', () => {
    const original = Object.getOwnPropertyDescriptor(window, 'localStorage');
    Object.defineProperty(window, 'localStorage', {
      configurable: true,
      get() {
        throw new Error('blocked');
      },
    });
    expect(readJournalConfig()).toBeNull();
    if (original) Object.defineProperty(window, 'localStorage', original);
  });
});

describe('normalization', () => {
  it('accepts the `id` alias and defaults missing state fields', () => {
    const record = normalizeJournalSessionRecord({
      id: 's9',
      segments: [{ seq: 2, segmentId: 'd:s9:2', startedWallIso: 't', mime: 'video/webm', bytes: 5 }],
    });
    expect(record).toMatchObject({
      id: 's9',
      deviceId: 'unknown-device',
      syncState: 'on_device',
      transcriptStatus: 'pending',
      entryId: 's9',
    });
    expect(record?.segments[0].bytes).toBe(5);
    expect(record?.segments[0]).toMatchObject({ seq: 2, acked: false, backupCleared: false });
  });

  it('rejects records without an id and drops malformed segments', () => {
    expect(normalizeJournalSessionRecord({ segments: [] })).toBeNull();
    expect(normalizeJournalSessionRecord(null)).toBeNull();
    const record = normalizeJournalSessionRecord({
      sessionId: 's1',
      segments: [{ seq: -1 }, { seq: 0, bytes: 3 }],
    });
    expect(record?.segments).toHaveLength(1);
  });

  it('normalizes recover counts', () => {
    expect(normalizeRecoverResult({ adopted: 2, dropped: 1, partial: 3 })).toEqual({
      adopted: 2,
      dropped: 1,
      partial: 3,
    });
    expect(normalizeRecoverResult(undefined)).toEqual({ adopted: 0, dropped: 0, partial: 0 });
    expect(normalizeRecoverResult({ adopted: -1, dropped: 'x' })).toEqual({
      adopted: 0,
      dropped: 0,
      partial: 0,
    });
  });
});

describe('recover event subscription', () => {
  it('delivers the recover() result to a late subscriber that missed the event', async () => {
    enterTauri(ANDROID_UA);
    const unregister = vi.fn();
    core.addPluginListener.mockResolvedValueOnce({ unregister });
    core.invoke.mockResolvedValueOnce({ adopted: 2, dropped: 1, partial: 0 });
    const received: unknown[] = [];

    // The plugin `load()` event fired before this listener registered, so
    // the listener payload never arrives; subscribeJournalRecover must fall
    // back to running recover() itself and deliver that result.
    const handle = await subscribeJournalRecover((r) => received.push(r));

    expect(core.addPluginListener).toHaveBeenCalledTimes(1);
    const [plugin, event] = core.addPluginListener.mock.calls[0];
    expect(plugin).toBe('journal');
    expect(event).toBe(JOURNAL_RECOVER_EVENT);
    expect(core.invoke).toHaveBeenCalledWith(JOURNAL_COMMANDS.recover, undefined);
    expect(received).toEqual([{ adopted: 2, dropped: 1, partial: 0 }]);

    await handle.unregister();
    expect(unregister).toHaveBeenCalledTimes(1);
  });

  it('delivers exactly once when the event wins the race with recover()', async () => {
    enterTauri(ANDROID_UA);
    const unregister = vi.fn();
    core.addPluginListener.mockResolvedValueOnce({ unregister });
    let resolveRecover: (v: unknown) => void = () => {};
    core.invoke.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveRecover = resolve;
        }),
    );
    const received: unknown[] = [];

    const pending = subscribeJournalRecover((r) => received.push(r));
    // Let registration complete, then fire the event before recover() lands.
    await vi.waitFor(() => expect(core.addPluginListener).toHaveBeenCalledTimes(1));
    const listener = core.addPluginListener.mock.calls[0][2];
    listener({ adopted: 5, dropped: 0, partial: 1 });
    resolveRecover({ adopted: 0, dropped: 0, partial: 0 });

    await pending;
    expect(received).toEqual([{ adopted: 5, dropped: 0, partial: 1 }]);
  });

  it('rejects subscriptions outside the Android app', async () => {
    const error = await rejection(subscribeJournalRecover(() => {}));
    expect(error).toBeInstanceOf(JournalUnavailableError);
    expect(core.addPluginListener).not.toHaveBeenCalled();
  });
});

import { cleanup, render, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
  isNativeAudioAvailable: vi.fn<() => boolean>(() => false),
  consumeOpenPlayer: vi.fn<
    () => Promise<{ open: boolean; mediaId: string | null } | null>
  >(async () => null),
  addOpenPlayerListener: vi.fn<
    (
      callback: (payload: { open: boolean; mediaId: string | null }) => void,
    ) => Promise<{ unregister: () => Promise<void> | void } | null>
  >(async () => null),
}));

vi.mock('@/modules/library/native/audiobook', () => ({
  isNativeAudioAvailable: mocks.isNativeAudioAvailable,
  consumeOpenPlayer: mocks.consumeOpenPlayer,
  addOpenPlayerListener: mocks.addOpenPlayerListener,
}));

import { OpenPlayerNav, shouldOpenPlayer } from './OpenPlayerNav';

let unregister: ReturnType<typeof vi.fn>;
let listener: ((payload: { open: boolean; mediaId: string | null }) => void) | null;

function fakeListener() {
  unregister = vi.fn<() => Promise<void>>(async () => {});
  listener = null;
  mocks.addOpenPlayerListener.mockImplementation(async (callback) => {
    listener = callback;
    return { unregister: unregister as unknown as () => Promise<void> };
  });
}

describe('shouldOpenPlayer', () => {
  it('navigates from every route except the player screen itself', () => {
    expect(shouldOpenPlayer('/library')).toBe(false);
    expect(shouldOpenPlayer('/library/')).toBe(false);
    expect(shouldOpenPlayer('/')).toBe(true);
    expect(shouldOpenPlayer('/notes')).toBe(true);
    expect(shouldOpenPlayer('')).toBe(true);
  });
});

describe('OpenPlayerNav', () => {
  beforeEach(() => {
    window.history.replaceState(null, '', '/');
    mocks.isNativeAudioAvailable.mockReturnValue(false);
    mocks.consumeOpenPlayer.mockImplementation(async () => null);
    mocks.addOpenPlayerListener.mockImplementation(async () => null);
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('does nothing outside the native runtime', async () => {
    render(<OpenPlayerNav />);

    await waitFor(() => expect(mocks.isNativeAudioAvailable).toHaveBeenCalled());
    expect(mocks.consumeOpenPlayer).not.toHaveBeenCalled();
    expect(mocks.addOpenPlayerListener).not.toHaveBeenCalled();
  });

  it('navigates to the library when the pending intent requests the player', async () => {
    const assign = vi.fn();
    window.history.replaceState(null, '', '/notes');
    mocks.isNativeAudioAvailable.mockReturnValue(true);
    fakeListener();
    mocks.consumeOpenPlayer.mockImplementation(async () => ({
      open: true,
      mediaId: 'asset-1',
    }));

    render(<OpenPlayerNav navigate={assign} />);

    await waitFor(() => expect(assign).toHaveBeenCalledWith('/library'));
    expect(mocks.consumeOpenPlayer).toHaveBeenCalledTimes(1);
  });

  it('stays on the library screen when it is already open', async () => {
    const assign = vi.fn();
    window.history.replaceState(null, '', '/library');
    mocks.isNativeAudioAvailable.mockReturnValue(true);
    fakeListener();
    mocks.consumeOpenPlayer.mockImplementation(async () => ({
      open: true,
      mediaId: null,
    }));

    render(<OpenPlayerNav navigate={assign} />);

    await waitFor(() => expect(mocks.addOpenPlayerListener).toHaveBeenCalled());
    expect(assign).not.toHaveBeenCalled();
  });

  it('consumes again when the plugin pushes the open_player event', async () => {
    const assign = vi.fn();
    window.history.replaceState(null, '', '/notes');
    mocks.isNativeAudioAvailable.mockReturnValue(true);
    fakeListener();
    mocks.consumeOpenPlayer.mockImplementation(async () => null);

    render(<OpenPlayerNav navigate={assign} />);
    await waitFor(() => expect(listener).not.toBeNull());

    listener?.({ open: true, mediaId: 'asset-1' });

    await waitFor(() => expect(assign).toHaveBeenCalledWith('/library'));
    // Once on mount, once for the event.
    expect(mocks.consumeOpenPlayer).toHaveBeenCalledTimes(2);
  });

  it('ignores the event payload when it is not an open request', async () => {
    const assign = vi.fn();
    window.history.replaceState(null, '', '/notes');
    mocks.isNativeAudioAvailable.mockReturnValue(true);
    fakeListener();
    mocks.consumeOpenPlayer.mockImplementation(async () => null);

    render(<OpenPlayerNav navigate={assign} />);
    await waitFor(() => expect(listener).not.toBeNull());

    listener?.({ open: false, mediaId: null });

    expect(assign).not.toHaveBeenCalled();
  });

  it('unregisters the plugin listener on unmount', async () => {
    mocks.isNativeAudioAvailable.mockReturnValue(true);
    fakeListener();

    const { unmount } = render(<OpenPlayerNav />);
    await waitFor(() => expect(mocks.addOpenPlayerListener).toHaveBeenCalled());

    unmount();
    expect(unregister).toHaveBeenCalledTimes(1);
  });
});

import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useGaze } from './useGaze';

let frames: FrameRequestCallback[] = [];
let nextFrameId = 1;
let requestAnimationFrameMock: ReturnType<typeof vi.fn>;
let cancelAnimationFrameMock: ReturnType<typeof vi.fn>;

function installRaf() {
  frames = [];
  nextFrameId = 1;
  requestAnimationFrameMock = vi.fn((callback: FrameRequestCallback) => {
    frames.push(callback);
    return nextFrameId++;
  });
  cancelAnimationFrameMock = vi.fn();
  vi.stubGlobal('requestAnimationFrame', requestAnimationFrameMock);
  vi.stubGlobal('cancelAnimationFrame', cancelAnimationFrameMock);
}

function runFrame(time: number) {
  const callback = frames.shift();
  if (!callback) throw new Error('no frame was scheduled');
  act(() => {
    callback(time);
  });
}

function setVisibility(state: DocumentVisibilityState) {
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    get: () => state,
  });
  act(() => {
    document.dispatchEvent(new Event('visibilitychange'));
  });
}

function makeAvatarRef(): { current: HTMLDivElement } {
  const avatar = document.createElement('div');
  document.body.appendChild(avatar);
  return { current: avatar };
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  delete (document as { visibilityState?: DocumentVisibilityState }).visibilityState;
  document.body.replaceChildren();
});

describe('useGaze', () => {
  beforeEach(() => {
    installRaf();
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      get: () => 'visible',
    });
  });

  it('does not re-render when the gaze target is stationary', () => {
    const renders = { count: 0 };
    const avatarRef = makeAvatarRef();

    renderHook(() => {
      renders.count += 1;
      return useGaze(avatarRef);
    });

    for (const time of [0, 16, 32, 48, 64, 80, 96]) {
      runFrame(time);
    }

    expect(renders.count).toBe(1);
  });

  it('emits at most one update per 66 ms', () => {
    const avatarRef = makeAvatarRef();

    renderHook(() => useGaze(avatarRef));

    act(() => {
      window.dispatchEvent(new MouseEvent('mousemove', { clientX: 300, clientY: 0 }));
    });

    runFrame(100);
    expect(frames).toHaveLength(1);

    runFrame(120);
    // The 20 ms frame is throttled but still schedules the next frame.
    expect(frames).toHaveLength(1);

    runFrame(180);
    expect(frames).toHaveLength(1);
  });

  it('does not schedule frames while hidden and restarts on visible', () => {
    const avatarRef = makeAvatarRef();

    renderHook(() => useGaze(avatarRef));

    const staleFrame = frames[0];
    frames.length = 0;

    setVisibility('hidden');
    expect(cancelAnimationFrameMock).toHaveBeenCalled();

    act(() => {
      staleFrame(0);
    });
    expect(frames).toHaveLength(0);

    setVisibility('visible');
    expect(frames).toHaveLength(1);
  });
});

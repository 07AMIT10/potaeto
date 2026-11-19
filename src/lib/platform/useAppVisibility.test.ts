import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { memMark } from '@/lib/perf/mem-markers';
import { useAppVisibility } from './useAppVisibility';

vi.mock('@/lib/perf/mem-markers', () => ({
  memMark: vi.fn(),
}));

const memMarkMock = vi.mocked(memMark);

function setVisibility(state: DocumentVisibilityState) {
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    get: () => state,
  });
}

function dispatch(type: 'visibilitychange' | 'pagehide' | 'pageshow') {
  act(() => {
    (type === 'visibilitychange' ? document : window).dispatchEvent(new Event(type));
  });
}

describe('useAppVisibility', () => {
  beforeEach(() => {
    setVisibility('visible');
    memMarkMock.mockClear();
  });

  afterEach(() => {
    setVisibility('visible');
  });

  it('starts visible and reports hidden after visibilitychange', () => {
    const onChange = vi.fn();
    const { result } = renderHook(() => useAppVisibility(onChange));

    expect(result.current.hidden).toBe(false);

    setVisibility('hidden');
    dispatch('visibilitychange');

    expect(result.current.hidden).toBe(true);
    expect(onChange).toHaveBeenLastCalledWith(true);
    expect(memMarkMock).toHaveBeenCalledWith('vis', 'hidden');
  });

  it('treats pagehide as hidden and pageshow as visible', () => {
    const onChange = vi.fn();
    const { result } = renderHook(() => useAppVisibility(onChange));

    dispatch('pagehide');
    expect(result.current.hidden).toBe(true);
    expect(memMarkMock).toHaveBeenCalledWith('vis', 'hidden');

    dispatch('pageshow');
    expect(result.current.hidden).toBe(false);
    expect(memMarkMock).toHaveBeenCalledWith('vis', 'visible');
  });

  it('calls the transition callback exactly once per event', () => {
    const calls: boolean[][] = [];
    const { result } = renderHook(() =>
      useAppVisibility((hidden) => {
        calls.push([hidden]);
      }),
    );

    setVisibility('hidden');
    dispatch('visibilitychange');
    dispatch('visibilitychange');

    expect(result.current.hidden).toBe(true);
    expect(calls).toEqual([[true], [true]]);
  });

  it('removes its listeners on unmount', () => {
    const onChange = vi.fn();
    const { unmount } = renderHook(() => useAppVisibility(onChange));

    unmount();
    setVisibility('hidden');
    dispatch('visibilitychange');
    dispatch('pagehide');

    expect(onChange).not.toHaveBeenCalled();
  });

  it('delivers one transition per event so a loop cannot double-start', () => {
    const events: boolean[] = [];
    const { result } = renderHook(() =>
      useAppVisibility((hidden) => {
        events.push(hidden);
      }),
    );

    setVisibility('hidden');
    dispatch('visibilitychange');
    setVisibility('visible');
    dispatch('visibilitychange');

    expect(result.current.hidden).toBe(false);
    expect(events).toEqual([true, false]);
  });
});

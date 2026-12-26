import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
  isNativeAudioAvailable: vi.fn<() => boolean>(() => false),
  html: 0,
  native: 0,
}));

vi.mock('@/modules/library/native/audiobook', () => ({
  isNativeAudioAvailable: mocks.isNativeAudioAvailable,
}));

vi.mock('./html-engine', () => ({
  HtmlAudioEngine: class {
    constructor() {
      mocks.html += 1;
    }
  },
}));

vi.mock('./native-engine', () => ({
  NativeAudioEngine: class {
    constructor() {
      mocks.native += 1;
    }
  },
}));

import {
  createAudioEngine,
  getAudioEngine,
  getAudioEngineKind,
  resetAudioEngineForTests,
} from './engine';

describe('createAudioEngine', () => {
  beforeEach(() => {
    resetAudioEngineForTests();
    mocks.html = 0;
    mocks.native = 0;
    mocks.isNativeAudioAvailable.mockReturnValue(false);
  });

  afterEach(() => {
    resetAudioEngineForTests();
  });

  it('uses the HTML engine on web/desktop', () => {
    const engine = createAudioEngine();
    expect(getAudioEngineKind()).toBe('html');
    expect(mocks.html).toBe(1);
    expect(mocks.native).toBe(0);
    expect(engine).toBe(getAudioEngine());
  });

  it('uses the native engine on Android Tauri only', () => {
    mocks.isNativeAudioAvailable.mockReturnValue(true);
    const engine = createAudioEngine();
    expect(getAudioEngineKind()).toBe('native');
    expect(mocks.native).toBe(1);
    expect(mocks.html).toBe(0);
    expect(engine).toBe(getAudioEngine());
  });

  it('never creates two engines across calls', () => {
    const first = createAudioEngine();
    const second = createAudioEngine();
    const third = getAudioEngine();

    expect(second).toBe(first);
    expect(third).toBe(first);
    expect(mocks.html + mocks.native).toBe(1);
  });

  it('respects a platform change only after an explicit reset', () => {
    createAudioEngine();
    mocks.isNativeAudioAvailable.mockReturnValue(true);
    expect(createAudioEngine()).toBe(getAudioEngine());
    expect(mocks.html).toBe(1);

    resetAudioEngineForTests();
    createAudioEngine();
    expect(mocks.native).toBe(1);
  });
});

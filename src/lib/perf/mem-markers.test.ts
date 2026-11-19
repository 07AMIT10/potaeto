import { afterEach, describe, expect, it, vi } from 'vitest';
import { memMark } from './mem-markers';

afterEach(() => {
  vi.restoreAllMocks();
});

describe('memMark', () => {
  it('prefixes every line with the POTAETO_MEM tag', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});

    memMark('vis', 'hidden');

    expect(warn).toHaveBeenCalledWith('[POTAETO_MEM] vis:hidden');
  });

  it('appends a numeric detail after a colon', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});

    memMark('chat:mounted', 12);

    expect(warn).toHaveBeenCalledWith('[POTAETO_MEM] chat:mounted:12');
  });

  it('never throws when console.warn is unavailable', () => {
    vi.spyOn(console, 'warn').mockImplementation(() => {
      throw new Error('console closed');
    });

    expect(() => memMark('analyze', 'start')).not.toThrow();
  });
});

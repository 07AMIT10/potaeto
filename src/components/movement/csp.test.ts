import { afterEach, describe, expect, it } from 'vitest';
import { coreOrigin, movementCsp } from './MovementMap';

const cspOf = (csp: string, directive: string): string | undefined =>
  csp
    .split(';')
    .map((entry) => entry.trim())
    .find((entry) => entry.startsWith(`${directive} `));

describe('movementCsp', () => {
  afterEach(() => {
    localStorage.clear();
  });

  it('allows the configured core origin in connect-src on a Tauri-style document', () => {
    const csp = movementCsp('http://192.0.2.10:8010');
    expect(cspOf(csp, 'connect-src')).toBe(
      "connect-src 'self' http://192.0.2.10:8010",
    );
    expect(csp).toContain("worker-src 'self' blob:");
    expect(cspOf(csp, 'img-src')).toBe(
      "img-src 'self' data: blob: http://192.0.2.10:8010",
    );
    expect(cspOf(csp, 'default-src')).toBe("default-src 'self'");
    // A host is never a wildcard.
    expect(csp).not.toContain('connect-src *');
  });

  it('keeps connect-src same-origin when the core is same-origin or unset', () => {
    expect(cspOf(movementCsp(''), 'connect-src')).toBe("connect-src 'self'");
    expect(cspOf(movementCsp('   '), 'connect-src')).toBe("connect-src 'self'");
    expect(cspOf(movementCsp(undefined), 'connect-src')).toBe("connect-src 'self'");
    expect(cspOf(movementCsp('/v1'), 'connect-src')).toBe(
      `connect-src 'self' ${window.location.origin}`,
    );
  });

  it('derives the origin from the persisted core URL when none is passed', () => {
    localStorage.setItem('potaeto_core_url', 'http://192.0.2.10:8010/');
    expect(coreOrigin()).toBe('http://192.0.2.10:8010');
    expect(cspOf(movementCsp(), 'connect-src')).toBe(
      "connect-src 'self' http://192.0.2.10:8010",
    );
  });

  it('drops the path and query so only the origin is granted', () => {
    expect(coreOrigin('http://192.0.2.10:8010/v1?x=1')).toBe(
      'http://192.0.2.10:8010',
    );
  });
});

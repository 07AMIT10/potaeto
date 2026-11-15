import { describe, expect, it, beforeEach, afterEach, vi } from 'vitest';
import {
  DEFAULT_REMOTE_CORE_URL,
  isTauriEnvironment,
  resolveCoreBaseUrl,
} from './config';

describe('Core Config & Network URL Resolution', () => {
  const originalLocation = window.location;

  beforeEach(() => {
    localStorage.clear();
    delete (window as unknown as { __TAURI_INTERNALS__?: unknown }).__TAURI_INTERNALS__;
  });

  afterEach(() => {
    localStorage.clear();
    vi.unstubAllEnvs();
  });

  it('prefers explicit parameter over localStorage and environment', () => {
    localStorage.setItem('potaeto_core_url', 'http://stored.example.com');
    expect(resolveCoreBaseUrl('http://explicit.example.com/')).toBe('http://explicit.example.com');
  });

  it('prefers localStorage over default when no explicit URL is passed', () => {
    localStorage.setItem('potaeto_core_url', 'https://custom-core.example.com:8080/');
    expect(resolveCoreBaseUrl()).toBe('https://custom-core.example.com:8080');
  });

  it('resolves DEFAULT_REMOTE_CORE_URL in Tauri environment when no stored URL', () => {
    // Simulate Tauri origin
    vi.stubGlobal('location', {
      origin: 'http://tauri.localhost',
      href: 'http://tauri.localhost/index.html',
    });

    expect(isTauriEnvironment()).toBe(true);
    expect(resolveCoreBaseUrl()).toBe(DEFAULT_REMOTE_CORE_URL);

    // Restore location
    vi.stubGlobal('location', originalLocation);
  });

  it('resolves tauri:// origin as Tauri environment', () => {
    vi.stubGlobal('location', {
      origin: 'tauri://localhost',
      href: 'tauri://localhost',
    });

    expect(isTauriEnvironment()).toBe(true);
    expect(resolveCoreBaseUrl()).toBe(DEFAULT_REMOTE_CORE_URL);

    vi.stubGlobal('location', originalLocation);
  });

  it('resolves __TAURI_INTERNALS__ as Tauri environment', () => {
    (window as unknown as { __TAURI_INTERNALS__?: Record<string, unknown> }).__TAURI_INTERNALS__ = {};

    expect(isTauriEnvironment()).toBe(true);
    expect(resolveCoreBaseUrl()).toBe(DEFAULT_REMOTE_CORE_URL);

    delete (window as unknown as { __TAURI_INTERNALS__?: unknown }).__TAURI_INTERNALS__;
  });

  it('defaults to empty string in standard web browser for same-origin /v1/*', () => {
    vi.stubGlobal('location', {
      origin: 'http://localhost:3000',
      href: 'http://localhost:3000',
    });

    expect(isTauriEnvironment()).toBe(false);
    expect(resolveCoreBaseUrl()).toBe('');

    vi.stubGlobal('location', originalLocation);
  });

  it('trims whitespace and trailing slashes correctly', () => {
    localStorage.setItem('potaeto_core_url', '  https://server.example.com/api///  ');
    expect(resolveCoreBaseUrl()).toBe('https://server.example.com/api');
  });
});

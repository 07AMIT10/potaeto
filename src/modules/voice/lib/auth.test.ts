import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  VOICE_AUTH_REQUIRED_MESSAGE,
  VOICE_WS_SUBPROTOCOL,
  VoiceAuthError,
  getVoiceToken,
  surfaceVoiceAuthError,
  voiceAuthErrorFor,
  voiceAuthHeaders,
  voiceRequestInit,
  voiceWebSocketProtocols,
  voiceWebSocketUrl,
} from './auth';

beforeEach(() => {
  localStorage.clear();
});

describe('voice auth helpers', () => {
  it('prefers an explicit token over localStorage', () => {
    localStorage.setItem('potaeto_device_token', 'stored-token');
    expect(getVoiceToken('explicit')).toBe('explicit');
    expect(getVoiceToken()).toBe('stored-token');
  });

  it('returns no bearer header without a token', () => {
    expect(voiceAuthHeaders()).toEqual({});
  });

  it('adds bearer and credentials include to request init', () => {
    const init = voiceRequestInit(
      { method: 'POST', headers: { 'Content-Type': 'application/json' } },
      'tok'
    );
    expect(init.credentials).toBe('include');
    expect(new Headers(init.headers).get('authorization')).toBe('Bearer tok');
    expect(new Headers(init.headers).get('content-type')).toBe('application/json');
  });

  it('offers the marker first and the token second', () => {
    expect(voiceWebSocketProtocols(undefined)).toEqual([VOICE_WS_SUBPROTOCOL]);
    expect(voiceWebSocketProtocols('tok')).toEqual([VOICE_WS_SUBPROTOCOL, 'tok']);
  });

  it('never puts a token in a websocket URL', () => {
    localStorage.setItem('potaeto_device_token', 'tok');
    const url = voiceWebSocketUrl('https://core.example', '/v1/voice/duplex');
    expect(url).toBe('wss://core.example/v1/voice/duplex');
    expect(url).not.toContain('token=');
  });

  it('maps 401 to a re-pair error only', () => {
    expect(voiceAuthErrorFor(new Response(null, { status: 401 }))).toBeInstanceOf(
      VoiceAuthError
    );
    expect(voiceAuthErrorFor(new Response(null, { status: 500 }))).toBeNull();
  });

  it('surfaces the re-pair message through a callback', () => {
    const onAuthError = vi.fn();
    surfaceVoiceAuthError(onAuthError);
    expect(onAuthError).toHaveBeenCalledWith(VOICE_AUTH_REQUIRED_MESSAGE);
  });
});

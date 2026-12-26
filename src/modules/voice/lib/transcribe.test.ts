import { beforeEach, describe, expect, it, vi } from 'vitest';
import { VoiceAuthError } from './auth';
import { postVoiceTranscribe } from './transcribe';

beforeEach(() => {
  localStorage.setItem('potaeto_device_token', 'device-token');
});

describe('postVoiceTranscribe', () => {
  it('uploads with credentials include and the bearer header', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ text: ' hello ' }), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      })
    );
    const text = await postVoiceTranscribe(new Blob(['x']), {
      baseUrl: 'http://127.0.0.1:8010',
      fetchImpl: fetchMock,
    });
    expect(text).toBe('hello');
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('http://127.0.0.1:8010/v1/voice/transcribe');
    expect(init.credentials).toBe('include');
    expect(new Headers(init.headers).get('authorization')).toBe('Bearer device-token');
    expect(init.body).toBeInstanceOf(FormData);
  });

  it('throws VoiceAuthError on 401', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(null, { status: 401 }));
    await expect(
      postVoiceTranscribe(new Blob(['x']), { fetchImpl: fetchMock })
    ).rejects.toBeInstanceOf(VoiceAuthError);
  });
});

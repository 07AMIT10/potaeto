/**
 * Authenticated upload of recorded audio to `/v1/voice/transcribe`.
 */

import { resolveCoreBaseUrl } from '@/lib/core/config';
import { VoiceAuthError, voiceAuthErrorFor, voiceRequestInit } from './auth';

export interface TranscribeOptions {
  baseUrl?: string;
  token?: string;
  fetchImpl?: typeof fetch;
  filename?: string;
}

function normalizeBaseUrl(url: string): string {
  return url.trim().replace(/\/+$/, '');
}

export async function postVoiceTranscribe(
  blob: Blob,
  options: TranscribeOptions = {}
): Promise<string> {
  const baseUrl = normalizeBaseUrl(options.baseUrl ?? resolveCoreBaseUrl());
  const formData = new FormData();
  formData.append('file', blob, options.filename ?? 'speech.webm');

  const fetchImpl =
    options.fetchImpl ?? (typeof fetch !== 'undefined' ? fetch : null);
  if (!fetchImpl) {
    throw new Error('transcribe failed: fetch unavailable');
  }

  const response = await fetchImpl(
    `${baseUrl}/v1/voice/transcribe`,
    voiceRequestInit({ method: 'POST', body: formData }, options.token)
  );

  const authError = voiceAuthErrorFor(response);
  if (authError instanceof VoiceAuthError) {
    throw authError;
  }
  if (!response.ok) {
    throw new Error(`transcribe failed: ${response.status}`);
  }

  const data = (await response.json()) as { text?: string };
  return data.text?.trim() ?? '';
}

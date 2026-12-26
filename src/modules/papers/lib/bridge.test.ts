import { describe, expect, it } from 'vitest';
import {
  buildHostMessage,
  createBridgeRateLimiter,
  payloadText,
  validateArtifactMessage,
} from './bridge';
import { ARTIFACT_MESSAGE_TYPES, BRIDGE_MAX_BYTES, BRIDGE_PROTOCOL } from './types';

const source = {} as MessageEventSource;
const otherSource = {} as MessageEventSource;

describe('validateArtifactMessage', () => {
  it('accepts a valid message from the expected iframe contentWindow', () => {
    const result = validateArtifactMessage(
      {
        protocol: 'papers.v1',
        type: 'QUIZ_ANSWER',
        payload: { question_id: 'q1', correct: true, certainty: 'certain' },
      },
      source,
      source,
    );
    expect(result.ok).toBe(true);
    if (result.ok) {
      expect(result.message.protocol).toBe('papers.v1');
      expect(result.message.type).toBe('QUIZ_ANSWER');
      expect(result.message.payload).toEqual({
        question_id: 'q1',
        correct: true,
        certainty: 'certain',
      });
    }
  });

  it('allows payload to be omitted and accepts every whitelisted event type', () => {
    for (const type of ARTIFACT_MESSAGE_TYPES) {
      const result = validateArtifactMessage(
        { protocol: BRIDGE_PROTOCOL, type },
        source,
        source,
      );
      expect(result.ok).toBe(true);
    }
    const withUndefined = validateArtifactMessage(
      { protocol: 'papers.v1', type: 'READY', payload: undefined },
      source,
      source,
    );
    expect(withUndefined.ok).toBe(true);
  });

  it('rejects missing, null, or mismatched sources', () => {
    const message = { protocol: 'papers.v1', type: 'READY' };
    expect(validateArtifactMessage(message, null, source)).toMatchObject({
      ok: false,
      reason: 'missing_source',
    });
    expect(validateArtifactMessage(message, source, null)).toMatchObject({
      ok: false,
      reason: 'missing_source',
    });
    expect(validateArtifactMessage(message, null, null)).toMatchObject({ ok: false });
    expect(validateArtifactMessage(message, source, otherSource)).toMatchObject({
      ok: false,
      reason: 'source_mismatch',
    });
  });

  it('rejects wrong protocol, unknown type, non-object payload, and non-object data', () => {
    expect(
      validateArtifactMessage({ protocol: 'other.v1', type: 'READY' }, source, source),
    ).toMatchObject({ ok: false, reason: 'invalid_protocol' });
    expect(
      validateArtifactMessage({ protocol: 'papers.v1', type: 'EVAL' }, source, source),
    ).toMatchObject({ ok: false, reason: 'invalid_type' });
    expect(
      validateArtifactMessage({ protocol: 'papers.v1', type: 'READY', payload: [] }, source, source),
    ).toMatchObject({ ok: false, reason: 'invalid_payload' });
    expect(
      validateArtifactMessage(
        { protocol: 'papers.v1', type: 'READY', payload: 'text' },
        source,
        source,
      ),
    ).toMatchObject({ ok: false, reason: 'invalid_payload' });
    expect(validateArtifactMessage('READY', source, source)).toMatchObject({
      ok: false,
      reason: 'invalid_message',
    });
    expect(validateArtifactMessage(null, source, source)).toMatchObject({
      ok: false,
      reason: 'invalid_message',
    });
    expect(validateArtifactMessage([], source, source)).toMatchObject({ ok: false });
  });

  it('caps serialized message size at 64 KiB', () => {
    const nearLimit = validateArtifactMessage(
      {
        protocol: 'papers.v1',
        type: 'SAVE_INSIGHT',
        payload: { text: 'a'.repeat(1000) },
      },
      source,
      source,
    );
    expect(nearLimit.ok).toBe(true);

    const tooBig = validateArtifactMessage(
      {
        protocol: 'papers.v1',
        type: 'SAVE_INSIGHT',
        payload: { text: 'a'.repeat(BRIDGE_MAX_BYTES) },
      },
      source,
      source,
    );
    expect(tooBig).toMatchObject({ ok: false, reason: 'message_too_large' });
  });
});

describe('createBridgeRateLimiter', () => {
  it('allows a burst up to the limit and slides the window', () => {
    const limiter = createBridgeRateLimiter(3);
    expect(limiter.allow(0)).toBe(true);
    expect(limiter.allow(100)).toBe(true);
    expect(limiter.allow(200)).toBe(true);
    expect(limiter.allow(300)).toBe(false);
    expect(limiter.count()).toBe(3);
    // Still inside the 1s window for timestamp 0.
    expect(limiter.allow(999)).toBe(false);
    // Timestamp 0 falls out at 1000ms, freeing one slot.
    expect(limiter.allow(1000)).toBe(true);
    expect(limiter.allow(1001)).toBe(false);
  });

  it('defaults to 30 messages per second and resets cleanly', () => {
    const limiter = createBridgeRateLimiter();
    for (let i = 0; i < 30; i += 1) {
      expect(limiter.allow(500)).toBe(true);
    }
    expect(limiter.allow(500)).toBe(false);
    expect(limiter.allow(1600)).toBe(true);
    limiter.reset();
    expect(limiter.count()).toBe(0);
    expect(limiter.allow(1600)).toBe(true);
  });
});

describe('buildHostMessage', () => {
  it('wraps host payloads with the papers.v1 protocol', () => {
    expect(buildHostMessage('INIT_STATE', { theme: 'dark', depthTier: 'critic' })).toEqual({
      protocol: 'papers.v1',
      type: 'INIT_STATE',
      payload: { theme: 'dark', depthTier: 'critic' },
    });
    expect(buildHostMessage('SET_ZOOM_TIER')).toEqual({
      protocol: 'papers.v1',
      type: 'SET_ZOOM_TIER',
      payload: {},
    });
    expect(buildHostMessage('SET_THEME', { theme: 'dark' })).toEqual({
      protocol: 'papers.v1',
      type: 'SET_THEME',
      payload: { theme: 'dark' },
    });
    expect(
      buildHostMessage('INSIGHT_STATUS', {
        ok: true,
        text: 'Saved idea',
        status: 'saved',
        message: 'Insight saved.',
      }),
    ).toEqual({
      protocol: 'papers.v1',
      type: 'INSIGHT_STATUS',
      payload: {
        ok: true,
        text: 'Saved idea',
        status: 'saved',
        message: 'Insight saved.',
      },
    });
    expect(buildHostMessage('HIGHLIGHT_NODE', { node_id: 'n1' }).payload).toEqual({
      node_id: 'n1',
    });
  });

  it('accepts SCROLL_SYNC from the expected iframe contentWindow', () => {
    const result = validateArtifactMessage(
      { protocol: 'papers.v1', type: 'SCROLL_SYNC', payload: { ratio: 0.42 } },
      source,
      source,
    );
    expect(result.ok).toBe(true);
    if (result.ok) {
      expect(result.message.type).toBe('SCROLL_SYNC');
      expect(result.message.payload).toEqual({ ratio: 0.42 });
    }
  });
});

describe('payloadText', () => {
  it('extracts the first non-empty string field, including string arrays', () => {
    expect(payloadText({ term: ' KL ', explanation: 'Divergence' }, ['explanation', 'term'])).toBe(
      'Divergence',
    );
    expect(payloadText({ lines: ['one', '', 'two'] }, ['lines'])).toBe('one\ntwo');
    expect(payloadText(undefined, ['text'])).toBe('');
    expect(payloadText({ text: 123 }, ['text'])).toBe('');
  });
});

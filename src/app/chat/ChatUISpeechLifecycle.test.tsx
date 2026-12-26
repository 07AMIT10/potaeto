import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { LocalDb } from '@/lib/core/db';
import { ChatUI } from '../(app)/chat/[entityId]/ChatUI';

vi.setConfig({ testTimeout: 20000 });

const mocks = vi.hoisted(() => {
  const stream = {
    startStream: vi.fn(),
    push: vi.fn(),
    flush: vi.fn().mockResolvedValue(undefined),
    stop: vi.fn(),
    isSpeaking: vi.fn(() => false),
    getLastEngine: vi.fn(() => null),
    dispose: vi.fn(),
  };
  return {
    stream,
    player: vi.fn(function () {
      return stream;
    }),
    chatStream: vi.fn(),
    listModels: vi.fn().mockResolvedValue({ models: [], activeModel: null }),
  };
});

let testDb: LocalDb;

vi.mock('@/components/providers/CoreProvider', () => ({
  useCore: () => ({
    client: {
      chatStream: mocks.chatStream,
      listModels: mocks.listModels,
    },
    db: testDb,
    conversationId: 'conv-speech-lifecycle',
    syncVersion: 0,
    online: true,
  }),
}));

vi.mock('@/lib/chat/sounds', () => ({
  playMessageSend: vi.fn(),
  playMessageReceive: vi.fn(),
  playReaction: vi.fn(),
  isSoundEnabled: () => true,
  setSoundEnabled: vi.fn(),
}));

vi.mock('@/modules/voice/lib/streaming-speech', () => ({
  StreamingSpeechPlayer: mocks.player,
  describeTtsEngine: (engine: string) => engine,
}));

function replyWith(text: string) {
  mocks.chatStream.mockImplementationOnce(async function* () {
    yield { type: 'token', data: { text } };
    yield { type: 'done', data: { message_id: 'asst-speech' } };
  });
}

async function sendTurn(text: string) {
  const input = await screen.findByPlaceholderText(/message potaeto/i);
  fireEvent.change(input, { target: { value: text } });
  await waitFor(
    () => expect(screen.getByRole('button', { name: /^send$/i })).not.toBeDisabled(),
    { timeout: 5000 }
  );
  fireEvent.click(screen.getByRole('button', { name: /^send$/i }));
  await waitFor(() => expect(mocks.chatStream).toHaveBeenCalled(), { timeout: 5000 });
}

/** Wait for the assistant turn to finish before typing the next message. */
async function waitForReply(text: string) {
  await waitFor(() => expect(screen.queryAllByText(text).length).toBeGreaterThan(0), {
    timeout: 5000,
  });
}

beforeEach(async () => {
  localStorage.clear();
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
  mocks.chatStream.mockReset();
  mocks.player.mockClear();
  mocks.stream.startStream.mockClear();
  mocks.stream.stop.mockClear();
  mocks.stream.dispose.mockClear();
  mocks.stream.isSpeaking.mockReturnValue(false);
  mocks.listModels.mockResolvedValue({ models: [], activeModel: null });

  testDb = new LocalDb('test-chat-ui-speech');
  await Promise.all([testDb.messages.clear(), testDb.outbox.clear(), testDb.meta.clear()]);
});

afterEach(async () => {
  cleanup();
  if (testDb) {
    await testDb.delete();
  }
});

describe('ChatUI streaming speech lifecycle', () => {
  it('reuses one streaming player across turns and disposes it on unmount', async () => {
    const view = render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    replyWith('First streamed reply.');
    await sendTurn('First question');
    await waitForReply('First streamed reply.');

    await waitFor(() => expect(mocks.stream.startStream).toHaveBeenCalledTimes(1), {
      timeout: 5000,
    });
    expect(mocks.player).toHaveBeenCalledTimes(1);

    replyWith('Second streamed reply.');
    await sendTurn('Second question');
    await waitForReply('Second streamed reply.');

    await waitFor(() => expect(mocks.stream.startStream).toHaveBeenCalledTimes(2), {
      timeout: 5000,
    });
    expect(mocks.player).toHaveBeenCalledTimes(1);

    const firstPlayer = mocks.player.mock.results[0].value;
    view.unmount();
    expect(firstPlayer.dispose).toHaveBeenCalledTimes(1);
  });

  it('stops streaming speech when the orb barge-in button is pressed', async () => {
    mocks.stream.isSpeaking.mockReturnValue(true);

    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    replyWith('A reply that is being spoken.');
    await sendTurn('Speak to me');
    // Wait until the reply is actually streaming: the orb's interrupt button
    // exists before the first token, and clicking it in that window is a no-op.
    await waitForReply('A reply that is being spoken.');
    await waitFor(() => expect(mocks.stream.startStream).toHaveBeenCalled(), {
      timeout: 5000,
    });

    await screen.findByRole(
      'button',
      { name: /interrupt speech and talk/i },
      { timeout: 5000 }
    );

    // Re-query immediately before clicking: a streaming re-render can replace
    // the orb node between `findByRole` and the click, leaving the old node's
    // handler detached. That was the full-suite flake.
    fireEvent.click(
      screen.getByRole('button', { name: /interrupt speech and talk/i })
    );
    await waitFor(() => expect(mocks.stream.stop).toHaveBeenCalled(), { timeout: 10000 });
  });
});

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { LocalDb } from '@/lib/core/db';
import { ChatUI } from '../(app)/chat/[entityId]/ChatUI';

const mocks = vi.hoisted(() => ({
  chatStream: vi.fn(),
  listModels: vi.fn().mockResolvedValue({ models: [], activeModel: null }),
  sendNotification: vi.fn().mockResolvedValue(undefined),
}));

let testDb: LocalDb;

vi.mock('@/components/providers/CoreProvider', () => ({
  useCore: () => ({
    client: {
      chatStream: mocks.chatStream,
      listModels: mocks.listModels,
    },
    db: testDb,
    conversationId: 'conv-test-1',
    syncVersion: 0,
    online: true,
  }),
}));

vi.mock('@/lib/chat/sounds', () => ({
  playMessageSend: vi.fn(),
  playMessageReceive: vi.fn(),
  playReaction: vi.fn(),
  isSoundEnabled: () => false,
  setSoundEnabled: vi.fn(),
}));

vi.mock('@/lib/native/notifications', () => ({
  sendNotification: mocks.sendNotification,
}));

const markerMocks = vi.hoisted(() => ({ memMark: vi.fn() }));

vi.mock('@/lib/perf/mem-markers', () => ({
  memMark: markerMocks.memMark,
}));

beforeEach(async () => {
  localStorage.clear();
  markerMocks.memMark.mockReset();
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
  mocks.chatStream.mockReset();
  mocks.listModels.mockResolvedValue({ models: [], activeModel: null });

  testDb = new LocalDb('test-chat-ui');
  await Promise.all([testDb.messages.clear(), testDb.outbox.clear(), testDb.meta.clear()]);
});

afterEach(async () => {
  cleanup();
  if (testDb) {
    await testDb.delete();
  }
});

describe('ChatUI offline retry deduplication', () => {
  it('preserves clientMessageId on retry and avoids duplicate messages', async () => {
    // 1. First attempt: streaming fails due to offline/network failure
    mocks.chatStream.mockImplementationOnce(async function* () {
      throw new Error('Network error (offline)');
    });

    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    // Wait for initial load to settle
    const input = await screen.findByPlaceholderText(/message potaeto/i);
    fireEvent.change(input, { target: { value: 'Test retry dedup message' } });

    const sendButton = screen.getByRole('button', { name: /^send$/i });
    fireEvent.click(sendButton);

    // Initial stream call fails
    await waitFor(() => expect(mocks.chatStream).toHaveBeenCalledTimes(1));
    const firstCallArgs = mocks.chatStream.mock.calls[0][0];
    expect(firstCallArgs.message).toBe('Test retry dedup message');
    const originalMessageId = firstCallArgs.clientMessageId;
    expect(originalMessageId).toBeTruthy();
    // Voice view is the default, so the server is asked for spoken output.
    expect(firstCallArgs.voiceMode).toBe(true);

    // Awaiting reply banner is shown with retry button
    const banner = await screen.findByRole('status');
    expect(banner).toHaveTextContent(/awaiting reply/i);

    // Verify exactly 1 user message in the UI and in IndexedDB outbox
    await waitFor(() => expect(screen.getAllByText('Test retry dedup message')).toHaveLength(1));
    expect(await testDb.outbox.count()).toBe(1);
    const outboxEntry = await testDb.outbox.toCollection().first();
    expect(outboxEntry?.idempotencyKey).toBe(originalMessageId);

    // 2. Prepare mock for successful retry
    mocks.chatStream.mockImplementationOnce(async function* () {
      yield { type: 'token', data: { text: 'Assistant reply succeeded' } };
      yield { type: 'done', data: { message_id: 'asst-1' } };
    });

    const retryButton = screen.getByRole('button', { name: /retry/i });
    fireEvent.click(retryButton);

    // 3. Verify second stream call reused the EXACT same clientMessageId
    await waitFor(() => expect(mocks.chatStream).toHaveBeenCalledTimes(2));
    const secondCallArgs = mocks.chatStream.mock.calls[1][0];
    expect(secondCallArgs.message).toBe('Test retry dedup message');
    expect(secondCallArgs.clientMessageId).toBe(originalMessageId);

    // 4. Verify reply arrives, banner is dismissed, no duplicate user message
    await waitFor(() => {
      expect(screen.getByText('Assistant reply succeeded')).toBeInTheDocument();
    });
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    expect(screen.getAllByText('Test retry dedup message')).toHaveLength(1);

    // Outbox was cleared because the turn streamed successfully
    expect(await testDb.outbox.count()).toBe(0);
  });

  it('triggers sendNotification when an approval_required event is received', async () => {
    mocks.chatStream.mockImplementationOnce(async function* () {
      yield {
        type: 'approval_required',
        data: {
          approval_id: 'appr-123',
          tool_name: 'arduino_flash',
          arguments: { port: '/dev/ttyUSB0' },
        },
      };
      yield { type: 'token', data: { text: 'Waiting for approval' } };
      yield { type: 'done', data: { message_id: 'asst-2' } };
    });

    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    const input = await screen.findByPlaceholderText(/message potaeto/i);
    fireEvent.change(input, { target: { value: 'Run tool requiring approval' } });

    const sendButton = screen.getByRole('button', { name: /^send$/i });
    fireEvent.click(sendButton);

    await waitFor(() => {
      expect(mocks.sendNotification).toHaveBeenCalledWith({
        title: 'Approval Required',
        body: 'A tool call requires your approval.',
      });
    });
  });

  it('renders clean responsive header toolbar with primary actions and interactive overflow popover', async () => {
    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    // Primary Left actions: Executive Center trigger and Entity badge
    expect(screen.getByTestId('open-executive-drawer-btn')).toBeInTheDocument();
    const entityBadge = screen.getByTestId('entity-badge');
    expect(entityBadge).toBeInTheDocument();
    expect(entityBadge).toHaveTextContent('Potaeto');

    // Primary Center action: Mode Switch Toggle
    expect(screen.getByTestId('chat-mode-toggle')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /3d voice mode/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /classic chat mode/i })).toBeInTheDocument();

    // Primary Right action: HandsFree Toggle
    const handsFreeBtn = screen.getByTestId('hands-free-toggle-btn');
    expect(handsFreeBtn).toBeInTheDocument();
    expect(handsFreeBtn).toHaveTextContent(/🎙️ Auto/i);

    // Overflow / More menu trigger
    const overflowBtn = screen.getByTestId('header-overflow-btn');
    expect(overflowBtn).toBeInTheDocument();
    expect(overflowBtn).toHaveAttribute('aria-expanded', 'false');

    const overflowMenu = screen.getByTestId('header-overflow-menu');
    expect(overflowMenu).toHaveClass('hidden');

    // Click to open overflow popover
    fireEvent.click(overflowBtn);
    expect(overflowBtn).toHaveAttribute('aria-expanded', 'true');
    expect(overflowMenu).not.toHaveClass('hidden');

    // Secondary controls inside overflow menu are accessible
    expect(screen.getByTestId('voice-persona-picker')).toBeInTheDocument();
    expect(screen.getByTestId('open-server-settings-btn')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /memory/i })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /hardware/i })).toBeInTheDocument();

    // Press Escape to dismiss overflow popover
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(overflowBtn).toHaveAttribute('aria-expanded', 'false');
    expect(overflowMenu).toHaveClass('hidden');
  });
});

describe('ChatUI memory markers', () => {
  it('marks the rendered message count in classic mode', async () => {
    localStorage.setItem('potaeto_chat_view_mode', 'classic');

    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    await waitFor(() =>
      expect(markerMocks.memMark).toHaveBeenCalledWith(
        'chat:mounted',
        expect.any(Number),
      ),
    );
  });
});

describe('ChatUI voice-mode signal', () => {
  it('does not ask for spoken output in classic text mode', async () => {
    mocks.chatStream.mockImplementationOnce(async function* () {
      yield { type: 'token', data: { text: 'text reply' } };
      yield { type: 'done', data: { message_id: 'asst-text' } };
    });

    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    // Switch from the default voice view to classic text chat.
    fireEvent.click(screen.getByRole('button', { name: /classic chat mode/i }));

    const input = await screen.findByPlaceholderText(/message potaeto/i);
    fireEvent.change(input, { target: { value: 'Plain text question' } });
    fireEvent.click(screen.getByRole('button', { name: /^send$/i }));

    await waitFor(() => expect(mocks.chatStream).toHaveBeenCalledTimes(1));
    expect(mocks.chatStream.mock.calls[0][0].voiceMode).toBe(false);
  });
});

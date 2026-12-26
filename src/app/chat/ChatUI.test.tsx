import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { LocalDb, type CachedMessage } from '@/lib/core/db';
import { ChatUI } from '../(app)/chat/[entityId]/ChatUI';

const mocks = vi.hoisted(() => {
  const chatStream = vi.fn();
  const listModels = vi.fn().mockResolvedValue({ models: [], activeModel: null });
  const sendNotification = vi.fn().mockResolvedValue(undefined);
  const resolveApproval = vi.fn();
  const getPendingApprovals = vi.fn();
  return {
    chatStream,
    listModels,
    sendNotification,
    resolveApproval,
    getPendingApprovals,
    // One stable client instance, like CoreProvider: a new object per render
    // would re-run every `[client]` effect on each commit.
    client: { chatStream, listModels, resolveApproval, getPendingApprovals },
  };
});

let testDb: LocalDb;

vi.mock('@/components/providers/CoreProvider', () => ({
  useCore: () => ({
    client: mocks.client,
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
  mocks.resolveApproval.mockReset();
  mocks.resolveApproval.mockResolvedValue({ id: 'appr-test', status: 'approved' });
  mocks.getPendingApprovals.mockReset();
  mocks.getPendingApprovals.mockResolvedValue([]);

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
    await waitFor(() => expect(mocks.chatStream).toHaveBeenCalledTimes(1), { timeout: 5000 });
    const firstCallArgs = mocks.chatStream.mock.calls[0][0];
    expect(firstCallArgs.message).toBe('Test retry dedup message');
    const originalMessageId = firstCallArgs.clientMessageId;
    expect(originalMessageId).toBeTruthy();
    // Voice view is the default, so the server is asked for spoken output.
    expect(firstCallArgs.voiceMode).toBe(true);

    // Awaiting reply banner is shown with retry button
    const banner = await screen.findByRole('status', {}, { timeout: 5000 });
    expect(banner).toHaveTextContent(/awaiting reply/i);

    // Verify exactly 1 user message in the UI and in IndexedDB outbox
    await waitFor(() => expect(screen.getAllByText('Test retry dedup message')).toHaveLength(1), { timeout: 5000 });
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
    await waitFor(() => expect(mocks.chatStream).toHaveBeenCalledTimes(2), { timeout: 5000 });
    const secondCallArgs = mocks.chatStream.mock.calls[1][0];
    expect(secondCallArgs.message).toBe('Test retry dedup message');
    expect(secondCallArgs.clientMessageId).toBe(originalMessageId);

    // 4. Verify reply arrives, banner is dismissed, no duplicate user message
    await waitFor(() => {
      expect(screen.getByText('Assistant reply succeeded')).toBeInTheDocument();
    }, { timeout: 5000 });
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    expect(screen.getAllByText('Test retry dedup message')).toHaveLength(1);

    // Outbox was cleared because the turn streamed successfully
    expect(await testDb.outbox.count()).toBe(0);
  }, 20000);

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
    expect(screen.getByRole('link', { name: /papers/i })).toHaveAttribute('href', '/papers');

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

describe('ChatUI approval resume', () => {
  function renderClassicChat() {
    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);
    // Voice mode is the default; the message list only exists in classic mode.
    fireEvent.click(screen.getByRole('button', { name: /classic chat mode/i }));
  }

  async function sendFirstTurn(text: string) {
    const input = await screen.findByPlaceholderText(/message potaeto/i);
    fireEvent.change(input, { target: { value: text } });
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /^send$/i })).not.toBeDisabled(),
    );
    fireEvent.click(screen.getByRole('button', { name: /^send$/i }));
    await waitFor(() => expect(mocks.chatStream).toHaveBeenCalledTimes(1));
    return mocks.chatStream.mock.calls[0][0];
  }

  function modelRows() {
    return document.querySelectorAll(
      '[data-testid="chat-message"][data-role="model"]',
    );
  }

  function assistantBodies() {
    return Array.from(modelRows()).map((row) =>
      row.querySelector('[data-testid="chat-message-body"]'),
    );
  }

  const approvalEvent = (approvalId: string) => ({
    type: 'approval_required',
    data: {
      approval_id: approvalId,
      tool_name: 'run_command',
      arguments: { command: 'pwd' },
    },
  });

  it('resumes the interrupted turn once after Approve without duplicating the user message', async () => {
    const approvalId = 'appr-resume-1';
    mocks.chatStream.mockImplementationOnce(async function* () {
      yield approvalEvent(approvalId);
      yield { type: 'done', data: { message_id: 'asst-pending' } };
    });
    mocks.chatStream.mockImplementationOnce(async function* () {
      yield { type: 'token', data: { text: 'Command output: /srv/app' } };
      yield { type: 'done', data: { message_id: 'asst-resumed' } };
    });

    renderClassicChat();
    const firstCall = await sendFirstTurn('Run pwd');

    fireEvent.click(await screen.findByRole('button', { name: /^approve$/i }));

    await waitFor(() => expect(mocks.chatStream).toHaveBeenCalledTimes(2), { timeout: 5000 });
    expect(mocks.resolveApproval).toHaveBeenCalledWith(approvalId, 'approved');

    const secondCall = mocks.chatStream.mock.calls[1][0];
    expect(secondCall.message).toBe(firstCall.message);
    expect(secondCall.clientMessageId).toBe(firstCall.clientMessageId);

    await waitFor(() =>
      expect(screen.getByText('Command output: /srv/app')).toBeInTheDocument(),
    );
    // The deduped user turn appears once and is never streamed a second time.
    expect(screen.getAllByText('Run pwd')).toHaveLength(1);
    expect(mocks.chatStream).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    await waitFor(
      () => expect(screen.getByPlaceholderText(/message potaeto/i)).not.toBeDisabled(),
      { timeout: 5000 },
    );
  });

  it('keeps the composer disabled and unfocused while an approval is active, then re-enables it after Later', async () => {
    mocks.chatStream.mockImplementationOnce(async function* () {
      yield approvalEvent('appr-focus');
      yield { type: 'done', data: { message_id: 'asst-pending' } };
    });

    renderClassicChat();
    await sendFirstTurn('Run pwd');

    const input = await screen.findByPlaceholderText(/message potaeto/i);
    const dialog = await screen.findByRole('dialog');
    expect(dialog).toBeInTheDocument();

    // The modal mount blur must survive ChatBase's "focus after loading"
    // effect: with inputDisabled the composer cannot reclaim focus and the
    // Android IME stays down.
    await waitFor(() => expect(input).toBeDisabled());
    expect(input).not.toHaveFocus();
    expect(document.activeElement).not.toBe(input);

    fireEvent.click(screen.getByRole('button', { name: /^later$/i }));

    await waitFor(
      () => expect(screen.queryByRole('dialog')).not.toBeInTheDocument(),
      { timeout: 5000 },
    );
    await waitFor(
      () => expect(input).not.toBeDisabled(),
      { timeout: 5000 },
    );
    await waitFor(() => expect(input).toHaveFocus(), { timeout: 5000 });
  });

  it('removes the empty approval placeholder before resuming', async () => {
    mocks.chatStream.mockImplementationOnce(async function* () {
      yield approvalEvent('appr-empty');
      yield { type: 'done', data: { message_id: 'asst-pending' } };
    });
    mocks.chatStream.mockImplementationOnce(async function* () {
      yield { type: 'token', data: { text: 'Resumed answer' } };
      yield { type: 'done', data: { message_id: 'asst-resumed' } };
    });

    renderClassicChat();
    await sendFirstTurn('Run pwd');

    // The interrupted turn left a single, empty assistant bubble behind
    // (rendered with a zero-width space when there is no text).
    await waitFor(() => expect(modelRows()).toHaveLength(1));
    expect(assistantBodies()[0]?.textContent?.replace(/\u200b/g, '')).toBe('');

    fireEvent.click(await screen.findByRole('button', { name: /^approve$/i }));

    await waitFor(() => expect(screen.getByText('Resumed answer')).toBeInTheDocument());
    // Cleanup replaced the placeholder instead of stacking a second bubble.
    expect(modelRows()).toHaveLength(1);
    expect(assistantBodies()[0]).toHaveTextContent('Resumed answer');
    expect(screen.getAllByText('Run pwd')).toHaveLength(1);
  });

  it('keeps a partial reply from the approval turn and appends the resumed reply', async () => {
    mocks.chatStream.mockImplementationOnce(async function* () {
      yield { type: 'token', data: { text: 'Checking the working directory…' } };
      yield approvalEvent('appr-partial');
      yield { type: 'done', data: { message_id: 'asst-pending' } };
    });
    mocks.chatStream.mockImplementationOnce(async function* () {
      yield { type: 'token', data: { text: 'Command output: /srv/app' } };
      yield { type: 'done', data: { message_id: 'asst-resumed' } };
    });

    renderClassicChat();
    await sendFirstTurn('Run pwd');

    await waitFor(() =>
      expect(screen.getByText('Checking the working directory…')).toBeInTheDocument(),
    );
    fireEvent.click(await screen.findByRole('button', { name: /^approve$/i }));

    await waitFor(() =>
      expect(screen.getByText('Command output: /srv/app')).toBeInTheDocument(),
    );
    // Only an empty placeholder is dropped; text already shown stays visible.
    expect(screen.getByText('Checking the working directory…')).toBeInTheDocument();
    expect(modelRows()).toHaveLength(2);
  });

  it('does not resume after Reject and removes the empty placeholder', async () => {
    mocks.chatStream.mockImplementationOnce(async function* () {
      yield approvalEvent('appr-reject');
      yield { type: 'done', data: { message_id: 'asst-pending' } };
    });
    mocks.resolveApproval.mockResolvedValue({ id: 'appr-reject', status: 'rejected' });

    renderClassicChat();
    await sendFirstTurn('Run whoami');

    fireEvent.click(await screen.findByRole('button', { name: /^reject$/i }));

    await waitFor(() =>
      expect(mocks.resolveApproval).toHaveBeenCalledWith('appr-reject', 'rejected'),
    );
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());

    expect(mocks.chatStream).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId('approval-status')).toHaveTextContent(/not run/i);
    await waitFor(
      () => expect(screen.getByPlaceholderText(/message potaeto/i)).not.toBeDisabled(),
      { timeout: 5000 },
    );

    // The rejected turn never produced assistant text, so its placeholder is
    // dropped instead of lingering as a blank bubble.
    await waitFor(() => expect(modelRows()).toHaveLength(0));
    expect(screen.getAllByText('Run whoami')).toHaveLength(1);
  });

  it('does not resume when the approval is dismissed with Later', async () => {
    mocks.chatStream.mockImplementationOnce(async function* () {
      yield approvalEvent('appr-later');
      yield { type: 'done', data: { message_id: 'asst-pending' } };
    });

    renderClassicChat();
    await sendFirstTurn('Run pwd');

    await waitFor(() => expect(modelRows()).toHaveLength(1));
    expect(assistantBodies()[0]?.textContent?.replace(/\u200b/g, '')).toBe('');

    fireEvent.click(await screen.findByRole('button', { name: /^later$/i }));

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    // Later leaves the approval pending in the core; it never resolves or re-streams.
    expect(mocks.resolveApproval).not.toHaveBeenCalled();
    expect(mocks.chatStream).toHaveBeenCalledTimes(1);

    // Dismissing consumes the remembered turn and clears its placeholder, so
    // no blank bubble or duplicate user row is left in the transcript.
    await waitFor(() => expect(modelRows()).toHaveLength(0));
    expect(screen.getAllByText('Run pwd')).toHaveLength(1);
  });

  it('closes with a clear status when the approval has no remembered turn', async () => {
    const nowSec = Date.now() / 1000;
    mocks.getPendingApprovals.mockResolvedValueOnce([
      {
        id: 'appr-orphan',
        action_hash: 'hash-orphan',
        tool_name: 'run_command',
        arguments: { command: 'pwd' },
        status: 'pending',
        expires_at: nowSec + 60,
        created_at: nowSec,
      },
    ]);

    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    fireEvent.click(await screen.findByRole('button', { name: /^approve$/i }));

    await waitFor(() =>
      expect(mocks.resolveApproval).toHaveBeenCalledWith('appr-orphan', 'approved'),
    );
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());

    // No guessed turn: nothing is re-streamed and the user is told why.
    expect(mocks.chatStream).not.toHaveBeenCalled();
    expect(screen.getByTestId('approval-status')).toHaveTextContent(
      /no longer available to resume/i,
    );
  });
});

const MOVEMENT_CARD = {
  type: 'movement_route' as const,
  activityId: 'act_1',
  title: 'Morning loop',
  subtitle: '2026-11-22 · 4.20 km · 52 min',
  href: '/movement/session?id=act_1',
};

function movementToolEvents(
  result: Record<string, unknown>,
  text = 'You walked 4.2 km on Sunday.',
) {
  return async function* () {
    yield {
      type: 'tool_call',
      data: { id: 'call_1', name: 'movement_route', arguments: { activity_id: 'act_1' } },
    };
    yield { type: 'tool_result', data: { id: 'call_1', name: 'movement_route', result } };
    yield { type: 'token', data: { text } };
    yield { type: 'done', data: { message_id: 'asst-card' } };
  };
}

async function sendTurn(text = 'How was my walk?') {
  const input = await screen.findByPlaceholderText(/message potaeto/i);
  fireEvent.change(input, { target: { value: text } });
  await waitFor(() =>
    expect(screen.getByRole('button', { name: /^send$/i })).not.toBeDisabled(),
  );
  fireEvent.click(screen.getByRole('button', { name: /^send$/i }));
  await waitFor(() => expect(mocks.chatStream).toHaveBeenCalledTimes(1));
}

describe('ChatUI movement route cards', () => {
  it('renders a live card from tool_result in the classic transcript', async () => {
    localStorage.setItem('potaeto_chat_view_mode', 'classic');
    mocks.chatStream.mockImplementationOnce(
      movementToolEvents({ ok: true, cards: [MOVEMENT_CARD] }),
    );

    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);
    await sendTurn();

    const link = await screen.findByRole('link', { name: /morning loop/i });
    expect(link).toHaveAttribute('href', '/movement/session?id=act_1');
    expect(link).not.toHaveAttribute('target');
    expect(screen.getByText(MOVEMENT_CARD.subtitle)).toBeInTheDocument();

    // The card sits in the assistant row, not in a detached live region.
    const modelRow = document.querySelector(
      '[data-testid="chat-message"][data-role="model"]',
    );
    expect(modelRow).toContainElement(link);
    expect(
      modelRow?.querySelector('[data-testid="chat-message-cards"]'),
    ).toContainElement(link as HTMLElement);
  });

  it('ignores a failed result and renders no card', async () => {
    localStorage.setItem('potaeto_chat_view_mode', 'classic');
    mocks.chatStream.mockImplementationOnce(
      movementToolEvents({
        ok: false,
        error: 'not_found',
        message: 'activity not found',
        cards: [MOVEMENT_CARD],
      }),
    );

    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);
    await sendTurn();

    await waitFor(() =>
      expect(screen.getByText('You walked 4.2 km on Sunday.')).toBeInTheDocument(),
    );
    expect(screen.queryByRole('link', { name: /morning loop/i })).not.toBeInTheDocument();
    expect(screen.queryByTestId('chat-message-cards')).not.toBeInTheDocument();
  });

  it('accepts at most three cards per turn', async () => {
    localStorage.setItem('potaeto_chat_view_mode', 'classic');
    const cards = Array.from({ length: 5 }, (_, i) => ({
      ...MOVEMENT_CARD,
      activityId: `act_${i}`,
      title: `Walk ${i}`,
      href: `/movement/session?id=act_${i}`,
    }));
    mocks.chatStream.mockImplementationOnce(movementToolEvents({ ok: true, cards }));

    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);
    await sendTurn();

    await screen.findByRole('link', { name: /walk 0/i });
    expect(screen.getAllByRole('link', { name: /walk \d/i })).toHaveLength(3);
    expect(screen.queryByRole('link', { name: /walk 3/i })).not.toBeInTheDocument();
  });

  it('renders the compact card under LiveCaptions in voice mode', async () => {
    localStorage.removeItem('potaeto_chat_view_mode');
    mocks.chatStream.mockImplementationOnce(
      movementToolEvents({ ok: true, cards: [MOVEMENT_CARD] }),
    );

    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    // Voice view is the default: there is no transcript.
    await sendTurn();
    expect(screen.queryByTestId('chat-message')).not.toBeInTheDocument();

    const captions = await screen.findByRole('region', { name: /live speech captions/i });
    const link = await screen.findByRole('link', { name: /morning loop/i });
    expect(link).toHaveAttribute('href', '/movement/session?id=act_1');
    expect(link).not.toHaveAttribute('target');

    // The card renders in the captions wrapper, directly under LiveCaptions.
    const cardContainer = screen.getByTestId('voice-route-cards');
    expect(captions.parentElement).toContainElement(cardContainer);
  });

  it('links to Movement from System Navigation', () => {
    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    const link = screen.getByRole('link', { name: /movement/i });
    expect(link).toHaveAttribute('href', '/movement');
  });

  it('only attaches cards for movement tool names', async () => {
    localStorage.setItem('potaeto_chat_view_mode', 'classic');
    mocks.chatStream.mockImplementationOnce(async function* () {
      yield {
        type: 'tool_call',
        data: { id: 'call_1', name: 'shell_exec', arguments: { command: 'pwd' } },
      };
      yield {
        type: 'tool_result',
        data: {
          id: 'call_1',
          name: 'shell_exec',
          result: { ok: true, cards: [MOVEMENT_CARD] },
        },
      };
      yield { type: 'token', data: { text: 'Command finished.' } };
      yield { type: 'done', data: { message_id: 'asst-shell' } };
    });

    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);
    await sendTurn();

    await waitFor(() => expect(screen.getByText('Command finished.')).toBeInTheDocument());
    expect(screen.queryByRole('link', { name: /morning loop/i })).not.toBeInTheDocument();
    expect(screen.queryByTestId('chat-message-cards')).not.toBeInTheDocument();
  });

  it('rejects protocol-relative card hrefs', async () => {
    localStorage.setItem('potaeto_chat_view_mode', 'classic');
    mocks.chatStream.mockImplementationOnce(
      movementToolEvents({
        ok: true,
        cards: [{ ...MOVEMENT_CARD, href: '//evil.example/movement' }],
      }),
    );

    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);
    await sendTurn();

    await waitFor(() =>
      expect(screen.getByText('You walked 4.2 km on Sunday.')).toBeInTheDocument(),
    );
    expect(screen.queryByRole('link', { name: /morning loop/i })).not.toBeInTheDocument();
    expect(screen.queryByTestId('chat-message-cards')).not.toBeInTheDocument();
  });

  it.each([
    ['a backslash after the slash', '/\\evil.example/x'],
    ['an absolute http URL', 'http://evil.example/x'],
    ['an empty href', ''],
    ['a whitespace href', '   '],
  ])('rejects %s in live tool results', async (_label, href) => {
    localStorage.setItem('potaeto_chat_view_mode', 'classic');
    mocks.chatStream.mockImplementationOnce(
      movementToolEvents({
        ok: true,
        cards: [{ ...MOVEMENT_CARD, href }],
      }),
    );

    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);
    await sendTurn();

    await waitFor(() =>
      expect(screen.getByText('You walked 4.2 km on Sunday.')).toBeInTheDocument(),
    );
    expect(screen.queryByRole('link', { name: /morning loop/i })).not.toBeInTheDocument();
    expect(screen.queryByTestId('chat-message-cards')).not.toBeInTheDocument();
  });

  it('does not fall back to the previous turn card after a failed send', async () => {
    localStorage.removeItem('potaeto_chat_view_mode');
    mocks.chatStream.mockImplementationOnce(
      movementToolEvents({ ok: true, cards: [MOVEMENT_CARD] }),
    );

    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);
    await sendTurn();
    await screen.findByRole('link', { name: /morning loop/i });

    mocks.chatStream.mockImplementationOnce(async function* () {
      throw new Error('Network error (offline)');
    });

    const input = screen.getByPlaceholderText(/message potaeto/i);
    fireEvent.change(input, { target: { value: 'How about now?' } });
    // Let the first turn finish streaming before starting the second one.
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /^send$/i })).not.toBeDisabled(),
    );
    fireEvent.click(screen.getByRole('button', { name: /^send$/i }));

    await waitFor(() => expect(mocks.chatStream).toHaveBeenCalledTimes(2));
    // The new turn starts by hiding the previous assistant row's cards.
    await waitFor(() =>
      expect(screen.queryByRole('link', { name: /morning loop/i })).not.toBeInTheDocument(),
    );

    // The failed turn leaves no assistant row, so the old card must not return.
    await screen.findByRole('status');
    expect(screen.queryByRole('link', { name: /morning loop/i })).not.toBeInTheDocument();
    expect(screen.queryByTestId('voice-route-cards')).not.toBeInTheDocument();
  });
});

describe('ChatUI card durability', () => {
  async function seedAssistantMessage(content: string, meta?: unknown) {
    await testDb.messages.put({
      id: 'm-cached-assistant',
      conversationId: 'conv-test-1',
      role: 'assistant',
      content,
      createdAt: '2026-11-22T09:00:00.000Z',
      ...(meta === undefined ? {} : { meta: meta as CachedMessage['meta'] }),
    });
  }

  it('renders a cached route card after a reload', async () => {
    localStorage.setItem('potaeto_chat_view_mode', 'classic');
    await seedAssistantMessage('You walked 4.2 km on Sunday.', {
      cards: [MOVEMENT_CARD],
    });

    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    const link = await screen.findByRole('link', { name: /morning loop/i });
    expect(link).toHaveAttribute('href', '/movement/session?id=act_1');
    expect(link).not.toHaveAttribute('target');
    expect(screen.getByText('You walked 4.2 km on Sunday.')).toBeInTheDocument();
    expect(screen.getByTestId('chat-message-cards')).toContainElement(link);
  });

  it('loads cached messages that predate meta', async () => {
    localStorage.setItem('potaeto_chat_view_mode', 'classic');
    await seedAssistantMessage('Old reply without cards.');

    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    expect(await screen.findByText('Old reply without cards.')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /morning loop/i })).not.toBeInTheDocument();
    expect(screen.queryByTestId('chat-message-cards')).not.toBeInTheDocument();
  });

  it('rejects protocol-relative links stored in cached meta', async () => {
    localStorage.setItem('potaeto_chat_view_mode', 'classic');
    await seedAssistantMessage('Cached reply with a bad link.', {
      cards: [{ ...MOVEMENT_CARD, href: '//evil.example/movement' }],
    });

    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    expect(await screen.findByText('Cached reply with a bad link.')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /morning loop/i })).not.toBeInTheDocument();
    expect(screen.queryByTestId('chat-message-cards')).not.toBeInTheDocument();
  });

  it('rejects backslash links stored in cached meta', async () => {
    localStorage.setItem('potaeto_chat_view_mode', 'classic');
    await seedAssistantMessage('Cached reply with a backslash link.', {
      cards: [{ ...MOVEMENT_CARD, href: '/\\evil.example/x' }],
    });

    render(<ChatUI entityId="e_potaeto" entityName="Potaeto" />);

    expect(await screen.findByText('Cached reply with a backslash link.')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /morning loop/i })).not.toBeInTheDocument();
    expect(screen.queryByTestId('chat-message-cards')).not.toBeInTheDocument();
  });
});

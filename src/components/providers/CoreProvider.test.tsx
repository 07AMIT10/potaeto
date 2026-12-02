import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { LocalDb } from '@/lib/core/db';
import { CoreProvider, coreBaseUrl, useCore } from './CoreProvider';

// The provider constructs its own CoreClient; stub the HTTP client so boot can
// succeed (online) or fail (offline) without touching the network.
const mocks = vi.hoisted(() => ({
  getPrimaryAgent: vi.fn(),
  getConversation: vi.fn(),
  push: vi.fn(),
  sync: vi.fn(),
  clientOptions: [] as Array<{ baseUrl: string }>,
}));

vi.mock('@/lib/core/client', () => ({
  CoreError: class CoreError extends Error {
    constructor(
      message: string,
      readonly status: number,
    ) {
      super(message);
      this.name = 'CoreError';
    }
  },
  CoreClient: class {
    baseUrl: string;
    constructor(options: { baseUrl: string }) {
      this.baseUrl = options.baseUrl;
      mocks.clientOptions.push(options);
    }

    setBaseUrl(url: string) {
      this.baseUrl = url;
    }

    getBaseUrl() {
      return this.baseUrl;
    }

    getPrimaryAgent = mocks.getPrimaryAgent;
    getConversation = mocks.getConversation;
    push = mocks.push;
    sync = mocks.sync;
  },
}));

const AGENT = { id: 'e_potaeto', name: 'Potaeto', slug: 'potaeto', avatar: null };

function Probe() {
  const { agent, conversationId, booted, serverUrl, setServerUrl } = useCore();
  return (
    <div>
      <span data-testid="booted">{booted ? 'yes' : 'no'}</span>
      <span data-testid="agent">{agent?.id ?? 'none'}</span>
      <span data-testid="conversation">{conversationId ?? 'none'}</span>
      <span data-testid="server-url">{serverUrl}</span>
      <button
        data-testid="change-url"
        onClick={() => setServerUrl('https://custom.example.com:8080')}
      >
        Change URL
      </button>
      <button
        data-testid="change-url-test"
        onClick={() => setServerUrl('https://test.example.com/')}
      >
        Change to test URL
      </button>
      <button
        data-testid="change-url-prod"
        onClick={() => setServerUrl('https://prod.example.com')}
      >
        Change to prod URL
      </button>
    </div>
  );
}

beforeEach(async () => {
  localStorage.clear();
  mocks.getPrimaryAgent.mockReset();
  mocks.getConversation.mockReset();
  mocks.push.mockReset();
  mocks.sync.mockReset();
  mocks.clientOptions.length = 0;

  const db = new LocalDb('potaeto');
  await Promise.all([db.meta.clear(), db.messages.clear(), db.outbox.clear()]);
  db.close();
});

afterEach(() => {
  cleanup();
});

describe('CoreProvider', () => {
  it('defaults to a relative core URL for same-origin production builds', async () => {
    // An unset/empty NEXT_PUBLIC_CORE_URL must produce relative `/v1/*`
    // requests; a baked-in `http://localhost:8000` breaks the remote PWA.
    expect(coreBaseUrl(undefined)).toBe('');
    expect(coreBaseUrl('')).toBe('');
    expect(coreBaseUrl('http://localhost:8000')).toBe('http://localhost:8000');

    mocks.getPrimaryAgent.mockRejectedValue(new TypeError('Failed to fetch'));
    mocks.getConversation.mockRejectedValue(new TypeError('Failed to fetch'));

    render(
      <CoreProvider>
        <Probe />
      </CoreProvider>,
    );

    await waitFor(() => expect(screen.getByTestId('booted')).toHaveTextContent('yes'));
    expect(mocks.clientOptions[0]).toEqual({ baseUrl: coreBaseUrl() });
  });

  it('persists the agent and conversation after a successful boot', async () => {
    mocks.getPrimaryAgent.mockResolvedValue(AGENT);
    mocks.getConversation.mockResolvedValue({ id: 'c1', entityId: 'e_potaeto' });
    mocks.push.mockResolvedValue([]);
    mocks.sync.mockResolvedValue({ changes: [], nextSeq: 0, hasMore: false });

    render(
      <CoreProvider>
        <Probe />
      </CoreProvider>,
    );

    await waitFor(() => expect(screen.getByTestId('booted')).toHaveTextContent('yes'));
    expect(screen.getByTestId('conversation')).toHaveTextContent('c1');

    const cached = new LocalDb('potaeto');
    await expect(cached.getAgent()).resolves.toEqual(AGENT);
    await expect(cached.getConversationId()).resolves.toBe('c1');
    cached.close();
  });

  it('boots the UI before the sync flush/pull round trips finish', async () => {
    let releasePush: (value: unknown) => void = () => {};
    const pushGate = new Promise<unknown>((resolve) => {
      releasePush = resolve;
    });
    mocks.getPrimaryAgent.mockResolvedValue(AGENT);
    mocks.getConversation.mockResolvedValue({ id: 'c1', entityId: 'e_potaeto' });
    mocks.push.mockReturnValue(pushGate);
    mocks.sync.mockResolvedValue({ changes: [], nextSeq: 0, hasMore: false });

    render(
      <CoreProvider>
        <Probe />
      </CoreProvider>,
    );

    // The agent + conversation are already persisted, so the shell must render
    // without waiting for two more WAN round trips (flush + pull).
    await waitFor(() => expect(screen.getByTestId('booted')).toHaveTextContent('yes'));
    expect(screen.getByTestId('conversation')).toHaveTextContent('c1');

    releasePush([]);
    await waitFor(() => expect(mocks.sync).toHaveBeenCalled());
  });

  it('hydrates the cached agent and conversation when boot fails offline', async () => {
    const seed = new LocalDb('potaeto');
    await seed.saveAgent(AGENT);
    await seed.saveConversationId('c_cached');
    await seed.messages.put({
      id: 'm1',
      conversationId: 'c_cached',
      role: 'user',
      content: 'cached turn',
      createdAt: '2026-01-01T00:00:00Z',
    });
    seed.close();

    mocks.getPrimaryAgent.mockRejectedValue(new TypeError('Failed to fetch'));
    mocks.getConversation.mockRejectedValue(new TypeError('Failed to fetch'));

    render(
      <CoreProvider>
        <Probe />
      </CoreProvider>,
    );

    // Offline: boot fails, but the cached agent/conversation still render so
    // the chat history (and the outbox for queued sends) stays usable.
    await waitFor(() => expect(screen.getByTestId('agent')).toHaveTextContent('e_potaeto'));
    expect(screen.getByTestId('conversation')).toHaveTextContent('c_cached');
    expect(screen.getByTestId('booted')).toHaveTextContent('yes');

    const cached = new LocalDb('potaeto');
    await expect(cached.messages.get('m1')).resolves.toMatchObject({
      conversationId: 'c_cached',
      content: 'cached turn',
    });
    cached.close();
  });

  it('does not resurrect a stale cache when the device is unpaired', async () => {
    const seed = new LocalDb('potaeto');
    await seed.saveAgent(AGENT);
    await seed.saveConversationId('c_cached');
    seed.close();

    const { CoreError } = await import('@/lib/core/client');
    mocks.getPrimaryAgent.mockRejectedValue(new CoreError('unauthorized', 401));
    mocks.getConversation.mockRejectedValue(new CoreError('unauthorized', 401));

    render(
      <CoreProvider>
        <Probe />
      </CoreProvider>,
    );

    await waitFor(() => expect(screen.getByTestId('booted')).toHaveTextContent('yes'));
    expect(screen.getByTestId('agent')).toHaveTextContent('none');
    expect(screen.getByTestId('conversation')).toHaveTextContent('none');
  });

  it('updates serverUrl, persists to localStorage, and updates client baseUrl on setServerUrl', async () => {
    mocks.getPrimaryAgent.mockResolvedValue(AGENT);
    mocks.getConversation.mockResolvedValue({ id: 'c1', entityId: 'e_potaeto' });
    mocks.push.mockResolvedValue([]);
    mocks.sync.mockResolvedValue({ changes: [], nextSeq: 0, hasMore: false });

    render(
      <CoreProvider>
        <Probe />
      </CoreProvider>,
    );

    await waitFor(() => expect(screen.getByTestId('booted')).toHaveTextContent('yes'));
    expect(screen.getByTestId('server-url')).toHaveTextContent('');

    screen.getByTestId('change-url').click();

    await waitFor(() => {
      expect(screen.getByTestId('server-url')).toHaveTextContent('https://custom.example.com:8080');
    });
    expect(localStorage.getItem('potaeto_core_url')).toBe('https://custom.example.com:8080');
  });

  it('saves the current token per server and restores it when switching back', async () => {
    localStorage.setItem('potaeto_core_url', 'https://prod.example.com');
    localStorage.setItem('potaeto_device_token', 'prod-token');
    localStorage.setItem(
      'potaeto_device_tokens',
      JSON.stringify({ 'https://test.example.com': 'test-token' }),
    );

    mocks.getPrimaryAgent.mockResolvedValue(AGENT);
    mocks.getConversation.mockResolvedValue({ id: 'c1', entityId: 'e_potaeto' });
    mocks.push.mockResolvedValue([]);
    mocks.sync.mockResolvedValue({ changes: [], nextSeq: 0, hasMore: false });

    render(
      <CoreProvider>
        <Probe />
      </CoreProvider>,
    );

    await waitFor(() => expect(screen.getByTestId('booted')).toHaveTextContent('yes'));
    expect(screen.getByTestId('server-url')).toHaveTextContent('https://prod.example.com');

    // Switch to the test server: the prod token is saved under prod and the
    // test token becomes the global one sent by CoreClient.
    screen.getByTestId('change-url-test').click();
    await waitFor(() =>
      expect(screen.getByTestId('server-url')).toHaveTextContent('https://test.example.com'),
    );
    expect(localStorage.getItem('potaeto_device_token')).toBe('test-token');
    expect(JSON.parse(localStorage.getItem('potaeto_device_tokens') ?? '{}')).toEqual({
      'https://prod.example.com': 'prod-token',
      'https://test.example.com': 'test-token',
    });

    // Switching back must restore the prod token instead of carrying the test
    // token to production.
    screen.getByTestId('change-url-prod').click();
    await waitFor(() =>
      expect(screen.getByTestId('server-url')).toHaveTextContent('https://prod.example.com'),
    );
    expect(localStorage.getItem('potaeto_device_token')).toBe('prod-token');

    screen.getByTestId('change-url-test').click();
    await waitFor(() =>
      expect(screen.getByTestId('server-url')).toHaveTextContent('https://test.example.com'),
    );
    expect(localStorage.getItem('potaeto_device_token')).toBe('test-token');
  });

  it('clears the global token when the target server has no stored token', async () => {
    localStorage.setItem('potaeto_core_url', 'https://prod.example.com');
    localStorage.setItem('potaeto_device_token', 'prod-token');

    mocks.getPrimaryAgent.mockResolvedValue(AGENT);
    mocks.getConversation.mockResolvedValue({ id: 'c1', entityId: 'e_potaeto' });
    mocks.push.mockResolvedValue([]);
    mocks.sync.mockResolvedValue({ changes: [], nextSeq: 0, hasMore: false });

    render(
      <CoreProvider>
        <Probe />
      </CoreProvider>,
    );

    await waitFor(() => expect(screen.getByTestId('booted')).toHaveTextContent('yes'));
    screen.getByTestId('change-url-test').click();

    await waitFor(() =>
      expect(screen.getByTestId('server-url')).toHaveTextContent('https://test.example.com'),
    );

    // The unpaired test server must not receive the prod bearer token.
    expect(localStorage.getItem('potaeto_device_token')).toBeNull();
    expect(JSON.parse(localStorage.getItem('potaeto_device_tokens') ?? '{}')).toEqual({
      'https://prod.example.com': 'prod-token',
    });
  });
});

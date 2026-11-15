import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react';
import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';
import { ServerConnectionModal, ServerConnectionButton } from './ServerConnectionModal';

const mocks = vi.hoisted(() => ({
  serverUrl: 'https://potaeto.example.com',
  setServerUrl: vi.fn(),
  boot: vi.fn(),
  online: true,
}));

vi.mock('@/components/providers/CoreProvider', () => ({
  DEFAULT_REMOTE_CORE_URL: 'https://potaeto.example.com',
  coreBaseUrl: () => mocks.serverUrl,
  useCore: () => ({
    serverUrl: mocks.serverUrl,
    setServerUrl: mocks.setServerUrl,
    boot: mocks.boot,
    online: mocks.online,
  }),
}));

describe('ServerConnectionModal', () => {
  const originalFetch = global.fetch;

  beforeEach(() => {
    vi.clearAllMocks();
    global.fetch = vi.fn();
  });

  afterEach(() => {
    cleanup();
    global.fetch = originalFetch;
  });

  it('renders modal, automatically tests current connection, and displays latency', async () => {
    (global.fetch as unknown as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      ok: true,
      json: () => Promise.resolve({ status: 'ok', version: '0.1.0', db: 'ok', uptime_sec: 120 }),
    });

    render(<ServerConnectionModal isOpen={true} onClose={vi.fn()} />);

    expect(screen.getByRole('heading', { name: /Server Connection Settings/i })).toBeInTheDocument();
    expect(screen.getByTestId('core-url-input')).toHaveValue('https://potaeto.example.com');

    await waitFor(() => {
      expect(screen.getByTestId('connection-status-banner')).toHaveTextContent(/Connected & Reachable/i);
    });
    expect(screen.getByTestId('test-latency')).toBeInTheDocument();
  });

  it('handles connection error and displays failure message', async () => {
    (global.fetch as unknown as ReturnType<typeof vi.fn>).mockRejectedValueOnce(
      new Error('Failed to fetch (NetworkError)')
    );

    render(<ServerConnectionModal isOpen={true} onClose={vi.fn()} />);

    await waitFor(() => {
      expect(screen.getByTestId('connection-status-banner')).toHaveTextContent(/Connection Failed/i);
      expect(screen.getByText(/Failed to fetch/i)).toBeInTheDocument();
    });
  });

  it('updates input and runs test on clicking preset', async () => {
    (global.fetch as unknown as ReturnType<typeof vi.fn>).mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({ status: 'ok', version: '0.1.0', db: 'ok' }),
    });

    render(<ServerConnectionModal isOpen={true} onClose={vi.fn()} />);

    const localhostPreset = screen.getByTestId('preset-localhost-btn');
    fireEvent.click(localhostPreset);

    expect(screen.getByTestId('core-url-input')).toHaveValue('http://127.0.0.1:8010');
    expect(global.fetch).toHaveBeenCalledWith('http://127.0.0.1:8010/v1/health', expect.any(Object));
  });

  it('calls setServerUrl and boot on Save & Reconnect', async () => {
    (global.fetch as unknown as ReturnType<typeof vi.fn>).mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({ status: 'ok' }),
    });
    mocks.setServerUrl.mockResolvedValueOnce(undefined);
    mocks.boot.mockResolvedValueOnce(undefined);
    const onClose = vi.fn();

    render(<ServerConnectionModal isOpen={true} onClose={onClose} />);

    const input = screen.getByTestId('core-url-input');
    fireEvent.change(input, { target: { value: 'https://new-core.example.com' } });

    const saveBtn = screen.getByTestId('save-reconnect-btn');
    fireEvent.click(saveBtn);

    await waitFor(() => {
      expect(mocks.setServerUrl).toHaveBeenCalledWith('https://new-core.example.com');
      expect(mocks.boot).toHaveBeenCalled();
      expect(onClose).toHaveBeenCalled();
    });
  });

  it('renders ServerConnectionButton and opens modal on click', () => {
    const onOpen = vi.fn();
    render(<ServerConnectionButton onOpenSettings={onOpen} />);

    const btn = screen.getByTestId('open-server-settings-btn');
    expect(btn).toBeInTheDocument();
    fireEvent.click(btn);
    expect(onOpen).toHaveBeenCalled();
  });
});

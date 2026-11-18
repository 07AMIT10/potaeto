import { render, screen, cleanup, waitFor, fireEvent, within, act } from '@testing-library/react';
import { describe, it, expect, vi, afterEach } from 'vitest';
import { ModelPicker } from './ModelPicker';
import { useCore } from '@/components/providers/CoreProvider';

vi.mock('@/components/providers/CoreProvider', () => ({
  useCore: vi.fn(),
}));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function catalog(overrides: Record<string, unknown> = {}) {
  return {
    models: [],
    activeModel: null,
    activeProvider: null,
    fetchedAt: '2026-11-18T00:00:00Z',
    stale: false,
    ...overrides,
  };
}

function mockClient(catalogValue: ReturnType<typeof catalog>) {
  return {
    listModels: vi.fn().mockResolvedValue(catalogValue),
    setActiveModel: vi.fn().mockResolvedValue(undefined),
    getModelUsage: vi.fn().mockResolvedValue(null),
  };
}

function renderPicker(client: ReturnType<typeof mockClient>) {
  vi.mocked(useCore).mockReturnValue({ online: true, client } as any);
  return render(<ModelPicker />);
}

describe('ModelPicker component', () => {
  const mockCatalog = catalog({
    models: [
      {
        provider: 'provider_1',
        id: 'model_a',
        name: 'Model A',
        contextLength: 128000,
        maxOutputTokens: 4096,
        supportsTools: true,
        protocol: 'openai',
        pricing: null,
        retention: null,
      },
    ],
    activeModel: 'model_a',
    activeProvider: 'provider_1',
  });

  it('renders nothing when offline', async () => {
    vi.mocked(useCore).mockReturnValue({
      online: false,
      client: mockClient(mockCatalog),
    } as any);

    const { container } = render(<ModelPicker />);
    expect(container).toBeEmptyDOMElement();
  });

  it('renders the trigger and compact usage badge when usage data is available', async () => {
    const client = mockClient(mockCatalog);
    client.getModelUsage.mockResolvedValue({
      total_tokens_in: 12500,
      total_tokens_out: 4200,
      total_cost: 0.05,
      call_count: 14,
      by_provider: {},
      by_model: {},
    });

    renderPicker(client);

    await waitFor(() => {
      expect(screen.getByTestId('model-picker-trigger')).toBeInTheDocument();
    });

    const badge = await screen.findByTestId('model-usage-badge');
    expect(badge).toBeInTheDocument();
    // 12500 + 4200 = 16700 -> 16.7k tok
    expect(badge).toHaveTextContent('16.7k tok');
    expect(badge).toHaveTextContent('$0.05');
  });

  it('shows the active provider and model on the trigger', async () => {
    renderPicker(mockClient(mockCatalog));

    const trigger = await screen.findByTestId('model-picker-trigger');
    expect(trigger).toHaveAttribute('aria-haspopup', 'dialog');
    expect(within(trigger).getByTestId('model-picker-trigger-name')).toHaveTextContent(
      'Model A'
    );
    expect(within(trigger).getByTestId('model-picker-trigger-provider')).toHaveTextContent(
      'provider_1'
    );
    expect(trigger).toHaveAttribute('title', 'provider_1 · Model A');
  });

  it('keeps the model name readable at phone width instead of clipping it to the provider', async () => {
    const originalWidth = window.innerWidth;
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 360 });

    try {
      const longCatalog = catalog({
        models: [
          {
            provider: 'opencode_go',
            id: 'deepseek-v4.1-flash',
            name: 'DeepSeek V4.1 Flash 1017',
            contextLength: 200000,
            maxOutputTokens: 8192,
            supportsTools: true,
            protocol: 'openai',
            pricing: null,
            retention: null,
          },
        ],
        activeModel: 'deepseek-v4.1-flash',
        activeProvider: 'opencode_go',
      });

      renderPicker(mockClient(longCatalog));

      const trigger = await screen.findByTestId('model-picker-trigger');
      const name = within(trigger).getByTestId('model-picker-trigger-name');
      const provider = within(trigger).getByTestId('model-picker-trigger-provider');

      // The complete name is in the DOM (CSS truncates, never pre-truncates
      // the provider into an unreadable `opencode_go …` label).
      expect(name).toHaveTextContent('DeepSeek V4.1 Flash 1017');
      expect(name).toHaveClass('truncate');
      expect(provider).toHaveTextContent('opencode_go');
      expect(provider).toHaveClass('truncate');
      expect(trigger).toHaveAttribute('title', 'opencode_go · DeepSeek V4.1 Flash 1017');

      // Two-line mobile trigger stays bounded and cannot push the other
      // header controls around.
      expect(trigger).toHaveClass('max-w-[10.5rem]');
      expect(trigger).toHaveClass('min-w-0');
    } finally {
      Object.defineProperty(window, 'innerWidth', {
        configurable: true,
        value: originalWidth,
      });
    }
  });

  it('shows an empty catalog as a panel state instead of hiding the control', async () => {
    renderPicker(mockClient(catalog()));

    fireEvent.click(await screen.findByTestId('model-picker-trigger'));
    expect(await screen.findByTestId('model-picker-empty')).toBeInTheDocument();
  });

  it('searches models and shows latest first', async () => {
    const client = mockClient(
      catalog({
        models: [
          {
            provider: 'a',
            id: 'old',
            name: 'Old Model',
            contextLength: null,
            maxOutputTokens: null,
            supportsTools: false,
            protocol: 'openai',
            pricing: null,
            retention: null,
            releasedAt: '2025-01-01',
          },
          {
            provider: 'b',
            id: 'new',
            name: 'New Model',
            contextLength: null,
            maxOutputTokens: null,
            supportsTools: true,
            protocol: 'openai',
            pricing: null,
            retention: null,
            releasedAt: '2026-10-01',
            featured: true,
          },
        ],
        activeModel: 'new',
        activeProvider: 'b',
      })
    );

    renderPicker(client);
    fireEvent.click(await screen.findByTestId('model-picker-trigger'));

    expect(screen.getByTestId('model-search')).toHaveAttribute(
      'placeholder',
      'Search models…'
    );
    const latest = screen.getByTestId('model-section-latest');
    const latestRows = within(latest).getAllByTestId('model-row');
    expect(latestRows[0]).toHaveTextContent('New Model');
    expect(screen.getAllByText('New Model')[0]).toBeInTheDocument();

    fireEvent.change(screen.getByTestId('model-search'), { target: { value: 'old' } });
    const dialog = screen.getByRole('dialog', { name: 'Choose a model' });
    expect(within(dialog).queryByText('New Model')).not.toBeInTheDocument();
    expect(screen.getAllByText('Old Model')[0]).toBeInTheDocument();
  });

  it('groups all models by provider and marks the active selection', async () => {
    renderPicker(mockClient(mockCatalog));
    fireEvent.click(await screen.findByTestId('model-picker-trigger'));

    expect(screen.getByTestId('model-section-all')).toBeInTheDocument();
    expect(within(screen.getByTestId('model-section-all')).getByText('provider_1')).toBeInTheDocument();
    const rows = screen.getAllByTestId('model-row');
    expect(rows.some((row) => row.getAttribute('aria-current') === 'true')).toBe(true);
  });

  it('persists the choice and closes the panel', async () => {
    const client = mockClient(mockCatalog);
    renderPicker(client);
    fireEvent.click(await screen.findByTestId('model-picker-trigger'));

    const row = screen.getAllByTestId('model-row')[0];
    fireEvent.click(row);

    await waitFor(() => {
      expect(client.setActiveModel).toHaveBeenCalledWith('model_a', 'provider_1');
    });
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    });
  });

  it('shows a save error and keeps the previous selection', async () => {
    const client = mockClient(mockCatalog);
    client.setActiveModel.mockRejectedValue(new Error('offline'));
    renderPicker(client);
    fireEvent.click(await screen.findByTestId('model-picker-trigger'));

    fireEvent.click(screen.getAllByTestId('model-row')[0]);

    expect(await screen.findByTestId('model-save-error')).toBeInTheDocument();
    const trigger = screen.getByTestId('model-picker-trigger');
    expect(within(trigger).getByTestId('model-picker-trigger-name')).toHaveTextContent(
      'Model A'
    );
    expect(within(trigger).getByTestId('model-picker-trigger-provider')).toHaveTextContent(
      'provider_1'
    );
  });

  it('shows a refresh error without clearing the list', async () => {
    const client = mockClient(mockCatalog);
    client.listModels
      .mockResolvedValueOnce(mockCatalog)
      .mockRejectedValueOnce(new Error('offline'));

    renderPicker(client);
    fireEvent.click(await screen.findByTestId('model-picker-trigger'));
    fireEvent.click(screen.getByTestId('model-refresh'));

    expect(await screen.findByText(/could not refresh/i)).toBeInTheDocument();
    expect(screen.getAllByText('Model A')[0]).toBeInTheDocument();
  });

  it('shows a loading state while the first fetch is in flight', async () => {
    let resolveCatalog: (value: ReturnType<typeof catalog>) => void = () => {};
    const pending = new Promise<ReturnType<typeof catalog>>((resolve) => {
      resolveCatalog = resolve;
    });
    const client = mockClient(mockCatalog);
    client.listModels.mockReturnValueOnce(pending);

    renderPicker(client);
    fireEvent.click(await screen.findByTestId('model-picker-trigger'));

    expect(screen.getByTestId('model-picker-loading')).toBeInTheDocument();

    await act(async () => {
      resolveCatalog(mockCatalog);
    });
    await waitFor(() => {
      expect(screen.queryByTestId('model-picker-loading')).not.toBeInTheDocument();
    });
    expect(screen.getByTestId('model-section-all')).toBeInTheDocument();
  });

  it('shows an error state when the initial fetch fails', async () => {
    const client = mockClient(mockCatalog);
    client.listModels.mockRejectedValueOnce(new Error('offline'));

    renderPicker(client);
    fireEvent.click(await screen.findByTestId('model-picker-trigger'));

    expect(await screen.findByTestId('model-picker-error')).toBeInTheDocument();
    expect(screen.queryByTestId('model-picker-empty')).not.toBeInTheDocument();
    // The control stays available so the user can retry.
    expect(screen.getByTestId('model-refresh')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('model-refresh'));
    await waitFor(() => {
      expect(screen.queryByTestId('model-picker-error')).not.toBeInTheDocument();
    });
    expect(screen.getByTestId('model-section-all')).toBeInTheDocument();
  });

  it('tags a refresh failure with its own error state', async () => {
    const client = mockClient(mockCatalog);
    client.listModels
      .mockResolvedValueOnce(mockCatalog)
      .mockRejectedValueOnce(new Error('offline'));

    renderPicker(client);
    fireEvent.click(await screen.findByTestId('model-picker-trigger'));
    fireEvent.click(screen.getByTestId('model-refresh'));

    const error = await screen.findByTestId('model-refresh-error');
    expect(error).toHaveTextContent(/could not refresh/i);
    expect(screen.getAllByText('Model A')[0]).toBeInTheDocument();
  });

  it('shows cached state and last-updated time', async () => {
    const twoHoursAgo = new Date(Date.now() - 2 * 60 * 60 * 1000).toISOString();
    const client = mockClient(
      catalog({ ...mockCatalog, fetchedAt: twoHoursAgo, stale: true })
    );

    renderPicker(client);
    fireEvent.click(await screen.findByTestId('model-picker-trigger'));

    expect(await screen.findByText(/cached/i)).toBeInTheDocument();
    expect(screen.getByText(/updated 2h ago/i)).toBeInTheDocument();
  });

  it('formats a just-fetched catalog and older catalogs', async () => {
    const client = mockClient(
      catalog({ ...mockCatalog, fetchedAt: new Date().toISOString() })
    );
    const first = renderPicker(client);
    fireEvent.click(await screen.findByTestId('model-picker-trigger'));
    expect(await screen.findByText(/updated just now/i)).toBeInTheDocument();

    first.unmount();
    const threeDaysAgo = new Date(Date.now() - 3 * 24 * 60 * 60 * 1000).toISOString();
    const olderClient = mockClient(
      catalog({ ...mockCatalog, fetchedAt: threeDaysAgo, stale: true })
    );
    renderPicker(olderClient);
    fireEvent.click(await screen.findByTestId('model-picker-trigger'));
    expect(await screen.findByText(/updated 3d ago/i)).toBeInTheDocument();
  });

  it('closes on Escape and after a backdrop tap', async () => {
    renderPicker(mockClient(mockCatalog));
    fireEvent.click(await screen.findByTestId('model-picker-trigger'));
    expect(screen.getByRole('dialog', { name: 'Choose a model' })).toBeInTheDocument();

    fireEvent.keyDown(document, { key: 'Escape' });
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId('model-picker-trigger'));
    fireEvent.click(screen.getByTestId('model-picker-backdrop'));
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    });
  });
});

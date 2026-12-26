import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ColorPicker } from './ColorPicker';
import type { CoreClient } from '@/lib/core/client';

const mocks = vi.hoisted(() => ({
  setLedColor: vi.fn(),
}));

vi.mock('@/components/providers/CoreProvider', () => ({
  useCore: () => ({ client: undefined, online: true }),
  coreBaseUrl: () => '',
}));

const client = { setLedColor: mocks.setLedColor } as unknown as CoreClient;

beforeEach(() => {
  mocks.setLedColor.mockReset();
});

afterEach(() => {
  cleanup();
});

describe('ColorPicker confirmed LED preview', () => {
  it('updates the preview only after the firmware ACKs the command', async () => {
    mocks.setLedColor.mockResolvedValue({ ok: true, acked: true });
    const onColorSent = vi.fn();

    render(<ColorPicker client={client} onColorSent={onColorSent} />);

    fireEvent.click(screen.getByTestId('preset-red'));

    await waitFor(() => {
      expect(screen.getByTestId('led-preview')).toHaveAttribute(
        'title',
        expect.stringContaining('RGB(255, 0, 0)')
      );
    });
    expect(screen.getByTestId('preset-red')).toHaveAttribute('data-active', 'true');
    expect(onColorSent).toHaveBeenCalledTimes(1);
    expect(onColorSent).toHaveBeenCalledWith({ r: 255, g: 0, b: 0, pattern: 'solid' });
  });

  it('keeps the previous confirmed color when a command times out', async () => {
    mocks.setLedColor.mockResolvedValueOnce({ ok: true, acked: true });
    const onColorSent = vi.fn();

    render(<ColorPicker client={client} onColorSent={onColorSent} />);

    fireEvent.click(screen.getByTestId('preset-red'));
    await waitFor(() => {
      expect(screen.getByTestId('led-preview')).toHaveAttribute(
        'title',
        expect.stringContaining('RGB(255, 0, 0)')
      );
    });

    mocks.setLedColor.mockResolvedValueOnce({
      ok: false,
      error: 'Command cmd_123 timed out after 3.0s',
    });
    fireEvent.click(screen.getByTestId('preset-blue'));

    await waitFor(() => {
      expect(screen.getByTestId('led-status-message')).toHaveTextContent(/timed out/i);
    });

    // The board never applied blue: the swatch and preset stay on red.
    expect(screen.getByTestId('led-preview')).toHaveAttribute(
      'title',
      expect.stringContaining('RGB(255, 0, 0)')
    );
    expect(screen.getByTestId('preset-red')).toHaveAttribute('data-active', 'true');
    expect(screen.getByTestId('preset-blue')).toHaveAttribute('data-active', 'false');
    expect(onColorSent).toHaveBeenCalledTimes(1);
  });

  it('does not treat a sent-but-unacknowledged command as confirmed', async () => {
    mocks.setLedColor.mockResolvedValue({ ok: true, acked: false });
    const onColorSent = vi.fn();

    render(<ColorPicker client={client} onColorSent={onColorSent} />);

    fireEvent.click(screen.getByTestId('preset-red'));

    await waitFor(() => {
      expect(screen.getByTestId('led-status-message')).toHaveTextContent(/no firmware ack/i);
    });

    // The default confirmed color is still green; "sent" is not "applied".
    expect(screen.getByTestId('led-preview')).toHaveAttribute(
      'title',
      expect.stringContaining('RGB(0, 255, 0)')
    );
    expect(screen.getByTestId('preset-green')).toHaveAttribute('data-active', 'true');
    expect(onColorSent).not.toHaveBeenCalled();
  });
});

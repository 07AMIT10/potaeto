import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, cleanup, waitFor } from '@testing-library/react';
import { VisionCompanionHUD } from './VisionCompanionHUD';

describe('VisionCompanionHUD', () => {
  beforeEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('does not render when isOpen is false', () => {
    const { container } = render(
      <VisionCompanionHUD
        isOpen={false}
        onClose={vi.fn()}
      />
    );
    expect(container.firstChild).toBeNull();
  });

  it('renders viewfinder header, controls, and reticle when isOpen is true', () => {
    render(
      <VisionCompanionHUD
        isOpen={true}
        onClose={vi.fn()}
      />
    );

    expect(screen.getByTestId('vision-companion-hud')).toBeDefined();
    expect(screen.getByText(/Po Vision HUD/i)).toBeDefined();
    expect(screen.getByText(/Snap & Analyze/i)).toBeDefined();
    expect(screen.getByPlaceholderText(/Vision instruction for Po/i)).toBeDefined();
  });

  it('calls onClose when close button is clicked', () => {
    const handleClose = vi.fn();
    render(
      <VisionCompanionHUD
        isOpen={true}
        onClose={handleClose}
      />
    );

    const closeBtn = screen.getByLabelText('Close Vision HUD');
    fireEvent.click(closeBtn);
    expect(handleClose).toHaveBeenCalledTimes(1);
  });

  it('notifies onPositionChange with viewport coordinates when mounted and open', () => {
    const handlePositionChange = vi.fn();
    render(
      <VisionCompanionHUD
        isOpen={true}
        onClose={vi.fn()}
        onPositionChange={handlePositionChange}
      />
    );

    expect(handlePositionChange).toHaveBeenCalledWith(
      expect.objectContaining({
        x: expect.any(Number),
        y: expect.any(Number),
      })
    );
  });

  it('notifies onPositionChange with null when closed', () => {
    const handlePositionChange = vi.fn();
    const { rerender } = render(
      <VisionCompanionHUD
        isOpen={true}
        onClose={vi.fn()}
        onPositionChange={handlePositionChange}
      />
    );

    rerender(
      <VisionCompanionHUD
        isOpen={false}
        onClose={vi.fn()}
        onPositionChange={handlePositionChange}
      />
    );

    expect(handlePositionChange).toHaveBeenCalledWith(null);
  });

  it('executes snap & analyze API call and triggers onAnalyze callback', async () => {
    const handleAnalyze = vi.fn();

    // Mock fetch for /v1/hardware/telemetry and /v1/vision/analyze
    const originalFetch = global.fetch;
    global.fetch = vi.fn().mockImplementation(async (url: string) => {
      if (url.includes('/telemetry')) {
        return {
          ok: true,
          json: async () => ({
            temp: 23.8,
            light: 350,
            humidity: 45,
            robot_state: 'curious',
          }),
        } as Response;
      }
      if (url.includes('/vision/analyze')) {
        return {
          ok: true,
          json: async () => ({
            ok: true,
            description: 'Identified a silver laptop and coffee cup on table',
            telemetry: { temp: 23.8 },
          }),
        } as Response;
      }
      return { ok: false } as Response;
    });

    render(
      <VisionCompanionHUD
        isOpen={true}
        onClose={vi.fn()}
        onAnalyze={handleAnalyze}
      />
    );

    const snapBtn = screen.getByText(/Snap & Analyze/i);
    fireEvent.click(snapBtn);

    await waitFor(() => {
      expect(handleAnalyze).toHaveBeenCalledWith(
        expect.objectContaining({
          description: 'Identified a silver laptop and coffee cup on table',
        })
      );
    });

    expect(screen.getByText(/Identified a silver laptop and coffee cup on table/i)).toBeDefined();

    global.fetch = originalFetch;
  });
});

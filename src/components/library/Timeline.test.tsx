import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Timeline } from './Timeline';

afterEach(cleanup);

describe('Timeline', () => {
  it('updates the draft while scrubbing but seeks only on release', () => {
    const onSeek = vi.fn();
    render(
      <Timeline positionMs={0} durationMs={600_000} onSeek={onSeek} chapters={[
        { title: 'One', startMs: 0 },
        { title: 'Two', startMs: 300_000 },
      ]} />,
    );

    const slider = screen.getByRole('slider', { name: 'Playback position' });
    fireEvent.change(slider, { target: { value: '125000' } });

    expect(onSeek).not.toHaveBeenCalled();
    expect(screen.getByText('2:05')).toBeInTheDocument();

    fireEvent.pointerUp(slider);

    expect(onSeek).toHaveBeenCalledTimes(1);
    expect(onSeek).toHaveBeenCalledWith(125_000);
  });

  it('commits keyboard scrubs on key up', () => {
    const onSeek = vi.fn();
    render(<Timeline positionMs={0} durationMs={600_000} onSeek={onSeek} label="Seek chapter" />);
    const slider = screen.getByRole('slider', { name: 'Seek chapter' });

    fireEvent.change(slider, { target: { value: '300000' } });
    fireEvent.keyUp(slider, { key: 'ArrowRight' });

    expect(onSeek).toHaveBeenCalledWith(300_000);
  });

  it('does not seek when the value did not move', () => {
    const onSeek = vi.fn();
    render(<Timeline positionMs={0} durationMs={600_000} onSeek={onSeek} />);
    const slider = screen.getByRole('slider', { name: 'Playback position' });

    fireEvent.change(slider, { target: { value: '0' } });
    fireEvent.pointerUp(slider);

    expect(onSeek).not.toHaveBeenCalled();
  });
});

import React, { createRef } from 'react';
import { describe, it, expect, afterEach, vi } from 'vitest';
import { render, screen, cleanup, fireEvent } from '@testing-library/react';
import { Potato3DCanvas, type Potato3DCanvasHandle } from './Potato3DCanvas';
import { RobotRig } from './RobotRig';
import { DEFAULT_FACE_RIG } from '@/lib/expressions/rig';

describe('Potato3DCanvas', () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('falls back to 2D avatar gracefully when WebGL is unavailable in test environment', () => {
    render(<Potato3DCanvas expression="happy" height={260} />);

    // In JSDOM, WebGL context is not supported, so it should render the 2D fallback or canvas container
    const fallback = screen.getByTestId('potato-2d-fallback');
    expect(fallback).toBeInTheDocument();
    expect(fallback.querySelector('svg')).toBeInTheDocument();
  });

  it('exposes imperative nod, reactBargeIn, and wave handle methods through forwardRef', () => {
    const handleRef = createRef<Potato3DCanvasHandle>();
    render(<Potato3DCanvas ref={handleRef} expression="idle" />);

    expect(handleRef.current).toBeDefined();
    expect(typeof handleRef.current?.nod).toBe('function');
    expect(typeof handleRef.current?.reactBargeIn).toBe('function');
    expect(typeof handleRef.current?.wave).toBe('function');
    expect(typeof handleRef.current?.getAvatar).toBe('function');

    // Calling ref methods without WebGL should execute safely without crashing
    expect(() => handleRef.current?.nod(400)).not.toThrow();
    expect(() => handleRef.current?.reactBargeIn(500)).not.toThrow();
    expect(() => handleRef.current?.wave(800)).not.toThrow();
  });

  it('accepts duplex trigger, robotPan, robotTilt, and isRobotWaving props without throwing', () => {
    const { rerender } = render(
      <Potato3DCanvas
        duplexNodTrigger={0}
        duplexBargeInTrigger={0}
        duplexWaveTrigger={0}
        robotPan={90}
        robotTilt={90}
        isRobotWaving={false}
      />
    );

    expect(() => {
      rerender(
        <Potato3DCanvas
          duplexNodTrigger={1}
          duplexBargeInTrigger={0}
          duplexWaveTrigger={1}
          robotPan={120}
          robotTilt={75}
          isRobotWaving={true}
        />
      );
    }).not.toThrow();
  });

  it('triggers haptic poke and dispatches robot_express curious on poke/click', () => {
    const onPokeSpy = vi.fn();
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(() =>
      Promise.resolve(new Response(JSON.stringify({ ok: true })))
    );

    render(<Potato3DCanvas onPoke={onPokeSpy} />);

    const fallback = screen.getByTestId('potato-2d-fallback');
    fireEvent.click(fallback);

    expect(onPokeSpy).toHaveBeenCalledTimes(1);
    expect(fetchSpy).toHaveBeenCalledWith(
      '/v1/hardware/express',
      expect.objectContaining({
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ state: 'curious' }),
      })
    );
  });
});

describe('RobotRig Digital Twin Mirroring', () => {
  it('renders robot rig with pan and tilt orientations', () => {
    const { container, rerender } = render(
      <RobotRig rig={DEFAULT_FACE_RIG} pan={90} tilt={90} isWaving={false} />
    );

    expect(container.querySelector('svg')).toBeInTheDocument();

    // Rerender with pan, tilt, and wave active
    rerender(
      <RobotRig rig={DEFAULT_FACE_RIG} pan={135} tilt={60} isWaving={true} />
    );

    // Verify waving arm is rendered
    expect(container.querySelector('.animate-bounce')).toBeInTheDocument();
  });

  it('dispatches robot_express on click/poke', () => {
    const onPokeSpy = vi.fn();
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(() =>
      Promise.resolve(new Response(JSON.stringify({ ok: true })))
    );

    const { container } = render(
      <RobotRig rig={DEFAULT_FACE_RIG} onPoke={onPokeSpy} />
    );

    const svg = container.querySelector('svg');
    expect(svg).toBeInTheDocument();
    fireEvent.click(svg!);

    expect(onPokeSpy).toHaveBeenCalledTimes(1);
    expect(fetchSpy).toHaveBeenCalledWith(
      '/v1/hardware/express',
      expect.objectContaining({
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ state: 'curious' }),
      })
    );
  });
});

import React, { createRef } from 'react';
import { describe, it, expect, afterEach } from 'vitest';
import { render, screen, cleanup } from '@testing-library/react';
import { Potato3DCanvas, type Potato3DCanvasHandle } from './Potato3DCanvas';

describe('Potato3DCanvas', () => {
  afterEach(() => {
    cleanup();
  });
  it('falls back to 2D avatar gracefully when WebGL is unavailable in test environment', () => {
    render(<Potato3DCanvas expression="happy" height={260} />);

    // In JSDOM, WebGL context is not supported, so it should render the 2D fallback or canvas container
    const fallback = screen.getByTestId('potato-2d-fallback');
    expect(fallback).toBeInTheDocument();
    expect(fallback.querySelector('svg')).toBeInTheDocument();
  });

  it('exposes imperative nod and reactBargeIn handle methods through forwardRef', () => {
    const handleRef = createRef<Potato3DCanvasHandle>();
    render(<Potato3DCanvas ref={handleRef} expression="idle" />);

    expect(handleRef.current).toBeDefined();
    expect(typeof handleRef.current?.nod).toBe('function');
    expect(typeof handleRef.current?.reactBargeIn).toBe('function');
    expect(typeof handleRef.current?.getAvatar).toBe('function');

    // Calling ref methods without WebGL should execute safely without crashing
    expect(() => handleRef.current?.nod(400)).not.toThrow();
    expect(() => handleRef.current?.reactBargeIn(500)).not.toThrow();
  });

  it('accepts duplex trigger props without throwing', () => {
    const { rerender } = render(
      <Potato3DCanvas duplexNodTrigger={0} duplexBargeInTrigger={0} />
    );

    expect(() => {
      rerender(<Potato3DCanvas duplexNodTrigger={1} duplexBargeInTrigger={0} />);
      rerender(<Potato3DCanvas duplexNodTrigger={1} duplexBargeInTrigger={1} />);
    }).not.toThrow();
  });
});

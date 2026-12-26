import { cleanup, render, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
  push: vi.fn(),
}));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.push }),
}));

import { JournalDeepLinkNav } from './JournalDeepLinkNav';

describe('JournalDeepLinkNav', () => {
  beforeEach(() => {
    mocks.push.mockReset();
    window.history.replaceState(null, '', '/');
  });

  afterEach(() => {
    cleanup();
    window.history.replaceState(null, '', '/');
  });

  it('does nothing without a journal-record hash', async () => {
    const navigate = vi.fn();
    render(<JournalDeepLinkNav navigate={navigate} />);
    expect(navigate).not.toHaveBeenCalled();
    expect(mocks.push).not.toHaveBeenCalled();
  });

  it('navigates to the record screen when the deep-link hash is present on mount', async () => {
    window.history.replaceState(null, '', '/#/journal/record');
    const navigate = vi.fn();
    render(<JournalDeepLinkNav navigate={navigate} />);
    await waitFor(() => expect(navigate).toHaveBeenCalledWith('/journal/record'));
  });

  it('reacts to a warm-start hashchange and stays put on the record screen', async () => {
    window.history.replaceState(null, '', '/journal/record');
    const navigate = vi.fn();
    render(<JournalDeepLinkNav navigate={navigate} />);
    window.location.hash = '#/journal/record';
    window.dispatchEvent(new HashChangeEvent('hashchange'));
    expect(navigate).not.toHaveBeenCalled();

    window.history.replaceState(null, '', '/journal');
    window.location.hash = '#/journal/record';
    window.dispatchEvent(new HashChangeEvent('hashchange'));
    await waitFor(() => expect(navigate).toHaveBeenCalledWith('/journal/record'));
  });

  it('uses the router by default', async () => {
    window.history.replaceState(null, '', '/#/journal/record');
    render(<JournalDeepLinkNav />);
    await waitFor(() => expect(mocks.push).toHaveBeenCalledWith('/journal/record'));
  });
});

import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/modules/library/components/OpenPlayerNav', () => ({
  OpenPlayerNav: () => <div data-testid="open-player-nav" />,
}));
vi.mock('@/modules/journal/components/JournalDeepLinkNav', () => ({
  JournalDeepLinkNav: () => <div data-testid="journal-deeplink-nav" />,
}));

import { ModuleOverlays } from './ModuleOverlays.generated';

afterEach(cleanup);

describe('ModuleOverlays generated registry', () => {
  it('mounts every manifest-declared overlay component', () => {
    render(<ModuleOverlays />);
    expect(screen.getByTestId('open-player-nav')).toBeInTheDocument();
    expect(screen.getByTestId('journal-deeplink-nav')).toBeInTheDocument();
  });
});

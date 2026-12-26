import { cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}));

import HomePage from '@/app/page';
import { FRONTEND_MODULES } from '@/lib/modules/catalog.generated';

afterEach(cleanup);

const HOME_NAV = FRONTEND_MODULES.filter((entry) => entry.homeNav).sort(
  (a, b) => a.navOrder - b.navOrder || a.id.localeCompare(b.id),
);
const HOME_TILES = FRONTEND_MODULES.filter((entry) => entry.homeTile);

describe('HomePage module catalog composition', () => {
  it('renders top navigation in manifest navOrder order', () => {
    render(<HomePage />);
    const nav = screen.getByRole('navigation');
    const hrefs = HOME_NAV.map((entry) => entry.href);
    const links = within(nav)
      .getAllByRole('link')
      .filter((link) => hrefs.includes(link.getAttribute('href') ?? ''));
    expect(links.map((link) => link.getAttribute('href'))).toEqual(hrefs);
    for (const entry of HOME_NAV) {
      const link = links.find((candidate) => candidate.getAttribute('href') === entry.href);
      expect(link).toHaveAccessibleName(entry.navLabel || entry.title);
    }
  });

  it('renders a tile for every homeTile module and omits non-home modules', () => {
    render(<HomePage />);
    for (const entry of HOME_TILES) {
      const links = screen
        .getAllByRole('link')
        .filter((link) => link.getAttribute('href') === entry.href);
      expect(links.length).toBeGreaterThan(0);
      expect(screen.getAllByText(entry.tileLabel || entry.title).length).toBeGreaterThan(0);
    }
    const homeIds = new Set(HOME_TILES.map((entry) => entry.id));
    for (const entry of FRONTEND_MODULES) {
      if (entry.homeTile || entry.homeNav) continue;
      const links = screen
        .queryAllByRole('link')
        .filter((link) => link.getAttribute('href') === entry.href);
      expect(links, `${entry.id} should not be on the home page`).toHaveLength(0);
    }
    // Core tiles kept outside the module catalog.
    expect(screen.getAllByText('Chat').length).toBeGreaterThan(0);
    expect(screen.getAllByText('Monitor').length).toBeGreaterThan(0);
    expect(homeIds.size).toBeGreaterThan(0);
  });
});

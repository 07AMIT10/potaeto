import { defineConfig } from 'vitest/config';

export default defineConfig({
  resolve: {
    alias: {
      '@': new URL('./src', import.meta.url).pathname,
    },
  },
  test: {
    environment: 'jsdom',
    setupFiles: ['./vitest.setup.ts'],
    exclude: ['**/node_modules/**', '**/.worktrees/**', '**/.next/**', '**/out/**'],
    // The suite creates 90+ jsdom environments. Uncapped workers make the
    // IndexedDB/streaming ChatUI tests miss their timers on a loaded host;
    // four workers keep the full run deterministic without a meaningful
    // wall-clock cost.
    maxWorkers: 4,
  },
});

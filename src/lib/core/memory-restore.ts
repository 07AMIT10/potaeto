import type { RestoreMemoryResult } from './types';

/**
 * Honest status copy for a restore.
 *
 * A restored memory does not always come back into use: retracting an expired
 * or superseded fact and putting it back preserves that lifecycle state. Say so
 * instead of claiming every restore is live again.
 */
export function restoreMemoryMessage(result?: RestoreMemoryResult | null): string {
  if (!result) return 'Memory is in use again.';
  if (result.status === 'superseded') {
    return 'Memory restored, but it stays superseded and the agent will not use it.';
  }
  if (result.status !== 'active') {
    return 'Memory restored, but the agent will not use it.';
  }
  if (result.validTo) {
    const raw = result.validTo.includes('T')
      ? result.validTo
      : `${result.validTo.replace(' ', 'T')}Z`;
    const expiresAt = Date.parse(raw);
    if (Number.isFinite(expiresAt) && expiresAt <= Date.now()) {
      return 'Memory restored, but it has expired and the agent will not use it.';
    }
  }
  return 'Memory is in use again.';
}

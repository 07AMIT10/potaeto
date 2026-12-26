import { describe, expect, it } from 'vitest';
import {
  agoSuffix,
  deltaVsMedian,
  formatDayTitle,
  formatMinutes,
  formatSteps,
  medianOf,
  quartilesOf,
  sleepChipInfo,
  sleepChipLabel,
} from './format';

describe('wearables format helpers', () => {
  it('formatMinutes zero-pads minutes and handles sub-hour values', () => {
    expect(formatMinutes(425)).toBe('7h 05m');
    expect(formatMinutes(52)).toBe('52m');
    expect(formatMinutes(60)).toBe('1h 00m');
    expect(formatMinutes(610)).toBe('10h 10m');
  });

  it('formatDayTitle renders a short weekday/day label', () => {
    expect(formatDayTitle('2026-12-10')).toMatch(/Thu/);
    expect(formatDayTitle('2026-12-10')).toMatch(/10/);
  });

  it('agoSuffix buckets relative times', () => {
    const now = Date.parse('2026-12-10T12:00:00Z');
    expect(agoSuffix(now - 30_000, now)).toBe('just now');
    expect(agoSuffix(now - 12 * 60_000, now)).toBe('12m ago');
    expect(agoSuffix(now - 3 * 3_600_000, now)).toBe('3h ago');
    expect(agoSuffix(now - 2 * 86_400_000, now)).toBe('2d ago');
  });

  it('formatSteps localises and renders null as Not recorded (never 0 steps)', () => {
    expect(formatSteps(8432)).toBe('8,432 steps');
    expect(formatSteps(null)).toBe('Not recorded');
    expect(formatSteps(undefined)).toBe('Not recorded');
  });

  it('sleepChipLabel distinguishes scored / estimated / invalid / none', () => {
    expect(
      sleepChipLabel({ sleep_tst_min: 425, sleep_validity: 'ok', quality_tier: 'pass', coverage_pct: 95 }),
    ).toBe('scored night');
    expect(
      sleepChipLabel({ sleep_tst_min: 425, sleep_validity: 'partial', quality_tier: 'pass', coverage_pct: 86 }),
    ).toBe('estimated');
    expect(
      sleepChipLabel({ sleep_tst_min: null, sleep_validity: 'invalid', quality_tier: null, coverage_pct: null }),
    ).toBe('invalid night');
    expect(
      sleepChipLabel({ sleep_tst_min: null, sleep_validity: 'none', quality_tier: null, coverage_pct: null }),
    ).toBe('no sleep scored');
    // Low-quality nights with TST are estimated, not scored.
    expect(
      sleepChipInfo({ sleep_tst_min: 300, sleep_validity: 'ok', quality_tier: 'low', coverage_pct: 95 }).label,
    ).toBe('estimated');
    expect(sleepChipInfo({ sleep_tst_min: 300, sleep_validity: 'ok', quality_tier: 'pass', coverage_pct: 95 }).reason).not.toMatch(/estimated/);
  });

  it('medianOf / quartilesOf ignore nulls', () => {
    expect(medianOf([1, null, 3, 2])).toBe(2);
    expect(medianOf([null, undefined])).toBeNull();
    expect(quartilesOf([1, 2, 3, 4, 5, 6, 7])?.q1).toBe(2);
    expect(quartilesOf([1, 2, 3, 4, 5, 6, 7])?.q3).toBe(6);
  });

  it('deltaVsMedian signs percent and minute deltas', () => {
    const pct = deltaVsMedian(110, 100, (n) => `${Math.round(n)}`, { preferPct: true });
    expect(pct?.vsUsual).toBe('+10% vs usual');
    const mins = deltaVsMedian(430, 425, formatMinutes);
    expect(mins?.vsUsual).toBe('+5m vs usual');
    expect(deltaVsMedian(null, 100)).toBeNull();
    expect(deltaVsMedian(100, null)).toBeNull();
  });
});

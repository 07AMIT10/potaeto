import { describe, expect, it } from 'vitest';
import { distance, duration, localDate, pace } from './format';

describe('format.duration', () => {
  it('renders h:mm:ss past an hour and m:ss below', () => {
    expect(duration(3725)).toBe('1:02:05');
    expect(duration(125)).toBe('2:05');
    expect(duration(0)).toBe('0:00');
  });

  it('renders an em dash for missing or negative values', () => {
    expect(duration(null)).toBe('—');
    expect(duration(-1)).toBe('—');
  });
});

describe('format.distance', () => {
  it('renders whole metres below a kilometre', () => {
    expect(distance(0)).toBe('0 m');
    expect(distance(840)).toBe('840 m');
    expect(distance(999)).toBe('999 m');
  });

  it('rounds before the kilometre rollover', () => {
    // 999.6 m rounds to 1000 m and must render as a kilometre, not "1000 m".
    expect(distance(999.6)).toBe('1.0 km');
    expect(distance(999.4)).toBe('999 m');
    expect(distance(1000)).toBe('1.0 km');
    expect(distance(3218.4)).toBe('3.2 km');
  });

  it('renders an em dash for missing or negative values', () => {
    expect(distance(null)).toBe('—');
    expect(distance(undefined)).toBe('—');
    expect(distance(-5)).toBe('—');
  });
});

describe('format.pace', () => {
  it('renders moving minutes and seconds per kilometre', () => {
    expect(pace(330)).toBe('5:30 /km');
    expect(pace(3599)).toBe('59:59 /km');
  });

  it('renders an em dash for zero, negative, or missing pace', () => {
    expect(pace(0)).toBe('—');
    expect(pace(-30)).toBe('—');
    expect(pace(null)).toBe('—');
    expect(pace(undefined)).toBe('—');
  });
});

describe('format.localDate', () => {
  it('keeps the UTC date when the offset does not cross midnight', () => {
    expect(localDate('2026-01-01T12:00:00+00:00', 0)).toBe('2026-01-01');
    expect(localDate('2026-01-01T02:30:00+00:00', 120)).toBe('2026-01-01');
  });

  it('crosses forward into the next local day with a positive offset', () => {
    // 23:30 UTC plus 120 minutes east is already 01:30 the next calendar day.
    expect(localDate('2026-01-01T23:30:00+00:00', 120)).toBe('2026-01-02');
  });

  it('crosses back into the previous local day with a negative offset', () => {
    // 01:30 UTC minus 120 minutes west is still 23:30 the day before.
    expect(localDate('2026-01-01T01:30:00+00:00', -120)).toBe('2025-12-31');
    // A western-zone morning walk lands on the previous local date.
    expect(localDate('2026-01-02T02:30:00+00:00', -300)).toBe('2026-01-01');
  });

  it('never invents a date for blank or unparseable input', () => {
    expect(localDate('', 120)).toBe('');
    expect(localDate(null, 120)).toBe('');
    expect(localDate(undefined, 120)).toBe('');
    expect(localDate('not-a-date', 120)).toBe('not-a-date');
  });
});

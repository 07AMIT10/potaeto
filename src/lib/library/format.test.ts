import { describe, expect, it } from 'vitest';
import {
  formatClock,
  formatDuration,
  formatProgressPercent,
  formatRemaining,
  importKindLabel,
  isFinished,
  progressFraction,
  resumeLabel,
  sourceLabel,
} from './format';

describe('formatDuration', () => {
  it('formats a 12-hour recording in hours and minutes', () => {
    expect(formatDuration(12 * 3600 + 4 * 60)).toBe('12 hr 4 min');
  });

  it('drops zero minutes for whole hours', () => {
    expect(formatDuration(7200)).toBe('2 hr');
  });

  it('uses minutes below an hour and seconds below a minute', () => {
    expect(formatDuration(240)).toBe('4 min');
    expect(formatDuration(42)).toBe('42 sec');
  });

  it('is safe for missing and negative values', () => {
    expect(formatDuration(null)).toBe('0 sec');
    expect(formatDuration(undefined)).toBe('0 sec');
    expect(formatDuration(-30)).toBe('0 sec');
    expect(formatDuration(Number.NaN)).toBe('0 sec');
  });
});

describe('formatClock', () => {
  it('includes hours only when needed', () => {
    expect(formatClock(3723)).toBe('1:02:03');
    expect(formatClock(125)).toBe('2:05');
    expect(formatClock(0)).toBe('0:00');
  });
});

describe('progress helpers', () => {
  it('clamps the fraction to 0..1', () => {
    expect(progressFraction(1800, 3600)).toBe(0.5);
    expect(progressFraction(9000, 3600)).toBe(1);
    expect(progressFraction(-10, 3600)).toBe(0);
    expect(progressFraction(10, 0)).toBe(0);
  });

  it('renders rounded percentages', () => {
    expect(formatProgressPercent(1500, 3600)).toBe('42%');
    expect(formatProgressPercent(0, 3600)).toBe('0%');
  });

  it('describes remaining time and completion', () => {
    expect(formatRemaining(3600, 1800)).toBe('30 min left');
    expect(formatRemaining(3600, 3600)).toBe('Finished');
    expect(formatRemaining(0, 10)).toBe('0 sec');
  });
});

describe('resumeLabel', () => {
  it('starts fresh books', () => {
    expect(resumeLabel(0, 3600)).toBe('Start listening');
    expect(resumeLabel(3, 3600)).toBe('Start listening');
  });

  it('resumes real progress at a clock position', () => {
    expect(resumeLabel(3723, 12 * 3600)).toBe('Resume at 1:02:03');
  });

  it('treats the end of the book as finished', () => {
    expect(resumeLabel(3600, 3600)).toBe('Finished');
    expect(resumeLabel(3598, 3600)).toBe('Finished');
    expect(resumeLabel(120, 3600, true)).toBe('Finished');
    expect(isFinished(100, 3600)).toBe(false);
  });
});

describe('labels', () => {
  it('maps sources and import kinds', () => {
    expect(sourceLabel('librivox')).toBe('LibriVox');
    expect(sourceLabel('upload')).toBe('Uploaded');
    expect(sourceLabel(null)).toBe('Library');
    expect(importKindLabel('scan')).toBe('Folder scan');
    expect(importKindLabel('upload')).toBe('Upload');
  });
});

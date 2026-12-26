/**
 * Rotating record-screen prompt copy (spec §5). The first three are the
 * spec's own examples; the rest rotate in the same voice. Selection is a
 * pure function of the local calendar day so the chip is stable within a
 * day and changes day to day — no server or storage involved.
 */

export const JOURNAL_PROMPTS = [
  'What happened today?',
  "One thing you're avoiding",
  'Energy 1–10 right now?',
  'What surprised you today?',
  'Who did you actually listen to today?',
  'One thing you are carrying that you could put down',
  'What would tomorrow-you thank you for?',
  'A small moment you do not want to lose',
] as const;

function dayOfYear(date: Date): number {
  const start = new Date(date.getFullYear(), 0, 0);
  return Math.floor((date.getTime() - start.getTime()) / 86_400_000);
}

/** The prompt for a given day (defaults to today). */
export function promptForDate(date: Date = new Date()): string {
  const index = ((dayOfYear(date) % JOURNAL_PROMPTS.length) + JOURNAL_PROMPTS.length) %
    JOURNAL_PROMPTS.length;
  return JOURNAL_PROMPTS[index];
}

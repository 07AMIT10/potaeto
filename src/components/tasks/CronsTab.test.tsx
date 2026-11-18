import { cleanup, createEvent, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { CronsTab } from './tabs/CronsTab';
import type { JobInfo, JobRunInfo } from '@/lib/core/types';

const job: JobInfo = {
  id: 'j1',
  name: 'Morning digest',
  schedule: '0 8 * * *',
  timezone: 'UTC',
  workflow: { steps: [{ type: 'noop' }] },
  enabled: true,
  lastRun: '2026-01-01 08:00:00',
  nextRun: '2026-01-02 08:00:00',
  attemptCount: 3,
  createdAt: '2025-12-01 00:00:00',
  lastRunStatus: 'success',
  lastRunError: null,
};

const failedRun: JobRunInfo = {
  id: 'jr1',
  jobId: 'j1',
  status: 'error',
  startedAt: '2026-01-01 08:00:00',
  finishedAt: '2026-01-01 08:00:02',
  output: '{"steps":[{"type":"noop"}]}',
  error: 'tool exploded',
};

function renderTab(overrides: Partial<React.ComponentProps<typeof CronsTab>> = {}) {
  const props = {
    jobs: [job],
    runs: {},
    loading: false,
    error: null,
    onCreate: vi.fn().mockResolvedValue(undefined),
    onUpdate: vi.fn().mockResolvedValue(undefined),
    onDelete: vi.fn().mockResolvedValue(undefined),
    onRun: vi.fn().mockResolvedValue(undefined),
    onLoadRuns: vi.fn().mockResolvedValue(undefined),
    onRefresh: vi.fn(),
    ...overrides,
  };
  render(<CronsTab {...props} />);
  return props;
}

afterEach(() => {
  cleanup();
});

describe('CronsTab', () => {
  it('toggles, runs, and opens history for a job', async () => {
    const props = renderTab();

    fireEvent.click(screen.getByRole('switch', { name: /enabled/i }));
    expect(props.onUpdate).toHaveBeenCalledWith('j1', { enabled: false });

    fireEvent.click(screen.getByText('Run now'));
    expect(props.onRun).toHaveBeenCalledWith('j1');

    fireEvent.click(screen.getByText('History'));
    expect(props.onLoadRuns).toHaveBeenCalledWith('j1');
  });

  it('shows the schedule, next run, last status, and disabled state', () => {
    renderTab({ jobs: [{ ...job, enabled: false, nextRun: null, lastRunStatus: 'error', lastRunError: 'boom' }] });
    expect(screen.getByText('Morning digest')).toBeInTheDocument();
    expect(screen.getByText(/0 8 \* \* \*/)).toBeInTheDocument();
    expect(screen.getByText(/UTC/)).toBeInTheDocument();
    expect(screen.getByText('Disabled')).toBeInTheDocument();
    expect(screen.getByRole('switch', { name: /enabled/i })).toHaveAttribute(
      'aria-checked',
      'false'
    );
    expect(screen.getByText(/boom/)).toBeInTheDocument();
  });

  it('renders an honest empty state', () => {
    renderTab({ jobs: [] });
    expect(screen.getByText(/No scheduled jobs/i)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /create job/i })).toBeInTheDocument();
  });

  it('shows a server error banner instead of the empty state', () => {
    renderTab({ jobs: [], error: 'core offline' });
    expect(screen.getByTestId('crons-error')).toHaveTextContent(/core offline/i);
    expect(screen.queryByText(/No scheduled jobs/i)).toBeNull();
  });

  it('creates a job from the dialog with a workflow template', async () => {
    const props = renderTab();
    fireEvent.click(screen.getByRole('button', { name: /new job/i }));

    fireEvent.change(screen.getByLabelText(/^name$/i), { target: { value: 'Nightly' } });
    fireEvent.change(screen.getByLabelText(/cron schedule/i), {
      target: { value: '30 2 * * *' },
    });
    fireEvent.change(screen.getByLabelText(/timezone/i), { target: { value: 'Europe/London' } });
    fireEvent.click(screen.getByRole('button', { name: /^create job$/i }));

    await waitFor(() => {
      expect(props.onCreate).toHaveBeenCalledWith({
        name: 'Nightly',
        schedule: '30 2 * * *',
        timezone: 'Europe/London',
        workflow: { steps: [{ type: 'noop' }] },
        enabled: true,
      });
    });
  });

  it('does not submit when Enter is pressed in the name field', async () => {
    const props = renderTab();
    fireEvent.click(screen.getByRole('button', { name: /new job/i }));

    const nameInput = screen.getByLabelText(/^name$/i);
    fireEvent.change(nameInput, { target: { value: 'Morning digest' } });

    // Enter in a text field must not implicitly submit the form with the
    // default schedule; only the explicit Save/Create control does that.
    const enter = createEvent.keyDown(nameInput, {
      key: 'Enter',
      code: 'Enter',
      charCode: 13,
    });
    fireEvent(nameInput, enter);

    expect(enter.defaultPrevented).toBe(true);
    expect(props.onCreate).not.toHaveBeenCalled();
    expect(screen.getByRole('dialog', { name: /new cron job/i })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /^create job$/i }));
    await waitFor(() => {
      expect(props.onCreate).toHaveBeenCalledWith(
        expect.objectContaining({ name: 'Morning digest', schedule: '0 8 * * *' })
      );
    });
  });

  it('turns off autocorrect and autocapitalization for cron and timezone fields', () => {
    renderTab();
    fireEvent.click(screen.getByRole('button', { name: /new job/i }));

    for (const label of [/cron schedule/i, /timezone/i]) {
      const input = screen.getByLabelText(label);
      expect(input).toHaveAttribute('autocapitalize', 'none');
      expect(input).toHaveAttribute('autocorrect', 'off');
      expect(input).toHaveAttribute('spellcheck', 'false');
    }
  });

  it('surfaces the server validation message in the dialog', async () => {
    const onCreate = vi.fn().mockRejectedValue(new Error('invalid cron expression'));
    renderTab({ onCreate });
    fireEvent.click(screen.getByRole('button', { name: /new job/i }));
    fireEvent.change(screen.getByLabelText(/^name$/i), { target: { value: 'Bad' } });
    fireEvent.change(screen.getByLabelText(/cron schedule/i), { target: { value: 'nope' } });
    fireEvent.click(screen.getByRole('button', { name: /^create job$/i }));

    expect(await screen.findByTestId('cron-form-error')).toHaveTextContent(
      /invalid cron expression/i
    );
    expect(screen.getByRole('dialog', { name: /new cron job/i })).toBeInTheDocument();
  });

  it('expands run history with status, output, and error', () => {
    renderTab({ runs: { j1: [failedRun] } });
    fireEvent.click(screen.getByText('History'));
    expect(screen.getByTestId('job-runs-j1')).toHaveTextContent(/error/i);
    expect(screen.getByTestId('job-runs-j1')).toHaveTextContent(/tool exploded/i);
    expect(screen.getByTestId('job-runs-j1')).toHaveTextContent(/noop/);
  });

  it('shows the history error instead of a fake empty history', async () => {
    renderTab({ onLoadRuns: vi.fn().mockRejectedValue(new Error('history offline')) });
    fireEvent.click(screen.getByText('History'));

    expect(await screen.findByTestId('job-runs-error-j1')).toHaveTextContent(/history offline/i);
    expect(screen.queryByText(/No runs recorded yet/i)).toBeNull();
  });

  it('shows action failures without hiding the job', async () => {
    const onUpdate = vi.fn().mockRejectedValue(new Error('lease busy'));
    renderTab({ onUpdate });
    fireEvent.click(screen.getByRole('switch', { name: /enabled/i }));
    expect(await screen.findByTestId('crons-action-error')).toHaveTextContent(/lease busy/i);
    expect(screen.getByText('Morning digest')).toBeInTheDocument();
  });

  it('deletes only after an explicit confirmation', async () => {
    const props = renderTab();
    fireEvent.click(screen.getByRole('button', { name: /^delete$/i }));
    expect(props.onDelete).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: /confirm delete/i }));
    await waitFor(() => expect(props.onDelete).toHaveBeenCalledWith('j1'));
  });

  it('previews the next runs when the core provides a preview', async () => {
    const onPreview = vi.fn().mockResolvedValue(['a', 'b', 'c']);
    renderTab({ onPreview });
    fireEvent.click(screen.getByRole('button', { name: /new job/i }));
    fireEvent.click(screen.getByRole('button', { name: /preview next runs/i }));
    expect(await screen.findByTestId('cron-preview')).toHaveTextContent('a');
    expect(onPreview).toHaveBeenCalledWith('0 8 * * *', 'UTC');
  });
});

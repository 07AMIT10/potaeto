import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { CoreClient } from '@/lib/core/client';
import type { TaskDetail, TaskSummary } from '@/lib/core/types';
import { TaskDetailSheet } from './TaskDetailSheet';

const summary: TaskSummary = {
  id: 't1',
  title: 'Ops health report',
  goal: 'Check system health and write a report',
  profile: 'ops',
  status: 'completed',
  artifact_count: 2,
};

function taskDetail(overrides: Partial<TaskDetail> = {}): TaskDetail {
  return {
    ...summary,
    result: 'All systems nominal.',
    usage: { turns: 2 },
    steps: [
      {
        id: 's1',
        task_id: 't1',
        node_id: 'agent',
        step_key: 'Gather evidence',
        status: 'completed',
        elapsed_sec: 12,
      },
      {
        id: 's2',
        task_id: 't1',
        node_id: 'agent',
        step_key: 'Write report',
        status: 'running',
      },
    ],
    artifacts: [
      {
        id: 'a1',
        task_id: 't1',
        name: 'report.md',
        mime_type: 'text/markdown',
        size_bytes: 24,
      },
      {
        id: 'a2',
        task_id: 't1',
        name: 'notes.md',
        mime_type: 'text/markdown',
        size_bytes: 12,
      },
    ],
    ...overrides,
  };
}

function makeClient() {
  const client = {
    getTask: vi.fn().mockResolvedValue(taskDetail()),
    getTaskArtifact: vi.fn().mockResolvedValue({
      id: 'a1',
      name: 'report.md',
      mimeType: 'text/markdown',
      content: '# Report\n\nAll systems nominal.',
    }),
    cancelTask: vi.fn().mockResolvedValue({ id: 't1', status: 'cancelled', success: true }),
    artifactUrl: vi.fn(
      (taskId: string, artifactId: string) =>
        `http://core/v1/tasks/${taskId}/artifacts/${artifactId}`
    ),
    getTaskArtifacts: vi.fn(),
  };
  return client as unknown as CoreClient;
}

afterEach(cleanup);

let createObjectURL: ReturnType<typeof vi.fn>;
let revokeObjectURL: ReturnType<typeof vi.fn>;

beforeEach(() => {
  createObjectURL = vi.fn(() => 'blob:artifact-preview');
  revokeObjectURL = vi.fn();
  Object.defineProperty(URL, 'createObjectURL', {
    configurable: true,
    writable: true,
    value: createObjectURL,
  });
  Object.defineProperty(URL, 'revokeObjectURL', {
    configurable: true,
    writable: true,
    value: revokeObjectURL,
  });
});

afterEach(() => {
  delete (URL as { createObjectURL?: unknown }).createObjectURL;
  delete (URL as { revokeObjectURL?: unknown }).revokeObjectURL;
});

/** Install a clipboard stub for the copy tests; removed after each test. */
function mockClipboard(writeText: (text: string) => Promise<void>) {
  Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: { writeText },
  });
}

afterEach(() => {
  delete (navigator as { clipboard?: unknown }).clipboard;
});

describe('TaskDetailSheet', () => {
  it('renders the stored result summary and truthful status', async () => {
    const client = makeClient();
    render(
      <TaskDetailSheet isOpen taskId="t1" summary={summary} client={client} onClose={vi.fn()} />
    );

    expect(client.getTask).toHaveBeenCalledWith('t1');
    expect(await screen.findByTestId('task-detail-result')).toHaveTextContent(
      'All systems nominal.'
    );
    expect(screen.getByTestId('task-detail-status')).toHaveTextContent('Completed');
    expect(screen.getByTestId('task-detail-goal')).toHaveTextContent(
      'Check system health and write a report'
    );
    expect(screen.getByTestId('task-detail-profile')).toHaveTextContent('ops');
  });

  it('renders the vertical step timeline with status and duration', async () => {
    const client = makeClient();
    render(<TaskDetailSheet isOpen taskId="t1" client={client} onClose={vi.fn()} />);

    expect(await screen.findByText('Gather evidence')).toBeInTheDocument();
    expect(screen.getByTestId('task-step-status-s1')).toHaveTextContent('Completed');
    expect(screen.getByTestId('task-step-duration-s1')).toHaveTextContent('12s');
    expect(screen.getByTestId('task-step-s2')).toHaveTextContent('Write report');
    expect(screen.getByTestId('task-step-status-s2')).toHaveTextContent('Running');
  });

  it('previews markdown and downloads it from an authenticated blob URL', async () => {
    const client = makeClient();
    render(<TaskDetailSheet isOpen taskId="t1" client={client} onClose={vi.fn()} />);

    fireEvent.click(await screen.findByTestId('task-artifact-a1'));

    await waitFor(() =>
      expect(client.getTaskArtifact).toHaveBeenCalledWith('t1', 'a1')
    );
    expect(await screen.findByTestId('artifact-content')).toHaveTextContent(
      'All systems nominal.'
    );

    // The Secure cookie is not sent over http, so the plain artifact URL would
    // 401; download must use bytes fetched through the authenticated client.
    expect(client.artifactUrl).not.toHaveBeenCalled();
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    const blob = createObjectURL.mock.calls[0][0] as Blob;
    expect(blob).toBeInstanceOf(Blob);
    expect(blob.type).toBe('text/markdown');
    expect(await blob.text()).toContain('All systems nominal.');

    const download = screen.getByTestId('artifact-download');
    expect(download).toHaveAttribute('href', 'blob:artifact-preview');
    expect(download).toHaveAttribute('download', 'report.md');
    expect(screen.getByTestId('task-artifact-a2')).toHaveTextContent('notes.md');
    // Copy is the primary action; the blob download is a best-effort fallback.
    expect(screen.getByTestId('artifact-copy')).toHaveTextContent('Copy markdown');
  });

  it('copies the authenticated preview to the clipboard with visible feedback', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    mockClipboard(writeText);
    const client = makeClient();
    render(<TaskDetailSheet isOpen taskId="t1" client={client} onClose={vi.fn()} />);

    fireEvent.click(await screen.findByTestId('task-artifact-a1'));
    await screen.findByTestId('artifact-content');

    fireEvent.click(screen.getByTestId('artifact-copy'));

    expect(writeText).toHaveBeenCalledWith('# Report\n\nAll systems nominal.');
    expect(await screen.findByTestId('artifact-copy-status')).toHaveTextContent(
      /copied to clipboard/i
    );
    expect(screen.getByTestId('artifact-copy')).toHaveTextContent('Copied');

    // Copy reads the bytes already fetched through the authenticated client.
    expect(client.getTaskArtifact).toHaveBeenCalledWith('t1', 'a1');
    expect(client.artifactUrl).not.toHaveBeenCalled();
  });

  it('keeps the preview and download attempt when the clipboard is denied', async () => {
    const writeText = vi.fn().mockRejectedValue(new Error('clipboard denied'));
    mockClipboard(writeText);
    const client = makeClient();
    render(<TaskDetailSheet isOpen taskId="t1" client={client} onClose={vi.fn()} />);

    fireEvent.click(await screen.findByTestId('task-artifact-a1'));
    await screen.findByTestId('artifact-content');

    fireEvent.click(screen.getByTestId('artifact-copy'));

    expect(await screen.findByTestId('artifact-copy-status')).toHaveTextContent(
      /could not copy/i
    );
    expect(screen.getByTestId('artifact-copy')).toHaveTextContent('Copy markdown');

    // The failure is surfaced, never thrown: the markdown stays readable and
    // the blob download link is still available as a secondary attempt.
    expect(screen.getByTestId('artifact-content')).toHaveTextContent(
      'All systems nominal.'
    );
    expect(screen.getByTestId('artifact-download')).toHaveAttribute(
      'href',
      'blob:artifact-preview'
    );
  });

  it('revokes the artifact blob URL when the sheet closes', async () => {
    const client = makeClient();
    const onClose = vi.fn();
    const { rerender } = render(
      <TaskDetailSheet isOpen taskId="t1" client={client} onClose={onClose} />
    );

    fireEvent.click(await screen.findByTestId('task-artifact-a1'));
    await screen.findByTestId('artifact-content');
    expect(createObjectURL).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByTestId('task-detail-footer-close'));
    expect(onClose).toHaveBeenCalled();

    rerender(<TaskDetailSheet isOpen={false} taskId="t1" client={client} onClose={onClose} />);
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:artifact-preview');
  });

  it('shows a compact usage line from the stored detail usage', async () => {
    const client = makeClient();
    (client.getTask as ReturnType<typeof vi.fn>).mockResolvedValue(
      taskDetail({
        usage: {
          prompt_tokens: 1383,
          completion_tokens: 384,
          cost: 0.0012,
          turns: 2,
          tool_calls: 2,
        },
      })
    );
    render(<TaskDetailSheet isOpen taskId="t1" client={client} onClose={vi.fn()} />);

    const usage = await screen.findByTestId('task-detail-usage');
    expect(usage).toHaveTextContent('1,383 in');
    expect(usage).toHaveTextContent('384 out');
    expect(usage).toHaveTextContent('2 turns');
    expect(usage).toHaveTextContent('$0.0012');
  });

  it('cancels queued or running work, then refreshes the list and detail', async () => {
    const client = makeClient();
    const running = taskDetail({ status: 'running', result: null });
    (client.getTask as ReturnType<typeof vi.fn>)
      .mockResolvedValueOnce(running)
      .mockResolvedValueOnce(taskDetail({ status: 'cancelled' }));
    const onChanged = vi.fn();
    render(
      <TaskDetailSheet
        isOpen
        taskId="t1"
        client={client}
        onClose={vi.fn()}
        onChanged={onChanged}
      />
    );

    fireEvent.click(await screen.findByTestId('task-cancel-btn'));

    await waitFor(() =>
      expect(client.cancelTask).toHaveBeenCalledWith('t1')
    );
    expect(onChanged).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(client.getTask).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(screen.getByTestId('task-detail-status')).toHaveTextContent('Cancelled')
    );
  });

  it('does not offer cancel for a finished task', async () => {
    const client = makeClient();
    render(<TaskDetailSheet isOpen taskId="t1" client={client} onClose={vi.fn()} />);

    await screen.findByTestId('task-detail-result');
    expect(screen.queryByTestId('task-cancel-btn')).toBeNull();
  });

  it('closes from the close button, backdrop, and Escape', async () => {
    const client = makeClient();
    const onClose = vi.fn();
    render(<TaskDetailSheet isOpen taskId="t1" client={client} onClose={onClose} />);

    fireEvent.click(await screen.findByTestId('task-detail-close'));
    expect(onClose).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByTestId('task-detail-overlay'));
    expect(onClose).toHaveBeenCalledTimes(2);

    fireEvent.keyDown(screen.getByTestId('task-detail-sheet'), { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(3);
  });

  it('shows a detail error without dropping the summary the list already had', async () => {
    const client = makeClient();
    (client.getTask as ReturnType<typeof vi.fn>).mockRejectedValue(
      new Error('task detail offline')
    );
    render(
      <TaskDetailSheet isOpen taskId="t1" summary={summary} client={client} onClose={vi.fn()} />
    );

    expect(await screen.findByTestId('task-detail-error')).toHaveTextContent(
      /task detail offline/i
    );
    expect(screen.getByTestId('task-detail-goal')).toHaveTextContent(
      'Check system health and write a report'
    );
  });

  it('stays mobile-first at phone width without right-edge clipping', async () => {
    const client = makeClient();
    render(<TaskDetailSheet isOpen taskId="t1" client={client} onClose={vi.fn()} />);

    const sheet = await screen.findByTestId('task-detail-sheet');
    expect(sheet).toHaveClass('max-w-full', 'min-w-0', 'overflow-hidden');
    expect(screen.getByTestId('task-detail-body')).toHaveClass(
      'overflow-y-auto',
      'overflow-x-hidden'
    );
  });
});

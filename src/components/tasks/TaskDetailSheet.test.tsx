import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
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

  it('lists artifacts and shows markdown content in a pre with a download link', async () => {
    const client = makeClient();
    render(<TaskDetailSheet isOpen taskId="t1" client={client} onClose={vi.fn()} />);

    fireEvent.click(await screen.findByTestId('task-artifact-a1'));

    await waitFor(() =>
      expect(client.getTaskArtifact).toHaveBeenCalledWith('t1', 'a1')
    );
    expect(await screen.findByTestId('artifact-content')).toHaveTextContent(
      'All systems nominal.'
    );
    const download = screen.getByTestId('artifact-download');
    expect(download).toHaveAttribute('href', 'http://core/v1/tasks/t1/artifacts/a1');
    expect(download).toHaveAttribute('download', 'report.md');
    expect(screen.getByTestId('task-artifact-a2')).toHaveTextContent('notes.md');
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

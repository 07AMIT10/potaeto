import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { WorkDetail } from './WorkDetail';
import type { Bookmark, WorkDetail as WorkDetailData } from '@/modules/library/lib/types';

function detail(overrides: Partial<WorkDetailData> = {}): WorkDetailData {
  return {
    id: 'w1',
    title: 'The Long Book',
    author: 'A Writer',
    narrator: 'A Reader',
    language: 'en',
    description: 'A very long story.',
    source: 'librivox',
    totalSeconds: 43440,
    chapterCount: 2,
    status: 'ready',
    updatedAt: null,
    coverUrl: null,
    assetId: 'a1',
    variants: { m4b: true, hls: true },
    chapters: [
      {
        id: 'c1',
        chapterNo: 1,
        title: 'Opening',
        startSeconds: 0,
        endSeconds: 1800,
        durationSeconds: 1800,
      },
      {
        id: 'c2',
        chapterNo: 2,
        title: 'Middle',
        startSeconds: 1800,
        endSeconds: 3723,
        durationSeconds: 1923,
      },
    ],
    progress: {
      workId: 'w1',
      chapterId: 'c2',
      assetId: 'a1',
      positionSeconds: 3723,
      durationSeconds: 43440,
      finished: false,
      updatedAt: '2026-11-21T00:00:00Z',
    },
    recordings: [],
    ...overrides,
  };
}

afterEach(cleanup);

describe('WorkDetail', () => {
  it('shows a loading state', () => {
    render(<WorkDetail work={null} loading />);
    expect(screen.getByLabelText('Loading book')).toHaveAttribute('aria-busy', 'true');
  });

  it('shows an error state and retries', () => {
    const onRetry = vi.fn();
    render(<WorkDetail work={null} error="work_not_found" onRetry={onRetry} />);
    expect(screen.getByRole('alert')).toBeInTheDocument();
    expect(screen.getByText('work_not_found')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(onRetry).toHaveBeenCalled();
  });

  it('shows an empty state when no id was supplied', () => {
    render(<WorkDetail work={null} />);
    expect(screen.getByText('No book selected')).toBeInTheDocument();
  });

  it('renders metadata, variants, progress, and the resume label', () => {
    render(<WorkDetail work={detail()} onPlay={vi.fn()} />);

    expect(screen.getByRole('heading', { name: 'The Long Book' })).toBeInTheDocument();
    expect(screen.getByText(/A Writer · Narrated by A Reader/)).toBeInTheDocument();
    expect(screen.getByText('HLS')).toBeInTheDocument();
    expect(screen.getByText('M4B')).toBeInTheDocument();
    expect(screen.getByText('12 hr 4 min')).toBeInTheDocument();
    expect(screen.getByRole('progressbar', { name: 'Listening progress' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Resume at 1:02:03' })).toBeInTheDocument();
    expect(screen.getByText('A very long story.')).toBeInTheDocument();
  });

  it('calls onPlay to resume, restart, or jump to a chapter', () => {
    const onPlay = vi.fn();
    render(<WorkDetail work={detail()} onPlay={onPlay} />);

    fireEvent.click(screen.getByRole('button', { name: 'Resume at 1:02:03' }));
    expect(onPlay).toHaveBeenLastCalledWith(undefined);

    fireEvent.click(screen.getByRole('button', { name: 'From the beginning' }));
    expect(onPlay).toHaveBeenLastCalledWith({ positionSeconds: 0 });

    fireEvent.click(screen.getByRole('button', { name: /Middle/ }));
    expect(onPlay).toHaveBeenLastCalledWith({
      chapterId: 'c2',
      assetId: null,
      positionSeconds: 1800,
    });
  });

  it('starts chapter-per-file books on the chapter asset and shows the current chapter', () => {
    const onPlay = vi.fn();
    const multi = detail({
      assetId: 'a1',
      chapters: [
        {
          id: 'c1',
          chapterNo: 1,
          title: 'Opening',
          startSeconds: 0,
          endSeconds: 1800,
          durationSeconds: 1800,
          assetId: 'a1',
        },
        {
          id: 'c2',
          chapterNo: 2,
          title: 'Middle',
          startSeconds: 0,
          endSeconds: 1923,
          durationSeconds: 1923,
          assetId: 'a2',
        },
      ],
    });
    render(<WorkDetail work={multi} onPlay={onPlay} currentChapterIndex={1} />);

    expect(screen.getByText(/Now playing · 2\. Middle/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Middle/ })).toHaveAttribute(
      'aria-current',
      'true',
    );

    fireEvent.click(screen.getByRole('button', { name: /Middle/ }));
    expect(onPlay).toHaveBeenLastCalledWith({
      chapterId: 'c2',
      assetId: 'a2',
      positionSeconds: 0,
    });
  });

  it('labels a finished book and restarts from zero', () => {
    const onPlay = vi.fn();
    const finished = detail({
      progress: {
        workId: 'w1',
        chapterId: null,
        assetId: 'a1',
        positionSeconds: 43440,
        durationSeconds: 43440,
        finished: true,
        updatedAt: null,
      },
    });
    render(<WorkDetail work={finished} onPlay={onPlay} />);

    fireEvent.click(screen.getByRole('button', { name: 'Finished' }));
    expect(onPlay).toHaveBeenCalledWith({ positionSeconds: 0 });
  });

  it('disables playback while the player is unavailable', () => {
    render(<WorkDetail work={detail()} onPlay={vi.fn()} playerAvailable={false} />);
    expect(screen.getByRole('button', { name: 'Resume at 1:02:03' })).toBeDisabled();
    expect(screen.getByText(/player is still loading/)).toBeInTheDocument();
  });

  it('shows a chapter list with clock positions', () => {
    render(<WorkDetail work={detail()} onPlay={vi.fn()} />);
    expect(screen.getByText('Opening')).toBeInTheDocument();
    expect(screen.getByText(/0:00 · 30 min/)).toBeInTheDocument();
    expect(screen.getByText(/30:00 · 32 min/)).toBeInTheDocument();
  });

  it('toggles bookmarks and supports add/play/delete', () => {
    const onPlay = vi.fn();
    const onAddBookmark = vi.fn();
    const onDeleteBookmark = vi.fn();
    const bookmarks: Bookmark[] = [
      {
        id: 'b1',
        workId: 'w1',
        chapterId: null,
        assetId: 'a1',
        positionSeconds: 125,
        label: 'Interesting bit',
        note: null,
        createdAt: null,
      },
    ];
    render(
      <WorkDetail
        work={detail()}
        onPlay={onPlay}
        bookmarks={bookmarks}
        onAddBookmark={onAddBookmark}
        onDeleteBookmark={onDeleteBookmark}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Bookmarks/ }));
    expect(screen.getByText('Interesting bit')).toBeInTheDocument();
    expect(screen.getByText('2:05')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Bookmark this spot' }));
    expect(onAddBookmark).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: 'Play' }));
    expect(onPlay).toHaveBeenCalledWith({
      chapterId: undefined,
      assetId: 'a1',
      positionSeconds: 125,
    });

    fireEvent.click(screen.getByRole('button', { name: 'Delete bookmark at 2:05' }));
    expect(onDeleteBookmark).toHaveBeenCalledWith('b1');
  });
});

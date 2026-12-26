import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { UploadForm } from './UploadForm';
import type { LibraryApi } from '@/modules/library/lib/api';

const uploadBook = vi.fn();
const api = { uploadBook } as unknown as LibraryApi;

function audioFile(name = 'My Book.m4b'): File {
  return new File(['audio-bytes'], name, { type: 'audio/mp4' });
}

beforeEach(() => {
  uploadBook.mockReset();
});

afterEach(cleanup);

describe('UploadForm', () => {
  it('keeps the submit disabled until a file is chosen', () => {
    render(<UploadForm api={api} />);
    expect(screen.getByRole('button', { name: 'Upload book' })).toBeDisabled();
  });

  it('derives a title from the filename and uploads title/author', async () => {
    uploadBook.mockResolvedValue({ id: 'imp1', kind: 'upload', status: 'queued' });
    const onQueued = vi.fn();
    render(<UploadForm api={api} onQueued={onQueued} />);

    fireEvent.change(screen.getByLabelText('Audio file'), {
      target: { files: [audioFile()] },
    });
    expect(screen.getByLabelText('Title')).toHaveValue('My Book');

    fireEvent.change(screen.getByLabelText('Author'), { target: { value: 'A Writer' } });
    fireEvent.click(screen.getByRole('button', { name: 'Upload book' }));

    await waitFor(() =>
      expect(uploadBook).toHaveBeenCalledWith(
        expect.objectContaining({ title: 'My Book', author: 'A Writer' }),
      ),
    );
    expect(await screen.findByText(/Uploaded “My Book”/)).toBeInTheDocument();
    expect(onQueued).toHaveBeenCalled();
  });

  it('keeps an explicit title the listener typed', async () => {
    uploadBook.mockResolvedValue({ id: 'imp2', kind: 'upload', status: 'queued' });
    render(<UploadForm api={api} />);

    fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Custom Title' } });
    fireEvent.change(screen.getByLabelText('Audio file'), {
      target: { files: [audioFile('ignored.mp3')] },
    });

    expect(screen.getByLabelText('Title')).toHaveValue('Custom Title');
  });

  it('shows an upload error', async () => {
    uploadBook.mockRejectedValue(new Error('too_large'));
    render(<UploadForm api={api} />);

    fireEvent.change(screen.getByLabelText('Audio file'), {
      target: { files: [audioFile()] },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Upload book' }));

    expect(await screen.findByText('too_large')).toBeInTheDocument();
  });
});

import { describe, it, expect } from 'vitest';
import {
  isSupportedImageFile,
  readFileAsDataUrl,
  stripDataUrlPrefix,
} from './image';

describe('vision image helpers', () => {
  it('accepts only image MIME types', () => {
    expect(isSupportedImageFile(new File(['x'], 'a.png', { type: 'image/png' }))).toBe(
      true,
    );
    expect(
      isSupportedImageFile(new File(['x'], 'a.txt', { type: 'text/plain' })),
    ).toBe(false);
    expect(isSupportedImageFile(new File(['x'], 'no-type'))).toBe(false);
  });

  it('strips data URL prefixes and leaves bare base64 alone', () => {
    expect(stripDataUrlPrefix('data:image/png;base64,QUJD')).toBe('QUJD');
    expect(stripDataUrlPrefix('QUJD')).toBe('QUJD');
  });

  it('reads a file as a data URL', async () => {
    const file = new File(['hello'], 'hello.txt', { type: 'text/plain' });
    const dataUrl = await readFileAsDataUrl(file);
    expect(dataUrl.startsWith('data:text/plain;base64,')).toBe(true);
  });
});

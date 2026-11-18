import { describe, it, expect, vi, afterEach } from 'vitest';
import {
  MAX_UPLOAD_BYTES,
  MAX_UPLOAD_DIMENSION,
  UPLOAD_JPEG_QUALITY,
  fitWithinDimension,
  isSupportedImageFile,
  prepareImageForUpload,
  readFileAsDataUrl,
  stripDataUrlPrefix,
} from './image';

type CanvasSpy = {
  drawImage: ReturnType<typeof vi.fn>;
  width: number;
  height: number;
};

function installCanvasMock(dataUrl = 'data:image/jpeg;base64,U0NBTEVE') {
  const drawImage = vi.fn();
  const calls: CanvasSpy[] = [];
  const toDataURL = vi.fn(function (this: HTMLCanvasElement) {
    calls.push({ drawImage, width: this.width, height: this.height });
    return dataUrl;
  });
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({
    drawImage,
  } as unknown as CanvasRenderingContext2D);
  vi.spyOn(HTMLCanvasElement.prototype, 'toDataURL').mockImplementation(toDataURL);
  return { drawImage, calls, toDataURL };
}

function makeBitmap(width: number, height: number) {
  return {
    width,
    height,
    close: vi.fn(),
  } as unknown as ImageBitmap;
}

function makeImageFile(name = 'photo.jpg') {
  return new File([new Uint8Array([1, 2, 3, 4])], name, { type: 'image/jpeg' });
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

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

  it('exports the upload budget and processing defaults', () => {
    expect(MAX_UPLOAD_BYTES).toBe(8 * 1024 * 1024);
    expect(MAX_UPLOAD_DIMENSION).toBe(1600);
    expect(UPLOAD_JPEG_QUALITY).toBeCloseTo(0.85);
  });

  it('fits dimensions within a square bound without upscaling', () => {
    expect(fitWithinDimension(3200, 1200, 1600)).toEqual({ width: 1600, height: 600 });
    expect(fitWithinDimension(1200, 3200, 1600)).toEqual({ width: 600, height: 1600 });
    expect(fitWithinDimension(800, 400, 1600)).toEqual({ width: 800, height: 400 });
    expect(fitWithinDimension(1600, 1600, 1600)).toEqual({ width: 1600, height: 1600 });
  });
});

describe('prepareImageForUpload', () => {
  it('decodes with a bounded resize hint and downscales before encoding JPEG', async () => {
    const createImageBitmap = vi.fn(async () => makeBitmap(1600, 600));
    vi.stubGlobal('createImageBitmap', createImageBitmap);
    const canvas = installCanvasMock();

    const prepared = await prepareImageForUpload(makeImageFile());

    expect(createImageBitmap).toHaveBeenCalledWith(
      expect.any(File),
      expect.objectContaining({ resizeWidth: MAX_UPLOAD_DIMENSION }),
    );
    expect(canvas.calls).toEqual([
      expect.objectContaining({ width: 1600, height: 600 }),
    ]);
    expect(canvas.toDataURL).toHaveBeenCalledWith('image/jpeg', 0.85);
    expect(prepared).toEqual({
      base64: 'U0NBTEVE',
      width: 1600,
      height: 600,
      mimeType: 'image/jpeg',
    });
    const bitmap = await (createImageBitmap.mock.results[0]!.value as Promise<ImageBitmap>);
    expect((bitmap as unknown as { close: ReturnType<typeof vi.fn> }).close).toHaveBeenCalled();
  });

  it('clamps a portrait decode to the max dimension', async () => {
    const createImageBitmap = vi.fn(async () => makeBitmap(1600, 4267));
    vi.stubGlobal('createImageBitmap', createImageBitmap);
    const canvas = installCanvasMock();

    const prepared = await prepareImageForUpload(makeImageFile());

    expect(prepared.width).toBe(600);
    expect(prepared.height).toBe(1600);
    expect(prepared.width).toBeLessThanOrEqual(MAX_UPLOAD_DIMENSION);
    expect(prepared.height).toBeLessThanOrEqual(MAX_UPLOAD_DIMENSION);
    expect(canvas.drawImage).toHaveBeenCalledWith(
      expect.anything(),
      0,
      0,
      600,
      1600,
    );
  });

  it('rejects unsupported file types before decoding', async () => {
    const createImageBitmap = vi.fn();
    vi.stubGlobal('createImageBitmap', createImageBitmap);

    await expect(
      prepareImageForUpload(new File(['notes'], 'notes.txt', { type: 'text/plain' })),
    ).rejects.toThrow(/choose an image file/i);
    expect(createImageBitmap).not.toHaveBeenCalled();
  });

  it('rejects files above the upload limit', async () => {
    const file = makeImageFile();
    Object.defineProperty(file, 'size', { value: MAX_UPLOAD_BYTES + 1 });

    await expect(prepareImageForUpload(file)).rejects.toThrow(/max 8 MB/i);
  });

  it('rejects undecodable images with a clear error', async () => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockRejectedValue(new Error('bad data')));
    class FailingImage {
      onload: (() => void) | null = null;
      onerror: (() => void) | null = null;
      naturalWidth = 0;
      naturalHeight = 0;
      set src(_value: string) {
        queueMicrotask(() => this.onerror?.());
      }
    }
    vi.stubGlobal('Image', FailingImage);
    vi.stubGlobal('URL', Object.assign(Object.create(URL), {
      createObjectURL: vi.fn(() => 'blob:broken'),
      revokeObjectURL: vi.fn(),
    }));

    await expect(prepareImageForUpload(makeImageFile('broken.png'))).rejects.toThrow(
      /could not decode this image/i,
    );
  });

  it('falls back to FileReader and an image element when createObjectURL is unavailable', async () => {
    vi.stubGlobal('createImageBitmap', undefined);
    class LoadedImage {
      onload: (() => void) | null = null;
      onerror: (() => void) | null = null;
      naturalWidth = 900;
      naturalHeight = 1600;
      set src(_value: string) {
        queueMicrotask(() => this.onload?.());
      }
    }
    vi.stubGlobal('Image', LoadedImage);
    const canvas = installCanvasMock();

    const prepared = await prepareImageForUpload(makeImageFile());

    expect(prepared.width).toBe(900);
    expect(prepared.height).toBe(1600);
    expect(canvas.calls[0]).toEqual(
      expect.objectContaining({ width: 900, height: 1600 }),
    );
  });
});

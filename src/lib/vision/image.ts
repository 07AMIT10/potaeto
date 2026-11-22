/**
 * Image upload helpers for the Vision HUD.
 *
 * Keeps the file-size / MIME checks and the bounded decode path in one place so
 * the component and its tests share the same rules as the core endpoint.
 *
 * Uploads are decoded only when the user asks to analyze. Phone WebViews can
 * run under tight renderer memory limits, so we never hold a multi-MB data URL
 * in React state and we ask the decoder to resize during decode (which also
 * bounds decompression-bomb style images).
 */

export const MAX_UPLOAD_BYTES = 8 * 1024 * 1024;
export const MAX_UPLOAD_DIMENSION = 1600;
export const UPLOAD_JPEG_QUALITY = 0.85;

/**
 * Largest source allowed through a decode path that cannot resize as it
 * decodes. Above this a 24 MP phone photo decodes to ~96 MB of RGBA, which the
 * WebView renderer cannot reliably hold; those images must use the resize hint.
 */
export const MAX_UPLOAD_PIXELS = 24 * 1024 * 1024;

/** Read enough header bytes to cover PNG IHDR and the first JPEG SOF marker. */
const IMAGE_HEADER_BYTES = 256 * 1024;

/** Bounded on-screen preview: small enough that a phone renderer can hold it. */
export const UPLOAD_PREVIEW_MAX_PX = 320;
export const UPLOAD_PREVIEW_JPEG_QUALITY = 0.6;
export const UPLOAD_PREVIEW_MAX_BYTES = 40 * 1024;

/**
 * Largest source we are willing to hand to the preview decoder at all.
 *
 * `createImageBitmap(file, {resizeWidth})` bounds the *output*, but Chromium's
 * JPEG decoder still materialises the full-size bitmap before downscaling. A
 * 48 MP photo therefore costs ~190 MB of transient RGBA inside the WebView
 * renderer for a 320 px thumbnail. The preview is a nicety, so above this
 * (decimal) megapixel budget we show the filename/size tile and never decode;
 * analysis is unaffected because it uploads the file as multipart.
 */
export const MAX_PREVIEW_PIXELS = 24_000_000;

export type UploadPreview =
  | { kind: 'image'; src: string; width: number; height: number }
  | { kind: 'fallback'; reason: 'unsupported' | 'too_large' | 'decode_failed' };

export interface UploadPreviewOptions {
  maxPx?: number;
  quality?: number;
  maxBytes?: number;
  /** Source pixel budget above which the preview is skipped entirely. */
  maxPixels?: number;
}

const UNDECODABLE_MESSAGE = 'Could not decode this image. Try a JPEG or PNG.';

export interface PreparedImage {
  base64: string;
  width: number;
  height: number;
  mimeType: string;
}

export interface PrepareImageOptions {
  maxDimension?: number;
  quality?: number;
}

export function isSupportedImageFile(file: File): boolean {
  return typeof file.type === 'string' && file.type.startsWith('image/');
}

export function stripDataUrlPrefix(dataUrl: string): string {
  return dataUrl.includes(',') ? dataUrl.slice(dataUrl.indexOf(',') + 1) : dataUrl;
}

function readUint32BE(bytes: Uint8Array, offset: number): number {
  return (
    ((bytes[offset] << 24) |
      (bytes[offset + 1] << 16) |
      (bytes[offset + 2] << 8) |
      bytes[offset + 3]) >>>
    0
  );
}

/** JPEG start-of-frame markers carry the real image dimensions. */
function isJpegStartOfFrame(marker: number): boolean {
  return (
    (marker >= 0xc0 && marker <= 0xc3) ||
    (marker >= 0xc5 && marker <= 0xc7) ||
    (marker >= 0xc9 && marker <= 0xcb) ||
    (marker >= 0xcd && marker <= 0xcf)
  );
}

/**
 * Parse image dimensions from a PNG or JPEG header without decoding pixels.
 *
 * Used only to decide whether an unbounded fallback decode is safe. Unknown
 * formats return null; callers must treat that as "do not decode blindly".
 */
export function parseImageDimensions(
  bytes: Uint8Array
): { width: number; height: number } | null {
  if (
    bytes.length >= 24 &&
    bytes[0] === 0x89 &&
    bytes[1] === 0x50 &&
    bytes[2] === 0x4e &&
    bytes[3] === 0x47 &&
    bytes[4] === 0x0d &&
    bytes[5] === 0x0a &&
    bytes[6] === 0x1a &&
    bytes[7] === 0x0a
  ) {
    const width = readUint32BE(bytes, 16);
    const height = readUint32BE(bytes, 20);
    return width > 0 && height > 0 ? { width, height } : null;
  }

  if (bytes.length < 4 || bytes[0] !== 0xff || bytes[1] !== 0xd8) return null;

  let offset = 2;
  while (offset + 3 < bytes.length) {
    if (bytes[offset] !== 0xff) {
      offset += 1;
      continue;
    }
    const marker = bytes[offset + 1];
    // Fill bytes and standalone markers carry no length field.
    if (marker === 0xff || marker === 0x01 || (marker >= 0xd0 && marker <= 0xd8)) {
      offset += 2;
      continue;
    }
    if (marker === 0xd9 || marker === 0xda) break;
    const segmentLength = (bytes[offset + 2] << 8) | bytes[offset + 3];
    if (segmentLength < 2 || offset + 2 + segmentLength > bytes.length) break;
    if (isJpegStartOfFrame(marker)) {
      if (segmentLength < 7 || offset + 8 >= bytes.length) return null;
      const height = (bytes[offset + 5] << 8) | bytes[offset + 6];
      const width = (bytes[offset + 7] << 8) | bytes[offset + 8];
      return width > 0 && height > 0 ? { width, height } : null;
    }
    offset += 2 + segmentLength;
  }

  return null;
}

/** Read just enough of a file to parse its PNG/JPEG dimensions. */
export async function readImageDimensions(
  file: Blob
): Promise<{ width: number; height: number } | null> {
  try {
    const header = file.slice(0, IMAGE_HEADER_BYTES);
    if (typeof header.arrayBuffer !== 'function') return null;
    return parseImageDimensions(new Uint8Array(await header.arrayBuffer()));
  } catch {
    return null;
  }
}

/** Human-readable size for the filename preview tile. */
export function formatFileSize(bytes: number): string {
  if (bytes < 1024 * 1024) {
    return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  }
  return `${(bytes / 1048576).toFixed(1)} MB`;
}

export function readFileAsDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    if (typeof FileReader === 'undefined') {
      reject(new Error('File reading is not supported in this environment'));
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === 'string') {
        resolve(reader.result);
      } else {
        reject(new Error('Could not read image file'));
      }
    };
    reader.onerror = () => reject(reader.error ?? new Error('Could not read image file'));
    reader.readAsDataURL(file);
  });
}

/** Fit an image within a square bound while never upscaling. */
export function fitWithinDimension(
  width: number,
  height: number,
  maxDimension: number,
): { width: number; height: number } {
  if (
    !Number.isFinite(width) ||
    !Number.isFinite(height) ||
    width <= 0 ||
    height <= 0 ||
    maxDimension <= 0
  ) {
    throw new Error(UNDECODABLE_MESSAGE);
  }
  const scale = Math.min(1, maxDimension / Math.max(width, height));
  return {
    width: Math.max(1, Math.round(width * scale)),
    height: Math.max(1, Math.round(height * scale)),
  };
}

interface DecodedImage {
  source: CanvasImageSource;
  width: number;
  height: number;
  release: () => void;
}

function hasCreateObjectURL(): boolean {
  return typeof URL !== 'undefined' && typeof URL.createObjectURL === 'function';
}

function safeRevoke(url: string): void {
  try {
    if (hasCreateObjectURL() && typeof URL.revokeObjectURL === 'function') {
      URL.revokeObjectURL(url);
    }
  } catch {
    // Revoking is best-effort; a failed revoke must not break the upload.
  }
}

function loadImageElement(src: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    if (typeof Image === 'undefined') {
      reject(new Error(UNDECODABLE_MESSAGE));
      return;
    }
    const image = new Image();
    image.onload = () => resolve(image);
    image.onerror = () => reject(new Error(UNDECODABLE_MESSAGE));
    image.src = src;
  });
}

/**
 * Decode with createImageBitmap, asking the decoder to resize as it decodes.
 * That keeps peak memory proportional to the bounded target instead of the
 * source (a tiny compressed PNG can still decode to hundreds of MB).
 *
 * Some Android WebViews reject the resize hint. For those we may retry a plain
 * decode, but only when the file header proves the pixel count is small enough
 * to be safe. Unknown headers are refused rather than decoded blindly.
 */
async function decodeWithBitmap(
  file: File,
  maxDimension: number,
): Promise<DecodedImage | 'refused' | null> {
  if (typeof createImageBitmap !== 'function') return null;

  let bitmap: ImageBitmap | null = null;
  try {
    bitmap = await createImageBitmap(file, {
      resizeWidth: maxDimension,
      resizeQuality: 'high',
    });
  } catch {
    const dimensions = await readImageDimensions(file);
    if (!dimensions) return 'refused';
    if (dimensions.width * dimensions.height > MAX_UPLOAD_PIXELS) return 'refused';
    try {
      bitmap = await createImageBitmap(file);
    } catch {
      return null;
    }
  }

  if (!bitmap) return null;

  return {
    source: bitmap,
    width: bitmap.width,
    height: bitmap.height,
    release: () => {
      try {
        bitmap?.close();
      } catch {
        // Ignore a double close.
      }
    },
  };
}

/**
 * Decode through an <img> element. Uses an object URL when available, otherwise
 * falls back to FileReader data URLs. This path cannot ask the browser to
 * resize during decode, so it is only a compatibility fallback.
 */
async function decodeWithImageElement(file: File): Promise<DecodedImage | null> {
  // This path decodes the full source. Refuse known huge images even when
  // createImageBitmap is unavailable.
  const dimensions = await readImageDimensions(file);
  if (
    dimensions &&
    dimensions.width * dimensions.height > MAX_UPLOAD_PIXELS
  ) {
    return null;
  }

  if (hasCreateObjectURL()) {
    let url: string | null = null;
    try {
      url = URL.createObjectURL(file);
      const image = await loadImageElement(url);
      if (!image.naturalWidth || !image.naturalHeight) {
        throw new Error(UNDECODABLE_MESSAGE);
      }
      const objectUrl = url;
      return {
        source: image,
        width: image.naturalWidth,
        height: image.naturalHeight,
        release: () => safeRevoke(objectUrl),
      };
    } catch {
      if (url) safeRevoke(url);
      return null;
    }
  }

  try {
    const dataUrl = await readFileAsDataUrl(file);
    const image = await loadImageElement(dataUrl);
    if (!image.naturalWidth || !image.naturalHeight) return null;
    return {
      source: image,
      width: image.naturalWidth,
      height: image.naturalHeight,
      release: () => {},
    };
  } catch {
    return null;
  }
}

/**
 * Build a cheap preview for the picker result: a 320 px JPEG thumbnail, or a
 * filename tile when the image is too large to decode safely, the WebView
 * cannot resize during decode, or the encoded thumbnail is still too large.
 *
 * This path never decodes the full-resolution source. A plain single-argument
 * `createImageBitmap(file)` or `<img>` decode on a 48 MP photo is exactly the
 * spike the renderer cannot survive, so unsupported resize means "no preview",
 * not "decode it anyway". The same reasoning applies before we call the
 * decoder at all: when the header already says the source is enormous, the
 * decode itself is the spike, so we skip it and keep the filename tile.
 */
export async function createUploadPreview(
  file: File,
  options: UploadPreviewOptions = {},
): Promise<UploadPreview> {
  const maxPx = options.maxPx ?? UPLOAD_PREVIEW_MAX_PX;
  const quality = options.quality ?? UPLOAD_PREVIEW_JPEG_QUALITY;
  const maxBytes = options.maxBytes ?? UPLOAD_PREVIEW_MAX_BYTES;
  const maxPixels = options.maxPixels ?? MAX_PREVIEW_PIXELS;

  if (typeof createImageBitmap !== 'function') {
    return { kind: 'fallback', reason: 'unsupported' };
  }

  // Cheap header read (no pixels). Unknown formats report null and keep the
  // existing behaviour; a known oversized image is never decoded.
  const dimensions = await readImageDimensions(file);
  if (dimensions && dimensions.width * dimensions.height > maxPixels) {
    return { kind: 'fallback', reason: 'too_large' };
  }

  let bitmap: ImageBitmap | null = null;
  let canvas: HTMLCanvasElement | null = null;
  try {
    try {
      bitmap = await createImageBitmap(file, {
        resizeWidth: maxPx,
        resizeQuality: 'low',
      });
    } catch {
      // The WebView rejected the resize hint. Never retry with a full decode.
      return { kind: 'fallback', reason: 'unsupported' };
    }
    if (!bitmap) return { kind: 'fallback', reason: 'unsupported' };
    if (typeof document === 'undefined') {
      return { kind: 'fallback', reason: 'decode_failed' };
    }

    const target = fitWithinDimension(bitmap.width, bitmap.height, maxPx);
    canvas = document.createElement('canvas');
    canvas.width = target.width;
    canvas.height = target.height;
    const context = canvas.getContext('2d');
    if (!context) return { kind: 'fallback', reason: 'decode_failed' };
    context.drawImage(bitmap, 0, 0, target.width, target.height);

    const src = canvas.toDataURL('image/jpeg', quality);
    const bytes = Math.ceil((stripDataUrlPrefix(src).length * 3) / 4);
    if (bytes > maxBytes) return { kind: 'fallback', reason: 'too_large' };

    return { kind: 'image', src, width: target.width, height: target.height };
  } catch {
    return { kind: 'fallback', reason: 'decode_failed' };
  } finally {
    try {
      bitmap?.close();
    } catch {
      // Ignore a double close.
    }
    if (canvas) {
      canvas.width = 0;
      canvas.height = 0;
    }
  }
}

/**
 * Read, downscale, and JPEG-encode an upload on demand (when the user taps
 * Analyze), returning bounded base64 without the data URL prefix.
 */
export async function prepareImageForUpload(
  file: File,
  options: PrepareImageOptions = {},
): Promise<PreparedImage> {
  if (!isSupportedImageFile(file)) {
    throw new Error('Please choose an image file');
  }
  if (file.size > MAX_UPLOAD_BYTES) {
    throw new Error('Image is too large (max 8 MB)');
  }

  const maxDimension = options.maxDimension ?? MAX_UPLOAD_DIMENSION;
  const quality = options.quality ?? UPLOAD_JPEG_QUALITY;

  const decoded =
    (await decodeWithBitmap(file, maxDimension)) ??
    (await decodeWithImageElement(file));
  if (decoded === 'refused' || !decoded) {
    throw new Error(UNDECODABLE_MESSAGE);
  }

  let canvas: HTMLCanvasElement | null = null;
  try {
    const target = fitWithinDimension(decoded.width, decoded.height, maxDimension);
    if (typeof document === 'undefined') {
      throw new Error('Image processing is not supported in this environment');
    }

    canvas = document.createElement('canvas');
    canvas.width = target.width;
    canvas.height = target.height;
    const context = canvas.getContext('2d');
    if (!context) {
      throw new Error('Could not process this image. Try a different photo.');
    }
    context.drawImage(decoded.source, 0, 0, target.width, target.height);

    let dataUrl: string;
    try {
      dataUrl = canvas.toDataURL('image/jpeg', quality);
    } catch {
      throw new Error('Could not process this image. Try a smaller photo.');
    }
    const base64 = stripDataUrlPrefix(dataUrl);
    if (!base64) {
      throw new Error('Could not process this image. Try a different photo.');
    }

    return {
      base64,
      width: target.width,
      height: target.height,
      mimeType: 'image/jpeg',
    };
  } finally {
    decoded.release();
    if (canvas) {
      // Drop the canvas backing store as soon as the encoded bytes are captured.
      canvas.width = 0;
      canvas.height = 0;
    }
  }
}

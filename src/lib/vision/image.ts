/**
 * Image upload helpers for the Vision HUD.
 *
 * Keeps the file-size / MIME checks and FileReader conversion in one place so
 * the component and its tests share the same rules as the core endpoint.
 */

export const MAX_UPLOAD_BYTES = 8 * 1024 * 1024;

export function isSupportedImageFile(file: File): boolean {
  return typeof file.type === 'string' && file.type.startsWith('image/');
}

export function stripDataUrlPrefix(dataUrl: string): string {
  return dataUrl.includes(',') ? dataUrl.slice(dataUrl.indexOf(',') + 1) : dataUrl;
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

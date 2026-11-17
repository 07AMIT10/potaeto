/**
 * Client-Side Perceptual Hashing (dHash) and Static Scene Evaluation.
 *
 * Implements a 64-bit Difference Hash (dHash) on a 64x64 canvas.
 * Computes Hamming distance between consecutive frames to skip redundant
 * AI vision inference when the physical scene is static (Hd < 8).
 */

export const STATIC_SCENE_HAMMING_THRESHOLD = 8;
export const DHASH_CANVAS_SIZE = 64;

/**
 * Converts RGB values to human perception-weighted grayscale luminance.
 */
export function rgbToLuminance(r: number, g: number, b: number): number {
  return 0.299 * r + 0.587 * g + 0.114 * b;
}

/**
 * Computes a 64-bit dHash from an arbitrary width x height grayscale matrix
 * by downsampling into an 8-row x 9-column sampling grid and comparing
 * adjacent horizontal pixels (gray[r][c] > gray[r][c+1]).
 *
 * Returns a 16-character hexadecimal string representing the 64 bits.
 */
export function computeDHashFromGrayscale(
  grayMatrix: number[][],
): string {
  const numRows = grayMatrix.length;
  const numCols = grayMatrix[0]?.length || 0;
  if (numRows === 0 || numCols === 0) {
    return '0000000000000000';
  }

  // Sample into 8 rows x 9 columns
  const sampled: number[][] = [];
  for (let r = 0; r < 8; r++) {
    sampled[r] = [];
    const srcRow = Math.min(Math.floor((r / 8) * numRows), numRows - 1);
    for (let c = 0; c < 9; c++) {
      const srcCol = Math.min(Math.floor((c / 9) * numCols), numCols - 1);
      sampled[r][c] = grayMatrix[srcRow][srcCol];
    }
  }

  // Generate 64 bits: 8 rows * 8 horizontal comparisons
  let binaryStr = '';
  for (let r = 0; r < 8; r++) {
    for (let c = 0; c < 8; c++) {
      binaryStr += sampled[r][c] > sampled[r][c + 1] ? '1' : '0';
    }
  }

  // Convert 64-bit binary to 16-char hex string
  let hexStr = '';
  for (let i = 0; i < 64; i += 4) {
    const nibble = binaryStr.slice(i, i + 4);
    hexStr += parseInt(nibble, 2).toString(16);
  }

  return hexStr.padStart(16, '0');
}

/**
 * Computes 64-bit dHash directly from raw RGBA pixel data (such as ImageData).
 */
export function computeDHashFromPixels(
  data: Uint8ClampedArray | number[],
  width: number,
  height: number
): string {
  if (width <= 0 || height <= 0 || data.length < width * height * 4) {
    return '0000000000000000';
  }

  const grayMatrix: number[][] = [];
  for (let y = 0; y < height; y++) {
    grayMatrix[y] = [];
    for (let x = 0; x < width; x++) {
      const idx = (y * width + x) * 4;
      grayMatrix[y][x] = rgbToLuminance(data[idx], data[idx + 1], data[idx + 2]);
    }
  }

  return computeDHashFromGrayscale(grayMatrix);
}

/**
 * Computes a 64-bit dHash from an HTMLCanvasElement, HTMLVideoElement, or HTMLImageElement
 * by rendering it onto an internal 64x64 canvas.
 */
export function computeDHash(
  source: HTMLCanvasElement | HTMLVideoElement | HTMLImageElement | ImageData
): string {
  if (typeof document === 'undefined') {
    // Non-DOM fallback
    return '0000000000000000';
  }

  if ('data' in source && 'width' in source && 'height' in source) {
    return computeDHashFromPixels(source.data, source.width, source.height);
  }

  const canvas = document.createElement('canvas');
  canvas.width = DHASH_CANVAS_SIZE;
  canvas.height = DHASH_CANVAS_SIZE;
  const ctx = canvas.getContext('2d');
  if (!ctx) {
    return '0000000000000000';
  }

  try {
    ctx.drawImage(source as CanvasImageSource, 0, 0, DHASH_CANVAS_SIZE, DHASH_CANVAS_SIZE);
    const imgData = ctx.getImageData(0, 0, DHASH_CANVAS_SIZE, DHASH_CANVAS_SIZE);
    return computeDHashFromPixels(imgData.data, DHASH_CANVAS_SIZE, DHASH_CANVAS_SIZE);
  } catch (err) {
    console.warn('Perceptual hash computation failed:', err);
    return '0000000000000000';
  }
}

/**
 * Calculates the Hamming distance (number of bit differences) between two 64-bit hex hashes.
 */
export function hammingDistance(hashA: string, hashB: string): number {
  const cleanA = hashA.trim().toLowerCase();
  const cleanB = hashB.trim().toLowerCase();
  const len = Math.max(cleanA.length, cleanB.length);

  const padA = cleanA.padStart(len, '0');
  const padB = cleanB.padStart(len, '0');

  let distance = 0;
  for (let i = 0; i < len; i++) {
    const valA = parseInt(padA[i], 16);
    const valB = parseInt(padB[i], 16);
    if (isNaN(valA) || isNaN(valB)) {
      if (padA[i] !== padB[i]) distance += 1;
    } else {
      let xor = valA ^ valB;
      while (xor > 0) {
        distance += xor & 1;
        xor >>= 1;
      }
    }
  }

  return distance;
}

/**
 * Determines whether the scene represented by two perceptual hashes is static (Hd < threshold).
 */
export function isSceneStatic(
  hashA: string,
  hashB: string,
  threshold: number = STATIC_SCENE_HAMMING_THRESHOLD
): boolean {
  return hammingDistance(hashA, hashB) < threshold;
}

/**
 * Determines whether vision inference should be skipped based on comparison with previous frame hash.
 */
export function shouldSkipInference(
  previousHash: string | null | undefined,
  currentHash: string,
  threshold: number = STATIC_SCENE_HAMMING_THRESHOLD
): boolean {
  if (!previousHash) return false;
  return isSceneStatic(previousHash, currentHash, threshold);
}

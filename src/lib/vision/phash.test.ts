import { describe, it, expect } from 'vitest';
import {
  computeDHashFromPixels,
  hammingDistance,
  isSceneStatic,
  shouldSkipInference,
  rgbToLuminance,
} from './phash';

describe('Perceptual Hashing (dHash)', () => {
  it('calculates human-perception luminance correctly', () => {
    // Pure white
    expect(rgbToLuminance(255, 255, 255)).toBeCloseTo(255, 0);
    // Pure black
    expect(rgbToLuminance(0, 0, 0)).toBe(0);
    // Green is weighted most heavily
    expect(rgbToLuminance(0, 255, 0)).toBeGreaterThan(rgbToLuminance(255, 0, 0));
    expect(rgbToLuminance(255, 0, 0)).toBeGreaterThan(rgbToLuminance(0, 0, 255));
  });

  it('produces a 16-character hexadecimal dHash from pixels', () => {
    const width = 16;
    const height = 16;
    const pixels = new Uint8ClampedArray(width * height * 4);
    // Fill with gradient
    for (let y = 0; y < height; y++) {
      for (let x = 0; x < width; x++) {
        const idx = (y * width + x) * 4;
        const val = (x / width) * 255;
        pixels[idx] = val;
        pixels[idx + 1] = val;
        pixels[idx + 2] = val;
        pixels[idx + 3] = 255;
      }
    }

    const hash = computeDHashFromPixels(pixels, width, height);
    expect(hash).toHaveLength(16);
    expect(/^[0-9a-f]+$/i.test(hash)).toBe(true);
  });

  it('computes identical hashes for identical images (Hd = 0)', () => {
    const width = 8;
    const height = 8;
    const pixelsA = new Uint8ClampedArray(width * height * 4);
    const pixelsB = new Uint8ClampedArray(width * height * 4);

    for (let i = 0; i < pixelsA.length; i += 4) {
      pixelsA[i] = 120;
      pixelsA[i + 1] = 150;
      pixelsA[i + 2] = 200;
      pixelsA[i + 3] = 255;

      pixelsB[i] = 120;
      pixelsB[i + 1] = 150;
      pixelsB[i + 2] = 200;
      pixelsB[i + 3] = 255;
    }

    const hashA = computeDHashFromPixels(pixelsA, width, height);
    const hashB = computeDHashFromPixels(pixelsB, width, height);

    expect(hashA).toBe(hashB);
    expect(hammingDistance(hashA, hashB)).toBe(0);
    expect(isSceneStatic(hashA, hashB)).toBe(true);
  });

  it('calculates Hamming distance accurately across known hex strings', () => {
    // Same hash
    expect(hammingDistance('0000000000000000', '0000000000000000')).toBe(0);
    // 1 bit difference: 0 vs 1
    expect(hammingDistance('0000000000000000', '0000000000000001')).toBe(1);
    // 4 bits difference: 0 vs f (1111)
    expect(hammingDistance('0000000000000000', '000000000000000f')).toBe(4);
    // 8 bits difference: 00 vs ff
    expect(hammingDistance('0000000000000000', '00000000000000ff')).toBe(8);
  });

  it('detects static scene when Hamming distance is below threshold (< 8)', () => {
    const hash1 = 'a1b2c3d4e5f60718';
    // 3 bits flipped
    const hash2 = 'a1b2c3d4e5f6071b'; // 8 (1000) vs b (1011) -> 2 bits
    expect(hammingDistance(hash1, hash2)).toBe(2);
    expect(isSceneStatic(hash1, hash2, 8)).toBe(true);
  });

  it('detects dynamic scene when Hamming distance meets or exceeds threshold (>= 8)', () => {
    const hash1 = '0000000000000000';
    const hash2 = 'ffff000000000000'; // 16 bits different
    expect(hammingDistance(hash1, hash2)).toBe(16);
    expect(isSceneStatic(hash1, hash2, 8)).toBe(false);
  });

  it('evaluates shouldSkipInference correctly', () => {
    const hashA = '1234567890abcdef';
    const hashSimilar = '1234567890abcdee'; // 1 bit different
    const hashDifferent = 'fedcba0987654321'; // many bits different

    // First frame (no previous hash): should NOT skip
    expect(shouldSkipInference(null, hashA)).toBe(false);
    expect(shouldSkipInference(undefined, hashA)).toBe(false);

    // Static frame (small delta): should skip inference!
    expect(shouldSkipInference(hashA, hashSimilar)).toBe(true);

    // Motion/scene change: should NOT skip inference
    expect(shouldSkipInference(hashA, hashDifferent)).toBe(false);
  });
});

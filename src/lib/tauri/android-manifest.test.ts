import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';

/**
 * The Vision HUD asks the Android camera runtime permission. Play/Android
 * silently denies it when the manifest never declares CAMERA, so this pins the
 * shipped manifest rather than trusting a generated file nobody diffs.
 */
const MANIFEST_PATH = join(
  process.cwd(),
  'src-tauri/gen/android/app/src/main/AndroidManifest.xml',
);

function stripComments(xml: string): string {
  return xml.replace(/<!--[\s\S]*?-->/g, '');
}

function parseAttributes(tag: string): Record<string, string> {
  const attributes: Record<string, string> = {};
  for (const match of tag.matchAll(/([\w:.-]+)\s*=\s*"([^"]*)"/g)) {
    attributes[match[1]] = match[2];
  }
  return attributes;
}

function readManifestTags(): string[] {
  const xml = stripComments(readFileSync(MANIFEST_PATH, 'utf8'));
  return xml.match(/<[a-zA-Z][^>]*>/g) ?? [];
}

describe('Android manifest', () => {
  const tags = readManifestTags();
  const permissions = tags
    .filter((tag) => tag.startsWith('<uses-permission'))
    .map(parseAttributes)
    .map((attrs) => attrs['android:name']);
  const features = tags
    .filter((tag) => tag.startsWith('<uses-feature'))
    .map(parseAttributes);
  const application = tags
    .filter((tag) => tag.startsWith('<application'))
    .map(parseAttributes)[0];

  it('declares the camera permission the Vision HUD requests', () => {
    expect(permissions).toContain('android.permission.CAMERA');
    // Existing capabilities must survive the addition.
    expect(permissions).toEqual(
      expect.arrayContaining([
        'android.permission.INTERNET',
        'android.permission.RECORD_AUDIO',
        'android.permission.POST_NOTIFICATIONS',
        'android.permission.MODIFY_AUDIO_SETTINGS',
      ]),
    );
  });

  it('marks camera hardware as optional so installs are not filtered', () => {
    const camera = features.find((attrs) => attrs['android:name'] === 'android.hardware.camera');
    const autofocus = features.find(
      (attrs) => attrs['android:name'] === 'android.hardware.camera.autofocus',
    );

    expect(camera).toBeDefined();
    expect(autofocus).toBeDefined();
    expect(camera?.['android:required']).toBe('false');
    expect(autofocus?.['android:required']).toBe('false');
  });

  it('keeps TV support alongside the camera declarations', () => {
    const leanback = features.find(
      (attrs) => attrs['android:name'] === 'android.software.leanback',
    );
    expect(leanback?.['android:required']).toBe('false');
    expect(tags.join('\n')).toContain(
      '<category android:name="android.intent.category.LEANBACK_LAUNCHER" />',
    );
  });

  it('opts the application into a large heap', () => {
    expect(application).toBeDefined();
    expect(application?.['android:largeHeap']).toBe('true');
  });
});

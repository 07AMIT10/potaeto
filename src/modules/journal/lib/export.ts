/**
 * Vault export for one journal session (spec §11: the core-host-dies migration
 * path — a self-describing bundle that can re-ingest by hash-addressed
 * dedupe).
 *
 * No zip library is a dependency of this app (checked `package.json`), and
 * none is added for this alone. The browser path therefore downloads the
 * manifest JSON plus each segment as separate files, keeping them together
 * by name: `seg-NNN.<ext>` files and one `<sessionId>-manifest.json` whose
 * rows carry each segment's SHA-256 over the exact exported bytes. Segments
 * whose device copy is already gone (backup-cleared) are recorded as
 * `missing` with a null hash — never with invented bytes.
 *
 * On Android the native store (Task 7) already implements this bundle
 * natively (`export_session` → segment files + `manifest.json` in an
 * app-private export directory, reply `{"path": ...}`); `exportNativeSession`
 * delegates to it and the caller surfaces the returned path in the UI.
 */

import {
  isJournalNativeAvailable,
  loadJournalBridge,
  type JournalBridge,
} from '@/modules/journal/native/journal';
import { extensionForMime } from './vault-native';
import { sha256Hex } from './uploader';
import type { JournalSessionRecord } from './types';
import type { JournalVault } from './vault';

/** The vault reads an export needs; satisfied by both vault impls. */
export type VaultExportSource = Pick<JournalVault, 'getSession' | 'getSegmentBlob'>;

/** One segment row of the export manifest. */
export interface VaultExportSegmentManifest {
  seq: number;
  segmentId: string;
  /** Downloaded file name, or `null` when no device copy exists to export. */
  fileName: string | null;
  mime: string;
  /** Exported byte count (0 when missing; the manifest row is the record). */
  bytes: number;
  /** SHA-256 of the exported bytes, or `null` when missing. */
  sha256: string | null;
  startedWallIso: string;
  durationSec?: number;
  /** Present (true) only when the segment could not be read from the vault. */
  missing?: boolean;
}

/** The self-describing export manifest (spec §11). */
export interface VaultExportManifest {
  version: 1;
  exportedAt: string;
  session: {
    id: string;
    deviceId: string;
    capturedAt: string;
    tzOffsetMin: number;
    modality: JournalSessionRecord['modality'];
    promptText: string | null;
    energy1To10: number | null;
    mood1To5: number | null;
    durationSec: number;
    syncState: JournalSessionRecord['syncState'];
    transcriptStatus: JournalSessionRecord['transcriptStatus'];
    entryId: string | null;
    backupVerifiedAt: string | null;
    offloadedAt: string | null;
    syncedSeqs: number[];
    clearedSeqs: number[];
  };
  segments: VaultExportSegmentManifest[];
}

/** One collected segment file ready to download. */
export interface VaultExportSegmentFile {
  seq: number;
  fileName: string;
  blob: Blob;
  sha256: string;
  bytes: number;
  mime: string;
  segmentId: string;
  startedWallIso: string;
}

/** Everything one browser export produces, before any download happens. */
export interface VaultExport {
  manifest: VaultExportManifest;
  manifestFileName: string;
  manifestBlob: Blob;
  segments: VaultExportSegmentFile[];
  missingSeqs: number[];
  session: JournalSessionRecord;
}

export interface ExportDownload {
  fileName: string;
  blob: Blob;
}

/** Sink for one downloaded file; injectable so tests never touch the DOM. */
export type ExportDownloader = (fileName: string, blob: Blob) => void | Promise<void>;

export interface VaultDownloadResult {
  fileNames: string[];
  segmentCount: number;
  missingSeqs: number[];
  manifestFileName: string;
}

/** Device export outcome: a native path, or the browser download set. */
export type ExportSessionResult =
  | { kind: 'native'; path: string }
  | {
      kind: 'browser';
      fileNames: string[];
      segmentCount: number;
      missingSeqs: number[];
    };

function sanitizeForFileName(raw: string): string {
  const cleaned = raw.replace(/[^A-Za-z0-9._-]/g, '_');
  return cleaned || 'session';
}

function manifestSessionSnapshot(session: JournalSessionRecord): VaultExportManifest['session'] {
  return {
    id: session.id,
    deviceId: session.deviceId,
    capturedAt: session.capturedAt,
    tzOffsetMin: session.tzOffsetMin,
    modality: session.modality,
    promptText: session.promptText,
    energy1To10: session.energy1To10,
    mood1To5: session.mood1To5,
    durationSec: session.durationSec,
    syncState: session.syncState,
    transcriptStatus: session.transcriptStatus,
    entryId: session.entryId,
    backupVerifiedAt: session.backupVerifiedAt,
    offloadedAt: session.offloadedAt,
    syncedSeqs: [...session.syncedSeqs],
    clearedSeqs: [...session.clearedSeqs],
  };
}

/**
 * Read one session out of a vault into export files + a manifest whose
 * SHA-256 rows are computed over the exact blobs being exported.
 */
export async function collectVaultExport(
  vault: VaultExportSource,
  sessionId: string,
): Promise<VaultExport> {
  const session = await vault.getSession(sessionId);
  if (!session) {
    throw new Error(`journal session ${sessionId} not found`);
  }
  const ordered = [...session.segments].sort((a, b) => a.seq - b.seq);
  const files: VaultExportSegmentFile[] = [];
  const rows: VaultExportSegmentManifest[] = [];
  const missingSeqs: number[] = [];

  for (const seg of ordered) {
    const duration = seg.durationSec !== undefined ? { durationSec: seg.durationSec } : {};
    const blob = await vault.getSegmentBlob(session.id, seg.seq);
    if (!blob) {
      missingSeqs.push(seg.seq);
      rows.push({
        seq: seg.seq,
        segmentId: seg.segmentId,
        fileName: null,
        mime: seg.mime,
        bytes: 0,
        sha256: null,
        startedWallIso: seg.startedWallIso,
        ...duration,
        missing: true,
      });
      continue;
    }
    const sha256 = await sha256Hex(blob);
    const fileName = `seg-${String(seg.seq).padStart(3, '0')}.${extensionForMime(
      seg.mime || blob.type,
    )}`;
    files.push({
      seq: seg.seq,
      fileName,
      blob,
      sha256,
      bytes: blob.size,
      mime: seg.mime || blob.type,
      segmentId: seg.segmentId,
      startedWallIso: seg.startedWallIso,
    });
    rows.push({
      seq: seg.seq,
      segmentId: seg.segmentId,
      fileName,
      mime: seg.mime || blob.type,
      bytes: blob.size,
      sha256,
      startedWallIso: seg.startedWallIso,
      ...duration,
    });
  }

  const manifest: VaultExportManifest = {
    version: 1,
    exportedAt: new Date().toISOString(),
    session: manifestSessionSnapshot(session),
    segments: rows,
  };
  const manifestFileName = `${sanitizeForFileName(session.id)}-manifest.json`;
  const manifestBlob = new Blob([JSON.stringify(manifest, null, 2)], {
    type: 'application/json',
  });
  return { manifest, manifestFileName, manifestBlob, segments: files, missingSeqs, session };
}

/**
 * Brief contract: the browser manifest as a single downloadable blob.
 * Segment files themselves are downloaded by `downloadVaultExport` (there
 * is no zip dependency to bundle them into one blob).
 */
export async function exportSession(
  vault: VaultExportSource,
  sessionId: string,
): Promise<{ fileName: string; blob: Blob }> {
  const collected = await collectVaultExport(vault, sessionId);
  return { fileName: collected.manifestFileName, blob: collected.manifestBlob };
}

/** Default browser downloader: one anchor click per file. */
export function downloadBlobInBrowser(fileName: string, blob: Blob): void {
  if (typeof document === 'undefined' || typeof URL.createObjectURL !== 'function') {
    throw new Error('journal export: browser downloads are unavailable here');
  }
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = fileName;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  // Revoke after the click has had a chance to start the download.
  globalThis.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/**
 * Download one session's segment files (in seq order) followed by the
 * manifest — the same manifest-last order the sync protocol uses.
 */
export async function downloadVaultExport(
  vault: VaultExportSource,
  sessionId: string,
  opts: { download?: ExportDownloader } = {},
): Promise<VaultDownloadResult> {
  const collected = await collectVaultExport(vault, sessionId);
  const download = opts.download ?? downloadBlobInBrowser;
  const fileNames: string[] = [];
  for (const file of collected.segments) {
    await download(file.fileName, file.blob);
    fileNames.push(file.fileName);
  }
  await download(collected.manifestFileName, collected.manifestBlob);
  fileNames.push(collected.manifestFileName);
  return {
    fileNames,
    segmentCount: collected.segments.length,
    missingSeqs: collected.missingSeqs,
    manifestFileName: collected.manifestFileName,
  };
}

/**
 * Android export via the Task 7 native bridge (`export_session`). Resolves
 * with the user-visible app-private directory holding the bundle; callers
 * surface that path plus copy instructions (movement has no file-export
 * surfacing to follow — see `src/lib/native/movement.ts`).
 */
export async function exportNativeSession(
  sessionId: string,
  loadBridge: () => Promise<JournalBridge> = loadJournalBridge,
): Promise<{ path: string }> {
  const bridge = await loadBridge();
  const result = await bridge.exportSession(sessionId);
  if (!result.path) {
    throw new Error('journal export: native export returned no path');
  }
  return result;
}

export interface ExportForDeviceOptions {
  /** Override native detection (tests); defaults to `isJournalNativeAvailable()`. */
  isNative?: boolean;
  loadBridge?: () => Promise<JournalBridge>;
  download?: ExportDownloader;
}

/** Export on whichever vault this device has: native on Android, downloads in the browser. */
export async function exportSessionForDevice(
  vault: VaultExportSource,
  sessionId: string,
  opts: ExportForDeviceOptions = {},
): Promise<ExportSessionResult> {
  const native = opts.isNative ?? isJournalNativeAvailable();
  if (native) {
    const { path } = await exportNativeSession(sessionId, opts.loadBridge);
    return { kind: 'native', path };
  }
  const result = await downloadVaultExport(vault, sessionId, { download: opts.download });
  return {
    kind: 'browser',
    fileNames: result.fileNames,
    segmentCount: result.segmentCount,
    missingSeqs: result.missingSeqs,
  };
}

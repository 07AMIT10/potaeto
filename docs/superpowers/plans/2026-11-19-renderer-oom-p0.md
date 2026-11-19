# Renderer OOM P0 Hardening Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Cut the Android WebView renderer's peak and steady-state memory with JS-only P0 changes, and replace host-only memory evidence with a host+renderer measurement protocol.

**Architecture:** A shared `useAppVisibility` hook fans visibility/pagehide state out to the vision HUD camera, the mascot loop, and the memory-graph loop. The HUD stops the camera and drops preview surfaces before the system picker and on hide, and previews uploads through a 320 px JPEG thumbnail (or a filename tile) instead of a full-resolution decode. `useGaze` stops its permanent 60 fps full-chat re-render, breadcrumbs/drafts move to `localStorage` with a 10-minute TTL, `[POTAETO_MEM]` markers expose lifecycle points, and a PMF sampler measures host and renderer separately.

**Tech Stack:** Next.js 16 static export, React 19, TypeScript, Tailwind 3, Three.js, Vitest 5 + jsdom + Testing Library, bash + adb.

**Spec:** `docs/superpowers/specs/2026-11-19-residual-hardening-design.md` (Track C)

## Global Constraints

- JS/TS only. Do not modify `src-tauri/`, the Android manifest, Gradle, or native/Wry code.
- No new runtime dependencies.
- No full-resolution preview decode. Preview is a 320 px-side JPEG at quality 0.6, capped at 40 KB; otherwise show a filename/size tile.
- Every `localStorage` access is wrapped in `try/catch`; storage failure must never throw into render, picker launch, or send.
- Breadcrumb and draft TTL are exactly 10 minutes; expired entries are deleted on read.
- Numeric caps are normative and must not be relaxed mid-run:
  - `CAP_RENDERER = min(300 MB, 0.05 × MemTotal)`
  - `CAP_TOTAL = min(650 MB, 0.11 × MemTotal)` (host PMF + renderer PMF)
  - idle creep ≤ `+25 MB` and ≤ `1.10 ×` pre-phase, 60 s after each phase
  - cross-run cold start within `±25 MB` of run 1; slope `< 5 MB/run`
- One pre-change baseline plus two post-fix real-device runs. A 2 GB AVD run only if an AVD already exists; record its absence explicitly.
- Never claim "OOM fixed". The honest claim is bounded footprint measured on host and renderer, with the 300-message phase recorded as a known P1 gap.
- Out of scope: chat history windowing, graph instancing, mascot DPR/MSAA, dynamic splitting, native `onTrimMemory`, renderer-death recovery.
- Privacy: no names, personal emails, hostnames, hardware serials, account IDs, tokens, camera imagery, or chat content in code, docs, CSVs, or commits.
- Run `npx vitest run <path>` per task; `npm test`, `npm run lint`, and `scripts/check-pii.sh` before the final commit.

## Review Focus

Failure modes the spec implies but no line item names; each is pinned by a test in the task that owns the code.

1. **`getUserMedia` resolves after hide/unmount.** The late stream must be stopped, not attached to a dead `<video>` (Task 2).
2. **Picker cancelled without `visibilitychange`.** The camera must resume from the `focus` fallback or the viewfinder stays black (Task 2).
3. **`localStorage` throws** (private mode/quota). Helpers degrade to "no hint" without breaking picker or send (Task 6).
4. **`createImageBitmap` rejects the resize hint.** Preview must show a filename tile, never a plain full-size decode (Task 3).
5. **Repeated hide/show flaps double-start a rAF loop.** One event must produce one transition, and loop start/stop must be idempotent (Tasks 1 and 7).

---

## File Structure

**Create**

| Path | Responsibility |
|---|---|
| `src/lib/perf/mem-markers.ts` + `.test.ts` | `[POTAETO_MEM]` emitter. |
| `src/lib/platform/useAppVisibility.ts` + `.test.ts` | Visibility/pagehide state + transition callback. |
| `src/lib/vision/upload-breadcrumb.ts` + `.test.ts` | Upload-pending breadcrumb, 10-min TTL. |
| `src/lib/chat/draft.ts` + `.test.ts` | Per-conversation composer draft, 10-min TTL. |
| `src/lib/expressions/useGaze.test.ts` | Fake-rAF idle/throttle/hidden tests. |
| `src/app/chat/ChatUIDraft.test.tsx` | Draft restore/expiry/clear integration. |
| `scripts/qa-webview-mem.sh` | Host+renderer PMF sampler, CSV, logcat, caps. |
| `docs/runbooks/renderer-memory-protocol.md` | Baseline/post-fix runbook, phases, caps, claims. |

**Modify**

| Path | Change |
|---|---|
| `src/lib/vision/image.ts` + `.test.ts` | Bounded preview helper and tests. |
| `src/lib/expressions/useGaze.ts` | 15 fps budget, 0.01 idle skip, visibility stop. |
| `src/components/chat/VisionCompanionHUD.tsx` + `.test.tsx` | Lifecycle, thumbnail/tile, track handlers, trim, markers. |
| `src/components/chat/ChatBase.tsx` | `chat:mounted:<n>` marker. |
| `src/app/(app)/chat/[entityId]/ChatUI.tsx` | Draft restore/save/clear. |
| `src/components/avatar/Potato3DCanvas.tsx` | Pause/resume rAF, GL markers. |
| `src/components/memory/MemoryGraphView.tsx` + `.test.tsx` | Pause/resume rAF, node/GL markers. |
| `src/app/chat/ChatUI.test.tsx` | Classic-mode marker assertion. |
| `docs/superpowers/reports/2026-11-19-release-5-recovery-qa.md` | Host-only wording + protocol citation. |

---

### Task 1: `memMark` and `useAppVisibility`

**Files:**
- Create: `src/lib/perf/mem-markers.ts`, `src/lib/perf/mem-markers.test.ts`
- Create: `src/lib/platform/useAppVisibility.ts`, `src/lib/platform/useAppVisibility.test.ts`

**Interfaces:**
- Produces: `memMark(event: string, detail?: string | number): void`
- Produces: `useAppVisibility(onHiddenChange?: (hidden: boolean) => void): { hidden: boolean }`

- [ ] **Step 1: Write the failing marker test**

`src/lib/perf/mem-markers.test.ts`, three tests:
- `prefixes every line with the POTAETO_MEM tag` -> `console.warn` called with `[POTAETO_MEM] vis:hidden`.
- `appends a numeric detail after a colon` -> `[POTAETO_MEM] chat:mounted:12`.
- `never throws when console.warn is unavailable` -> `expect(() => memMark('analyze', 'start')).not.toThrow()`.

- [ ] **Step 2: Run to fail**

`npx vitest run src/lib/perf/mem-markers.test.ts` -> FAIL, unresolved `./mem-markers`.

- [ ] **Step 3: Implement `memMark`**

```ts
export function memMark(event: string, detail?: string | number): void {
  try {
    console.warn(`[POTAETO_MEM] ${event}${detail === undefined ? '' : `:${detail}`}`);
  } catch {
    // A closed console must never break the caller.
  }
}
```

- [ ] **Step 4: Run to pass**

`npx vitest run src/lib/perf/mem-markers.test.ts` -> PASS (3).

- [ ] **Step 5: Write the failing visibility tests**

`src/lib/platform/useAppVisibility.test.ts`. Mock `@/lib/perf/mem-markers` with `vi.hoisted`. Helpers:

```ts
function setVisibility(state: DocumentVisibilityState) {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state });
}
function dispatch(type: 'visibilitychange' | 'pagehide' | 'pageshow') {
  act(() => {
    (type === 'visibilitychange' ? document : window).dispatchEvent(new Event(type));
  });
}
```

Four tests:
- `starts visible and reports hidden after visibilitychange` -> `result.current.hidden === true`; callback last called `true`; `memMark('vis', 'hidden')`.
- `treats pagehide as hidden and pageshow as visible` -> flags flip and markers fire.
- `calls the transition callback exactly once per event` -> two hidden events produce `[[true],[true]]` (no coalescing).
- `removes its listeners on unmount` -> dispatch after unmount leaves callback uncalled.

- [ ] **Step 6: Run to fail**

`npx vitest run src/lib/platform/useAppVisibility.test.ts` -> FAIL, unresolved `./useAppVisibility`.

- [ ] **Step 7: Implement the hook**

`'use client'`. Keep `hidden` in state, callback in a ref updated each render, attach `visibilitychange` on `document`, `pagehide`/`pageshow` on `window`. `apply(next)` calls `memMark('vis', next ? 'hidden' : 'visible')`, `setHidden(next)`, then `callbackRef.current?.(next)`. Return `{ hidden }`. Do **not** call the callback on mount; loop owners install their controls after this effect runs.

- [ ] **Step 8: Run both files**

`npx vitest run src/lib/platform/useAppVisibility.test.ts src/lib/perf/mem-markers.test.ts` -> PASS (7).

- [ ] **Step 9: Commit**

```bash
git add src/lib/perf/mem-markers.ts src/lib/perf/mem-markers.test.ts \
  src/lib/platform/useAppVisibility.ts src/lib/platform/useAppVisibility.test.ts
git commit -m "feat(memory): add visibility hook and POTAETO_MEM markers"
```

---

### Task 2: HUD picker and camera lifecycle

**Files:**
- Modify: `src/components/chat/VisionCompanionHUD.tsx`
- Test: `src/components/chat/VisionCompanionHUD.test.tsx`

**Interfaces:**
- Consumes: `useAppVisibility()`.
- Produces: internal `stopCamera(): void`, a `cameraResumeToken` focus fallback, track `onended`/`onmute` handlers, and `data-testid="hud-camera-status"` with `aria-label={isStreaming ? 'Camera live' : 'Camera off'}`.
- This task still uses the existing `sessionStorage` breadcrumb; Task 6 replaces it.

**Preserve:** one `CameraService` per mount, device selector, late-`getUserMedia` guard, close/unmount cleanup.

- [ ] **Step 1: Extend the test helper**

In `VisionCompanionHUD.test.tsx`, make the mock track testable:

```ts
const track = {
  stop: vi.fn(),
  onended: null as ((event: Event) => void) | null,
  onmute: null as ((event: Event) => void) | null,
};
```

Add `delete (document as { visibilityState?: DocumentVisibilityState }).visibilityState;` to `afterEach`, and add a `setVisibility(state)` helper that defines `document.visibilityState` then dispatches `visibilitychange` on `document` inside `act`.

- [ ] **Step 2: Write six failing tests**

Names and assertions:
- `stops the camera and clears srcObject before opening the system picker` -> wait for `video.srcObject === stream`, click Upload, expect `track.stop` called and `video.srcObject === null`.
- `stops the camera on hide and resumes it on visible when no file is selected` -> hidden: `srcObject === null`; visible: `getUserMedia` called twice.
- `does not restart the camera while an uploaded file is selected` -> select file, hide/show, `getUserMedia` still called once.
- `marks the camera off when the media track ends` -> status `aria-label` is `Camera live`, then `act(() => track.onended?.(new Event('ended')))`, expect `track.stop` and label `Camera off`.
- `resumes the camera on window focus after a cancelled picker` -> click Upload, `act(() => window.dispatchEvent(new Event('focus')))`, `getUserMedia` called twice.
- `releases the preview image on hide but keeps the selected file` -> hide: `queryByTestId('upload-preview')` null; Analyze button still present.

- [ ] **Step 3: Run to fail**

`npx vitest run src/components/chat/VisionCompanionHUD.test.tsx -t "camera"` -> FAIL: no status test id, no hide/pause behavior.

- [ ] **Step 4: Implement**

1. `const { hidden } = useAppVisibility();` and `const [cameraResumeToken, setCameraResumeToken] = useState(0);`
2. Add:

```ts
const stopCamera = useCallback(() => {
  cameraServiceRef.current?.stop();
  if (videoRef.current?.srcObject) videoRef.current.srcObject = null;
  setIsStreaming(false);
}, []);
```

3. Camera effect guard: `if (!isOpen || hidden || uploadFile) { stopCamera(); return; }`
   Deps: `[isOpen, selectedDeviceId, hidden, uploadFile, cameraResumeToken, stopCamera]`.
   In `startCam`, keep the late guard: `if (isCancelled) { stream?.getTracks().forEach((t) => t.stop()); return; }`
   After attaching: set `track.onended = () => stopCamera();` and `track.onmute = () => setIsStreaming(false);` for every track from `stream.getTracks()`, then `srcObject`, `play().catch`, `setIsStreaming(true)`.
   Cleanup: `isCancelled = true; stopCamera();`.
4. Focus fallback effect while open: `window.addEventListener('focus', () => setCameraResumeToken((v) => v + 1))`; remove on cleanup.
5. Hide effect: release preview (`releasePreviewUrl()` + `setUploadPreview(null)` in this task) but never clear `uploadFile`.
6. `openUploadPicker`: release preview, `stopCamera()`, set the pending flag, then `fileInputRef.current?.click()`.
7. Add `data-testid="hud-camera-status"` to the pulsing dot with the aria-label above. `sceneStatus` stays the motion badge.

- [ ] **Step 5: Run the HUD file**

`npx vitest run src/components/chat/VisionCompanionHUD.test.tsx` -> PASS. Relax existing tests to `waitFor` if they assumed the camera never stopped immediately.

- [ ] **Step 6: Commit**

```bash
git add src/components/chat/VisionCompanionHUD.tsx src/components/chat/VisionCompanionHUD.test.tsx
git commit -m "fix(vision): stop camera on hide and before the picker"
```

---

### Task 3: Bounded 320 px preview with filename fallback

**Files:**
- Modify: `src/lib/vision/image.ts`, `src/lib/vision/image.test.ts`
- Modify: `src/components/chat/VisionCompanionHUD.tsx`, `src/components/chat/VisionCompanionHUD.test.tsx`

**Interfaces:**
- Produces:

```ts
export const UPLOAD_PREVIEW_MAX_PX = 320;
export const UPLOAD_PREVIEW_JPEG_QUALITY = 0.6;
export const UPLOAD_PREVIEW_MAX_BYTES = 40 * 1024;
export type UploadPreview =
  | { kind: 'image'; src: string; width: number; height: number }
  | { kind: 'fallback'; reason: 'unsupported' | 'too_large' | 'decode_failed' };
export function formatFileSize(bytes: number): string;
export async function createUploadPreview(
  file: File,
  options?: { maxPx?: number; quality?: number; maxBytes?: number },
): Promise<UploadPreview>;
```

`prepareImageForUpload` is unchanged (1600 px, quality 0.85).

- [ ] **Step 1: Write failing helper tests**

Append to `src/lib/vision/image.test.ts`:
- `decodes the preview at 320 px with low resize quality and JPEG 0.6` -> `createImageBitmap` called with `{ resizeWidth: 320, resizeQuality: 'low' }`; canvas 320×180; `toDataURL('image/jpeg', 0.6)`; returned `{kind:'image', width:320, height:180}`; bitmap `close()` called.
- `returns a fallback tile instead of decoding when resize is unsupported` -> stub `createImageBitmap` undefined; result `{kind:'fallback', reason:'unsupported'}`; `Image` never constructed.
- `does not fall back to a plain full-size decode when the resize hint is rejected` -> `createImageBitmap` rejects; called exactly once; `reason: 'unsupported'`.
- `returns a fallback tile when the encoded preview exceeds 40 KB` -> `toDataURL` returns a 60 000-char base64; result `reason:'too_large'`.
- `formats filename tile sizes in KB and MB` -> `formatFileSize(1536) === '2 KB'`; `formatFileSize(1.5 * 1024 * 1024) === '1.5 MB'`.

- [ ] **Step 2: Run to fail**

`npx vitest run src/lib/vision/image.test.ts` -> FAIL, missing exports.

- [ ] **Step 3: Implement**

Rules:
1. Never call `readFileAsDataUrl` or the `<img>` decode path.
2. `typeof createImageBitmap !== 'function'` -> `unsupported` without touching the file.
3. `createImageBitmap(file, { resizeWidth: maxPx, resizeQuality: 'low' })`; any throw -> `unsupported`, no plain-decode retry.
4. Target size via `fitWithinDimension(bitmap.width, bitmap.height, maxPx)`, draw, `toDataURL('image/jpeg', quality)`.
5. `bytes = Math.ceil(stripDataUrlPrefix(dataUrl).length * 3 / 4)`; over `maxBytes` -> `too_large`.
6. Close the bitmap and zero the canvas in `finally`; canvas/encode failure -> `decode_failed`.
7. `formatFileSize`: `< 1 MiB` -> `` `${Math.max(1, Math.round(bytes / 1024))} KB` ``; else `` `${(bytes / 1048576).toFixed(1)} MB` ``.

- [ ] **Step 4: Run helper tests**

`npx vitest run src/lib/vision/image.test.ts` -> PASS; existing `prepareImageForUpload` tests unchanged.

- [ ] **Step 5: Replace the HUD preview tests**

Remove object-URL/`revokeObjectURL`/`blob:` assertions. Add:
- `previews a selected file with a bounded 320px thumbnail and defers analyze` -> `src` matches `/^data:image\/jpeg;base64,/`; `createImageBitmap` called with `resizeWidth: 320, resizeQuality: 'low'`; never called with a single argument; `FileReader.readAsDataURL` not called; no `/vision/analyze` request.
- `shows a filename and size tile when a thumbnail cannot be created` -> stub `createImageBitmap` undefined; `upload-preview-fallback` contains `holiday-photo.png` and `/\d+ (KB|MB)/`; no `upload-preview`; no analyze request.
- Keep the Analyze path asserting `toDataURL('image/jpeg', 0.85)` and `drawImage(..., 0, 0, 1600, 600)`.

- [ ] **Step 6: Run HUD preview tests to fail**

`npx vitest run src/components/chat/VisionCompanionHUD.test.tsx -t "preview"` -> FAIL (still blob URL).

- [ ] **Step 7: Switch HUD state to `UploadPreview`**

1. Import the helper/type; state becomes `useState<UploadPreview | null>(null)`.
2. Delete `uploadPreviewUrlRef`, `releasePreviewUrl`, and all `URL.createObjectURL`/`revokeObjectURL`.
3. `const releasePreview = useCallback(() => setUploadPreview(null), []);` and `releaseSelectedUpload` = release preview + `setUploadFile(null)`.
4. `handleUploadChange`: after validation and the stale-selection check, `const preview = await createUploadPreview(file); if (uploadSelectionRef.current !== selection) return;` then set preview/file and clear errors.
5. `handleAnalyzeUpload`: `releasePreview()` before decode; `releaseSelectedUpload()` in `finally`.
6. Replace Task 2 hide/picker calls with `releasePreview`.
7. Render:

```tsx
{uploadPreview?.kind === 'image' ? (
  <img data-testid="upload-preview" src={uploadPreview.src} alt="Selected upload preview"
       className="w-full h-full object-contain" />
) : uploadPreview?.kind === 'fallback' && uploadFile ? (
  <div data-testid="upload-preview-fallback" className="p-4 text-center">
    <p className="text-xs text-white/90 break-all">{uploadFile.name}</p>
    <p className="text-[10px] text-white/50 mt-1">{formatFileSize(uploadFile.size)}</p>
  </div>
) : cameraError ? (
  existingErrorBlock
) : (
  existingVideoBlock
)}
```

`existingErrorBlock` and `existingVideoBlock` mean the current markup in those two branches, unchanged.

- [ ] **Step 8: Run vision tests**

`npx vitest run src/lib/vision/image.test.ts src/components/chat/VisionCompanionHUD.test.tsx` -> PASS.

- [ ] **Step 9: Commit**

```bash
git add src/lib/vision/image.ts src/lib/vision/image.test.ts \
  src/components/chat/VisionCompanionHUD.tsx src/components/chat/VisionCompanionHUD.test.tsx
git commit -m "fix(vision): preview uploads with a bounded thumbnail"
```

---

### Task 4: `useGaze` idle skip, 15 fps budget, visibility stop

**Files:**
- Modify: `src/lib/expressions/useGaze.ts`
- Create: `src/lib/expressions/useGaze.test.ts`

**Interfaces:**
- Public signature unchanged: `useGaze(avatarRef, targetOverride?) => { gazeX, gazeY }`.
- New constants: `MIN_GAZE_DELTA = 0.01`, `FRAME_BUDGET_MS = 1000 / 15`.

- [ ] **Step 1: Write failing fake-rAF tests**

Setup: a manual `frames: FrameRequestCallback[]`, `requestAnimationFrame` stub that queues and returns an id, `runFrame(time)` wrapped in `act`, and a `setVisibility` helper dispatching on `document`.

Three tests:
- `does not re-render when the gaze target is stationary` -> a render counter stays `1` across frames at 0/16/32/48/64/80/96 ms.
- `emits at most one update per 66 ms` -> attach a real `<div>` (via `document.createElement` and `{ current: avatar }`) so the mousemove target works; dispatch `mousemove` with `clientX: 300`; frame 100 updates, frame 120 does not, frame 180 does.
- `does not schedule frames while hidden and restarts on visible` -> after render, clear the queue; hidden: `cancelAnimationFrame` called, running a stale frame schedules nothing; visible: queue length `1`.

- [ ] **Step 2: Run to fail**

`npx vitest run src/lib/expressions/useGaze.test.ts` -> FAIL (stationary re-renders; hidden still schedules).

- [ ] **Step 3: Implement**

1. Add `lastEmitRef = {x:0,y:0}` and `lastFrameAtRef = 0`.
2. `tick(now)` behavior:

```ts
if (document.visibilityState === 'hidden') { isRunningRef.current = false; return; }
rafRef.current = requestAnimationFrame(tick);
if (now - lastFrameAtRef.current < FRAME_BUDGET_MS) return;
lastFrameAtRef.current = now;
// interpolate + clamp as today
if (Math.abs(cur.x - last.x) < MIN_GAZE_DELTA && Math.abs(cur.y - last.y) < MIN_GAZE_DELTA) return;
lastEmitRef.current = { x: cur.x, y: cur.y };
setGaze({ gazeX: cur.x, gazeY: cur.y });
```

3. Add a visibility effect: `stop()` cancels and clears `isRunningRef`; `start()` is idempotent and resets `lastFrameAtRef = 0`; listen for `visibilitychange`, `pagehide`, `pageshow`; cleanup stops.
4. The target effect starts the loop only when visible and not already running. Do not call `tick` directly.
5. Change the doc comment from "60fps smoothness" to "~15 fps with idle skipping".

- [ ] **Step 4: Run gaze tests**

`npx vitest run src/lib/expressions/useGaze.test.ts` -> PASS (3).

- [ ] **Step 5: Regression test**

`npx vitest run src/app/chat src/components/chat` -> PASS.

- [ ] **Step 6: Commit**

```bash
git add src/lib/expressions/useGaze.ts src/lib/expressions/useGaze.test.ts
git commit -m "perf(chat): throttle gaze and stop it while hidden"
```

---

### Task 5: Remove mobile blur from the Vision HUD

**Files:**
- Modify: `src/components/chat/VisionCompanionHUD.tsx`
- Test: `src/components/chat/VisionCompanionHUD.test.tsx`

**Interfaces:**
- Produces test ids `hud-badge-temp`, `hud-badge-light`, `hud-badge-hum`, `hud-badge-state`.

- [ ] **Step 1: Write the failing class test**

`does not use mobile backdrop blur on the HUD, header, or badges`:
- Telemetry present so all four badges render.
- `container.querySelectorAll('[class*="backdrop-blur"]')` must contain **no bare** token matching `/^backdrop-blur-/` (prefix variants like `sm:` are allowed).
- Root has `sm:backdrop-blur-xl`; header has `sm:backdrop-blur-md`.
- Each badge lacks `backdrop-blur-md` and has `bg-black/75`.

- [ ] **Step 2: Run to fail**

`npx vitest run src/components/chat/VisionCompanionHUD.test.tsx -t "backdrop blur"` -> FAIL.

- [ ] **Step 3: Replace classes**

- Root: `backdrop-blur-xl bg-black/60 dark:bg-black/75` -> `bg-black/85 dark:bg-black/90 sm:bg-black/60 sm:dark:bg-black/75 sm:backdrop-blur-xl`.
- Header: `bg-white/5 backdrop-blur-md` -> `bg-white/5 sm:backdrop-blur-md`.
- Badges: `backdrop-blur-md bg-black/60` -> `bg-black/75 sm:bg-black/60 sm:backdrop-blur-md`; add the four test ids.
- Mirrors the opaque-mobile overflow menu pinned in `src/app/chat/ChatUI.test.tsx:54-68`.

- [ ] **Step 4: Run**

`npx vitest run src/components/chat/VisionCompanionHUD.test.tsx` -> PASS.

- [ ] **Step 5: Commit**

```bash
git add src/components/chat/VisionCompanionHUD.tsx src/components/chat/VisionCompanionHUD.test.tsx
git commit -m "perf(vision): drop mobile blur from the HUD"
```

---

### Task 6: `localStorage` breadcrumb and composer draft

**Files:**
- Create: `src/lib/vision/upload-breadcrumb.ts` + `.test.ts`
- Create: `src/lib/chat/draft.ts` + `.test.ts`
- Modify: `src/components/chat/VisionCompanionHUD.tsx` + `.test.tsx`
- Modify: `src/app/(app)/chat/[entityId]/ChatUI.tsx`
- Create: `src/app/chat/ChatUIDraft.test.tsx`

**Interfaces:**
- Produces:

```ts
// upload-breadcrumb.ts
export const VISION_UPLOAD_PENDING_KEY = 'potaeto_vision_upload_pending';
export const VISION_UPLOAD_PENDING_TTL_MS = 10 * 60 * 1000;
export function markUploadPending(now?: number): void;
export function isUploadPending(now?: number): boolean;
export function clearUploadPending(): void;

// draft.ts
export const CHAT_DRAFT_PREFIX = 'potaeto_chat_draft:';
export const CHAT_DRAFT_TTL_MS = 10 * 60 * 1000;
export function chatDraftKey(conversationId: string): string;
export function readChatDraft(conversationId: string, now?: number): string;
export function writeChatDraft(conversationId: string, text: string, now?: number): void;
export function clearChatDraft(conversationId: string): void;
```

Formats: breadcrumb `{ "at": epochMs }`; draft `{ "text": string, "at": epochMs }`.
Expired when `at + TTL <= now`; expired or malformed entries are deleted on read. Empty/whitespace draft clears the key.

- [ ] **Step 1: Write failing breadcrumb tests**

`src/lib/vision/upload-breadcrumb.test.ts`:
- `survives a fresh module instance (a real process restart)` -> mark, `vi.resetModules()`, dynamic import, `isUploadPending(now+1000) === true`.
- `expires and deletes an entry after 10 minutes` -> read at `at + TTL` false and key null.
- `clears on demand`; `treats malformed storage as absent` (key removed); `never throws when storage is unavailable` (spy `Storage.prototype.setItem/getItem` to throw).

- [ ] **Step 2: Run to fail**

`npx vitest run src/lib/vision/upload-breadcrumb.test.ts` -> FAIL, unresolved import.

- [ ] **Step 3: Implement and run**

All storage access inside `try/catch`; optional `now` defaults to `Date.now()`.
`npx vitest run src/lib/vision/upload-breadcrumb.test.ts` -> PASS (5).

- [ ] **Step 4: Write failing draft tests**

`src/lib/chat/draft.test.ts`:
- round-trip under `chatDraftKey('conv-1') === 'potaeto_chat_draft:conv-1'`; other conversations empty.
- expires at 10 min and removes the key.
- `'   '` clears; explicit clear works; storage throws is a no-op returning `''`.

Run `npx vitest run src/lib/chat/draft.test.ts` -> FAIL.

- [ ] **Step 5: Implement and run**

`npx vitest run src/lib/chat/draft.test.ts` -> PASS (5).

- [ ] **Step 6: Switch the HUD to the module**

Delete the local key + three sessionStorage helpers. Import `{ VISION_UPLOAD_PENDING_KEY, markUploadPending, isUploadPending, clearUploadPending }`; re-export the key. Replace calls in the mount effect, `handleUploadChange`, `openUploadPicker`, and `handleClose`. Clear after successful `onAnalyze` in `submitAnalysis`, and on the explicit Clear button.

- [ ] **Step 7: Update/add HUD breadcrumb tests**

Convert the two existing tests to `localStorage`, then add:
- `clears the interrupted-upload breadcrumb after a successful analysis` -> select file, manually set `{at: Date.now()}`, click Analyze, `waitFor` key null.
- `clears the breadcrumb when the HUD closes explicitly` -> set key, click `Close Vision HUD`, key null.

- [ ] **Step 8: Write failing composer tests**

`src/app/chat/ChatUIDraft.test.tsx` reuses the `CoreProvider`/sounds/notification mocks from `ChatUI.test.tsx`, with `const state = vi.hoisted(() => ({ conversationId: 'conv-test-1' as string | null }))` and `conversationId: state.conversationId`.
- `restores an unexpired draft for the current conversation on mount` -> input value `half-written message`.
- `drops an expired draft and removes its key` -> input `''`, key null.
- `saves the draft while typing and clears it on send` -> after change key contains `send me`; click `Send`; key null.
- `falls back to the entity id when the conversation id is not ready` -> `conversationId: null`, key `potaeto_chat_draft:e_potaeto`, input restored.

Reset `state.conversationId` in `beforeEach`.

- [ ] **Step 9: Run to fail**

`npx vitest run src/app/chat/ChatUIDraft.test.tsx` -> FAIL.

- [ ] **Step 10: Wire the draft into `ChatUI.tsx`**

```ts
const draftId = conversationId ?? entityId;
const hydratedDraftIdRef = useRef<string | null>(null);
const skipNextDraftSaveRef = useRef(false);

useEffect(() => {
  const restored = readChatDraft(draftId);
  if (restored) {
    skipNextDraftSaveRef.current = true;
    setInput(restored);
  }
  hydratedDraftIdRef.current = draftId;
}, [draftId]);

useEffect(() => {
  if (hydratedDraftIdRef.current !== draftId) return;
  if (skipNextDraftSaveRef.current) {
    skipNextDraftSaveRef.current = false;
    return;
  }
  writeChatDraft(draftId, input);
}, [draftId, input]);
```

The hydration + skip guard prevents the first save effect from deleting a restored draft before `setInput` renders. `send`: `clearChatDraft(draftId)` before `setInput('')`. Do not clear on view-mode switch, error, or visibility.

- [ ] **Step 11: Run storage + composer tests**

`npx vitest run src/lib/vision/upload-breadcrumb.test.ts src/lib/chat/draft.test.ts src/components/chat/VisionCompanionHUD.test.tsx src/app/chat/ChatUIDraft.test.tsx` -> PASS.

- [ ] **Step 12: Commit**

```bash
git add src/lib/vision/upload-breadcrumb.ts src/lib/vision/upload-breadcrumb.test.ts \
  src/lib/chat/draft.ts src/lib/chat/draft.test.ts \
  src/components/chat/VisionCompanionHUD.tsx src/components/chat/VisionCompanionHUD.test.tsx \
  "src/app/(app)/chat/[entityId]/ChatUI.tsx" src/app/chat/ChatUIDraft.test.tsx
git commit -m "feat(memory): persist upload breadcrumb and composer draft"
```

---

### Task 7: Pause mascot and graph loops while hidden

**Files:**
- Modify: `src/components/avatar/Potato3DCanvas.tsx`
- Modify: `src/components/memory/MemoryGraphView.tsx`
- Modify: `src/lib/platform/useAppVisibility.test.ts`

**Interfaces:**
- Consumes `useAppVisibility(cb)`.
- Each component keeps `loopControlRef: { start(): void; stop(): void } | null`, assigned inside its WebGL effect and cleared in cleanup. Start/stop are idempotent.

- [ ] **Step 1: Add the no-double-start test**

Append to `useAppVisibility.test.ts`: `delivers one transition per event so a loop cannot double-start` -> hidden then visible yields `events === [true, false]`. Run the file -> PASS.

- [ ] **Step 2: Pause `Potato3DCanvas`**

Import the hook. At component top:

```ts
const loopControlRef = useRef<{ start: () => void; stop: () => void } | null>(null);
useAppVisibility((hidden) => {
  if (hidden) loopControlRef.current?.stop();
  else loopControlRef.current?.start();
});
```

Inside the WebGL effect replace `let animId`/`animate()` with `let animId = 0; let running = false;`:
- `stopLoop()` sets `running = false`, cancels and zeroes `animId`.
- `animate()` returns immediately unless running, schedules next, then runs the existing body.
- `startLoop()` returns if running, sets `running = true`, `clock.getDelta()` (discard hidden time), calls `animate()`.
- Assign `loopControlRef.current = { start: startLoop, stop: stopLoop }`; start only if `document.visibilityState !== 'hidden'`.
- Cleanup: `stopLoop()`, `loopControlRef.current = null`, then existing disposal.

Do not destroy/recreate the WebGL context on visibility change.

- [ ] **Step 3: Pause `MemoryGraphView`**

Same pattern on the 3D effect using `animFrameIdRef`. Keep the existing `animate` body and `isRunning` cleanup semantics; cleanup must work if already stopped. Do not add a loop to the 2D canvas.

- [ ] **Step 4: Run component tests**

`npx vitest run src/components/avatar src/components/memory src/components/chat src/app/chat` -> PASS (jsdom skips 3D; fallback/disposal paths unchanged).

- [ ] **Step 5: Commit**

```bash
git add src/components/avatar/Potato3DCanvas.tsx src/components/memory/MemoryGraphView.tsx \
  src/lib/platform/useAppVisibility.test.ts
git commit -m "perf(render): pause WebGL loops while the app is hidden"
```

---

### Task 8: `[POTAETO_MEM]` markers at the required points

**Files:**
- Modify: `src/components/chat/VisionCompanionHUD.tsx` + `.test.tsx`
- Modify: `src/components/chat/ChatBase.tsx`
- Modify: `src/components/memory/MemoryGraphView.tsx` + `.test.tsx`
- Modify: `src/components/avatar/Potato3DCanvas.tsx`
- Modify: `src/app/chat/ChatUI.test.tsx`

**Interfaces:**
- Consumes `memMark(event, detail?)`.
- Required lines: `vis:hidden|visible` (Task 1), `cam:start|stop`, `preview:decode:start` and `preview:decode:end:<bytes>`, `analyze:start|end`, `gl:create|dispose`, `trim:<level>`, `chat:mounted:<n>`, `graph:nodes:<n>`.
- Tests assert marker calls, never console output.

- [ ] **Step 1: Write the failing HUD marker test**

Mock `@/lib/perf/mem-markers` with `vi.hoisted`; reset in `beforeEach`.
`marks camera, preview, analyze, and trim lifecycle points`:
- `waitFor` `memMark('cam','start')`.
- Select a file; expect `memMark('preview:decode','start')` and `memMark('preview:decode:end', expect.any(Number))`.
- Click Analyze; `waitFor` `memMark('analyze','end')`.
- Dispatch `new CustomEvent('potaeto:trim', { detail: { level: 'UI_HIDDEN' } })`; expect `memMark('trim','UI_HIDDEN')`.

Run `npx vitest run src/components/chat/VisionCompanionHUD.test.tsx -t "lifecycle points"` -> FAIL.

- [ ] **Step 2: Wire HUD markers**

- `cam:stop` in `stopCamera`; `cam:start` after attach.
- Around preview: `memMark('preview:decode','start')`; bytes = base64 estimate for an image preview, `0` for a fallback; `memMark('preview:decode:end', bytes)`.
- `analyze:start` before `client.analyzeVision`; `analyze:end` in `finally`.
- Trim listener:

```ts
useEffect(() => {
  const onTrim = (event: Event) => {
    const level = (event as CustomEvent<{ level?: string }>).detail?.level ?? 'unknown';
    memMark('trim', level);
    stopCamera();
    releasePreview();
  };
  window.addEventListener('potaeto:trim', onTrim);
  return () => window.removeEventListener('potaeto:trim', onTrim);
}, [stopCamera, releasePreview]);
```

The native emitter is P2; this only provides the JS receive point.

- [ ] **Step 3: Add count and GL markers**

- `ChatBase.tsx`: `useEffect(() => memMark('chat:mounted', messages.length), [messages.length])`.
- `MemoryGraphView.tsx`: `useEffect(() => memMark('graph:nodes', data.nodes.length), [data.nodes.length])`.
- Both WebGL effects: `memMark('gl','create')` only after a renderer exists; `memMark('gl','dispose')` only when disposing a real renderer.

- [ ] **Step 4: Add graph and chat tests**

`MemoryGraphView.test.tsx`: mock markers; `marks the graph node count when data arrives` -> `waitFor(memMark('graph:nodes', mockGraphData.nodes.length))`.
`ChatUI.test.tsx`: mock markers; set `potaeto_chat_view_mode=classic`; `marks the rendered message count in classic mode` -> `waitFor(memMark('chat:mounted', 0))` (use `expect.any(Number)` if a seeded message renders first).

- [ ] **Step 5: Run**

`npx vitest run src/components/chat/VisionCompanionHUD.test.tsx src/components/memory/MemoryGraphView.test.tsx src/app/chat/ChatUI.test.tsx` -> PASS.

- [ ] **Step 6: Commit**

```bash
git add src/components/chat/VisionCompanionHUD.tsx src/components/chat/VisionCompanionHUD.test.tsx \
  src/components/chat/ChatBase.tsx src/components/memory/MemoryGraphView.tsx \
  src/components/memory/MemoryGraphView.test.tsx src/components/avatar/Potato3DCanvas.tsx \
  src/app/chat/ChatUI.test.tsx
git commit -m "feat(memory): add POTAETO_MEM lifecycle markers"
```

---

### Task 9: `scripts/qa-webview-mem.sh` host+renderer sampler

**Files:**
- Create: `scripts/qa-webview-mem.sh`

**Interfaces:**
- Env: `ADB` (default `adb`), `PACKAGE` (default `com.potaeto.app`).
- CLI: `[--phase NAME] [--duration SEC] [--interval SEC] [--out FILE] [--logcat FILE] [--enforce] [--help]`.
- Defaults: duration 60, interval 5; spike windows use interval `0.25`.
- CSV header exactly:

```text
timestamp_iso,phase,host_pid,host_rss_kb,host_anon_kb,host_swap_kb,host_pmf_kb,rend_pid,rend_rss_kb,rend_anon_kb,rend_swap_kb,rend_pmf_kb,total_pmf_kb,mem_total_kb,mem_available_kb
```

- `--out` appends; header only when the file is new. No `--out` writes CSV to stdout.
- `--logcat FILE` clears and captures filtered logcat in the background, killed on exit.
- `--enforce` exits `2` on a cap breach. Caps and peaks always print to stderr.
- Missing host/renderer PID must produce a clear non-zero failure, never a zero row.

- [ ] **Step 1: Write the script**

`set -euo pipefail`. Non-obvious pieces:

```bash
renderer_pid() {
  local pid
  pid=$("$ADB" shell ps -A -o PID,NAME 2>/dev/null \
    | awk '/sandboxed_process/ && /webview/ { print $1; exit }')
  if [[ -z "$pid" ]]; then
    pid=$("$ADB" shell dumpsys activity processes "$PKG" 2>/dev/null \
      | grep -oE '[0-9]+:[^ ]*sandboxed_process[^ ]*' | head -n1 | cut -d: -f1)
  fi
  printf '%s' "$pid"
}

read_status() { # pid -> "rss_kb anon_kb swap_kb"
  "$ADB" shell cat "/proc/$1/status" 2>/dev/null \
    | awk '/^VmRSS:/{r=$2} /^RssAnon:/{a=$2} /^VmSwap:/{s=$2} \
           END{printf "%d %d %d\n", r+0, a+0, s+0}'
}

cap_kb() { # cap_mb pct memtotal_kb
  awk -v cap_mb="$1" -v pct="$2" -v total="$3" 'BEGIN {
    by_pct = total / 1024 * pct;
    cap = (cap_mb < by_pct ? cap_mb : by_pct) * 1024;
    printf "%d", cap;
  }'
}
CAP_RENDERER_KB=$(cap_kb 300 0.05 "$MEM_TOTAL_KB")
CAP_TOTAL_KB=$(cap_kb 650 0.11 "$MEM_TOTAL_KB")
```

PMF = `anon + swap` KB. `total_pmf_kb` = host + renderer. If no renderer PID, leave renderer columns empty and never label host PMF as total. Logcat filter:

```bash
"$ADB" logcat -v time | grep -E \
  'POTAETO_MEM|AwBrowserTerminator|Render process|lowmemorykiller|lmkd|tile memory limits' \
  >>"$LOGCAT" &
```

Trap `EXIT INT TERM` to kill that PID.

- [ ] **Step 2: Verify**

```bash
chmod +x scripts/qa-webview-mem.sh
bash -n scripts/qa-webview-mem.sh
scripts/qa-webview-mem.sh --help
```

Expected: no syntax errors; help prints CLI, CSV header, cap formulas, and the one-baseline-before-fixes rule.

- [ ] **Step 3: Verify explicit no-device failure**

`ADB=/bin/false scripts/qa-webview-mem.sh --duration 1` -> non-zero with a clear "no host process / no adb device" message, no zero-filled CSV row.

- [ ] **Step 4: Commit**

```bash
git add scripts/qa-webview-mem.sh
git commit -m "feat(qa): sample host and renderer PMF for the memory protocol"
```

---

### Task 10: Correct the Release 5 QA report memory section

**Files:**
- Modify: `docs/superpowers/reports/2026-11-19-release-5-recovery-qa.md`

**Interfaces:**
- Consumes the runbook path and sampler from Tasks 9 and 11.

- [ ] **Step 1: Replace the section 6 memory paragraph**

Replace the paragraph starting "Upload memory observed during the stress pass:" with:

```markdown
Upload memory observed during the stress pass: **host-process** PSS rose from ~294 MB before the
picker to ~397 MB after two decodes, then returned to ~286 MB after the HUD closed. These numbers
come from `dumpsys meminfo <package>`, which reports only the app host process. The WebView
renderer is a separate sandboxed process and was **not sampled**; the evidence supports "the app
process was not restarted", not a renderer-memory ceiling. Renderer memory, PMF caps, and the
pre-change baseline are defined in
[`docs/runbooks/renderer-memory-protocol.md`](../../runbooks/renderer-memory-protocol.md) and
measured by `scripts/qa-webview-mem.sh`. No renderer reduction is claimed until the two post-fix
runs in that protocol are recorded.
```

- [ ] **Step 2: Correct the misleading defect row**

Replace `| WebView renderer killed during upload | Bounded decode, state release, camera cleanup, graph disposal, DPR cap, largeHeap |` with:

```markdown
| WebView renderer OOM during upload (renderer never measured; the app process survived) | Host-process evidence only. P0 adds bounded preview, visibility/camera cleanup, gaze throttling, and a host+renderer protocol; renderer memory is unproven until that protocol runs. `largeHeap` is not a renderer mitigation. |
```

- [ ] **Step 3: Correct residual item 3**

Replace "The residual hardening cycle adds renderer sampling and bounded preview/lifecycle fixes before making a stronger claim." with:

```markdown
The residual hardening cycle adds renderer sampling and bounded preview/lifecycle fixes before making
a stronger claim. See [`docs/runbooks/renderer-memory-protocol.md`](../../runbooks/renderer-memory-protocol.md):
one pre-change baseline plus two post-fix real-device runs, host and renderer PMF, and fixed caps.
```

- [ ] **Step 4: Verify wording and privacy**

```bash
grep -n "host-process\|renderer" docs/superpowers/reports/2026-11-19-release-5-recovery-qa.md | head -20
scripts/check-pii.sh
```

Expected: no renderer-reduction claim; PII scan passes. The runbook link is checked in Task 11.

- [ ] **Step 5: Commit**

```bash
git add docs/superpowers/reports/2026-11-19-release-5-recovery-qa.md
git commit -m "docs(qa): qualify renderer memory evidence and cite the protocol"
```

---

### Task 11: Memory-protocol runbook

**Files:**
- Create: `docs/runbooks/renderer-memory-protocol.md`

**Interfaces:**
- Consumes the sampler, marker table, and caps.
- Produces the source of truth the QA report links to.

- [ ] **Step 1: Write the runbook**

Required sections:
1. **Preconditions** — one authorized device; record `MemTotal`, `MemAvailable`, Android/WebView/app version; host and renderer PIDs resolve; `emulator -list-avds` result recorded, with "no AVD available" if empty.
2. **Fixed caps** — the four formulas verbatim; state that the script computes them and no MB values are hard-coded.
3. **Instrumentation** — `/proc/<pid>/status` PMF commands; `scripts/qa-webview-mem.sh --phase <name> --duration 60 --interval 5 --out <csv> --logcat <log>`; spike window `--duration 10 --interval 0.25`; logcat filter and marker table. Note that `trim:<level>` cannot come from the OS until the P2 native bridge exists.
4. **Run order** — Run 0 pre-change baseline on the current build; install P0; Runs 1 and 2 post-fix from cold start; optional Run 3 only if a 2 GB AVD already exists.
5. **Phases**, each followed by a 60 s idle checkpoint: 0 cold start; 1 trim injection (`am send-trim-memory ... HIDDEN`, `RUNNING_LOW`, `RUNNING_CRITICAL`, noting the JS trim marker is P2); 2 picker ×10; 3 48 MP ×5 with 250 ms sampling; 4 background ×10; 5 300-message chat (known P1 gap, never a pass); 6 graph orbit/zoom 60 s + 2D toggle; 7 15 min endurance.
6. **Pass/fail** — unchanged host/renderer PIDs; no renderer-kill/`AwBrowserTerminator`/`lmkd` line naming either PID; peaks under `CAP_RENDERER`/`CAP_TOTAL`; idle creep within `+25 MB` and `1.10×`; cross-run baseline `±25 MB`, slope `< 5 MB/run`; `WebViews: 1`, `Activities ≤ 2`; zero `tile memory limits exceeded` in phases 3/5/6. Phase 5 is a known gap.
7. **Cannot be claimed** — not "OOM fixed"/"cannot be killed"; not a renderer reduction from host-only numbers; not renderer-death recovery (Wry 0.57.2 lacks `onRenderProcessGone`); not OS trim handling before P2; not a long-session pass before P1 windowing; not a 2 GB emulator result unless it actually ran.
8. **Artifacts** — `mem-<run>-<phase>.csv` / `.log`, kept outside the repo; only summary tables go into the QA report; no imagery, chat content, or device identifiers.

- [ ] **Step 2: Verify**

```bash
test -f docs/runbooks/renderer-memory-protocol.md
grep -n "CAP_RENDERER\|CAP_TOTAL\|pre-change baseline\|known P1 gap" docs/runbooks/renderer-memory-protocol.md
scripts/check-pii.sh
```

Expected: required phrases present; PII scan passes.

- [ ] **Step 3: Link check**

`test -f docs/runbooks/renderer-memory-protocol.md && echo ok` -> `ok`.

- [ ] **Step 4: Commit**

```bash
git add docs/runbooks/renderer-memory-protocol.md
git commit -m "docs(memory): add the renderer measurement runbook"
```

---

## Final Verification

- [ ] `npx vitest run src/lib/perf src/lib/platform src/lib/vision src/lib/chat src/lib/expressions src/components/chat src/components/memory src/components/avatar src/app/chat`
- [ ] `npm test`
- [ ] `npm run lint`
- [ ] `bash -n scripts/qa-webview-mem.sh && scripts/qa-webview-mem.sh --help`
- [ ] `scripts/check-pii.sh`
- [ ] `git diff --stat` lists only the files in this plan; no `src-tauri/`, manifest, or Gradle changes.
- [ ] No commit claims a measured renderer reduction; protocol runs are recorded separately.

## Open Questions

1. **Does this device's DocumentsUI fire `visibilitychange`?** The `focus` fallback covers cancellation, but only a real picker cycle confirms which path runs; the `vis:`/`cam:` markers make it visible in logcat.
2. **Does this WebView honor `createImageBitmap` resize options?** If not, previews become filename tiles (safe, visible UX change); the first post-fix run confirms.
3. **What is `MemTotal`?** Caps are computed at run time; no absolute MB values are committed.
4. **Is `conversationId` always set before the composer mounts?** The key falls back to `entityId`; a late id can orphan the entity-scoped draft for 10 minutes.
5. **Is a 2 GB AVD already installed?** If not, the protocol records its absence rather than creating one.
6. **Is the full suite green before Task 1?** If not, record pre-existing failures instead of attributing them to this work.

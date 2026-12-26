# Release 5 Recovery — QA and Closeout

**Date:** 2026-11-19
**Validated code:** `release-5-recovery` at `97aecc4` (three follow-up fixes merged before this report)
**Status:** PASS on the recovery scope, with two explicitly gated residuals (physical LED firmware, voice-endpoint auth).

## 1. Summary

Release 5 recovery rebuilt the phone Experience around truthful data and a usable mobile shell. The
original complaint list is closed except for physical LED control, which is blocked by the deployed
firmware's protocol mismatch, and voice-endpoint authentication, which is recorded as a follow-up
hardening item.

The work was implemented in isolated worktrees, merged into `release-5-recovery`, validated locally,
deployed additively to the private host, and exercised on an Android 16 test device. QA found and
fixed defects in two additional rounds rather than treating a green unit gate as sufficient.

## 2. What shipped

| Workstream | Outcome |
|---|---|
| Mobile shell | Full-screen drawer, five sticky tabs, interior swipe no longer dismisses, touch pan/fit DAG |
| Vitals and tasks | Real CPU/memory/temperature, truthful Active/Disabled counts, live task rows |
| Workflow launcher | Real workflow execution with payload and result display; no stuck Cancel state |
| DAG | Real task graph, selection, Run, disabled `Running DAG…` state; background taps stay inside |
| Swarms | Real host semaphore slots, roster, tools, refresh |
| Models | Searchable provider/model picker, freshness refresh, readable two-line phone trigger |
| Crons | Create, edit, enable/disable, Run now, history, delete, mobile-safe Enter behavior |
| Kokoro | Streaming PCM, cache, deferred/parallel sentence requests, 2 GB voice cgroup |
| Hardware | Truthful status/transport/errors, telemetry history, pressure normalization, chart |
| Memory | 3D/2D graph, retract/restore, graph status, mobile legend, node list, inspector |
| Voice | Emoji-free speech text, Piper 22.05 kHz, engine label, hands-free lifecycle |
| Multimedia | Authenticated vision, real OpenRouter vision model, camera permission, upload path, screen-capture errors |

## 3. Local verification

Final gate on the validated tree:

| Check | Result |
|---|---|
| Python tests | **716 passed, 1 skipped** |
| Frontend tests | **437 passed, 51 files** |
| TypeScript | `tsc --noEmit` clean |
| Production build | Next static export succeeded; 11 pages |
| Static export check | OK |
| Smoke (`sync pull`, chat stream) | all checks passed |
| PII scan | clean (513 files in the working tree) |

Focused additions from QA fixes include CORS tests (core and voice worker), Android manifest
assertions, upload/downscale tests, camera/screen unit coverage, cron toggle/Enter tests, graph
disposal tests, and hardware badge freshness tests.

## 4. Deployment

The private host received four additive `rsync` deployments (no `--delete`) so live-only files
(`.env`, user Caddy overlay, model symlinks, `bin`, user health scripts, `data`, `backups`) were
preserved. Each deployment took a database backup and a code snapshot first; no rollback was needed.

Final live state:

- `potaeto-core`, `potaeto-caddy`, `potaeto-voice`: active, 0 restarts.
- Core and voice health: 200.
- Schema: 11/11 migrations applied.
- Static routes `/`, `/chat`, `/hardware`, `/memory`: 200.
- Voice unit: 2 GB limit, ~900 MB current, 0 swap.
- Vision: authenticated; anonymous 401, token 200; real `openrouter` /
  `nvidia/nemotron-3.5-super-vl:free` provider.
- Hardware telemetry and vision endpoints: anonymous 401.
- Pressure history: 917–919 hPa (kPa→hPa normalization correct).
- Piper: `X-Audio-Rate: 22050`, WAV header 22050 Hz mono/16-bit.
- Voice worker CORS: exposes all eight TTS/audio headers through Caddy.

## 5. Kokoro latency

From `modules/voice/modules/voice/docs/benchmarks/tts-before.json` and `tts-after.json`:

| Metric | Before | After |
|---|---|---|
| Engine load | 1028 ms | 737 ms |
| 15-word uncached synthesis (p50) | 2963 ms | 2300 ms |
| 60-word uncached synthesis (p50) | 9919 ms | 9887 ms |
| Warm cache hit (p50) | ~0.1–0.3 ms | ~0.1–0.3 ms |

Short and medium replies improved; long synthesis remains CPU-bound. Perceived latency is also
reduced by streaming PCM sentence-by-sentence instead of waiting for a full WAV. The voice cgroup
was raised to 2 GB after the 1 GB cap caused swapping at ~1.01 GB.

## 6. Phone E2E

Device: Android 16 test device. The app was installed
with `adb install --user 0 -r` to preserve data and force-stopped at the end of each pass.

| Area | Result |
|---|---|
| Drawer, five tabs, sticky tab bar, vertical scroll | PASS |
| Interior horizontal swipe / DAG canvas and gap taps | PASS (drawer stays open) |
| Vitals values and Active/Disabled truth | PASS |
| Workflow run, payload, result | PASS |
| DAG pan/fit/select/Run, real task completion | PASS |
| Swarms slots/roster/refresh | PASS |
| Crons create/disable/enable/run/history/delete | PASS |
| Model search/refresh/select, phone trigger | PASS |
| Hardware status, transport, last error, LED timeout truth | PASS |
| Telemetry cards, pressure chart 1 h/24 h | PASS (917–919 hPa) |
| Memory graph, legend, node list, inspector, reload | PASS |
| Voice response, no emojis, `Voice: Kokoro` label | PASS |
| Camera permission prompt, live viewfinder, snap/analyze | PASS |
| Upload twice (including a 4032×3024 image) | PASS, no restart |
| Hardware badge with fresh telemetry plus old command error | PASS (`Connected`, error still shown) |
| Logcat | No app JS exceptions; no app-process restart (renderer not sampled) |

Upload memory observed during the stress pass: **host-process** PSS rose from ~294 MB before the
picker to ~397 MB after two decodes, then returned to ~286 MB after the HUD closed. These numbers
come from `dumpsys meminfo <package>`, which reports only the app host process. The WebView
renderer is a separate sandboxed process and was **not sampled**; the evidence supports "the app
process was not restarted", not a renderer-memory ceiling. Renderer memory, PMF caps, and the
pre-change baseline are defined in
[`docs/runbooks/renderer-memory-protocol.md`](../../runbooks/renderer-memory-protocol.md) and
measured by `scripts/qa-webview-mem.sh`. No renderer reduction is claimed until the two post-fix
runs in that protocol are recorded.

## 7. Defects found during QA and fixed

| Defect | Fix |
|---|---|
| Vision and hardware telemetry were unauthenticated | `require_device` on both; HUD uses `CoreClient` |
| OpenRouter vision branch was dead; all analyses were mock | Public provider accessors; `POTAETO_VISION_MODEL`; explicit 503/502 instead of fake output |
| `max_dimension` strings/null returned 500 | Strict 400 validation |
| `include_telemetry:"false"` leaked telemetry | Strict boolean handling; no SAMP when false |
| No request/pixel caps | 8 MB body cap, 40 MP guard, 64–1024 downsample clamp |
| Screen-capture denial submitted a blank 1×1 frame | Explicit `ScreenCaptureUnavailableError`; UI message |
| No camera permission in the APK | `CAMERA` + optional camera features; runtime prompt verified |
| No image upload | Object-URL preview, deferred decode, 1600 px/JPEG 85 payload |
| WebView renderer OOM during upload (renderer never measured; the app process survived) | Host-process evidence only. P0 adds bounded preview, visibility/camera cleanup, gaze throttling, and a host+renderer protocol; renderer memory is unproven until that protocol runs. `largeHeap` is not a renderer mitigation. |
| Voice engine label never appeared | `expose_headers` on core and, critically, the voice worker behind Caddy |
| Cron enable/disable switch untappable | 44×44 CSS px target + explicit Enable/Disable fallback |
| Memory header clipped at 384 px | Stacked mobile header; Nodes/reload fully visible |
| HUD title truncated by camera selector | Selector moved below the header |
| Hardware badge denied live telemetry when an old command errored | Fresh telemetry (≤15 s) wins; last error remains visible |
| Six first-pass phone polish bugs | Opaque overflow menu, two-line model trigger, DAG backdrop guard, cron Enter guard, ACK-only LED preview, mobile memory legend |

## 8. Original issue closure

| Original complaint | Status |
|---|---|
| Left panels / Execution Center unusable | Closed: full-screen drawer with five sticky tabs |
| Active tasks and vitals not interactive or truthful | Closed: real values and states |
| Workflow Launcher unclear | Closed: real run, payload, result |
| DAG clipped or closing on swipe | Closed: touch pan/fit, safe taps |
| Swarm/Coordinator empty or fake | Closed: real slots and roster |
| Model search/latest/freshness | Closed: searchable picker with refresh |
| Crons missing | Closed: full CRUD, run, history, toggle |
| Kokoro latency | Closed for short/medium replies; streaming; long replies remain CPU-bound |
| Hardware LED control | **Gated**: app reports the ACK timeout truthfully; physical control requires flashing the matching firmware |
| Telemetry time-series/anomaly graphs | Closed: history API, chart, pressure normalization |
| Memory retract undo | Closed: retract/restore with graph status |
| Voice mode used emojis | Closed: sanitizer verified on device |
| E2E Arduino, cron/jobs, context/memory, agents, multimedia | Closed except physical LED and the voice-auth residual below |

Image generation was not part of Release 5 and remains absent from the current UI; the old
implementation exists only under `legacy/`.

## 9. Residuals and gates

1. **Physical LED control is blocked on firmware.** The deployed Legacy-style firmware does not ACK
   the Potaeto `led` command. `firmware/table_robot_v3` implements the matching protocol, but
   flashing it requires explicit owner approval. Until then the UI must keep showing the timeout
   and must not optimistically display a color that was not applied.
2. **Voice HTTP/WebSocket routes are unauthenticated.** `/v1/voice/synthesize`,
   `/v1/voice/transcribe`, `/v1/voice/stream/tts`, `/v1/voice/stream/stt`, and `/v1/voice/duplex`
   do not call `require_device`. The core is loopback-bound, but Caddy exposes the same routes to
   the LAN. The app already sends a bearer token on the streaming paths, so a follow-up can add
   device-token validation in the voice worker (or at the Caddy voice route) and update the two
   remaining callers (`VoiceInputButton` transcribe and the WAV synthesize fallback). This was not
   changed during the final QA pass to avoid destabilizing voice.
3. **Renderer OOM mitigation is observed, not proven.** The final build survived camera startup,
   a 48 MP decode and two picker selections without an app-process restart. Those memory numbers
   were host-process only; the WebView renderer was not measured. Android may still reclaim a
   WebView under sustained system pressure. The residual hardening cycle adds renderer sampling and
   bounded preview/lifecycle fixes before making a stronger claim. See
   [`docs/runbooks/renderer-memory-protocol.md`](../../runbooks/renderer-memory-protocol.md):
   one pre-change baseline plus two post-fix real-device runs, host and renderer PMF, and fixed caps.
4. **Cosmetic:** the HUD `<video>` briefly exposes an “Unable to play media” accessibility node
   before playback starts, while the track is already live. No functional impact.

## 10. Evidence

- Plans: `docs/archive/2026-11-18-release-5-*.md`
- Design authority: `docs/archive/release-5/mobile-recovery-design.md`
- Kokoro: `modules/voice/modules/voice/docs/benchmarks/tts-before.json`, `modules/voice/modules/voice/docs/benchmarks/tts-after.json`
- Firmware gate: `firmware/table_robot_v3/README.md`
- Local execution ledger (ignored, not published): `.superpowers/sdd/release-5-recovery/progress.md`
- Phone screenshots are transient QA artifacts under the session temp directory; camera-feed
  images and picker dumps were deleted.

## 11. Privacy

This report uses neutral references for the host, device, and accounts. It contains no personal
names, addresses, credentials, tokens, chat content, memory content, camera imagery, or gallery
data. The private `agent-memory` store was not copied into the repository.
